"""Robustness fixes: api_login error handling and timeout, discovery-cache
survival on a failed device refresh, and str-normalisation of device ids.
"""

import asyncio
import contextlib
import logging
import json
import time
import types

import pytest
import requests as real_requests

from custom_components.wemportal import (
    discovery,
    exceptions,
    schedule,
    statistics,
    transport,
    wemportalapi,
)
from custom_components.wemportal.models import ModuleRef, Reading
from custom_components.wemportal.const import WEB_LOGGED_IN_MARKER
from custom_components.wemportal.wemportalapi import NoRead, WemPortalApi


# A week the device really reported a programme for: the switching times
# are what makes it one, and both the read and the ageing exemption ask
# for them now.
A_FED_WEEK = [{"Day": 1, "CircuitTimes": [{"MinutesSinceMidnight": 360, "Value": 3}]}]


class FakeResponse:
    def __init__(
        self,
        json_data=None,
        status_code=200,
        url="https://www.wemportal.com/app/x",
        content=None,
    ):
        self._json = json_data if json_data is not None else {}
        self.status_code = status_code
        self.url = url
        # Derived from the payload rather than left empty: production code
        # logs and inspects `content`, so a double whose body never matches
        # its own json() hides exactly the behaviour under test.
        if content is None:
            content = json.dumps(self._json).encode()
        self.content = content

    def json(self):
        return self._json

    def raise_for_status(self):
        if self.status_code >= 400:
            raise real_requests.exceptions.HTTPError(response=self)


class RecordingSession:
    def __init__(self, post_exc=None, post_json=None):
        self.post_exc = post_exc
        self.post_json = post_json or {"Status": 0, "Version": "3.1"}
        self.post_kwargs = None
        self.cookies = self
        self.headers = {}

    def clear(self):
        pass

    def update(self, *_args, **_kwargs):
        pass

    def post(self, url, **kwargs):
        self.post_kwargs = kwargs
        if self.post_exc is not None:
            raise self.post_exc
        return FakeResponse(self.post_json)

    def close(self):
        pass


def _api(**kwargs):
    return WemPortalApi("user@example.org", "secret", **kwargs)


def _api_after_a_poll(**kwargs):
    """An api that has a session, which is what a write finds in production.

    Writes reach the portal from an entity, and an entity exists because a
    poll built it - so `valid_login` is set by the time anyone clicks. A
    freshly constructed object is the state after a transport reset, and
    change_value logs in again there rather than posting into nothing; a
    write test starting from it would be testing that instead.
    """
    api = _api(**kwargs)
    api.valid_login = True
    return api


def _run(method, *args, **kwargs):
    """Drive one coroutine to completion from a synchronous test.

    Takes the method and its arguments rather than a ready-made coroutine, so
    that a `pytest.raises` block around it contains a single call. Spelled out
    as `asyncio.run(entity.some_method(x))` the block contains two, and the
    one meant to raise is the inner one - a failure in the outer call would
    satisfy the test just as well.
    """
    return asyncio.run(method(*args, **kwargs))


def test_api_login_network_error_raises_clean_auth_error(monkeypatch):
    """A pure network failure (no response yet) surfaces as UnknownAuthError,
    not an UnboundLocalError in the handler."""
    api = _api()
    session = RecordingSession(
        post_exc=real_requests.exceptions.ConnectionError("reset")
    )
    monkeypatch.setattr(real_requests, "Session", lambda: session)
    with pytest.raises(exceptions.UnknownAuthError):
        api.api_login()
    assert api.valid_login is False


def test_api_login_post_has_timeout(monkeypatch):
    api = _api()
    session = RecordingSession()
    monkeypatch.setattr(transport.requests, "Session", lambda: session)
    api.api_login()
    assert api.valid_login is True
    assert session.post_kwargs.get("timeout") == transport.API_REQUEST_TIMEOUT_SECONDS


def test_a_rejected_login_gives_up_the_session_it_had_already_replaced(monkeypatch):
    """A login the portal turns down must not leave a claim to be signed in.

    api_login closes the old session and builds a new one BEFORE it sends,
    so from that point a leftover `valid_login` describes something that no
    longer exists. The rejection path - HTTP 200 with a status the portal
    refuses - raised without clearing it, and only the two network branches
    below did.

    What that cost: a password changed while Home Assistant runs is not
    noticed until the session expires. The 401 then triggers a re-login
    from inside a partial read, that re-login is rejected, and its
    AuthError is swallowed by the broad handler around that partial read.
    With `valid_login` still true the next cycle skips the login entirely
    and spends itself on 401s - so the coordinator never sees an AuthError,
    never counts one, and never offers the reauth dialog. The integration
    stays quietly dead until someone reloads it by hand.

    Cleared here, the next cycle logs in through _ensure_api_session, whose
    AuthError reaches the coordinator unchanged (see the WemPortalError
    re-raise in _fetch_data).
    """
    api = _api()
    # The state the re-login path is actually in: a session that WAS good.
    api.valid_login = True
    session = RecordingSession(post_json={"Status": 1})
    monkeypatch.setattr(real_requests, "Session", lambda: session)

    with pytest.raises(exceptions.AuthError):
        api.api_login()

    assert api.valid_login is False, (
        "a rejected login left the api claiming a session it had replaced"
    )


CACHED_MODULES = {
    "1234": {
        (0, 1): {
            "Index": 0,
            "Type": 1,
            "Name": "Heat pump",
            "parameters": {"P1": {"ParameterID": "P1"}},
        }
    }
}


def test_get_devices_failure_keeps_cache():
    """A failing device-list call must not wipe the discovery cache."""
    api = _api(cached_modules=CACHED_MODULES)
    api.data = {"1234": {"k": "v"}}

    def boom(*_args, **_kwargs):
        raise exceptions.WemPortalError("403 etc.")

    api.make_api_call = boom
    with pytest.raises(exceptions.WemPortalError):
        api.get_devices()
    assert api.modules == CACHED_MODULES
    assert api.data == {"1234": {"k": "v"}}


def test_a_device_list_refresh_keeps_the_readings_of_a_device_it_still_names():
    """get_devices refreshes the device and module LIST - it is not a reason
    to throw the readings away.

    It runs once per session, and a transport recovery starts a new one. The
    api half is written again in the same cycle, so nobody noticed - but a
    web-only row has no api half. Where the scrape is not due yet or is in
    its backoff, those values were simply gone, for as long as that lasts.
    """
    api = _api(cached_modules=CACHED_MODULES)
    api.data = {
        "1234": {
            "ConnectionStatus": 0,
            "heat_pump-outside": Reading(value=11.5, parameter_id="heat_pump-outside"),
        }
    }
    api.make_api_call = lambda *_args, **_kwargs: FakeResponse(
        {
            "Devices": [
                {
                    "ID": 1234,
                    "ConnectionStatus": 0,
                    "Modules": [{"Index": 0, "Type": 1, "Name": "Heat pump"}],
                }
            ]
        }
    )

    api.get_devices()

    scraped = api.data["1234"].get("heat_pump-outside")
    assert scraped is not None and scraped.value == 11.5, (
        "a web-only reading was dropped by a refresh of the device list"
    )
    assert api.data["1234"]["ConnectionStatus"] == 0


def test_a_device_list_refresh_keeps_the_scrapers_own_device():
    """The sibling the test above missed: an install that started in `web`
    mode files its scraped rows under a placeholder device the device list
    never names. A refresh after a transport reset dropped all of them, and
    every web sensor warned that its reading was gone until the next scrape."""
    from custom_components.wemportal.wemportalapi import SCRAPER_FALLBACK_DEVICE_ID

    api = _api(cached_modules=CACHED_MODULES)
    api.scraper_device_id = SCRAPER_FALLBACK_DEVICE_ID
    # Rows exist under the placeholder only because a scrape wrote them.
    api._previous_scraper_keys = {"heat_pump-outside"}
    api.data = {
        "1234": {"ConnectionStatus": 0},
        SCRAPER_FALLBACK_DEVICE_ID: {
            "heat_pump-outside": Reading(value=11.5, parameter_id="heat_pump-outside")
        },
    }
    api.make_api_call = lambda *_args, **_kwargs: FakeResponse(
        {
            "Devices": [
                {
                    "ID": 1234,
                    "ConnectionStatus": 0,
                    "Modules": [{"Index": 0, "Type": 1, "Name": "Heat pump"}],
                }
            ]
        }
    )

    api.get_devices()

    scraped = api.data.get(SCRAPER_FALLBACK_DEVICE_ID, {}).get("heat_pump-outside")
    assert scraped is not None and scraped.value == 11.5, (
        "the scraper's own device was dropped by a refresh of the device list"
    )


def test_a_device_the_list_stops_naming_keeps_only_its_scraped_rows():
    """The scraper's device can be a real one. When the device list stopped
    naming it, the refresh carried every row it had - its api readings and
    status rows too, which nothing refreshes any more: "no fault" stood there
    as current for good."""
    from custom_components.wemportal.wemportalapi import DEVICE_STATUS_HAS_ERRORS

    status_key = f"5678-{DEVICE_STATUS_HAS_ERRORS}"
    api = _api(cached_modules=CACHED_MODULES)
    api.scraper_device_id = "5678"
    api._previous_scraper_keys = {"heat_pump-outside"}
    api.data = {
        "1234": {"ConnectionStatus": 0},
        "5678": {
            "heat_pump-outside": Reading(value=11.5, parameter_id="heat_pump-outside"),
            status_key: Reading(value="no", parameter_id=status_key),
        },
    }
    api.make_api_call = lambda *_args, **_kwargs: FakeResponse(
        {
            "Devices": [
                {
                    "ID": 1234,
                    "ConnectionStatus": 0,
                    "Modules": [{"Index": 0, "Type": 1, "Name": "Heat pump"}],
                }
            ]
        }
    )

    api.get_devices()

    rows = api.data.get("5678", {})
    assert rows.get("heat_pump-outside") is not None, "the scraped row was dropped"
    assert status_key not in rows, "a status row nobody refreshes was carried over"


def test_a_device_list_where_no_row_is_usable_is_reported_not_adopted():
    """Skipping a bad row is right; skipping every row and calling it an
    empty account is not.

    The rows are skipped one by one with a warning, and then data and modules
    are replaced regardless - so an answer this integration could not read
    became a successful poll of an account with nothing in it. On the usual
    one-device installation that is everything gone, no setup error, and no
    way back until a reload: get_devices runs once per session.
    """
    api = _api(cached_modules=CACHED_MODULES)
    api.data = {"1234": {"k": "v"}}
    # Shaped like the contract at the top level, unreadable in every row.
    api.make_api_call = lambda *_args, **_kwargs: FakeResponse(
        {"Devices": [{"no": "id"}, {"also": "no id"}]}
    )

    with pytest.raises(exceptions.ServerError):
        api.get_devices()

    assert api.data == {"1234": {"k": "v"}}, "the readings were replaced by nothing"
    assert api.modules == CACHED_MODULES, "the discovery cache went with them"


def test_get_devices_success_carries_cached_parameters():
    api = _api(cached_modules=CACHED_MODULES)
    device_json = {
        "Devices": [
            {
                "ID": 1234,
                "ConnectionStatus": 0,
                "Modules": [{"Index": 0, "Type": 1, "Name": "Heat pump"}],
            }
        ]
    }
    api.make_api_call = lambda *_args, **_kwargs: FakeResponse(device_json)
    api.get_devices()
    assert api.modules["1234"][(0, 1)]["parameters"] == {"P1": {"ParameterID": "P1"}}
    assert api.data["1234"]["ConnectionStatus"] == 0


def test_get_statistics_accepts_int_device_ids():
    """int device ids must not be skipped (self.data is str-keyed)."""
    api = _api()
    api.data = {"1234": {}}
    # A real API device is in self.modules too; get_statistics now skips
    # scraper-only devices (no API modules, e.g. the "0000" placeholder).
    api.modules = {"1234": {}}
    calls = []
    api.make_api_call = lambda url, **_kwargs: (
        calls.append(url) or FakeResponse({"GroupTypeDescriptions": []})
    )
    api.get_statistics(enabled_devices=[1234])
    assert calls, "statistics refresh was skipped for an int device id"


def test_expert_403_does_not_pause_sensor_polling():
    """An expert 403 must back off the expert path ONLY.

    A 403 is not proof of an IP-wide rate limit - it can equally mean the
    portal rejected that particular request. Pausing all polling for it cost
    the user their readings, verified in practice while the portal was
    reachable in a browser at the same time.
    """
    api = _api()
    api.activate_expert_cooldown()

    # Expert path is paused...
    with pytest.raises(exceptions.ForbiddenError):
        api.check_expert_cooldown()
    # ...but polling is not.
    api.check_cooldown()


def test_global_403_still_pauses_the_expert_path():
    """The reverse must keep working: a genuine rate limit seen by the API
    or scraper is the real signal, and must stop expert requests too."""
    api = _api()
    api._activate_cooldown("a test 403")

    with pytest.raises(exceptions.ForbiddenError):
        api.check_cooldown()
    with pytest.raises(exceptions.ForbiddenError):
        api.check_expert_cooldown()


def test_expert_cooldown_reports_remaining_time():
    """The message is surfaced in the options form, so it has to say how
    long the wait actually is instead of a vague 'try again later'."""
    api = _api()
    api.activate_expert_cooldown(seconds=120)

    with pytest.raises(exceptions.ForbiddenError) as excinfo:
        api.check_expert_cooldown()

    assert "min remaining" in str(excinfo.value)


def test_expert_cooldown_is_never_shortened():
    api = _api()
    api.activate_expert_cooldown(seconds=600)
    before = api._expert_blocked_until
    api.activate_expert_cooldown(seconds=5)

    assert api._expert_blocked_until == before


def test_expert_cooldown_survives_api_reinstantiation():
    """Setup builds a new api object on every reload; it must not silently
    clear an active expert backoff of the same account."""
    api = _api()
    api.activate_expert_cooldown()

    replacement = WemPortalApi("user@example.org", "secret")

    with pytest.raises(exceptions.ForbiddenError):
        replacement.check_expert_cooldown()


def _statistics_api(call_recorder, fail=False):
    """An api whose statistics refresh either works or always fails."""
    api = _api()
    api.data = {"1234": {}}
    api.modules = {"1234": {}}

    def make_api_call(url, **_kwargs):
        call_recorder.append(url)
        if fail:
            raise exceptions.WemPortalError("portal unavailable")
        return FakeResponse({"GroupTypeDescriptions": []})

    api.make_api_call = make_api_call
    return api


def test_successful_statistics_fetch_waits_a_full_interval():
    calls = []
    api = _statistics_api(calls)

    api.get_statistics(enabled_devices=["1234"])
    assert len(calls) == 1

    # A second call right away must be rate limited away.
    api.get_statistics(enabled_devices=["1234"])
    assert len(calls) == 1, "statistics were refetched inside the interval"


def test_failed_statistics_cycle_retries_after_the_short_interval():
    """The timestamp is set BEFORE fetching, so a failure would otherwise
    cost a full refresh interval. A cycle that failed for every device
    shortens the wait instead - without giving up the rate limit."""
    calls = []
    api = _statistics_api(calls, fail=True)

    api.get_statistics(enabled_devices=["1234"])
    assert len(calls) == 1

    waited = time.monotonic() - api.last_statistics_fetch
    remaining = api.statistics_interval - waited

    assert remaining <= statistics.STATISTICS_RETRY_INTERVAL_SECONDS + 5
    assert remaining > 0, "the rate limit must not be dropped entirely"


def test_failed_statistics_cycle_is_still_rate_limited():
    """A failing portal must not be retried on every coordinator cycle."""
    calls = []
    api = _statistics_api(calls, fail=True)

    api.get_statistics(enabled_devices=["1234"])
    api.get_statistics(enabled_devices=["1234"])

    assert len(calls) == 1, "a failing portal was retried immediately"


def test_the_statistics_guard_reads_the_clock_it_stamped():
    """A wall clock is corrected - by NTP shortly after a boot, most
    reliably - and a correction forward makes the hourly stamp look old
    enough to fetch again. Weishaupt counts requests per IP, so a guard
    that drops open is exactly the traffic it exists to prevent.

    Asserted from the other side, which needs no clock to jump: a stamp
    left on the monotonic clock, read as wall-clock time, lands decades in
    the past and opens the guard immediately.
    """
    calls = []
    api = _statistics_api(calls)
    api.last_statistics_fetch = time.monotonic()

    api.get_statistics(enabled_devices=["1234"])

    assert calls == [], "the hourly statistics guard was read on another clock"


def test_statistics_are_fetched_on_the_first_cycle_after_a_reboot():
    """ "Never fetched" is not "fetched at zero".

    Zero on a monotonic clock is the moment the machine booted, so a zero
    default would hold the guard shut until the box had been up for a full
    interval - no statistics at all for the first hour after every
    restart, and nothing in the log to say why. Pinning the interval above
    the current uptime is what makes that deterministic here instead of
    depending on how long the test machine happens to have been running.
    """
    calls = []
    api = _statistics_api(calls)
    api.statistics_interval = time.monotonic() + 3600

    api.get_statistics(enabled_devices=["1234"])

    assert calls, "a freshly started account was treated as already fetched"


def test_a_refused_network_leaves_the_statistics_loop(caplog):
    """The inner handler lets a 403 out "because the coordinator has a
    handler for exactly this" - and the device loop in the same file caught
    it again with its catch-all, one frame further up.

    So the refusal was logged as one device's statistics problem and every
    remaining device was walked into the same wall, while the coordinator
    never learned that this network is blocked. The AuthError beside it is
    re-raised there for exactly this reason; the refusal was not.
    """
    api = _api()
    api.data = {"1234": {}, "5678": {}}
    api.modules = {"1234": {}, "5678": {}}
    asked = []

    def refusing_portal(device_id):
        asked.append(device_id)
        raise exceptions.ForbiddenError("WemPortal forbidden error")

    api._fetch_device_statistics = refusing_portal

    with pytest.raises(exceptions.ForbiddenError):
        api.get_statistics(enabled_devices=["1234", "5678"])

    assert len(asked) == 1, (
        f"{len(asked)} devices were asked after the portal refused this network"
    )


def test_a_statistics_refresh_that_lists_no_groups_as_null_is_not_an_error(caplog):
    """The same null the value read already learned to expect.

    A device with no statistics comes back as `GroupTypeDescriptions: null`,
    and a default for a missing key does not cover a key that is present and
    null - so the loop over it raised a TypeError.

    Asserted on the LOG, not on the readings: the device loop's catch-all
    swallows that TypeError, so the data looks the same either way and a
    test reading it passes without the fix. What the failure costs is a
    warning about a device that had nothing to report, and a statistics
    fetch back-dated for a retry that has nothing to retry.
    """
    import logging

    api = _api()
    api.data = {"1234": {}}
    api.modules = {"1234": {}}
    api.make_api_call = lambda *_args, **_kwargs: FakeResponse(
        {"GroupTypeDescriptions": None}
    )

    with caplog.at_level(logging.DEBUG):
        api.get_statistics(enabled_devices=["1234"])

    # On the LEVEL rather than on the wording. This asserted on a message
    # that has since been reworded, which left it green whatever the code
    # did - the mutation run is what noticed. Anything a failing device
    # produces reaches info; a device with nothing to report produces none.
    complaints = [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.INFO
    ]
    assert not complaints, f"a device with nothing to report was an error: {complaints}"


def test_the_statistics_of_an_offline_installation_are_not_asked_for():
    """The portal answers an offline installation with status 5001, and the
    cycle counted that as a failure: with every device offline the read was
    back-dated and asked again every fifteen minutes instead of hourly - two
    requests each time, for an installation that could not answer."""
    api = _api()
    api.data = {"1234": {"ConnectionStatus": 50}}
    api.modules = {"1234": {}}
    asked = []
    api.make_api_call = lambda *_args, **_kwargs: (
        asked.append(1) or FakeResponse({"GroupTypeDescriptions": None})
    )

    api.get_statistics(enabled_devices=["1234"])

    assert asked == [], f"{len(asked)} statistics requests for an offline device"


def _statistics_api_with_groups(groups, read_answer):
    """An api whose refresh lists `groups` and whose group reads go through
    `read_answer(group_id)` - returning a payload or raising."""
    api = _api()
    api.data = {"1234": {}}
    api.modules = {"1234": {}}

    def make_api_call(url, **kwargs):
        if url == statistics.API_STATISTICS_REFRESH_URL:
            return FakeResponse(
                {"GroupTypeDescriptions": [{"GroupType": g} for g in groups]}
            )
        return read_answer(kwargs["data"]["GroupType"])

    api.make_api_call = make_api_call
    return api


def _remaining_wait(api):
    """How long until statistics would be fetched again."""
    return api.statistics_interval - (time.monotonic() - api.last_statistics_fetch)


def _invalid_group_error():
    """The portal's own "this group does not apply here" rejection."""
    error = exceptions.WemPortalError("not valid for this module")
    error.server_status = statistics.WEM_INVALID_PARAMETER_STATUS
    return error


def test_a_device_whose_every_group_failed_is_not_counted_as_a_success():
    """Group errors were swallowed one by one, so a device where ALL of them
    failed still returned normally and counted as a success - and the shorter
    retry, which exists for exactly that case, never engaged."""

    def always_fails(_group_id):
        raise exceptions.WemPortalError("portal unavailable")

    api = _statistics_api_with_groups([1, 2], always_fails)

    api.get_statistics(enabled_devices=["1234"])

    remaining = _remaining_wait(api)
    assert remaining <= statistics.STATISTICS_RETRY_INTERVAL_SECONDS + 5
    assert remaining > 0, "the rate limit must not be dropped entirely"


def test_a_refusal_stops_the_group_loop_instead_of_repeating_itself(caplog):
    """A 403 is a fact about the IP, not about the statistics group.

    Swallowed like any other group error it was re-raised by the cooldown
    check for every remaining group - no extra traffic, but one warning each
    about a single refusal, and a closing message blaming "every group" for
    what was one block. The coordinator has a handler for ForbiddenError;
    this lets it get there.
    """
    import logging

    seen = []

    def refuses(group_id):
        seen.append(group_id)
        raise exceptions.ForbiddenError("rate limited")

    api = _statistics_api_with_groups([1, 2, 3], refuses)

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(exceptions.ForbiddenError):
            api._fetch_device_statistics("1234")

    assert seen == [1], f"the loop kept asking after a refusal: {seen}"
    # Any level, and on the group rather than on a wording: this once matched
    # a message that was later reworded, which left it asserting on nothing.
    assert not [
        record for record in caplog.records if "group" in record.getMessage()
    ], "a refusal was reported as a per-group failure"


def test_one_group_that_worked_keeps_the_device_a_success():
    """The counter-test. Without it, treating any group error as a device
    failure would pass the test above and retry a device that is fine."""
    stats = {"Values": [{"Date": "2026-08-06", "Value": 12.0}], "Unit": "kWh"}

    def one_of_two_fails(group_id):
        if group_id == 1:
            raise exceptions.WemPortalError("portal unavailable")
        return FakeResponse(stats)

    api = _statistics_api_with_groups([1, 2], one_of_two_fails)

    api.get_statistics(enabled_devices=["1234"])

    assert _remaining_wait(api) > statistics.STATISTICS_RETRY_INTERVAL_SECONDS + 5


def test_groups_that_do_not_apply_are_not_failures():
    """Status 3001 means the group does not exist for this module. Retrying
    sooner cannot produce a reading that is not there, it only costs
    requests."""

    def never_applies(_group_id):
        raise _invalid_group_error()

    api = _statistics_api_with_groups([1, 2], never_applies)

    api.get_statistics(enabled_devices=["1234"])

    assert _remaining_wait(api) > statistics.STATISTICS_RETRY_INTERVAL_SECONDS + 5


@pytest.mark.parametrize(
    "error",
    [
        exceptions.AuthError("login refused"),
        exceptions.ForbiddenError("rate limited"),
        exceptions.PollDeadlineExceeded("cycle out of time"),
    ],
    ids=["auth", "forbidden", "poll-deadline"],
)
def test_a_propagated_statistics_failure_still_shortens_the_retry(error):
    """The short-retry back-dating sat AFTER the device loop, so a failure
    that left the method first skipped it and kept the full-interval stamp.

    A 403 both arms a 15-minute cooldown and raises ForbiddenError, so the
    statistics stayed locked ~45 minutes past the cooldown's end;
    PollDeadlineExceeded is a BaseException and slips the catch-all the same
    way. The stamp must be shortened on the way out - and the exception must
    still propagate.
    """
    api = _api()
    api.data = {"1234": {}}
    api.modules = {"1234": {}}

    def failing_portal(_device_id):
        raise error

    api._fetch_device_statistics = failing_portal

    with pytest.raises(type(error)):
        api.get_statistics(enabled_devices=["1234"])

    remaining = _remaining_wait(api)
    assert remaining <= statistics.STATISTICS_RETRY_INTERVAL_SECONDS + 5, (
        "a propagated failure left the full-interval stamp"
    )
    assert remaining > 0, "the rate limit must not be dropped entirely"


def test_statistics_timestamp_is_kept_when_nothing_was_attempted():
    """No eligible device means nothing failed - the shorter retry must not
    kick in just because the loop had nothing to do."""
    calls = []
    api = _statistics_api(calls)
    api.modules = {}  # scraper-only: every device is skipped

    api.get_statistics(enabled_devices=["1234"])

    assert calls == []
    waited = time.monotonic() - api.last_statistics_fetch
    assert waited < 5, "timestamp should record this attempt as 'just now'"


def test_get_data_accepts_int_device_ids():
    api = _api()
    api.data = {"1234": {}}
    api.modules = {"1234": {}}
    api.make_api_call = lambda *_args, **_kwargs: FakeResponse(
        {"ConnectionStatus": 50, "Errors": [], "GroupTypeDescriptions": []}
    )
    api.get_data(enabled_devices=[1234])
    assert api.data["1234"]["1234-ConnectionStatus"].value == "offline"


def test_empty_enabled_devices_polls_nothing():
    """An EMPTY list means "every device is disabled", not "no filter".

    Truthiness made `[]` fall back to polling all devices - the exact
    opposite of what the coordinator asked for.
    """
    calls = []
    api = _api()
    api.data = {"1234": {}}
    api.modules = {"1234": {}}
    api.make_api_call = lambda url, **_kwargs: (
        calls.append(url)
        or FakeResponse(
            {"ConnectionStatus": 50, "Errors": [], "GroupTypeDescriptions": []}
        )
    )

    api.get_data(enabled_devices=[])
    api.get_statistics(enabled_devices=[])

    assert calls == [], "a fully disabled installation was still polled"


def test_none_enabled_devices_still_polls_everything():
    """None keeps meaning "no filter given"."""
    calls = []
    api = _api()
    api.data = {"1234": {}}
    api.modules = {"1234": {}}
    # Online, so this stays a test about the filter and not about the
    # all-devices-offline case.
    api.make_api_call = lambda url, **_kwargs: (
        calls.append(url)
        or FakeResponse(
            {
                "ConnectionStatus": 0,
                "Errors": [],
                "Modules": [],
                "GroupTypeDescriptions": [],
            }
        )
    )

    api.get_data(enabled_devices=None)

    assert calls, "an unfiltered poll must still happen"


def _expert_entity(api, entry_id="e1", entityvalue="A" * 36):
    """An expert number entity wired to `api` through its entry's runtime data."""
    from custom_components.wemportal import expert_number
    from custom_components.wemportal.models import WemPortalData

    entry = types.SimpleNamespace(entry_id=entry_id, data={}, options={})
    entry.runtime_data = WemPortalData(api=api, coordinator=None)
    entity = expert_number.WemPortalExpertNumber(
        entry, "expert_parameter_3", entityvalue
    )
    entity.hass = types.SimpleNamespace(data={})
    return entity


def _showing_expert_entity(controller, entityvalue="A" * 36, value=21.0):
    """One configured expert entity of `controller`, already showing a value.

    The repair report is stubbed out rather than satisfied: it needs a real
    hass and an entry, and what these tests ask about is the value on the
    dashboard, not the issue beside it.
    """
    entity = _expert_entity(_api(), entityvalue=entityvalue)
    entity.async_write_ha_state = lambda: None
    entity.apply_read_state(_read_state(value, [20.0, value, 22.0]))
    controller.entities = list(controller.entities) + [entity]
    controller._report_read_failure = lambda *_args: None
    assert entity.native_value == value, "the control case never read anything"
    return entity


def test_the_auto_poll_does_not_publish_state_for_an_entity_ha_never_added():
    """A registry-disabled expert entity is built like any other and handed
    to the controller - Home Assistant then does not add it.

    It therefore has no `hass`, and publishing state for it raises. The poll
    applies its result to every configured entity, so that happened once per
    cycle, forever, for a parameter the user had deliberately disabled.
    """
    entity = _expert_entity(_api())
    # What Home Assistant leaves behind for an entity it never took.
    entity.hass = None
    state = _read_state(21.0, [10.0, 21.0, 35.0])

    entity.apply_read_state(state)

    assert entity.native_value is None, (
        "a value was published for an entity Home Assistant does not know"
    )


def test_a_missing_entity_class_fails_loud_instead_of_dropping_configured_slots(
    monkeypatch,
):
    """A configured slot that cannot be built must raise, not yield an empty list.

    When the Home Assistant imports the entity class rests on are missing, the
    class is undefined. The old code swallowed that (try/except ImportError) and
    create_expert_number_entities then returned [] - which number.py feeds
    straight into _async_drop_ghost_expert_entities. With no built entity in the
    "keep" set, that call deletes every configured slot's registry entry: its
    entity_id, restored state and recorder history. So a transient import
    failure silently wiped exactly the data it was meant to preserve. A slot
    that is configured but cannot be built has to abort setup loudly instead.
    """
    from custom_components.wemportal import expert_number
    from custom_components.wemportal.const import (
        CONF_EXPERT_SLOT_ID_TEMPLATE,
        CONF_EXPERT_WRITE,
    )

    entry = types.SimpleNamespace(
        options={
            CONF_EXPERT_WRITE: True,
            CONF_EXPERT_SLOT_ID_TEMPLATE % 1: "A" * 36,
        }
    )
    # Stand in for "the entity class never got defined because its Home
    # Assistant imports failed at module load".
    monkeypatch.delattr(expert_number, "WemPortalExpertNumber", raising=False)

    with pytest.raises(NameError):
        expert_number.create_expert_number_entities(entry)


@pytest.mark.parametrize(
    ("first", "second"), [("3A7F", "3a7f"), ("3a7f", "3A7F")], ids=["upper", "lower"]
)
def test_one_expert_id_in_two_spellings_builds_one_entity(monkeypatch, first, second):
    """The options form compares ids case-blind since 1.12; options saved
    before that can hold one id in two slots, and the entity builder still
    compared verbatim - two entities, and the auto-poll read the same dialog
    twice. The first configured spelling is the one kept."""
    from custom_components.wemportal import expert_number
    from custom_components.wemportal.const import (
        CONF_EXPERT_SLOT_ID_TEMPLATE,
        CONF_EXPERT_WRITE,
    )

    built = []
    monkeypatch.setattr(
        expert_number,
        "WemPortalExpertNumber",
        lambda _entry, name, entityvalue: built.append((name, entityvalue)),
    )
    entry = types.SimpleNamespace(
        options={
            CONF_EXPERT_WRITE: True,
            CONF_EXPERT_SLOT_ID_TEMPLATE % 1: first + "0" * 32,
            CONF_EXPERT_SLOT_ID_TEMPLATE % 2: second + "0" * 32,
        }
    )

    expert_number.create_expert_number_entities(entry)

    assert built == [("expert_parameter_1", first + "0" * 32)], built


def test_building_an_expert_entity_does_not_import_the_client(monkeypatch):
    """Constructing the entity must not pull in expert_writer.

    expert_writer imports curl_cffi and lxml at module level (~114 ms,
    measured), on the event loop. Only an actual write or auto-poll should pay
    that; platform setup, which is what builds the entities, must not. The
    unique_id digest __init__ needs now lives in expert_options (curl_cffi-free),
    so construction no longer reaches into the client module. Asserting on the
    import CALL, not on sys.modules: the test session imported expert_writer long
    ago, so its mere presence there proves nothing.
    """
    import builtins

    from custom_components.wemportal import expert_number

    real_import = builtins.__import__
    pulled = []

    def tracking_import(name, *args, **kwargs):
        if "expert_writer" in name:
            pulled.append(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", tracking_import)
    entry = types.SimpleNamespace(entry_id="e1", data={}, options={})
    expert_number.WemPortalExpertNumber(entry, "expert_parameter_3", "A" * 36)

    assert not pulled, f"building the entity imported the client: {pulled}"


def test_a_run_of_failed_batches_stops_showing_the_expert_value():
    """The expert number restores its last value and keeps it while reads fail.

    An expert entity is a RestoreNumber of its own - it is not a coordinator
    row, so none of the ageing passes reach it. When the whole read produces
    nothing (a web login that fails, a session that broke) the per-id tally
    is deliberately left alone, because one outage is not evidence about any
    single id. That left nothing at all happening: the dashboard kept showing
    a plausible number with nothing behind it, and the auto-poll only tries
    again an hour later.

    Two, not three: at an hourly poll three would be three hours of a value
    nobody confirmed. One is still normal and must change nothing.
    """
    from custom_components.wemportal import expert_controller

    controller = expert_controller.ExpertController()
    entity = _expert_entity(_api())
    entity.async_write_ha_state = lambda: None
    entity.apply_read_state(_read_state(21.0, [20.0, 21.0, 22.0]))
    controller.entities = [entity]
    assert entity.native_value == 21.0, "the control case never read anything"

    # Two ids so the batch rule applies at all - with one configured
    # parameter "all of them failed" is true every time it fails.
    dead_batch = {entity.entityvalue: None, "b" * 36: None}

    controller.apply_read(dead_batch)
    assert entity.native_value == 21.0, "a single failed batch is not an outage"

    controller.apply_read(dead_batch)

    assert entity.native_value is None, (
        "the entity still shows a value no read has confirmed"
    )


def test_the_only_configured_expert_slot_stops_showing_a_value_it_cannot_read():
    """The batch rule needs two ids to mean anything - and the ageing rule
    was bolted onto it.

    With one configured parameter "all of them failed" is true every time it
    fails, so the batch rule deliberately does not apply. The per-id tally
    does apply and raises a repair after three misses, but nothing ever
    emptied the value: a single-slot installation kept its restored number on
    the dashboard for as long as the portal refused to read it, which is
    exactly the installation with the least other information about it.
    """
    from custom_components.wemportal import expert_controller

    controller = expert_controller.ExpertController()
    entity = _showing_expert_entity(controller)

    for _ in range(expert_controller.FAILURES_BEFORE_NOTIFYING):
        controller.apply_read({entity.entityvalue: None})

    assert entity.native_value is None, (
        "the only configured parameter kept a value no read has confirmed"
    )


def test_a_reading_sibling_does_not_keep_a_dead_slot_showing_its_value():
    """Freshness was decided by the batch counter, and any answer at all
    cleared it.

    Two configured parameters where one answers every cycle and the other
    never does is not an outage - it is one broken id, which the per-id tally
    reports. But the value only ever went away through the batch counter, and
    the working sibling reset that on every cycle, so the broken one showed
    its last number indefinitely with a repair issue open beside it.
    """
    from custom_components.wemportal import expert_controller

    controller = expert_controller.ExpertController()
    answering = _showing_expert_entity(controller, entityvalue="A" * 36, value=21.0)
    silent = _showing_expert_entity(controller, entityvalue="B" * 36, value=55.0)

    for _ in range(expert_controller.FAILURES_BEFORE_NOTIFYING):
        controller.apply_read(
            {
                answering.entityvalue: _read_state(21.0, [20.0, 21.0, 22.0]),
                silent.entityvalue: None,
            }
        )

    assert silent.native_value is None, (
        "a slot that never reads kept its value because a sibling did"
    )
    assert answering.native_value == 21.0, (
        "the working parameter lost its value along with the broken one"
    )


def test_a_verified_write_ends_the_failure_streak_it_disproves():
    """A write the portal confirmed is the strongest possible read.

    The poll's own recovery path clears the tally and takes the repair issue
    down; the write route never touched it, so the report stayed up for a
    parameter that had just demonstrably worked. Since the value is now
    emptied from the per-id branch as well, the leftover streak has a second
    effect: `fail_notified` still holds the id, so the NEXT run of failures
    finds it already reported and never empties the freshly confirmed value.
    """
    from custom_components.wemportal import expert_controller

    controller = expert_controller.ExpertController()
    entity = _showing_expert_entity(controller)
    cleared = []
    controller._clear_read_failure_issue = cleared.append

    for _ in range(expert_controller.FAILURES_BEFORE_NOTIFYING):
        controller.apply_read({entity.entityvalue: None})
    assert entity.native_value is None, "the control case never built a streak"

    controller.apply_verified_write(entity.entityvalue, _read_state(30.0, [30.0]))

    assert cleared == [entity.entityvalue], "the repair issue was left standing"
    assert controller.fail_counts.get(entity.entityvalue, 0) == 0
    assert entity.entityvalue not in controller.fail_notified
    assert entity.native_value == 30.0

    # And the streak can build again, which is what the cleared bookkeeping
    # is for: the confirmed value must not become permanent.
    for _ in range(expert_controller.FAILURES_BEFORE_NOTIFYING):
        controller.apply_read({entity.entityvalue: None})

    assert entity.native_value is None, (
        "a value confirmed once was never emptied again, because the old "
        "streak still counted as reported"
    )


async def test_a_verified_entity_write_ends_the_failure_streak_too():
    """The entity route left standing the streak the service route ends.

    number.set_value applied its read-back to the entity and told the
    controller nothing, so the tally, the `fail_notified` marker and the
    repair issue outlived a write the portal had just confirmed - and the
    NEXT run of failures found the id already reported and never emptied the
    value again. test_a_verified_write_ends_the_failure_streak_it_disproves
    drives the controller directly and could not see this: it is a wiring
    defect of the entity, so this one goes through async_set_native_value
    with nothing but the portal call replaced.
    """
    from unittest.mock import patch

    from custom_components.wemportal import expert_number, expert_writer
    from custom_components.wemportal.const import (
        CONF_EXPERT_AUTO_POLL,
        CONF_EXPERT_WRITE,
    )
    from custom_components.wemportal.expert_controller import (
        FAILURES_BEFORE_NOTIFYING,
    )
    from custom_components.wemportal.models import WemPortalData
    from custom_components.wemportal.wemportalapi import WemPortalApi

    async def run_inline(function, *arguments):
        return function(*arguments)

    entry = types.SimpleNamespace(
        entry_id="e1",
        data={},
        options={CONF_EXPERT_WRITE: True, CONF_EXPERT_AUTO_POLL: True},
    )
    entry.runtime_data = WemPortalData(
        api=WemPortalApi("user@example.invalid", "dummy-password"), coordinator=None
    )
    entity = expert_number.WemPortalExpertNumber(entry, "expert_parameter_3", "A" * 36)
    entity.hass = types.SimpleNamespace(async_add_executor_job=run_inline)
    entity.async_write_ha_state = lambda: None
    controller = entry.runtime_data.expert
    controller.attach_entity(entity)
    cleared = []
    controller._report_read_failure = lambda *_args: None
    controller._clear_read_failure_issue = cleared.append
    entity.apply_read_state(_read_state(21.0, [20.0, 21.0, 22.0]))

    for _ in range(FAILURES_BEFORE_NOTIFYING):
        controller.apply_read({entity.entityvalue: None})
    assert entity.native_value is None, "the control case never built a streak"

    confirmed = _read_state(30.0, [30.0])
    with (
        patch.object(
            expert_writer.requests,
            "Session",
            side_effect=AssertionError("no portal session may be opened"),
        ),
        patch.object(
            expert_writer.WemPortalExpertClient,
            "write_parameter",
            return_value=confirmed,
        ),
    ):
        await entity.async_set_native_value(30.0)

    assert entity.native_value == 30.0
    assert cleared == [entity.entityvalue], "the repair issue was left standing"
    assert controller.fail_counts.get(entity.entityvalue, 0) == 0
    assert entity.entityvalue not in controller.fail_notified

    # And the streak can build again: the confirmed value must not be
    # permanent just because it arrived through the entity.
    for _ in range(FAILURES_BEFORE_NOTIFYING):
        controller.apply_read({entity.entityvalue: None})
    assert entity.native_value is None, (
        "a value the entity route confirmed was never emptied again"
    )


async def test_a_write_that_outlives_its_entry_is_not_a_failure(monkeypatch):
    """The entry can unload while the write is on the wire.

    Teardown races the executor, and the abort gate only stops a write that
    has not reached the portal yet - one already sent runs to the end. Home
    Assistant drops `runtime_data` when the unload finishes, so applying the
    read-back through it raised a bare AttributeError over a write that HAD
    succeeded. To whoever awaited it that reads as a failed write, and the
    obvious reaction is to write again.
    """
    from custom_components.wemportal import expert_writer

    api = _api()
    entity, built = _write_entity(api, monkeypatch)

    class _UnloadingClient:
        def __init__(self, *_args, **_kwargs):
            built.append(True)

        def write_parameter(self, *_args, **_kwargs):
            # What the unload does at its end, while this write is running.
            delattr(entity._config_entry, "runtime_data")
            return expert_writer.ExpertParameterState(21.0, [], {})

    monkeypatch.setattr(expert_writer, "WemPortalExpertClient", _UnloadingClient)

    await entity.async_set_native_value(21.0)

    assert built == [True], "the write never reached the portal client"
    assert entity._write_in_progress is False


def test_disabling_an_entity_clears_its_failure_bookkeeping():
    """detach_entity takes the streak, the notification marker AND the repair
    issue down with the entity - left behind, they outlive it and a re-enable
    starts from a count nobody can see. All three branches only run when there
    IS a failure to clear, which the disabled-not-polled test never builds, so
    dropping the tally or the issue cleanup would go unnoticed there.
    """
    from custom_components.wemportal import expert_controller

    controller = expert_controller.ExpertController()
    entity = _showing_expert_entity(controller)
    cleared = []
    controller._clear_read_failure_issue = cleared.append

    for _ in range(expert_controller.FAILURES_BEFORE_NOTIFYING):
        controller.apply_read({entity.entityvalue: None})
    assert entity.entityvalue in controller.fail_counts, "no streak was built"
    assert entity.entityvalue in controller.fail_notified, "the streak never notified"

    controller.detach_entity(entity)

    assert entity.entityvalue not in controller.fail_counts, (
        "the failure streak of a disabled entity was left behind"
    )
    assert entity.entityvalue not in controller.fail_notified, (
        "the notification marker of a disabled entity was left behind"
    )
    assert cleared == [entity.entityvalue], (
        f"detach_entity did not clear the repair issue: {cleared}"
    )


def test_a_dead_batch_is_announced_once_rather_than_every_hour(caplog):
    """Past the threshold the count keeps rising, and the condition stays
    true.

    Announcing again each cycle repeats a warning about a state the user has
    already been told about and rewrites the state of every configured
    entity for a value that is already gone - the same shape as the unknown
    sensor value that used to be logged on every single cycle.
    """
    import logging

    from custom_components.wemportal import expert_controller

    controller = expert_controller.ExpertController()
    entity = _showing_expert_entity(controller)
    dead_batch = {entity.entityvalue: None, "C" * 36: None}

    def _announcements():
        return [
            record for record in caplog.records if "no longer current" in record.message
        ]

    with caplog.at_level(logging.WARNING):
        for _ in range(expert_controller.BATCH_FAILURES_BEFORE_VALUES_ARE_STALE):
            controller.apply_read(dead_batch)
        # The control case. Without it a rule that never announces at all
        # would satisfy the assertion below - and caplog collects from the
        # start of the test, so the clearing has to happen here rather than
        # be assumed.
        assert len(_announcements()) == 1, "the values were never announced as stale"
        caplog.clear()

        controller.apply_read(dead_batch)
        controller.apply_read(dead_batch)

    assert _announcements() == [], (
        f"the values were announced as stale again {len(_announcements())} "
        "more times after the user had been told"
    )


def test_a_refused_relogin_during_a_read_back_is_a_reason_not_a_raise():
    """The shield is right for the poll and wrong for this one caller.

    `reread_device_values` is not a poll: it runs AFTER a write the portal has
    already accepted, and its two callers - the date entity and the holiday
    service - decide what to publish from its RETURN VALUE. Letting the
    AuthError fly past them means the service call is reported as failed
    although the value reached the heating system, and - worse - the
    `_forget_written_value()` in their failure branch never runs, so the value
    recorded before the read-back stands as verified. That is the one claim
    the read-back exists to prevent.

    The next poll still counts the failure: api_login clears `valid_login`
    before it raises, so the cycle after this one logs in and reaches the
    coordinator with it.
    """
    api = _api()
    # The lock is not what is under test, and releasing one this test never
    # took raises on its own.
    api._acquire_api_lock = lambda _what: None
    api._api_lock = types.SimpleNamespace(release=lambda: None)
    api._fetch_parameter_values = _refused_relogin

    failure = api.reread_device_values("1234", ModuleRef(0, 1), ("U_Beginn",))

    assert isinstance(failure, str) and failure, (
        "the read-back raised instead of reporting, so the caller's failure "
        "branch never ran"
    )


def test_a_read_back_of_a_device_without_modules_is_a_reason_not_a_raise():
    """The same contract for the other way the read can fail.

    A re-discovery that left the written device out of the module list makes
    the value read raise its data-gathering error. Past the read-back that
    is the refused login's story again: the caller's failure branch never
    runs, and the written value stands as verified.
    """
    api = _api()
    api.modules = {}

    failure = api.reread_device_values("1234", ModuleRef(0, 1), ("U_Beginn",))

    assert isinstance(failure, str) and failure, (
        "the read-back raised instead of reporting, so the caller's failure "
        "branch never ran"
    )


def test_a_read_back_behind_a_held_lock_is_a_reason_not_a_raise():
    """A poll that holds the lock past the wait makes the read-back give up
    before it reads - which is nothing verified, and has to be said as such."""
    api = _api()

    def busy(_what):
        raise exceptions.ApiBusyError("a poll is still running")

    api._acquire_api_lock = busy

    failure = api.reread_device_values("1234", ModuleRef(0, 1), ("U_Beginn",))

    assert isinstance(failure, str) and failure, (
        "the read-back raised instead of reporting, so the caller's failure "
        "branch never ran"
    )


def _two_entries_being_unloaded(both_unloading=True, expert=True):
    """Two loaded accounts, both in the middle of their teardown.

    `runtime_data` is still readable at that point - Home Assistant only
    drops it after async_unload_entry RETURNS - which is the whole reason
    this case exists.
    """
    from custom_components.wemportal.const import CONF_EXPERT_WRITE
    from custom_components.wemportal.models import WemPortalData

    entries = []
    for entry_id in ("e1", "e2"):
        entry = types.SimpleNamespace(
            entry_id=entry_id, options={CONF_EXPERT_WRITE: expert}
        )
        entry.runtime_data = WemPortalData(api=None, coordinator=None)
        if both_unloading or entry_id == "e1":
            entry.runtime_data.begin_unload()
        entries.append(entry)

    removed = []
    hass = types.SimpleNamespace(
        services=types.SimpleNamespace(
            has_service=lambda _domain, _service: True,
            async_remove=lambda domain, service: removed.append(service),
        ),
        config_entries=types.SimpleNamespace(async_entries=lambda _domain: entries),
    )
    return hass, entries, removed


def test_two_entries_unloading_at_once_still_release_the_shared_services():
    """Each one saw the other's runtime_data and concluded somebody was still
    there, so neither took the domain service down.

    Left registered with nothing loaded behind it, the service resolves no
    target and every call fails - and `unloading` is set at the very top of
    the teardown precisely so this window can be seen.
    """
    import custom_components.wemportal as integration
    from custom_components.wemportal import holiday

    hass, entries, removed = _two_entries_being_unloaded()

    integration._async_release_expert_service(hass, entries[0])
    holiday.async_release_holiday_service(hass, entries[0])

    assert len(removed) == 2, (
        f"a shared service was left registered with nothing to serve it: {removed}"
    )


def test_an_entry_that_stays_loaded_keeps_the_shared_services():
    """The control case: releasing on the first unload would take the service
    away from an account that is still running."""
    import custom_components.wemportal as integration
    from custom_components.wemportal import holiday

    hass, entries, removed = _two_entries_being_unloaded(both_unloading=False)

    integration._async_release_expert_service(hass, entries[0])
    holiday.async_release_holiday_service(hass, entries[0])

    assert removed == [], "the loaded account lost the services it still needs"


def test_removing_one_of_two_entries_of_an_account_keeps_the_shared_state():
    """The state is addressed by the ACCOUNT, and two entries can share one.

    Legacy installations with a duplicate entry of the same account are
    deliberately still allowed to load - so removing one of them dropped the
    403 backoff, the auth-failure streak and the once-per-account warning
    markers out from under the entry that stays. The next reload then starts
    polling as though the portal had never refused anything.
    """
    from custom_components.wemportal import models

    models.reset_account_states_for_tests()
    same_account = "Max@example.org"
    kept = types.SimpleNamespace(entry_id="e2", data={"username": same_account.lower()})
    models.account_state(same_account).auth_failures = 2

    hass = types.SimpleNamespace(
        config_entries=types.SimpleNamespace(async_entries=lambda _domain: [kept])
    )
    integration_forget_if_last(
        hass, types.SimpleNamespace(entry_id="e1", data={"username": same_account})
    )

    assert models.account_state(same_account).auth_failures == 2, (
        "the remaining entry lost the account memory the removed one shared"
    )


def test_removing_the_last_entry_of_an_account_does_drop_its_state():
    """The other half - without it, never forgetting would pass just as well
    and the state would outlive the account for the life of the process."""
    from custom_components.wemportal import models

    models.reset_account_states_for_tests()
    models.account_state("solo@example.org").auth_failures = 2
    hass = types.SimpleNamespace(
        config_entries=types.SimpleNamespace(async_entries=lambda _domain: [])
    )

    integration_forget_if_last(
        hass,
        types.SimpleNamespace(entry_id="e1", data={"username": "solo@example.org"}),
    )

    assert models.account_state("solo@example.org").auth_failures == 0


def integration_forget_if_last(hass, config_entry):
    """The production call under test, by its real name."""
    from custom_components.wemportal import coordinator

    coordinator.forget_account_state_if_last_entry(hass, config_entry)


def test_the_web_report_is_for_both_mode_only():
    """Its text says the API half keeps delivering. In pure `web` mode there is
    no API half: the failed scrape is the failed cycle, every entity is
    unavailable, and the repair told the user the opposite. That case already
    reaches the user as the failed cycle it is."""
    api = _api(config={"mode": "web"}, scraper_device_id="0000")
    api.spider_retry_count = wemportalapi.SCRAPE_FAILURES_BEFORE_VALUES_ARE_STALE

    assert api.web_scrape_is_failing(None) is False, (
        "a repair about the API half was raised where there is none"
    )


def test_a_disabled_scraper_device_does_not_keep_the_web_report_standing():
    """The report says the web half has stopped delivering. A device the user
    switched off is not delivering either, and that is not a fault.

    The poll already honours the filter and skips the scrape entirely - so
    the failure count that raised the report can never come down again,
    because only a scrape that WORKS resets it. The repair stood for as long
    as the device stayed off, with no action available that would clear it.
    """
    api = _api(config={"mode": "both"}, scraper_device_id="1234")
    api.spider_retry_count = wemportalapi.SCRAPE_FAILURES_BEFORE_VALUES_ARE_STALE

    assert api.web_scrape_is_failing(None) is True, (
        "the control case never reported a failing scrape at all"
    )
    assert api.web_scrape_is_failing(["1234"]) is True, (
        "an enabled scraper device stopped reporting its own failure"
    )
    assert api.web_scrape_is_failing([]) is False
    assert api.web_scrape_is_failing(["9999"]) is False, (
        "the report stood for a device that is not being polled"
    )


def _read_state(current, options):
    from custom_components.wemportal import expert_writer

    return expert_writer.ExpertParameterState(current, options, {})


def test_a_parameter_whose_range_is_known_is_a_slider_again():
    """Spinner arrows each fire their own write; a slider sends one value.

    The mode was a fixed BOX on the class, correct for the placeholder range
    that spans 200000 - and never taken back once the portal had stated the
    real one. A 10-to-100 parameter therefore kept a box whose arrows each
    waited on a portal write, one click at a time.
    """
    from homeassistant.components.number import NumberMode

    entity = _expert_entity(_api())
    assert entity.mode == NumberMode.BOX, "an unread slot has no range to slide over"

    entity._apply_state(_read_state(35.0, [10.0, 35.0, 100.0]))

    assert entity.mode == NumberMode.AUTO


def test_an_unread_slot_rasters_finely_enough_for_what_the_portal_offers():
    """The placeholder step was 0.5, and the portal offers 0.05.

    Home Assistant does not enforce the step on a service call - it checks
    only min/max - but the input field and the arrows do, and that is the
    way this gets used. So a heating curve of 0.55 could not be typed at a
    slot the portal had not been asked about yet, and the write that would
    have fetched the real step is exactly what the field refused to compose.
    Same trap as the old 0-to-100 range, one order of magnitude finer.

    Values below are measured at the portal: the heating curve runs 0.05 to
    1.50 in 0.05, the frost protection -20.0 to 17.5 in halves.
    """
    entity = _expert_entity(_api())

    for offered in (0.05, 0.55, 1.5, 17.5, -19.5):
        steps = offered / entity.native_step
        assert abs(steps - round(steps)) < 1e-9, (
            f"{offered} is not on the placeholder raster of "
            f"{entity.native_step}, so it cannot be typed before the first read"
        )


def test_a_postback_asks_the_portal_for_a_delta_not_a_whole_page():
    """Two headers decide what the portal sends back.

    Without them it answers a postback with a complete page, and the parser
    behind every expert read and write is handed HTML where it expects a
    Telerik delta. Three call sites spelled the same six headers out; nothing
    checked any of them.
    """
    from custom_components.wemportal import web_postback

    headers = web_postback.ajax_headers("https://www.wemportal.com/Web/Main.aspx")

    assert headers["X-MicrosoftAjax"] == "Delta=true"
    assert headers["X-Requested-With"] == "XMLHttpRequest"
    assert headers["Referer"] == "https://www.wemportal.com/Web/Main.aspx"


def _dialog_html(options, factory_default=None):
    """A parameter dialog offering `options` as (value attribute, label)."""
    rendered = "".join(
        f'<option value="{attribute}"{" selected" if selected else ""}>{label}</option>'
        for attribute, label, selected in options
    )
    delivered = (
        ""
        if factory_default is None
        else f'<span id="ctl00_DialogContent_ltDeliveryStatusData">{factory_default}</span>'
    )
    return (
        "<html><body>"
        f'<select id="ctl00_DialogContent_ddlNewValue">{rendered}</select>'
        f"{delivered}"
        '<input type="hidden" name="__VIEWSTATE" value="vs" />'
        "</body></html>"
    )


def _overview_row(group, name, value, readdata):
    """One panel of the Fachmann overview, carrying one editable row."""
    return f"""
    <div class="RadPanelBar">
      <span id="x_HeaderTemplate_lblHeaderText">{group}</span>
      <table><tr>
        <td><span class="simpleDataName">{name}</span></td>
        <td><span class="simpleDataValue">{value}</span></td>
        <td><input class="EditIcon" type="button" onclick="FnContextMenu_Handler_Ext(
            '', 'entryedit', '', '', 'WwpsParameterDetails.aspx',
            'entityvalue={"A" * 36}&readdata={readdata}');return false;"/></td>
      </tr></table>
    </div>"""


def test_a_parameter_alone_in_its_section_is_offered_by_discovery_too():
    """The portal marks Betriebsart and Heizkennlinie readdata=False.

    Measured across a module: the flag is False on a parameter that stands
    alone in its section and True where several share one. It says how the
    PORTAL opens the dialog, not whether there is one - and reading it as
    "aggregate entry with no value dialog" kept exactly those out of
    discovery. They are among the ones most worth having, and fetched with
    readdata=True they answer with the same dropdown as any other.
    """
    from custom_components.wemportal import expert_writer

    page = (
        "<html><body>"
        + _overview_row("Heizkennlinie", "Heizkennlinie", "0.55", "False")
        + _overview_row("Raumsolltemperatur", "Komfort", "26.5 °C", "True")
        + "</body></html>"
    )

    found = {row["name"] for row in expert_writer.parse_parameter_list(page)}

    assert found == {"Heizkennlinie", "Komfort"}


def test_a_special_value_does_not_drag_the_range_off_the_scale():
    """A special value sits beside the scale, not on it.

    Measured at the portal: the heating curve offers it as 0 among 0.05 to
    1.50, the frost protection as -32768 among -20.0 to 17.5. Requiring EVERY
    label to be a number sent both back to the value attributes - so the frost
    protection published -32768 as its minimum, and the curve 0 to 150 instead
    of 0.05 to 1.50.
    """
    from custom_components.wemportal import expert_writer

    state = expert_writer.WemPortalExpertClient.parse_parameter_form(
        _dialog_html(
            [
                ("-32768", "Aus", False),
                ("-200", "-20.0", False),
                ("-195", "-19.5", True),
                ("175", "17.5", False),
            ]
        )
    )

    assert (state.min_value, state.max_value) == (-20.0, 17.5)
    assert state.current == -19.5
    assert state.post_value_for(-19.5) == "-195"


def test_a_selected_special_value_reads_as_unknown_and_says_why():
    """The portal had "Aus" selected on the heat pump's manual mode.

    A number entity cannot show a word, so the state is unknown - but silently
    unknown is indistinguishable from a failed read, and the portal's own
    wording is the only thing that tells them apart.
    """
    from custom_components.wemportal import expert_writer

    state = expert_writer.WemPortalExpertClient.parse_parameter_form(
        _dialog_html(
            [("-32768", "Aus", True), ("200", "20.0", False), ("680", "68.0", False)]
        )
    )

    assert state.current is None
    assert state.portal_text == "Aus"
    assert (state.min_value, state.max_value) == (20.0, 68.0)


def test_labels_that_are_numbers_win_even_where_the_attributes_are_an_index():
    """The quiet mode offers 0=Aus, 1=80, 2=60, 3=40.

    The attributes are an index and run the other way, so no factor relates
    them to the labels - which is why the mapping is kept per option rather
    than derived. Read by attribute this parameter would be a 1-to-3 slider.
    """
    from custom_components.wemportal import expert_writer

    state = expert_writer.WemPortalExpertClient.parse_parameter_form(
        _dialog_html(
            [
                ("0", "Aus", True),
                ("1", "80", False),
                ("2", "60", False),
                ("3", "40", False),
            ]
        )
    )

    assert sorted(state.options) == [40.0, 60.0, 80.0]
    assert state.post_value_for(80.0) == "1"
    assert state.post_value_for(40.0) == "3"


def test_the_factory_default_is_read_from_the_dialog():
    """The dialog states it beside the dropdown, so it costs no extra request.

    Kept as text: it reads "0.75" on the heating curve but "Aus" on the manual
    mode and "Mittel" on the building type.
    """
    from custom_components.wemportal import expert_writer

    scaled = expert_writer.WemPortalExpertClient.parse_parameter_form(
        _dialog_html(
            [("55", "0.55", True), ("75", "0.75", False)], factory_default="0.75"
        )
    )
    worded = expert_writer.WemPortalExpertClient.parse_parameter_form(
        _dialog_html([("0", "Aus", True), ("1", "Ein", False)], factory_default="Aus")
    )

    assert scaled.factory_default == "0.75"
    assert worded.factory_default == "Aus"


def test_the_dialog_wording_reaches_the_entity_that_has_to_show_it():
    """Read out of the form and published on the entity are two steps.

    Only the first was ever asked. The second is what the user sees, and it
    carries the whole answer where a special value is selected: the state
    goes unknown because a number cannot hold "Aus", and unknown without the
    wording beside it is indistinguishable from a read that simply failed.
    """
    from custom_components.wemportal import expert_writer

    state = expert_writer.WemPortalExpertClient.parse_parameter_form(
        _dialog_html(
            [("-32768", "Aus", True), ("200", "20.0", False), ("680", "68.0", False)],
            factory_default="20.0",
        )
    )
    entity = _expert_entity(_api())

    entity._apply_state(state)

    assert entity.native_value is None, "a word was published as a number"
    assert entity.extra_state_attributes == {
        "portal_value": "Aus",
        "factory_default": "20.0",
    }


def test_a_scaled_parameter_reads_as_the_portal_shows_it_not_ten_times_over():
    """The portal offers 1.5 as the string "15", and only the string was read.

    A parameter whose form said 1.0 to 30.0 in halves was published as 10 to
    300 in fives, so the value copied from the portal went in ten times too
    small - at a heating parameter. The same installation's parameter list,
    which reads the label, disagreed with the entity about the same parameter.
    """
    from custom_components.wemportal import expert_writer

    state = expert_writer.WemPortalExpertClient.parse_parameter_form(
        _dialog_html([("10", "1.0", False), ("15", "1.5", True), ("20", "2.0", False)])
    )

    assert state.current == 1.5
    assert (state.min_value, state.max_value) == (1.0, 2.0)
    assert state.step == 0.5
    assert state.post_value_for(1.5) == "15", "the form takes back its own string"


def test_a_parameter_whose_label_matches_its_value_is_unchanged():
    """The common case, and the one that must not move: both columns agree."""
    from custom_components.wemportal import expert_writer

    state = expert_writer.WemPortalExpertClient.parse_parameter_form(
        _dialog_html([("10", "10", False), ("11", "11", True), ("12", "12", False)])
    )

    assert state.current == 11.0
    assert (state.min_value, state.max_value) == (10.0, 12.0)
    assert state.post_value_for(11.0) == "11"


def test_a_dropdown_whose_labels_are_words_falls_back_to_its_values():
    """An enum labels its options "Aus"/"Auto", where the attribute is the
    only number there is. Taking labels then would leave no range at all."""
    from custom_components.wemportal import expert_writer

    state = expert_writer.WemPortalExpertClient.parse_parameter_form(
        _dialog_html([("0", "Aus", True), ("1", "Auto", False)])
    )

    assert state.current == 0.0
    assert state.options == [0.0, 1.0]


class _WrittenResponse:
    """The portal's answer to a write postback."""

    status_code = 200
    text = "<html><body>ok</body></html>"
    url = "https://www.wemportal.com/Web/UControls/Weishaupt/ExpertParameter.aspx"


def _recording_write_client(monkeypatch, dialogs):
    """A client that records what it posts, answering with `dialogs` in turn.

    `dialogs` are option lists as _dialog_html takes them: the form before the
    write, then the one the verify re-reads.
    """
    from custom_components.wemportal import expert_writer

    sent = {}

    class _Session:
        def post(self, *_args, **kwargs):
            sent.update(kwargs.get("data") or {})
            return _WrittenResponse()

        def close(self):
            pass

    forms = iter(
        [
            expert_writer.WemPortalExpertClient.parse_parameter_form(
                _dialog_html(options)
            )
            for options in dialogs
        ]
    )
    client = expert_writer.WemPortalExpertClient("user@example.org", "pw")
    client.session = _Session()
    monkeypatch.setattr(client, "_login", lambda: None)
    monkeypatch.setattr(client, "_fetch_form", lambda *_a, **_k: next(forms))
    return client, sent


def test_a_scaled_parameter_posts_the_string_the_form_offered(monkeypatch):
    """The one line where a number reaches the heating system.

    Rebuilding the string from the float posts "1.5" where the form expects
    "15" - the portal answers that with the value unchanged, and the write is
    reported as refused. Every test of this path mocked write_parameter out,
    so nothing watched what was actually sent.
    """
    client, sent = _recording_write_client(
        monkeypatch,
        [
            [("10", "1.0", True), ("15", "1.5", False)],
            [("10", "1.0", False), ("15", "1.5", True)],
        ],
    )

    client.write_parameter("A" * 36, 1.5)

    assert sent["ctl00$DialogContent$ddlNewValue"] == "15"


def test_a_parameter_made_only_of_words_takes_the_word_it_shows(monkeypatch):
    """A dropdown with no numeric label - an operating mode - is read by its
    posted index, so the entity shows a number the portal never displays.
    The word was the one way to name a setting without knowing that index,
    and the action refused it: no option sat beside the scale, so it offered
    "no non-numeric option" for a parameter that has nothing else."""
    client, sent = _recording_write_client(
        monkeypatch,
        [
            [("0", "Automatik", True), ("1", "Party 2.5 h", False)],
            [("0", "Automatik", False), ("1", "Party 2.5 h", True)],
        ],
    )

    try:
        client.write_parameter("A" * 36, "party 2.5 h")
    except exceptions.ValueNotOffered as refused:
        pytest.fail(f"the word the portal shows was refused: {refused}")

    assert sent["ctl00$DialogContent$ddlNewValue"] == "1"


def test_an_abort_during_the_verify_does_not_deny_a_write_that_happened(monkeypatch):
    """The gates are asked before every request, the verify's read included.

    A teardown landing in that window - between the postback the heating
    system has already taken and the read that confirms it - raised the same
    abort as one raised before the write, wording and all: "stopped before
    the write reached the portal". That denies a change that is in the device,
    and tells whoever asked for it to do it again.
    """
    client, sent = _recording_write_client(
        monkeypatch, [[("10", "1.0", True), ("15", "1.5", False)]]
    )
    reading_the_form = client._fetch_form
    reads = []

    def fetch_form(*args, **kwargs):
        reads.append(1)
        if len(reads) == 1:
            return reading_the_form(*args, **kwargs)
        raise exceptions.ExpertOperationAborted("The configuration was removed")

    monkeypatch.setattr(client, "_fetch_form", fetch_form)

    with pytest.raises(exceptions.ExpertOperationAborted) as aborted:
        client.write_parameter("A" * 36, 1.5)

    assert sent["ctl00$DialogContent$ddlNewValue"] == "15", (
        "the write never went out, so this test proves nothing about what "
        "happens after it"
    )
    assert "posted and the portal answered" in str(aborted.value), (
        f"a write the portal took was reported as if it had not gone out: "
        f"{aborted.value}"
    )


def test_a_word_write_not_taken_by_the_portal_is_reported_as_refused(monkeypatch):
    """The verify step must compare the WORD the dialog shows.

    On a special write the numeric side is None on BOTH ends - `current` is
    empty by design, and there is no expected number - so a comparison that
    falls back to numbers confirms anything: None == None. The only real
    evidence is the wording, and a dialog still showing the other word means
    the portal did not take the write.
    """
    still_on_ein = [
        ("-32768", "Aus", False),
        ("-1", "Ein", True),
        ("200", "20.0", False),
    ]
    client, _sent = _recording_write_client(monkeypatch, [still_on_ein, still_on_ein])

    with pytest.raises(
        exceptions.ParameterWriteError, match="not confirmed"
    ) as excinfo:
        client.write_parameter("A" * 36, "Aus")
    # The portal kept the old value: its failure, not a wrong request.
    assert not isinstance(excinfo.value, exceptions.ValueNotOffered)


def test_a_german_decimal_reaches_the_write_as_the_number_it_means(monkeypatch):
    """The dialog itself accepts "1,5"; the service refused the same spelling.

    A value typed into the service field arrives as text when it does not
    parse as a float - which "0,55" does not, while the German UI everywhere
    else writes exactly that. It then failed the option check although 0.55
    is on the list. Both spellings go through the one shared parser now.
    """
    client, sent = _recording_write_client(
        monkeypatch,
        [
            [("55", "0.55", False), ("75", "0.75", True)],
            [("55", "0.55", True), ("75", "0.75", False)],
        ],
    )

    client.write_parameter("A" * 36, "0,55")

    assert sent["ctl00$DialogContent$ddlNewValue"] == "55"


def test_a_special_value_can_be_written_by_the_word_the_portal_shows(monkeypatch):
    """ "Aus" is a real setting that no route could reach.

    It sits beside the scale rather than on it, so the number entity cannot
    offer it and Home Assistant refuses it against the published range. The
    admin service goes around that check - but the write itself took a float,
    so the one route that could have reached the value did not either.

    Typed in lower case on purpose: the word comes from a human copying what
    the portal displays, and "aus" failing where "Aus" works would be a puzzle
    with no clue in it.
    """
    off_selected = [("-32768", "Aus", True), ("200", "20.0", False)]
    client, sent = _recording_write_client(
        monkeypatch,
        [[("-32768", "Aus", False), ("200", "20.0", True)], off_selected],
    )

    client.write_parameter("A" * 36, "aus")

    assert sent["ctl00$DialogContent$ddlNewValue"] == "-32768", (
        "the word was not translated into the token the form expects back"
    )


def test_a_refused_value_carries_the_range_that_refused_it(monkeypatch):
    """The refusal is the one failure that knows what the portal offers.

    An entity holding a stale range is exactly the caller that lands here, so
    reporting the failure and dropping the freshly read form leaves it stuck:
    Home Assistant checks the published range before this integration is
    asked, and the value that would be accepted is outside it.
    """
    from custom_components.wemportal import expert_writer
    from custom_components.wemportal.exceptions import ParameterWriteError

    client = expert_writer.WemPortalExpertClient("user@example.org", "pw")
    form = expert_writer.WemPortalExpertClient.parse_parameter_form(
        _dialog_html([("10", "1.0", True), ("15", "1.5", False)])
    )
    monkeypatch.setattr(client, "_login", lambda: None)
    monkeypatch.setattr(client, "_fetch_form", lambda *_a, **_k: form)

    with pytest.raises(ParameterWriteError) as excinfo:
        client.write_parameter("A" * 36, 50.0)

    assert isinstance(excinfo.value, exceptions.ValueNotOffered), (
        "a value the form does not offer is the request's fault, not the portal's"
    )
    assert excinfo.value.state is not None, "the refusal threw the form away"
    assert excinfo.value.state.max_value == 1.5


class _DialogNotReady:
    """A parameter dialog whose dropdown has not been filled in yet."""

    status_code = 200
    text = "<html><body>not ready</body></html>"
    url = "https://www.wemportal.com/Web/UControls/Weishaupt/ExpertParameter.aspx"


def _expert_login_session(monkeypatch, post_body, on_get=None):
    """A session for _full_login: a healthy form, then `post_body`."""
    from custom_components.wemportal import expert_writer

    posts = []

    class _Response:
        status_code = 200
        url = "https://www.wemportal.com/Web/Login.aspx"

        def __init__(self, text):
            self.text = text

    class _Session:
        def get(self, *_args, **_kwargs):
            if on_get is not None:
                on_get()
            return _Response(NORMAL_LOGIN_PAGE)

        def post(self, *_args, **_kwargs):
            posts.append(True)
            return _Response(post_body)

    monkeypatch.setattr(expert_writer.requests, "Session", lambda **_k: _Session())
    return posts


def test_a_fresh_login_stops_between_its_two_requests(monkeypatch):
    """The gate is asked before the login, and the login is two requests.

    An unload arriving while the first is in flight was not noticed until the
    whole sequence had run, so the credentials went out to a portal on behalf
    of a configuration that no longer existed - the one request in this module
    most worth not making.
    """
    from custom_components.wemportal import expert_writer
    from custom_components.wemportal.exceptions import ExpertOperationAborted

    torn_down = []

    def abort_check():
        if torn_down:
            raise ExpertOperationAborted("the entry is being unloaded")

    posts = _expert_login_session(
        monkeypatch, NORMAL_LOGIN_PAGE, on_get=lambda: torn_down.append(True)
    )
    client = expert_writer.WemPortalExpertClient(
        "user@example.org", "secret", abort_check=abort_check
    )

    with pytest.raises(ExpertOperationAborted):
        client._full_login()

    assert posts == [], "the credentials went out after the entry had gone away"


def test_a_login_that_succeeded_does_not_navigate_on_after_a_teardown(monkeypatch):
    """The gate closed after the login POST, before the navigation.

    _establish_context runs straight after the POST and opened with an
    unguarded GET, so an unload arriving during the credential exchange was
    answered with one more authenticated request. The write itself was never
    at risk - this is about not talking to the portal on behalf of a
    configuration that is gone.
    """
    from custom_components.wemportal import expert_writer
    from custom_components.wemportal.exceptions import ExpertOperationAborted

    torn_down = []

    def abort_check():
        if torn_down:
            raise ExpertOperationAborted("the entry is being unloaded")

    gets = []

    class _Response:
        status_code = 200
        url = "https://www.wemportal.com/Web/Login.aspx"

        def __init__(self, text):
            self.text = text

    class _Session:
        def get(self, *_args, **_kwargs):
            gets.append(True)
            return _Response(NORMAL_LOGIN_PAGE)

        def post(self, *_args, **_kwargs):
            # The unload lands while the credentials are on the wire.
            torn_down.append(True)
            return _Response(
                f"<html><body><div id='{WEB_LOGGED_IN_MARKER}'></div></body></html>"
            )

    monkeypatch.setattr(expert_writer.requests, "Session", lambda **_k: _Session())
    client = expert_writer.WemPortalExpertClient(
        "user@example.org", "secret", abort_check=abort_check
    )

    with pytest.raises(ExpertOperationAborted):
        client._full_login()

    assert gets == [True], "the navigation went on after the entry had gone away"


def test_an_expert_login_page_without_its_form_is_not_blamed_on_the_password(
    monkeypatch,
):
    """The third half of a repair that was documented as having two.

    The scraper raises ServerError where the login page comes back without
    the fields the password would be sent WITH, and its comment says why:
    nothing about the credentials has been established at that point, and
    calling it an auth failure feeds a counter that ends in a reauth prompt.
    That comment closes with "this was the half of it that got left behind"
    - meaning the transport one. There were three: the expert client still
    called it AuthError. Found by comparing the two clients' shapes, not by
    reading either of them.
    """
    from custom_components.wemportal import expert_writer

    class _Response:
        status_code = 200
        url = "https://www.wemportal.com/Web/Login.aspx"
        text = "<html><body>the portal served something else</body></html>"

    class _Session:
        def get(self, *_args, **_kwargs):
            return _Response()

        def post(self, *_args, **_kwargs):
            raise AssertionError("the password went to a page with no form")

    monkeypatch.setattr(expert_writer.requests, "Session", lambda **_k: _Session())
    client = expert_writer.WemPortalExpertClient("user@example.org", "secret")

    with pytest.raises(exceptions.ServerError):
        client._full_login()


def test_a_portal_error_page_on_the_expert_login_url_is_not_a_wrong_password(
    monkeypatch,
):
    """The same URL-only test the scraper had, in the other client.

    Found by a test for something else: the gate check below could not reach
    its own subject because the login classified an error page as refused
    credentials first.
    """
    from custom_components.wemportal import expert_writer

    _expert_login_session(
        monkeypatch, "<html><body>Service temporarily busy</body></html>"
    )
    client = expert_writer.WemPortalExpertClient("user@example.org", "secret")

    with pytest.raises(exceptions.ServerError):
        client._full_login()


def test_the_expert_login_form_coming_back_is_still_a_wrong_password(monkeypatch):
    """The counter-test: the form means the credentials really were refused."""
    from custom_components.wemportal import expert_writer

    _expert_login_session(monkeypatch, NORMAL_LOGIN_PAGE)
    client = expert_writer.WemPortalExpertClient("user@example.org", "secret")

    with pytest.raises(exceptions.AuthError):
        client._full_login()


def test_maintenance_answering_the_expert_login_post_is_not_a_wrong_password(
    monkeypatch,
):
    """The same gap the scraper had, in the other client.

    Its login GET checks for the maintenance notice; the answer to the
    credential POST did not, and a response on the login URL is what counts
    as "the portal rejected these credentials". Announced downtime therefore
    read as a wrong password here too.
    """
    from custom_components.wemportal import expert_writer

    _expert_login_session(monkeypatch, MAINTENANCE_PAGE)
    client = expert_writer.WemPortalExpertClient("user@example.org", "secret")

    with pytest.raises(exceptions.PortalMaintenanceError):
        client._full_login()


def test_a_batch_read_stops_rather_than_noting_a_failure_per_id():
    """An abort is not "this parameter could not be read".

    read_many catches per id so one bad parameter does not lose the others,
    which is right - but the teardown is not about a parameter. Recorded as
    one, the loop carried on to the next id and the next, each opening more
    portal navigation for a configuration that is already gone, and handed
    back a result full of None as though the reads had simply failed.
    """
    from custom_components.wemportal import expert_writer
    from custom_components.wemportal.exceptions import ExpertOperationAborted

    client = expert_writer.WemPortalExpertClient("user@example.org", "secret")
    client._login = lambda: None
    client.close = lambda: None
    attempted = []

    def gone(entityvalue):
        attempted.append(entityvalue)
        raise ExpertOperationAborted("the entry is being unloaded")

    client._fetch_form = gone

    with pytest.raises(ExpertOperationAborted):
        client.read_many(["A" * 36, "B" * 36, "C" * 36])

    assert len(attempted) == 1, "it kept reading after the entry had gone away"


def test_a_form_retry_stops_when_the_entry_went_away_meanwhile(monkeypatch):
    """The abort gate has to be inside the retry loop, not only around it.

    Reading one parameter can take four attempts with a three-second pause
    and a live-value postback between them. The gate was checked before the
    login and between parameters, so a teardown landing inside those attempts
    was not noticed until the whole sequence had finished - the executor kept
    navigating the portal with the credentials of an entry that was gone.
    """
    from custom_components.wemportal import expert_writer
    from custom_components.wemportal.exceptions import ExpertOperationAborted

    torn_down = []

    def abort_check():
        if torn_down:
            raise ExpertOperationAborted("the entry is being unloaded")

    requests = []

    class _Session:
        def get(self, *_args, **_kwargs):
            requests.append(1)
            # The unload lands while this request is in flight.
            torn_down.append(True)
            return _DialogNotReady()

    client = expert_writer.WemPortalExpertClient(
        "user@example.org", "secret", abort_check=abort_check
    )
    client.session = _Session()
    client._poll_live_values_once = lambda: None
    monkeypatch.setattr(expert_writer.time, "sleep", lambda _seconds: None)

    with pytest.raises(ExpertOperationAborted):
        client._fetch_form("A" * 36)

    assert len(requests) == 1, (
        "a second request went to the portal after the entry was torn down"
    )


def test_a_slot_that_has_never_been_read_forbids_nothing():
    """Made-up bounds do not just mislabel - they lock the parameter out.

    Home Assistant validates against the published range BEFORE the
    integration is asked (components/number: it raises ServiceValidationError
    and never calls async_set_native_value). So a slot still showing the
    assumed 0-100 refuses a perfectly valid 350 - and the write that would
    have fetched the real range is exactly what it refuses. With the hourly
    read off by default, and nothing restored on a fresh install, that is
    permanent.

    The bounds cannot be right before the portal has been asked. They can
    stop being wrong: whatever the entity claims here must not exclude a
    value the portal might accept. What the portal will NOT accept is caught
    where it is actually known - write_parameter checks the value against the
    form's own option list and refuses with a message naming it.
    """
    entity = _expert_entity(_api())

    for plausible in (-40.0, 0.5, 350.0, 1440.0):
        assert entity.native_min_value <= plausible <= entity.native_max_value, (
            f"{plausible} is refused before the portal is ever asked"
        )


def test_a_slot_that_has_never_been_read_allows_a_half_step():
    """Same defect in the other axis: a step of 1 makes every half-value
    unreachable from the UI, including on the parameters that have them."""
    entity = _expert_entity(_api())

    assert entity.native_step <= 0.5


def test_a_read_replaces_the_placeholder_bounds_with_real_ones():
    """The counter-test: the wide range is a placeholder, not a new default.
    Once the portal has said what it accepts, that is what shows."""
    entity = _expert_entity(_api())
    entity.async_write_ha_state = lambda: None

    entity.apply_read_state(_read_state(21.5, [20.0, 20.5, 21.0, 21.5, 22.0]))

    assert entity.native_min_value == 20.0
    assert entity.native_max_value == 22.0
    assert entity.native_step == 0.5


def test_an_expert_parameter_does_not_claim_to_be_a_percentage():
    """Every slot was modelled as a percentage. The portal says no such thing
    - the edit form carries a list of allowed values and no unit at all - so
    a flow temperature, a curve slope and a delay all read as `%`, and Home
    Assistant records their history under that unit."""
    entity = _expert_entity(_api())

    assert entity.native_unit_of_measurement is None, (
        "a unit the portal never sent is still being published"
    )


def test_a_half_step_parameter_is_not_forced_to_whole_numbers():
    """Step was fixed at 1, so a parameter the portal offers in halves could
    only be set to half of its values - the other half was unreachable from
    the UI.

    Half-steps are also what an unread slot now carries as its placeholder,
    so this passes whether or not the step was derived. It stays as the
    statement of intent; the tests that actually pin the derivation are the
    two below, which assert steps the placeholder cannot produce.
    """
    entity = _expert_entity(_api())
    entity.async_write_ha_state = lambda: None

    entity.apply_read_state(_read_state(21.5, [20.0, 20.5, 21.0, 21.5, 22.0]))

    assert entity.native_step == 0.5, (
        "the step is still the assumed 1, so half-step values cannot be set"
    )


def test_the_step_of_a_whole_number_parameter_stays_whole():
    """The counter-test: deriving the step must not turn every parameter into
    a half-step one."""
    entity = _expert_entity(_api())
    entity.async_write_ha_state = lambda: None

    entity.apply_read_state(_read_state(60.0, [40.0, 50.0, 60.0, 70.0]))

    assert entity.native_step == 10.0


def test_an_unevenly_spaced_option_list_takes_its_smallest_gap():
    """The closest pair decides, not the first one.

    A step larger than the true one makes the values in between unreachable
    from the UI, which is the failure this is here to avoid; a smaller one
    only offers a value the portal then rejects, which the write path already
    checks against the form's own option list.
    """
    entity = _expert_entity(_api())
    entity.async_write_ha_state = lambda: None

    # 0.25 rather than 0.5: 0.5 is the placeholder step a slot carries before
    # it has been read, so a test asserting it cannot tell a derived step from
    # a derivation that never ran. Two mutations survived on exactly that.
    entity.apply_read_state(_read_state(30.0, [0.0, 10.0, 20.0, 20.25, 30.0]))

    assert entity.native_step == 0.25


def test_a_number_addresses_the_scale_even_where_an_option_has_no_word():
    """An option beside the scale with no label is keyed by its token, and
    a token can look like a number: 0.5 matched it as a word and wrote that
    option instead of the 0.5 on the scale."""
    from custom_components.wemportal.expert_writer import (
        ExpertParameterState,
        WemPortalExpertClient,
    )

    state = ExpertParameterState(
        0.0, [0.0, 0.5, 1.0], {}, post_values={0.5: "5"}, special_values={"0.5": "-1"}
    )

    token, word, number = WemPortalExpertClient._requested_option(state, 0.5)

    assert (token, word, number) == ("5", None, 0.5)


def test_a_word_two_options_answer_to_is_refused_rather_than_guessed():
    """Matched case-insensitively, a word the dialog shows twice in two
    spellings picked whichever came first - and the write then verified
    against that one, so the wrong setting read back as confirmed. The exact
    spelling still names its own option."""
    from custom_components.wemportal.exceptions import ValueNotOffered
    from custom_components.wemportal.expert_writer import (
        ExpertParameterState,
        WemPortalExpertClient,
    )

    state = ExpertParameterState(
        0.0, [0.0, 1.0], {}, special_values={"Aus": "-1", "AUS": "-2"}
    )

    assert WemPortalExpertClient._requested_option(state, "AUS") == ("-2", "AUS", None)
    with pytest.raises(ValueNotOffered):
        WemPortalExpertClient._requested_option(state, "aus")


def _heating_curve_options():
    """A heating curve as the portal offers it: 0 to 2, 0.05 apart."""
    return [round(index * 0.05, 10) for index in range(41)]


def test_a_fractional_step_is_the_gap_and_not_the_float_noise_of_it():
    """The step is a SUBTRACTION of two parsed labels, so it carries the
    noise of both: 0.05 came out as 0.04999999999999982.

    That number is what the entity publishes and what a UI then builds its
    grid from, so the grid it produces cannot land on the option list it was
    derived from - see the test below for what that costs.
    """
    entity = _expert_entity(_api())
    entity.async_write_ha_state = lambda: None

    entity.apply_read_state(_read_state(1.0, _heating_curve_options()))

    assert entity.native_step == 0.05, (
        f"the published step is {entity.native_step!r}, which no value on the "
        "portal's own list is a multiple of"
    )


def test_every_value_the_grid_produces_is_one_the_write_path_takes():
    """The two halves have to agree, and they did not.

    A number entity's value comes off a grid of min + n * step, and the write
    path matched it against the option list with `in` - an exact float
    comparison. 40 of the 41 values a 0.05-step curve can be set to were
    refused as "not allowed", naming a range that contains them.
    """
    from custom_components.wemportal.expert_writer import WemPortalExpertClient

    options = _heating_curve_options()
    state = _read_state(1.0, options)
    refused = []
    for index in range(len(options)):
        from_the_grid = min(options) + index * 0.05
        try:
            WemPortalExpertClient._requested_option(state, from_the_grid)
        except Exception:  # noqa: BLE001 - any refusal is the failure here
            refused.append(from_the_grid)

    assert not refused, (
        f"{len(refused)} of {len(options)} settable values were refused, "
        f"starting at {refused[:3]}"
    )


def test_a_value_between_two_options_is_still_refused():
    """The counter-test: the tolerance is for float noise, not for values the
    device does not offer. Snapping 0.07 to 0.05 would write something other
    than what was asked for - on a heating system."""
    from custom_components.wemportal.expert_writer import WemPortalExpertClient

    state = _read_state(1.0, _heating_curve_options())

    with pytest.raises(exceptions.ParameterWriteError):
        WemPortalExpertClient._requested_option(state, 0.07)


def test_a_single_option_leaves_the_step_alone():
    """One option gives nothing to measure a step from. Guessing from a list
    of one would be the same mistake in a new place."""
    entity = _expert_entity(_api())
    entity.async_write_ha_state = lambda: None
    before = entity.native_step

    entity.apply_read_state(_read_state(5.0, [5.0]))

    assert entity.native_step == before


def test_restore_brings_back_the_value_and_never_the_bounds():
    """A stored range is a copy of a reading that no longer exists.

    Home Assistant validates a write against the PUBLISHED bounds before
    this integration is asked, and a heating parameter's limits can depend
    on other settings - so a range restored from last month can exclude
    exactly the value whose write would have fetched the current one. The
    in-session refusal correction cannot reach that case: it needs the
    write to arrive, and where old and new range do not overlap, it never
    does. The placeholders exclude nothing; the price is a typing box
    instead of a slider until the portal has answered once, and the price
    is documented.
    """
    from homeassistant.components.number import NumberMode

    from custom_components.wemportal import expert_number

    entity = _expert_entity(_api())

    entity._restore_from(
        types.SimpleNamespace(
            native_value=350.0,
            native_min_value=200.0,
            native_max_value=800.0,
            native_step=10.0,
        )
    )

    assert entity.native_value == 350.0, "the stored value is the one thing to keep"
    assert entity.native_min_value == -expert_number.EXPERT_UNKNOWN_BOUND, (
        "a stored range came back and can lock out the correcting write"
    )
    assert entity.native_max_value == expert_number.EXPERT_UNKNOWN_BOUND
    assert entity.native_step == expert_number.EXPERT_UNKNOWN_STEP
    assert entity.mode == NumberMode.BOX, (
        "a slider over placeholder bounds spans 200000 - it must be a box"
    )


def test_a_slot_with_no_stored_value_stays_on_the_placeholders():
    """RestoreNumber persists bounds with or without a value, so a slot that
    was never read still has the pre-placeholder 0/100/1 on disk. Nothing of
    that may come back - there is no reading it could belong to."""
    from custom_components.wemportal import expert_number

    entity = _expert_entity(_api())

    entity._restore_from(
        types.SimpleNamespace(
            native_value=None,
            native_min_value=0,
            native_max_value=100,
            native_step=1,
        )
    )

    assert entity.native_value is None
    assert entity.native_min_value == -expert_number.EXPERT_UNKNOWN_BOUND
    assert entity.native_max_value == expert_number.EXPERT_UNKNOWN_BOUND


def test_entity_write_uses_the_expert_gate_not_the_global_one():
    """A rejected slider write must back off the EXPERT path only.

    This call site kept the GLOBAL cooldown when the expert-only backoff was
    introduced, so one rejected write paused all sensor polling - the very
    behaviour the expert backoff exists to end. The service and the auto-poll
    were converted; this one was missed and no test noticed.
    """
    api = _api()
    entity = _expert_entity(api)

    assert entity._cooldown_activate() == api.activate_expert_cooldown
    assert entity._cooldown_activate() != api._activate_cooldown
    assert entity._cooldown_check() == api.check_expert_cooldown
    assert entity._cooldown_check() != api.check_cooldown


def test_entity_write_reuses_the_shared_session_cache():
    """Without the shared jar every slider write performs a full login -
    the request the portal rejects most readily."""
    api = _api()
    api.expert_cookies = {"cookies": {"ASP.NET_SessionId": "abc"}, "saved_at": 1.0}
    entity = _expert_entity(api)

    assert entity._cookie_jar() is api.expert_cookies


def test_expert_accessors_degrade_safely_without_a_store():
    """During unload the entry store is gone; the accessors must return None
    rather than raise."""
    from custom_components.wemportal import expert_number

    # No runtime_data at all: exactly what an unloaded entry looks like.
    entry = types.SimpleNamespace(entry_id="gone", data={}, options={})
    entity = expert_number.WemPortalExpertNumber(entry, "slot", "B" * 36)
    entity.hass = types.SimpleNamespace(data={})

    assert entity._cookie_jar() is None
    assert entity._cooldown_check() is None
    assert entity._cooldown_activate() is None


def test_the_constructor_restores_the_state_that_was_persisted():
    """What the constructor arguments are still for, now that nothing swaps.

    Recovery stopped rebuilding the api object - it resets the transport in
    place (see the classification tests at the end of this file). These
    arguments survive a different boundary: Home Assistant restarts, where
    setup rebuilds the api from what the coordinator persisted. The cached
    modules and the stable scraper device id come back through them; an
    active backoff comes back without one, from outside the object. All
    three have to, or the first cycle after a reload hits the portal as if
    nothing had happened.

    Note what this does NOT show: it builds the second object itself, so it
    proves the arguments are applied, not that any caller passes them. That
    caller is covered by the e2e setup tests.
    """
    old = _api(cached_modules=CACHED_MODULES, scraper_device_id="0000")
    old._activate_cooldown("a test 403")
    old.activate_expert_cooldown()
    old.expert_cookies = {"cookies": {"ASP.NET_SessionId": "keep-me"}, "saved_at": 1.0}

    new = WemPortalApi(
        "user@example.org",
        "secret",
        cached_modules=old.modules,
        scraper_device_id=old.scraper_device_id,
    )
    new.expert_cookies = old.expert_cookies

    with pytest.raises(exceptions.ForbiddenError):
        new.check_cooldown()
    with pytest.raises(exceptions.ForbiddenError):
        new.check_expert_cooldown()
    assert new.expert_cookies == old.expert_cookies
    assert new.modules == CACHED_MODULES
    assert new.scraper_device_id == "0000"


def test_api_lock_wait_is_bounded(monkeypatch):
    """A poll whose await timed out keeps its executor thread - and the lock.

    An unbounded acquire parked the next operation behind it indefinitely,
    with no feedback at all. It must fail with a message instead.
    """
    # Shorten the wait: the point is that it is BOUNDED, not that it is 30s.
    monkeypatch.setattr(wemportalapi, "API_LOCK_TIMEOUT_SECONDS", 0.05)
    api = _api()
    api._api_lock.acquire()
    try:
        with pytest.raises(exceptions.ApiBusyError, match="free"):
            api._acquire_api_lock("test")
    finally:
        api._api_lock.release()


def test_api_lock_is_released_after_a_failing_poll():
    """The bounded acquire replaced a `with` block - the release must still
    happen on the error path, or the next cycle blocks forever."""
    api = _api()

    def boom(*_args, **_kwargs):
        raise exceptions.WemPortalError("portal down")

    api._fetch_data = boom
    with pytest.raises(exceptions.WemPortalError):
        api.fetch_data()

    # Free again: acquiring must succeed immediately.
    assert api._api_lock.acquire(blocking=False)
    api._api_lock.release()


class _Clock:
    """A monotonic clock the test moves by hand.

    Real elapsed time would make the deadline tests race their own runtime;
    what they assert is which INSTANT the budget is measured from, and that
    is only checkable when the test owns the clock.
    """

    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


def test_a_cycle_out_of_time_makes_no_further_request(monkeypatch):
    """The worker stops itself rather than spending another request.

    asyncio.timeout cancels the coordinator's await, never the executor
    thread: an overrunning cycle used to run on to completion, holding the
    shared lock and still spending requests at a portal that counts them per
    IP, long after Home Assistant had given up on the answer.
    """
    api = _api()
    session = RecordingSession()
    api.session = session
    api._deadline = time.monotonic() - 1

    with pytest.raises(exceptions.PollDeadlineExceeded, match="budget"):
        api.make_api_call(url="https://example.invalid/data", do_retry=False)

    assert session.post_kwargs is None, "a request was sent after the deadline"


def test_a_sub_second_budget_is_rechecked_after_the_courtesy_sleep(monkeypatch):
    """The deadline was checked BEFORE the one-second courtesy sleep. A budget
    under a second passed the check, the sleep carried the cycle past the
    deadline, and the request fired anyway - a portal request of up to
    API_REQUEST_TIMEOUT_SECONDS on a cycle already out of time. The deadline
    has to be re-read after the sleep, right before the send.

    A hand-moved clock whose sleep advances it makes this deterministic; the
    autouse no-op sleep would leave the budget untouched and prove nothing.
    """
    clock = _Clock(now=1000.0)

    def advancing_sleep(seconds):
        clock.now += seconds

    monkeypatch.setattr(time, "monotonic", clock)
    monkeypatch.setattr(time, "sleep", advancing_sleep)

    api = _api()
    session = RecordingSession()
    api.session = session
    api._deadline = clock.now + 0.5  # half a second of budget left

    with pytest.raises(exceptions.PollDeadlineExceeded, match="budget"):
        api.make_api_call(
            url="https://example.invalid/data", data={"x": "1"}, do_retry=False
        )

    assert session.post_kwargs is None, (
        "the one-second sleep spent a sub-second budget, then the request "
        "was sent past the deadline"
    )


def test_a_login_without_budget_left_sends_nothing(monkeypatch):
    """The login is a request too, and the one most worth not sending late.

    make_api_call asks the deadline before every call, so the ordinary poll
    traffic was covered. api_login is reached without going through it - from
    _ensure_api_session after a long wait for the lock, and again on the
    reauth retry after a request came back expired - and it only asked the
    cooldown. A cycle with nothing left could still start a fresh login and
    run past the coordinator's timeout holding the lock, which is the whole
    thing the deadline exists to stop.
    """
    api = _api()
    session = RecordingSession()
    monkeypatch.setattr(real_requests, "Session", lambda: session)
    api._deadline = time.monotonic() - 1

    with pytest.raises(exceptions.PollDeadlineExceeded):
        api.api_login()

    assert session.post_kwargs is None, "credentials went out after the deadline"


def test_a_login_outside_a_poll_is_not_deadlined(monkeypatch):
    """The counter-test. The config flow and the reauth flow call api_login
    directly, with a user waiting and no cycle behind it - there is no budget
    to be out of, and refusing there would break setup."""
    api = _api()
    session = RecordingSession()
    monkeypatch.setattr(real_requests, "Session", lambda: session)

    api.api_login()

    assert api.valid_login is True


def test_the_scrape_is_not_started_without_budget_left():
    """The scrape has its own session and never passes through
    make_api_call, so the cycle's deadline has to be checked here too. It is
    also the most expensive thing a cycle does - starting one with no budget
    left guarantees it is abandoned half-way."""
    api = _api()
    api._deadline = time.monotonic() - 1

    with pytest.raises(exceptions.PollDeadlineExceeded, match="budget"):
        api.fetch_webscraping_data()

    assert api._scraper is None, "the scraper was built despite no budget left"


def test_the_deadline_counts_the_wait_for_the_lock(monkeypatch):
    """The budget starts when fetch_data is ENTERED, not when it finally
    gets the lock.

    A cycle that spent its whole budget queueing has nothing left to spend at
    the portal - it would only be cut off mid-request. Measuring from the
    acquire instead would let a pile-up of queued cycles each claim a full
    budget of their own, which is the situation this exists to end.
    """
    api = _api()
    clock = _Clock()
    monkeypatch.setattr(wemportalapi.time, "monotonic", clock)
    monkeypatch.setattr(wemportalapi, "POLL_DEADLINE_SECONDS", 100)

    def slow_acquire(_what):
        clock.now += 90  # queued behind a running operation
        api._api_lock.acquire()

    seen = {}

    def record(*_args, **_kwargs):
        seen["deadline"] = api._deadline
        return {}

    api._acquire_api_lock = slow_acquire
    api._fetch_data = record
    api.fetch_data()

    assert seen["deadline"] == 1100, (
        "the deadline was measured from the acquire (1090+100), not from "
        "entry (1000+100), so queueing cost the cycle nothing"
    )


def test_the_deadline_is_cleared_after_a_failing_poll():
    """It must not outlive its cycle. Left standing, the next on-demand write
    would inherit a deadline that expired long ago and refuse to run."""
    api = _api()

    def boom(*_args, **_kwargs):
        raise exceptions.WemPortalError("portal down")

    api._fetch_data = boom
    with pytest.raises(exceptions.WemPortalError):
        api.fetch_data()

    assert api._deadline is None


def _out_of_time(*_args, **_kwargs):
    """Stand-in for make_api_call once the budget is gone."""
    raise exceptions.PollDeadlineExceeded("passed its 330s budget and stopped")


def test_no_broad_handler_can_swallow_the_deadline():
    """The invariant the four tests below are each one instance of.

    wemportalapi has twelve `except Exception` handlers and every one of them
    is right on its own terms, so the fix cannot be "remember to re-raise in
    each" - that holds until the thirteenth is written. Stating it once here
    says what the type is FOR, where four failing handler tests would only
    say that something broke.
    """
    try:
        raise exceptions.PollDeadlineExceeded("out of time")
    except Exception:  # noqa: BLE001
        pytest.fail(
            "the deadline was caught by a plain `except Exception`, so every "
            "broad handler in the poll path swallows it again"
        )
    except exceptions.PollDeadlineExceeded:
        pass


def test_the_deadline_is_not_reported_as_one_device_failing():
    """The per-device handler must let the deadline past.

    It catches Exception so one device's failure does not take the others
    with it, which is right - but the deadline is not a device failing. Caught
    here it becomes a returned string, the caller counts a failure, and a
    cycle where any OTHER device answered is then reported as a success. The
    worker keeps running, the lock stays held, and coordinator's handler for
    exactly this never sees it.
    """
    api = _api()
    api.data = {"1234": {}}
    api.modules = {"1234": {(0, 1): {"Index": 0, "Type": 1, "parameters": {"p1": {}}}}}
    api.make_api_call = _out_of_time

    with pytest.raises(exceptions.PollDeadlineExceeded):
        api._fetch_parameter_values("1234")


def test_the_deadline_is_not_reported_as_an_unreadable_status():
    """Same handler shape, one step earlier: an unreadable status must not
    stop the poll, but a spent budget must."""
    api = _offline_api(0)
    api.make_api_call = _out_of_time

    with pytest.raises(exceptions.PollDeadlineExceeded):
        api._fetch_device_status("1234")


def test_the_deadline_is_not_swallowed_by_the_schedule_fetch():
    """One heating programme failing is not a reason to skip the rest - but
    running out of time is a reason to stop all of them.

    The recognition and throttle steps are stubbed past on purpose: what is
    under test is the handler around the read, and building a module the real
    ones accept would put the test's own setup between it and the handler.
    """
    api = _api()
    api.data = {"1234": {}}
    api.modules = {"1234": {(0, 1): {"Index": 0, "Type": 1, "parameters": {"p1": {}}}}}
    api._is_schedule_parameter = lambda *_args: True
    api._schedule_is_due = lambda *_args: True
    api._record_schedule_attempt = lambda *_args: None
    api._read_one_schedule = _out_of_time

    with pytest.raises(exceptions.PollDeadlineExceeded):
        api._fetch_circuit_times("1234")


def _schedule_api(*parameter_ids):
    """Two programmes on one module, with recognition and throttle stubbed
    past - the handler around the read is what these tests are about."""
    api = _api()
    api.data = {"1234": {}}
    parameters = {parameter_id: {} for parameter_id in parameter_ids}
    api.modules = {"1234": {(0, 1): {"Index": 0, "Type": 1, "parameters": parameters}}}
    api._is_schedule_parameter = lambda *_args: True
    api._schedule_is_due = lambda *_args: True
    api._record_schedule_attempt = lambda *_args: None
    return api


def test_a_programme_that_keeps_failing_is_announced_once(caplog):
    """Back-dated, a failing programme is retried every 15 minutes, and each
    retry warned: two programmes made about 190 warnings a day for one
    outage. The statistics beside it say it once and once when it heals."""
    import logging

    api = _schedule_api("p1")
    module = api.modules["1234"][(0, 1)]
    answers = iter([False, False, False, True])

    def read(*_args):
        if not next(answers):
            raise exceptions.ServerError("Job konnte nicht abgeschlossen werden")
        return True

    api._read_one_schedule = read
    with caplog.at_level(logging.DEBUG):
        for _ in range(4):
            api._read_and_record_one_schedule("1234", module, "p1")

    warned = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warned) == 1, f"one outage was announced {len(warned)} times"
    assert "read again" in caplog.text, "the recovery was never said"


def test_a_refusal_is_not_walked_into_by_every_remaining_programme():
    """A 403 on one programme was swallowed like any failure, so every
    programme after it met the cooldown and warned on its own, and the
    coordinator never heard the network is refused. The statistics path lets
    it out for its handler; this one now does too."""
    api = _schedule_api("p1", "p2")
    asked = []

    def refused(_device_id, _module, parameter_id):
        asked.append(parameter_id)
        raise exceptions.ForbiddenError("WemPortal forbidden error: 403")

    api._read_one_schedule = refused

    with pytest.raises(exceptions.ForbiddenError):
        api._fetch_circuit_times("1234")
    assert asked == ["p1"], f"programmes after the refusal were tried: {asked}"


def test_the_deadline_is_not_swallowed_by_the_statistics_fetch(monkeypatch):
    """The statistics path already lets ForbiddenError past its catch-all for
    the same reason. The deadline was not given the same treatment.

    The refresh call has to SUCCEED for this to mean anything: it sits outside
    every try block, so a stub that fails on the first call reaches no handler
    at all and the test passes while proving nothing. Written that way first,
    and it was green before the fix.
    """
    monkeypatch.setattr(wemportalapi.time, "sleep", lambda _seconds: None)
    api = _api()
    api.data = {"1234": {}}
    api.modules = {"1234": {}}
    calls = []

    def refresh_then_run_out(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            return FakeResponse({"GroupTypeDescriptions": [{"GroupType": 1}]})
        raise exceptions.PollDeadlineExceeded("passed its 330s budget and stopped")

    api.make_api_call = refresh_then_run_out

    with pytest.raises(exceptions.PollDeadlineExceeded):
        api._fetch_device_statistics("1234")

    assert len(calls) == 2, "the group read was never reached, so no handler was"


def _refused_relogin(*_args, **_kwargs):
    """Stand-in for make_api_call when the 401 re-login is refused.

    Where this comes from in practice: the session expires, transport logs in
    again from inside whatever request noticed, and the portal rejects it -
    a password changed while Home Assistant was running. The AuthError
    therefore surfaces in the middle of a partial read, not at the top of the
    cycle where the login normally happens.
    """
    raise exceptions.AuthError("Login failed: Invalid username or password.")


def test_a_relogin_that_failed_is_not_repeated_by_every_later_request(monkeypatch):
    """The session ran out mid-cycle and the re-login met a 500 - not an
    AuthError, so the call site's shield swallowed it. Every later request of
    the cycle then went out on the dead session, collected its 401 and logged
    in again: one login per call site against a portal that was failing.
    The failure stands for the rest of the cycle; the next cycle tries."""
    api = _api()
    api.valid_login = True
    sent, logins = [], []

    def _send(*_args, **_kwargs):
        sent.append(True)
        return FakeResponse({}, status_code=401)

    def _login():
        logins.append(True)
        api.valid_login = False
        raise exceptions.ServerError("WemPortal server error: 500")

    api._send = _send
    api.api_login = _login
    monkeypatch.setattr(transport.time, "sleep", lambda _seconds: None)
    api._deadline = time.monotonic() + 600  # inside a poll cycle

    for _call_site in range(2):
        with pytest.raises(exceptions.ServerError):
            api.make_api_call("https://www.wemportal.com/app/x")

    assert (len(sent), len(logins)) == (1, 1), (
        "a later request of the same cycle tried the failed login again"
    )

    api.valid_login = True
    api._fetch_data = lambda *_args, **_kwargs: {}
    api.fetch_data()
    with pytest.raises(exceptions.ServerError):
        api.make_api_call("https://www.wemportal.com/app/x")
    assert len(logins) == 2, "the next cycle did not try to log in again"


def test_a_relogin_that_failed_outside_a_poll_does_not_block_the_next_request(
    monkeypatch,
):
    """A write has no poll around it, and nothing would clear a kept failure
    until the next one: the following write would be refused unsent."""
    api = _api()
    api.valid_login = True
    logins = []

    def _login():
        logins.append(True)
        raise exceptions.ServerError("WemPortal server error: 500")

    api._send = lambda *_args, **_kwargs: FakeResponse({}, status_code=401)
    api.api_login = _login
    monkeypatch.setattr(transport.time, "sleep", lambda _seconds: None)

    for _write in range(2):
        with pytest.raises(exceptions.ServerError):
            api.make_api_call("https://www.wemportal.com/app/x")

    assert len(logins) == 2, "a failure outside a poll refused the next request"


def test_a_refused_relogin_is_not_reported_as_one_device_failing():
    """The AuthError has to reach the coordinator, and these handlers are
    what stands between.

    Two things go wrong when one of them keeps it. The coordinator counts
    consecutive auth failures before it offers the reauth dialog, and a cycle
    that swallowed the error resets that count instead of raising it. Worse,
    only `_ensure_api_session` looks at `valid_login`, and it has already run
    for this cycle: every further request goes out on the dead session,
    collects its own 401, and triggers another refused login. One per device
    and path, against a portal that counts requests per IP.

    Four handlers rather than one because they are four copies of the same
    shape - the same reason the deadline needed four tests above.
    """
    api = _api()
    api.data = {"1234": {}}
    api.modules = {"1234": {(0, 1): {"Index": 0, "Type": 1, "parameters": {"p1": {}}}}}
    api.make_api_call = _refused_relogin

    with pytest.raises(exceptions.AuthError):
        api._fetch_parameter_values("1234")


def test_a_refused_relogin_is_not_reported_as_an_unreadable_status():
    api = _offline_api(0)
    api.make_api_call = _refused_relogin

    with pytest.raises(exceptions.AuthError):
        api._fetch_device_status("1234")


def test_a_refused_relogin_is_not_swallowed_by_the_schedule_fetch():
    """Stubbed past the recognition and throttle steps for the same reason as
    the deadline test above: what is under test is the handler around the
    read."""
    api = _api()
    api.data = {"1234": {}}
    api.modules = {"1234": {(0, 1): {"Index": 0, "Type": 1, "parameters": {"p1": {}}}}}
    api._is_schedule_parameter = lambda *_args: True
    api._schedule_is_due = lambda *_args: True
    api._record_schedule_attempt = lambda *_args: None
    api._read_one_schedule = _refused_relogin

    with pytest.raises(exceptions.AuthError):
        api._fetch_circuit_times("1234")


def test_a_refused_relogin_is_not_swallowed_by_the_statistics_fetch(monkeypatch):
    """The refresh call has to succeed first, or nothing reaches a handler -
    the trap the deadline version of this test fell into."""
    monkeypatch.setattr(wemportalapi.time, "sleep", lambda _seconds: None)
    api = _api()
    api.data = {"1234": {}}
    api.modules = {"1234": {}}
    calls = []

    def refresh_then_refuse(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            return FakeResponse({"GroupTypeDescriptions": [{"GroupType": 1}]})
        raise exceptions.AuthError("Login failed: Invalid username or password.")

    api.make_api_call = refresh_then_refuse

    with pytest.raises(exceptions.AuthError):
        api._fetch_device_statistics("1234")

    assert len(calls) == 2, "the group read was never reached, so no handler was"


def test_a_refused_relogin_survives_the_statistics_device_loop(monkeypatch):
    """The outer handler of the same path, which exists so one device's
    statistics failing does not stop the others. An account is one login, so
    a refused one is not that device's problem - and every device after it
    would spend another login attempt finding that out."""
    monkeypatch.setattr(wemportalapi.time, "sleep", lambda _seconds: None)
    api = _api()
    api.data = {"1234": {}}
    api.modules = {"1234": {}}
    api._fetch_device_statistics = _refused_relogin

    with pytest.raises(exceptions.AuthError):
        api.get_statistics(None)


class _BudgetedPage:
    """A main page that carries no form fields, so the scrape stops after
    one request - the timeout it was given is all this needs to see."""

    status_code = 200
    text = "<html><body>no form here</body></html>"
    url = "https://www.wemportal.com/Web/Default.aspx"


class _TimeoutRecordingSession:
    def __init__(self):
        self.timeouts = []

    def get(self, *_args, **kwargs):
        self.timeouts.append(kwargs.get("timeout"))
        return _BudgetedPage()

    def post(self, *_args, **kwargs):
        self.timeouts.append(kwargs.get("timeout"))
        return _BudgetedPage()


def _scraper_with_budget(remaining):
    from custom_components.wemportal.scraper import WemPortalScraper

    scraper = WemPortalScraper("user@example.org", "secret", budget=lambda: remaining)
    scraper.session = _TimeoutRecordingSession()
    return scraper


def test_a_scrape_request_may_not_outlast_what_is_left_of_the_budget():
    """A request started near the deadline runs past it by its own timeout.

    The scrape is checked once before it starts, and then does up to six
    requests of 30s each - so a scrape begun at 329s of a 330s budget ends
    around 509s, against a coordinator that gave up at 360s. The worker keeps
    the shared lock for the whole overrun, which is the exact situation the
    deadline exists to prevent.
    """
    scraper = _scraper_with_budget(5.0)

    scraper._load_expert_page()

    assert scraper.session.timeouts == [5.0], (
        "the request was allowed its full timeout, so it can outlast the "
        "cycle it belongs to"
    )


def test_a_request_that_ran_out_the_budget_is_reported_as_the_deadline():
    """The other end of capping a request at the remaining budget.

    Capped, the request times out ON that budget - and reported as an
    ordinary transport failure it is the coordinator's second failure, which
    discards the warm session and sends the next cycle through a cold login.
    Its deadline branch exists to avoid exactly that.
    """
    from custom_components.wemportal.scraper import WemPortalScraper

    spent = [5.0]

    class _TimesOutSession:
        def get(self, *_args, **_kwargs):
            # The budget is gone by the time the request gives up.
            spent[0] = 0.0
            raise TimeoutError("timed out")

    scraper = WemPortalScraper("user@example.org", "secret", budget=lambda: spent[0])
    scraper.session = _TimesOutSession()

    with pytest.raises(exceptions.PollDeadlineExceeded):
        scraper.scrape()


def test_a_reused_session_that_runs_out_of_time_is_the_deadline_too():
    """Only the login GET classified its transport failure; three did not.

    This one does the most damage. The session-reuse fast path re-raises the
    three answers that must not be retried and treats everything else as
    "reuse failed, log in fresh" - so a raw timeout here fires two MORE
    requests at a portal that just failed to answer one. The deadline is a
    BaseException precisely so it travels past that catch-all, and it only
    becomes one if the request site says so.
    """
    from custom_components.wemportal.scraper import WemPortalScraper

    spent = [5.0]

    class _TimesOutSession:
        def get(self, *_args, **_kwargs):
            # The budget is gone by the time the request gives up.
            spent[0] = 0.0
            raise TimeoutError("timed out")

    scraper = WemPortalScraper("user@example.org", "secret", budget=lambda: spent[0])
    scraper.session = _TimesOutSession()

    with pytest.raises(exceptions.PollDeadlineExceeded):
        scraper._load_expert_page()


def test_a_plain_network_failure_is_still_a_server_error():
    """The counter-test: with budget left, a timeout is the portal's problem
    and must keep its own classification."""
    from custom_components.wemportal.scraper import WemPortalScraper

    class _TimesOutSession:
        def get(self, *_args, **_kwargs):
            raise TimeoutError("timed out")

    scraper = WemPortalScraper("user@example.org", "secret", budget=lambda: 30.0)
    scraper.session = _TimesOutSession()

    with pytest.raises(exceptions.ServerError):
        scraper.scrape()


def test_a_scrape_does_not_start_a_request_it_has_no_budget_for():
    """Checked before EVERY request, not only before the scrape: the budget
    can run out between them, and the next one is what spends it."""
    scraper = _scraper_with_budget(0.0)

    with pytest.raises(exceptions.PollDeadlineExceeded):
        scraper._load_expert_page()

    assert scraper.session.timeouts == [], "a request was sent with no budget left"


def test_a_scrape_outside_a_poll_keeps_its_normal_timeout():
    """The counter-test. An on-demand scrape has no cycle behind it, so
    capping it at a leftover budget would cut short an operation with a user
    waiting on it."""
    from custom_components.wemportal import scraper as scraper_module

    scraper = _scraper_with_budget(None)

    scraper._load_expert_page()

    assert scraper.session.timeouts == [
        scraper_module.SCRAPER_REQUEST_TIMEOUT_SECONDS
    ], "a scrape with no poll behind it was capped anyway"


def test_the_scrape_is_built_with_the_cycles_budget(monkeypatch):
    """The wiring, which the three tests above take as given.

    They hand the scraper a budget themselves, so all three stay green if the
    api never passes one - and then nothing caps anything in production.
    """
    from custom_components.wemportal import scraper as scraper_module

    monkeypatch.setattr(
        scraper_module.WemPortalScraper, "scrape", lambda _self: [{"panel": {}}]
    )
    api = _api()
    api._deadline = time.monotonic() + 42

    api.fetch_webscraping_data()

    assert api._scraper._budget is not None, (
        "the scraper was built without a budget, so its requests are uncapped"
    )
    assert 41 < api._scraper._budget() <= 42


def test_a_login_page_without_its_form_is_not_blamed_on_the_password():
    """A 200 that is not the login form says nothing about the credentials.

    The password has not even been sent at this point - the fields being
    extracted are what it would be sent WITH. Reported as an AuthError it fed
    the reauth counter, so three such portal hiccups in a row could ask the
    user to re-enter a password that was correct all along.

    The transport half of this was already fixed one screen above (a timeout
    or a reset raises ServerError for exactly this reason). The structural
    half was left, which is why the release note claiming an unreadable login
    page no longer costs the password was too broadly worded.
    """
    from custom_components.wemportal.scraper import WemPortalScraper

    scraper = WemPortalScraper("user@example.org", "secret")
    scraper.session = _TimeoutRecordingSession()

    with pytest.raises(exceptions.ServerError):
        scraper.scrape()


class _LoginForm:
    """The login page, complete with the fields the POST needs."""

    status_code = 200
    text = (
        '<html><body><input id="__VIEWSTATE" value="vs"/>'
        '<input id="__EVENTVALIDATION" value="ev"/></body></html>'
    )
    url = "https://www.wemportal.com/Web/Login.aspx"


class _PageWithoutTheExpertView:
    """A main page the portal served without its form state.

    Carries the logged-in marker on purpose. The login POST is classified by
    those markers now, so a page with neither is refused there - and a test
    aiming at what happens AFTER a successful login would never get past it.
    A mutation caught this: it stayed green while the line it targets was
    unreachable.
    """

    status_code = 200
    text = f"<html><body><div id='{WEB_LOGGED_IN_MARKER}'></div></body></html>"
    url = "https://www.wemportal.com/Web/Default.aspx"


def test_maintenance_answering_the_login_post_is_not_a_wrong_password(monkeypatch):
    """Announced downtime can start between the GET and the POST.

    The login page is checked for the maintenance notice, and so is the main
    page - both are pages that carry one. The answer to the credential POST
    is one of those two, and it was the only one not checked. What happened
    instead: the response comes back on the login URL, which is the test for
    "the portal rejected these credentials", so planned downtime was reported
    as a wrong password and counted towards re-authentication. Three cycles
    inside one maintenance window, and Home Assistant asks for a password
    that was right all along.
    """
    from custom_components.wemportal.scraper import WemPortalScraper

    class _Response:
        status_code = 200
        url = "https://www.wemportal.com/Web/Login.aspx"

        def __init__(self, text):
            self.text = text

    class _Session:
        cookies = types.SimpleNamespace(clear=lambda: None)

        def get(self, *_args, **_kwargs):
            # The GET still sees a healthy form; downtime begins after it.
            return _Response(NORMAL_LOGIN_PAGE)

        def post(self, *_args, **_kwargs):
            return _Response(MAINTENANCE_PAGE)

    scraper = WemPortalScraper("user@example.org", "secret")
    scraper.session = _Session()
    monkeypatch.setattr(
        "custom_components.wemportal.scraper.time.sleep", lambda _seconds: None
    )

    with pytest.raises(exceptions.PortalMaintenanceError):
        scraper.scrape()


def test_a_portal_error_page_on_the_login_url_is_not_a_wrong_password(monkeypatch):
    """The URL alone does not say the credentials were refused.

    A portal error or interstitial answers with HTTP 200 and stays on
    Login.aspx, which was the whole test - so three of those in web mode walk
    into a re-authentication prompt. The right answer is to look for the
    logged-in marker, then the maintenance notice, then the login FORM. Only
    the form is evidence that credentials were seen and rejected.
    """
    from custom_components.wemportal.scraper import WemPortalScraper

    class _Response:
        status_code = 200
        url = "https://www.wemportal.com/Web/Login.aspx"

        def __init__(self, text):
            self.text = text

    class _Session:
        cookies = types.SimpleNamespace(clear=lambda: None)

        def get(self, *_args, **_kwargs):
            return _Response(NORMAL_LOGIN_PAGE)

        def post(self, *_args, **_kwargs):
            # Neither logged in, nor maintenance, nor the login form: an
            # error page the portal happened to serve on this URL.
            return _Response("<html><body>Service temporarily busy</body></html>")

    scraper = WemPortalScraper("user@example.org", "secret")
    scraper.session = _Session()
    monkeypatch.setattr(
        "custom_components.wemportal.scraper.time.sleep", lambda _seconds: None
    )

    with pytest.raises(exceptions.ServerError):
        scraper.scrape()


def test_the_login_form_coming_back_is_still_a_wrong_password(monkeypatch):
    """The counter-test: when the portal DOES show the form again, the
    credentials really were refused and reauth is the right escalation."""
    from custom_components.wemportal.scraper import WemPortalScraper

    class _Response:
        status_code = 200
        url = "https://www.wemportal.com/Web/Login.aspx"

        def __init__(self, text):
            self.text = text

    class _Session:
        cookies = types.SimpleNamespace(clear=lambda: None)

        def get(self, *_args, **_kwargs):
            return _Response(NORMAL_LOGIN_PAGE)

        def post(self, *_args, **_kwargs):
            return _Response(NORMAL_LOGIN_PAGE)

    scraper = WemPortalScraper("user@example.org", "secret")
    scraper.session = _Session()
    monkeypatch.setattr(
        "custom_components.wemportal.scraper.time.sleep", lambda _seconds: None
    )

    with pytest.raises(exceptions.AuthError):
        scraper.scrape()


def test_a_main_page_without_its_state_after_a_login_is_not_a_wrong_password(
    monkeypatch,
):
    """Whatever this is, the credentials are not it - they just worked.

    `_load_expert_page` answers None for two different things: the session is
    no longer valid, and the page came back without the form state. Before
    the login that ambiguity is harmless, because the caller's answer to both
    is "log in fresh". After one it is not: the login has just succeeded, so
    reporting an AuthError blames credentials the portal accepted seconds
    ago - and feeds the counter that eventually asks the user to re-enter
    them.
    """
    from custom_components.wemportal.scraper import WemPortalScraper

    class _Session:
        cookies = types.SimpleNamespace(clear=lambda: None)

        def get(self, url, **_kwargs):
            if "Login" in url:
                return _LoginForm()
            return _PageWithoutTheExpertView()

        def post(self, *_args, **_kwargs):
            return _PageWithoutTheExpertView()

    scraper = WemPortalScraper("user@example.org", "secret")
    scraper.session = _Session()
    monkeypatch.setattr(
        "custom_components.wemportal.scraper.time.sleep", lambda _seconds: None
    )

    with pytest.raises(exceptions.ServerError):
        scraper.scrape()


def test_a_forbidden_error_is_a_wemportal_error():
    """What the coordinator's single WemPortalError clause rests on.

    It used to name `(WemPortalError, ForbiddenError)`, which reads as two
    cases and is one - the second derives from the first. Naming only the
    parent is correct exactly as long as that holds. Should the inheritance
    ever change, a 403 would fall past that clause into the generic handler,
    which resets the transport after two failures: a cold login forced by a
    rate limit, which is the one response guaranteed to make it worse.
    """
    assert issubclass(exceptions.ForbiddenError, exceptions.WemPortalError)


def test_an_operation_outside_a_poll_is_not_deadlined():
    """Only fetch_data sets a deadline. An on-demand write has a user waiting
    on it and no coordinator timeout behind it, so it must run even when the
    last poll's budget would long since have expired."""
    api = _api_after_a_poll()
    session = RecordingSession()
    api.session = session

    api.change_value("1234", "P1", 0, 1, 21.0)

    assert api._deadline is None
    assert session.post_kwargs is not None, "the write was refused without a poll"


def _web_api(mode, scraped=None):
    api = _api(config={"mode": mode}, scraper_device_id="0000")
    api.modules = {}
    api._scrape_calls = []

    def fake_scrape():
        api._scrape_calls.append(True)
        return scraped if scraped is not None else [{"cookie": {}}]

    api.fetch_webscraping_data = fake_scrape
    api._merge_webscraping_data = lambda *_args, **_kwargs: None
    api.get_devices = lambda *_args, **_kwargs: None
    api.get_data = lambda *_args, **_kwargs: None
    api.get_statistics = lambda *_args, **_kwargs: None
    api.get_parameters = lambda *_args, **_kwargs: None
    api.api_login = lambda *_args, **_kwargs: None
    api.web_login = lambda *_args, **_kwargs: None
    api._devices_fetched_this_session = True
    api.modules = {"0000": {}}
    return api


def test_the_scrape_timestamp_carries_its_timezone():
    """The stored stamp stays aware and local, for the "no longer current"
    warning that prints it in Home Assistant's timezone.

    It is NOT what makes the scrape interval right: two aware stamps with the
    same tzinfo object still subtract as naive wall-clock times, so the gate
    measures elapsed time from POSIX timestamps instead - see
    test_the_scrape_gate_measures_real_time_across_a_dst_change. This only
    guards that the stored value keeps its offset for display.
    """
    api = _web_api("both")
    api.spider_wait_interval = 0
    api.last_scraping_update = None

    api._scrape_and_merge()

    assert api.last_scraping_update.tzinfo is not None, (
        "a naive stamp would print the wrong offset in the not-current warning"
    )


def test_the_scrape_gate_measures_real_time_across_a_dst_change(monkeypatch):
    """Two aware stamps with the SAME tzinfo object are subtracted as naive
    wall-clock times, so a DST change lands in the difference. Across the
    spring-forward gap 45 real minutes read as 1h45 of wall clock, firing a
    one-hour scrape interval at once - an extra portal login the rate limit
    counts, for a value that is not due. The gate has to measure real elapsed
    time, whatever the wall clock did.
    """
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    berlin = ZoneInfo("Europe/Berlin")
    # 2025-03-30: 02:00 CET -> 03:00 CEST. 45 real minutes span the gap.
    before = datetime(2025, 3, 30, 1, 30, tzinfo=berlin)  # 00:30 UTC
    after = datetime(2025, 3, 30, 3, 15, tzinfo=berlin)  # 01:15 UTC

    api = _api()
    api.last_scraping_update = before
    api.scan_interval = timedelta(hours=1)
    api.spider_wait_interval = 0
    monkeypatch.setattr(wemportalapi.dt_util, "now", lambda: after)

    assert not api._scrape_is_due(None), (
        "the scrape fired 45 real minutes into a one-hour interval, counting "
        "the spring-forward hour as elapsed time"
    )


def test_web_mode_honours_a_fully_disabled_installation():
    """Scraping is the heaviest request the integration makes, and it
    ignored the device filter entirely - so disabling every device still
    triggered a full portal scrape."""
    api = _web_api("web")

    api.fetch_data(enabled_devices=[])

    assert api._scrape_calls == [], "a disabled installation was still scraped"


def test_both_mode_honours_a_fully_disabled_installation():
    api = _web_api("both")

    api.fetch_data(enabled_devices=[])

    assert api._scrape_calls == [], "a disabled installation was still scraped"


def test_web_mode_still_scrapes_when_its_device_is_enabled():
    """The filter must not switch scraping off wholesale."""
    api = _web_api("web")

    api.fetch_data(enabled_devices=["0000"])

    assert api._scrape_calls, "an enabled scraper device was skipped"


def test_web_mode_scrapes_when_no_filter_is_given():
    """None means "no filter" - and the first scrape is what decides the
    scraper device id in the first place."""
    api = _web_api("web")
    api.scraper_device_id = None

    api.fetch_data(enabled_devices=None)

    assert api._scrape_calls, "an unfiltered cycle skipped the scrape"


def test_lock_timeout_is_not_treated_as_a_corrupted_session():
    """ApiBusyError must NOT be a plain WemPortalError to the coordinator's
    recovery heuristic: resetting the transport would close the sessions the
    still-running thread is using and hand the next poll a fresh lock,
    removing the serialization and doubling the load on a slow portal."""
    assert issubclass(exceptions.ApiBusyError, exceptions.WemPortalError)
    # ...but it is a distinct type the coordinator can single out first.
    assert exceptions.ApiBusyError is not exceptions.WemPortalError


def test_the_wait_for_the_lock_never_outlasts_the_budget_it_spends():
    """A cycle handed the lock must still have time left to use it.

    fetch_data measures its budget from BEFORE it queues, so whatever it
    spends waiting is gone from what it has to spend at the portal. Were
    the wait the longer of the two, a cycle could be handed the lock with
    nothing left and stop at its first check - after holding an executor
    thread for minutes, and reporting a portal too slow for one cycle when
    the real cause was the cycle in front of it.

    Equal is the sharpest setting that still holds: a waiter that runs the
    full time is given an ApiBusyError rather than the lock, so anyone who
    does get it waited strictly less. Each constant is documented against
    DEFAULT_TIMEOUT and neither against the other, which is why this is
    written down here rather than left to hold by coincidence.
    """
    assert (
        wemportalapi.API_LOCK_TIMEOUT_SECONDS <= wemportalapi.POLL_DEADLINE_SECONDS
    ), "a poll could queue longer than the budget it is queueing to spend"


def test_disabled_installation_is_honoured_even_before_the_id_is_known():
    """The undecided-scraper-id escape must not override an EXPLICIT
    "everything is disabled" filter - that was the guard's own failure mode
    (reachable after an api swap where no scrape ever succeeded)."""
    api = _web_api("web")
    api.scraper_device_id = None

    api.fetch_data(enabled_devices=[])

    assert api._scrape_calls == [], "scraped despite an all-disabled filter"


def test_scrape_is_skipped_when_only_its_own_device_is_disabled():
    """The realistic case: other devices stay enabled, the scraper's own
    pseudo-device is switched off.

    The all-disabled tests pass an empty list, which an early return handles;
    the positive tests only guard against over-blocking. Neither exercises the
    membership check itself, so the gate could be reduced to "always allow"
    without either noticing.
    """
    api = _web_api("both")

    api.fetch_data(enabled_devices=["1234", "5678"])

    assert api._scrape_calls == [], (
        "the scraper device was disabled but the portal was scraped anyway"
    )


def _catalogue(name):
    """One shipped translation catalogue."""
    from pathlib import Path

    base = Path(__file__).resolve().parent.parent / "custom_components" / "wemportal"
    return json.loads((base / name).read_text(encoding="utf-8"))


def _keys(node, prefix=""):
    """Every leaf path of a catalogue, so two of them can be compared."""
    if not isinstance(node, dict):
        return {prefix}
    return {
        key for name, value in node.items() for key in _keys(value, f"{prefix}/{name}")
    }


def test_the_two_translation_catalogues_carry_the_same_keys():
    """The check that would have caught the drift this repository shipped.

    A third catalogue, strings.json, sat beside these two: Home Assistant
    never reads it for a custom integration - only translations/ - and
    hassfest skips it when it is absent, so nothing anywhere compared it
    against them. It fell two keys and one text behind without a single
    warning, and was removed. What matters is that the two files people DO
    see stay in step, and only a test can say so: a key missing in one shows
    up as untranslated text in the UI and nowhere else.
    """
    missing = _keys(_catalogue("translations/en.json")) ^ _keys(
        _catalogue("translations/de.json")
    )

    assert not missing, f"these keys exist in only one language: {sorted(missing)}"


def test_every_form_field_explains_itself_below_its_label():
    """Home Assistant shows `data` as the field's label and `data_description`
    as the help text under it. With labels only, every default, unit and
    warning was packed into the label - a one-line paragraph per field. A
    field added without its description would slide back into that.
    """
    undescribed = []
    for name in ("translations/en.json", "translations/de.json"):
        catalogue = _catalogue(name)
        for section in ("config", "options"):
            for step_name, step in catalogue[section]["step"].items():
                labelled = set(step.get("data", {}))
                described = set(step.get("data_description", {}))
                undescribed += [
                    f"{name}: {section}.{step_name}.{field}"
                    for field in sorted(labelled ^ described)
                ]

    assert not undescribed, f"label and help text out of step: {undescribed}"


def test_service_texts_exist_in_every_translation_file():
    """Home Assistant reads service name/description from the translation
    catalogue, not from services.yaml. A key missing in one file shows up only
    as untranslated text in the UI, so check both - including the privacy
    warning on the entityvalue field, which must not get lost in
    translation."""
    import pathlib

    import yaml

    # Read from services.yaml rather than listed here: naming one service
    # meant the OTHER one could be dropped from both catalogues at once and
    # the parity check between the two languages would still be green - two
    # files agreeing that a service does not exist is agreement.
    declared = yaml.safe_load(
        (
            pathlib.Path(__file__).resolve().parents[1]
            / "custom_components"
            / "wemportal"
            / "services.yaml"
        ).read_text(encoding="utf-8")
    )
    assert set(declared) >= {"set_expert_parameter", "set_holiday"}, (
        "a service disappeared from services.yaml itself"
    )

    for name in ("translations/en.json", "translations/de.json"):
        data = _catalogue(name)
        for service_name, declaration in declared.items():
            service = data["services"][service_name]
            assert service["name"], (name, service_name)
            assert service["description"], (name, service_name)
            fields = service["fields"]
            assert set(fields) == set(declaration.get("fields") or {}), (
                name,
                service_name,
            )
            for field in fields.values():
                assert field["name"], (name, service_name)
                assert field["description"], (name, service_name)
        fields = data["services"]["set_expert_parameter"]["fields"]
        # The entityvalue is installation-specific; the warning is part of
        # the contract with the user, not decoration.
        warning = fields["entityvalue"]["description"].lower()
        assert "not share" in warning or "nicht öffentlich" in warning, name


def test_portal_units_are_normalised_to_home_assistant_spelling():
    """A device class is not enough - the UNIT must match what Home Assistant
    accepts for it. The portal writes "BAR"; HA logs a warning for every
    reading unless it is "bar"."""
    from custom_components.wemportal.utils import (
        fix_value_and_unit,
        unit_to_device_class,
    )

    value, unit = fix_value_and_unit(2.5, "BAR")

    assert (value, unit) == (2.5, "bar")
    assert unit_to_device_class(unit) == "pressure"


def test_a_kelvin_reading_is_a_temperature_difference():
    """Every K row the portal shows is a difference - a switching hysteresis,
    a superheat. Classed as a temperature, Home Assistant converted 4.5 K to
    -268.65 °C for anyone who picked °C as display unit, and offered the
    reading as a room temperature."""
    from custom_components.wemportal.utils import unit_to_device_class

    assert unit_to_device_class("K") == "temperature_delta"
    assert unit_to_device_class("°C") == "temperature"


def test_the_portals_spelling_of_a_flow_rate_carries_its_device_class():
    """The unit lookup matches case-insensitively, which covers "BAR" for
    "bar" - but not "m3/h" for "m³/h", a different character.

    Every other unit the portal writes is recognised in its raw spelling, so
    this one fell through alone: no device class, and unit_to_icon therefore
    pinned its "mdi:flash" default on it - an explicit icon, which always
    beats the one Home Assistant derives from the device class the sensor
    ends up with. The same unit as the decimal-comma crash above, for the
    same underlying reason: it is the one unit read out of the VALUE.
    """
    from custom_components.wemportal.utils import (
        unit_to_device_class,
        unit_to_icon,
    )

    assert unit_to_device_class("m3/h") == unit_to_device_class("m³/h")
    assert unit_to_icon("m3/h") is None, (
        "a flow-rate sensor was given an icon that overrides its device class"
    )


def test_a_flow_rate_the_portal_spells_with_a_comma_is_still_a_number():
    """The one unit read out of the VALUE rather than the unit field, and the
    only one parsed with a bare float(): a scraped cell spells its decimals
    with a comma, so "0,55m3/h" raised where every other reading in the
    package goes through the shared parser. The raise leaves the platform
    mid-update, so it costs more than the one reading.
    """
    from custom_components.wemportal.utils import fix_value_and_unit

    assert fix_value_and_unit("0,55m3/h", "m3/h") == (0.55, "m³/h")


def test_a_flow_rate_without_a_number_in_it_is_not_a_crash():
    """The portal writes a placeholder where a sensor has nothing to say.

    It comes back as the text it is, and whether a sensor may show that is
    decided one layer up - `_validated_native_value` already refuses a
    non-numeric state for a numeric sensor. What must not happen here is the
    raise that took the whole platform update with it.
    """
    from custom_components.wemportal.utils import fix_value_and_unit

    value, _unit = fix_value_and_unit("---m3/h", "m3/h")

    assert value == "---m3/h", "a placeholder must survive as what it is"


def test_a_unit_the_portal_spells_its_own_way_gets_both_halves():
    """A device class without a state class is a sensor Home Assistant shows
    and the Energy Dashboard refuses.

    The device-class lookup was taught to match case-insensitively after the
    "BAR" incident; the state-class lookup sitting three functions below it
    was not, and the test written for that incident asked about one half
    only. So a portal spelling an energy unit its own way produced
    device_class=ENERGY with state_class=None - accepted everywhere, usable
    for nothing, and silent.
    """
    from custom_components.wemportal.utils import (
        unit_to_device_class,
        unit_to_state_class,
    )

    assert unit_to_device_class("KWH") == "energy"
    assert unit_to_state_class("KWH") == "total_increasing", (
        "the energy sensor has no state class, so long-term statistics and "
        "the Energy Dashboard will not take it"
    )
    # A reading with no unit at all keeps answering the way it did: None is
    # not the same question as an empty unit, which is a real measurement.
    assert unit_to_state_class(None) is None


@pytest.mark.parametrize(
    "unit",
    [
        "BAR",
        "bar",
        "m3/h",
        "m³/h",
        "rpm",
        "°C",
        "K",
        "kWh",
        "Wh",
        "kW",
        "W",
        "h",
        "Hz",
        "%",
    ],
)
def test_every_unit_the_portal_measures_in_has_a_state_class(unit):
    """Without one the recorder keeps no long-term statistics: the pressures
    the expert page reports in BAR and the compressor speed in rpm had a
    device class or an icon, and history that ended with the recorder's
    retention."""
    from custom_components.wemportal.utils import unit_to_state_class

    assert unit_to_state_class(unit) is not None


# Trimmed from a real maintenance page. The login form stays fully present
# and submittable - only the backend behind it is down - so the notice
# container is the only thing that sets the two states apart.
MAINTENANCE_PAGE = """<html><body>
  <div id="ctl00_MasterContent" class="MasterContentLogin">
    <div class="offlinecontent">
      Sehr geehrter Kunde,<br><br>
      aufgrund von Wartungsarbeiten ist der Server zwischen 28.07.2026 16:00 Uhr
      und 28.07.2026 19:00 Uhr nicht erreichbar.
    </div>
    <div id="ctl00_content_dvLogin" class="dvLogin">
      <input type="hidden" id="__VIEWSTATE" name="__VIEWSTATE" value="x">
      <input type="hidden" id="__EVENTVALIDATION" name="__EVENTVALIDATION" value="y">
      <input name="ctl00$content$tbxUserName" type="text">
      <input name="ctl00$content$tbxPassword" type="password">
      <input name="ctl00$content$btnLogin" type="submit" value="Anmelden">
    </div>
  </div>
</body></html>"""

NORMAL_LOGIN_PAGE = MAINTENANCE_PAGE.replace("offlinecontent", "someothercontent")


def test_maintenance_notice_is_detected_and_quoted():
    from custom_components.wemportal.web_protocol import maintenance_notice

    notice = maintenance_notice(MAINTENANCE_PAGE)

    assert notice is not None
    # The actual window belongs in the log - that is what tells the user
    # when to expect the integration back.
    assert "28.07.2026 19:00" in notice


def test_a_normal_login_page_is_not_mistaken_for_maintenance():
    """The dangerous direction: wrong credentials must still reach the reauth
    flow. Matching loosely (e.g. on the word "Wartungsarbeiten" anywhere)
    would risk swallowing a genuine credential failure forever."""
    from custom_components.wemportal.web_protocol import maintenance_notice

    assert maintenance_notice(NORMAL_LOGIN_PAGE) is None
    assert maintenance_notice("") is None
    assert maintenance_notice(None) is None


def test_a_real_window_is_still_maintenance_and_not_a_wrong_password(monkeypatch):
    """What the check before the POST used to protect, now decided after it.

    That check kept the credentials away from the maintenance page and the
    failure away from "invalid username or password" - and it could not tell
    an announcement from a window, so it reported four hours of a working
    portal as down. The credentials now go out in both cases. In a real
    window the answer is not a session and carries the notice, and that is
    maintenance, not a password to ask the user for again.
    """
    posted = []

    class _Session:
        cookies = {}

        def close(self):
            pass

        def get(self, *_args, **_kwargs):
            return FakeResponse_html(MAINTENANCE_PAGE)

        def post(self, *_args, **_kwargs):
            posted.append(True)
            return FakeResponse_html(MAINTENANCE_PAGE)

    _web_session(monkeypatch, _Session)
    api = _api()

    with pytest.raises(exceptions.PortalMaintenanceError):
        api.web_login()

    assert posted, "the login is where maintenance is decided now"


def _web_session(monkeypatch, make_session):
    """The session the web login opens: the scraper's own."""
    from custom_components.wemportal import scraper

    monkeypatch.setattr(scraper.requests, "Session", lambda **_kwargs: make_session())


def _web_login_answering(post_answer, get_answer=None, monkeypatch=None):
    """An api whose web login gets `get_answer`, then posts and gets back
    `post_answer`."""

    class _Session:
        cookies = {}

        def close(self):
            pass

        def get(self, *_args, **_kwargs):
            # A real login page by default. These tests are about the answer
            # to the POST, and an empty body here is not a shortcut but a
            # different case entirely - the login now refuses to send
            # credentials to a page it could not read.
            return (
                get_answer
                if get_answer is not None
                else FakeResponse_html(NORMAL_LOGIN_PAGE)
            )

        def post(self, *_args, **_kwargs):
            return post_answer

    _web_session(monkeypatch, _Session)
    return _api()


@pytest.mark.parametrize("outcome", ["logged in", "page not reached"])
def test_the_web_login_check_closes_its_session(monkeypatch, outcome):
    """The config flow's web check opened a session and dropped it; the
    comment there said validation closes it, and only the API one was."""
    closed = []

    class _Session:
        cookies = {}

        def get(self, *_args, **_kwargs):
            if outcome == "page not reached":
                raise real_requests.exceptions.ConnectionError("reset")
            return FakeResponse_html(NORMAL_LOGIN_PAGE)

        def post(self, *_args, **_kwargs):
            return FakeResponse_html(
                f"<html><body><div id='{WEB_LOGGED_IN_MARKER}'></div></body></html>"
            )

        def close(self):
            closed.append(True)

    _web_session(monkeypatch, _Session)

    with contextlib.suppress(exceptions.WemPortalError):
        _api().web_login()

    assert closed == [True], f"the session was left open ({outcome})"


def test_an_unreadable_login_page_costs_no_credentials(monkeypatch):
    """The portal answering 200 with an empty body.

    The previous HTML parser returned no fields for it and let the POST go
    ahead, so the password went to a page that had said nothing, with none of
    the ASP.NET state it demands back - a request that could only be refused.
    Same rule as the maintenance bail-out: do not hand credentials to a page
    that cannot process them.
    """
    posted = []

    class _Session:
        cookies = {}

        def close(self):
            pass

        def get(self, *_args, **_kwargs):
            return FakeResponse_html("")

        def post(self, *_args, **_kwargs):
            posted.append(True)
            return FakeResponse_html("")

    _web_session(monkeypatch, _Session)

    api = _api()

    with pytest.raises(exceptions.ServerError):
        api.web_login()

    assert posted == [], "credentials were sent to a page that could not be read"


def test_a_forbidden_login_page_is_a_refusal_not_a_network_problem(monkeypatch):
    """This is the request that MEETS a blocked IP - it comes before the POST
    the 403 handling was written for. Reported as "could not load the page" it
    read like a hiccup, invited an immediate retry and started no cooldown, so
    the next cycle walked into the same wall."""

    class _Refused(FakeResponse_html):
        def raise_for_status(self):
            raise real_requests.exceptions.HTTPError("403", response=self)

    class _Session:
        cookies = {}

        def close(self):
            pass

        def get(self, *_args, **_kwargs):
            return _Refused("forbidden", status_code=403)

        def post(self, *_args, **_kwargs):
            raise AssertionError("credentials were sent to a refusing portal")

    _web_session(monkeypatch, _Session)
    api = _api()

    # The first one in a row is let pass without the pause (WebLoginRefused);
    # the second is the block, and the next request must not go out.
    for _attempt in range(2):
        with pytest.raises(exceptions.ForbiddenError):
            api.web_login()

    with pytest.raises(exceptions.ForbiddenError):
        api.check_cooldown()


def test_a_page_without_a_login_form_gets_no_credentials(monkeypatch):
    """The third copy of the same rule, and the one that was still missing.

    A page that parses but carries no hidden fields has no `__VIEWSTATE` and
    no `__EVENTVALIDATION` - the ASP.NET state a login is posted WITH. Sent
    anyway, the credentials go to a page that cannot process them and can
    only refuse, which then reads as a wrong password. The scraper and the
    expert client both check this before posting; this one built its form out
    of whatever it found and appended the username and password to it.
    """

    class _Session:
        cookies = {}

        def close(self):
            pass

        def get(self, *_args, **_kwargs):
            # Parses fine. Has no form.
            return FakeResponse_html(
                "<html><body><p>Nothing to log in with</p></body></html>"
            )

        def post(self, *_args, **_kwargs):
            raise AssertionError("credentials were sent to a page with no login form")

    _web_session(monkeypatch, _Session)

    with pytest.raises(exceptions.ServerError):
        _api().web_login()


def test_a_page_that_is_neither_login_nor_session_is_not_a_wrong_password(monkeypatch):
    """The portal answers HTTP 200 for a rejected login AND for the odd error
    or interstitial page. Only the first is about the credentials; counting
    the second towards the reauth escalation asks the user to re-enter a
    password that was right all along."""
    api = _web_login_answering(
        FakeResponse_html("<html><body>Something else entirely</body></html>"),
        monkeypatch=monkeypatch,
    )

    with pytest.raises(exceptions.ServerError):
        api.web_login()


def test_maintenance_starting_between_the_two_requests_is_recognised(monkeypatch):
    """The window can open after the login page was fetched. Only the first
    answer was checked, so the second was read as a wrong password."""
    api = _web_login_answering(
        FakeResponse_html(MAINTENANCE_PAGE), monkeypatch=monkeypatch
    )

    with pytest.raises(exceptions.PortalMaintenanceError):
        api.web_login()


def test_a_login_is_not_attempted_during_a_cooldown(monkeypatch):
    """Both logins, because both are reachable from the config and reauth
    flows - which is where somebody lands after deleting and re-adding the
    integration to "fix" a blockade, extending it with every attempt."""

    class _Session:
        cookies = {}

        def close(self):
            pass

        def get(self, *_args, **_kwargs):
            raise AssertionError("a request was sent during the cooldown")

        def post(self, *_args, **_kwargs):
            raise AssertionError("a request was sent during the cooldown")

    monkeypatch.setattr(real_requests, "Session", lambda: _Session())
    _web_session(monkeypatch, _Session)
    api = _api()
    api._activate_cooldown("a test 403")

    with pytest.raises(exceptions.ForbiddenError):
        api.web_login()
    with pytest.raises(exceptions.ForbiddenError):
        api.api_login()


def test_the_web_login_check_logs_in_the_way_the_scrape_does(monkeypatch):
    """The check before an entry is saved was its own client: plain requests,
    with Chrome only in a header. The scrape it stands in for goes out as a
    browser, so a gateway telling the two apart could refuse a login that
    would have worked - or pass one that would not."""
    from custom_components.wemportal import scraper

    opened = []
    posted = []

    class _Plain:
        cookies = {}

        def close(self):
            pass

        def get(self, *_args, **_kwargs):
            return FakeResponse_html(NORMAL_LOGIN_PAGE)

        def post(self, *_args, **_kwargs):
            return FakeResponse_html(
                f"<html><body><div id='{WEB_LOGGED_IN_MARKER}'></div></body></html>"
            )

    class _Impersonated(_Plain):
        def post(self, url, data=None, **kwargs):
            posted.append(data)
            return super().post(url, **kwargs)

    def session(**kwargs):
        opened.append(kwargs)
        return _Impersonated()

    monkeypatch.setattr(scraper.requests, "Session", session)
    monkeypatch.setattr(real_requests, "Session", lambda: _Plain())

    _api().web_login()

    assert [options.get("impersonate") for options in opened] == ["chrome110"]
    assert len(posted) == 1, "the login went out on another client"
    # All there is to the login: nothing else pins these, and a field lost
    # here reaches the user as a wrong password.
    assert set(posted[0]) == {
        "__VIEWSTATE",
        "__EVENTVALIDATION",
        "ctl00$content$tbxUserName",
        "ctl00$content$tbxPassword",
        "ctl00$content$btnLogin",
    }
    assert posted[0]["ctl00$content$tbxUserName"] == "user@example.org"
    assert posted[0]["ctl00$content$tbxPassword"] == "secret"


def test_a_refusal_behind_the_login_page_starts_the_pause_at_once(monkeypatch):
    """A 403 from anywhere but the login page is no firewall turning a login
    away, so no first-one-is-free applies. The check treats it as the scrape
    does."""

    class _Refused(FakeResponse_html):
        def __init__(self):
            super().__init__("forbidden", status_code=403)
            self.url = "https://www.wemportal.com/Web/Default.aspx"

    class _Session:
        cookies = {}

        def close(self):
            pass

        def get(self, *_args, **_kwargs):
            return FakeResponse_html(NORMAL_LOGIN_PAGE)

        def post(self, *_args, **_kwargs):
            return _Refused()

    _web_session(monkeypatch, _Session)
    api = _api()

    with pytest.raises(exceptions.ForbiddenError):
        api.web_login()

    assert api.is_rate_limited()


def test_maintenance_is_not_an_auth_error():
    """It must not feed the reauth escalation: the portal serves a working
    login form during maintenance, so three cycles of it used to ask the user
    to re-enter credentials that were correct all along."""
    assert not issubclass(exceptions.PortalMaintenanceError, exceptions.AuthError)
    assert issubclass(exceptions.PortalMaintenanceError, exceptions.WemPortalError)


def test_a_maintenance_message_on_the_api_login_is_not_a_wrong_password():
    """The mobile API login refused during downtime must not read as credentials.

    The API answers a login during planned maintenance with an ordinary 400 and
    a maintenance MESSAGE - it carries no offlinecontent marker like the web
    page, so the page-based check misses it. Classified as an AuthError, three
    such cycles escalated to ConfigEntryAuthFailed and asked for credentials
    that were correct all along. It is a PortalMaintenanceError, which the
    coordinator turns into a retry, not a reauth prompt.
    """
    api = _api()
    maintenance = FakeResponse(
        {
            "Status": 8000,
            "Message": (
                "WEM-Portal wird derzeit gewartet, bitte versuchen Sie es "
                "später wieder."
            ),
        },
        status_code=400,
    )
    with pytest.raises(exceptions.PortalMaintenanceError):
        api._raise_login_failure(maintenance, real_requests.exceptions.HTTPError())


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (
            {"Status": 8000, "Message": "WEM-Portal wird derzeit gewartet."},
            exceptions.PortalMaintenanceError,
        ),
        (
            {"Status": 1, "Message": "Benutzer oder Passwort falsch"},
            exceptions.AuthError,
        ),
    ],
    ids=["maintenance", "credentials"],
)
def test_a_login_refused_with_http_200_is_classified_like_any_refusal(
    monkeypatch, answer, expected
):
    """The API refuses a login with HTTP 200 and a non-zero Status too, and
    that branch skipped the classification the HTTP errors get: downtime
    worded in the message became a wrong password - three cycles of it
    asked for working credentials - and the whole answer went into the
    error text."""
    api = _api()
    session = RecordingSession(post_json=answer)
    monkeypatch.setattr(real_requests, "Session", lambda: session)

    with pytest.raises(exceptions.WemPortalError) as excinfo:
        api.api_login()

    assert type(excinfo.value) is expected
    assert "'Status'" not in str(excinfo.value), "the raw answer reached the message"


def test_a_login_refused_with_a_maintenance_message_still_says_who_answered(
    caplog,
):
    """Maintenance is decided before the status, and the 403's line came
    after it: a refusal worded as downtime left no trace of who sent it."""
    api = _api()
    refused = FakeResponse(
        {"Status": 8000, "Message": "WEM-Portal wird derzeit gewartet."},
        status_code=403,
    )
    caplog.set_level(logging.DEBUG, logger="custom_components.wemportal")

    with pytest.raises(exceptions.PortalMaintenanceError):
        api._raise_login_failure(refused, real_requests.exceptions.HTTPError())

    assert "403 for https://www.wemportal.com/app/Account/Login" in caplog.text


def test_a_wrong_password_on_the_api_login_stays_an_auth_error():
    """The control: a real credential rejection must still raise AuthError, so
    the reauth prompt reaches the user. Only a maintenance-worded message is
    exempted, and a wrong-password message carries none of those words."""
    api = _api()
    wrong = FakeResponse(
        {"Status": 1, "Message": "Invalid username or password."},
        status_code=400,
    )
    with pytest.raises(exceptions.AuthError):
        api._raise_login_failure(wrong, real_requests.exceptions.HTTPError())


class FakeResponse_html:
    """A response carrying HTML rather than JSON."""

    def __init__(self, text, status_code=200):
        self.text = text
        self.status_code = status_code
        self.url = "https://www.wemportal.com/Web/Login.aspx"

    def raise_for_status(self):
        pass


def test_data_read_carries_the_job_id_from_refresh():
    """/Refresh answers with the JobID of the measurement it started, and
    /Read accepts it. Reading without it works - the server falls back to
    the newest job - but two overlapping refreshes can then hand back the
    other one's values."""
    api = _api()
    api.modules = {"1234": {(1, 2): {"Index": 1, "Type": 2, "parameters": {"P1": {}}}}}
    calls = []

    def make_api_call(url, data=None, **_kwargs):
        calls.append((url, data))
        if url == wemportalapi.API_REFRESH_URL:
            return FakeResponse({"Status": 0, "JobID": 100000001})
        return FakeResponse({"Modules": []})

    api.make_api_call = make_api_call
    api._fetch_parameter_values("1234")

    read = next(
        payload
        for url, payload in calls
        if url == wemportalapi.API_DATA_ACCESS_READ_URL
    )
    assert read["JobID"] == 100000001
    # The refresh itself must NOT carry a JobID - it is what creates one.
    refresh = next(
        payload for url, payload in calls if url == wemportalapi.API_REFRESH_URL
    )
    assert "JobID" not in refresh


def test_data_read_omits_the_job_id_when_refresh_returns_none():
    """A response without a JobID must behave exactly as before rather than
    sending "JobID": null."""
    api = _api()
    api.modules = {"1234": {(1, 2): {"Index": 1, "Type": 2, "parameters": {"P1": {}}}}}
    calls = []

    def make_api_call(url, data=None, **_kwargs):
        calls.append((url, data))
        return FakeResponse({"Modules": []} if "Read" in url else {"Status": 0})

    api.make_api_call = make_api_call
    api._fetch_parameter_values("1234")

    read = next(
        payload
        for url, payload in calls
        if url == wemportalapi.API_DATA_ACCESS_READ_URL
    )
    assert "JobID" not in read


def test_statistics_entry_is_chosen_by_date_not_position():
    """The API happens to return the newest day last, so the code took
    values[-1] and never looked at Date. That is an assumption about
    ordering: a differently sorted response yields the wrong day's reading
    with no sign that anything went wrong."""
    from custom_components.wemportal.utils import latest_statistics_entry

    out_of_order = [
        {"Date": "2026-04-28T00:00:00", "Value": 8.0},
        {"Date": "2026-04-26T00:00:00", "Value": 5.0},
        {"Date": "2026-04-27T00:00:00", "Value": 7.3},
    ]

    assert latest_statistics_entry(out_of_order)["Value"] == 8.0


def test_todays_empty_entry_does_not_hide_yesterdays_reading():
    """The portal ships the current day with no value until it has one.

    Picked by date alone, that empty entry won - and the caller then reached
    PAST this whole answer for its own last stored value, which is older
    than the number sitting right here. The newest entry that carries a
    reading is the one that answers the question.
    """
    from custom_components.wemportal.utils import latest_statistics_entry

    today_is_still_empty = [
        {"Date": "2026-04-26T00:00:00", "Value": 90.0},
        {"Date": "2026-04-27T00:00:00", "Value": 100.0},
        {"Date": "2026-04-28T00:00:00", "Value": None},
    ]

    assert latest_statistics_entry(today_is_still_empty)["Value"] == 100.0


def test_an_answer_without_any_reading_still_reports_the_gap():
    """The counter-case: with no value anywhere the caller has to see the
    empty entry, because keeping its own last one is then correct - and
    inventing a zero would read as a meter reset."""
    from custom_components.wemportal.utils import latest_statistics_entry

    nothing_yet = [
        {"Date": "2026-04-27T00:00:00", "Value": None},
        {"Date": "2026-04-28T00:00:00", "Value": None},
    ]

    assert latest_statistics_entry(nothing_yet)["Value"] is None


def test_statistics_falls_back_to_the_last_entry_without_dates():
    """No Date means no better information - keep the previous behaviour
    rather than guessing."""
    from custom_components.wemportal.utils import latest_statistics_entry

    assert latest_statistics_entry([{"Value": 1.0}, {"Value": 2.0}])["Value"] == 2.0
    assert latest_statistics_entry([]) is None


def test_device_model_comes_from_the_reported_device_type():
    """DeviceType 2 is a heat pump; Home Assistant showed the generic
    "WEM Portal" for every device regardless."""
    from custom_components.wemportal.utils import build_device_info, device_model

    api = _api()
    api.device_types = {"1234": 2, "5678": 1}

    assert device_model(api, "1234") == "Heat pump"
    assert device_model(api, 1234) == "Heat pump", "int device ids must work too"
    assert device_model(api, "5678") == "Combi boiler"
    # Unknown or unreported type -> generic name via build_device_info.
    assert device_model(api, "9999") is None
    assert build_device_info("e1", "9999", model=None) == _device_info(
        "9999", model="WEM Portal"
    )
    assert build_device_info("e1", "1234", model="Heat pump") == _device_info(
        "1234", model="Heat pump"
    )


def _device_info(device_id, **fields):
    """The device info build_device_info should return for entry e1.

    Compared whole, never read by key: DeviceInfo is a dataclass from
    Home Assistant 2026.11, and from 2026.12 every key access is reported.
    """
    from homeassistant.helpers.device_registry import DeviceInfo

    from custom_components.wemportal.utils import device_identifier

    return DeviceInfo(
        identifiers={device_identifier("e1", device_id)},
        name=device_id,
        manufacturer="Weishaupt",
        **{"model": "WEM Portal", **fields},
    )


def test_the_hub_link_is_the_registry_id_and_never_the_deprecated_tuple():
    """via_device is what Home Assistant 2026.9 reports as deprecated; the
    link is the hub's registry id or nothing."""
    from custom_components.wemportal.utils import build_device_info

    info = build_device_info("e1", "1234", hub_device_id="hub-registry-id")

    assert info == _device_info("1234", via_device_id="hub-registry-id")

    # Without a hub id there is nothing to link by.
    assert build_device_info("e1", "1234") == _device_info("1234")


def test_the_device_info_is_built_whole_and_not_set_key_by_key(monkeypatch):
    """Home Assistant 2026.12 reports setting a DeviceInfo field by key, and
    stops taking it in 2027.12: every entity of the integration logged it.
    Built by one constructor call, it is the same on every release - a dict
    up to 2026.10, a dataclass after.

    The stand-in refuses item assignment on every release, so this does not
    wait for the release that reports it.
    """
    from types import MappingProxyType

    from custom_components.wemportal import utils

    monkeypatch.setattr(
        utils, "DeviceInfo", lambda **fields: MappingProxyType(dict(fields))
    )

    info = utils.build_device_info(
        "e1", "1234", sw_version="1.2", hub_device_id="hub-registry-id"
    )

    assert info["sw_version"] == "1.2"
    assert info["via_device_id"] == "hub-registry-id"


def test_device_type_is_recorded_but_kept_out_of_the_entity_data():
    """The entity platforms iterate the data dict and would try to build an
    entity from a stray value."""
    api = _api()
    device_json = {
        "Devices": [
            {
                "ID": 1234,
                "DeviceType": 2,
                "ConnectionStatus": 0,
                "Modules": [{"Index": 0, "Type": 1, "Name": "Heat pump"}],
            }
        ]
    }
    api.make_api_call = lambda *_args, **_kwargs: FakeResponse(device_json)

    api.get_devices()

    assert api.device_types == {"1234": 2}
    assert "DeviceType" not in api.data["1234"]


def test_web_mode_validation_does_not_accept_a_config_that_cannot_poll(monkeypatch):
    """`api` and `both` call api_login() on every cycle, so validating them
    with a web login accepted a configuration that could never poll: setup
    succeeded, then every update failed with an API login the user was never
    told about."""

    from custom_components.wemportal import config_flow
    from custom_components.wemportal.const import CONF_MODE

    tried = []

    def api_login(self):
        tried.append("api")
        raise exceptions.AuthError("no api access")

    def web_login(self):
        tried.append("web")

    monkeypatch.setattr(WemPortalApi, "api_login", api_login)
    monkeypatch.setattr(WemPortalApi, "web_login", web_login)

    class _Hass:
        @staticmethod
        async def async_add_executor_job(function, *args):
            return function(*args)

    data = {"username": "user@example.org", "password": "secret", CONF_MODE: "both"}
    hass = _Hass()

    with pytest.raises(config_flow.InvalidAuth):
        _run(config_flow.validate_input, hass, data)

    assert tried == ["api"], "a failed API login must not fall back to web"


# --- a blocked IP is not a connection problem ---------------------------


def _validate_with(monkeypatch, error):
    """Run the config-flow validation against a login that raises `error`."""
    from custom_components.wemportal import config_flow
    from custom_components.wemportal.const import CONF_MODE

    def api_login(self):
        raise error

    monkeypatch.setattr(WemPortalApi, "api_login", api_login)

    class _Hass:
        @staticmethod
        async def async_add_executor_job(function, *args):
            return function(*args)

    data = {"username": "user@example.org", "password": "secret", CONF_MODE: "api"}
    return asyncio.run(config_flow.validate_input(_Hass(), data))


def test_a_blocked_ip_is_not_reported_as_a_connection_problem(monkeypatch):
    """Upstream #138. "Failed to connect" reads like a network fault and
    invites an immediate retry - against an IP the portal is refusing right
    now, and refuses per IP for twelve hours past its request limit. Every
    retry makes the situation it describes last longer, which is how people
    end up deleting and re-adding the integration to "fix" a blockade."""
    from custom_components.wemportal import config_flow

    refusal = exceptions.ForbiddenError("403")

    with pytest.raises(config_flow.RateLimited):
        _validate_with(monkeypatch, refusal)


def test_an_ordinary_failure_is_still_a_connection_problem(monkeypatch):
    """The broad handler stays for everything that is not a refusal."""
    from custom_components.wemportal import config_flow

    outage = OSError("network down")

    with pytest.raises(config_flow.CannotConnect):
        _validate_with(monkeypatch, outage)


def test_wrong_credentials_are_still_wrong_credentials(monkeypatch):
    from custom_components.wemportal import config_flow

    wrong_password = exceptions.AuthError("bad password")

    with pytest.raises(config_flow.InvalidAuth):
        _validate_with(monkeypatch, wrong_password)


def test_both_flows_have_a_message_for_a_blocked_ip():
    """The step catches it; without the translation the user gets a raw key.

    Named per flow rather than counted: the setup step assigns the key
    inline, the re-authentication step returns it from _credential_error, and
    the options flow has a third spelling again. A single count over the file
    cannot tell which of the three went missing.
    """
    import pathlib

    from custom_components.wemportal import config_flow

    source = pathlib.Path(config_flow.__file__).read_text(encoding="utf-8")
    assert 'errors["base"] = "rate_limited"' in source, "the setup step must say it"
    assert 'return "rate_limited"' in source, "the re-authentication step must say it"

    for name in ("translations/en.json", "translations/de.json"):
        assert _catalogue(name)["config"]["error"].get("rate_limited"), name


def test_the_service_translations_explain_word_values():
    """services.yaml is not what the dialog shows - HA renders the
    translations. The word-value feature lived only in the YAML text, so the
    UI still said "one of the options" and nobody could know "Aus" works."""
    for name in ("translations/en.json", "translations/de.json"):
        description = _catalogue(name)["services"]["set_expert_parameter"]["fields"][
            "value"
        ]["description"]
        assert "Aus" in description, f"{name} does not mention word values"


def _offline_api(status):
    """An api whose single device reports `status` on every call."""
    api = _api()
    api.data = {"1234": {}}
    api.modules = {"1234": {}}
    api.make_api_call = lambda *_args, **_kwargs: FakeResponse(
        {"ConnectionStatus": status, "Errors": [], "GroupTypeDescriptions": []}
    )
    return api


# --- a status nobody could read must not be published as current --------


def _api_with_a_read_status():
    """An api that has read its device status once, successfully."""
    api = _offline_api(0)
    api.make_api_call = lambda *_args, **_kwargs: FakeResponse(
        {"ConnectionStatus": 0, "Errors": [], "GroupTypeDescriptions": []}
    )
    api._fetch_device_status("1234")
    return api


def test_a_single_fault_reads_as_itself():
    from custom_components.wemportal.utils import error_state_and_detail

    assert error_state_and_detail(["E12 Sensor defect"]) == (
        "E12 Sensor defect",
        ["E12 Sensor defect"],
    )
    assert error_state_and_detail([]) == ("none", [])


def test_a_fault_list_too_long_for_a_state_says_how_many_it_dropped():
    """Slicing the joined text at 255 characters and saying nothing is how a
    second active fault disappears while the first still reads like the whole
    story."""
    from homeassistant.const import MAX_LENGTH_STATE_STATE

    from custom_components.wemportal.utils import error_state_and_detail

    faults = [
        f"E{index:02d} something is wrong with a component" for index in range(12)
    ]

    state, detail = error_state_and_detail(faults)

    assert len(state) <= MAX_LENGTH_STATE_STATE
    assert state.endswith(" more)"), state
    assert detail == faults, "the attribute lost faults the state could not hold"
    # The count has to be the real one, not a placeholder.
    kept = state.split(" (+")[0].split(", ")
    assert f"(+{len(faults) - len(kept)} more)" in state


def test_one_fault_too_long_on_its_own_is_cut_and_says_so():
    """Better a marked cut than no state at all - Home Assistant refuses an
    over-long state outright."""
    from homeassistant.const import MAX_LENGTH_STATE_STATE

    from custom_components.wemportal.utils import error_state_and_detail

    faults = ["E01 " + "x" * 400, "E02 second"]

    state, detail = error_state_and_detail(faults)

    assert len(state) <= MAX_LENGTH_STATE_STATE
    assert "..." in state
    assert "(+1 more)" in state
    assert detail == faults


def test_a_single_fault_too_long_on_its_own_claims_no_others():
    """With nothing dropped there is nothing to count: "(+0 more)" reads as
    if the portal had reported a second fault."""
    from homeassistant.const import MAX_LENGTH_STATE_STATE

    from custom_components.wemportal.utils import error_state_and_detail

    faults = ["E01 " + "x" * 400]

    state, detail = error_state_and_detail(faults)

    assert len(state) <= MAX_LENGTH_STATE_STATE
    assert state.endswith("..."), state
    assert "more)" not in state
    assert detail == faults


def test_the_full_fault_list_reaches_the_attribute():
    api = _api_with_a_read_status()
    api.make_api_call = lambda *_args, **_kwargs: FakeResponse(
        {
            "ConnectionStatus": 0,
            "Errors": ["E12 one", "E13 two"],
            "GroupTypeDescriptions": [],
        }
    )

    api._fetch_device_status("1234")

    row = api.data["1234"]["1234-ErrorMessages"]
    assert row.value == "E12 one, E13 two"
    assert row.errors == ["E12 one", "E13 two"]


def test_the_error_attribute_reaches_the_entity():
    """The full list is only worth carrying if it gets past the row."""
    entity = _sensor_from_row(
        "1234-ErrorMessages",
        Reading(
            value="E12 one (+3 more)",
            unit=None,
            friendly_name="Error Messages",
            parameter_id="ErrorMessages",
            errors=["E12 one", "E13 two", "E14 three", "E15 four"],
        ),
    )

    assert entity.extra_state_attributes["Errors"] == [
        "E12 one",
        "E13 two",
        "E14 three",
        "E15 four",
    ]


def test_a_status_that_could_not_be_read_stops_claiming_no_fault():
    """The one direction a fault sensor must never fail in.

    The status rows are written only by a successful read. Left alone when
    one fails, "Has Errors" goes on answering "No" - because nothing is
    known, not because nothing is wrong - and an automation waiting for a
    fault sees the quiet and concludes there is none.
    """
    api = _api_with_a_read_status()
    assert api.data["1234"]["1234-HasErrors"].value == "no"

    def refuse(*_args, **_kwargs):
        raise exceptions.WemPortalError("portal unavailable")

    api.make_api_call = refuse
    api._fetch_device_status("1234")

    assert api.data["1234"]["1234-HasErrors"].value is None
    assert api.data["1234"]["1234-ErrorMessages"].value is None
    assert api.data["1234"]["1234-ConnectionStatus"].value is None


def test_a_status_nobody_could_read_leaves_the_entities_available():
    """ "Unknown" is the honest answer; unavailable would hide the entity
    that exists to explain the situation."""
    from custom_components.wemportal.utils import device_is_reachable

    api = _api_with_a_read_status()

    def refuse(*_args, **_kwargs):
        raise exceptions.WemPortalError("portal unavailable")

    api.make_api_call = refuse
    api._fetch_device_status("1234")

    assert device_is_reachable(api.data, "1234") is True


def test_a_failed_status_read_does_not_stop_parameter_discovery():
    """The raw gate stays: a failed status read says nothing about whether
    the device is there, and stopping discovery over it would turn one
    missed request into an installation with no parameters at all."""
    api = _api_with_a_read_status()

    def refuse(*_args, **_kwargs):
        raise exceptions.WemPortalError("portal unavailable")

    api.make_api_call = refuse
    api._fetch_device_status("1234")

    assert api.data["1234"]["ConnectionStatus"] == 0


@pytest.mark.parametrize(
    ("status", "expected"),
    [(50, "offline"), (7, "wrong_secret"), (8, "busy"), (99, "unknown")],
)
def test_a_device_that_is_not_online_does_not_fail_the_whole_cycle(status, expected):
    """An unreachable device is reported by its OWN entities, not by
    failing the cycle.

    Failing it took every other entity down as well - including the
    connection-status sensor that would have explained the situation -
    discarded a web scrape that had already succeeded this cycle in `both`
    mode, and put the coordinator into a backoff of up to six hours, so the
    device coming back was noticed late. utils.device_is_reachable and the
    platforms' `available` carry this instead.
    """
    api = _offline_api(status)

    api.get_data(enabled_devices=["1234"])

    # Recorded, because that is what the entities read to go unavailable.
    assert api.data["1234"]["1234-ConnectionStatus"].value == expected


def test_the_offline_warning_is_logged_once_per_change(caplog):
    """With the cycle no longer failing, this line is the only running
    commentary - so it must not repeat every few minutes for as long as the
    device stays away, and it must say when the device comes back.
    """
    import logging

    api = _offline_api(50)

    with caplog.at_level(logging.DEBUG):
        for _ in range(3):
            api.get_data(enabled_devices=["1234"])
        warnings = [
            record.getMessage()
            for record in caplog.records
            if record.levelno == logging.WARNING
        ]
        assert len(warnings) == 1, f"repeated every cycle: {warnings}"
        assert "offline" in warnings[0]

        caplog.clear()
        api.make_api_call = lambda *_args, **_kwargs: FakeResponse(
            {
                "ConnectionStatus": 0,
                "Errors": [],
                "Modules": [],
                "GroupTypeDescriptions": [],
            }
        )
        api.get_data(enabled_devices=["1234"])

    assert any(
        "back online" in record.getMessage()
        for record in caplog.records
        if record.levelno == logging.INFO
    ), "recovery went unmentioned"


# --- a failed cycle has to say why ------------------------------------
#
# Note the polarity of _fetch_parameter_values throughout these tests: it
# answers None when the values were refreshed and the REASON when they were
# not, so `is None` is the success case.


def _pollable_module():
    return {
        (0, 1): {
            "Index": 0,
            "Type": 1,
            "Name": "Heat pump",
            "parameters": {"P1": {"ParameterID": "P1"}},
        }
    }


def _api_with_one_pollable_device():
    api = _api()
    api.data = {"1234": {}}
    api.modules = {"1234": _pollable_module()}
    api.get_statistics = lambda *_args, **_kwargs: None
    api._fetch_circuit_times = lambda *_args, **_kwargs: None
    return api


def test_a_failed_cycle_says_why_it_failed():
    """The reason used to stop at a warning and go no further.

    Home Assistant shows the raised message and nothing else, so "all API
    parameter fetches failed this cycle; see the warnings above" asked the
    user to correlate two log lines by timestamp - for something the code
    was holding in a variable at the time.
    """
    api = _api_with_one_pollable_device()

    def make_api_call(url, **_kwargs):
        raise exceptions.WemPortalError("Read timed out. (read timeout=12)")

    api.make_api_call = make_api_call

    with pytest.raises(exceptions.WemPortalError) as excinfo:
        api.get_data(enabled_devices=["1234"])

    message = str(excinfo.value)
    assert "Read timed out" in message, "the cycle failed without saying why"
    assert "…34" in message, "which device failed is not named"
    # The message ends with "open an issue at <tracker>", so it is written to
    # be pasted somewhere public - and a device id belongs to one installation.
    assert "1234" not in message, "the full device id went into a shareable message"


def test_every_failing_device_is_named_not_just_the_first():
    """A cap would read as "that was all of it" to whoever reads the log."""
    api = _api_with_one_pollable_device()
    api.data["5678"] = {}
    api.modules["5678"] = _pollable_module()

    def make_api_call(url, data=None, **_kwargs):
        raise exceptions.WemPortalError(f"device {data['DeviceID']} is unhappy")

    api.make_api_call = make_api_call

    with pytest.raises(exceptions.WemPortalError) as excinfo:
        api.get_data(enabled_devices=["1234", "5678"])

    message = str(excinfo.value)
    assert "1234" in message, message
    assert "5678" in message, message


def test_one_device_that_worked_still_keeps_the_cycle_green():
    """Unchanged by the new message, and the reason the check is
    `failures and not successes` rather than `failures`."""
    api = _api_with_one_pollable_device()
    api.data["5678"] = {}
    api.modules["5678"] = _pollable_module()

    # One answer that satisfies the status read, the refresh and the value
    # read alike - which of the three is being served does not matter here.
    healthy = {
        "ConnectionStatus": 0,
        "Errors": [],
        "Status": 0,
        "JobID": 1,
        "Modules": [{"ModuleIndex": 0, "ModuleType": 1, "Values": []}],
    }

    def make_api_call(url, data=None, **_kwargs):
        if data.get("DeviceID") == 5678:
            raise exceptions.WemPortalError("this one is unhappy")
        return FakeResponse(healthy)

    api.make_api_call = make_api_call

    api.get_data(enabled_devices=["1234", "5678"])


def _switch(value):
    """A switch entity built from one reading, without Home Assistant."""
    from custom_components.wemportal.switch import WemPortalSwitch

    coordinator = types.SimpleNamespace(
        data={"1234": {}},
        api=_api(),
        last_update_success=True,
        async_add_listener=lambda *_args, **_kwargs: None,
    )
    entry = types.SimpleNamespace(entry_id="e1")
    return WemPortalSwitch(
        coordinator,
        entry,
        "1234",
        "Pump",
        Reading(
            value=value,
            unit=None,
            friendly_name="Pump",
            parameter_id="P1",
            module_index=0,
            module_type=1,
        ),
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [(1.0, True), ("Ein", True), (0.0, False), ("Aus", False), (None, None)],
)
def test_missing_switch_reading_is_unknown_not_off(value, expected):
    """`None in WEM_SWITCH_ON_VALUES` is False, so a missing reading looked
    exactly like a real switch-off to any automation watching it."""
    assert _switch(value).is_on is expected


@pytest.mark.parametrize(
    ("value", "expected"), [(1.0, True), (0.0, False), (None, None)]
)
def test_a_missing_reading_is_unknown_on_update_too(value, expected, monkeypatch):
    """The same distinction on the UPDATE path, which is where it matters.

    The constructor runs once, with whatever the first cycle happened to
    deliver; every later reading arrives through _handle_coordinator_update.
    Guarding only the former left a dropped reading looking like a real
    switch-off from the second cycle onwards - and `except KeyError` does
    not help, because the key is there, it just carries no value.
    """
    switch = _switch(1.0)
    monkeypatch.setattr(
        type(switch), "async_write_ha_state", lambda self: None, raising=False
    )
    switch.coordinator.data = {"1234": {"Pump": Reading(value=value)}}

    switch._handle_coordinator_update()

    assert switch.is_on is expected


def _status(value):
    return {"1234": {"1234-ConnectionStatus": Reading(value=value)}}


@pytest.mark.parametrize("state", ["offline", "wrong_secret"])
def test_a_dead_device_is_not_reachable(state):
    """`last_update_success` covers the CYCLE, not the device: with several
    devices, one offline for days still counted as available and kept
    presenting its last reading as current."""
    from custom_components.wemportal.utils import device_is_reachable

    assert device_is_reachable(_status(state), "1234") is False


@pytest.mark.parametrize("state", ["online", "busy", "unknown"])
def test_a_transient_state_stays_reachable(state):
    """Only definitively-dead states count. `busy` is momentary and
    `unknown` just means the status could not be read - treating either as
    unavailable would make entities flicker on a healthy system."""
    from custom_components.wemportal.utils import device_is_reachable

    assert device_is_reachable(_status(state), "1234") is True


def test_a_device_without_a_status_stays_reachable():
    """The scraper's pseudo device never gets a ConnectionStatus. Being
    strict here would mark every scraped sensor unavailable forever and take
    out `web` mode entirely."""
    from custom_components.wemportal.utils import device_is_reachable

    assert (
        device_is_reachable({"0000": {"some-sensor": Reading(value=1)}}, "0000") is True
    )
    assert device_is_reachable({}, "0000") is True
    assert device_is_reachable(None, "0000") is True


def _scraped(*keys):
    return {key: Reading(value=1, unit="°C", platform="sensor") for key in keys}


def test_a_scrape_keeps_the_programme_details_the_schedule_fetch_found():
    """The scrape replaced the whole row, and with it the week the schedule
    fetch had read from the device. The API merge after it brings the value
    back but not the week, and the hourly gate still counts the fetch as
    recent: the sensor showed a bare window until the next schedule read."""
    api = _api()
    api.data = {
        "0000": {
            "ConnectionStatus": 8,  # busy: still the device's week
            "pump-programme": Reading(
                value='{"MO-1":"06:00-10:10"}',
                circuit_times_day=A_FED_WEEK,
                possible_values=[1, 2, 3],
            ),
        }
    }
    api.modules = {"0000": {ModuleRef(1, 1): {"parameters": {"Programme": {}}}}}
    api.scraping_mapper = {("0000", ModuleRef(1, 1), "Programme"): ["pump-programme"]}
    api._previous_scraper_keys = {"pump-programme"}

    api._merge_webscraping_data(
        "0000", {"pump-programme": Reading(value='{"MO-1":"06:00-10:10"}')}
    )

    row = api.data["0000"]["pump-programme"]
    assert row.circuit_times_day == A_FED_WEEK, "the scrape threw the week away"
    assert row.possible_values == [1, 2, 3]


def test_a_scrape_carries_the_week_only_on_the_row_its_fetch_maintains():
    """The fetch refreshes and drops the week on the first mapped row alone;
    carried on a second one too, that copy was never refreshed again."""
    api = _api()
    api.data = {
        "0000": {
            "ConnectionStatus": 0,
            "pump-programme": Reading(
                value='{"MO-1":"06:00-10:10"}', circuit_times_day=A_FED_WEEK
            ),
            "circuit-programme": Reading(
                value='{"MO-1":"06:00-10:10"}', circuit_times_day=A_FED_WEEK
            ),
        }
    }
    api.modules = {"0000": {ModuleRef(1, 1): {"parameters": {"Programme": {}}}}}
    api.scraping_mapper = {
        ("0000", ModuleRef(1, 1), "Programme"): ["pump-programme", "circuit-programme"]
    }
    api._previous_scraper_keys = {"pump-programme", "circuit-programme"}

    api._merge_webscraping_data(
        "0000",
        {
            "pump-programme": Reading(value='{"MO-1":"06:00-10:10"}'),
            "circuit-programme": Reading(value='{"MO-1":"06:00-10:10"}'),
        },
    )

    assert api.data["0000"]["pump-programme"].circuit_times_day == A_FED_WEEK
    assert api.data["0000"]["circuit-programme"].circuit_times_day is None


def test_a_scrape_that_empties_the_merge_map_drops_the_week():
    """A changed page empties the map, and a programme dropped in the same
    cycle then has no row to take its week from: carried on by every scrape
    after, it outlived the programme for good. Dropped with the map, the week
    comes back with the next schedule read."""
    api = _api()
    api.data = {
        "0000": {
            "ConnectionStatus": 0,
            "pump-programme": Reading(
                value='{"MO-1":"06:00-10:10"}', circuit_times_day=A_FED_WEEK
            ),
        }
    }
    api.scraping_mapper = {("0000", ModuleRef(1, 1), "Programme"): ["pump-programme"]}
    api._previous_scraper_keys = {"pump-programme"}

    api._merge_webscraping_data(
        "0000",
        {
            "pump-programme": Reading(value='{"MO-1":"07:00-11:00"}'),
            "pump-new-row": Reading(value=1.0),
        },
    )

    assert api.data["0000"]["pump-programme"].circuit_times_day is None


def test_a_scrape_drops_the_week_of_a_module_gone_from_the_device_list():
    """The merge map outlives the module that fed it: gone from the device
    list, its programme is read by no schedule fetch and forgotten by no
    re-read, and every scrape carried its last week on for the session."""
    api = _api()
    api.data = {
        "0000": {
            "ConnectionStatus": 0,
            "pump-programme": Reading(
                value='{"MO-1":"06:00-10:10"}', circuit_times_day=A_FED_WEEK
            ),
        }
    }
    api.modules = {"0000": {}}
    api.scraping_mapper = {("0000", ModuleRef(1, 1), "Programme"): ["pump-programme"]}
    api._previous_scraper_keys = {"pump-programme"}

    api._merge_webscraping_data(
        "0000", {"pump-programme": Reading(value='{"MO-1":"06:00-10:10"}')}
    )

    assert api.data["0000"]["pump-programme"].circuit_times_day is None


def test_a_relabelled_scraper_row_is_reported(caplog):
    """Scraped sensors are keyed by their portal labels - there is no stable
    id to use instead, since the row's entityvalue embeds the current VALUE
    and changes with every reading. A relabelled row therefore lands under a
    different key. Nothing can prevent that, but it must not happen
    silently."""
    import logging

    api = _api()
    api._merge_webscraping_data("0000", _scraped("pump-flow", "pump-return"))

    with caplog.at_level(logging.WARNING):
        api._merge_webscraping_data("0000", _scraped("pump-flow", "pump-return-temp"))

    assert "no longer appear" in caplog.text
    assert "pump-return" in caplog.text
    assert "pump-return-temp" in caplog.text


def test_the_relabel_warning_names_the_language_setting(caplog):
    """The likeliest cause by far, and the only one the reader can undo.

    Reported as a portal rename, a language switch someone made themselves in
    the portal's account settings reads like a fault in the integration - it
    cost an evening of looking for one.
    """
    import logging

    api = _api()
    api._merge_webscraping_data("0000", _scraped("pump-flow"))

    with caplog.at_level(logging.WARNING):
        api._merge_webscraping_data("0000", _scraped("pump-vorlauf"))

    assert "language" in caplog.text


def test_the_relabel_warning_does_not_promise_entities_that_appear_now(caplog):
    """The message has been wrong twice about WHEN the new entities come.

    First it claimed the new labels "become NEW entities", so the reader went
    looking for entities that could not exist yet. Then it said "the next
    restart" - true when entities were built once at setup, and stale since
    the builder started making them as readings appear. This test pinned the
    second wording, which kept it alive. Then "on a later cycle", which this
    test pinned too - but the builder runs on the very update that brings the
    new rows (test_a_reading_that_appears_on_a_later_cycle_gets_an_entity), so
    the new entities exist as the warning is read. A portal fault that
    relabelled everything for one cycle left a set of them behind, and
    nobody could tell where they came from. What holds: the existing sensors
    go unknown now, and the new ones are there already.
    """
    import logging

    api = _api()
    api._merge_webscraping_data("0000", _scraped("pump-flow"))

    with caplog.at_level(logging.WARNING):
        api._merge_webscraping_data("0000", _scraped("pump-vorlauf"))

    assert "unknown" in caplog.text
    assert "right away" in caplog.text
    assert "later cycle" not in caplog.text, "the new entities are promised for later"
    assert "restart" not in caplog.text, "the pre-builder timing is back"


def test_a_stable_scrape_says_nothing(caplog):
    """No warning on an unchanged cycle, nor on the very first one - there is
    nothing to compare a first scrape against."""
    import logging

    api = _api()
    with caplog.at_level(logging.WARNING):
        api._merge_webscraping_data("0000", _scraped("pump-flow"))
        api._merge_webscraping_data("0000", _scraped("pump-flow"))

    assert "no longer appear" not in caplog.text


def test_a_purely_added_row_is_not_a_relabel(caplog):
    """A genuinely new parameter is not a relabel, and saying so would train
    the user to ignore the message."""
    import logging

    api = _api()
    api._merge_webscraping_data("0000", _scraped("pump-flow"))

    with caplog.at_level(logging.WARNING):
        api._merge_webscraping_data("0000", _scraped("pump-flow", "pump-new"))

    assert "no longer appear" not in caplog.text


def test_the_service_value_field_does_not_impose_a_percent_range():
    """Expert parameters are not all percentages - temperatures, times and
    curves are among them, and the data model knows half steps
    (NUMBER_STEP_HALF), which a step of 1 silently blocked. The real check is
    on write, against the option list the device itself offers.

    A text field rather than a number one, because an option that sits beside
    the scale is named by its word ("Aus") and a number selector cannot
    express that. It settles the original question by construction too: a
    text field states no minimum, no maximum and no step at all.
    """
    from pathlib import Path

    import yaml

    p = Path(__file__).resolve().parent.parent / "custom_components" / "wemportal"
    spec = yaml.safe_load((p / "services.yaml").read_text(encoding="utf-8"))
    selector = spec["set_expert_parameter"]["fields"]["value"]["selector"]

    assert "number" not in selector, (
        "a number field cannot express the options that are not numbers, and "
        "carries a range and a step this parameter may not have"
    )
    assert "text" in selector


# --- stored options are held to their floors --------------------------


def test_a_stored_interval_below_the_floor_is_raised(caplog):
    """The floors live in the options-flow schema, which only validates what
    the user types NOW.

    An interval saved by an older release - back when the API floor was ten
    seconds - was read back verbatim on every start, so an installation
    configured once at one second kept polling at one second forever. The UI
    does not reveal it either: the form shows the stored value as if it were
    legal.
    """
    import logging

    from custom_components.wemportal.const import (
        CONF_SCAN_INTERVAL_API,
        MIN_SCAN_INTERVAL_API_SECONDS,
    )
    from custom_components.wemportal.utils import clamped_scan_interval

    with caplog.at_level(logging.WARNING):
        value = clamped_scan_interval(
            {CONF_SCAN_INTERVAL_API: 1},
            CONF_SCAN_INTERVAL_API,
            300,
            MIN_SCAN_INTERVAL_API_SECONDS,
        )

    assert value == MIN_SCAN_INTERVAL_API_SECONDS
    assert "minimum" in caplog.text, "silently corrected values are hard to diagnose"


@pytest.mark.parametrize(
    ("stored", "expected"),
    [(900, 900), (60, 60), (None, 300), ("", 300), ("abc", 300), ({}, 300)],
)
def test_a_usable_stored_interval_survives(stored, expected):
    """Only values below the floor - and unusable ones - are touched."""
    from custom_components.wemportal.utils import clamped_scan_interval

    options = {} if stored is None else {"k": stored}
    assert clamped_scan_interval(options, "k", 300, 60) == expected


def test_a_stored_interval_too_large_for_a_timer_is_held_to_the_ceiling():
    """The form holds what is typed now; a value stored before it did is read
    back as it was saved, and setup fails on a timer that large."""
    from custom_components.wemportal.const import (
        CONF_EXPERT_POLL_INTERVAL,
        MAX_INTERVAL_SECONDS,
    )
    from custom_components.wemportal.expert_controller import poll_interval_minutes
    from custom_components.wemportal.utils import clamped_scan_interval

    stored = types.SimpleNamespace(options={CONF_EXPERT_POLL_INTERVAL: 10**15})

    assert clamped_scan_interval({"k": 10**15}, "k", 300, 60) == MAX_INTERVAL_SECONDS
    assert poll_interval_minutes(stored) == MAX_INTERVAL_SECONDS // 60


def test_the_api_applies_the_floor_to_a_stored_interval():
    """End of the same path: the value the api actually polls with."""
    from datetime import timedelta

    from homeassistant.const import CONF_SCAN_INTERVAL

    from custom_components.wemportal.const import CONF_MODE, CONF_SCAN_INTERVAL_API

    api = WemPortalApi(
        "user@example.org",
        "secret",
        config={CONF_MODE: "both", CONF_SCAN_INTERVAL: 1, CONF_SCAN_INTERVAL_API: 1},
    )

    assert api.scan_interval == timedelta(seconds=60)
    assert api.scan_interval_api == timedelta(seconds=60)
    assert api.update_interval == timedelta(seconds=60)


def test_yaml_configuration_is_declared_unsupported(caplog):
    """hassfest warns on every run when async_setup exists without a
    CONFIG_SCHEMA, and a stray `wemportal:` block would otherwise be
    accepted in silence instead of being called out.

    Home Assistant's helper does not raise on such a block - it reports it
    and carries on - so this pins the report, not an exception.
    """
    import logging

    from custom_components.wemportal import CONFIG_SCHEMA
    from custom_components.wemportal.const import DOMAIN

    # An empty configuration.yaml is fine - the integration is UI-only.
    CONFIG_SCHEMA({})

    with caplog.at_level(logging.ERROR):
        CONFIG_SCHEMA({DOMAIN: {"username": "user@example.org"}})

    assert "does not support YAML setup" in caplog.text


def test_a_returning_device_becomes_eligible_for_parameter_discovery():
    """get_parameters() gates on the UNPREFIXED ConnectionStatus, which used
    to be written only by get_devices() - once per session.

    A device that was offline when Home Assistant started therefore never had
    its parameters discovered, not even after it came back, because the gate
    still saw the status from the moment of startup. Only a reload fixed it.
    """
    api = _api()
    api.data = {"1234": {"ConnectionStatus": 50}}
    api.modules = {"1234": {}}
    api.make_api_call = lambda *_args, **_kwargs: FakeResponse(
        {"ConnectionStatus": 0, "Errors": [], "GroupTypeDescriptions": []}
    )

    assert api._fetch_device_status("1234") is True
    assert api.data["1234"]["ConnectionStatus"] == 0, "the discovery gate stayed stale"


@pytest.mark.parametrize(
    "answer",
    [{}, {"ConnectionStatus": None, "Errors": None}],
    ids=["field missing", "field null"],
)
def test_a_status_answer_without_a_status_is_a_failed_read(caplog, answer):
    """An answer that does not say is not an answer that says "unknown" -
    whether the field is missing or sent as null, which this portal does.

    `.get("ConnectionStatus", -1)` turned a payload with the field missing
    into the "unknown" state - which this method reports as a SUCCESSFUL read
    of a device that is not online, so it returned False and the parameter
    read never ran. The error sensors went out at the same time saying there
    are no errors, on evidence nobody had.

    The path for an unreadable status is right there and does the opposite:
    it clears what it cannot vouch for and returns True, so the parameters
    still get their chance. This just has to reach it.
    """
    import logging

    from custom_components.wemportal.wemportalapi import DEVICE_STATUS_ROWS

    api = _api()
    # Filled from an earlier, successful read, so the assertion below is
    # about this answer clearing them rather than about them never existing.
    api.data = {
        "1234": {
            "ConnectionStatus": 0,
            **{f"1234-{name}": Reading(value="No") for name in DEVICE_STATUS_ROWS},
        }
    }
    api.modules = {"1234": {}}
    api.make_api_call = lambda *_args, **_kwargs: FakeResponse(answer)

    # info, not warning: an unreadable status is the device becoming
    # unavailable, which Home Assistant's rule puts at info level - said once
    # here and once when it can be read again.
    with caplog.at_level(logging.INFO):
        assert api._fetch_device_status("1234") is True, (
            "a payload with no status ended the device's cycle, so the "
            "parameters were never read"
        )

    still_claimed = {
        name
        for name in DEVICE_STATUS_ROWS
        if api.data["1234"][f"1234-{name}"].value is not None
    }
    assert not still_claimed, (
        f"{sorted(still_claimed)} were published from an answer that carried "
        "no status at all"
    )
    assert "Cannot read the status of device" in caplog.text


# --- what counts as a successful API answer ---------------------------


def test_an_empty_value_read_is_not_a_refreshed_device():
    """HTTP 200 with no modules in it is not data.

    The mapper simply finds nothing to walk, so this returned True and the
    cycle was reported as successful - leaving every entity presenting its
    previous reading as current.
    """
    api = _api()
    api.data = {"1234": {}}
    api.modules = {"1234": {(0, 1): {"Index": 0, "Type": 1, "parameters": {"P1": {}}}}}
    api.make_api_call = lambda *_args, **_kwargs: FakeResponse({"Modules": []})

    assert isinstance(api._fetch_parameter_values("1234"), str)


def test_a_device_without_modules_is_not_turned_into_a_failure():
    """The guard keys on what was REQUESTED, so a device that genuinely has
    no modules must not start failing every cycle."""
    api = _api()
    api.data = {"1234": {}}
    api.modules = {"1234": {}}
    api.make_api_call = lambda *_args, **_kwargs: FakeResponse({"Modules": []})

    assert api._fetch_parameter_values("1234") is NoRead.NOTHING_TO_READ


class _BodyResponse(FakeResponse):
    """A response whose body is present but is not JSON - an HTML error or
    maintenance page served with HTTP 200."""

    def __init__(self, content):
        super().__init__({})
        self.content = content

    def json(self):
        raise ValueError("not json")


def test_a_write_answered_with_a_page_is_not_a_completed_write():
    """Reported as success, this told the user their heating parameter had
    been changed when it had not."""
    api = _api_after_a_poll()
    api.make_api_call = lambda *_args, **_kwargs: _BodyResponse(
        b"<html>Service unavailable</html>"
    )

    with pytest.raises(exceptions.ParameterChangeError):
        api.change_value("1234", "P1", 0, 1, 21.0)


def test_an_empty_write_response_is_no_longer_taken_for_success():
    """This used to pass, on the assumption that a bare acknowledgement is
    how the portal confirms a write.

    The assumption was never verified, and the real response settles it: a
    successful write answers with a body carrying Status 0. An empty one is
    therefore not a confirmation of anything.
    """
    api = _api_after_a_poll()
    api.make_api_call = lambda *_args, **_kwargs: _BodyResponse(b"")

    with pytest.raises(exceptions.ParameterChangeError):
        api.change_value("1234", "P1", 0, 1, 21.0)


# --- the scrape backoff is not skipped after a recovery ---------------


def test_the_scrape_backoff_survives_a_fresh_api_instance():
    """`last_scraping_update is None` short-circuited past the backoff check.

    That is true on every fresh WemPortalApi - and the coordinator builds one
    whenever it recovers from repeated errors, so the scrape backoff was
    skipped precisely after the failures that set it.
    """
    from custom_components.wemportal.const import CONF_MODE

    api = _api(config={CONF_MODE: "both"})
    api.spider_wait_interval = 3
    api.last_scraping_update = None
    api.valid_login = True
    api._devices_fetched_this_session = True
    api.modules = {}
    scrapes = []
    api.fetch_webscraping_data = lambda: scrapes.append(True) or {}
    api.get_data = lambda *_args, **_kwargs: None

    api._fetch_data(enabled_devices=None)

    assert scrapes == [], "the scraper ran while its backoff was active"
    assert api.spider_wait_interval == 2, "the backoff must count down instead"


# --- an unloaded entry must not keep writing to the portal ------------


def _write_entity(api, monkeypatch):
    """An expert entity whose executor runs inline and whose portal client
    records that it was constructed at all."""
    from custom_components.wemportal import expert_writer

    entity = _expert_entity(api)
    # As async_added_to_hass does before any write can arrive: the write's
    # read-back is applied through the controller, and the controller only
    # knows the entities attached to it. Left detached, the confirmed value
    # never reaches the entity - which is the wiring the real path relies on.
    entity._config_entry.runtime_data.expert.attach_entity(entity)
    built = []

    class _Client:
        def __init__(self, *_args, **_kwargs):
            built.append(True)

        def write_parameter(self, *_args, **_kwargs):
            # The real type, not a stand-in with the fields this test happens
            # to need: a stand-in silently goes out of date when the state
            # grows one, and the entity reads whatever it grew.
            return expert_writer.ExpertParameterState(21.0, [], {})

    monkeypatch.setattr(expert_writer, "WemPortalExpertClient", _Client)

    async def run_inline(function, *args):
        return function(*args)

    entity.hass.async_add_executor_job = run_inline
    entity.hass.async_create_task = lambda coro: coro.close()
    entity.async_write_ha_state = lambda: None
    return entity, built


def _refusing_write_entity(api, monkeypatch, error):
    """The same entity, with a portal that refuses the write."""
    from custom_components.wemportal import expert_writer

    entity, built = _write_entity(api, monkeypatch)

    class _RefusingClient:
        def __init__(self, *_args, **_kwargs):
            built.append(True)

        def write_parameter(self, *_args, **_kwargs):
            raise error

    monkeypatch.setattr(expert_writer, "WemPortalExpertClient", _RefusingClient)
    return entity


def test_a_failed_write_reaches_whoever_asked_for_it(monkeypatch):
    """A write that the portal refused must fail the service call.

    The write ran as a background task and the call returned at once, so the
    outcome only ever reached the log and a notification. An automation was
    told its write succeeded whatever happened, and could carry on as if the
    heating had been set. Home Assistant's own rule for entity methods is
    that a communication failure raises HomeAssistantError.
    """

    from homeassistant.exceptions import HomeAssistantError

    from custom_components.wemportal import exceptions as wem_exceptions

    api = _api()
    entity = _refusing_write_entity(
        api, monkeypatch, wem_exceptions.ParameterWriteError("the portal refused it")
    )

    with pytest.raises(HomeAssistantError):
        _run(entity.async_set_native_value, 21.0)


def test_a_refusal_corrects_the_range_that_caused_it(monkeypatch):
    """Otherwise the entity keeps offering a range the portal has moved past.

    A heating parameter's limits can depend on other settings, so a range read
    weeks ago need not still hold - and the auto-poll that would notice is off
    by default.

    Calls the entity method directly, which is NOT the full path: Home
    Assistant validates a value against the published min/max before asking
    the entity, so a value outside the published range never reaches this
    code. What is covered here is the case that does reach it - a value the
    published range still admits and the portal refuses.
    """

    from homeassistant.exceptions import HomeAssistantError

    from custom_components.wemportal import exceptions as wem_exceptions

    entity = _refusing_write_entity(
        _api(),
        monkeypatch,
        wem_exceptions.ParameterWriteError(
            "value not allowed", state=_read_state(5.0, [1.0, 1.5, 2.0])
        ),
    )
    entity._apply_state(_read_state(50.0, [10.0, 15.0, 20.0]))

    with pytest.raises(HomeAssistantError):
        _run(entity.async_set_native_value, 50.0)

    assert entity.native_min_value == 1.0
    assert entity.native_max_value == 2.0
    assert entity.native_value == 5.0


def test_a_write_that_fails_with_a_plain_error_still_reaches_the_caller(monkeypatch):
    """Not every failure arrives as a HomeAssistantError.

    A socket timeout, a parse error, anything the portal client did not
    anticipate - Home Assistant only surfaces HomeAssistantError to the
    caller, so those have to be wrapped rather than passed on as they are.

    Its own test because the one above cannot cover it: ParameterWriteError
    IS a HomeAssistantError, via WemPortalError, so it exercises only the
    pass-through branch. A mutation turning the wrapping branch into a bare
    `return` stayed green until this existed.
    """

    from homeassistant.exceptions import HomeAssistantError

    api = _api()
    entity = _refusing_write_entity(
        api, monkeypatch, TimeoutError("the portal did not answer")
    )

    with pytest.raises(HomeAssistantError):
        _run(entity.async_set_native_value, 21.0)


def test_a_successful_write_leaves_the_verified_value_behind(monkeypatch):
    """The counter-test: awaiting the write must not lose what it returns."""
    api = _api()
    entity, built = _write_entity(api, monkeypatch)

    asyncio.run(entity.async_set_native_value(21.0))

    assert built == [True]
    assert entity.native_value == 21.0
    assert entity._write_in_progress is False


def test_a_write_stopped_by_a_teardown_reaches_the_caller_too(monkeypatch):
    """Reversed today, and the earlier reasoning was wrong.

    It said nobody was waiting on the outcome. Somebody is: the write is
    awaited now, so the service call or automation that asked for it is still
    holding on, and returning quietly told it the heating had been set when
    nothing reached the portal. That the configuration went away is a reason
    for the write not to happen, not a reason to report that it did.
    """

    from homeassistant.exceptions import HomeAssistantError

    from custom_components.wemportal import exceptions as wem_exceptions

    api = _api()
    entity = _refusing_write_entity(
        api, monkeypatch, wem_exceptions.ExpertOperationAborted("entry is unloading")
    )

    with pytest.raises(HomeAssistantError):
        _run(entity.async_set_native_value, 21.0)

    assert entity._write_in_progress is False


def test_a_removed_entity_does_not_open_a_portal_session(monkeypatch):
    """Cancelling the task cannot stop the write.

    The portal call runs in an executor thread, and cancelling cancels the
    AWAIT, not the thread - so a write kept going against the portal with the
    credentials of an entry that was being torn down. Python cannot kill a
    thread; what it can do is refuse to START, which is exactly the case that
    matters (teardown races the thread pool).
    """

    from homeassistant.exceptions import HomeAssistantError

    api = _api()
    entity, built = _write_entity(api, monkeypatch)
    entity._removed = True

    # Raising is the point of the abort, not a side effect of it: whoever is
    # waiting on the call must not be told the heating was set. What this
    # test is about is the line below it - no session was opened at all.
    with pytest.raises(HomeAssistantError):
        _run(entity._async_write, 21.0)

    assert built == [], "a write opened a portal session after removal"
    assert entity._write_in_progress is False


def test_a_normal_write_still_reaches_the_portal(monkeypatch):
    """The guard must not disable writing altogether."""
    api = _api()
    entity, built = _write_entity(api, monkeypatch)

    asyncio.run(entity._async_write(21.0))

    assert built == [True]
    assert entity.native_value == 21.0


def _entry_unloads(entity):
    entity._config_entry.runtime_data.begin_unload()


def _entry_reloads(entity):
    from custom_components.wemportal.models import WemPortalData

    entity._config_entry.runtime_data = WemPortalData(api=_api(), coordinator=None)


@pytest.mark.parametrize("teardown", [_entry_unloads, _entry_reloads])
def test_an_expert_write_stops_when_its_entry_goes_away_during_the_login(
    monkeypatch, teardown
):
    """The entity's abort gate asked only whether the entity was removed.

    An unload announces itself before the platforms come down, and the
    entity is removed only at the end of that - so a write whose login was
    still running when the unload began passed every later gate and sent its
    POST into an entry being torn down. A reload leaves the entity's entry
    holding a new state the write does not belong to. Every other expert
    operation already refused both.
    """
    from types import SimpleNamespace

    from homeassistant.exceptions import HomeAssistantError

    from custom_components.wemportal import expert_writer

    entity = _expert_entity(_api())
    entity._config_entry.runtime_data.expert.attach_entity(entity)
    entity.async_write_ha_state = lambda: None

    async def run_inline(function, *args):
        return function(*args)

    entity.hass.async_add_executor_job = run_inline
    entity.hass.async_create_task = lambda coro: coro.close()
    posts = []

    class _Session:
        def post(self, url, **_kwargs):
            posts.append(url)
            return SimpleNamespace(status_code=200, text="ok", url=url)

        def close(self):
            pass

    def login(client):
        client.session = _Session()
        teardown(entity)

    def form(_client, _entityvalue, **_kwargs):
        return expert_writer.ExpertParameterState(21.0, [20.0, 21.0, 22.0], {})

    monkeypatch.setattr(expert_writer.WemPortalExpertClient, "_login", login)
    monkeypatch.setattr(expert_writer.WemPortalExpertClient, "_fetch_form", form)

    with pytest.raises(HomeAssistantError):
        _run(entity.async_set_native_value, 22.0)

    assert posts == [], "the write reached the portal after its entry went away"
    assert entity._removed is False, "the case is the window before removal"


def test_a_rejected_refresh_is_not_read_as_a_fresh_measurement():
    """The portal answers a REFUSED refresh with HTTP 200 and a non-zero
    Status, exactly like the login does.

    Only JobID was read, so a rejection went unnoticed - and without a JobID
    the read falls back to the most recent job, which is the PREVIOUS
    measurement. Its values were then booked as a fresh reading.
    """
    api = _api()
    api.data = {"1234": {}}
    api.modules = {"1234": {(0, 1): {"Index": 0, "Type": 1, "parameters": {"P1": {}}}}}
    urls = []

    def make_api_call(url, **_kwargs):
        urls.append(url)
        return FakeResponse({"Status": 3, "Message": "refresh refused"})

    api.make_api_call = make_api_call

    assert isinstance(api._fetch_parameter_values("1234"), str)
    assert len(urls) == 1, "the read must not happen after a refused refresh"


def test_a_refresh_without_a_status_field_still_works():
    """Not every response carries Status; absence must not fail the cycle."""
    api = _api()
    api.data = {"1234": {}}
    api.modules = {"1234": {(0, 1): {"Index": 0, "Type": 1, "parameters": {"P1": {}}}}}
    api.make_api_call = lambda *_args, **_kwargs: FakeResponse(
        {"Modules": [{"ModuleIndex": 0, "ModuleType": 1, "Values": []}]}
    )

    assert api._fetch_parameter_values("1234") is None


def test_a_fresh_api_starts_clean():
    """A normal first start must not inherit anything."""
    api = _api()

    assert (
        api.spider_wait_interval,
        api.spider_retry_count,
        api.last_scraping_update,
    ) == (0, 0, None)


class _RecordingSession:
    """Fails the test if anything is actually sent."""

    def __init__(self):
        self.posts = []

    def post(self, url, **kwargs):
        self.posts.append(url)
        raise AssertionError("the write reached the portal")

    def close(self):
        pass


def test_the_write_is_stopped_directly_before_the_portal_is_changed():
    """The gate that matters sits immediately before the writing request.

    An unload can land at any point, and everything up to that request is
    reads - the login alone is several requests and takes seconds. So the
    abort is made TRUE only once the form has been read, which no earlier
    check can catch: only the gate in front of the POST can.
    """
    from custom_components.wemportal import expert_writer

    unloaded = []

    def gate():
        if unloaded:
            raise expert_writer.ExpertOperationAborted("unloaded")

    client = expert_writer.WemPortalExpertClient(
        "user@example.org",
        "secret",
        abort_check=gate,
    )
    session = _RecordingSession()
    client.session = session
    client._login = lambda: None
    client.close = lambda: None

    def fetch_form(*_args, **_kwargs):
        # The unload happens WHILE the form is being read, i.e. after every
        # gate except the last one.
        unloaded.append(True)
        return expert_writer.ExpertParameterState(20.0, [20.0, 21.0], {})

    client._fetch_form = fetch_form

    with pytest.raises(expert_writer.ExpertOperationAborted):
        client.write_parameter("A" * 36, 21.0)

    assert session.posts == [], "the parameter was written after the unload"


def test_a_batch_read_stops_between_parameters_when_the_entry_goes_away():
    """The auto-poll reads several ids on one session, so an unload halfway
    through kept navigating the portal for the rest of the batch - with the
    credentials of an entry being torn down. Cancelling the poll cancels the
    await, not this thread; only looking before the next request can stop it.
    """
    from custom_components.wemportal import expert_writer

    read = []
    unloaded = []

    def gate():
        if unloaded:
            raise expert_writer.ExpertOperationAborted("unloaded")

    client = expert_writer.WemPortalExpertClient(
        "user@example.org", "secret", abort_check=gate
    )
    client._login = lambda: None
    client.close = lambda: None

    def fetch_form(entityvalue, *_args, **_kwargs):
        read.append(entityvalue)
        unloaded.append(True)
        return expert_writer.ExpertParameterState(20.0, [20.0], {})

    client._fetch_form = fetch_form

    with pytest.raises(expert_writer.ExpertOperationAborted):
        client.read_many(["a" * 36, "b" * 36, "c" * 36])

    assert len(read) == 1, f"the batch kept reading after the unload: {len(read)}"


def test_the_auto_poll_hands_its_read_a_stop_gate(monkeypatch):
    """The gate above only helps if one is actually handed over.

    The write path passed one and the read path did not, so the batch read had
    nothing to check - the entity write could be stopped mid-teardown and the
    scheduled read could not.
    """
    from custom_components.wemportal import expert_controller, expert_writer

    class _Client:
        def __init__(self, *_args, **kwargs):
            self._abort = kwargs.get("abort_check")

        def read_many(self, _ids):
            if self._abort is not None:
                self._abort()
            return {}

    monkeypatch.setattr(expert_writer, "WemPortalExpertClient", _Client)

    def gate():
        raise exceptions.ExpertOperationAborted("unloaded")

    entry = types.SimpleNamespace(data={}, options={})
    api = types.SimpleNamespace(
        check_expert_cooldown=lambda: None,
        activate_expert_cooldown=lambda *_args: None,
        expert_cookies={},
    )

    with pytest.raises(exceptions.ExpertOperationAborted):
        expert_controller.read_expert_values(entry, api, ["a" * 36], gate)


def test_a_batch_read_without_an_abort_reads_everything():
    """The gate must not cost the ordinary case - without this the test above
    would pass on a client that reads nothing at all."""
    from custom_components.wemportal import expert_writer

    client = expert_writer.WemPortalExpertClient("user@example.org", "secret")
    client._login = lambda: None
    client.close = lambda: None
    client._fetch_form = lambda *_args, **_kwargs: expert_writer.ExpertParameterState(
        20.0, [20.0], {}
    )

    result = client.read_many(["a" * 36, "b" * 36])

    assert len(result) == 2


def test_a_parameter_taken_off_and_put_back_is_asked_at_once():
    """Taking a slot off ends what is known about its id, the daily ration
    included: put back, a reported id otherwise sat out the rest of its day
    without a read."""
    from custom_components.wemportal import expert_controller

    controller = expert_controller.ExpertController()
    entity = types.SimpleNamespace(entityvalue="a" * 36)
    controller.attach_entity(entity)
    controller._reported_asked_at[entity.entityvalue] = expert_controller.monotonic()
    assert not controller._is_due(entity.entityvalue), "the control case is due"

    controller.detach_entity(entity)
    controller.attach_entity(entity)

    assert controller._is_due(entity.entityvalue)


def test_a_parameter_that_keeps_failing_to_read_is_warned_once(caplog):
    """Every cycle builds a new client, and each warned about the same id
    failing the same way - hourly, for every slot, for as long as a dialog
    stayed broken. Said again when it reads, and when the reason changes."""
    from custom_components.wemportal import expert_writer

    reasons = ["the dialog never filled", "the dialog never filled", None]

    def cycle():
        client = expert_writer.WemPortalExpertClient("dampened@example.org", "x")
        client._login = lambda: None
        client.close = lambda: None
        reason = reasons.pop(0)

        def fetch(*_args, **_kwargs):
            if reason:
                raise RuntimeError(reason)
            return expert_writer.ExpertParameterState(20.0, [20.0], {})

        client._fetch_form = fetch
        client.read_many(["a" * 36])

    with caplog.at_level(logging.DEBUG):
        cycle()
        cycle()
        cycle()

    warned = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warned) == 1, [r.getMessage() for r in warned]
    assert "reads again" in caplog.text, "the recovery was never said"


def test_a_batch_read_stops_at_a_session_found_dead():
    """A dialog sent to the login page is the session, not that id: the batch
    went on with every further id over the same dead session - one more trip
    to the login page each - and booked them all as unreadable ids."""
    from custom_components.wemportal import expert_writer

    read = []
    client = expert_writer.WemPortalExpertClient("user@example.org", "secret")
    client._login = lambda: None
    client.close = lambda: None

    def fetch_form(entityvalue, *_args, **_kwargs):
        read.append(entityvalue)
        raise exceptions.AuthError("redirected to login when fetching the form")

    client._fetch_form = fetch_form

    with pytest.raises(exceptions.AuthError):
        client.read_many(["a" * 36, "b" * 36, "c" * 36])
    assert len(read) == 1, f"the batch kept reading on a dead session: {len(read)}"


def test_a_discovery_stops_at_a_session_found_dead():
    """Same for the module walk: each further module went to the login page,
    and the search then reported "nothing found" instead of failing."""
    from custom_components.wemportal import expert_writer

    walked = []
    client = expert_writer.WemPortalExpertClient("user@example.org", "secret")
    client._login = lambda: None
    client.close = lambda: None

    def fetch_module_page(module):
        walked.append(module)
        raise exceptions.AuthError("session expired during navigation")

    client._fetch_module_page = fetch_module_page

    with pytest.raises(exceptions.AuthError):
        client.discover([{"label": "one"}, {"label": "two"}])
    assert len(walked) == 1, f"the walk went on on a dead session: {len(walked)}"


def test_a_write_without_an_abort_still_goes_through():
    """The gate must not block ordinary writes - without it the test above
    would pass on a client that never writes anything at all."""
    from custom_components.wemportal import expert_writer

    client = expert_writer.WemPortalExpertClient("user@example.org", "secret")
    session = _RecordingSession()
    client.session = session
    client._login = lambda: None
    client.close = lambda: None
    client._fetch_form = lambda *_args, **_kwargs: expert_writer.ExpertParameterState(
        20.0, [20.0, 21.0], {}
    )

    with pytest.raises(AssertionError, match="reached the portal"):
        client.write_parameter("A" * 36, 21.0)

    assert session.posts, "the write never got as far as the portal"


def test_an_unreadable_refresh_answer_does_not_serve_the_previous_job():
    """Unreadable is not the same as "no status given".

    Falling through left the read without a JobID, and without one the server
    returns the most recent job - the PREVIOUS measurement - whose values
    were then booked as fresh.
    """
    api = _api()
    api.data = {"1234": {}}
    api.modules = {"1234": {(0, 1): {"Index": 0, "Type": 1, "parameters": {"P1": {}}}}}
    urls = []

    def make_api_call(url, **_kwargs):
        urls.append(url)
        return _BodyResponse(b"<html>gateway timeout</html>")

    api.make_api_call = make_api_call

    assert isinstance(api._fetch_parameter_values("1234"), str)
    assert len(urls) == 1, "the read ran anyway"


@pytest.mark.parametrize(
    "error",
    [
        exceptions.PortalMaintenanceError("down until 18:00"),
        exceptions.AuthError("wrong password"),
        # The 403 was the one exit left out, and it is the worst one to
        # leave out: the count is also what makes the scraped readings age
        # (three failures) AND what exempts them from the api-side ageing
        # while the scrape is believed to be working. Not counting it meant
        # a rate-limited scrape delivered nothing while its last values were
        # protected from every ageing pass there is.
        exceptions.ForbiddenError("rate limited"),
    ],
)
def test_every_failed_scrape_earns_a_backoff(error, monkeypatch):
    """In `both` mode these errors are swallowed so the API can still poll.

    Without a backoff the scraper therefore walked into the same announced
    outage - or the same rejected login - on every single API cycle, which
    for a wrong password is the request the portal is least willing to see
    repeated.
    """
    api = _api()
    api.webscraping_cookie = {"x": "y"}

    class _Scraper:
        cookie = {}

        def scrape(self):
            raise error

        def close(self):
            pass

    api._scraper = _Scraper()

    with pytest.raises(type(error)):
        api.fetch_webscraping_data()

    assert api.spider_retry_count == 1
    assert api.spider_wait_interval == 1


def _scraped_api(*keys):
    """An api holding readings from a scrape that worked."""
    api = _api()
    api.scraper_device_id = "0000"
    api._merge_webscraping_data(
        "0000",
        {key: Reading(value=1.0, unit="°C", platform="sensor") for key in keys},
    )
    return api


def test_readings_from_a_scrape_that_stopped_working_stop_being_current():
    """A failed scrape produces no answer at all, so nothing in it can be read
    as "that reading ended" - only repeated failure says the values are no
    longer worth presenting. Until then a stale number was published as the
    current one, indefinitely."""
    api = _scraped_api("pump-flow", "pump-return")

    for _ in range(wemportalapi.SCRAPE_FAILURES_BEFORE_VALUES_ARE_STALE):
        api._register_scrape_failure()

    assert api.data["0000"]["pump-flow"].value is None
    assert api.data["0000"]["pump-return"].value is None
    # Identity survives: a dropped unit would tell Home Assistant the sensor
    # changed kind.
    assert api.data["0000"]["pump-flow"].unit == "°C"


def _two_device_api(failing_device):
    """Two devices; `failing_device` never answers, None means both do."""
    api = _api()
    api.data = {
        "1234": {"flow": Reading(value=21.0, unit="°C")},
        "5678": {"flow": Reading(value=42.0, unit="°C")},
    }
    api.modules = {"1234": {}, "5678": {}}
    api._fetch_device_status = lambda device_id: True
    api._fetch_circuit_times = lambda device_id: None
    api.get_statistics = lambda *_args, **_kwargs: None
    api._fetch_parameter_values = lambda device_id: (
        "no answer" if device_id == failing_device else None
    )
    return api


def test_a_device_that_stops_answering_stops_showing_its_last_values():
    """One device failing does not fail the cycle - another one answered, and
    failing would take every device's entities down.

    That is right, and it left the silent device publishing whatever it last
    returned, for as long as the session lasted. mapper._clear_unanswered
    cannot help: it needs a REPLY that left a parameter out, and there is no
    reply here at all.
    """
    api = _two_device_api("5678")
    api.get_data(enabled_devices=["1234", "5678"])
    # Answered once, then went silent longer than the window allows.
    api._last_device_read["5678"] = (
        time.monotonic() - wemportalapi.DEVICE_VALUES_STALE_AFTER_SECONDS - 1
    )

    api.get_data(enabled_devices=["1234", "5678"])

    assert api.data["5678"]["flow"].value is None, (
        "a device that has not answered for half an hour still showed its old "
        "reading as current"
    )
    assert api.data["5678"]["flow"].unit == "°C", (
        "dropping the unit tells Home Assistant the sensor changed kind"
    )
    assert api.data["1234"]["flow"].value == 21.0, (
        "the working device lost its readings too"
    )


def test_a_brief_gap_does_not_throw_a_device_away():
    """The counter-test. A single missed read is normal - the portal refuses
    requests routinely - and clearing on the first one would put a gap in the
    history for every hiccup.

    The device has to ANSWER first. Written without that it proved nothing:
    a device that never answered is skipped by the "nothing on display yet"
    guard before the age is even looked at, so removing the age check
    entirely left this green. The mutation said so.
    """
    api = _two_device_api(None)
    api.get_data(enabled_devices=["1234", "5678"])
    assert api.data["5678"]["flow"].value == 42.0, "the setup did not read"

    # Now it goes quiet - but only just.
    api._fetch_parameter_values = lambda device_id: (
        "no answer" if device_id == "5678" else None
    )
    api.get_data(enabled_devices=["1234", "5678"])

    assert api.data["5678"]["flow"].value == 42.0


def _two_device_api_with_status(failing_device):
    """As above, plus the three diagnostic rows a status read writes."""
    api = _two_device_api(failing_device)
    for device_id in ("1234", "5678"):
        api.data[device_id][f"{device_id}-{wemportalapi.DEVICE_STATUS_CONNECTION}"] = (
            Reading(value="online")
        )
        api.data[device_id][f"{device_id}-{wemportalapi.DEVICE_STATUS_HAS_ERRORS}"] = (
            Reading(value="No")
        )
    return api


def test_the_rows_that_explain_the_silence_are_not_blanked_with_it():
    """The diagnostic rows must survive the clear-out that follows them.

    Their whole purpose is to stay available and say WHY a device's readings
    went unknown - that is what the entities promise. They are also the
    freshest thing about that device: the status read succeeded in this very
    cycle, which is the only reason the parameter read was attempted at all.
    Blanking them said "no idea" about the one thing that was known.
    """
    api = _two_device_api_with_status("5678")
    api.get_data(enabled_devices=["1234", "5678"])
    api._last_device_read["5678"] = (
        time.monotonic() - wemportalapi.DEVICE_VALUES_STALE_AFTER_SECONDS - 1
    )

    api.get_data(enabled_devices=["1234", "5678"])

    connection = f"5678-{wemportalapi.DEVICE_STATUS_CONNECTION}"
    assert api.data["5678"]["flow"].value is None, "the stale reading was kept"
    assert api.data["5678"][connection].value == "online", (
        "the status read this cycle was thrown away with the stale readings"
    )


def test_a_fresh_scrape_is_not_cleared_with_a_silent_api_device():
    """In `both` mode the two sources share one device's dict.

    resolve_scraper_device_id deliberately files scraped sensors under a real
    API-discovered device, so they share its history. The consequence is that
    "this device has not answered" is only ever true of the API half - the
    scrape has its own schedule and its own failures, and can be minutes old
    while the API side has been silent for hours.

    Clearing the lot took the fresh scrape with it, and the cycle reported
    success while doing so, because a skipped device counts as neither a
    success nor a failure. Nothing said the web sensors had gone unknown.

    Scraped rows are not left unwatched by this: _forget_scraped_values ages
    them on the scrape's own terms, after three failed attempts in a row.
    """
    api = _api()
    api.data = {
        "1234": {
            "Heat pump-T1": Reading(value=21.0, unit="°C"),
            "heating_circuit_flow": Reading(value=42.0, unit="°C"),
        }
    }
    api._previous_scraper_keys = {"heating_circuit_flow"}
    api._last_device_read["1234"] = (
        time.monotonic() - wemportalapi.DEVICE_VALUES_STALE_AFTER_SECONDS - 1
    )

    api._forget_stale_device_values("1234")

    assert api.data["1234"]["Heat pump-T1"].value is None, (
        "the API reading that really was stale was kept"
    )
    assert api.data["1234"]["heating_circuit_flow"].value == 42.0, (
        "a scrape from minutes ago was cleared because the API half of the "
        "same device had gone quiet"
    )


def _device_gone_quiet(rows):
    api = _api()
    api.data = {"1234": rows}
    # A device with modules: the one the statistics fetch reads.
    api.modules = {"1234": {}}
    api._last_device_read["1234"] = (
        time.monotonic() - wemportalapi.DEVICE_VALUES_STALE_AFTER_SECONDS - 1
    )
    return api


def test_a_device_gone_quiet_leaves_the_statistics_rows_alone():
    """The hourly statistics fetch reads a device whatever its value read
    does, and owns its rows. The device pass blanked them with the rest, so
    the energy sensors flapped to unknown every 30 minutes of an outage of
    another fetch."""
    api = _device_gone_quiet(
        {
            "Heat pump-T1": Reading(
                value=21.0, unit="°C", module_index=0, module_type=1
            ),
            "1234-Energy_2": Reading(value=2.9, unit="kWh"),
        }
    )

    api._forget_stale_device_values("1234")

    assert api.data["1234"]["Heat pump-T1"].value is None
    assert api.data["1234"]["1234-Energy_2"].value == 2.9, (
        "a statistics row was aged by a value read that does not own it"
    )


def test_the_statistics_of_a_device_their_fetch_skips_age_with_the_rest():
    """The rows are left to the hourly statistics fetch - which does not ask a
    device whose status is busy or offline. Nothing aged them then, and the
    last day's energy stood as current for as long as the device was away."""
    api = _device_gone_quiet(
        {
            "ConnectionStatus": 1,
            "Heat pump-T1": Reading(
                value=21.0, unit="°C", module_index=0, module_type=1
            ),
            "1234-Energy_2": Reading(value=2.9, unit="kWh"),
        }
    )

    api._forget_stale_device_values("1234")

    assert api.data["1234"]["Heat pump-T1"].value is None
    assert api.data["1234"]["1234-Energy_2"].value is None, (
        "a statistics row nothing reads any more was kept as current"
    )


@pytest.mark.parametrize(("schedule_runs", "kept"), [(True, True), (False, False)])
def test_a_programme_the_schedule_fetch_feeds_ages_only_where_it_does_not_run(
    schedule_runs, kept
):
    """The per-module pass exempts a programme its own fetch still feeds; the
    device pass did not, and the schedule fetch never puts the value back,
    so a current week went blank. Where the device is skipped for its status
    that fetch does not run either, and exempting it there would keep a
    pre-outage plan on display without limit."""
    programme = Reading(
        value='{"MO-1":"06:00-10:10"}',
        data_type=wemportalapi.WemDataType.PROGRAM,
        circuit_times_day=A_FED_WEEK,
        module_index=0,
        module_type=1,
    )
    api = _device_gone_quiet({"Heat pump-Programme": programme})

    api._forget_stale_device_values("1234", schedule_runs=schedule_runs)

    assert (programme.value is not None) is kept


def test_the_third_scrape_failure_before_any_success_is_survivable():
    """_previous_scraper_keys is None until a scrape has succeeded.

    The third failure calls _forget_scraped_values, which iterates it - so
    three failures before the first good scrape raised TypeError instead, and
    that replaced the actual reason (maintenance, credentials, the network)
    on its way out. Reachable in `both` mode, where the API has already put
    the device into self.data so the early return does not fire.
    """
    api = _api()
    api.data = {"1234": {"flow": Reading(value=21.0, unit="°C")}}
    api.scraper_device_id = "1234"
    assert api._previous_scraper_keys is None, "the setup does not reproduce it"

    for _attempt in range(wemportalapi.SCRAPE_FAILURES_BEFORE_VALUES_ARE_STALE):
        api._register_scrape_failure()

    assert api.spider_retry_count == (
        wemportalapi.SCRAPE_FAILURES_BEFORE_VALUES_ARE_STALE
    )


def test_a_shared_row_ages_once_the_scrape_has_given_up_too():
    """The gap the scraped-row exemption left: BOTH sources dead.

    _forget_scraped_values fires on exactly the third scrape failure, not from
    then on. So a shared row is cleared once, the API refills it through the
    merge, and every later scrape failure leaves it alone - while the
    exemption added for a working scrape goes on protecting it from the API's
    own ageing. An old reading then sits there as current with nothing behind
    it at all.

    The exemption has to mean "the scrape is keeping this fresh", and
    _previous_scraper_keys cannot say that: it is only refreshed by a
    SUCCESSFUL scrape, so after a failure it still names every key the last
    good one wrote. spider_retry_count is what knows.
    """
    api = _api()
    api.data = {"1234": {"shared_reading": Reading(value=21.0, unit="°C")}}
    api._previous_scraper_keys = {"shared_reading"}
    # Past the point where _forget_scraped_values stopped acting: it fires on
    # the third failure only, so from the fourth on nobody ages this row.
    api.spider_retry_count = wemportalapi.SCRAPE_FAILURES_BEFORE_VALUES_ARE_STALE + 1
    api._last_device_read["1234"] = (
        time.monotonic() - wemportalapi.DEVICE_VALUES_STALE_AFTER_SECONDS - 1
    )

    api._forget_stale_device_values("1234")

    assert api.data["1234"]["shared_reading"].value is None, (
        "both sources had stopped answering and the reading was still shown as current"
    )


def test_a_device_that_is_busy_forever_still_stops_showing_old_values():
    """A device that never says "online" never reaches the freshness check.

    The poll skips it before the parameter read, and skipping is right - it
    was read fine, it is simply not answering. But the readings underneath go
    on being published as current, and `busy` is not one of the states that
    make a device unreachable, so its entities stay available too. A device
    stuck like that showed the same numbers indefinitely.
    """
    api = _two_device_api_with_status(None)
    api.get_data(enabled_devices=["1234", "5678"])
    assert api.data["5678"]["flow"].value == 42.0, "the setup did not read"

    api._fetch_device_status = lambda device_id: device_id != "5678"
    api._last_device_read["5678"] = (
        time.monotonic() - wemportalapi.DEVICE_VALUES_STALE_AFTER_SECONDS - 1
    )

    api.get_data(enabled_devices=["1234", "5678"])

    assert api.data["5678"]["flow"].value is None, (
        "a device that has been busy for half an hour still showed its old "
        "readings as current"
    )


def test_a_busy_device_ages_its_programme_too():
    """The schedule fetch does not run for a device skipped for its status,
    so nothing keeps its programme current there - exempting it as fed kept
    the plan from before the outage on display without limit."""
    api = _two_device_api_with_status(None)
    api.get_data(enabled_devices=["1234", "5678"])
    api.data["5678"]["programme"] = Reading(
        value='{"MO-1":"06:00-10:10"}',
        data_type=wemportalapi.WemDataType.PROGRAM,
        circuit_times_day=A_FED_WEEK,
        module_index=0,
        module_type=1,
    )
    api._fetch_device_status = lambda device_id: device_id != "5678"
    api._last_device_read["5678"] = (
        time.monotonic() - wemportalapi.DEVICE_VALUES_STALE_AFTER_SECONDS - 1
    )

    api.get_data(enabled_devices=["1234", "5678"])

    assert api.data["5678"]["programme"].value is None, (
        "a programme nothing refreshes stayed on display as current"
    )


def test_a_device_that_answers_again_starts_its_clock_over():
    """Without this the window would be measured from the first success ever,
    so a device answering fine could still be cleared once it had been
    running long enough."""
    api = _two_device_api("5678")
    api.get_data(enabled_devices=["1234", "5678"])
    api._last_device_read["5678"] = (
        time.monotonic() - wemportalapi.DEVICE_VALUES_STALE_AFTER_SECONDS - 1
    )

    # It answers this time.
    api._fetch_parameter_values = lambda device_id: None
    api.get_data(enabled_devices=["1234", "5678"])

    assert api.data["5678"]["flow"].value == 42.0, "a working device was cleared"
    assert (
        time.monotonic() - api._last_device_read["5678"]
        < wemportalapi.DEVICE_VALUES_STALE_AFTER_SECONDS
    ), "the clock was not restarted by a successful read"


def test_one_failed_scrape_does_not_throw_the_readings_away():
    """The counter-test. Scrapes fail transiently all the time - that is what
    the backoff is for - and clearing on the first one would make every
    hiccup a gap in the history."""
    api = _scraped_api("pump-flow")

    api._register_scrape_failure()

    assert api.data["0000"]["pump-flow"].value == 1.0


def test_a_failed_scrape_waits_web_intervals_not_api_ticks(monkeypatch):
    """`both` mode ticks at the shorter interval - the API's 5 minutes beside
    a 30-minute scrape - and the backoff counted those ticks: a failing
    scrape was retried after 5, then 10, 15 minutes, about twice as often
    as a working one. The backoff waits whole web intervals."""
    from datetime import timedelta

    now = [1000.0]
    monkeypatch.setattr(wemportalapi.time, "monotonic", lambda: now[0])
    api = _api(config={"mode": "both"})
    api.scan_interval = timedelta(minutes=30)

    api._register_scrape_failure()
    for _tick in range(5):  # 25 minutes of five-minute ticks
        now[0] += 300
        api._count_down_scrape_backoff()
        assert api.spider_wait_interval == 1, (
            f"the scrape was due again after {(now[0] - 1000) / 60:.0f} minutes"
        )

    now[0] += 300
    api._count_down_scrape_backoff()
    assert api.spider_wait_interval == 0, "the backoff never ran out"


def test_a_successful_scrape_clears_the_backoff():
    """The counters must come back down, or one hiccup would slow the
    scraper for the rest of the session."""
    api = _api()
    api.spider_retry_count = 3
    api.spider_wait_interval = 3

    class _Scraper:
        cookie = {}

        def scrape(self):
            return [{"cookie": {}, "Heating-Outside": Reading(value=11.0)}]

        def report_duplicate_rows(self):
            pass

        def close(self):
            pass

    api._scraper = _Scraper()

    api.fetch_webscraping_data()

    assert api.spider_retry_count == 0
    assert api.spider_wait_interval == 0


# The real answer from the portal, captured once instead of derived:
# HTTP 200 {"JobID":762338890,"Status":0,"Message":null,"DetailMessages":null}
REAL_WRITE_SUCCESS = {
    "JobID": 762338890,
    "Status": 0,
    "Message": None,
    "DetailMessages": None,
}


def test_the_real_success_response_is_accepted():
    """Guarding against the rule that ALMOST got written.

    The only available reference documents `Message` as the failure field, so
    "a Message means it failed" looked reasonable - but the real success
    response carries Message: null. That rule would have failed every single
    legitimate write.
    """
    api = _api_after_a_poll()
    api.make_api_call = lambda *_args, **_kwargs: FakeResponse(REAL_WRITE_SUCCESS)

    api.change_value("1234", "P1", 0, 1, 21.0)


@pytest.mark.parametrize(
    "payload",
    [
        {"Message": "write failed"},  # error shape, no Status
        {"Status": None},  # present but says nothing
        {"Status": 3, "Message": "rejected"},  # explicit rejection
        {"JobID": 1},  # a result, but not a verdict
        {"Status": False},  # Python says False == 0. The portal does not.
    ],
)
def test_anything_but_an_explicit_success_is_a_rejection(payload):
    """Success carries Status: 0, so nothing else may pass for one.

    Reporting a write as done when it was not is the worse error: it is a
    heating parameter, and the entity shows the requested value until the
    next poll quietly replaces it.
    """
    api = _api_after_a_poll()
    api.make_api_call = lambda *_args, **_kwargs: FakeResponse(payload)

    with pytest.raises(exceptions.ParameterChangeError):
        api.change_value("1234", "P1", 0, 1, 21.0)


def test_the_rejection_message_carries_the_portal_reason():
    """DetailMessages/Message is what the portal says went wrong - dropping
    it leaves the user with a bare number."""
    api = _api_after_a_poll()
    api.make_api_call = lambda *_args, **_kwargs: FakeResponse(
        {"Status": 3, "Message": "value out of range"}
    )

    with pytest.raises(exceptions.ParameterChangeError) as excinfo:
        api.change_value("1234", "P1", 0, 1, 21.0)

    assert "value out of range" in str(excinfo.value)


def test_a_rejected_write_puts_the_portal_answer_in_the_log(caplog):
    """The raw answer is what someone asks for when a write stops working -
    and debug logging is exactly what is not enabled at that moment.

    It also guards the check itself: accepting only Status 0 means the day
    the portal changes its answer, every write fails at once. The body in the
    log turns that from guesswork into one report.
    """
    import logging

    api = _api_after_a_poll()
    api.make_api_call = lambda *_args, **_kwargs: FakeResponse(
        {"Status": 3, "Message": "value out of range"}
    )

    with (
        caplog.at_level(logging.WARNING),
        pytest.raises(exceptions.ParameterChangeError),
    ):
        api.change_value("1234", "P1", 0, 1, 21.0)

    warnings = " ".join(
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.WARNING
    )
    assert "value out of range" in warnings


def test_a_successful_write_records_the_answer_at_debug(caplog):
    """The success shape matters too: it is the reference the check is built
    on, so a change to it has to be visible."""
    import logging

    api = _api_after_a_poll()
    api.make_api_call = lambda *_args, **_kwargs: FakeResponse(REAL_WRITE_SUCCESS)

    with caplog.at_level(logging.DEBUG):
        api.change_value("1234", "P1", 0, 1, 21.0)

    assert "Write response for P1" in caplog.text
    # And nothing about the write ends up at warning level.
    assert not [
        record for record in caplog.records if record.levelno >= logging.WARNING
    ]


# --- is the maintenance marker safe to check everywhere? --------------


MAINTENANCE_HTML = (
    "<html><body><div class='offlinecontent'>Wartungsarbeiten bis 18:00"
    "</div></body></html>"
)


def _gate_probe():
    """A scraper whose gate is driven directly, with a clean report set."""
    from custom_components.wemportal.scraper import WemPortalScraper

    return WemPortalScraper("user@example.org", "secret")


class _Page:
    def __init__(self, text, status_code=200):
        self.text = text
        self.status_code = status_code
        self.url = "https://www.wemportal.com/Web/Default.aspx"


def test_an_announcement_is_passed_on_once_and_not_as_a_warning(caplog):
    """The question the old probe measured - can the marker appear on a
    healthy page? - was answered live: yes, hours before every window. So it
    is news for the user, once per announcement, and not a fault."""
    import logging

    scraper = _gate_probe()
    announced = _Page(
        MAINTENANCE_HTML.replace("<body>", "<body><a id='ctl00_btnLogout'></a>")
    )

    with caplog.at_level(logging.INFO):
        for _ in range(5):
            scraper._check_response(announced, "main page", check_maintenance=True)

    said = [
        record for record in caplog.records if "announces maintenance" in record.message
    ]
    assert len(said) == 1, f"{len(said)} lines for one announcement"
    assert said[0].levelno == logging.INFO, "an announcement is not a fault"


def test_where_the_check_is_enabled_it_still_raises():
    """The probe must not have replaced the actual detection."""
    scraper = _gate_probe()

    notice_page = _Page(MAINTENANCE_HTML)

    with pytest.raises(exceptions.PortalMaintenanceError):
        scraper._check_response(notice_page, "login page", check_maintenance=True)


def test_a_healthy_page_is_silent(caplog):
    """No marker, no noise - otherwise the signal would be worthless."""
    import logging

    scraper = _gate_probe()

    with caplog.at_level(logging.WARNING):
        scraper._check_response(_Page("<html><body>fine</body></html>"), "main page")

    assert not [
        record for record in caplog.records if record.levelno >= logging.WARNING
    ]


# --- what a recovery may and may not touch ----------------------------
#
# reset_transport() decides, field by field, what survives the recovery the
# coordinator runs after repeated portal errors. That decision used to live
# only in its docstring, i.e. hand-maintained: a new transport field simply
# would not be reset, silently, and a new field of any other kind would be
# preserved by accident rather than by choice.
#
# So the classification is declared here and enforced against the real
# object. Adding a field to WemPortalApi now fails this test until someone
# says which side it belongs to.

# Dropped by a recovery: the HTTP state and everything that describes the
# session it belonged to.
TRANSPORT_FIELDS = frozenset(
    {
        "session",
        "_scraper",
        "valid_login",
        "api_version",
        "webscraping_cookie",
        "_devices_fetched_this_session",
    }
)

# Kept across a recovery. Two groups here are not merely "not transport",
# they are actively dangerous to reset, and both were reset in practice
# before reset_transport replaced the object rebuild:
#
#   * the two hourly portal RATE LIMITS used to live here as fields. They
#     are gone from this list because they are gone from the object: a
#     recovery kept them, but a RELOAD replaced the whole api and reset them
#     anyway, and every options save is a reload. They are properties onto
#     the account state now, which is the thing built to outlive both.
#   * _api_lock serialises a poll against a write. A fresh lock is an
#     unheld lock, so a write could interleave with the poll it exists to
#     serialise against.
#
# expert_cookies is the deliberate one: it caches a live web session for the
# expert path. Dropping it would force a full Fachmann login on the next
# expert operation, and the portal blocks the IP for 12 hours past 10,000
# requests. The API path failing says nothing about that session, so it
# stays.
#
# _blocked_until and _expert_blocked_until are NOT listed below, and their
# absence is the point. They used to be preserved fields - a recovery had to
# remember to keep them - and that guarantee only ever held where a previous
# instance existed to copy from. A failed first refresh has none: Home
# Assistant throws the object away and calls setup again, so the retry started
# with no backoff at all, after a 403 that had very likely caused the failure.
# They live outside the object now (transport._BLOCKED_UNTIL and the account
# state), which is what makes them survive every path rather than the ones we
# remembered. A guarantee that cannot be broken needs no entry in a list of
# things not to break.
# _first_cycle_done is session bookkeeping, not transport: it says whether a
# cycle has ever completed, which keeps the bursts out of Home Assistant's
# setup. A recovery does not un-complete the cycles that already ran, and
# clearing it would hold the next cycle's burst with no follow-up planned.
# _deadline belongs to the poll cycle in progress, not to the connection, so
# replacing the connection must not touch it. In practice a recovery runs
# between cycles and finds it None either way - but "the transport was
# rebuilt" is not a reason for a running cycle to gain more time, and having
# it in TRANSPORT_FIELDS would say it was.
# _relogin_failure follows _deadline: it says this poll's re-login failed,
# and fetch_data clears it when the poll ends. A new connection mid-poll
# is no reason for the rest of that poll to try the login again.
# _last_device_read says when each device last returned values. Not transport:
# replacing the connection does not make readings from half an hour ago any
# fresher, and dropping it would restart the staleness clock on every
# recovery - so a device that never answers again would keep publishing its
# last values for another full window after each reset.
# _module_answered_at is the same clock one level down, per module, and
# follows it for the same reason. Dropping it would be worse here than at the
# device level: an unstamped module is exempt from ageing altogether ("no
# evidence"), so a reset would not restart the clock but switch it off.
# The two hourly gates follow `data`, by the one rule that decides where they
# live: a gate is worth keeping exactly as long as the readings it guards are.
# A recovery keeps the readings, so it keeps the gates. A reload keeps
# neither, which is why they sit on the api object rather than on the account
# state - see models.AccountState.
PRESERVED_FIELDS = frozenset(
    {
        # The account's reload-surviving memory. A transport recovery must
        # not touch it - forgetting the 403 backoff on the very
        # reinstantiation the 403 caused is the old wound the state exists
        # to close.
        "_account_state",
        "_first_cycle_done",
        "_deadline",
        "_relogin_failure",
        # Scratch of the request in flight, which sets it afresh.
        "_logged_in_again_in_this_call",
        # Like _deadline, it belongs to the poll cycle in progress: which
        # burst that cycle has spent. A new connection does not un-spend it.
        "heavy_fetch_turns",
        # What the cycle that just ended read; a recovery after it does not
        # change that, and the coordinator asks it right after the fetch.
        "last_cycle_read_nothing",
        "login_went_through",
        "_last_device_read",
        "_module_answered_at",
        # Read only right after the successful read that wrote it, so no
        # recovery can put an older answer in front of a read-back.
        "_last_values_answer",
        "data",
        "username",
        "password",
        "scraper_device_id",
        "modules",
        "mode",
        "update_interval",
        "scan_interval",
        "scan_interval_api",
        "statistics_interval",
        "language",
        "_api_lock",
        "headers",
        "device_types",
        "_previous_scraper_keys",
        "_last_connection_status",
        # What the user has already been told is failing. A transport
        # recovery is not news to them: dropping this would re-announce
        # the same outage every time the connection is rebuilt, which is
        # precisely the repetition the record exists to prevent.
        "_reported_failures",
        "scraping_mapper",
        "last_statistics_fetch",
        # What each statistics group has published follows `data` too, and
        # with more reason: a recovery that dropped it would start the day
        # at midnight again, and a cycle begun by a reset is counted twice.
        "_statistics_cycles",
        # Like _api_lock: a fresh lock is an unheld one, and a read left
        # running in its worker could write a cycle half-way into a snapshot.
        "_statistics_lock",
        "_last_circuit_times_fetch",
        "expert_cookies",
        "spider_wait_interval",
        # The step clock of that backoff: dropped, a recovery would hand
        # the failing scrape its next attempt on the very next tick.
        "_backoff_stepped_at",
        "spider_retry_count",
        "last_scraping_update",
        # Same rule as the scrape backoff above: a recovery runs after the
        # failures that caused it, and dropping the API interval there would
        # spend requests fastest at the portal that is already refusing them.
        "_last_api_read",
    }
)


class _Marker:
    """A value that is its own field.

    It also has to satisfy whatever reset_transport calls on the real thing:
    close() on the two transports, and the lock protocol on _api_lock (an
    always-free lock, so the reset proceeds and the identity check below
    still sees the marker it put there).
    """

    def __init__(self, field):
        self.field = field

    def close(self):
        pass

    def acquire(self, *_args, **_kwargs):
        return True

    def release(self):
        pass


def test_every_api_field_is_classified_as_transport_or_preserved():
    """Guards the guard: an unclassified field would make the test below
    silently cover less than it claims."""
    fields = set(vars(_api()))

    assert fields == TRANSPORT_FIELDS | PRESERVED_FIELDS, (
        "WemPortalApi gained or lost a field: "
        f"{fields ^ (TRANSPORT_FIELDS | PRESERVED_FIELDS)}. Decide whether a "
        "recovery must drop it (TRANSPORT_FIELDS) or keep it "
        "(PRESERVED_FIELDS) - and say why in the comment above."
    )
    assert not TRANSPORT_FIELDS & PRESERVED_FIELDS


def test_a_recovery_touches_exactly_the_transport_fields():
    """The classification, enforced against the real object.

    Every field is replaced by a marker that is unique to it, so the check
    is on IDENTITY: a marker is never the same object as {}, False or None,
    which means a reset is detected whatever value it resets to. Comparing
    values instead would let a field that resets to something equal to its
    old value pass unnoticed.
    """
    api = _api()
    for field in vars(api):
        setattr(api, field, _Marker(field))
    before = dict(vars(api))
    # Two of the portal's own limits moved off this object and into the
    # account's memory, so "did the recovery touch them" is no longer a
    # question about a field. Snapshotted as VALUES: this one is not
    # replaced wholesale, it is written into.
    account_state = api._account_state
    account_memory_before = dict(vars(account_state))

    api.reset_transport()

    changed = {f for f, value in before.items() if getattr(api, f) is not value}
    assert changed == TRANSPORT_FIELDS, (
        f"unexpectedly reset: {sorted(changed - TRANSPORT_FIELDS)}; "
        f"not reset: {sorted(TRANSPORT_FIELDS - changed)}"
    )
    assert set(vars(api)) == set(before), "a recovery added or removed a field"
    assert vars(account_state) == account_memory_before, (
        "a recovery reached into the account's memory - the one thing built "
        "to outlive it. The hourly portal limits live there now, and reopening "
        "one lets the next cycle ask a portal that was just failing."
    )


def test_a_recovery_leaves_the_transport_in_the_state_the_next_cycle_expects():
    """Not just "changed" - the values the next cycle actually reads.

    "Something else now" would be satisfied by a reset to a wrong value,
    and the next cycle reads these six directly: a stale api_version or a
    truthy valid_login sends it on without logging in again.
    """
    api = _api()
    for field in vars(api):
        setattr(api, field, _Marker(field))

    api.reset_transport()

    assert api.session is None
    assert api._scraper is None
    assert api.valid_login is False
    assert api.api_version is None
    assert api.webscraping_cookie == {}
    assert api._devices_fetched_this_session is False


def test_the_login_rejects_a_false_status(monkeypatch):
    """The login shares the verdict with the write path, or the two disagree
    about what the same field means."""
    api = _api()
    session = RecordingSession(post_json={"Status": False, "Version": "3.1"})
    monkeypatch.setattr(real_requests, "Session", lambda: session)

    with pytest.raises(exceptions.AuthError):
        api.api_login()
    assert api.valid_login is False


def test_a_refresh_answering_false_is_a_refusal():
    """Same field, same verdict, on the third of the three sites."""
    api = _api()
    api.modules = {"1234": {(1, 2): {"Index": 1, "Type": 2, "parameters": {"P1": {}}}}}
    api.make_api_call = lambda url, **_kwargs: FakeResponse(
        {"Status": False} if "Refresh" in url else {"Modules": []}
    )

    assert isinstance(api._fetch_parameter_values("1234"), str)


def test_a_missing_job_id_is_reported_once_per_device(caplog):
    """Measured rather than enforced.

    Refusing the read would be the strict reading, but a failed device with
    only one device configured fails the whole cycle - so an installation
    whose portal legitimately omits the JobID would go off the air instead of
    degrading. Whether that happens is unknown, so it is reported.
    """
    import logging

    api = _api()
    api.modules = {"1234": {(1, 2): {"Index": 1, "Type": 2, "parameters": {"P1": {}}}}}
    api.make_api_call = lambda url, **_kwargs: FakeResponse(
        {"Modules": [{"ModuleIndex": 1, "ModuleType": 2, "Values": []}]}
        if "Read" in url
        else {"Status": 0}
    )

    with caplog.at_level(logging.WARNING):
        assert api._fetch_parameter_values("1234") is None
        assert api._fetch_parameter_values("1234") is None

    hits = [
        record for record in caplog.records if "without a JobID" in record.getMessage()
    ]
    assert len(hits) == 1, f"expected exactly one report, got {len(hits)}"


# --- a recovery must not tear down a write in flight -------------------
#
# fetch_data releases the api lock in its `finally`. A change_value() worker
# waiting on that lock takes it in the same instant - and the recovery, which
# ran on the event loop and took no lock at all, then closed the session out
# from under that write.


class _ClosingSession:
    """A session that records being closed."""

    def __init__(self, closed):
        self._closed = closed

    def close(self):
        self._closed.append("session")


def test_a_recovery_leaves_a_busy_connection_alone(monkeypatch, caplog):
    """The lock is held by a write, so the reset must not happen at all.

    Not "must wait": waiting is what the event loop cannot afford, and the
    recovery is best-effort - the next failed cycle tries again.
    """
    import logging

    # transport, not wemportalapi: reset_transport reads the constant from
    # its own module namespace since the rebuild split the two. Patching the
    # other one hits a name nothing reads, and the test then waits out the
    # real 330 seconds - still passing, at 80% of the suite's runtime.
    monkeypatch.setattr(transport, "API_LOCK_TIMEOUT_SECONDS", 0.05)
    closed = []
    api = _api()
    api.session = _ClosingSession(closed)
    api.valid_login = True

    assert api._api_lock.acquire(blocking=False), "the lock must start free"
    try:
        with caplog.at_level(logging.WARNING):
            api.reset_transport()
    finally:
        api._api_lock.release()

    assert closed == [], "the recovery closed a session another operation was using"
    assert api.session is not None, "the transport was torn down under a write"
    assert api.valid_login is True
    assert any("still in use" in record.getMessage() for record in caplog.records)


def test_a_recovery_on_a_free_connection_still_resets_and_frees_the_lock():
    """The other half: with nothing running, the reset does its job - and
    gives the lock back, or the next poll blocks forever."""
    closed = []
    api = _api()
    api.session = _ClosingSession(closed)
    api.valid_login = True

    api.reset_transport()

    assert closed == ["session"]
    assert api.session is None
    assert api.valid_login is False
    assert api._api_lock.acquire(blocking=False), "the reset kept the lock"
    api._api_lock.release()


def test_the_expert_entity_does_not_start_a_write_while_unloading():
    """The fourth write path.

    It is not a WemPortalEntity, so it does not get the shared gate by
    inheritance - it has to pass through the same check explicitly, or the
    one platform whose writes take 5-15 seconds is the one that can still
    start one into a session about to be closed.
    """

    from homeassistant.exceptions import HomeAssistantError

    entity = _expert_entity(_api())
    entity._config_entry.runtime_data.unloading = True

    with pytest.raises(HomeAssistantError) as excinfo:
        _run(entity.async_set_native_value, 21.0)

    assert excinfo.value.translation_key == "account_unloading"
    assert entity._write_in_progress is False, "the entity was left marked as busy"


# --- the 403 backoff must outlive the object that earned it ------------


def test_a_brand_new_api_still_sees_an_active_cooldown():
    """The case a "carry it into the replacement" design cannot cover.

    A failed first refresh makes Home Assistant discard everything and call
    setup again - and the most likely reason for that failure is the 403 that
    just set the backoff. The retry has no previous instance to copy from, so
    it used to start at zero and go straight back at a portal that had just
    said stop.
    """
    api = _api()
    api._activate_cooldown("a test 403")

    retry = WemPortalApi("user@example.org", "secret")

    with pytest.raises(exceptions.ForbiddenError):
        retry.check_cooldown()


def test_config_flow_validation_sees_it_too():
    """Same hole, different door: validating credentials builds its own api
    and would otherwise send requests during an active rate limit."""
    _api()._activate_cooldown("a test 403")

    other_account = WemPortalApi("someone@example.org", "other")

    with pytest.raises(exceptions.ForbiddenError):
        other_account.check_cooldown()


def test_an_expert_backoff_does_not_spread_to_another_account():
    """Deliberately unlike the global one: an expert 403 is frequently a
    single rejected request rather than an IP-wide limit, so pausing a second
    account's expert path on the strength of it would cost readings for
    nothing."""
    _api().activate_expert_cooldown()

    other = WemPortalApi("someone-else@example.org", "secret")
    other.check_expert_cooldown()


def test_a_replacement_cannot_shorten_a_running_cooldown():
    """A new api object of the same account finds the running backoff, and
    neither it nor anything else can pull it in: the backoff only ever moves
    further out."""
    api = _api()
    api._activate_cooldown("a test 403")
    active = api._blocked_until

    replacement = WemPortalApi("user@example.org", "secret")
    replacement._blocked_until = 0.0

    assert replacement._blocked_until == active
    with pytest.raises(exceptions.ForbiddenError):
        replacement.check_cooldown()


# --- closing the sessions is the api's own job, and it takes the lock ---


def test_closing_the_sessions_waits_for_the_operation_holding_the_lock():
    """An unload can land while a write or a poll is inside make_api_call.

    Closing its session at that moment turns an orderly teardown into a
    connection error, so the close waits for the lock the same way the
    recovery does - it just does not give up when the wait runs out, because
    a session left open is leaked for the life of the process.
    """
    api = _api()
    api.session = _Marker("session")
    order = []

    class RecordingLock:
        def acquire(self, *_args, **kwargs):
            order.append(("acquire", kwargs.get("timeout")))
            return True

        def release(self):
            order.append(("release", None))

    api._api_lock = RecordingLock()
    api._close_sessions = lambda: order.append(("close", None))

    api.close_transport()

    assert [step for step, _ in order] == ["acquire", "close", "release"]


def test_the_sessions_are_closed_even_if_the_lock_never_comes_free():
    api = _api()
    closed = []
    api._close_sessions = lambda: closed.append(True)

    class NeverFree:
        def acquire(self, *_args, **_kwargs):
            return False

        def release(self):  # pragma: no cover - must never be reached
            raise AssertionError("released a lock that was never acquired")

    api._api_lock = NeverFree()

    api.close_transport(timeout=0.01)

    assert closed == [True], "a session was left open because the lock was busy"


# --- a heating schedule that fails must not be re-fetched every cycle ---


SCHEDULE_ROW = "Heating circuit 1-Heizprogramm1"


def _circuit_times_api(responses, data_type=6, value=None):
    """An api with one schedule parameter, answering from `responses`.

    `data_type` and `value` are what the portal declared and what the value
    read already put in the row - the two things that decide whether this
    parameter counts as a programme at all.
    """
    api = _api()
    rows = {}
    if value is not None:
        rows[SCHEDULE_ROW] = Reading(
            value=value,
            unit=None,
            friendly_name="Heating programme",
            parameter_id="Heizprogramm1",
            platform="sensor",
        )
    api.data = {"1234": rows}
    api.modules = {
        "1234": {
            (0, 1): {
                "Index": 0,
                "Type": 1,
                "Name": "Heating circuit 1",
                "parameters": {
                    "Heizprogramm1": {
                        "ParameterID": "Heizprogramm1",
                        "DataType": data_type,
                    }
                },
            }
        }
    }
    calls = []

    def make_api_call(url, **_kwargs):
        calls.append(url)
        answer = responses.pop(0) if responses else None
        if isinstance(answer, Exception):
            raise answer
        return FakeResponse(answer)

    api.make_api_call = make_api_call
    return api, calls


def test_a_failing_schedule_is_not_refetched_on_every_cycle():
    """The timestamp used to be written after a SUCCESS.

    A schedule that keeps failing therefore never engaged the interval guard,
    so every coordinator cycle spent two more requests on it - at a portal
    that was already failing, against an IP the portal blocks past 10,000
    requests per 12 hours.
    """
    api, calls = _circuit_times_api(
        [exceptions.WemPortalError("portal unavailable")] * 10
    )

    api._fetch_circuit_times("1234")
    after_first = len(calls)
    api._fetch_circuit_times("1234")

    assert after_first >= 1, "the first cycle did not even try"
    assert len(calls) == after_first, (
        "the failed schedule was fetched again on the very next cycle"
    )


def test_an_answer_without_a_week_is_not_a_delivered_schedule():
    """Any JSON object counted as a schedule, `{}` included.

    Three things went wrong at once for an answer with no week in it: the
    hour of throttle was spent on it, the sensor threw the empty list away
    and fell back to the raw plan - and, since the ageing pass exempts a
    programme "while the fetch still feeds it", an empty list read as being
    fed, so the row could not age out either.
    """
    api, _calls = _circuit_times_api([{"JobID": 7}, {}] * 5, value="MoDiMi")

    api._fetch_circuit_times("1234")

    assert not api.data["1234"][SCHEDULE_ROW].circuit_times_day, (
        "an empty answer was stored as the week, which reads as still being fed"
    )
    # A success stamps the attempt at NOW and buys a full hour; a failure is
    # back-dated to the shorter retry. So the distance from now is what says
    # which of the two this counted as.
    stamped = next(iter(api._last_circuit_times_fetch.values()))
    assert time.monotonic() - stamped > 60, (
        "an answer with no week was stamped as a delivered schedule"
    )


def test_a_refresh_without_a_job_id_also_counts_as_an_attempt():
    """The early `continue` costs a request just like a raised error does."""
    api, calls = _circuit_times_api([{"NoJobID": True}] * 10)

    api._fetch_circuit_times("1234")
    after_first = len(calls)
    api._fetch_circuit_times("1234")

    assert after_first == 1, "the refresh should have been the only request"
    assert len(calls) == 1, "a refresh that named no job was repeated at once"


def test_the_failed_schedule_is_tried_again_after_the_retry_interval():
    """Back-dated, not blocked: one bad cycle must not cost a full hour."""
    api, _calls = _circuit_times_api([exceptions.WemPortalError("nope")] * 10)

    api._fetch_circuit_times("1234")
    stamp = api._last_circuit_times_fetch[("1234", ModuleRef(0, 1), "Heizprogramm1")]

    waited = time.monotonic() - stamp
    assert waited >= schedule.CIRCUIT_TIMES_REFRESH_INTERVAL_SECONDS - (
        schedule.CIRCUIT_TIMES_RETRY_INTERVAL_SECONDS + 5
    ), "the retry was pushed out further than the retry interval"
    assert waited < schedule.CIRCUIT_TIMES_REFRESH_INTERVAL_SECONDS, (
        "the schedule would be retried immediately"
    )


def test_two_circuits_with_the_same_programme_id_are_both_fetched():
    """The throttle keyed on (device, parameter id) and left the module out.

    Two heating circuits are two modules of one type sharing one parameter
    catalogue, so both programmes carry the same id. The first one fetched
    stamped the key, and the second was "not due" on that cycle - and on
    every cycle after it. Its schedule was never read at all, and the only
    trace was a programme sensor that stayed on its JSON fallback forever.
    """
    api, calls = _circuit_times_api(
        [{"JobID": 7}, {"CircuitTimesDay": [], "PossibleValues": []}] * 2
    )
    api.modules["1234"][(1, 1)] = {
        "Index": 1,
        "Type": 1,
        "Name": "Heating circuit 2",
        "parameters": {
            "Heizprogramm1": {"ParameterID": "Heizprogramm1", "DataType": 6}
        },
    }

    api._fetch_circuit_times("1234")

    assert len(calls) == 4, (
        f"the second circuit's programme was never fetched - the throttle "
        f"cannot tell the two modules apart: {calls}"
    )


def test_a_successful_schedule_keeps_the_full_interval():
    # A real week, not `CircuitTimesDay: []` as this used to send: an answer
    # with no week in it is a failed read now, so an empty list here would be
    # testing the throttle against the wrong outcome.
    api, _calls = _circuit_times_api(
        [
            {"JobID": 7},
            {"CircuitTimesDay": A_FED_WEEK, "PossibleValues": []},
        ]
    )

    api._fetch_circuit_times("1234")
    stamp = api._last_circuit_times_fetch[("1234", ModuleRef(0, 1), "Heizprogramm1")]

    assert time.monotonic() - stamp < 5, (
        "a successful fetch was back-dated like a failure"
    )


def test_a_scrape_that_arrives_late_invalidates_the_merge_cache():
    """The fallback was decided when there was nothing to merge into.

    In `both` mode the first cycle often has no scrape yet - it is not due,
    or it failed. The merge then finds no scraped row naming the same thing
    and caches the api reading's own key as the target. That answer is
    correct for that moment and never revisited: the guard is "is this key
    cached", so a scrape arriving later leaves the reading pointing at
    itself, and the same value ends up on two entities that refresh on
    different schedules - exactly what the merge exists to prevent.

    The second half matters as much: an unchanged inventory must NOT clear
    the cache, or every cycle would redo the name matching for nothing.
    """
    api = _api()
    api.data = {"1234": {}}
    scraped = {"heat_pump-outside": Reading(value=1.0, platform="sensor")}

    api.scraping_mapper[("1234", ModuleRef(0, 1), "Outside")] = ["Heat pump-Outside"]
    api._merge_webscraping_data("1234", scraped)

    assert api.scraping_mapper == {}, (
        "the first scrape of the session left the fallback mapping in place"
    )

    api.scraping_mapper[("1234", ModuleRef(0, 1), "Outside")] = ["heat_pump-outside"]
    api._merge_webscraping_data("1234", scraped)

    assert api.scraping_mapper, "an unchanged scrape inventory dropped the cache"


def test_a_module_id_sent_as_a_list_does_not_cost_the_devices_read():
    """The same portal answer the mapper already guards against, two lines on.

    mapper._described_module wraps BOTH the build and the lookup, because
    `ModuleIndex: []` builds a ModuleRef without complaint and only raises
    when something hashes it. The freshness stamp built one the same way and
    looked it up unguarded - inside _fetch_parameter_values' try, so the
    readings that had just been mapped correctly were reported back as a
    failed read. The device then counted as failed for that cycle and its
    values started ageing towards unknown.

    Asserts the good module too: skipping the whole loop would pass a test
    that only checks for the absence of a crash.
    """
    api = _api()
    answered = ModuleRef(module_index=0, module_type=1)
    api.modules = {"1234": {answered: {"Index": 0, "Type": 1, "Name": "Circuit"}}}
    values = {
        "Modules": [
            {"ModuleIndex": [], "ModuleType": 1},
            {"ModuleIndex": 0, "ModuleType": 1},
        ]
    }

    api._stamp_answered_modules("1234", values)

    assert answered in api._module_answered_at["1234"], (
        "the unusable entry took the module that answered beside it"
    )


def test_the_schedule_guard_reads_the_clock_it_stamped():
    """The per-programme half of the clock rule the statistics guard has:
    a stamp left on the monotonic clock must not read as decades old.
    """
    api, calls = _circuit_times_api(
        [{"JobID": 7}, {"CircuitTimesDay": [], "PossibleValues": []}]
    )
    key = ("1234", ModuleRef(0, 1), "Heizprogramm1")
    api._last_circuit_times_fetch[key] = time.monotonic()

    api._fetch_circuit_times("1234")

    assert calls == [], "the schedule guard was read on another clock"


def test_a_schedule_is_fetched_on_the_first_cycle_after_a_reboot(monkeypatch):
    """The per-programme half of the zero-is-not-never rule: a missing key
    means never fetched, not "fetched when the machine booted"."""
    monkeypatch.setattr(
        schedule,
        "CIRCUIT_TIMES_REFRESH_INTERVAL_SECONDS",
        time.monotonic() + 3600,
    )
    api, calls = _circuit_times_api(
        [{"JobID": 7}, {"CircuitTimesDay": [], "PossibleValues": []}]
    )

    api._fetch_circuit_times("1234")

    assert calls, "a programme never fetched was treated as just fetched"


# --- the fetch has to recognise a programme the portal types as a switch


def test_a_programme_the_portal_types_as_a_switch_is_still_fetched():
    """DataType 6 is one of two ways the portal types a programme.

    On a 3.1.3.0 portal every one of them arrives as DataType 2 with a JSON
    object in the value, so keying on the declared type alone meant this
    fetch - the only path that asks the DEVICE for its schedule instead of
    reading the portal's stored copy - never ran at all. It did not fail; it
    was never entered, which is why no log ever mentioned it.
    """
    api, calls = _circuit_times_api(
        [{"JobID": 7}, {"CircuitTimesDay": [], "PossibleValues": []}],
        data_type=2,
        value='{"MO-1":"00:00-24:00"}',
    )

    api._fetch_circuit_times("1234")

    assert calls, "a programme typed as a switch was never asked about"


def test_a_plain_switch_is_not_mistaken_for_a_programme():
    """The other half: DataType 2 is the ordinary switch type, and asking the
    portal for the weekly schedule of a pump relay would waste two requests
    per switch per hour against an account it blocks past 10,000."""
    api, calls = _circuit_times_api(
        [{"JobID": 7}, {"CircuitTimesDay": []}],
        data_type=2,
        value=1.0,
    )

    api._fetch_circuit_times("1234")

    assert calls == [], "a plain switch was fetched as if it had a schedule"


def test_the_fetch_adds_to_the_programme_instead_of_replacing_it():
    """It used to write the fixed word "Active" into the same row the value
    read fills, so a readable week was replaced by a placeholder once an
    hour until the next cycle put it back."""
    schedule = '{"MO-1":"00:00-24:00"}'
    api, _calls = _circuit_times_api(
        [{"JobID": 7}, {"CircuitTimesDay": A_FED_WEEK, "PossibleValues": ["H"]}],
        data_type=2,
        value=schedule,
    )

    api._fetch_circuit_times("1234")

    row = api.data["1234"][SCHEDULE_ROW]
    assert row.value == schedule, "the programme was replaced by a placeholder"
    assert row.circuit_times_day == A_FED_WEEK
    assert row.possible_values == ["H"]


def test_a_row_only_this_fetch_knows_about_still_gets_a_placeholder():
    """Where the value read never delivered the programme, this fetch is the
    only source there is - and a row needs some state to show."""
    api, _calls = _circuit_times_api(
        [{"JobID": 7}, {"CircuitTimesDay": A_FED_WEEK, "PossibleValues": []}],
    )

    api._fetch_circuit_times("1234")

    assert api.data["1234"][SCHEDULE_ROW].value == "Active"


# --- a scraped reading that is gone must not be shown as current -------


def _scraped_row(value, unit="°C"):
    """One row as the scraper hands it over. Named apart from _scraped_row()
    above, which builds a whole scrape from key names - defining a second
    `_scraped` silently rebound the first for every test in this file."""
    return Reading(
        value=value,
        unit=unit,
        friendly_name="Setpoint",
        icon=None,
        parameter_id="wp-solltemperatur",
        platform="sensor",
    )


def test_a_scraped_row_without_a_value_clears_the_sensor():
    """Measured on a live installation: the portal rendered "--" for a
    setpoint it no longer had, the scrape read that as no value - and the old
    value was carried over, so a setpoint read 50.5 degrees for three hours while the
    portal and the heat pump both showed nothing."""
    api = _api()
    api._merge_webscraping_data("0000", {"wp-solltemperatur": _scraped_row(50.5)})
    assert api.data["0000"]["wp-solltemperatur"].value == 50.5

    api._merge_webscraping_data(
        "0000", {"wp-solltemperatur": _scraped_row(None, unit="")}
    )

    assert api.data["0000"]["wp-solltemperatur"].value is None, (
        "a reading the portal no longer has was reported as current"
    )


def test_the_unit_is_still_carried_over():
    """The other half of the same block, and it must stay: a "--" row has no
    unit, and Home Assistant complains when one changes."""
    api = _api()
    api._merge_webscraping_data("0000", {"wp-solltemperatur": _scraped_row(50.5)})

    api._merge_webscraping_data(
        "0000", {"wp-solltemperatur": _scraped_row(None, unit="")}
    )

    assert api.data["0000"]["wp-solltemperatur"].unit == "°C"


def test_a_row_that_stops_being_scraped_stops_showing_its_last_value():
    api = _api()
    api._merge_webscraping_data(
        "0000",
        {
            "wp-solltemperatur": _scraped_row(50.5),
            "wp-vorlauf": _scraped_row(31.0),
        },
    )

    api._merge_webscraping_data("0000", {"wp-vorlauf": _scraped_row(32.0)})

    assert api.data["0000"]["wp-solltemperatur"].value is None
    assert api.data["0000"]["wp-vorlauf"].value == 32.0


def test_the_entity_of_a_vanished_row_is_kept():
    """Cleared, not removed: the entity still exists in Home Assistant, and
    dropping the key makes its platform log "Can't find ..." every cycle."""
    api = _api()
    api._merge_webscraping_data("0000", {"wp-solltemperatur": _scraped_row(50.5)})

    api._merge_webscraping_data("0000", {"wp-vorlauf": _scraped_row(31.0)})

    assert "wp-solltemperatur" in api.data["0000"]


def test_the_first_cycle_clears_nothing():
    """There is nothing to compare against yet.

    The reading just scraped is the one that matters here: an off-by-one in
    which set is returned - the keys that are gone, or the keys that are
    here - wipes every value on the very first cycle of every session, and
    the entities come up empty until the second one.
    """
    api = _api()
    api.data["0000"] = {"left-over": _scraped_row(12.0)}

    api._merge_webscraping_data("0000", {"wp-vorlauf": _scraped_row(31.0)})

    assert api.data["0000"]["wp-vorlauf"].value == 31.0, (
        "the first cycle cleared the values it had just read"
    )
    assert api.data["0000"]["left-over"].value == 12.0


# --- a device with nothing discovered must not be asked for values ------


def test_a_device_with_no_parameters_is_not_asked_for_values(caplog):
    """The portal answers a read with an empty module list with 400.

    Upstream issue #66 is a log of exactly that: {'DeviceID': 424,
    'Modules': []} rejected every cycle until the reporter switched to web
    mode. It is reachable from the other side here too - a module whose
    EventType/Read answers 400 is dropped from the cache as unsupported, so
    a device where that happens to all of them ends up with this list.
    """
    import logging

    api = _api()
    api.data = {"1234": {}}
    # Modules ARE known - discovery just never produced parameters for them.
    # That is what separates this from a device that has no modules at all,
    # which has nothing to poll and is not a failure.
    api.modules = {"1234": {(0, 1): {"Index": 0, "Type": 1, "Name": "Heat pump"}}}
    calls = []
    api.make_api_call = lambda url, **_kwargs: calls.append(url) or FakeResponse({})

    with caplog.at_level(logging.WARNING):
        failure = api._fetch_parameter_values("1234")

    assert calls == [], "a read with an empty module list was sent anyway"
    assert isinstance(failure, str), (
        "a device whose discovery produced nothing was counted as refreshed"
    )
    assert "no known parameters" in failure, (
        "the reason reaching the caller does not say what went wrong"
    )
    assert "no known parameters" in caplog.text


def test_a_device_with_no_modules_at_all_is_not_a_failure():
    """The distinction the first version of the guard missed.

    A device the portal lists but that has nothing to poll is not broken.
    Failing the cycle for it drags every other device into a backoff over a
    device that is simply empty - which three existing tests object to.
    """
    api = _api()
    api.data = {"1234": {}}
    api.modules = {"1234": {}}
    calls = []
    api.make_api_call = lambda url, **_kwargs: calls.append(url) or FakeResponse({})

    assert api._fetch_parameter_values("1234") is NoRead.NOTHING_TO_READ
    assert calls == [], "a read with an empty module list was sent anyway"


def test_a_refused_description_is_retried_within_the_hour_not_the_day():
    """A module that has nothing yet is the URGENT one, not the patient one.

    A failed RE-read already retried in an hour, because the module keeps
    showing its known parameters meanwhile. A failed FIRST description waited
    a full day - and that module has nothing to show at all, so the device it
    belongs to stayed empty for a day over one refused request. The urgency
    was exactly inverted.
    """
    api = _api()
    values = {"Index": 0, "Type": 1, "Name": "Heat pump"}

    api._note_undescribed_module(
        "1234", values, "the portal rejected the request", unsupported=True
    )

    age = time.time() - values["parameters_fetched_at"]
    due_in = discovery.PARAMETER_REDISCOVERY_INTERVAL_SECONDS - age
    assert due_in <= discovery.PARAMETER_REDISCOVERY_RETRY_SECONDS + 5, (
        "a refused description waits the full day before it is asked again"
    )
    assert values["description_refused"] is True


def test_a_module_that_says_it_is_empty_keeps_the_daily_round():
    """The other half, and the reason this is not one branch.

    An empty description is an ANSWER: the module says it has nothing to
    poll. Believing it costs one request a day; retrying it hourly would
    spend twenty-four times that on modules that answered correctly the
    first time.
    """
    api = _api()
    values = {"Index": 0, "Type": 1, "Name": "Heat pump"}

    api._note_undescribed_module(
        "1234", values, "it described no parameters", unsupported=False
    )

    assert time.time() - values["parameters_fetched_at"] < 5, (
        "a module that answered was back-dated as if it had refused"
    )
    assert "description_refused" not in values


def test_a_device_whose_modules_were_all_refused_says_so(caplog):
    """ "No entities appeared" must not be the only symptom.

    The cycle deliberately does NOT fail - the device may genuinely have
    nothing, and failing would drag every other device into a backoff. But
    the refusal is the reason there is nothing to show, and it used to be a
    debug line, so the user saw an empty device and no explanation anywhere.
    """
    import logging

    api = _api()
    api.data = {"1234": {}}
    api.modules = {
        "1234": {
            (0, 1): {
                "Index": 0,
                "Type": 1,
                "parameters": {},
                "description_refused": True,
            }
        }
    }
    calls = []
    api.make_api_call = lambda url, **_kwargs: calls.append(url) or FakeResponse({})

    with caplog.at_level(logging.WARNING):
        failure = api._fetch_parameter_values("1234")

    assert failure is NoRead.NOTHING_TO_READ, (
        "a refused description must not fail the whole cycle"
    )
    assert calls == [], "a read with an empty module list was sent anyway"
    assert "refused to describe" in caplog.text, (
        "an empty device gave the user nothing to go on"
    )


def test_a_device_that_is_simply_empty_stays_quiet(caplog):
    """The counterpart: no refusal, no warning.

    Without this the previous test would pass just as well against a warning
    on every empty device, which is noise on an installation where a module
    legitimately has nothing to poll.
    """
    import logging

    api = _api()
    api.data = {"1234": {}}
    api.modules = {"1234": {(0, 1): {"Index": 0, "Type": 1, "parameters": {}}}}

    with caplog.at_level(logging.WARNING):
        assert api._fetch_parameter_values("1234") is NoRead.NOTHING_TO_READ

    assert not caplog.records, f"an empty device warned anyway: {caplog.text}"


def test_a_description_that_arrives_clears_the_refusal():
    """The flag is persisted with the module cache, so a refusal that is
    never cleared outlives the restart that fixed it."""
    api = _api()
    api.modules = {
        "1234": {
            (0, 1): {"Index": 0, "Type": 1, "description_refused": True},
        }
    }

    api._store_module_description(
        "1234",
        (0, 1),
        api.modules["1234"][(0, 1)],
        FakeResponse({"Parameters": [{"ParameterID": "P1"}]}),
    )

    module = api.modules["1234"][(0, 1)]
    assert module["parameters"] == {"P1": {"ParameterID": "P1"}}
    assert "description_refused" not in module


def test_a_parameter_the_portal_stopped_describing_stops_being_published():
    """The parameter list is replaced on every re-read; the readings are a
    second dict that nothing pruned.

    So a parameter the portal stops describing keeps its last value, and the
    entity goes on publishing it as current for the rest of the session with
    nothing in the log. `_clear_unanswered` cannot reach it either - that
    pass only walks the parameters the portal still describes, which is
    exactly the set this one just left.

    Only the disappeared parameter may go. A row the web scraper maintains
    was never in the description, so deleting it here would throw away a
    value this path knows nothing about.
    """
    api = _api()
    api.modules = {
        "1234": {
            (0, 1): {
                "Index": 0,
                "Type": 1,
                "Name": "Heizkreis",
                "parameters": {
                    "P1": {"ParameterID": "P1"},
                    "P2": {"ParameterID": "P2"},
                },
            }
        }
    }
    api.data = {
        "1234": {
            "ConnectionStatus": 0,
            "Heizkreis-P1": Reading(value=21.0, parameter_id="P1"),
            "Heizkreis-P2": Reading(value=50.5, parameter_id="P2"),
            "Heizkreis-Vorlauftemperatur": Reading(value=42.0),
        }
    }

    api._store_module_description(
        "1234",
        (0, 1),
        api.modules["1234"][(0, 1)],
        FakeResponse({"Parameters": [{"ParameterID": "P1"}]}),
    )

    device_data = api.data["1234"]
    assert "Heizkreis-P2" not in device_data, (
        "the reading of a parameter the portal no longer describes stayed "
        "behind, and every cycle republishes its last value as current"
    )
    assert device_data["Heizkreis-P1"].value == 21.0
    assert device_data["Heizkreis-Vorlauftemperatur"].value == 42.0, (
        "a scraped row the description never contained was taken with it"
    )
    assert device_data["ConnectionStatus"] == 0


def _api_with_p2_merged_into_a_scraped_row(scrape_feeds_it):
    api = _api()
    api.modules = {
        "1234": {
            ModuleRef(0, 1): {
                "Index": 0,
                "Type": 1,
                "Name": "Heizkreis",
                "parameters": {
                    "P1": {"ParameterID": "P1"},
                    "P2": {"ParameterID": "P2"},
                },
            }
        }
    }
    api.data = {
        "1234": {
            "heizkreis-p2": Reading(
                value=21.5,
                parameter_id="P2",
                circuit_times_day=A_FED_WEEK,
                possible_values=[1, 2, 3],
            )
        }
    }
    api.scraping_mapper = {("1234", ModuleRef(0, 1), "P2"): ["heizkreis-p2"]}
    api._previous_scraper_keys = ["heizkreis-p2"]
    api.spider_retry_count = 0 if scrape_feeds_it else 3
    api._store_module_description(
        "1234",
        ModuleRef(0, 1),
        api.modules["1234"][ModuleRef(0, 1)],
        FakeResponse({"Parameters": [{"ParameterID": "P1"}]}),
    )
    return api.data["1234"]["heizkreis-p2"]


def test_a_dropped_parameter_is_cleared_where_the_merge_put_it():
    """In `both` mode its value lives in the scraped row it was merged into,
    and only its own key was dropped. With the scrape failing nothing else
    refreshed that row, and the last value of a parameter the portal no
    longer has stood there as current, its module stamps moving on."""
    row = _api_with_p2_merged_into_a_scraped_row(scrape_feeds_it=False)

    assert row.value is None


def test_a_dropped_parameter_leaves_a_row_the_scrape_still_feeds():
    """The row is the page's too; while the scrape delivers it, the next
    scrape refreshes its value - blanking it now would only flicker."""
    row = _api_with_p2_merged_into_a_scraped_row(scrape_feeds_it=True)

    assert row.value == 21.5


@pytest.mark.parametrize("scrape_feeds_it", [True, False])
def test_a_dropped_programme_takes_its_week_with_it(scrape_feeds_it):
    """The week is the schedule fetch's, and that fetch walks the parameters
    still described: kept on the row, and carried on by every scrape, it
    outlived the programme it belonged to for good."""
    row = _api_with_p2_merged_into_a_scraped_row(scrape_feeds_it)

    assert row.circuit_times_day is None
    assert row.possible_values is None


def test_a_device_with_parameters_is_still_read():
    """The guard must not swallow the ordinary case."""
    api = _api()
    api.data = {"1234": {}}
    api.modules = {
        "1234": {
            (0, 1): {
                "Index": 0,
                "Type": 1,
                "Name": "Heat pump",
                "parameters": {"AktRaumSoll": {"ParameterID": "AktRaumSoll"}},
            }
        }
    }
    calls = []

    def make_api_call(url, **_kwargs):
        calls.append(url)
        if url == wemportalapi.API_REFRESH_URL:
            return FakeResponse({"Status": 0, "JobID": 7})
        return FakeResponse(
            {
                "Modules": [
                    {
                        "ModuleIndex": 0,
                        "ModuleType": 1,
                        "Values": [
                            {
                                "ParameterID": "AktRaumSoll",
                                "NumericValue": 21.0,
                                "Unit": "°C",
                            }
                        ],
                    }
                ]
            }
        )

    api.make_api_call = make_api_call

    assert api._fetch_parameter_values("1234") is None
    assert wemportalapi.API_REFRESH_URL in calls


# --- the parameter list is re-read, and a failed re-read keeps it -------


def _discovery_api(answers, fetched_at=None):
    """An api with one cached module, answering EventType/Read from `answers`.

    Logged in, as discovery always is: it runs behind the session check."""
    api = _api_after_a_poll()
    api.data = {"1234": {"ConnectionStatus": 0}}
    module = {
        "Index": 0,
        "Type": 1,
        "Name": "Heat pump",
        "parameters": {"Known": {"ParameterID": "Known"}},
    }
    if fetched_at is not None:
        module["parameters_fetched_at"] = fetched_at
    api.modules = {"1234": {(0, 1): module}}
    calls = []

    def make_api_call(url, **_kwargs):
        calls.append(url)
        answer = answers.pop(0) if answers else None
        if isinstance(answer, Exception):
            raise answer
        return FakeResponse(answer)

    api.make_api_call = make_api_call
    return api, calls


def _two_device_discovery_api():
    """Two devices, neither with parameter definitions - so discovery is due
    for both and the filter is the only thing that can tell them apart."""
    api = _api()
    api.data = {
        "1234": {"ConnectionStatus": 0},
        "9999": {"ConnectionStatus": 0},
    }
    api.modules = {
        device_id: {(0, 1): {"Index": 0, "Type": 1, "Name": "Heat pump"}}
        for device_id in ("1234", "9999")
    }
    asked = []
    api._discover_device_parameters = asked.append
    return api, asked


def test_a_disabled_device_is_not_asked_for_its_parameter_definitions():
    """The filter reached the readings and stopped there.

    The coordinator works out which devices the user has switched off and
    hands the list to fetch_data, which passes it to the value reads - but
    the discovery in between was called without it. Discovery is the most
    expensive thing this integration does: five seconds of sleep and at least
    one request PER MODULE, and the portal counts requests per IP. A disabled
    device paid all of it, once a day and on every install whose cache is
    incomplete.
    """
    api, asked = _two_device_discovery_api()

    api.get_parameters(["1234"])

    assert asked == ["1234"], f"a disabled device was asked anyway: {asked}"


def test_no_filter_still_means_every_device():
    """`None` is "no filter" and an empty list is "every device is off" - the
    two must not collapse into each other here either."""
    api, asked = _two_device_discovery_api()
    api.get_parameters(None)
    assert sorted(asked) == ["1234", "9999"]

    api, asked = _two_device_discovery_api()
    api.get_parameters([])
    assert asked == []


def test_discovery_is_not_even_started_for_disabled_devices_alone():
    """The step before: if the only device with definitions missing is one
    the user switched off, nothing is due at all.

    Without this the cycle announces "Reading parameter definitions from the
    portal" and then reads none - which reads like a portal problem in the
    log rather than a filter doing its job.
    """
    api, asked = _two_device_discovery_api()
    api._first_cycle_done = True

    api._discover_parameters_if_due([])

    assert asked == []


def test_the_expert_lock_belongs_to_the_worker_not_to_its_awaiter(monkeypatch):
    """A cancelled await must not hand the portal to the next operation.

    The lock used to be taken on the event loop and released in the awaiting
    coroutine's `finally`. A cancellation - a reload, an unload, a timeout -
    runs that `finally` while the executor thread is still driving the
    Fachmann session, so the next operation of the same account opened a
    second session beside it. Held by the thread that does the work, the
    only thing that can release it is that work finishing.

    Driven with two real threads: the second call has to be refused for as
    long as the first is inside the portal, and to succeed once it is out.
    """
    import threading

    from custom_components.wemportal import expert_controller

    entry = types.SimpleNamespace(data={}, options={})
    api = types.SimpleNamespace(
        check_expert_cooldown=lambda: None,
        activate_expert_cooldown=lambda: None,
        expert_cookies={},
    )
    inside_the_portal = threading.Event()
    let_it_finish = threading.Event()
    lock = threading.Lock()

    class _Client:
        def __init__(self, *_args, **_kwargs):
            pass

        def read_many(self, _ids):
            inside_the_portal.set()
            let_it_finish.wait(timeout=10)
            return {}

    monkeypatch.setattr(
        expert_controller, "read_expert_values", expert_controller.read_expert_values
    )
    monkeypatch.setattr(
        "custom_components.wemportal.expert_writer.WemPortalExpertClient", _Client
    )

    def first():
        expert_controller.read_expert_values(entry, api, ["ev"], None, lock)

    worker = threading.Thread(target=first)
    worker.start()
    assert inside_the_portal.wait(timeout=10), "the first read never got going"

    # The awaiter of the first read is gone by now - cancelled, unloaded,
    # timed out. The work is not.
    with pytest.raises(expert_controller.ExpertBusy):
        expert_controller.read_expert_values(entry, api, ["ev"], None, lock)

    let_it_finish.set()
    worker.join(timeout=10)

    # And free again once the work really ended.
    expert_controller.read_expert_values(entry, api, ["ev"], None, lock)


def test_a_write_publishes_every_value_it_sent():
    """Whoever writes, and whatever it carried along.

    The row update used to be an optional callback the CALLER passed in - so
    the entity path published its main value and the holiday service, which
    writes begin and end in one request, published nothing at all. And even
    the entity path left the companion values behind, although they went out
    on the wire just as much. Anything queued on the lock then read a row
    that still said what it said before the write.

    Owned by the write now: it is the only place that knows the whole
    request, and it is the one holding the lock while the next writer waits.
    """
    api = _api_after_a_poll()
    begin = Reading(value=1.0, parameter_id="U_Beginn", module_index=0, module_type=1)
    end = Reading(value=2.0, parameter_id="U_Ende", module_index=0, module_type=1)
    other_module = Reading(
        value=3.0, parameter_id="U_Beginn", module_index=1, module_type=1
    )
    api.data = {
        "1234": {
            "Heat pump-U_Beginn": begin,
            "Heat pump-U_Ende": end,
            "Circuit-U_Beginn": other_module,
        }
    }
    api._change_value = lambda *_args, **_kwargs: None

    api.change_value("1234", "U_Beginn", 0, 1, 10.0, together_with={"U_Ende": 20.0})

    assert (begin.value, end.value) == (10.0, 20.0), (
        "the request carried both values but only published some of them"
    )
    assert other_module.value == 3.0, (
        "a parameter of the same name in ANOTHER module was overwritten"
    )


def test_a_companion_repeating_the_written_date_does_not_undo_it():
    """A module renamed while loaded keeps its old rows beside the new ones,
    so the companions of a date write can carry the written parameter itself,
    at its old value. The request let the new value win and the published
    rows did not: they kept the old date, and the next write of the other
    date carried it back to the portal."""
    from custom_components.wemportal.models import date_companions

    api = _api_after_a_poll()

    def date_row(parameter_id, value):
        return Reading(
            value=value,
            parameter_id=parameter_id,
            module_index=0,
            module_type=1,
            platform="date",
        )

    rows = {
        "Before-U_Beginn": date_row("U_Beginn", 10.0),
        "Before-U_Ende": date_row("U_Ende", 20.0),
        "After-U_Beginn": date_row("U_Beginn", 10.0),
        "After-U_Ende": date_row("U_Ende", 20.0),
    }
    api.data = {"1234": rows}
    api._companions_read_again = lambda _device, _module, values: values()
    sent = []
    api._change_value = lambda *_args, **kwargs: sent.append(kwargs["together_with"])

    api.change_value(
        "1234",
        "U_Beginn",
        0,
        1,
        11.0,
        together_with=lambda: date_companions(rows, 0, 1, "After-U_Beginn"),
    )
    api.change_value(
        "1234",
        "U_Ende",
        0,
        1,
        21.0,
        together_with=lambda: date_companions(rows, 0, 1, "After-U_Ende"),
    )

    assert {key: row.value for key, row in rows.items()} == {
        "Before-U_Beginn": 11.0,
        "Before-U_Ende": 21.0,
        "After-U_Beginn": 11.0,
        "After-U_Ende": 21.0,
    }, "the published rows kept a date the portal had just been told to change"
    assert sent[1]["U_Beginn"] == 11.0, (
        "the second write carried the first one's old date back to the portal "
        "(fixed values here: a companion read asks the portal, see "
        "test_companion_read)"
    )


def _dates_changed_elsewhere(api, end):
    """A fresh read finding the end date someone set in the app meanwhile."""
    asked = []

    def fresh_read(device_id):
        asked.append(device_id)
        api.data[device_id]["Heat pump-HolidayEnd"].value = end
        api._last_values_answer[device_id] = {
            "Modules": [
                {
                    "ModuleIndex": 0,
                    "ModuleType": 1,
                    "Values": [{"ParameterID": "HolidayEnd"}],
                }
            ]
        }
        return None

    api._fetch_parameter_values = fresh_read
    return asked


def _a_holiday_module(api):
    api.data = {
        "1234": {
            "Heat pump-HolidayEnd": Reading(
                value=1.0, parameter_id="HolidayEnd", module_index=0, module_type=1
            )
        }
    }
    sent = []
    api._change_value = lambda *_a, **kwargs: sent.append(kwargs["together_with"])
    return sent


def _companions_from_rows(api):
    return lambda: {"HolidayEnd": api.data["1234"]["Heat pump-HolidayEnd"].value}


def test_a_companion_changed_in_the_app_is_not_sent_back_stale():
    """The other holiday date travels with a write unchanged - as the rows
    last showed it. Set in the app or the web portal since the last poll,
    the write took that change back, and the read-back, which looks at the
    written date only, did not notice. The rows are read again first."""
    api = _api_after_a_poll()
    sent = _a_holiday_module(api)
    asked = _dates_changed_elsewhere(api, end=5.0)

    api.change_value(
        "1234", "HolidayBegin", 0, 1, 2.0, together_with=_companions_from_rows(api)
    )

    assert asked == ["1234"], "the companions were not read again before the write"
    assert sent == [{"HolidayEnd": 5.0}], (
        f"the write sent the other date back as the rows last showed it: {sent}"
    )


def test_a_companion_that_cannot_be_read_again_stops_the_write():
    """Sending the cached companion instead is the stale write the fresh read
    exists to prevent; nothing goes out, and the reason does."""
    api = _api_after_a_poll()
    sent = _a_holiday_module(api)
    api._fetch_parameter_values = lambda _device_id: "the portal did not answer"

    with pytest.raises(exceptions.WemPortalError, match="did not answer"):
        api.change_value(
            "1234", "HolidayBegin", 0, 1, 2.0, together_with=_companions_from_rows(api)
        )

    assert sent == [], f"a write went out with an unconfirmed companion: {sent}"


def test_a_write_resolves_and_publishes_its_companions_under_the_lock():
    """A holiday write carries the module's other dates: resolved from a
    callable and published into the rows, both UNDER the lock, so a writer
    queued on it reads what this write set, not the values from before it.

    Asserted on the lock's own state at the moment of publish, not on a race
    between two threads: the version this replaced arranged that race with a
    sleep the autouse fixture turns into a no-op, so it proved neither that the
    second writer waited nor that the row was current when it read it. Held
    when the publish runs, it is in the rows before the next writer gets in;
    released first, that writer reads the pre-write row and undoes this one.
    """
    api = _api_after_a_poll()
    api.data = {
        "1234": {
            "Heat pump-HolidayEnd": Reading(
                value=1.0, parameter_id="HolidayEnd", module_index=0, module_type=1
            )
        }
    }
    api._companions_read_again = lambda _device, _module, values: values()
    seen = {}
    api._change_value = lambda *_a, **kwargs: seen.__setitem__(
        "sent", kwargs.get("together_with")
    )
    locked_at_publish = {}
    real_publish = api._publish_accepted_values

    def traced_publish(*args, **kwargs):
        locked_at_publish["held"] = api._api_lock.locked()
        return real_publish(*args, **kwargs)

    api._publish_accepted_values = traced_publish

    locked_at_resolve = {}

    def companions():
        locked_at_resolve["held"] = api._api_lock.locked()
        return {"HolidayEnd": 3.0}

    api.change_value("1234", "HolidayBegin", 0, 1, 2.0, together_with=companions)

    assert seen["sent"] == {"HolidayEnd": 3.0}, (
        f"the callable companion set was not resolved before the write: {seen['sent']}"
    )
    assert locked_at_resolve.get("held"), (
        "the companions were read before the lock, so a writer ahead of this "
        "one had not published yet and its dates went back out stale"
    )
    assert locked_at_publish.get("held"), (
        "the values were published after the lock was released, so a writer "
        "queued on it reads the pre-write rows and undoes this one"
    )


def test_a_write_after_a_transport_reset_logs_in_again():
    """Polls restore the session; a write went straight to the wire.

    Two failing cycles drop the HTTP sessions and clear `valid_login`, and
    the next POLL puts both back through _ensure_api_session. A write does
    not go through that - it takes the lock and calls the portal - so a
    service call or an automation landing in that window met a `session` of
    None and failed until a poll happened to run first. On the default
    interval that is minutes of writes doing nothing.
    """
    api = _api()
    api.session = None
    api.valid_login = False
    logins = []
    api.api_login = lambda: (logins.append(True), setattr(api, "valid_login", True))
    api._change_value = lambda *_args, **_kwargs: None

    api.change_value("1234", "P1", 0, 1, 21.0)

    assert logins, "the write went to the portal without a session to send it on"


def test_a_write_with_a_live_session_does_not_log_in_again():
    """The other half: a login per write would be one more request against an
    account the portal blocks after 10,000 of them."""
    api = _api()
    api.valid_login = True
    logins = []
    api.api_login = lambda: logins.append(True)
    api._change_value = lambda *_args, **_kwargs: None

    api.change_value("1234", "P1", 0, 1, 21.0)

    assert logins == [], "a write spent a login it did not need"


def test_a_refused_discovery_stops_at_the_first_module():
    """The three-strike budget it promised could never be spent.

    make_api_call activates the shared cooldown the moment the portal answers
    403, so the NEXT module's request is refused before it is sent - by a
    ForbiddenError carrying no HTTP status, which misses the 403 branch
    entirely and re-raises. The counter never reached two, while the log said
    "strike 1 of 3" and the docstring described a budget.

    What must hold is the behaviour, not the counter: one refusal ends
    discovery rather than walking the remaining modules into the same wall.
    """
    api = _api()
    api.modules = {
        "1234": {
            (0, 1): {"Index": 0, "Type": 1, "Name": "Heat pump"},
            (1, 1): {"Index": 1, "Type": 1, "Name": "Circuit"},
        }
    }
    api._module_description_is_due = lambda *_args: True
    asked = []

    def make_api_call(url, **_kwargs):
        asked.append(url)
        refusal = real_requests.exceptions.HTTPError(
            response=FakeResponse(status_code=403)
        )
        raise exceptions.ForbiddenError("WemPortal forbidden error") from refusal

    api.make_api_call = make_api_call

    with pytest.raises(exceptions.ForbiddenError):
        api._discover_device_parameters("1234")

    assert len(asked) == 1, (
        f"the portal was asked {len(asked)} times after refusing this network"
    )


def test_the_filter_reaches_the_discovery_from_the_cycle_that_starts_it():
    """The leg before the one below, and it was untested for the same reason.

    The test underneath enters at _ensure_api_session, so dropping the
    argument where _fetch_data hands it over stayed green - the covered part
    starts one call too late. Driven from fetch_data, which is what the
    coordinator calls.
    """
    api, asked = _two_device_discovery_api()
    api.valid_login = True
    api._devices_fetched_this_session = True
    api._first_cycle_done = True
    api._fetch_device_status = lambda _device_id: True
    api._fetch_parameter_values = lambda _device_id: None
    api._fetch_circuit_times = lambda _device_id: None
    api.get_statistics = lambda *_args, **_kwargs: None

    api.fetch_data(["1234"])

    assert asked == ["1234"], f"a disabled device was asked anyway: {asked}"


def test_the_filter_survives_the_handover_to_the_reads():
    """The leg between the two tests above, and the one nothing watched.

    The filter travels fetch_data -> get_data -> discovery. Both ends were
    covered and the handover was not: dropping the argument here left every
    test green while a device the user switched off was asked for its
    definitions again. Found by a review of THIS repair, not of the code it
    repaired - the test sat one step behind the line that can regress.
    """
    api, asked = _two_device_discovery_api()
    api.valid_login = True
    api._devices_fetched_this_session = True
    api._first_cycle_done = True
    api._fetch_device_status = lambda _device_id: True
    api._fetch_parameter_values = lambda _device_id: None
    api._fetch_circuit_times = lambda _device_id: None
    api.get_statistics = lambda *_args, **_kwargs: None

    api.get_data(["1234"])

    assert asked == ["1234"], f"a disabled device was asked anyway: {asked}"


def test_a_fresh_parameter_list_is_not_re_read():
    api, calls = _discovery_api([], fetched_at=time.time())

    api.get_parameters()

    assert calls == [], "a list read minutes ago was read again"


def test_a_stale_parameter_list_is_re_read():
    """Cached forever, a parameter added on a module the integration already
    knew - activating an input or output in the portal - was never
    discovered, with no error and no way to force a re-scan."""
    api, calls = _discovery_api(
        [{"Parameters": [{"ParameterID": "Known"}, {"ParameterID": "New"}]}],
        fetched_at=time.time()
        - (discovery.PARAMETER_REDISCOVERY_INTERVAL_SECONDS + 60),
    )

    api.get_parameters()

    assert calls == [discovery.API_EVENT_TYPE_READ_URL]
    assert set(api.modules["1234"][(0, 1)]["parameters"]) == {"Known", "New"}


def test_a_list_with_no_timestamp_is_re_read_once():
    """A cache written before this existed must heal itself."""
    api, calls = _discovery_api([{"Parameters": [{"ParameterID": "Known"}]}])

    api.get_parameters()

    assert calls == [discovery.API_EVENT_TYPE_READ_URL]
    assert api.modules["1234"][(0, 1)]["parameters_fetched_at"] > 0


def test_a_failed_re_read_keeps_the_parameters_it_had():
    """The condition the whole interval rests on.

    Discovery used to run once per session, so dropping a module the portal
    would not describe was harmless. On a timer that path runs again and
    again, and one 403 or maintenance window would throw away a working
    parameter list - straight into "device has no parameters".
    """
    stale = time.time() - (discovery.PARAMETER_REDISCOVERY_INTERVAL_SECONDS + 60)
    api, _calls = _discovery_api([{"Parameters": []}], fetched_at=stale)

    api.get_parameters()

    assert (0, 1) in api.modules["1234"], "a working module was deleted"
    assert set(api.modules["1234"][(0, 1)]["parameters"]) == {"Known"}


def _portal_error(http_status=None):
    error = exceptions.WemPortalError("Server returned status code: 9")
    if http_status is not None:
        error.__cause__ = real_requests.exceptions.HTTPError(
            response=FakeResponse({}, status_code=http_status)
        )
    return error


@pytest.mark.parametrize("http_status", [500, None], ids=["server error", "timeout"])
def test_a_re_read_the_portal_fails_keeps_the_cycle_and_the_list(http_status):
    """Only 400 and 403 were handled; anything else raised out of get_data,
    before a single value was read. Nothing booked the attempt, so the next
    cycle asked again and failed again - no readings at all for as long as
    the portal kept failing an optional refresh of a list that still works."""
    stale = time.time() - (discovery.PARAMETER_REDISCOVERY_INTERVAL_SECONDS + 60)
    api, calls = _discovery_api(
        [_portal_error(http_status), _portal_error(http_status)], fetched_at=stale
    )

    api.get_parameters()
    api.get_parameters()

    assert set(api.modules["1234"][(0, 1)]["parameters"]) == {"Known"}
    assert len(calls) == 1, "the failed re-read was asked again the next cycle"


@pytest.mark.parametrize(
    "known",
    [{}, {"description_refused": True}],
    ids=["described as empty", "refused before"],
)
def test_a_re_read_of_an_empty_list_the_portal_fails_keeps_the_cycle(known):
    """An empty list is a known answer too, and the check read it as a
    missing one: the failed refresh of a module that has nothing to poll
    raised out of get_data every cycle, exactly like the case fixed above."""
    stale = time.time() - (discovery.PARAMETER_REDISCOVERY_INTERVAL_SECONDS + 60)
    api, calls = _discovery_api(
        [_portal_error(500), _portal_error(500)], fetched_at=stale
    )
    module = api.modules["1234"][(0, 1)]
    module["parameters"] = {}
    module.update(known)

    api.get_parameters()
    api.get_parameters()

    assert module["parameters"] == {}
    assert module.get("description_refused", False) == bool(known), (
        "a timeout rewrote what the portal had said about the module"
    )
    assert len(calls) == 1, "the failed re-read was asked again the next cycle"


def test_a_re_read_the_real_transport_fails_keeps_the_cycle(monkeypatch):
    """Through the transport itself, not a stub: a failed request may drop
    the login on the way, and the discovery must not read that as the
    session being gone - a 500 is about the request. Dropped here by hand
    as well, so the test holds whichever transport decides that."""
    monkeypatch.setattr(wemportalapi.time, "sleep", lambda _s: None)
    stale = time.time() - (discovery.PARAMETER_REDISCOVERY_INTERVAL_SECONDS + 60)
    api, _calls = _discovery_api([], fetched_at=stale)
    del api.make_api_call  # the real one

    class _Failing:
        def post(self, *_args, **_kwargs):
            api.valid_login = False
            return FakeResponse({"Status": 9}, status_code=500)

    api.session = _Failing()

    api.get_parameters()

    assert set(api.modules["1234"][(0, 1)]["parameters"]) == {"Known"}


def test_a_session_that_ran_out_stops_the_re_read_at_the_first_module():
    """A 401 comes back from discovery as a plain portal error - it does not
    log in again - and was booked as that one module's failure, so every
    further stale module was asked on the same dead session."""
    stale = time.time() - (discovery.PARAMETER_REDISCOVERY_INTERVAL_SECONDS + 60)
    api, calls = _discovery_api([], fetched_at=stale)
    api.modules["1234"][(1, 1)] = dict(api.modules["1234"][(0, 1)], Index=1)
    api.valid_login = True

    def session_gone(url, **_kwargs):
        calls.append(url)
        api.valid_login = False
        raise _portal_error(401)

    api.make_api_call = session_gone

    with pytest.raises(exceptions.WemPortalError):
        api.get_parameters()
    assert len(calls) == 1, "discovery went on asking on a dead session"


def test_a_session_redirected_to_the_login_stops_the_re_read(monkeypatch):
    """The other face of a dead session: a 200 that landed on the login page.
    Through the real transport, which is what turns that redirect into the
    plain portal error discovery sees - with the expiry as its cause."""
    monkeypatch.setattr(wemportalapi.time, "sleep", lambda _s: None)
    stale = time.time() - (discovery.PARAMETER_REDISCOVERY_INTERVAL_SECONDS + 60)
    api, _calls = _discovery_api([], fetched_at=stale)
    api.modules["1234"][(1, 1)] = dict(api.modules["1234"][(0, 1)], Index=1)
    del api.make_api_call  # the real one
    posts = []

    class _RedirectedToLogin:
        def post(self, *_args, **_kwargs):
            posts.append(1)
            return FakeResponse(url="https://www.wemportal.com/Account/Login")

    api.session = _RedirectedToLogin()

    with pytest.raises(exceptions.WemPortalError):
        api.get_parameters()
    assert len(posts) == 1, "discovery went on asking on a dead session"


@pytest.mark.parametrize(
    "error",
    [
        exceptions.ForbiddenError("in the 403 cooldown"),
        exceptions.AuthError("session gone"),
    ],
    ids=["cooldown", "auth"],
)
def test_a_re_read_refused_for_the_account_still_stops_the_cycle(error):
    """Those say something about the account, not about one module."""
    stale = time.time() - (discovery.PARAMETER_REDISCOVERY_INTERVAL_SECONDS + 60)
    api, _calls = _discovery_api([error], fetched_at=stale)

    with pytest.raises(type(error)):
        api.get_parameters()


def test_a_missing_list_the_portal_fails_still_fails_the_cycle():
    """Without it there is nothing to read at all."""
    api, _calls = _discovery_api([_portal_error(500)])
    del api.modules["1234"][(0, 1)]["parameters"]

    with pytest.raises(exceptions.WemPortalError):
        api.get_parameters()


@pytest.mark.parametrize("failure", [500, "timeout"])
def test_a_new_module_the_portal_fails_does_not_stop_the_described_ones(
    monkeypatch, failure
):
    """A module without a list yet - a fresh install, or one Device/Read just
    added - whose description fails raised out of discovery before the device
    loop, so no device was read at all: every entity of the account went
    unavailable for as long as the portal failed that one module. With a
    described module to read, it is skipped this cycle and asked again on
    the next; with none, the cycle still fails (the test above)."""
    monkeypatch.setattr(wemportalapi.time, "sleep", lambda _s: None)
    error = (
        _portal_error(500)
        if failure == 500
        else exceptions.WemPortalError("Could not reach the WEM Portal: timeout")
    )
    api, _calls = _discovery_api([error])
    api.modules["1234"][(1, 1)] = {"Index": 1, "Type": 1, "Name": "New module"}
    api.modules["1234"][(0, 1)]["parameters_fetched_at"] = time.time()

    api.get_parameters()

    assert "parameters" not in api.modules["1234"][(1, 1)], (
        "the failure was booked as an empty description"
    )


def test_a_failed_re_read_is_not_retried_on_the_very_next_cycle():
    stale = time.time() - (discovery.PARAMETER_REDISCOVERY_INTERVAL_SECONDS + 60)
    api, calls = _discovery_api(
        [{"Parameters": []}, {"Parameters": []}], fetched_at=stale
    )

    api.get_parameters()
    after_first = len(calls)
    api.get_parameters()

    assert after_first == 1
    assert len(calls) == 1, "a refused module was asked again immediately"


def test_a_module_described_as_empty_is_kept_and_not_asked_again():
    """Deleting it achieved nothing: Device/Read brings the module back on
    the next start, it is asked again, described as empty again and dropped
    again - one wasted request and one warning per session, for ever, about a
    module that is merely empty. Kept with an empty list and a timestamp, it
    falls under the normal interval like everything else."""
    api, calls = _discovery_api([{"Parameters": []}, {"Parameters": []}])
    del api.modules["1234"][(0, 1)]["parameters"]

    api.get_parameters()

    assert (0, 1) in api.modules["1234"], "an empty module was deleted"
    assert api.modules["1234"][(0, 1)]["parameters"] == {}
    assert len(calls) == 1

    api.get_parameters()
    assert len(calls) == 1, "the empty module was asked again on the next cycle"


def test_an_unreadable_description_is_not_asked_again_every_cycle():
    """An answer without the expected shape has to be BOOKED, like every other
    unusable one.

    Skipping it with only a log line left the module without a timestamp, so
    the age check never held it back: a portal answering nonsense - an HTML
    error page, a truncated payload - was asked again on every single cycle,
    without limit. The retry budget the 400 and the empty description already
    fall under simply never covered this branch.
    """
    api, calls = _discovery_api([{"NotParameters": []}, {"NotParameters": []}])
    del api.modules["1234"][(0, 1)]["parameters"]

    api.get_parameters()

    assert len(calls) == 1
    assert api.modules["1234"][(0, 1)]["parameters_fetched_at"] > 0, (
        "the attempt was not recorded, so nothing can bound the next one"
    )

    api.get_parameters()
    assert len(calls) == 1, "an unreadable module was asked again immediately"


def test_an_unreadable_description_keeps_the_parameters_it_had():
    """Same rule as a failed re-read: one bad answer must not empty a working
    list. The retry is the shorter one, because this module DID work."""
    stale = time.time() - (discovery.PARAMETER_REDISCOVERY_INTERVAL_SECONDS + 60)
    api, calls = _discovery_api([{"NotParameters": []}], fetched_at=stale)

    api.get_parameters()

    assert set(api.modules["1234"][(0, 1)]["parameters"]) == {"Known"}
    assert len(calls) == 1


def _rejected_description():
    """A 400 from EventType/Read, as the portal delivers it."""
    rejected = exceptions.WemPortalError("bad request")
    response = FakeResponse({}, status_code=400)
    rejected.__cause__ = real_requests.exceptions.HTTPError(response=response)
    return rejected


def test_a_module_the_portal_rejects_is_kept_and_asked_again():
    """Upstream #126: a heating circuit whose first description answered 400
    was deleted from the cache, and only get_devices() could bring it back -
    which runs once per session. Whether an installation showed one circuit
    or two therefore came down to what the portal answered in the second the
    integration started."""
    api, _calls = _discovery_api([_rejected_description()])
    del api.modules["1234"][(0, 1)]["parameters"]

    api.get_parameters()

    assert (0, 1) in api.modules["1234"], "the module was thrown away"
    assert api.modules["1234"][(0, 1)]["parameters"] == {}


def test_a_rejected_module_is_not_asked_again_on_the_next_cycle():
    """Kept, not re-asked: it carries a timestamp like everything else, so
    the daily interval applies. Retrying at once would spend two requests a
    cycle on a module the portal has just refused."""
    api, calls = _discovery_api([_rejected_description()])
    del api.modules["1234"][(0, 1)]["parameters"]

    api.get_parameters()
    api.get_parameters()

    assert len(calls) == 1, "the rejected module was asked again immediately"


def test_a_device_whose_every_module_was_rejected_is_not_a_failed_cycle():
    """The trap in keeping them, and the reason this needed a second change.

    A rejected module used to be deleted, so an installation whose every
    module the portal refuses ended up with an empty module dict - "nothing
    to poll", a quiet success. Keeping them instead lands in the "modules but
    no parameters" branch, which reports a FAILED refresh. With one device
    that fails the whole cycle, every cycle, for ever: backoff, recovery,
    eventually a re-authentication prompt. That would have been a worse bug
    than the one being fixed.
    """
    api, _calls = _discovery_api([_rejected_description()])
    del api.modules["1234"][(0, 1)]["parameters"]
    api.get_parameters()

    reads = []
    api.make_api_call = lambda url, **_kwargs: reads.append(url) or FakeResponse({})

    assert api._fetch_parameter_values("1234") is NoRead.NOTHING_TO_READ, (
        "a device with nothing to poll was reported as a failed refresh"
    )
    assert reads == [], "a module with no known parameters was read anyway"


def test_a_module_still_awaiting_its_description_does_fail_the_cycle():
    """The other side of that line: a module that has never been described -
    as opposed to described as empty - means discovery has not run yet, and
    reporting the cycle as successful would present nothing as everything."""
    api, _calls = _discovery_api([{"Parameters": []}])
    del api.modules["1234"][(0, 1)]["parameters"]

    assert isinstance(api._fetch_parameter_values("1234"), str)


def test_get_devices_carries_the_parameter_timestamp_too():
    """It travels with the list it belongs to.

    Left behind, every session starts with the cache looking expired and
    re-reads every module on its first cycle - which is the portal load the
    interval exists to avoid, arriving on every restart instead.
    """
    fetched_at = time.time() - 60
    cached = {
        "1234": {
            (0, 1): {
                "Index": 0,
                "Type": 1,
                "Name": "Heat pump",
                "parameters": {"P1": {"ParameterID": "P1"}},
                "parameters_fetched_at": fetched_at,
            },
        }
    }
    api = _api(cached_modules=cached)
    api.make_api_call = lambda *_args, **_kwargs: FakeResponse(
        {
            "Devices": [
                {
                    "ID": 1234,
                    "ConnectionStatus": 0,
                    "Modules": [{"Index": 0, "Type": 1, "Name": "Heat pump"}],
                }
            ]
        }
    )

    api.get_devices()

    assert api.modules["1234"][(0, 1)]["parameters_fetched_at"] == fetched_at


def _cycle_api(fetched_at):
    """An api whose one module has a parameter list of the given age."""
    api = _api()
    api.data = {"1234": {"ConnectionStatus": 0}}
    api.modules = {
        "1234": {
            (0, 1): {
                "Index": 0,
                "Type": 1,
                "Name": "Heat pump",
                "parameters": {"Known": {"ParameterID": "Known"}},
                "parameters_fetched_at": fetched_at,
            }
        }
    }
    api._devices_fetched_this_session = True
    api.valid_login = True
    read = []
    # Takes the device filter like the real one: what is under test here is
    # WHETHER the discovery runs, not which devices it covers.
    api.get_parameters = lambda *_args: read.append("read")
    # The reads themselves stubbed, not get_data: the discovery runs inside
    # it now, where the API is actually read.
    api._fetch_device_status = lambda _device_id: True
    api._fetch_parameter_values = lambda _device_id: None
    api._fetch_circuit_times = lambda _device_id: None
    api.get_statistics = lambda *_args, **_kwargs: None
    return api, read


def test_stale_definitions_wait_for_the_second_cycle():
    """The first refresh runs inside Home Assistant's setup, and this
    discovery sleeps five seconds per module - a re-read there turns every
    restart with an expired cache into a slow startup, which Home Assistant
    then complains about. Nothing is lost by waiting for a follow-up or the
    next cycle for something that is already a day old."""
    api, read = _cycle_api(
        time.time() - (discovery.PARAMETER_REDISCOVERY_INTERVAL_SECONDS + 60)
    )

    api.fetch_data()

    assert read == [], "the daily re-read ran during the first refresh"


def test_stale_definitions_are_read_on_a_later_cycle():
    api, read = _cycle_api(
        time.time() - (discovery.PARAMETER_REDISCOVERY_INTERVAL_SECONDS + 60)
    )

    api.fetch_data()
    api.fetch_data()

    assert read == ["read"], "the daily re-read never happened"


def test_missing_definitions_are_read_at_once():
    """A module with no list at all is a different urgency: without it there
    is nothing to read and nothing to show, so it cannot wait a cycle."""
    api, read = _cycle_api(0)
    del api.modules["1234"][(0, 1)]["parameters"]

    api.fetch_data()

    assert read == ["read"]


# --- a weekly programme has to be readable, not just present -----------


DAYS = ["MO", "DI", "MI", "DO", "FR", "SA", "SO"]


def _row(raw, **extra):
    """One coordinator row carrying a programme, as the mapper builds it.

    The schedule helpers take the ROW, not the raw value: the device's own
    view of the same programme arrives beside it, and it is the better of the
    two sources.
    """
    return Reading(
        value=raw,
        unit=None,
        friendly_name="Programme",
        parameter_id="Programm",
        platform="sensor",
        **extra,
    )


def _week_payload():
    """The shape a real installation sends, transfer id replaced.

    Written in the portal's own order - every window first, then the letters,
    then the transfer fields - because that order is what the first version
    of the parser tripped over.
    """
    payload = {}
    for day in DAYS:
        payload[f"{day}-1"] = "00:00-24:00"
        payload[f"{day}-2"] = "00:00-00:00"
        payload[f"{day}-3"] = "00:00-00:00"
    for day in DAYS:
        payload[day] = "HLL"
    payload.update(
        {
            "zone": "1",
            "type": "Functionlist",
            "TransferId": "00000000",
            "mode": "cycletime",
            "cmd": "load",
            "status": "ok",
        }
    )
    return json.dumps(payload)


def _sensor_from_row(key, row):
    """One sensor entity built from one coordinator row, without Home
    Assistant. The row IS the object the coordinator holds, so whatever the
    entity reads back out of it, it reads the way production does."""
    from custom_components.wemportal.sensor import WemPortalSensor

    coordinator = types.SimpleNamespace(
        data={"1234": {key: row}},
        api=types.SimpleNamespace(api_version="2.0", modules={}),
        last_update_success=True,
        num_failed=0,
        async_add_listener=lambda *_args, **_kwargs: None,
    )
    return WemPortalSensor(
        coordinator,
        types.SimpleNamespace(entry_id="e1", data={"username": "user@example.org"}),
        "1234",
        key,
        row,
    )


def _schedule_sensor(raw):
    """A sensor built from one programme reading."""
    return _sensor_from_row(
        "Programm",
        Reading(
            value=raw,
            unit=None,
            friendly_name="Heating programme",
            parameter_id="Programm",
            module_index=0,
            module_type=1,
        ),
    )


# --- a word the portal knows and this integration does not --------------


def _numeric_sensor(value):
    """A sensor that must hold a number - it carries a unit."""
    return _sensor_from_row(
        "Pump",
        Reading(
            value=value,
            unit="%",
            friendly_name="Pump speed",
            parameter_id="Drehzahl",
            module_index=0,
            module_type=1,
        ),
    )


def test_a_word_that_is_not_a_number_shows_as_unknown():
    """Upstream #146: a pump speed reading "Stop" on a portal that writes
    "Aus" everywhere else. Not a fault - a state we do not know."""
    assert _numeric_sensor("Stop").native_value is None


def test_a_word_after_a_number_on_a_sensor_without_a_unit_is_unknown():
    """A row whose unit is empty read a number first, and the empty unit
    made Home Assistant treat the sensor as a measurement. The word that
    came later was checked against the unit alone, passed as text, and Home
    Assistant refused the state on every cycle while the old number stood."""
    row = Reading(
        value=30.0,
        unit="",
        friendly_name="Push",
        parameter_id="Push",
        module_index=0,
        module_type=1,
    )
    sensor = _sensor_from_row("Push", row)
    sensor.entity_id = "sensor.push"
    sensor.async_write_ha_state = lambda: None

    row.value = "Stop"
    sensor._handle_coordinator_update()

    assert sensor.native_value is None
    assert sensor.state is None


def test_an_unreadable_word_is_reported_once_not_every_cycle(caplog):
    """It arrives on every cycle for as long as the condition lasts, and a
    warning each time buries everything else in the log."""
    import logging

    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            _numeric_sensor("Stop")

    hits = [record for record in caplog.records if "as a number" in record.getMessage()]
    assert len(hits) == 1, f"reported {len(hits)} times"
    assert "Stop" in hits[0].getMessage(), "the unknown word was not named"


def test_a_different_unreadable_word_is_reported_on_its_own(caplog):
    """Silencing the sensor rather than the word would hide the second state
    this installation turns out to have."""
    import logging

    with caplog.at_level(logging.WARNING):
        _numeric_sensor("Stop")
        _numeric_sensor("Blockiert")

    hits = [record for record in caplog.records if "as a number" in record.getMessage()]
    assert len(hits) == 2


def test_a_word_this_integration_does_know_is_not_reported(caplog):
    import logging

    with caplog.at_level(logging.WARNING):
        entity = _numeric_sensor(0.0)

    assert entity.native_value == 0.0
    assert "as a number" not in caplog.text


def test_a_weekly_programme_is_grouped_by_day():
    from custom_components.wemportal.sensor import _readable_schedule

    raw = (
        '{"MO-1":"15:00-18:00","MO-2":"00:00-00:00","MO-3":"00:00-00:00",'
        '"DI-1":"06:00-07:00","DI-2":"17:00-19:00","DI-3":"00:00-00:00"}'
    )

    assert _readable_schedule(_row(raw)) == {
        "MO": ["15:00-18:00"],
        "DI": ["06:00-07:00", "17:00-19:00"],
    }


def test_the_transfer_fields_do_not_become_weekdays():
    """The defect the first version shipped with.

    Grouping on key.split("-")[0] put three unrelated kinds of key in one
    basket: the per-window letters were rendered as a period of Monday, and
    zone, type, mode, cmd, status and the transfer id each became a day of
    the week of their own.
    """
    from custom_components.wemportal.sensor import _readable_schedule

    schedule = _readable_schedule(_row(_week_payload()))

    assert list(schedule) == DAYS
    assert schedule["MO"] == ["00:00-24:00 (H)"]


def test_a_letter_belongs_to_the_window_it_numbers():
    """By slot number, not by position among the windows that survived.

    Reading them off the filtered list would hand the second slot's letter
    to a day whose FIRST slot is the unused one - a plausible-looking value
    that is simply the wrong one.
    """
    from custom_components.wemportal.sensor import _readable_schedule

    raw = '{"MO-1":"00:00-00:00","MO-2":"17:00-19:00","MO-3":"00:00-00:00","MO":"LHL"}'

    assert _readable_schedule(_row(raw)) == {"MO": ["17:00-19:00 (H)"]}


def test_a_letter_that_is_not_there_is_not_invented():
    """A payload whose letters do not line up must not borrow one."""
    from custom_components.wemportal.sensor import _readable_schedule

    raw = '{"MO-1":"06:00-07:00","MO-2":"17:00-19:00","MO":"H"}'

    assert _readable_schedule(_row(raw)) == {"MO": ["06:00-07:00 (H)", "17:00-19:00"]}


def test_the_summary_collapses_days_that_are_the_same():
    from custom_components.wemportal.sensor import _schedule_summary

    assert _schedule_summary(_row(_week_payload())) == "MO-SO 00:00-24:00 (H)"


def test_the_summary_keeps_days_that_differ_apart():
    from custom_components.wemportal.sensor import _schedule_summary

    raw = '{"MO-1":"06:00-07:00","DI-1":"08:00-09:00","MI-1":"08:00-09:00"}'

    assert _schedule_summary(_row(raw)) == "MO 06:00-07:00; DI-MI 08:00-09:00"


def test_the_state_is_the_week_and_not_the_word():
    """The whole point: "Programmed" said only that the parameter exists."""
    assert _schedule_sensor(_week_payload()).native_value == "MO-SO 00:00-24:00 (H)"


# --- the device's own view of a programme, which is the complete one -----
#
# Measured on a live installation. CircuitTimes carries a list of stretches
# per day: MinutesSinceMidnight is the END of a stretch, Value its level, and
# PossibleValues names the levels in the portal's own words. The heating
# programme came back as 360/610/810/1440 carrying 3/2/1/3 - exactly the four
# cycles the portal lists, including the reduced stretch from ten past ten
# until half one, which has NO window in the JSON at all.


HEATING_LEVELS = [
    {"Value": 1, "Text": "Absenk"},
    {"Value": 2, "Text": "Normal"},
    {"Value": 3, "Text": "Komfort"},
]


def _measured_monday():
    """The heating programme of a real installation: Monday split four ways,
    the rest of the week comfort throughout."""
    payload = {}
    windows = {"MO": ["00:00-06:00", "06:00-10:10", "13:30-24:00"]}
    for day in DAYS:
        for slot in (1, 2, 3):
            payload[f"{day}-{slot}"] = (
                windows.get(day, ["00:00-24:00"])[slot - 1]
                if slot <= len(windows.get(day, ["00:00-24:00"]))
                else "00:00-00:00"
            )
    for day in DAYS:
        payload[day] = "HLH" if day == "MO" else "HLL"
    payload.update({"zone": "1", "type": "Functionlist", "mode": "cycletime"})

    circuit_times = [
        {
            "Day": 1,
            "BlockNumber": 1,
            "CircuitTimes": [
                {"MinutesSinceMidnight": 360, "Value": 3},
                {"MinutesSinceMidnight": 610, "Value": 2},
                {"MinutesSinceMidnight": 810, "Value": 1},
                {"MinutesSinceMidnight": 1440, "Value": 3},
            ],
        }
    ]
    for number in (2, 3, 4, 5, 6, 0):
        circuit_times.append(
            {
                "Day": number,
                "BlockNumber": 2,
                "CircuitTimes": [{"MinutesSinceMidnight": 1440, "Value": 3}],
            }
        )
    return _row(
        json.dumps(payload),
        circuit_times_day=circuit_times,
        possible_values=HEATING_LEVELS,
    )


def test_the_reduced_stretch_the_json_does_not_carry_is_shown():
    """The whole reason this source is preferred: between the second and the
    third window the programme is reduced for three hours, and the JSON says
    nothing at all about them."""
    from custom_components.wemportal.sensor import _readable_schedule

    assert _readable_schedule(_measured_monday())["MO"] == [
        "00:00-06:00 Komfort",
        "06:00-10:10 Normal",
        "10:10-13:30 Absenk",
        "13:30-24:00 Komfort",
    ]


def test_the_levels_are_named_in_the_portals_own_words():
    """PossibleValues ships with the programme, so the names are the portal's
    rather than a table in this repository guessing at letters."""
    from custom_components.wemportal.sensor import _readable_schedule

    row = _measured_monday()
    row.possible_values = [{"Value": 3, "Text": "Fest"}]

    assert _readable_schedule(row)["DI"] == ["00:00-24:00 Fest"]


def test_a_level_the_portal_did_not_name_keeps_its_times():
    """A stretch is worth showing even when its level has no word."""
    from custom_components.wemportal.sensor import _readable_schedule

    row = _measured_monday()
    row.possible_values = []

    assert _readable_schedule(row)["DI"] == ["00:00-24:00"]


def test_a_level_the_portal_named_null_keeps_its_times_too():
    """`"Text": null` became the word None, which then passed as a name:
    "00:00-24:00 None" where an absent name shows the bare times."""
    from custom_components.wemportal.sensor import _readable_schedule

    row = _measured_monday()
    row.possible_values = [{"Value": 3, "Text": None}]

    assert _readable_schedule(row)["DI"] == ["00:00-24:00"]


def test_the_days_are_labelled_the_way_the_portal_labels_them():
    """1..6 is Monday to Saturday and 0 is Sunday, and the names come from
    the JSON rather than from a weekday table in here - which is what keeps
    this working whatever language the portal speaks."""
    from custom_components.wemportal.sensor import _readable_schedule

    assert list(_readable_schedule(_measured_monday())) == DAYS


def test_the_state_carries_the_whole_week():
    from custom_components.wemportal.sensor import _schedule_summary

    assert _schedule_summary(_measured_monday()) == (
        "MO 00:00-06:00 Komfort, 06:00-10:10 Normal, "
        "10:10-13:30 Absenk, 13:30-24:00 Komfort; "
        "DI-SO 00:00-24:00 Komfort"
    )


def test_without_the_device_view_the_json_still_answers():
    """The hour after a restart, before the schedule fetch has run. Less
    detail - no reduced stretches, bare letters - but a reading."""
    from custom_components.wemportal.sensor import _readable_schedule

    row = _measured_monday()
    row.circuit_times_day = None

    assert _readable_schedule(row)["MO"] == [
        "00:00-06:00 (H)",
        "06:00-10:10 (L)",
        "13:30-24:00 (H)",
    ]


def test_the_readable_week_needs_the_value_to_name_its_days():
    """Why the freshness guard, not the sensor, is where this is solved.

    The device's own view carries stretches per day NUMBER; which name each
    number has is read from the window keys of the JSON payload, so that the
    weekday names stay the portal's own and no language-specific table lives
    here. Without the value there are therefore no day names and no week to
    show - keeping the value is the only fix, and mapper._clear_unanswered is
    where that is done.
    """
    row = _measured_monday()
    row.value = None

    assert _sensor_from_row("Programm", row).native_value is None


def test_a_week_that_does_not_line_up_falls_back_instead_of_mislabelling():
    """Filing a day's programme under the wrong heading is worse than showing
    the poorer view, so anything but a full seven days hands over."""
    from custom_components.wemportal.sensor import _readable_schedule

    row = _measured_monday()
    row.value = '{"MO-1":"00:00-24:00","MO":"H"}'

    assert _readable_schedule(row) == {"MO": ["00:00-24:00 (H)"]}


def test_a_week_too_long_for_a_state_falls_back_to_the_word():
    """Home Assistant refuses a state over 255 characters, and a refused
    state is no reading at all. Seven days that all differ, three windows
    each, get there."""
    from homeassistant.const import MAX_LENGTH_STATE_STATE

    from custom_components.wemportal.sensor import _schedule_summary

    payload = {}
    for index, day in enumerate(DAYS):
        for slot in (1, 2, 3):
            hour = index * 3 + slot
            payload[f"{day}-{slot}"] = f"{hour:02d}:00-{hour:02d}:30"
    raw = json.dumps(payload)

    # Asserted, not assumed: if the summary ever gets shorter than the limit
    # this test would quietly stop exercising the fallback at all.
    assert len(_schedule_summary(_row(raw))) > MAX_LENGTH_STATE_STATE

    assert _schedule_sensor(raw).native_value == "Programmed"


def test_an_unused_slot_is_left_out():
    """Three fixed slots a day, mostly empty - keeping them would bury the
    two or three periods that are actually set."""
    from custom_components.wemportal.sensor import _readable_schedule

    assert (
        _readable_schedule(_row('{"MO-1":"00:00-00:00","MO-2":"00:00-00:00"}')) is None
    )


@pytest.mark.parametrize("raw", ["not json", "[1,2]", '"text"', "{}", ""])
def test_something_that_is_not_a_programme_adds_no_attribute(raw):
    """Attributes are decoration: getting one wrong must never cost the
    reading itself."""
    from custom_components.wemportal.sensor import _readable_schedule

    assert _readable_schedule(_row(raw)) is None


def test_a_refused_write_says_what_the_portal_answered():
    """Home Assistant shows a failed service call as str(exception) and
    nothing else. "Error changing parameter X value" therefore discarded the
    portal's own words at exactly the moment somebody wanted them - a
    rejected holiday date read precisely that, while "Status -1: Unbekannter
    Fehler" sat one exception deeper.
    """
    api = _api_after_a_poll()
    api.session = object()

    def refuse(*_args, **_kwargs):
        raise exceptions.WemPortalError(
            "Server returned status code: -1 and message: Unbekannter Fehler"
        )

    api.make_api_call = refuse

    with pytest.raises(exceptions.ParameterChangeError) as excinfo:
        api.change_value("1234", "U_Beginn", 1, 2, 1785801600.0)

    message = str(excinfo.value)
    assert "U_Beginn" in message
    assert "Unbekannter Fehler" in message, (
        "the portal's own answer was dropped from the error the user sees"
    )


def _write_recorder(api):
    """Capture the payloads a write puts on the wire."""
    sent = []

    def make_api_call(url, data=None, **_kwargs):
        sent.append(data)
        return FakeResponse({"Status": 0, "JobID": 1})

    api.session = object()
    api.make_api_call = make_api_call
    return sent


def test_companion_parameters_travel_in_the_same_request():
    """A holiday is a range, and the portal refuses one half of it.

    Written one date at a time, each write comes back Status -1 with no
    JobID, while an ordinary setpoint on the same account and the same
    endpoint is accepted. The portal's payload is a list of parameters per
    module, so the pair fits in one request - which is what the app is
    assumed to send.
    """
    api = _api_after_a_poll()
    sent = _write_recorder(api)

    api.change_value(
        "1234",
        "U_Ende",
        1,
        2,
        1785974400.0,
        together_with={"U_Beginn": 1785715200.0},
    )

    assert len(sent) == 1, "the pair went out as two separate writes"
    module = sent[0]["Modules"][0]
    assert (module["ModuleIndex"], module["ModuleType"]) == (1, 2)
    assert {
        parameter["ParameterID"]: parameter["NumericValue"]
        for parameter in module["Parameters"]
    } == {
        "U_Beginn": 1785715200.0,
        "U_Ende": 1785974400.0,
    }


def test_the_parameter_being_changed_wins_over_a_companion():
    """The companions carry CURRENT values. One of them repeating the
    parameter under change would otherwise write the old value back over the
    new one, and the entity would show a day the portal never took."""
    api = _api_after_a_poll()
    sent = _write_recorder(api)

    api.change_value(
        "1234",
        "U_Ende",
        1,
        2,
        1785974400.0,
        together_with={"U_Ende": 1785801600.0},
    )

    parameters = sent[0]["Modules"][0]["Parameters"]
    assert [parameter["NumericValue"] for parameter in parameters] == [1785974400.0]


def test_a_write_without_companions_is_unchanged():
    """Number, Select and Switch send nothing along, and their payload must
    look exactly as it did."""
    api = _api_after_a_poll()
    sent = _write_recorder(api)

    api.change_value("1234", "P1", 0, 1, 21.0)

    assert sent[0] == {
        "DeviceID": 1234,
        "Modules": [
            {
                "ModuleIndex": 0,
                "ModuleType": 1,
                "Parameters": [{"ParameterID": "P1", "NumericValue": 21.0}],
            }
        ],
    }


def test_a_reload_fetches_statistics_again_because_the_data_did_not_survive():
    """A gate is only worth keeping while the data it guards is still there.

    Every options save is a reload, and a reload builds a new api with no
    readings at all: async_setup_entry passes the module cache and the
    scraper id, never any readings. A gate that outlived that reload
    therefore held back the one fetch that could have refilled the
    statistics sensors - they sat on unknown for up to an hour, with
    nothing in the log to say why.

    What the gate saves is roughly eleven requests per options save
    against a limit of ten thousand per twelve hours. That is not worth
    an hour of missing readings, so the gate is deliberately forgotten
    with the data it belongs to.
    """
    calls = []
    first = _statistics_api(calls)
    first.get_statistics(enabled_devices=["1234"])
    assert len(calls) == 1, "the first cycle did not fetch at all"

    # The reload: same account, new api object, no data carried over.
    after_the_reload = _statistics_api(calls)
    after_the_reload.get_statistics(enabled_devices=["1234"])

    assert len(calls) == 2, (
        "the rebuilt api kept the gate but not the readings it guards"
    )


# --- `both` mode spent the API budget at the WEB interval ---------------
#
# The coordinator ticks at min(web, api), so whichever of the two is shorter
# is served on time. The scrape half has a gate for that; the API half had
# none, so it rode along on every tick. With web=5min and api=30min that is
# 864 instead of 144 API cycles per device and day - against a portal that
# counts 10,000 requests per 12 hours per IP, and after the user explicitly
# asked for the longer interval in the options.


def _api_in_both_mode(web_seconds, api_seconds, clock):
    """An api in `both` mode with the scrape half taken out of the picture."""
    from homeassistant.const import CONF_SCAN_INTERVAL

    from custom_components.wemportal.const import CONF_MODE, CONF_SCAN_INTERVAL_API

    api = _api(
        config={
            CONF_MODE: "both",
            CONF_SCAN_INTERVAL: web_seconds,
            CONF_SCAN_INTERVAL_API: api_seconds,
        }
    )
    api._scrape_is_due = lambda _enabled_devices: False
    reads = []
    api.get_data = lambda _enabled_devices=None: reads.append(clock.now)
    return api, reads


def _tick(api, clock, times, spacing):
    """Drive `times` coordinator cycles on a fixed `spacing` grid."""
    for _ in range(times):
        api._collect_both(None)
        clock.now += spacing


def test_both_mode_does_not_read_the_api_on_every_web_cycle(monkeypatch):
    """Seven ticks of the five-minute web interval, one half-hour API
    interval: the API is read at the start and again half an hour later, not
    seven times."""
    clock = _Clock()
    monkeypatch.setattr(wemportalapi.time, "monotonic", clock)
    api, reads = _api_in_both_mode(300, 1800, clock)
    start = clock.now

    _tick(api, clock, times=7, spacing=300)

    assert reads == [start, start + 1800], (
        f"the API was read on {len(reads)} of 7 web cycles; the user asked "
        "for one read per half hour"
    )


def test_both_mode_reads_the_api_on_every_cycle_when_that_is_the_shorter_one(
    monkeypatch,
):
    """The control case: on the default settings (web 30min, API 5min) the
    coordinator ticks at exactly the API interval, and every tick has to
    read - see TICK_TOLERANCE_SECONDS for the ticks that land a little early.
    """
    clock = _Clock()
    monkeypatch.setattr(wemportalapi.time, "monotonic", clock)
    api, reads = _api_in_both_mode(1800, 300, clock)

    _tick(api, clock, times=7, spacing=300)

    assert len(reads) == 7, (
        f"only {len(reads)} of 7 API cycles ran; the gate is measuring "
        "against a grid that drifts by each cycle's own runtime"
    )


def test_a_failed_api_read_still_counts_against_the_interval(monkeypatch):
    """A cycle that tried and failed spent the requests either way.

    The stamp used to be skipped on failure and the coordinator's own backoff
    named as what paces the retry - but that backoff needs THREE failures in a
    row and any success in between sets it back to zero. A portal answering
    every other cycle with an error therefore left the gate open on every one
    of them, and the api half went back to being read at the WEB interval,
    which is the traffic this gate exists to stop. Same rule the schedule
    fetch and the statistics stamp already follow: the attempt is what costs.
    """
    from custom_components.wemportal.exceptions import WemPortalError

    clock = _Clock()
    monkeypatch.setattr(wemportalapi.time, "monotonic", clock)
    api, attempts = _api_in_both_mode(300, 1800, clock)
    start = clock.now

    def _fail(_enabled_devices=None):
        attempts.append(clock.now)
        raise WemPortalError("the portal answered with nothing usable")

    api.get_data = _fail
    for _ in range(7):
        with contextlib.suppress(WemPortalError):
            api._collect_both(None)
        clock.now += 300

    assert attempts == [start, start + 1800], (
        f"the api was tried on {len(attempts)} of 7 web cycles; a failed "
        "read reopened the gate the user's interval had closed"
    )


def test_a_non_list_portal_answer_is_surfaced_not_read_as_an_empty_list():
    """A list field answered with a truthy non-list is malformed, not empty.

    portal_list normalised every non-list to [] to satisfy its list return
    type. That turned a fault field typed wrong (`Errors: "E12"`, or an error
    OBJECT) into [], and _fetch_device_status then published "Has Errors: No" -
    the one direction a fault sensor must never fail in - while the statistics
    boundary read a malformed group container as a legitimate empty one. The
    documented empties (absent key, explicit null) stay empty; any other
    non-list is raised so the boundary handler discards the read rather than
    the row quietly claiming nothing is wrong.
    """
    from custom_components.wemportal.exceptions import ServerError
    from custom_components.wemportal.utils import portal_list

    assert portal_list({}, "Errors") == []
    assert portal_list({"Errors": None}, "Errors") == []
    assert portal_list({"Errors": []}, "Errors") == []
    assert portal_list({"Errors": ["E12"]}, "Errors") == ["E12"]

    with pytest.raises(ServerError):
        portal_list({"Errors": "E12"}, "Errors")
    with pytest.raises(ServerError):
        portal_list({"Errors": {"code": "E12"}}, "Errors")


def _offline_installation_error():
    """The portal's own "the installation is offline right now" answer.

    Not a failure of this integration and not of the portal: a heat pump that
    is off the net answers exactly like this, and the portal says so cleanly.
    """
    error = exceptions.WemPortalError("Anlage ist gerade offline")
    error.server_status = statistics.WEM_INSTALLATION_OFFLINE_STATUS
    return error


def test_an_installation_the_portal_reports_as_offline_is_not_an_error(caplog):
    """It was logged once per device per cycle, at warning level, so a heat
    pump that is simply off the net filled the error log all day - ten times
    in two hours on a real installation. The portal answering "offline" is
    the system working, not failing."""
    import logging

    api = _statistics_api_with_groups([1], lambda _group: None)

    def offline(_device_id):
        raise _offline_installation_error()

    api._fetch_device_statistics = offline

    with caplog.at_level(logging.DEBUG):
        api.get_statistics(enabled_devices=["1234"])

    # >= INFO, not >= WARNING: after the rework a real outage is announced at
    # info, so a check for warnings alone passes whether or not "offline" is
    # told apart from a fault. The mutation run caught exactly that.
    assert not [
        record for record in caplog.records if record.levelno >= logging.INFO
    ], "an offline installation was reported as a failure"
    assert [record for record in caplog.records if "offline" in record.getMessage()], (
        "it must still be visible in debug - silence is not the goal"
    )


def test_the_same_statistics_outage_is_only_announced_once(caplog):
    """A read timeout repeats every cycle for as long as the portal is slow.
    Announcing it each time is what buries the log; the rule is once when it
    starts and once when it ends."""
    import logging

    api = _statistics_api_with_groups([1], lambda _group: None)

    def times_out(_device_id):
        raise exceptions.WemPortalError("Read timed out")

    api._fetch_device_statistics = times_out

    announced = []
    for _cycle in range(3):
        caplog.clear()
        api.last_statistics_fetch = None
        with caplog.at_level(logging.DEBUG):
            api.get_statistics(enabled_devices=["1234"])
        announced.append(
            [record for record in caplog.records if record.levelno >= logging.INFO]
        )

    assert len(announced[0]) == 1, "the first outage must be announced"
    assert not announced[1] and not announced[2], (
        f"the same outage was announced again: {announced[1:]}"
    )


def test_statistics_coming_back_is_said_once(caplog):
    """Without this the user can see when it broke and never when it healed,
    which is the half that tells them whether to act."""
    import logging

    stats = {"Values": [{"Date": "2026-08-06", "Value": 12.0}], "Unit": "kWh"}
    api = _statistics_api_with_groups([1], lambda _group: FakeResponse(stats))

    failing = True

    def sometimes(_device_id):
        if failing:
            raise exceptions.WemPortalError("Read timed out")

    api._fetch_device_statistics = sometimes

    api.get_statistics(enabled_devices=["1234"])
    failing = False

    caplog.clear()
    api.last_statistics_fetch = None
    with caplog.at_level(logging.INFO):
        api.get_statistics(enabled_devices=["1234"])

    back = [
        record
        for record in caplog.records
        if record.levelno >= logging.INFO and "again" in record.getMessage()
    ]
    assert len(back) == 1, f"recovery was not announced exactly once: {back}"


def test_a_parameter_failure_the_cycle_already_reports_is_not_warned_twice(caplog):
    """The reason is returned to the caller, which puts it in the message Home
    Assistant shows when the cycle fails - and Home Assistant's coordinator
    logs that. Warning here as well printed one outage twice."""
    import logging

    api = _api()
    api.data = {"1234": {}}
    api.modules = {"1234": {(0, 1): {"Index": 0, "Type": 1, "parameters": {"P1": {}}}}}

    def refuses(*_args, **_kwargs):
        raise exceptions.WemPortalError("Read timed out")

    api.make_api_call = refuses

    with caplog.at_level(logging.DEBUG):
        reason = api._fetch_parameter_values("1234")

    assert reason and "Read timed out" in str(reason), (
        "the caller must still learn the reason - that is what replaces the warning"
    )
    assert not [
        record
        for record in caplog.records
        if record.levelno >= logging.WARNING
        and "Failed to fetch parameter data" in record.getMessage()
    ], "the same failure was warned about here and reported to the caller"


def test_an_unreadable_device_status_is_announced_once_and_healed_once(caplog):
    """The other half of the same rule, on the other path.

    A portal that keeps timing out was reported once per device per cycle,
    which is what a user actually saw: four log entries for one short outage,
    every day. Once when it starts, once when it ends.
    """
    import logging

    api = _api_with_a_read_status()

    def refuse(*_args, **_kwargs):
        raise exceptions.WemPortalError("Read timed out")

    api.make_api_call = refuse

    announced = []
    for _cycle in range(3):
        caplog.clear()
        with caplog.at_level(logging.DEBUG):
            api._fetch_device_status("1234")
        announced.append(
            [record for record in caplog.records if record.levelno >= logging.INFO]
        )

    assert len(announced[0]) == 1, "the outage must be announced when it starts"
    assert not announced[1] and not announced[2], (
        f"the same outage was announced again: {announced[1:]}"
    )

    api.make_api_call = lambda *_args, **_kwargs: FakeResponse(
        {"ConnectionStatus": 0, "Errors": [], "GroupTypeDescriptions": []}
    )
    caplog.clear()
    with caplog.at_level(logging.INFO):
        api._fetch_device_status("1234")

    healed = [
        record for record in caplog.records if "readable again" in record.getMessage()
    ]
    assert len(healed) == 1, f"the recovery was not announced exactly once: {healed}"


def test_an_expired_expert_value_takes_its_portal_wording_with_it():
    """`portal_value` IS the value, as the dialog spells it.

    Expiry cleared the number and left the text, so a numeric parameter
    showed `unknown` beside the wording it had just stopped vouching for.
    Worse for a special value: "Aus" has no number, the text is the whole
    display, and expiry changed nothing anyone could see. The factory
    default stays - it is a property of the parameter, not a reading.
    """
    from custom_components.wemportal import expert_controller, expert_writer

    controller = expert_controller.ExpertController()
    entity = _expert_entity(_api())
    entity.async_write_ha_state = lambda: None
    entity.apply_read_state(
        expert_writer.ExpertParameterState(
            None, [0.0, 1.0], {}, portal_text="Aus", factory_default="Ein"
        )
    )
    controller.entities = [entity]
    assert entity.extra_state_attributes["portal_value"] == "Aus"

    dead_batch = {entity.entityvalue: None, "b" * 36: None}
    controller.apply_read(dead_batch)
    controller.apply_read(dead_batch)

    attributes = entity.extra_state_attributes or {}
    assert "portal_value" not in attributes, (
        "the wording of a selection no read confirms is still on display"
    )
    assert attributes.get("factory_default") == "Ein", (
        "the factory default is not a reading and must survive expiry"
    )


def test_a_statistics_group_that_keeps_failing_is_announced_once(caplog):
    """The retry for a failed statistics cycle is fifteen minutes, so two
    dead groups meant eight identical warnings an hour - the same flood the
    1.13.2 damping quieted one level up, still coming from the group loop
    beneath it. Once when it starts, once when it reads again."""
    import logging

    stats = {"Values": [{"Date": "2026-08-06", "Value": 12.0}], "Unit": "kWh"}
    broken = {1}

    def some_fail(group_id):
        if group_id in broken:
            raise exceptions.WemPortalError("Read timed out")
        return FakeResponse(stats)

    api = _statistics_api_with_groups([1, 2], some_fail)

    announced = []
    for _cycle in range(2):
        caplog.clear()
        with caplog.at_level(logging.DEBUG):
            api._fetch_device_statistics("1234")
        announced.append(
            [
                record
                for record in caplog.records
                if record.levelno >= logging.INFO and "group 1" in record.getMessage()
            ]
        )

    assert len(announced[0]) == 1, f"the first failure must be said: {announced[0]}"
    assert not announced[1], f"the same group failure was said again: {announced[1]}"

    broken.clear()
    caplog.clear()
    with caplog.at_level(logging.INFO):
        api._fetch_device_statistics("1234")

    healed = [
        record
        for record in caplog.records
        if "group 1" in record.getMessage() and "again" in record.getMessage()
    ]
    assert len(healed) == 1, f"the recovery was not announced exactly once: {healed}"


def test_a_dead_expert_batch_is_announced_once_per_outage(caplog):
    """The sibling of the statistics damping, on the hourly expert poll: a
    web login that stays broken produced the same "all N failed" warning
    every hour, twenty-four times a day. The batch streak already knows
    whether this is the first failed cycle; it just never told the log."""
    import logging

    from custom_components.wemportal import expert_controller

    controller = expert_controller.ExpertController()
    entity = _expert_entity(_api())
    entity.async_write_ha_state = lambda: None
    entity.apply_read_state(_read_state(21.0, [20.0, 21.0, 22.0]))
    controller.entities = [entity]
    dead_batch = {entity.entityvalue: None, "b" * 36: None}

    announced = []
    for _cycle in range(3):
        caplog.clear()
        with caplog.at_level(logging.DEBUG):
            controller.apply_read(dead_batch)
        announced.append(
            [
                record
                for record in caplog.records
                if record.levelno >= logging.INFO
                and "failed batch" in record.getMessage()
            ]
        )

    assert len(announced[0]) == 1, f"the first dead batch must be said: {announced}"
    assert not announced[1] and not announced[2], (
        f"the same outage was announced again: {announced[1:]}"
    )


# --- upstream #146: a word in a cell that otherwise carries a unit --------


def test_a_unitless_number_that_started_as_a_dash_still_gets_a_state_class():
    """The empty unit means "a number without a unit", None means "text".
    A unitless cell that read "--" on the first scrape after a start was
    built as text, and the update took only units other than "" - so the
    numbers that followed had no state class all session: no long-term
    statistics, a timeline instead of a line."""
    from homeassistant.components.sensor import SensorStateClass

    row = Reading(value=None, unit=None, parameter_id="Code", platform="sensor")
    sensor = _sensor_from_row("Code", row)
    sensor.async_write_ha_state = lambda: None

    row.value, row.unit = 1234, ""
    sensor._handle_coordinator_update()

    assert sensor.state_class == SensorStateClass.MEASUREMENT


def test_an_hour_counter_is_shown_without_decimals():
    """Home Assistant derives a precision when the integration suggests none:
    duration counts from milliseconds with no decimals, and the ratio to
    hours, capped at two, put "16846,00 h" on the operating hours - which
    the portal only ever counts in whole hours."""
    counter = _sensor_from_row(
        "Hours", Reading(value=16846, unit="h", parameter_id="Hours", platform="sensor")
    )
    setpoint = _sensor_from_row(
        "Setpoint",
        Reading(value=35.0, unit="°C", parameter_id="Setpoint", platform="sensor"),
    )

    from homeassistant.util.unit_system import METRIC_SYSTEM

    # A temperature's unit is the user's choice, read from the configuration.
    for sensor in (counter, setpoint):
        sensor.hass = types.SimpleNamespace(
            config=types.SimpleNamespace(units=METRIC_SYSTEM)
        )

    assert counter._get_adjusted_display_precision() == 0
    assert setpoint._get_adjusted_display_precision() == 1, (
        "a precision Home Assistant derives well was overridden too"
    )


def _power_row(value, unit):
    return Reading(
        value=value, unit=unit, friendly_name="Heat pump - Power", parameter_id="Power"
    )


def test_a_cell_that_reads_off_keeps_the_unit_its_number_had():
    """ "11,1 kW" one cycle, "Aus" the next. The word becomes 0.0, but the
    scraper cannot read a unit out of a word, so the reading arrives without
    one - and a unit that flips between kW and nothing makes the recorder
    stop the entity's long-term statistics.

    Three layers already hold the unit: the web merge carries the previous
    cycle's over, the entity keeps the last one a number carried, and
    RestoreSensor brings it back after a restart. None of that was pinned at
    the entity, and reading the helpers on their own says the opposite -
    which is how this was reported as open once more.
    """
    row = _power_row(11.1, "kW")
    sensor = _sensor_from_row("Power", row)
    sensor.hass = None
    sensor.async_write_ha_state = lambda: None
    sensor._handle_coordinator_update()
    assert sensor.native_unit_of_measurement == "kW", "the control case"

    row.value, row.unit = 0.0, None
    sensor._handle_coordinator_update()

    assert sensor.native_value == 0.0
    assert sensor.native_unit_of_measurement == "kW", (
        "the unit went with the word, and the recorder will now refuse the "
        "entity's statistics"
    )


async def test_the_unit_survives_a_restart_that_begins_with_the_pump_off(monkeypatch):
    """The same, across a restart: the first cycle after boot reads "Aus",
    and there is no previous cycle in memory. RestoreSensor holds the unit
    the entity last reported; the entity has to ask for it."""
    from homeassistant.components.sensor import SensorExtraStoredData
    from homeassistant.helpers.restore_state import RestoreEntity

    sensor = _sensor_from_row("Power", _power_row(0.0, None))
    sensor.hass = None

    async def last_sensor_data():
        return SensorExtraStoredData(native_value=11.1, native_unit_of_measurement="kW")

    async def no_home_assistant(_self):
        return None

    sensor.async_get_last_sensor_data = last_sensor_data
    monkeypatch.setattr(RestoreEntity, "async_added_to_hass", no_home_assistant)
    await sensor.async_added_to_hass()

    assert sensor.native_unit_of_measurement == "kW", (
        "a restart into the off state left the entity without its unit"
    )


async def test_a_word_after_a_restart_is_checked_against_the_restored_unit(
    monkeypatch,
):
    """The value was checked when the entity was built, and the unit it had
    before the restart came back only afterwards: "Stop" passed as text,
    then stood on a sensor with a unit, and Home Assistant refused the very
    first state."""
    from homeassistant.components.sensor import SensorExtraStoredData
    from homeassistant.helpers.restore_state import RestoreEntity

    sensor = _sensor_from_row("Power", _power_row("Stop", None))
    sensor.hass = None
    sensor.entity_id = "sensor.power"

    async def last_sensor_data():
        return SensorExtraStoredData(native_value=11.1, native_unit_of_measurement="kW")

    async def no_home_assistant(_self):
        return None

    sensor.async_get_last_sensor_data = last_sensor_data
    monkeypatch.setattr(RestoreEntity, "async_added_to_hass", no_home_assistant)
    await sensor.async_added_to_hass()

    assert sensor.native_value is None
    assert sensor.state is None


# --- an announced maintenance window is not a maintenance window -----------
#
# Measured on a live portal on 2026-09-23: the notice for a 17:00-20:00 window
# was on the login page and the main page from 13:05, while the portal served
# everything normally. The login page carries the same notice in the same
# words before and during a window (compare MAINTENANCE_PAGE, captured during
# one), so it cannot tell the two apart. Only the answer to the login can:
# during an announcement it is a logged-in page with the banner on it.

ANNOUNCED_PAGE_LOGGED_IN = """<html><body>
  <div class="offlinecontent">
    Sehr geehrter Kunde, aufgrund von Wartungsarbeiten ist der Server zwischen
    23.09.2026 17:00 Uhr und 23.09.2026 20:00 Uhr nicht erreichbar.
  </div>
  <a id="ctl00_btnLogout" href="#">Abmelden</a>
  <div>expert data</div>
</body></html>"""


def test_an_announcement_on_the_login_page_does_not_stop_the_web_login(monkeypatch):
    """Four hours of scrape failures on a working portal, and a failure count
    of ten that then kept the scrape away for fifty minutes after the real
    window closed."""
    api = _web_login_answering(
        FakeResponse_html(ANNOUNCED_PAGE_LOGGED_IN),
        get_answer=FakeResponse_html(MAINTENANCE_PAGE),
        monkeypatch=monkeypatch,
    )

    api.web_login()


def test_an_announcement_does_not_stop_the_scraper_login(monkeypatch):
    """The same, in the scraper's own login: page with the notice, login
    accepted, banner on the page that follows."""
    from custom_components.wemportal.scraper import WemPortalScraper

    class _Response:
        status_code = 200

        def __init__(self, text, url):
            self.text = text
            self.url = url

    class _Session:
        cookies = types.SimpleNamespace(clear=lambda: None)

        def get(self, *_args, **_kwargs):
            return _Response(
                MAINTENANCE_PAGE, "https://www.wemportal.com/Web/Login.aspx"
            )

        def post(self, *_args, **_kwargs):
            return _Response(
                ANNOUNCED_PAGE_LOGGED_IN, "https://www.wemportal.com/Web/Default.aspx"
            )

    scraper = WemPortalScraper("user@example.org", "secret")
    scraper.session = _Session()
    monkeypatch.setattr(
        "custom_components.wemportal.scraper.time.sleep", lambda _seconds: None
    )
    # The expert page has its own test beside the reuse path; this one is
    # about the two login requests in front of it.
    monkeypatch.setattr(scraper, "_load_expert_page", lambda: "<html></html>")
    monkeypatch.setattr(scraper, "parse_expert_page", lambda *_a, **_k: [])

    scraper.scrape()


def test_an_announcement_does_not_stop_the_expert_login(monkeypatch):
    """And in the expert client, which checked the main page after the login
    as well - the page an announcement puts its banner on."""
    from custom_components.wemportal import expert_writer

    class _Response:
        status_code = 200

        def __init__(self, text, url):
            self.text = text
            self.url = url

    class _Session:
        def get(self, url, *_args, **_kwargs):
            if "Login" in url:
                return _Response(MAINTENANCE_PAGE, url)
            return _Response(ANNOUNCED_PAGE_LOGGED_IN, url)

        def post(self, *_args, **_kwargs):
            return _Response(
                ANNOUNCED_PAGE_LOGGED_IN, "https://www.wemportal.com/Web/Default.aspx"
            )

    monkeypatch.setattr(expert_writer.requests, "Session", lambda **_k: _Session())
    client = expert_writer.WemPortalExpertClient("user@example.org", "secret")
    monkeypatch.setattr(
        client,
        "_establish_context",
        lambda: client._check_response(
            client.session.get(expert_writer.WEB_MAIN_URL),
            "main page",
            check_maintenance=True,
        ),
    )
    monkeypatch.setattr(client, "_save_session", lambda: None)

    client._full_login()


# --- which kind of error an action raises ------------------------------------
#
# ServiceValidationError is "the call was wrong" and stays out of the error
# log; HomeAssistantError is "the system failed" and goes into it. A value the
# device does not offer is the first; a write the portal did not confirm, or a
# portal that refused outright, is the second. They used to be one kind.


def _expert_entity_whose_write_raises(api, monkeypatch, error):
    from custom_components.wemportal import expert_writer

    entity, _built = _write_entity(api, monkeypatch)

    class _Refusing:
        def __init__(self, *_args, **_kwargs):
            pass

        def write_parameter(self, *_args, **_kwargs):
            raise error

    monkeypatch.setattr(expert_writer, "WemPortalExpertClient", _Refusing)
    return entity


def test_a_value_the_device_does_not_offer_is_a_wrong_request(monkeypatch):
    from homeassistant.exceptions import ServiceValidationError

    entity = _expert_entity_whose_write_raises(
        _api(), monkeypatch, exceptions.ValueNotOffered("Value 50 not allowed")
    )

    with pytest.raises(ServiceValidationError) as excinfo:
        _run(entity.async_set_native_value, 50.0)

    assert excinfo.value.translation_key == "expert_value_not_offered"


def test_a_write_the_portal_did_not_confirm_is_a_failure_not_a_wrong_request(
    monkeypatch,
):
    from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

    entity = _expert_entity_whose_write_raises(
        _api(), monkeypatch, exceptions.ParameterWriteError("Write not confirmed")
    )

    with pytest.raises(HomeAssistantError) as excinfo:
        _run(entity.async_set_native_value, 21.0)

    assert not isinstance(excinfo.value, ServiceValidationError)
    assert excinfo.value.translation_key == "expert_write_failed"


def test_a_portal_error_during_an_expert_write_reaches_the_user_translated(
    monkeypatch,
):
    """A WemPortalError is a HomeAssistantError, so the clause that lets those
    through as they came used to pass this one on in English only."""
    from homeassistant.exceptions import HomeAssistantError

    entity = _expert_entity_whose_write_raises(
        _api(), monkeypatch, exceptions.ServerError("portal answered 500")
    )

    with pytest.raises(HomeAssistantError) as excinfo:
        _run(entity.async_set_native_value, 21.0)

    assert excinfo.value.translation_key == "expert_write_failed"
    assert "500" in excinfo.value.translation_placeholders["error"]


def test_the_client_tells_a_value_it_does_not_offer_from_an_unconfirmed_write():
    """Where the two kinds are born. Refusing a value against the form is
    the request's fault; the form still showing the old value after the
    write is the portal's."""
    assert issubclass(exceptions.ValueNotOffered, exceptions.ParameterWriteError), (
        "every existing handler of a refusal must still catch it"
    )


@pytest.mark.parametrize(
    "login_url",
    [
        "https://www.wemportal.com/Web/Login.aspx",
        "https://www.wemportal.com/(S(abc123))/Web/Login.aspx",
    ],
    ids=["plain", "cookieless"],
)
def test_an_expired_expert_session_during_an_announcement_logs_in_again(login_url):
    """The expert client's cached session has the same shape: the main page
    of an expired session is the login page, with the banner on it during an
    announcement. Read as maintenance, the cached path gave up instead of
    logging in fresh."""
    from custom_components.wemportal import expert_writer

    class _Response:
        status_code = 200
        url = login_url
        text = MAINTENANCE_PAGE

    client = expert_writer.WemPortalExpertClient("user@example.org", "secret")
    client.session = types.SimpleNamespace(get=lambda *_a, **_k: _Response())

    with pytest.raises(exceptions.AuthError):
        client._establish_context()


# --- a repeating failure is the same failure, whatever it measured ---------

CURL_TIMEOUT = (
    "curl: (28) Operation timed out after {} milliseconds with 0 bytes received."
)
URLLIB3_REFUSED = (
    "HTTPSConnectionPool(host='www.wemportal.com', port=443): Max retries "
    "exceeded with url: /app/x (Caused by NewConnectionError('<urllib3."
    "connection.HTTPSConnection object at {}>: Failed to establish a new "
    "connection: [Errno 111] Connection refused'))"
)


def test_a_timeout_that_only_measured_a_different_time_is_not_news():
    """curl writes the elapsed time into its message, and it is never quite
    the same twice. Compared as text, every timeout of a lasting outage was a
    new cause, so the damping meant to say it once said it every cycle."""
    from custom_components.wemportal.utils import failure_is_new

    reported: dict[str, str] = {}

    assert failure_is_new(reported, "scrape", CURL_TIMEOUT.format(30002))
    assert not failure_is_new(reported, "scrape", CURL_TIMEOUT.format(30001))


def test_a_refusal_from_a_different_connection_object_is_not_news():
    """urllib3 names the connection object by its memory address."""
    from custom_components.wemportal.utils import failure_is_new

    reported: dict[str, str] = {}

    assert failure_is_new(reported, "api", URLLIB3_REFUSED.format("0x7f3a1c2b3d90"))
    assert not failure_is_new(reported, "api", URLLIB3_REFUSED.format("0x7f3a1c2b4e10"))


def test_a_different_curl_error_is_still_news():
    """The counter-case: the error code is the cause, and a new cause is
    worth saying."""
    from custom_components.wemportal.utils import failure_is_new

    reported: dict[str, str] = {}
    failure_is_new(reported, "scrape", CURL_TIMEOUT.format(30002))

    assert failure_is_new(reported, "scrape", "curl: (7) Failed to connect")


def test_a_tick_that_lands_a_fraction_early_still_reads_the_api(monkeypatch):
    """Home Assistant plans the next tick as int(loop time) + a fixed fraction
    + the interval, so it can land up to a second before stamp + interval.
    Measured with a bare `>=`, that tick skipped the read and the next one
    came a whole interval later: 75 to 97 reads in twelve hours instead of
    144 at five minutes."""
    from datetime import timedelta

    api = _api()
    api.scan_interval_api = timedelta(seconds=300)
    monkeypatch.setattr(wemportalapi.time, "monotonic", lambda: 10_000.0)
    api._last_api_read = 10_000.0 - 299.1

    assert api._api_read_is_due(), "a tick 0.9 s early skipped the API read"


def test_half_an_api_interval_is_still_not_due(monkeypatch):
    from datetime import timedelta

    api = _api()
    api.scan_interval_api = timedelta(seconds=300)
    monkeypatch.setattr(wemportalapi.time, "monotonic", lambda: 10_000.0)
    api._last_api_read = 10_000.0 - 150

    assert not api._api_read_is_due()


def test_a_tick_well_before_the_api_interval_is_not_due(monkeypatch):
    """The tolerance is for a tick that lands a second or so early, not for
    reading ahead: any wider and an interval just past a multiple of the tick
    is read a tick early, every time."""
    from datetime import timedelta

    api = _api()
    api.scan_interval_api = timedelta(seconds=300)
    monkeypatch.setattr(wemportalapi.time, "monotonic", lambda: 10_000.0)
    # Three seconds early: more than a tick is ever early, less than the ten
    # this gate once allowed - web 300 and API 309 read nine seconds early.
    api._last_api_read = 10_000.0 - 297

    assert not api._api_read_is_due()


def _both_mode_api_whose_scrape(outcome):
    api = _api()
    api._scrape_is_due = lambda _enabled: True
    api._api_read_is_due = lambda: False
    api._scrape_and_merge = outcome
    return api


def _fails():
    raise exceptions.WemPortalError("Could not open the expert view")


@pytest.mark.parametrize(
    ("scrape_due", "scrape", "api_due", "read_nothing"),
    [
        (True, _fails, False, True),
        (False, None, False, True),
        (True, lambda: None, False, False),
        (False, None, True, False),
    ],
    ids=["scrape failed", "nothing due", "scrape worked", "api read"],
)
def test_a_both_mode_tick_says_whether_it_read_anything(
    scrape_due, scrape, api_due, read_nothing
):
    """With the API not due, a tick returned the cached data whether or not
    the scrape worked - or even ran - and the coordinator took that for a
    working cycle: the failure count of an API that kept failing went back to
    zero in between, and its outage never reached the tolerance."""
    api = _api()
    api.mode = "both"
    api._ensure_api_session = lambda: None
    api._scrape_is_due = lambda _enabled: scrape_due
    api._scrape_and_merge = scrape
    api._api_read_is_due = lambda: api_due
    api.get_data = lambda _enabled: None

    api._fetch_data(None)

    assert api.last_cycle_read_nothing is read_nothing


def test_a_login_that_went_through_says_so(monkeypatch):
    """Whoever called it: the auth streak is the coordinator's, and a write's
    login is as good a proof of the credentials as the poll's."""
    session = RecordingSession()
    monkeypatch.setattr(real_requests, "Session", lambda: session)
    api = _api()

    api.api_login()

    assert api.login_went_through is True


def test_a_scrape_that_keeps_failing_is_announced_once_and_healed_once(caplog):
    """`both` mode falls back to the API when the scrape fails, and said so
    on every scrape attempt for as long as the web frontend stayed down."""
    import logging

    def times_out():
        raise exceptions.WemPortalError("Could not open the expert view")

    api = _both_mode_api_whose_scrape(times_out)
    said = []
    for _cycle in range(3):
        caplog.clear()
        with caplog.at_level(logging.DEBUG):
            api._collect_both(None)
        said.append([r for r in caplog.records if r.levelno >= logging.INFO])

    assert len(said[0]) == 1, "the first failure must be announced"
    assert not said[1] and not said[2], f"announced again: {said[1:]}"

    api._scrape_and_merge = lambda: None
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        api._collect_both(None)
        api._collect_both(None)
    healed = [r for r in caplog.records if r.levelno >= logging.INFO]
    assert len(healed) == 1, f"the recovery must be said exactly once: {healed}"


def test_a_failed_api_login_leaves_the_saying_to_whoever_handles_it(
    monkeypatch, caplog
):
    """The login raises with the reason attached, and the poll that catches
    it reports an outage once. A warning here as well said the same event
    twice - and on every attempt for as long as the network stayed down."""
    import logging

    session = RecordingSession(
        post_exc=real_requests.exceptions.ConnectionError("reset")
    )
    monkeypatch.setattr(real_requests, "Session", lambda: session)

    with caplog.at_level(logging.DEBUG), pytest.raises(exceptions.WemPortalError):
        _api().api_login()

    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_an_html_answer_to_the_api_login_is_left_to_its_handler(monkeypatch, caplog):
    import logging

    class HtmlResponse(FakeResponse):
        def json(self):
            raise ValueError("Expecting value")

    class HtmlSession(RecordingSession):
        def post(self, url, **kwargs):
            return HtmlResponse(content=b"<html></html>")

    monkeypatch.setattr(real_requests, "Session", HtmlSession)

    with caplog.at_level(logging.DEBUG), pytest.raises(exceptions.WemPortalError):
        _api().api_login()

    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_a_failing_scrape_is_announced_by_its_cause_not_its_wrapper(caplog):
    """The wrapper is written for the entry's error display: a sentence about
    opening an issue, around the one thing worth reading."""
    import logging

    from custom_components.wemportal.const import DATA_GATHERING_ERROR

    def times_out():
        cause = TimeoutError(CURL_TIMEOUT.format(30002))
        raise exceptions.WemPortalError(f"{DATA_GATHERING_ERROR} ({cause})") from cause

    with caplog.at_level(logging.INFO):
        _both_mode_api_whose_scrape(times_out)._collect_both(None)

    (said,) = [r.getMessage() for r in caplog.records]
    assert "curl: (28)" in said
    assert DATA_GATHERING_ERROR not in said


def test_a_scrape_without_a_result_is_not_announced_as_an_index_error(caplog):
    """An empty scrape is wrapped around the IndexError that found it empty.
    Announced by that cause, the log read "list index out of range" - an
    internal detail in place of the reason."""
    import logging

    from custom_components.wemportal.const import DATA_GATHERING_ERROR

    def comes_back_empty():
        try:
            [][0]
        except IndexError as exc:
            raise exceptions.WemPortalError(DATA_GATHERING_ERROR) from exc

    with caplog.at_level(logging.INFO):
        _both_mode_api_whose_scrape(comes_back_empty)._collect_both(None)

    (said,) = [r.getMessage() for r in caplog.records]
    assert "index" not in said, said


# --- a login page nobody expected does not publish its URL ------------------

# Cookieless ASP.NET puts the session into the path - it works like a
# password for as long as it lives - and the dialog requests carry the
# installation's entityvalue in the query. Both are made up here.
SESSION_IN_PATH = "abcdefghijklmnopqrstuvwx"
VALUE_IN_QUERY = "0123ABCD4567EF"
UNEXPECTED_PAGE_URL = (
    f"https://www.wemportal.com/(S({SESSION_IN_PATH}))/Web/Default.aspx"
    f"?entityvalue={VALUE_IN_QUERY}"
)


class _UnexpectedPageResponse:
    status_code = 200

    def __init__(self, text, url=UNEXPECTED_PAGE_URL):
        self.text = text
        self.url = url


def _assert_url_is_redacted(message):
    assert SESSION_IN_PATH not in message, message
    assert VALUE_IN_QUERY not in message, message
    assert "/Web/Default.aspx" in message, "the endpoint is what makes it diagnosable"


def test_an_unexpected_expert_login_answer_does_not_publish_its_url(monkeypatch):
    """The branch that says the portal may not have taken our cookies - which
    is exactly when ASP.NET moves the session into the URL - quoted that URL
    in full, into an error that reaches the log people paste into issues."""
    from custom_components.wemportal import expert_writer

    class _Session:
        def get(self, *_args, **_kwargs):
            return _UnexpectedPageResponse(NORMAL_LOGIN_PAGE)

        def post(self, *_args, **_kwargs):
            return _UnexpectedPageResponse("<html><body>something else</body></html>")

    monkeypatch.setattr(expert_writer.requests, "Session", lambda **_k: _Session())
    client = expert_writer.WemPortalExpertClient("user@example.org", "secret")

    with pytest.raises(exceptions.ServerError) as excinfo:
        client._full_login()

    _assert_url_is_redacted(str(excinfo.value))


def test_an_unexpected_scraper_login_answer_does_not_publish_its_url(monkeypatch):
    from custom_components.wemportal.scraper import WemPortalScraper

    class _Session:
        cookies = types.SimpleNamespace(clear=lambda: None)

        def get(self, *_args, **_kwargs):
            return _UnexpectedPageResponse(NORMAL_LOGIN_PAGE)

        def post(self, *_args, **_kwargs):
            return _UnexpectedPageResponse("<html><body>something else</body></html>")

    scraper = WemPortalScraper("user@example.org", "secret")
    scraper.session = _Session()
    monkeypatch.setattr(
        "custom_components.wemportal.scraper.time.sleep", lambda _seconds: None
    )

    with pytest.raises(exceptions.ServerError) as excinfo:
        scraper.scrape()

    _assert_url_is_redacted(str(excinfo.value))


# --- a device with nothing to read neither succeeds nor fails --------------


def _mixed_cycle_api(other_device_outcome):
    """Device 1234 has no modules; 5678 has parameters and answers with
    `other_device_outcome` (None for refreshed, a reason for failed)."""
    api = _api()
    api.data = {"1234": {}, "5678": {}}
    api.modules = {
        "1234": {},
        "5678": {
            (0, 1): {"Index": 0, "Type": 1, "Name": "Heat pump", "parameters": ["p"]}
        },
    }
    real_fetch = api._fetch_parameter_values
    api._fetch_parameter_values = lambda device_id: (
        real_fetch(device_id) if device_id == "1234" else other_device_outcome
    )
    api._fetch_device_status = lambda _device_id: True
    api._fetch_circuit_times = lambda _device_id: None
    api.get_statistics = lambda _enabled: None
    return api


def test_an_empty_device_does_not_hide_that_every_real_read_failed():
    """The empty device counted as refreshed, so a cycle in which every device
    that HAS values failed looked successful: no backoff, no unavailability,
    and the failed device's old values kept being shown."""
    api = _mixed_cycle_api("the portal said no")

    with pytest.raises(exceptions.WemPortalError, match="the portal said no"):
        api.get_data(["1234", "5678"])


def test_an_empty_device_beside_a_refreshed_one_is_a_good_cycle():
    _mixed_cycle_api(None).get_data(["1234", "5678"])


def test_a_cycle_with_only_an_empty_device_is_not_a_failure():
    """Nothing was attempted, so nothing failed - the reason the empty device
    was made quiet in the first place."""
    _mixed_cycle_api(None).get_data(["1234"])


def test_a_read_back_that_read_nothing_does_not_verify_a_write():
    """The read-back after a write shares the fetch. "Nothing to read" is not
    a failed poll, but it is not a confirmation of the written value either -
    least of all by the last poll's answer, which still names the parameter."""
    api = _api()
    api.data = {"1234": {}}
    api.modules = {"1234": {}}
    api._last_values_answer["1234"] = {
        "Modules": [
            {"ModuleIndex": 0, "ModuleType": 1, "Values": [{"ParameterID": "U_Beginn"}]}
        ]
    }

    assert isinstance(
        api.reread_device_values("1234", ModuleRef(0, 1), ("U_Beginn",)), str
    )


_HOLIDAY = ModuleRef(0, 1)


def _holiday_values(*parameter_ids, module_index=0):
    return {
        "ModuleIndex": module_index,
        "ModuleType": 1,
        "Values": [
            {"ParameterID": parameter_id, "NumericValue": 1785715200.0}
            for parameter_id in parameter_ids
        ],
    }


_ANOTHER_MODULE = {
    "ModuleIndex": 1,
    "ModuleType": 1,
    "Values": [{"ParameterID": "Temperature", "NumericValue": 20}],
}


def _api_reading_back(monkeypatch, answered_modules):
    """A real api whose refresh is accepted and whose read answers with
    `answered_modules` - the two requests and the measurement wait stubbed."""
    from custom_components.wemportal import wemportalapi

    api = _api()
    api.data = {"1234": {}}
    date_parameter = {"DataType": 2, "IsWriteable": True}
    api.modules = {
        "1234": {
            _HOLIDAY: {
                "Index": 0,
                "Type": 1,
                "Name": "Circuit",
                "parameters": {
                    "U_Beginn": {"ParameterID": "U_Beginn", **date_parameter},
                    "U_Ende": {"ParameterID": "U_Ende", **date_parameter},
                },
            },
            ModuleRef(1, 1): {
                "Index": 1,
                "Type": 1,
                "Name": "Other",
                "parameters": {"Temperature": {"ParameterID": "Temperature"}},
            },
        }
    }
    answers = iter([{"Status": 0, "JobID": "job-1"}, {"Modules": answered_modules}])
    api.make_api_call = lambda *_args, **_kwargs: types.SimpleNamespace(
        json=lambda: next(answers)
    )
    monkeypatch.setattr(wemportalapi.time, "sleep", lambda _seconds: None)
    return api


@pytest.mark.parametrize(
    "answered_modules",
    [
        pytest.param([_ANOTHER_MODULE], id="only another module"),
        pytest.param(
            [_ANOTHER_MODULE, _holiday_values("U_Beginn")], id="one of the two dates"
        ),
        pytest.param(
            [_holiday_values("U_Beginn", "U_Ende", module_index=1)],
            id="the same ids in another module",
        ),
    ],
)
def test_a_read_back_that_misses_a_written_parameter_does_not_verify_it(
    monkeypatch, answered_modules
):
    """A read that worked was taken as the read-back, whatever it held.

    The portal answering for another module, or for only one date of a
    holiday that was written as a pair, says nothing about what it kept for
    the parameters that were written - and the caller then published the
    value it had asked for as the one the portal confirmed.
    """
    api = _api_reading_back(monkeypatch, answered_modules)

    failure = api.reread_device_values("1234", _HOLIDAY, ("U_Beginn", "U_Ende"))

    assert isinstance(failure, str) and failure, (
        "a read-back that never saw the written parameters verified them"
    )


def test_a_read_back_that_answers_every_written_parameter_verifies_them(
    monkeypatch,
):
    """The counter-test: the old value coming back is an answer too."""
    api = _api_reading_back(
        monkeypatch, [_ANOTHER_MODULE, _holiday_values("U_Beginn", "U_Ende")]
    )

    assert api.reread_device_values("1234", _HOLIDAY, ("U_Beginn", "U_Ende")) is None


# --- one heavy fetch per cycle ------------------------------------------


def _api_with_every_heavy_fetch_due():
    """An api whose statistics, weekly programme and daily parameter re-read
    are all due at once - what the hourly guards line up to every hour, and
    what a restart lines up to on its first cycles."""
    from custom_components.wemportal.const import CONF_MODE, WemDataType

    api = _api(config={CONF_MODE: "api"})
    api.valid_login = True
    api._devices_fetched_this_session = True
    api._first_cycle_done = True
    api.last_statistics_fetch = None
    api._last_circuit_times_fetch.clear()
    api.data = {"1234": {"ConnectionStatus": 0}}
    api.modules = {
        "1234": {
            (0, 1): {
                "Index": 0,
                "Type": 1,
                "Name": "Heating circuit",
                "parameters": {
                    "PROG": {"ParameterID": "PROG", "DataType": WemDataType.PROGRAM}
                },
                "parameters_fetched_at": 0,
            }
        }
    }
    api._fetch_device_status = lambda _device_id: True
    api._fetch_parameter_values = lambda _device_id: None
    heavy = []

    def rediscover(_enabled_devices=None):
        heavy.append("parameters")
        for module in api.modules["1234"].values():
            module["parameters_fetched_at"] = time.time()

    def read_schedule(device_id, module, parameter_id):
        heavy.append("schedules")
        api._record_schedule_attempt(
            device_id, module, parameter_id, time.monotonic(), True
        )

    api.get_parameters = rediscover
    api._read_and_record_one_schedule = read_schedule
    api._fetch_device_statistics = lambda _device_id: heavy.append("statistics")
    return api, heavy


def test_heavy_fetches_that_fall_due_together_take_turns():
    """The parameter re-read (a request per module), the weekly programmes
    (two per programme) and the statistics (one per group, plus one) all ran
    in the same cycle whenever they fell due together - and their hourly
    guards keep them together once they have. A portal that turns away
    bursts saw every hour's worth of extra traffic inside one minute."""
    api, heavy = _api_with_every_heavy_fetch_due()

    per_cycle = []
    for _ in range(4):
        heavy.clear()
        api._fetch_data(enabled_devices=None)
        per_cycle.append(list(heavy))

    assert per_cycle == [["parameters"], ["schedules"], ["statistics"], []], (
        f"heavy fetches per cycle: {per_cycle}"
    )


def test_missing_parameter_definitions_are_never_deferred():
    """Without definitions there is nothing to read at all: the first read
    of a module is not a heavy fetch that can wait its turn."""
    api, heavy = _api_with_every_heavy_fetch_due()
    # A turn the statistics were refused, so the next cycle is theirs.
    api.heavy_fetch_turns.claim("schedules")
    api.heavy_fetch_turns.claim("statistics")
    for module in api.modules["1234"].values():
        del module["parameters"]

    api._fetch_data(enabled_devices=None)

    assert heavy and heavy[0] == "parameters", heavy


def test_a_programme_that_keeps_failing_does_not_starve_the_statistics(
    monkeypatch,
):
    """A failed programme is retried after fifteen minutes - on a
    fifteen-minute interval, that is every cycle. It came first in the cycle
    and took the turn every time, so the statistics never ran at all while
    one programme kept answering without a week."""
    from custom_components.wemportal.schedule import (
        CIRCUIT_TIMES_RETRY_INTERVAL_SECONDS,
    )

    clock = _Clock()
    monkeypatch.setattr(time, "monotonic", clock)
    api, heavy = _api_with_every_heavy_fetch_due()
    api.get_parameters = lambda _enabled_devices=None: None
    for module in api.modules["1234"].values():
        module["parameters_fetched_at"] = time.time()

    def fail_schedule(device_id, module, parameter_id):
        heavy.append("schedules")
        api._record_schedule_attempt(device_id, module, parameter_id, clock(), False)

    api._read_and_record_one_schedule = fail_schedule

    for _ in range(3):
        api._fetch_data(enabled_devices=None)
        clock.now += CIRCUIT_TIMES_RETRY_INTERVAL_SECONDS

    assert "statistics" in heavy, f"three cycles, and only: {heavy}"


# --- heavy turns: a real queue ------------------------------------------


def _turns_over(cycles):
    """Drive HeavyFetchTurns through `cycles`, each a list of the kinds that
    ask in that cycle, in call order. Returns who got the turn per cycle."""
    from custom_components.wemportal.models import HeavyFetchTurns

    turns = HeavyFetchTurns()
    granted = []
    for asking in cycles:
        turns.new_cycle()
        granted.append([kind for kind in asking if turns.claim(kind)])
    return granted


def test_three_waiting_kinds_each_get_their_turn():
    """With three kinds waiting, whoever asked first in the cycle won, so the
    parameter re-read and the programmes took turns and the statistics - last
    in every cycle - never ran."""
    every_cycle = ["parameters", "schedules", "statistics"]

    granted = _turns_over([every_cycle] * 3)

    assert sorted(kind for cycle in granted for kind in cycle) == sorted(every_cycle), (
        f"turns per cycle: {granted}"
    )


def test_a_cycle_in_which_nobody_asks_keeps_the_queue():
    """In `both` mode a tick can scrape without reading the API. Such a tick
    wiped the queue, and the statistics lost the turn they were owed - every
    time, with the web polled more often than the API."""
    granted = _turns_over(
        [["schedules", "statistics"], [], [], ["schedules", "statistics"]]
    )

    assert granted[-1] == ["statistics"], f"turns per cycle: {granted}"


def test_a_waiting_kind_that_stops_asking_does_not_block_the_others():
    granted = _turns_over(
        [["schedules", "statistics"], ["schedules"], ["schedules"], ["schedules"]]
    )

    assert ["schedules"] in granted[2:], f"turns per cycle: {granted}"


def test_an_unreachable_device_does_not_make_the_parameter_read_due(caplog):
    """get_parameters skips a device that is not online, but its stale
    definitions still made the re-read due: the turn was spent on a read that
    sent nothing, cycle after cycle."""
    import logging

    api, heavy = _api_with_every_heavy_fetch_due()
    api.data["1234"]["ConnectionStatus"] = 50

    with caplog.at_level(logging.INFO):
        api._discover_parameters_if_due(None)

    assert heavy == [], f"a re-read was started for an offline device: {heavy}"


def test_statistics_run_when_a_refused_definition_reread_asks_on_web_ticks(
    monkeypatch,
):
    """`both` mode, web every 5 minutes, API every hour. A module whose
    description the portal refuses is re-read every hour - and discovery ran
    on web ticks too, where it was the only kind asking. Those ticks dropped
    the statistics from the queue, and in twelve hours they never ran."""
    from requests import Response
    from requests.exceptions import HTTPError

    from custom_components.wemportal.const import (
        CONF_MODE,
        CONF_SCAN_INTERVAL_API,
        WemDataType,
    )

    epoch, elapsed = 1_700_000_000.0, [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: 100_000.0 + elapsed[0])
    monkeypatch.setattr(time, "time", lambda: epoch + elapsed[0])
    api = _api(
        config={CONF_MODE: "both", "scan_interval": 300, CONF_SCAN_INTERVAL_API: 3600}
    )
    api.valid_login = True
    api._devices_fetched_this_session = True
    api._first_cycle_done = True
    api.data = {"1234": {"ConnectionStatus": 0}, "5678": {"ConnectionStatus": 0}}
    api.modules = {
        "1234": {
            (0, 1): {
                "Index": 0,
                "Type": 1,
                "Name": "Module",
                "parameters": {"VALUE": {"ParameterID": "VALUE", "DataType": 3}},
                "parameters_fetched_at": epoch - 86400 + 300,
            }
        },
        "5678": {
            (0, 1): {
                "Index": 0,
                "Type": 1,
                "Name": "Programme",
                "parameters": {
                    "PROG": {"ParameterID": "PROG", "DataType": WemDataType.PROGRAM}
                },
                "parameters_fetched_at": epoch,
            }
        },
    }
    ran = []
    api._fetch_device_status = lambda _device: True
    api._fetch_parameter_values = lambda _device: None
    api._scrape_is_due = lambda _enabled: True
    api._scrape_and_merge = lambda: None
    api._read_one_schedule = lambda *_args: ran.append("schedules") or True
    api._fetch_device_statistics = lambda _device: ran.append("statistics")

    def refused_description(*_args, **_kwargs):
        ran.append("parameters")
        response = Response()
        response.status_code = 400
        raise exceptions.WemPortalError("refused") from HTTPError(response=response)

    api.make_api_call = refused_description
    for second in range(0, 12 * 3600 + 1, 300):
        elapsed[0] = second
        api._fetch_data(enabled_devices=None)

    assert "statistics" in ran, f"twelve hours without statistics: {sorted(set(ran))}"


def test_missing_definitions_do_not_join_the_queue():
    """They run without asking for the turn. Asking anyway queued them, and
    a head that never asks again held up a whole cycle."""
    api, _heavy = _api_with_every_heavy_fetch_due()
    for module in api.modules["1234"].values():
        del module["parameters"]
    api.heavy_fetch_turns.claim("schedules")

    api._discover_parameters_if_due(None)

    assert "parameters" not in api.heavy_fetch_turns._queue


@pytest.mark.parametrize(
    ("value", "unit", "shown"),
    [
        (12.0, "", 12),  # a counter, scraped or read from the API
        (13988.0, "", 13988),
        (25.0, "°C", 25),  # a merged row: web and API now show it alike
        (21.5, "°C", 21.5),
        (0, "", 0),  # "Aus"
    ],
)
def test_a_whole_number_is_shown_as_one(value, unit, shown):
    """A counter the portal shows as "12" read "12,0" in Home Assistant, and
    a row both sources fill switched between the two spellings depending on
    which wrote last. One rule, where every reading leaves for Home
    Assistant: a whole number is shown whole, from either source."""
    sensor = _sensor_from_row(
        "counter",
        Reading(
            value=value,
            unit=unit,
            friendly_name="Counter",
            parameter_id="counter",
            platform="sensor",
        ),
    )

    assert (sensor._attr_native_value, type(sensor._attr_native_value)) == (
        shown,
        type(shown),
    )


# --- an expert refusal is said once, as one line --------------------------


def _expert_client_and_refusal():
    """A real expert client wired to a real api, and a refused login."""
    from custom_components.wemportal import expert_writer

    api = _api()
    client = expert_writer.WemPortalExpertClient(
        "user@example.org",
        "secret",
        cooldown_check=api.check_expert_cooldown,
        cooldown_activate=api.activate_expert_cooldown,
    )
    refused = FakeResponse(
        {}, status_code=403, url="https://www.wemportal.com/Web/Login.aspx"
    )
    return api, client, refused


def _refuse(client, refused):
    from custom_components.wemportal import transport

    transport.reset_cooldowns_for_tests()  # the pause itself is not the subject
    client._account_state.expert_blocked_until = 0.0
    with pytest.raises(exceptions.ForbiddenError):
        client._raise_if_forbidden(refused)


def _expert_lines(caplog):
    import logging

    return [
        (record.levelno, record.getMessage())
        for record in caplog.records
        if record.name.startswith("custom_components.wemportal")
        and record.levelno >= logging.INFO
    ]


def test_one_refused_expert_login_is_one_line_and_not_a_warning(caplog):
    """Each refused expert login wrote three warnings - the request, the
    pause, the failed poll - for one event that the next hourly read
    usually does not repeat: eighteen warnings in three days."""
    import logging

    _api_unused, client, refused = _expert_client_and_refusal()

    with caplog.at_level(logging.INFO):
        _refuse(client, refused)

    lines = _expert_lines(caplog)
    assert len(lines) == 1, lines
    level, message = lines[0]
    assert level == logging.INFO, message
    assert "/Web/Login.aspx" in message, "the line no longer says what was refused"


def test_a_second_refused_expert_login_in_a_row_is_a_warning(caplog):
    import logging

    _api_unused, client, refused = _expert_client_and_refusal()
    _refuse(client, refused)

    caplog.clear()
    with caplog.at_level(logging.INFO):
        _refuse(client, refused)

    assert [level for level, _message in _expert_lines(caplog)] == [logging.WARNING]


def _read_back(client, monkeypatch, fetch):
    """One read-back through the real read_many, with the login taken as
    working and each parameter dialog answered by `fetch`."""
    from custom_components.wemportal import transport

    transport.reset_cooldowns_for_tests()
    client._account_state.expert_blocked_until = 0.0
    # The real _login, on a reused session that works - what an hourly
    # read-back meets, and where the count used to be reset.
    monkeypatch.setattr(client, "_try_cached_session", lambda: True)
    monkeypatch.setattr(client, "_fetch_form", fetch)
    try:
        client.read_many(["a" * 36])
    except exceptions.ForbiddenError:
        pass


class _LoginPageSession:
    """A session the portal answers with its login page, recording requests."""

    def __init__(self, text=""):
        self.requests = 0
        self._text = text

    def _answer(self, *_args, **_kwargs):
        self.requests += 1
        return FakeResponse_html(self._text)

    get = post = _answer

    def close(self):
        pass


def test_a_navigation_sent_to_the_login_page_stops_there():
    """A postback redirected to the login page went on as navigation, with
    the login form as the page the next step reads its state from."""
    from custom_components.wemportal import expert_writer

    client = expert_writer.WemPortalExpertClient("user@example.org", "pw")
    client.session = _LoginPageSession()

    with pytest.raises(exceptions.AuthError):
        client._postback(
            "https://www.wemportal.com/Web/Main.aspx",
            "<html></html>",
            "target",
            async_postback=False,
        )


def test_a_dialog_sent_to_the_login_page_is_one_request_and_an_auth_error(
    monkeypatch,
):
    """Read by its address, not its markup: a login page that does not look
    like one was taken for a dialog still loading - four reads and three
    timer postbacks, ending in "value field not found"."""
    from custom_components.wemportal import expert_writer

    monkeypatch.setattr(expert_writer.time, "sleep", lambda _seconds: None)
    client = expert_writer.WemPortalExpertClient("user@example.org", "pw")
    session = _LoginPageSession("<html><body>Please sign in</body></html>")
    client.session = session

    with pytest.raises(Exception) as raised:
        client._fetch_form("a" * 36)
    assert isinstance(raised.value, exceptions.AuthError), repr(raised.value)
    assert session.requests == 1, f"{session.requests} requests to a login page"


def test_a_dialog_that_is_the_login_form_is_an_auth_error():
    """The other half: the dialog's own address, with the login form in it."""
    from custom_components.wemportal import expert_writer

    login_form = '<html><input name="tbxUserName" /></html>'

    with pytest.raises(Exception) as raised:
        expert_writer.WemPortalExpertClient.parse_parameter_form(login_form)
    assert isinstance(raised.value, exceptions.AuthError), repr(raised.value)


def test_a_confirmed_expert_write_ends_the_refusal_streak(caplog, monkeypatch):
    """The read path ended the streak and the write path did not, so the
    refusal after a write that worked was announced as the second in a row."""
    import logging

    _api_unused, refusing_client, refused = _expert_client_and_refusal()
    _refuse(refusing_client, refused)
    writer, _sent = _recording_write_client(
        monkeypatch,
        [
            [("10", "1.0", True), ("15", "1.5", False)],
            [("10", "1.0", False), ("15", "1.5", True)],
        ],
    )
    writer.write_parameter("A" * 36, 1.5)

    caplog.clear()
    with caplog.at_level(logging.INFO):
        _refuse(refusing_client, refused)

    assert [level for level, _message in _expert_lines(caplog)] == [logging.INFO]


def test_an_expert_read_that_worked_starts_the_count_again(caplog, monkeypatch):
    import logging

    _api_unused, client, refused = _expert_client_and_refusal()
    _refuse(client, refused)
    _read_back(client, monkeypatch, lambda _entityvalue: object())

    caplog.clear()
    with caplog.at_level(logging.INFO):
        _refuse(client, refused)

    assert [level for level, _message in _expert_lines(caplog)] == [logging.INFO]


def test_a_dialog_refused_after_every_working_login_is_said_as_a_warning(
    caplog, monkeypatch
):
    """The count was reset by the login, which works before the request that
    is refused: a parameter dialog the portal refuses on every read stayed
    "the first time" forever and never became a warning."""
    import logging

    _api_unused, client, refused = _expert_client_and_refusal()

    def refuse_the_dialog(_entityvalue):
        client._raise_if_forbidden(refused)

    _read_back(client, monkeypatch, refuse_the_dialog)
    caplog.clear()
    with caplog.at_level(logging.INFO):
        _read_back(client, monkeypatch, refuse_the_dialog)

    assert [level for level, _message in _expert_lines(caplog)] == [logging.WARNING]


# --- a web login turned away once: retry the scrape in five minutes ------


def _api_whose_web_login_answers(clock, monkeypatch, *outcomes, mode="both"):
    """An api whose scrapes end in `outcomes` in turn: an exception to raise,
    or a dict of scraped rows for a scrape that worked. `scrapes` on the api
    counts how many were attempted."""
    from custom_components.wemportal.const import CONF_MODE

    monkeypatch.setattr(wemportalapi.time, "monotonic", clock)
    api = _api(config={CONF_MODE: mode})
    queue = list(outcomes)
    api.scrapes = 0

    class _Scraper:
        cookie = {}

        def scrape(self):
            api.scrapes += 1
            outcome = queue.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            return [outcome]

        def report_duplicate_rows(self):
            pass

        def close(self):
            pass

    api._reset_scraper = lambda: None
    api._scraper = _Scraper()
    return api


def _web_login_refusal():
    from custom_components.wemportal.exceptions import WebLoginRefused

    return WebLoginRefused("returned 403 for the login page")


def _scrape(api):
    try:
        api.fetch_webscraping_data()
    except exceptions.WemPortalError:
        return False
    return True


def test_a_web_login_turned_away_once_retries_in_five_minutes(monkeypatch):
    """Every refused web login paused ALL requests for fifteen minutes, the
    API included, and the scrape then waited a full cycle on top. The first
    refusal now costs the scrape alone, and it tries again five minutes on."""
    clock = _Clock()
    api = _api_whose_web_login_answers(clock, monkeypatch, _web_login_refusal())

    _scrape(api)

    assert not api.is_rate_limited(), "one refused web login paused the API too"
    clock.now += 299
    assert not api._scrape_is_due(None), "retried before five minutes were up"
    clock.now += 2
    assert api._scrape_is_due(None), "made to wait a full cycle instead of five minutes"


def test_a_turned_away_web_login_does_not_hand_its_dead_cookie_to_the_retry(
    monkeypatch,
):
    """The refusal means the session is gone - the reuse was sent to the
    login page, or a full login was needed anyway. Kept, the retry tried the
    dead cookie first: two more requests, one of them to the login page that
    had just refused."""
    clock = _Clock()
    api = _api_whose_web_login_answers(clock, monkeypatch, _web_login_refusal())
    api.webscraping_cookie = {"ASP.NET_SessionId": "expired"}

    _scrape(api)

    assert not api.webscraping_cookie, "the retry starts from the dead session"


def test_a_session_the_scraper_found_dead_is_not_handed_back_to_it():
    """The api re-syncs its cookie into the scraper every cycle, so what the
    scraper learnt about the session has to reach the api too - on the
    failures as well, not only on the turned-away login."""
    api = _api()
    api.webscraping_cookie = {"ASP.NET_SessionId": "expired"}

    class _Scraper:
        cookie = {"ASP.NET_SessionId": "expired"}

        def scrape(self):
            self.cookie = {}
            raise exceptions.ServerError("the fresh login timed out")

        def close(self):
            pass

    api._scraper = _Scraper()

    with pytest.raises(exceptions.WemPortalError):
        api.fetch_webscraping_data()

    assert not api.webscraping_cookie


def test_an_expert_session_found_dead_leaves_the_shared_cache(monkeypatch):
    """The cache is shared by every expert operation of the account. A
    session found dead stayed in it, so the next operation within the
    fifteen minutes probed it again before logging in - two requests more."""
    from custom_components.wemportal import expert_writer

    jar = {"cookies": {"ASP.NET_SessionId": "expired"}, "saved_at": time.monotonic()}
    client = expert_writer.WemPortalExpertClient(
        "user@example.org", "secret", cookie_jar=jar
    )

    def dead():
        raise exceptions.AuthError("session not accepted")

    monkeypatch.setattr(client, "_establish_context", dead)

    assert client._try_cached_session() is False
    assert not jar.get("cookies"), "the dead session is still offered"


@pytest.mark.parametrize("status", [200, 403, 500])
def test_any_expert_answer_from_the_login_page_leaves_the_shared_cache(status):
    """At the gate, before the status: a reuse sent to a login page that
    answered 500 or 403 re-raised as an answer and kept the dead session in
    the account's cache, and so did a parameter dialog redirected to the
    login page, which a multi-read books per id and moves on from."""
    from custom_components.wemportal import expert_writer

    jar = {"cookies": {"ASP.NET_SessionId": "expired"}, "saved_at": time.monotonic()}
    client = expert_writer.WemPortalExpertClient(
        "user@example.org", "secret", cookie_jar=jar
    )
    login_page = FakeResponse(
        status_code=status, url="https://www.wemportal.com/Web/Login.aspx"
    )

    with contextlib.suppress(exceptions.WemPortalError):
        client._check_response(login_page, "parameter dialog")

    assert not jar.get("cookies"), "the dead session is still offered"


def test_an_expert_error_from_another_page_keeps_the_shared_cache():
    from custom_components.wemportal import expert_writer

    jar = {"cookies": {"ASP.NET_SessionId": "alive"}, "saved_at": time.monotonic()}
    client = expert_writer.WemPortalExpertClient(
        "user@example.org", "secret", cookie_jar=jar
    )

    with pytest.raises(exceptions.ServerError):
        client._check_response(FakeResponse(status_code=500), "parameter dialog")

    assert jar.get("cookies") == {"ASP.NET_SessionId": "alive"}


def test_a_second_turned_away_web_login_in_a_row_is_the_block(monkeypatch):
    clock = _Clock()
    api = _api_whose_web_login_answers(
        clock, monkeypatch, _web_login_refusal(), _web_login_refusal()
    )

    _scrape(api)
    _scrape(api)

    assert api.is_rate_limited(), "two refusals in a row were let through"


def test_a_scrape_that_worked_in_between_starts_the_web_count_again(monkeypatch):
    clock = _Clock()
    api = _api_whose_web_login_answers(
        clock, monkeypatch, _web_login_refusal(), {}, _web_login_refusal()
    )
    api._merge_webscraping_data = lambda *_args: None
    api.resolve_scraper_device_id = lambda: "1234"

    _scrape(api)
    api._scrape_and_merge()
    _scrape(api)

    assert not api.is_rate_limited(), "refusals a working scrape separated added up"


def test_only_the_login_steps_of_the_scraper_count_as_a_turned_away_login():
    """A 403 on a page behind the login is not the login being refused: it
    stays the block it always was."""
    from custom_components.wemportal.exceptions import WebLoginRefused
    from custom_components.wemportal.scraper import WemPortalScraper

    scraper = WemPortalScraper("user@example.org", "secret", None)
    refused = FakeResponse(
        {}, status_code=403, url="https://www.wemportal.com/Web/Default.aspx"
    )

    on_the_login = FakeResponse(
        {},
        status_code=403,
        url="https://www.wemportal.com/Web/Login.aspx?ReturnUrl=%2fWeb%2fDefault.aspx",
    )

    with pytest.raises(exceptions.ForbiddenError) as page:
        scraper._check_response(refused, "main page")
    # A spent session redirects the reused one to the login page: that 403 is
    # the login being refused, on the path most scrapes take.
    with pytest.raises(WebLoginRefused):
        scraper._check_response(on_the_login, "main page")

    assert not isinstance(page.value, WebLoginRefused)


def test_web_mode_also_waits_five_minutes_after_a_turned_away_login(monkeypatch):
    """`web` mode scraped on every cycle without asking the retry time, so
    at the shortest interval the second login went out a minute later and
    was taken for the block."""
    clock = _Clock()
    api = _api_whose_web_login_answers(
        clock, monkeypatch, _web_login_refusal(), {}, mode="web"
    )
    api._merge_webscraping_data = lambda *_args: None
    api.resolve_scraper_device_id = lambda: "1234"

    with pytest.raises(exceptions.WemPortalError):
        api._fetch_data(enabled_devices=None)
    clock.now += 60
    # Neither a success nor a failure: nothing was fetched, so the cycle may
    # not report the data as current ("recovered"), and nothing was refused.
    with pytest.raises(exceptions.ApiBusyError):
        api._fetch_data(enabled_devices=None)

    assert api.scrapes == 1, "the web collector retried within five minutes"
    clock.now += 300
    api._fetch_data(enabled_devices=None)
    assert api.scrapes == 2


def test_the_retry_time_outlives_the_api_object(monkeypatch):
    """A reload or a repeated setup builds a new api. The refusal count
    survived that - it lives with the account - but the retry time did not,
    so the new object logged in again at once and a refusal became the
    block."""
    clock = _Clock()
    first = _api_whose_web_login_answers(clock, monkeypatch, _web_login_refusal())
    _scrape(first)

    rebuilt = _api_whose_web_login_answers(clock, monkeypatch, {})
    clock.now += 60

    assert not rebuilt._scrape_is_due(None), "a rebuilt api scraped at once"


def test_a_setup_web_login_that_worked_starts_the_count_again(monkeypatch):
    """A working web login in the setup ends the refusal streak. Without
    that, one refusal days after another - with successful logins between
    them - counted as the second in a row and paused everything."""

    class _Refused(FakeResponse_html):
        def raise_for_status(self):
            raise real_requests.exceptions.HTTPError("403", response=self)

    class _RefusingSession:
        cookies = {}

        def close(self):
            pass

        def get(self, *_args, **_kwargs):
            return _Refused("forbidden", status_code=403)

    class _WorkingSession:
        cookies = {}

        def close(self):
            pass

        def get(self, *_args, **_kwargs):
            return FakeResponse_html(NORMAL_LOGIN_PAGE)

        def post(self, *_args, **_kwargs):
            return FakeResponse_html(
                f"<html><body><div id='{WEB_LOGGED_IN_MARKER}'></div></body></html>"
            )

    sessions = [_RefusingSession(), _WorkingSession(), _RefusingSession()]
    _web_session(monkeypatch, lambda: sessions.pop(0))
    api = _api()

    with pytest.raises(exceptions.ForbiddenError):
        api.web_login()
    api.web_login()
    with pytest.raises(exceptions.ForbiddenError):
        api.web_login()

    assert not api.is_rate_limited(), "refusals a working login separated added up"


@pytest.mark.parametrize(
    ("url", "is_the_login"),
    [
        ("https://www.wemportal.com/(S(abc123))/Web/Login.aspx", True),
        (
            "https://www.wemportal.com/Web/Login.aspx?ReturnUrl=%2fWeb%2fDefault.aspx",
            True,
        ),
        (
            "https://www.wemportal.com/Web/Default.aspx?x=https://www.wemportal.com/Web/Login.aspx",
            False,
        ),
    ],
)
def test_the_login_page_is_known_by_its_endpoint(url, is_the_login):
    """A cookieless session puts itself into the path, and a query can name
    the login page without being it: the endpoint decides, not a substring."""
    from custom_components.wemportal.exceptions import WebLoginRefused
    from custom_components.wemportal.scraper import WemPortalScraper

    scraper = WemPortalScraper("user@example.org", "secret", None)

    with pytest.raises(exceptions.ForbiddenError) as refused:
        scraper._check_response(FakeResponse({}, status_code=403, url=url), "page")

    assert isinstance(refused.value, WebLoginRefused) is is_the_login


@pytest.mark.parametrize(
    ("url", "is_the_login"),
    [
        ("https://www.wemportal.com/Web/Login.aspx", True),
        ("https://www.wemportal.com/(S(abc123))/Web/Login.aspx", True),
        ("https://WWW.WEMPORTAL.COM/Web/login.aspx?ReturnUrl=%2fWeb", True),
        ("https://www.wemportal.com/Web/Default.aspx", False),
        (
            "https://www.wemportal.com/Web/Default.aspx?x=https://www.wemportal.com/Web/Login.aspx",
            False,
        ),
        (None, False),
    ],
)
def test_one_rule_knows_the_login_page(url, is_the_login):
    from custom_components.wemportal.web_protocol import is_login_page

    assert is_login_page(url) is is_the_login
