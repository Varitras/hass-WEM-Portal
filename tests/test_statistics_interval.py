"""How often the energy statistics are read is the user's choice.

Hourly was fixed, and with it the energy curve in Home Assistant moved in
steps of an hour. The interval is now an option, hourly by default, and the
same API cycle that reads the readings reads the statistics when they are due.
"""

import time

from custom_components.wemportal.const import CONF_STATISTICS_INTERVAL
from custom_components.wemportal.wemportalapi import WemPortalApi


class _Answer:
    status_code = 200

    def json(self):
        return {"GroupTypeDescriptions": []}


def _api(config=None):
    """An api with one device whose statistics read records each request."""
    api = WemPortalApi("user@example.org", "secret", config=config)
    api.data = {"1234": {}}
    api.modules = {"1234": {}}
    api.requests = []

    def make_api_call(url, **_kwargs):
        api.requests.append(url)
        return _Answer()

    api.make_api_call = make_api_call
    return api


def _read_after(api, seconds):
    """Ask for the statistics `seconds` after the last read."""
    api.last_statistics_fetch = time.monotonic() - seconds
    api.requests.clear()
    api.get_statistics(enabled_devices=["1234"])
    return bool(api.requests)


def test_statistics_are_read_again_once_the_chosen_interval_has_passed():
    api = _api({CONF_STATISTICS_INTERVAL: 600})

    assert not _read_after(api, 590), "read before the chosen interval was over"
    assert _read_after(api, 610), "not read once the chosen interval was over"


def test_statistics_are_read_hourly_without_the_option():
    api = _api()

    assert not _read_after(api, 3590)
    assert _read_after(api, 3610)


def test_a_stored_interval_below_the_floor_is_raised_to_it():
    """The form clamps what is typed now; storage keeps what an older form,
    or a hand edit, put there."""
    api = _api({CONF_STATISTICS_INTERVAL: 5})

    assert not _read_after(api, 50)
    assert _read_after(api, 61)


def test_a_failed_read_retries_no_later_than_the_chosen_interval():
    """A failure is retried sooner than a full hour; with a shorter interval
    than that retry, the interval itself is the sooner one."""
    api = _api({CONF_STATISTICS_INTERVAL: 300})

    def failing_call(url, **_kwargs):
        api.requests.append(url)
        raise RuntimeError("portal unavailable")

    api.make_api_call = failing_call
    api.get_statistics(enabled_devices=["1234"])

    assert time.monotonic() - api.last_statistics_fetch < 5, (
        "a failure moved the next read further away than the interval"
    )
