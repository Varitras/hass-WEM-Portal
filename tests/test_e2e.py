"""End-to-end tests against a real Home Assistant instance.

These exercise the parts that only exist once Home Assistant itself is
driving the integration: entry setup/unload, the schema migration, the
config/options/reauth flows through the real flow manager, and the expert
service registration. Everything below the flow layer (portal HTTP) is
mocked - the point here is the Home Assistant contract, not the scraper.

Marked `e2e` because each test boots a full Home Assistant instance; the
everyday run deselects them (see pytest.ini), CI runs them with `-m ""`.
"""

import asyncio
import logging
import threading
from datetime import UTC, datetime, timedelta

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    CONF_PASSWORD,
    CONF_SCAN_INTERVAL,
    CONF_USERNAME,
    STATE_UNAVAILABLE,
)
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.util import dt as dt_util
from tests.ha_helpers import MockConfigEntry

from custom_components.wemportal import expert_number, expert_options, expert_writer
from custom_components.wemportal.models import ModuleRef, Reading
from custom_components.wemportal.const import (
    CONF_EXPERT_AUTO_POLL,
    CONF_EXPERT_MODULE_ARG,
    CONF_EXPERT_POLL_INTERVAL,
    CONF_EXPERT_SLOT_ID_TEMPLATE,
    CONF_EXPERT_SLOT_NAME_TEMPLATE,
    CONF_EXPERT_WRITE,
    CONF_LANGUAGE,
    CONF_MODE,
    CONF_SCAN_INTERVAL_API,
    CONF_STATISTICS_INTERVAL,
    DOMAIN,
    MAX_INTERVAL_SECONDS,
    MIN_EXPERT_POLL_INTERVAL_MINUTES,
    MIN_SCAN_INTERVAL_API_SECONDS,
    MIN_SCAN_INTERVAL_SECONDS,
    PLATFORMS,
)
from custom_components.wemportal.exceptions import (
    AuthError,
    ForbiddenError,
    ParameterWriteError,
)
from custom_components.wemportal.wemportalapi import WemPortalApi
from custom_components.wemportal import SERVICE_SET_EXPERT_PARAMETER
from custom_components.wemportal.migration import get_wemportal_unique_id

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(120)]

# Placeholder entityvalue IDs. Real ones are installation-specific and must
# never appear in the repository - these only need to satisfy the format
# check (hex, >= MIN_EXPERT_ENTITYVALUE_LENGTH).
EV_A = "a" * 36
EV_B = "b" * 36

USER = "user@example.org"

BASE_DATA = {CONF_USERNAME: USER, CONF_PASSWORD: "secret"}
BASE_OPTIONS = {
    CONF_SCAN_INTERVAL: 1800,
    CONF_SCAN_INTERVAL_API: 300,
    CONF_LANGUAGE: "en",
    CONF_MODE: "api",
}


def _fake_data():
    """One device with one sensor data point, in the shape fetch_data() returns.

    Built per call: the coordinator publishes what the stub returns as its
    live data, and tests write rows into it."""
    return {
        "1234": {
            "Outside temperature": Reading(
                value=12.5,
                unit="°C",
                platform="sensor",
                friendly_name="Outside temperature",
                parameter_id="P1",
            )
        }
    }


@pytest.fixture(autouse=True)
def _enable_custom_integrations(enable_custom_integrations):
    """Without this Home Assistant refuses to load a custom integration."""
    yield


@pytest.fixture(autouse=True)
def _mock_portal(monkeypatch):
    """Keep every test off the real portal.

    Patching the API's outward-facing methods (rather than replacing the
    whole class) keeps the real WemPortalApi object in play, so the
    coordinator, the entity platforms and the unload path all run against
    the production types.
    """
    monkeypatch.setattr(
        WemPortalApi, "fetch_data", lambda self, *_args, **_kwargs: _fake_data()
    )
    monkeypatch.setattr(WemPortalApi, "api_login", lambda self, *_args, **_kwargs: None)
    monkeypatch.setattr(WemPortalApi, "web_login", lambda self, *_args, **_kwargs: None)

    # The EXPERT client must be blocked too. It uses curl_cffi, which is not
    # covered by the socket guard, so an expert path reached during a test
    # really did contact wemportal.com - a failed login against a live
    # third-party service, on every run. Every network entry point is stubbed
    # here; tests that need specific behaviour override these.
    def _no_network(*_args, **_kwargs):
        raise AssertionError(
            "a test reached the real portal - stub the expert client instead"
        )

    monkeypatch.setattr(expert_writer.WemPortalExpertClient, "_login", _no_network)
    monkeypatch.setattr(expert_writer.WemPortalExpertClient, "_full_login", _no_network)
    monkeypatch.setattr(
        expert_writer.WemPortalExpertClient, "read_many", lambda self, ids: {}
    )
    monkeypatch.setattr(
        expert_writer.WemPortalExpertClient, "write_parameter", _no_network
    )
    monkeypatch.setattr(
        expert_writer.WemPortalExpertClient, "list_modules", _no_network
    )
    monkeypatch.setattr(expert_writer.WemPortalExpertClient, "discover", _no_network)


def _entry(hass, options=None, version=2):
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=USER,
        data=BASE_DATA,
        options={**BASE_OPTIONS, **(options or {})},
        version=version,
    )
    entry.add_to_hass(hass)
    return entry


async def _setup(hass, entry):
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


# --- setup / unload ---------------------------------------------------


def test_every_cycle_of_the_portal_stub_hands_out_its_own_rows():
    """The stub handed out one module-level dict as the live coordinator data,
    so rows a test wrote into it were there at the next test's setup - which
    one depended on how the workers split the run."""
    api = WemPortalApi(USER, "secret")
    first = api.fetch_data()
    first["1234"]["Late-Parameter"] = Reading(value=1.0, platform="sensor")

    assert "Late-Parameter" not in api.fetch_data()["1234"], (
        "a row written into one cycle's data reached the next"
    )


async def test_setup_creates_entities_and_devices(hass):
    """A full setup must produce a live sensor state and the hub + child
    device, i.e. the coordinator data actually reaches the entity layer."""
    entry = await _setup(hass, _entry(hass))

    assert entry.state is ConfigEntryState.LOADED

    states = [
        state
        for state in hass.states.async_all("sensor")
        if "outside_temperature" in state.entity_id
    ]
    assert states, "no sensor entity was created from the coordinator data"
    assert states[0].state == "12.5"

    from homeassistant.helpers import device_registry

    dr = device_registry.async_get(hass)
    identifiers = {
        ident
        for device in device_registry.async_entries_for_config_entry(dr, entry.entry_id)
        for ident in device.identifiers
    }
    assert (DOMAIN, entry.entry_id) in identifiers, "hub device missing"
    assert (DOMAIN, f"{entry.entry_id}:1234") in identifiers, "child device missing"


async def test_child_devices_link_to_the_hub_by_registry_id(hass):
    """The hub link is a registry id, not a tuple Home Assistant resolves.

    via_device_id replaced the deprecated via_device tuple and wants the hub's
    registry id at DeviceInfo time. Asserted on the OUTCOME - the child's
    via_device_id equals the hub's id - so that a broken link, whatever broke
    it, shows up here as None.
    """
    from homeassistant.helpers import device_registry

    from custom_components.wemportal.utils import device_identifier

    entry = await _setup(hass, _entry(hass))
    registry = device_registry.async_get(hass)
    hub = registry.async_get_device_by_identifier(
        (DOMAIN, entry.entry_id), entry.entry_id
    )
    child = registry.async_get_device_by_identifier(
        device_identifier(entry.entry_id, "1234"), entry.entry_id
    )

    assert hub is not None and child is not None
    assert child.via_device_id == hub.id
    # The id setup kept is the real hub's, not a stale or foreign one.
    assert entry.runtime_data.hub_device_id == hub.id


def _lines_naming_the_login(caplog) -> list[str]:
    """Every captured line, from any logger, that names the login - also in
    the slug form Home Assistant builds entity ids from."""
    from homeassistant.util import slugify

    forms = (USER, slugify(USER))
    return [
        f"{record.name}: {record.getMessage()}"
        for record in caplog.records
        if any(form in record.getMessage() for form in forms)
    ]


async def test_a_restart_does_not_log_the_login(hass, caplog):
    """The hub device is named after the entry's title, which was the login -
    an email address - and every setup after the first listed the devices by
    name at info level. A log pasted into an issue published the address."""
    entry = await _setup(hass, _entry(hass))
    caplog.clear()

    with caplog.at_level(logging.DEBUG):
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()

    assert caplog.records, "precondition: the reload logged nothing to look at"
    assert not _lines_naming_the_login(caplog)


async def test_a_setup_retry_does_not_log_the_login(hass, caplog, monkeypatch):
    """Home Assistant names the entry by its title when a setup has to be
    retried - and a first login turned away after a restart is ordinary for
    this portal. With the login as the title, that line carried it."""

    def turned_away(self, *_args, **_kwargs):
        raise ForbiddenError("HTTP 403, no status or message")

    monkeypatch.setattr(WemPortalApi, "fetch_data", turned_away)
    entry = _entry(hass)

    with caplog.at_level(logging.DEBUG):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert not _lines_naming_the_login(caplog)


async def test_an_entry_named_after_its_login_is_renamed(hass):
    """The title every entry used to get. One the user gave a name of their
    own keeps it."""
    named_after_the_login = await _setup(hass, _entry(hass))
    renamed_by_the_user = MockConfigEntry(
        domain=DOMAIN,
        title="Heating at home",
        data={CONF_USERNAME: "other@example.org", CONF_PASSWORD: "pw"},
        options=BASE_OPTIONS,
        version=2,
    )
    renamed_by_the_user.add_to_hass(hass)
    await _setup(hass, renamed_by_the_user)

    assert named_after_the_login.title == "WEM Portal"
    assert renamed_by_the_user.title == "Heating at home"


async def test_a_second_account_is_numbered_not_named_after_its_login(hass):
    """Two accounts, two entries - told apart by a number rather than by the
    address, which is what used to tell them apart."""
    first = await _setup(hass, _entry(hass))
    second = MockConfigEntry(
        domain=DOMAIN,
        title="other@example.org",
        data={CONF_USERNAME: "other@example.org", CONF_PASSWORD: "pw"},
        options=BASE_OPTIONS,
        version=2,
    )
    second.add_to_hass(hass)
    await _setup(hass, second)

    assert (first.title, second.title) == ("WEM Portal", "WEM Portal 2")


async def test_unload_cleans_up(hass):
    """Unload must release the entry store; a leftover would make a later
    reload operate on a stale api/coordinator."""
    entry = await _setup(hass, _entry(hass))

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.NOT_LOADED
    assert not hasattr(entry, "runtime_data")


async def test_the_very_first_cycle_writes_what_it_discovered(
    hass, hass_storage, monkeypatch
):
    """The setup cycle is the one that discovers everything, and it was the
    one cycle barred from writing any of it down.

    runtime_data is published AFTER the first refresh returns, and the guard
    that keeps a cycle from writing for an entry that is gone reads exactly
    that - so during setup it said "not mine" and skipped the save. The two
    repairs cancelled out: keeping the progress of a cycle that ran out of
    time is worth nothing if the FIRST cycle never saves at all.

    Every other test here starts after setup, which is why none of them
    could see it.
    """

    def discovering(self, *_args, **_kwargs):
        # What the setup cycle finds: the module list the cache exists for.
        self.modules = {"1234": {(0, 1): {"Name": "Heat pump", "parameters": {}}}}
        return {"1234": {"Outside temperature": _sensor()}}

    monkeypatch.setattr(WemPortalApi, "fetch_data", discovering)
    entry = await _setup(hass, _entry(hass))

    assert f"{DOMAIN}_{entry.entry_id}_modules" in hass_storage, (
        "the setup cycle discovered the modules and wrote none of them down"
    )


async def test_a_cycle_that_ran_out_of_time_still_keeps_what_it_discovered(
    hass, hass_storage, monkeypatch
):
    """Discovery is the slow, rate-limited part: five seconds and at least
    one request per module, and a cycle that runs out of time is stopped
    where it stands.

    What it had found by then lives in memory and was written to disk only by
    a cycle that finished. An installation with enough modules to exhaust the
    budget every time therefore never persisted any of it - and started from
    nothing after each restart, spending the same requests again against a
    portal that counts them per IP.
    """
    from custom_components.wemportal.exceptions import PollDeadlineExceeded

    entry = await _setup(hass, _entry(hass))
    coordinator = entry.runtime_data.coordinator
    modules_key = f"{DOMAIN}_{entry.entry_id}_modules"
    hass_storage.pop(modules_key, None)

    def stopped_halfway(self, *_args, **_kwargs):
        # What the cycle had discovered before its budget ran out.
        self.modules = {"1234": {(0, 1): {"Name": "Heat pump", "parameters": {}}}}
        raise PollDeadlineExceeded("no time left for the remaining modules")

    monkeypatch.setattr(WemPortalApi, "fetch_data", stopped_halfway)

    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert modules_key in hass_storage, (
        "the modules found before the deadline were discovered again next time"
    )


async def test_a_poll_that_outlives_the_entry_does_not_rebuild_its_stores(
    hass, hass_storage
):
    """A cycle runs in an executor thread and cannot be cancelled.

    So a removal that lands mid-cycle deletes the stores, and the tail of
    that cycle - which finishes on the event loop afterwards - writes them
    straight back. What is left is a module cache and a device id in
    .storage belonging to an entry that no longer exists, kept for good and
    handed to the next entry that happens to reuse the id.
    """
    entry = await _setup(hass, _entry(hass))
    coordinator = entry.runtime_data.coordinator
    modules_key = f"{DOMAIN}_{entry.entry_id}_modules"
    scraper_key = f"{DOMAIN}_{entry.entry_id}_scraper_device"
    statistics_key = f"{DOMAIN}_{entry.entry_id}_statistics"
    coordinator.api.modules = {"1234": {(0, 1): {"Name": "Heat pump"}}}

    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert modules_key not in hass_storage, "the removal itself did not clean up"

    # The tail of the cycle that was still running, arriving now.
    coordinator.api.restore_statistics_cycles(SAVED_CYCLES)
    await coordinator._async_save_modules_cache()
    await coordinator._async_save_scraper_device_id()
    await coordinator._async_save_statistics_cycles()

    assert modules_key not in hass_storage, (
        "a cycle outliving its entry wrote the module cache back"
    )
    assert scraper_key not in hass_storage, (
        "a cycle outliving its entry wrote the scraper device id back"
    )
    assert statistics_key not in hass_storage, (
        "a cycle outliving its entry wrote the day cycles back"
    )


async def test_a_poll_finishing_during_the_unload_does_not_write(hass, hass_storage):
    """The gate has to hold from the START of the teardown, not from its end.

    The test above arrives after the removal has finished, which is the easy
    half: by then runtime_data is gone. During the unload it is still there
    and still holds this very coordinator, so the identity check alone said
    yes - and the save it lets through is asynchronous, so it can land after
    the stores have been deleted or after a reload has published new ones.
    `unloading` is set at the very top of async_unload_entry for exactly this
    window.
    """
    entry = await _setup(hass, _entry(hass))
    coordinator = entry.runtime_data.coordinator
    modules_key = f"{DOMAIN}_{entry.entry_id}_modules"
    statistics_key = f"{DOMAIN}_{entry.entry_id}_statistics"
    hass_storage.pop(modules_key, None)
    hass_storage.pop(statistics_key, None)
    coordinator.api.modules = {"1234": {(0, 1): {"Name": "Heat pump"}}}
    coordinator.api.restore_statistics_cycles(SAVED_CYCLES)
    # Exactly what async_unload_entry does before the platforms come down.
    entry.runtime_data.begin_unload()

    await coordinator._async_save_modules_cache()
    await coordinator._async_save_statistics_cycles()

    assert modules_key not in hass_storage, (
        "a cycle finishing mid-teardown wrote a store the unload is taking down"
    )
    assert statistics_key not in hass_storage, (
        "a cycle finishing mid-teardown wrote the day cycles the unload is taking down"
    )


async def test_a_coordinator_unloaded_once_does_not_own_the_next_setup(
    hass, hass_storage
):
    """After an unload the entry carries no store, and the gate read that as
    "still setting up" - which the entry is, for the NEXT coordinator, while
    a tail of the old one wrote its module cache for a setup it is no part
    of."""
    entry = await _setup(hass, _entry(hass))
    old = entry.runtime_data.coordinator
    old.api.modules = {"1234": {(0, 1): {"Name": "Heat pump", "parameters": {}}}}
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    modules_key = f"{DOMAIN}_{entry.entry_id}_modules"
    statistics_key = f"{DOMAIN}_{entry.entry_id}_statistics"
    hass_storage.pop(modules_key, None)
    hass_storage.pop(statistics_key, None)
    old.api.restore_statistics_cycles(SAVED_CYCLES)
    entry.mock_state(hass, ConfigEntryState.SETUP_IN_PROGRESS)

    await old._async_save_modules_cache()
    await old._async_save_statistics_cycles()
    await hass.async_block_till_done()

    assert modules_key not in hass_storage, (
        "a coordinator already unloaded wrote into the next setup"
    )
    assert statistics_key not in hass_storage, (
        "a coordinator already unloaded wrote its day cycles into the next setup"
    )


async def _a_poll_that_outlives_its_unload(hass, monkeypatch, outcome, auth_streak=0):
    """Unload the entry while a refresh is still in its worker thread, then let
    the refresh finish with `outcome` - the order a disable or reload meets
    when it lands mid-cycle. Returns the entry and the refresh's exception."""
    entry = await _setup(hass, _entry(hass))
    coordinator = entry.runtime_data.coordinator
    coordinator.num_auth_failed = auth_streak
    started = threading.Event()
    release = threading.Event()

    def slow_fetch(self, *_args, **_kwargs):
        started.set()
        release.wait(10)
        raise outcome

    monkeypatch.setattr(WemPortalApi, "fetch_data", slow_fetch)
    refresh = hass.async_create_task(coordinator._update_within_timeout(None))
    await hass.async_add_executor_job(started.wait, 10)

    assert await hass.config_entries.async_unload(entry.entry_id)
    release.set()
    with pytest.raises(Exception) as raised:
        await refresh
    return entry, raised.value


async def test_a_poll_outliving_its_unload_raises_no_repair_issue(hass, monkeypatch):
    """The unload deletes the entry's repair issues, and the in-flight cycle's
    tail put them straight back: a disabled entry then showed a rate-limit
    report nothing could ever re-check or withdraw."""
    from homeassistant.helpers import issue_registry

    from custom_components.wemportal.coordinator import (
        RATE_LIMIT_ISSUE,
        WEB_SCRAPE_ISSUE,
    )
    from custom_components.wemportal.exceptions import WemPortalError

    monkeypatch.setattr(WemPortalApi, "is_rate_limited", lambda self: True)
    monkeypatch.setattr(
        WemPortalApi, "web_scrape_is_failing", lambda self, *_args: True
    )

    entry, _ = await _a_poll_that_outlives_its_unload(
        hass, monkeypatch, WemPortalError("portal refused")
    )

    issues = issue_registry.async_get(hass).issues
    for name in (RATE_LIMIT_ISSUE, WEB_SCRAPE_ISSUE):
        assert (DOMAIN, f"{entry.entry_id}_{name}") not in issues, (
            f"a cycle finishing after the unload raised {name} again"
        )


async def test_a_poll_outliving_its_unload_keeps_the_auth_streak_cleared(
    hass, monkeypatch
):
    """The unload clears the account's auth streak, and the cycle still in
    flight wrote its own count back - one login page after the reload then
    reached the threshold. As the third failure it even asked the torn-down
    entry for a reauth."""
    from custom_components.wemportal.const import AUTH_ERROR_ESCALATION_THRESHOLD
    from custom_components.wemportal.models import account_state

    _, raised = await _a_poll_that_outlives_its_unload(
        hass,
        monkeypatch,
        AuthError("login page"),
        auth_streak=AUTH_ERROR_ESCALATION_THRESHOLD - 1,
    )

    assert account_state(USER).auth_failures == 0, (
        "a cycle finishing after the unload wrote its auth streak back"
    )
    assert type(raised).__name__ == "UpdateFailed", (
        f"a torn-down entry escalated its last auth failure: {raised!r}"
    )


def _prepare_module_cache_save(coordinator, slow_disk):
    """A module-cache save on the (slow) disk, holding the store lock."""
    coordinator.api.modules = {"1234": {(0, 1): {"Name": "Heat pump"}}}
    coordinator._saved_modules_snapshot = None
    coordinator._modules_store.async_save = slow_disk
    return coordinator._async_save_modules_cache()


def _prepare_scraper_id_save(coordinator, slow_disk):
    """A scraper-device-id save on the (slow) disk, holding the store lock -
    the second writer the barrier has to cover, not only the module cache."""
    coordinator.api.scraper_device_id = "device-42"
    coordinator._saved_scraper_device_id = None
    coordinator._scraper_device_store.async_save = slow_disk
    return coordinator._async_save_scraper_device_id()


def _prepare_statistics_save(coordinator, slow_disk):
    """A day-cycles save on the (slow) disk, holding the store lock - the
    third writer the barrier has to cover."""
    coordinator.api.restore_statistics_cycles(SAVED_CYCLES)
    coordinator._saved_statistics = None
    coordinator._statistics_store.async_save = slow_disk
    return coordinator._async_save_statistics_cycles()


@pytest.mark.parametrize(
    "prepare_save",
    [_prepare_module_cache_save, _prepare_scraper_id_save, _prepare_statistics_save],
    ids=["module-cache", "scraper-device-id", "statistics-day-cycles"],
)
async def test_a_store_write_in_flight_blocks_the_unload_gate(hass, prepare_save):
    """The gate the unload awaits must not return while a save holds the lock.

    A save that had already passed the "may I start" gate is on the disk with
    `_store_writes` held. async_wait_for_store_writes - what the unload awaits
    before it tears the entry down - has to block there, or the write finishes
    after the removal that deletes those stores, or the reload that replaced
    them, and lands on top of either.

    BOTH persisted stores go through the same locked helper, so both are run
    here: the module cache AND the scraper device id. The order check this
    replaced covered only the module cache - and only by chance, reading the
    right answer when the unload happened to run long, which is how the
    matching mutation survived a full run while passing in isolation.

    Asserted as the gate's OWN state, not as a race between two tasks: with a
    free lock the gate returns within a single loop step (the acquire does not
    yield), so a gate that is still pending after one step is one the lock held
    back.
    """
    entry = await _setup(hass, _entry(hass))
    coordinator = entry.runtime_data.coordinator
    let_the_disk_answer = asyncio.Event()

    # The REAL save path, with only the disk held up. Holding `_store_writes`
    # here instead would be the test taking the lock the production code is
    # supposed to take - it would pass with the `async with` deleted.
    async def slow_disk(_data):
        await let_the_disk_answer.wait()

    writing = hass.async_create_task(prepare_save(coordinator, slow_disk))
    await asyncio.sleep(0)  # the save takes the lock and blocks on the disk

    waiting = hass.async_create_task(coordinator.async_wait_for_store_writes())
    await asyncio.sleep(0)
    assert not waiting.done(), (
        "the store-write gate returned while a save still held the lock, so "
        "the unload that awaits it can be overtaken by a removal or a reload"
    )

    let_the_disk_answer.set()
    await waiting  # the save released the lock, so the gate returns now
    await writing


async def test_the_unload_awaits_the_store_write_gate(hass):
    """async_unload_entry must go through async_wait_for_store_writes.

    The gate decides whether a save may START; a save already past it runs on
    asynchronously and is still on the disk. Skipping the wait lets the
    teardown - and the removal or reload after it - overtake that write.

    Proven by watching the call, not by a timing race: mutation or not, the
    unload has to await the gate.
    """
    entry = await _setup(hass, _entry(hass))
    coordinator = entry.runtime_data.coordinator

    gate_awaited = False
    real_gate = coordinator.async_wait_for_store_writes

    async def watched_gate():
        nonlocal gate_awaited
        gate_awaited = True
        await real_gate()

    coordinator.async_wait_for_store_writes = watched_gate
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert gate_awaited, (
        "the unload tore the entry down without awaiting the store-write gate"
    )


async def test_unloading_one_of_two_entries_keeps_the_shared_auth_streak(hass):
    """The auth streak is the account's, and two entries can share an account.

    A legacy duplicate entry of the same account is deliberately still allowed
    to load. Unloading one of them cleared the streak the OTHER one is still
    counting - and the removal logic that protects the rest of the account
    state runs afterwards, so by the time it decides to keep it, the counter
    is already zero. The next login page the portal hands out was then the
    first in a row rather than the fourth, and the reauth dialog moved back
    out of reach.
    """
    from custom_components.wemportal.models import account_state

    kept = _entry(hass)
    unloaded = await _setup(hass, _entry(hass))
    assert kept.data[CONF_USERNAME] == unloaded.data[CONF_USERNAME], (
        "the two entries have to be the same account for this to mean anything"
    )
    account_state(unloaded.data[CONF_USERNAME]).auth_failures = 2

    assert await hass.config_entries.async_unload(unloaded.entry_id)
    await hass.async_block_till_done()

    assert account_state(kept.data[CONF_USERNAME]).auth_failures == 2, (
        "unloading one entry cleared the streak the other one is counting"
    )


async def test_removing_the_entry_deletes_its_stores_and_account_memory(
    hass, hass_storage
):
    """Removal must take everything the entry left behind with it.

    Neither store was ever deleted, so a removed (or re-added) entry left
    its module cache and scraper device id in .storage forever; the account
    state kept the removed account's memory; and a repair issue raised for
    the entry stayed in the dashboard with no integration behind it.
    """
    from homeassistant.helpers import issue_registry

    from custom_components.wemportal.models import account_state

    entry = await _setup(hass, _entry(hass))
    modules_key = f"{DOMAIN}_{entry.entry_id}_modules"
    scraper_key = f"{DOMAIN}_{entry.entry_id}_scraper_device"
    statistics_key = f"{DOMAIN}_{entry.entry_id}_statistics"
    hass_storage[modules_key] = {"version": 1, "key": modules_key, "data": {}}
    hass_storage[statistics_key] = {"version": 1, "key": statistics_key, "data": {}}
    hass_storage[scraper_key] = {"version": 1, "key": scraper_key, "data": "1234"}
    # Remembered state that a plain unload deliberately KEEPS (unlike the
    # auth streak, which unload already clears - asserting on that would
    # pass without any removal logic at all).
    account_state(USER).duplicate_rows_reported.add("some row")
    issue_registry.async_create_issue(
        hass,
        DOMAIN,
        f"{entry.entry_id}_rate_limited",
        is_fixable=False,
        severity=issue_registry.IssueSeverity.WARNING,
        translation_key="rate_limited",
    )

    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()

    assert modules_key not in hass_storage, "the module cache survived removal"
    assert scraper_key not in hass_storage, "the scraper device id survived removal"
    assert statistics_key not in hass_storage, "the day cycles survived removal"
    assert "some row" not in account_state(USER).duplicate_rows_reported, (
        "the removed account's memory was kept"
    )
    assert (
        DOMAIN,
        f"{entry.entry_id}_rate_limited",
    ) not in issue_registry.async_get(hass).issues, (
        "a repair issue outlived the entry it belongs to"
    )


SAVED_CYCLES = {
    "1234-Energy_2": {
        "day": "2026-10-06",
        "started": "2026-10-06T10:10:00+02:00",
        "value": 0.4,
        "fell_at": None,
        "closing": None,
    }
}


def _answering_statistics(monkeypatch, answer):
    """Let every cycle read the statistics group in `answer` (a dict holding
    the portal's response) through the real statistics path."""

    def fetch(self, *_args, **_kwargs):
        self.data.setdefault("1234", {})
        self._store_statistics_group("1234", 2, "Hot Water", answer)
        data = _fake_data()
        data["1234"].update(self.data["1234"])
        return data

    monkeypatch.setattr(WemPortalApi, "fetch_data", fetch)


def _energy_state(hass):
    return next(
        state
        for state in hass.states.async_all("sensor")
        if "last_reset" in state.attributes
    )


@pytest.mark.parametrize("unit", ["kWh", None])
async def test_a_reload_across_the_day_change_starts_with_the_final_value(
    hass, monkeypatch, freezer, unit
):
    """The statistics sensors come back after the reload's first read, so the
    old day's final value has to be their first state - and stay that value
    when the answer brings no unit and the last state's one is restored."""
    freezer.move_to("2026-10-06T21:00:00+00:00")
    answer = {"Unit": "kWh", "Values": [{"Date": "2026-10-06T00:00:00", "Value": 86.6}]}
    _answering_statistics(monkeypatch, answer)
    entry = await _setup(hass, _entry(hass))
    first_day = _energy_state(hass)
    assert first_day.state == "86.6"
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    freezer.move_to("2026-10-06T23:30:00+00:00")
    answer["Unit"] = unit
    answer["Values"] = [
        {"Date": "2026-10-06T00:00:00", "Value": 86.8},
        {"Date": "2026-10-07T00:00:00", "Value": 0.3},
    ]
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    reopened = _energy_state(hass)
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()
    new_day = _energy_state(hass)

    assert (reopened.state, reopened.attributes["last_reset"]) == (
        "86.8",
        first_day.attributes["last_reset"],
    ), "the old day's last 0.2 kWh were lost across the reload"
    assert new_day.state == "0.3"
    assert new_day.attributes["last_reset"] != first_day.attributes["last_reset"]


async def test_the_day_cycles_a_restart_finds_are_the_ones_saved(hass, hass_storage):
    """Without them the first read after a restart starts the day at midnight
    again, and a cycle begun by a reset is counted a second time."""
    entry = _entry(hass)
    key = f"{DOMAIN}_{entry.entry_id}_statistics"
    hass_storage[key] = {"version": 1, "key": key, "data": SAVED_CYCLES}

    await _setup(hass, entry)

    api = entry.runtime_data.coordinator.api
    assert api.statistics_cycles_snapshot() == SAVED_CYCLES


async def test_the_day_cycles_are_saved_before_their_readings_are_shown(
    hass, hass_storage
):
    """Saved after the listeners, a crash in between leaves a restart with a
    cycle older than what Home Assistant was shown - a cycle change backwards
    to it, counted from zero."""
    entry = await _setup(hass, _entry(hass))
    coordinator = entry.runtime_data.coordinator
    key = f"{DOMAIN}_{entry.entry_id}_statistics"
    coordinator.api.restore_statistics_cycles(SAVED_CYCLES)
    seen_when_shown = []
    coordinator.async_add_listener(
        lambda: seen_when_shown.append(hass_storage.get(key, {}).get("data"))
    )

    await coordinator.async_refresh()

    assert seen_when_shown and seen_when_shown[0] == SAVED_CYCLES


async def test_a_failed_save_of_the_day_cycles_is_a_warning(hass, caplog):
    entry = await _setup(hass, _entry(hass))
    coordinator = entry.runtime_data.coordinator
    coordinator.api.restore_statistics_cycles(SAVED_CYCLES)

    async def refuse(_data):
        raise OSError("disk full")

    coordinator._statistics_store.async_save = refuse
    with caplog.at_level(logging.WARNING):
        await coordinator.async_refresh()

    assert "day cycles" in caplog.text


async def test_an_unreadable_day_cycles_file_is_left_as_it_is(
    hass, hass_storage, caplog
):
    """Saved over after a failed read, the cycles it holds are replaced by
    ones beginning at midnight again - and a cycle begun by a reset counts
    twice. Left alone, the next start reads them."""
    from unittest.mock import patch as mock_patch

    from homeassistant.helpers.storage import Store

    entry = _entry(hass)
    key = f"{DOMAIN}_{entry.entry_id}_statistics"
    hass_storage[key] = {"version": 1, "key": key, "data": SAVED_CYCLES}
    real_load = Store.async_load

    async def unreadable_cycles(store):
        if store.key == key:
            raise OSError("read error")
        return await real_load(store)

    with (
        mock_patch.object(Store, "async_load", unreadable_cycles),
        caplog.at_level(logging.WARNING),
    ):
        await _setup(hass, entry)
        entry.runtime_data.coordinator.api.restore_statistics_cycles(
            {"1234-Energy_9": SAVED_CYCLES["1234-Energy_2"]}
        )
        await entry.runtime_data.coordinator.async_refresh()

    assert "day cycles" in caplog.text
    assert hass_storage[key]["data"] == SAVED_CYCLES, (
        "the cycles that could not be read were saved over"
    )


async def test_a_reload_drops_expert_entities_whose_slot_is_gone(hass):
    """Clearing a slot must clear its registry entry on the next (re)load.

    The unique_id of a cleared slot was never offered again, so its registry
    entry sat in the dashboard as a permanently unavailable number - one more
    per cleared slot.
    """
    from homeassistant.helpers import entity_registry

    digest_kept = expert_options.entityvalue_digest(EV_A)
    digest_gone = expert_options.entityvalue_digest(EV_B)
    entry = _entry(
        hass,
        {CONF_EXPERT_WRITE: True, CONF_EXPERT_SLOT_ID_TEMPLATE % 1: EV_A},
    )
    registry = entity_registry.async_get(hass)
    registry.async_get_or_create(
        "number",
        DOMAIN,
        f"{entry.entry_id}:expert:{digest_gone}",
        config_entry=entry,
    )

    await _setup(hass, entry)

    assert (
        registry.async_get_entity_id(
            "number", DOMAIN, f"{entry.entry_id}:expert:{digest_gone}"
        )
        is None
    ), "the cleared slot's entity stayed registered"
    assert (
        registry.async_get_entity_id(
            "number", DOMAIN, f"{entry.entry_id}:expert:{digest_kept}"
        )
        is not None
    ), "the configured slot's entity was removed with the ghost"


async def test_an_unnamed_slot_moved_off_its_raw_id_keeps_its_translated_name(
    hass, caplog
):
    """The move to the digest unique_id logged `entity.name` before the entity
    was added - before Home Assistant can resolve the name of a slot that is
    named by its translation."""
    from homeassistant.helpers import entity_registry

    hass.config.language = "de"
    entry = _entry(hass, _expert_options())
    registry = entity_registry.async_get(hass)
    old = registry.async_get_or_create(
        "number", DOMAIN, f"{entry.entry_id}:expert:{EV_A}", config_entry=entry
    )

    await _setup(hass, entry)

    digest = expert_options.entityvalue_digest(EV_A)
    assert (
        registry.async_get_entity_id(
            "number", DOMAIN, f"{entry.entry_id}:expert:{digest}"
        )
        == old.entity_id
    ), "the raw-id entity was not moved onto the digest"
    friendly_name = hass.states.get(old.entity_id).attributes["friendly_name"]
    assert friendly_name.endswith("Fachmann-Parameter 1"), friendly_name
    assert "UndefinedType" not in caplog.text


async def test_disabling_expert_write_drops_its_registry_entries(hass):
    """With the option off there are no expert entities, so entries under the
    expert unique_id prefix are ghosts - and ONLY those may go: an entity of
    another platform under this entry must stay untouched."""
    from homeassistant.helpers import entity_registry

    entry = _entry(hass)
    registry = entity_registry.async_get(hass)
    registry.async_get_or_create(
        "number",
        DOMAIN,
        f"{entry.entry_id}:expert:{expert_options.entityvalue_digest(EV_A)}",
        config_entry=entry,
    )
    bystander = registry.async_get_or_create(
        "number",
        DOMAIN,
        f"{entry.entry_id}:1234:Some plain number",
        config_entry=entry,
    )

    await _setup(hass, entry)

    assert (
        registry.async_get_entity_id(
            "number",
            DOMAIN,
            f"{entry.entry_id}:expert:{expert_options.entityvalue_digest(EV_A)}",
        )
        is None
    ), "a ghost expert entity survived disabling the option"
    assert registry.async_get_entity_id("number", DOMAIN, bystander.unique_id), (
        "the cleanup removed an entity outside the expert prefix"
    )


async def test_a_web_half_that_stopped_working_becomes_a_repair_issue(
    hass, monkeypatch
):
    """In `both` mode the scrape failing must not cost the api readings, so
    it is swallowed - and with it every trace that half the integration
    stopped working.

    Nothing propagates to the coordinator, its counters are reset by each
    successful api cycle, and the warning comes only on an actual attempt -
    which grows further apart with each failure. On a fresh `both` setup
    there are no scraped entities either, so nothing goes unknown and no
    ageing warning appears. The whole thing looks healthy.

    Asked of the STATE, like the rate limit beside it, and at the same
    threshold that stops presenting the scraped values as current - so the
    report appears exactly when they cease to be trustworthy.
    """
    from homeassistant.helpers import issue_registry

    from custom_components.wemportal.wemportalapi import (
        SCRAPE_FAILURES_BEFORE_VALUES_ARE_STALE,
    )

    entry = await _setup(hass, _entry(hass, {**BASE_OPTIONS, CONF_MODE: "both"}))
    issue_id = f"{entry.entry_id}_web_scrape_failing"
    registry = issue_registry.async_get(hass)
    coordinator = entry.runtime_data.coordinator

    coordinator.api.spider_retry_count = SCRAPE_FAILURES_BEFORE_VALUES_ARE_STALE
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert (DOMAIN, issue_id) in registry.issues, (
        "the web half stopped delivering and nothing said so"
    )

    coordinator.api.spider_retry_count = 0
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert (DOMAIN, issue_id) not in registry.issues, (
        "the report outlived the failure it reports on"
    )


async def test_a_rate_limit_becomes_a_repair_issue_until_the_block_lapses(
    hass, monkeypatch
):
    """A 403 cooldown pauses ALL polling for a long time - the one state the
    user WILL notice and cannot see the reason for anywhere but the log.

    The 403 sets the backoff AND raises, exactly as the transport does, and
    what ends the report is the backoff lapsing - not merely some later
    cycle happening to work. An expert-path 403 deliberately does NOT get
    here: it pauses the Fachmann path alone and leaves polling running, so
    "the portal is refusing requests" would be the wrong thing to say.
    """
    from homeassistant.helpers import issue_registry

    from custom_components.wemportal import transport

    entry = await _setup(hass, _entry(hass))
    issue_id = f"{entry.entry_id}_rate_limited"
    registry = issue_registry.async_get(hass)

    def refuse(self, *_args, **_kwargs):
        self._activate_cooldown("a test 403")
        raise ForbiddenError("rate limited")

    monkeypatch.setattr(WemPortalApi, "fetch_data", refuse)
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()

    assert (DOMAIN, issue_id) in registry.issues, (
        "a rate-limited poll raised no repair issue"
    )

    transport.reset_cooldowns_for_tests()
    monkeypatch.setattr(
        WemPortalApi, "fetch_data", lambda self, *_args, **_kwargs: _fake_data()
    )
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()

    assert (DOMAIN, issue_id) not in registry.issues, (
        "the repair issue survived the block it reports on"
    )


async def test_a_403_a_sub_task_swallowed_still_raises_the_repair_issue(
    hass, monkeypatch
):
    """The 403 rarely arrives where the coordinator can see it.

    Statistics, schedules and the `both`-mode scrape all catch broadly on
    purpose - one optional part failing must not cost the readings. So a
    rate limit earned in any of them was reported to nobody, while every
    request in the installation was already being refused.

    The cycle below therefore SUCCEEDS as far as the coordinator can tell,
    and the issue must still appear: what matters is the backoff being
    active, not which call happened to raise.
    """
    from homeassistant.helpers import issue_registry

    from custom_components.wemportal import transport

    entry = await _setup(hass, _entry(hass))

    def succeed_but_earn_a_403(self, *_args, **_kwargs):
        # Exactly what a swallowed 403 leaves behind: the backoff is set,
        # and the cycle returns data anyway.
        self._activate_cooldown("a test 403")
        return _fake_data()

    monkeypatch.setattr(WemPortalApi, "fetch_data", succeed_but_earn_a_403)
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()

    assert (
        DOMAIN,
        f"{entry.entry_id}_rate_limited",
    ) in issue_registry.async_get(hass).issues, (
        "a 403 swallowed by a sub-task never reached the user"
    )

    # And it goes away once the backoff has actually lapsed - not merely
    # because some later cycle happened to work.
    transport.reset_cooldowns_for_tests()
    monkeypatch.setattr(
        WemPortalApi, "fetch_data", lambda self, *_args, **_kwargs: _fake_data()
    )
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()

    assert (
        DOMAIN,
        f"{entry.entry_id}_rate_limited",
    ) not in issue_registry.async_get(hass).issues


async def test_a_successful_cycle_under_an_active_block_keeps_the_issue(
    hass, monkeypatch
):
    """The opposite mistake, and the worse one.

    A cooldown pauses whole request paths, so a cycle can come back
    "successful" while the installation is still blocked. Deleting the
    issue on any success took the explanation away exactly when the user
    was looking for it.
    """
    from homeassistant.helpers import issue_registry

    entry = await _setup(hass, _entry(hass))

    def blocked_but_returning_data(self, *_args, **_kwargs):
        self._activate_cooldown("a test 403")
        return _fake_data()

    monkeypatch.setattr(WemPortalApi, "fetch_data", blocked_but_returning_data)
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()

    # A second cycle that raises nothing at all, with the backoff still on.
    monkeypatch.setattr(
        WemPortalApi, "fetch_data", lambda self, *_args, **_kwargs: _fake_data()
    )
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()

    assert (
        DOMAIN,
        f"{entry.entry_id}_rate_limited",
    ) in issue_registry.async_get(hass).issues, (
        "the block is still on, but the report of it was deleted"
    )


async def test_an_ordinary_failure_does_not_claim_a_rate_limit(hass, monkeypatch):
    """Only a ForbiddenError is evidence of a rate limit. Raising the issue
    for every failed poll would tell the user to wait out a block that does
    not exist - while the real cause goes uninvestigated."""
    from homeassistant.helpers import issue_registry

    from custom_components.wemportal.exceptions import WemPortalError

    entry = await _setup(hass, _entry(hass))

    def broken(self, *_args, **_kwargs):
        raise WemPortalError("portal answered garbage")

    monkeypatch.setattr(WemPortalApi, "fetch_data", broken)
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()

    assert (
        DOMAIN,
        f"{entry.entry_id}_rate_limited",
    ) not in issue_registry.async_get(hass).issues, (
        "an ordinary failure was reported as a rate limit"
    )


async def test_unloading_takes_the_entry_issues_down(hass):
    """An unloaded entry cannot re-check what its issues report, so they
    must come down with it; a reloaded entry re-raises what still holds
    within a few cycles."""
    from homeassistant.helpers import issue_registry

    entry = await _setup(hass, _entry(hass))
    issue_registry.async_create_issue(
        hass,
        DOMAIN,
        f"{entry.entry_id}_rate_limited",
        is_fixable=False,
        severity=issue_registry.IssueSeverity.WARNING,
        translation_key="rate_limited",
    )

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert (
        DOMAIN,
        f"{entry.entry_id}_rate_limited",
    ) not in issue_registry.async_get(hass).issues, (
        "an issue kept reporting for an entry that can no longer check it"
    )


async def test_removing_a_never_loaded_entry_still_clears_its_issues(hass, monkeypatch):
    """A setup that fails on its first refresh has already raised the
    rate-limit issue - but a failed entry never reaches async_unload_entry,
    so removal is the only cleanup it gets."""
    from homeassistant.helpers import issue_registry

    def refuse(self, *_args, **_kwargs):
        # Both halves, as the transport does them: the backoff is what the
        # report is derived from, the exception is what fails the setup.
        self._activate_cooldown("a test 403")
        raise ForbiddenError("rate limited")

    monkeypatch.setattr(WemPortalApi, "fetch_data", refuse)
    entry = _entry(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert (
        DOMAIN,
        f"{entry.entry_id}_rate_limited",
    ) in issue_registry.async_get(hass).issues, (
        "precondition: the failed first refresh raised the issue"
    )

    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()

    assert (
        DOMAIN,
        f"{entry.entry_id}_rate_limited",
    ) not in issue_registry.async_get(hass).issues, (
        "the issue outlived the entry that raised it"
    )


async def test_migrate_entry_bumps_version(hass):
    """A V1 entry must end up at V2. The bump was missing, so Home Assistant
    treated the entry as migration-pending and re-ran the migration on every
    single startup."""
    entry = _entry(hass, version=1)
    assert entry.version == 1

    await _setup(hass, entry)

    assert entry.version == 2
    assert entry.state is ConfigEntryState.LOADED


# --- unique_id migration ----------------------------------------------


def _sensor(name="Outside temperature"):
    return Reading(
        value=12.5, unit="°C", platform="sensor", friendly_name=name, parameter_id="P1"
    )


async def test_unique_ids_are_migrated_for_every_device(hass, monkeypatch):
    """Old entities must be migrated on ALL devices, not just the first.

    The unique_id carries the entity's history. Migrating only the first
    device silently left every further device's entities behind under their
    old id - they would be re-created empty and their history orphaned.
    """
    two_devices = {
        "1234": {"Outside temperature": _sensor()},
        "5678": {"Outside temperature": _sensor()},
    }
    monkeypatch.setattr(
        WemPortalApi, "fetch_data", lambda self, *_args, **_kwargs: two_devices
    )

    entry = _entry(hass)

    # Pre-register both devices' entities under an OLD unique_id format
    # ("<device_id>-<key>"), as an installation upgrading from an older
    # release would have them in .storage/core.entity_registry.
    from homeassistant.helpers import entity_registry

    er = entity_registry.async_get(hass)
    old_entity_ids = {}
    for device_id in two_devices:
        old_unique_id = f"{device_id}-Outside temperature"
        registered = er.async_get_or_create(
            "sensor", DOMAIN, old_unique_id, config_entry=entry
        )
        old_entity_ids[device_id] = registered.entity_id

    await _setup(hass, entry)

    for device_id in two_devices:
        new_unique_id = f"{entry.entry_id}:{device_id}:Outside temperature"
        migrated = er.async_get_entity_id("sensor", DOMAIN, new_unique_id)

        assert migrated is not None, f"device {device_id} was not migrated"
        # Same registry entry, only re-keyed: that is what preserves history.
        assert migrated == old_entity_ids[device_id]
        assert (
            er.async_get_entity_id("sensor", DOMAIN, f"{device_id}-Outside temperature")
            is None
        )


async def test_an_entity_the_waiting_migration_gives_up_comes_back_under_the_old_one(
    hass, monkeypatch
):
    """While a device has not answered, nothing is migrated - and the builder
    makes an entity for the reading under its current id in the meantime.
    The pass that runs gives that entity up for the old one, which keeps the
    history, but the builder had marked the reading as built: the old entity
    then stood in the registry with no entity behind it until a reload."""
    from homeassistant.helpers import entity_registry

    silent = "5678"
    cycle = {
        "1234": {"Outside temperature": _sensor()},
        silent: {
            f"{silent}-ConnectionStatus": Reading(value="offline", platform="sensor")
        },
    }
    monkeypatch.setattr(
        WemPortalApi, "fetch_data", lambda self, *_args, **_kwargs: cycle
    )
    entry = _entry(hass)
    registry = entity_registry.async_get(hass)
    old = registry.async_get_or_create(
        "sensor", DOMAIN, "1234-Outside temperature", config_entry=entry
    )
    await _setup(hass, entry)
    new_unique_id = f"{entry.entry_id}:1234:Outside temperature"
    built = registry.async_get_entity_id("sensor", DOMAIN, new_unique_id)
    assert built is not None and built != old.entity_id, (
        "the control case migrated before the silent device answered"
    )

    coordinator = entry.runtime_data.coordinator
    cycle[silent] = {
        **cycle[silent],
        "Pump": Reading(value=1.0, platform="sensor", parameter_id="Pump"),
    }
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert registry.async_get_entity_id("sensor", DOMAIN, new_unique_id) == (
        old.entity_id
    ), "the old entity did not take the current id"
    state = hass.states.get(old.entity_id)
    assert state is not None and state.state == "12.5", (
        f"the old entity has nothing behind it: {state}"
    )


def _rename_by_taking_down(monkeypatch):
    """Make a rename take the entity down and add the same object back.

    What Home Assistant does before 2026.11, and from then until 2027.11 for
    a class that does not opt in to an in-place rename. This integration's
    classes opt in, so on a current Home Assistant the path is forced here.
    """
    from homeassistant.helpers import entity

    monkeypatch.setattr(
        entity, "_entity_class_requires_readd", lambda _cls: True, raising=False
    )


async def test_an_entity_renamed_by_the_user_is_not_built_twice(
    hass, caplog, monkeypatch
):
    """Home Assistant takes an entity down and adds the same object back when
    its entity id is renamed (see _rename_by_taking_down). Marked as taken
    down for good, the builder made a second one on the next cycle - refused
    as a duplicate, with the full unique id in an error line - and then held
    the refused one in its memo."""
    from homeassistant.helpers import entity_registry

    _rename_by_taking_down(monkeypatch)
    entry = await _setup(hass, _entry(hass))
    registry = entity_registry.async_get(hass)
    unique_id = f"{entry.entry_id}:1234:Outside temperature"
    old_id = registry.async_get_entity_id("sensor", DOMAIN, unique_id)
    registry.async_update_entity(old_id, new_entity_id="sensor.renamed_outside")
    await hass.async_block_till_done()

    coordinator = entry.runtime_data.coordinator
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert "does not generate unique IDs" not in caplog.text
    state = hass.states.get("sensor.renamed_outside")
    assert state is not None and state.state == "12.5", state


def _live_entity(hass, entity_id):
    from homeassistant.helpers import entity_platform

    for platform in entity_platform.async_get_platforms(hass, DOMAIN):
        if entity_id in platform.entities:
            return platform.entities[entity_id]
    return None


def _home_assistant_renames_in_place() -> bool:
    from homeassistant.helpers.entity import Entity

    return hasattr(Entity, "async_entity_id_changed")


@pytest.mark.skipif(
    not _home_assistant_renames_in_place(),
    reason="Home Assistant before 2026.11 always takes a renamed entity down",
)
@pytest.mark.parametrize(
    ("domain", "unique_id_suffix", "taken_down_by", "options"),
    [
        ("sensor", "1234:Outside temperature", "sensor.WemPortalSensor", {}),
        ("number", "1234:Heat pump-Komfort", "entity.WemPortalEntity", {}),
        (
            "number",
            f"expert:{expert_options.entityvalue_digest(EV_A)}",
            "expert_number.WemPortalExpertNumber",
            {CONF_EXPERT_WRITE: True, CONF_EXPERT_SLOT_ID_TEMPLATE % 1: EV_A},
        ),
    ],
    ids=["sensor", "platform-entity", "expert-number"],
)
async def test_a_renamed_entity_is_renamed_in_place(
    hass, monkeypatch, domain, unique_id_suffix, taken_down_by, options
):
    """Home Assistant renames an entity id in place for classes that say they
    can take it, and takes all others down and adds them again until 2027.11.
    Nothing here is keyed on the entity id, so every class that hooks the
    add/remove lifecycle has to say so - or a rename keeps costing a restore
    and an expert re-attach, and goes away for good in 2027.11."""
    import importlib

    from homeassistant.helpers import entity_registry

    module_name, class_name = taken_down_by.split(".")
    owner = getattr(
        importlib.import_module(f"custom_components.wemportal.{module_name}"),
        class_name,
    )
    taken_down = []
    original = owner.async_will_remove_from_hass

    async def _spy(self):
        taken_down.append(self.entity_id)
        await original(self)

    monkeypatch.setattr(owner, "async_will_remove_from_hass", _spy)
    monkeypatch.setattr(
        WemPortalApi,
        "fetch_data",
        lambda self, *_args, **_kwargs: _writeable_rows(
            number_row=_number_row(21.0, 0.0, 100.0, 1)
        ),
    )
    entry = await _setup(hass, _entry(hass, options))
    registry = entity_registry.async_get(hass)
    old_id = registry.async_get_entity_id(
        domain, DOMAIN, f"{entry.entry_id}:{unique_id_suffix}"
    )
    assert old_id is not None
    before = _live_entity(hass, old_id)
    assert isinstance(before, owner)

    new_id = f"{domain}.renamed_in_place"
    registry.async_update_entity(old_id, new_entity_id=new_id)
    await hass.async_block_till_done()

    assert taken_down == [], "the rename took the entity down and added it again"
    assert _live_entity(hass, new_id) is before
    assert hass.states.get(old_id) is None
    assert hass.states.get(new_id) is not None


async def test_a_disabled_entity_is_not_built_again_on_every_cycle(hass, monkeypatch):
    """Home Assistant aborts adding an entity the user disabled. The builder
    forgets an entity only once one it added is taken down - an abort is
    not that, or every cycle would build the disabled one anew."""
    from homeassistant.helpers import entity_registry

    from custom_components.wemportal import sensor as sensor_platform

    entry = _entry(hass)
    registry = entity_registry.async_get(hass)
    registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{entry.entry_id}:1234:Outside temperature",
        config_entry=entry,
        disabled_by=entity_registry.RegistryEntryDisabler.USER,
    )
    built = []
    real_init = sensor_platform.WemPortalSensor.__init__

    def counting_init(self, *args, **kwargs):
        built.append(args)
        real_init(self, *args, **kwargs)

    monkeypatch.setattr(sensor_platform.WemPortalSensor, "__init__", counting_init)
    await _setup(hass, entry)
    coordinator = entry.runtime_data.coordinator
    assert len(built) == 1, "the control case never built the entity"
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert len(built) == 1, f"a disabled entity was built {len(built)} times"


async def test_a_migrated_entity_is_logged_without_its_device_id(
    hass, monkeypatch, caplog
):
    """The entity id is built from the old unique id, the device id in it, and
    the migration logged it whole at info level - in the log a user attaches
    to a public issue."""
    device_id = "1234567"
    monkeypatch.setattr(
        WemPortalApi,
        "fetch_data",
        lambda self, *_args, **_kwargs: {device_id: {"Outside temperature": _sensor()}},
    )
    entry = _entry(hass)
    from homeassistant.helpers import entity_registry

    er = entity_registry.async_get(hass)
    old = er.async_get_or_create(
        "sensor", DOMAIN, f"{device_id}-Outside temperature", config_entry=entry
    )
    assert device_id in old.entity_id
    caplog.set_level(logging.DEBUG, logger="custom_components.wemportal")

    await _setup(hass, entry)

    assert er.async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}:{device_id}:Outside temperature"
    )
    ours = [
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("custom_components.wemportal")
    ]
    assert ours
    assert not [line for line in ours if device_id in line]


async def test_migration_is_skipped_when_no_data_arrived(hass, monkeypatch):
    """An empty first refresh must not abort setup - the migration simply
    has nothing to do."""
    monkeypatch.setattr(WemPortalApi, "fetch_data", lambda self, *_args, **_kwargs: {})

    entry = await _setup(hass, _entry(hass))

    assert entry.state is ConfigEntryState.LOADED


# --- expert service ---------------------------------------------------


def _expert_options():
    """Expert write enabled AND the parameter configured in a slot.

    Both are required: the service only accepts ids the user actually put in
    a slot, so a test that omits the slot no longer exercises what it claims.
    """
    return {
        CONF_EXPERT_WRITE: True,
        CONF_EXPERT_SLOT_ID_TEMPLATE % 1: EV_A,
    }


async def test_expert_service_registered_only_while_enabled(hass):
    """The service exists exactly as long as an expert-enabled entry is
    loaded - and disappears again on unload."""
    plain = await _setup(hass, _entry(hass))
    assert not hass.services.has_service(DOMAIN, SERVICE_SET_EXPERT_PARAMETER)

    await hass.config_entries.async_unload(plain.entry_id)
    await hass.async_block_till_done()

    expert = await _setup(hass, _entry(hass, {CONF_EXPERT_WRITE: True}))
    assert hass.services.has_service(DOMAIN, SERVICE_SET_EXPERT_PARAMETER)

    assert await hass.config_entries.async_unload(expert.entry_id)
    await hass.async_block_till_done()
    assert not hass.services.has_service(DOMAIN, SERVICE_SET_EXPERT_PARAMETER)


async def test_the_holiday_service_follows_the_loaded_entries(hass):
    """It needs no option - it writes through the same mobile API the number,
    select and switch entities already use - but it must still disappear when
    nothing is loaded to serve it."""
    from custom_components.wemportal.holiday import SERVICE_SET_HOLIDAY

    entry = await _setup(hass, _entry(hass))
    assert hass.services.has_service(DOMAIN, SERVICE_SET_HOLIDAY)

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert not hass.services.has_service(DOMAIN, SERVICE_SET_HOLIDAY)


async def test_the_holiday_service_refuses_a_non_admin(hass, hass_read_only_user):
    """It writes a real setting on a heating system, same as the expert one.

    The registration is admin-only and always has been, but nothing checked
    it from the outside: every other test here calls the private handler
    directly, which skips the permission layer entirely. Swapping
    async_register_admin_service for a plain registration would have kept
    them all green while opening the service to any authenticated user.

    Rejected before the schema is applied, so the payload only has to be
    shaped right, not point at anything real.
    """
    from homeassistant.core import Context
    from homeassistant.exceptions import Unauthorized

    from custom_components.wemportal.holiday import SERVICE_SET_HOLIDAY

    await _setup(hass, _entry(hass))

    read_only = Context(user_id=hass_read_only_user.id)

    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SET_HOLIDAY,
            {
                "begin_entity": "date.holiday_begin",
                "begin": "2026-12-24",
                "end_entity": "date.holiday_end",
                "end": "2026-12-31",
            },
            blocking=True,
            context=read_only,
        )


async def test_the_expert_module_is_only_loaded_when_it_is_enabled(hass, monkeypatch):
    """The expert module pulls curl_cffi and lxml at import time (~140 ms,
    measured), on the event loop, during platform setup.

    number.py used to import it unconditionally while three comments claimed
    it stayed out of the load path unless the option was on. Asserting on the
    CALL rather than on sys.modules is deliberate: the test session has the
    module imported long before this runs, so sys.modules proves nothing.
    """
    calls = []
    monkeypatch.setattr(
        expert_number,
        "create_expert_number_entities",
        lambda entry: calls.append(entry) or [],
    )

    plain = await _setup(hass, _entry(hass))
    assert calls == [], "the expert module was loaded although the option is off"

    await hass.config_entries.async_unload(plain.entry_id)
    await hass.async_block_till_done()

    await _setup(hass, _entry(hass, {CONF_EXPERT_WRITE: True}))
    assert len(calls) == 1, "the expert module was not loaded although it is on"


async def test_expert_service_raises_on_write_failure(hass, monkeypatch):
    """A failed write must surface as an exception to the caller, so an
    automation can tell whether the parameter was actually set. The old
    fire-and-forget handler always reported success."""
    await _setup(hass, _entry(hass, _expert_options()))

    def boom(self, *_args, **_kwargs):
        raise ParameterWriteError("portal said no")

    monkeypatch.setattr(expert_writer.WemPortalExpertClient, "write_parameter", boom)

    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SET_EXPERT_PARAMETER,
            {"entityvalue": EV_A, "value": 30},
            blocking=True,
        )


async def test_the_write_carries_the_configured_spelling_of_the_id(hass, monkeypatch):
    """The allowlist compares case-insensitively - hex ids mean the same
    parameter either way - and then the caller's spelling was what went to
    the portal.

    That reverses the safer choice. The configured id came out of discovery,
    so the portal has accepted it; the typed one has proved nothing. The
    comment for the canonical form argued the opposite - "nothing here has
    established that the portal is as relaxed" - which is exactly the reason
    to send the spelling that is known to work.
    """
    await _setup(hass, _entry(hass, _expert_options()))
    sent = []

    def record(self, entityvalue, value):
        sent.append(entityvalue)
        raise ParameterWriteError("stopping after the id was decided")

    monkeypatch.setattr(expert_writer.WemPortalExpertClient, "write_parameter", record)

    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SET_EXPERT_PARAMETER,
            {"entityvalue": EV_A.swapcase(), "value": 30},
            blocking=True,
        )

    assert sent == [EV_A], (
        f"the portal was sent {sent}, a spelling nothing has accepted before"
    )


async def test_a_service_write_reaches_the_entity_that_shows_the_parameter(
    hass, monkeypatch
):
    """The service verifies its write and then threw the answer away.

    Both ways of setting the same parameter end in a portal read-back, and
    the entity write applies it. The service did not, so the number entity
    kept showing the value from before the write - until the next auto-poll,
    which is off by default, or a restart. The README puts the two side by
    side as the same operation with different permissions.
    """
    await _setup(hass, _entry(hass, _expert_options()))

    def written(self, entityvalue, value, **_kwargs):
        return expert_writer.ExpertParameterState(value, [10.0, 20.0, 30.0], {})

    monkeypatch.setattr(expert_writer.WemPortalExpertClient, "write_parameter", written)

    await hass.services.async_call(
        DOMAIN,
        SERVICE_SET_EXPERT_PARAMETER,
        {"entityvalue": EV_A, "value": 30},
        blocking=True,
    )
    await hass.async_block_till_done()

    shown = [
        state
        for state in hass.states.async_all("number")
        if "expert_parameter_1" in state.entity_id
    ]
    assert shown, "no expert number entity was created for the configured slot"
    assert shown[0].state == "30.0", (
        "the service wrote the parameter but the entity still shows the old value"
    )


async def test_an_expert_number_renamed_by_the_user_still_writes(hass, monkeypatch):
    """Home Assistant takes a renamed entity down and adds the same object
    back (see _rename_by_taking_down). Taking it down stops its writes for
    good, and nothing took that back when it was added again - every write
    after the rename was refused as stopped until the entry was reloaded."""
    from homeassistant.helpers import entity_registry

    _rename_by_taking_down(monkeypatch)
    writes = []

    def written(self, entityvalue, value, **_kwargs):
        writes.append(value)
        return expert_writer.ExpertParameterState(value, [10.0, 20.0, 30.0], {})

    monkeypatch.setattr(expert_writer.WemPortalExpertClient, "write_parameter", written)
    entry = await _setup(hass, _entry(hass, _expert_options()))
    entity = entry.runtime_data.expert.entities[0]
    entity_registry.async_get(hass).async_update_entity(
        entity.entity_id, new_entity_id="number.renamed_expert"
    )
    await hass.async_block_till_done()
    assert entry.runtime_data.expert.entities == [entity]

    refused = None
    try:
        await entity.async_set_native_value(30)
    except HomeAssistantError as exc:
        refused = exc

    assert refused is None, f"the write after the rename was refused: {refused}"
    assert writes == [30], "the write after the rename never reached the portal"


async def test_a_verified_write_finds_its_entity_in_any_spelling(hass):
    """The write-back has to find the entity whatever case it is handed.

    Asked of apply_verified_write directly, not through the service: the
    service now settles on the configured spelling before it writes, so
    driving this from there can no longer produce the mismatch and would
    leave the lookup untested. The contract is the function's own - anyone
    holding a hex id addresses the same parameter in either case, and a raw
    comparison left the entity on its old value after a write the portal had
    already confirmed.
    """
    entry = await _setup(hass, _entry(hass, _expert_options()))

    entry.runtime_data.expert.apply_verified_write(
        EV_A.upper(),
        expert_writer.ExpertParameterState(30.0, [10.0, 20.0, 30.0], {}),
    )
    await hass.async_block_till_done()

    shown = [
        state
        for state in hass.states.async_all("number")
        if "expert_parameter_1" in state.entity_id
    ]
    assert shown, "no expert number entity was created for the configured slot"
    assert shown[0].state == "30.0", (
        "the write was verified but its entity was looked up by raw spelling"
    )


async def test_the_service_can_set_the_option_that_is_not_a_number(hass, monkeypatch):
    """The whole way in for a value that sits beside the scale.

    The schema coerced everything to a float, so the word never reached the
    write - and the number entity cannot carry it either, which left "Aus" a
    setting the portal offers and nothing here could set.
    """
    await _setup(hass, _entry(hass, _expert_options()))

    written = {}

    def write(self, entityvalue, value, **_kwargs):
        written["value"] = value
        return expert_writer.ExpertParameterState(
            None, [20.0, 68.0], {}, portal_text="Aus"
        )

    monkeypatch.setattr(expert_writer.WemPortalExpertClient, "write_parameter", write)

    await hass.services.async_call(
        DOMAIN,
        SERVICE_SET_EXPERT_PARAMETER,
        {"entityvalue": EV_A, "value": "Aus"},
        blocking=True,
    )
    await hass.async_block_till_done()

    assert written["value"] == "Aus", (
        "the word was coerced to a number before it ever reached the write"
    )
    shown = [
        state
        for state in hass.states.async_all("number")
        if "expert_parameter_1" in state.entity_id
    ]
    assert shown[0].state == "unknown", "a word was published as a number"
    assert shown[0].attributes["portal_value"] == "Aus", (
        "nothing on the entity says which setting it is on"
    )


def _writeable_rows(number_row=None, select_row=None):
    """_fake_data() plus one writeable row, in the mapper's own shape."""
    data = _fake_data()
    if number_row is not None:
        data["1234"]["Heat pump-Komfort"] = number_row
    if select_row is not None:
        data["1234"]["Heat pump-Betriebsart"] = select_row
    return data


def _number_row(value, min_value, max_value, step):
    return Reading(
        friendly_name="Heat pump Komfort",
        parameter_id="Komfort",
        unit="°C",
        value=value,
        data_type=3,
        module_index=0,
        module_type=1,
        platform="number",
        min_value=min_value,
        max_value=max_value,
        step=step,
    )


def _select_row(value, options, options_names):
    return Reading(
        friendly_name="Heat pump Betriebsart",
        parameter_id="Betriebsart",
        unit=None,
        value=value,
        data_type=1,
        module_index=0,
        module_type=1,
        platform="select",
        options=options,
        options_names=options_names,
    )


async def test_fresh_bounds_from_the_portal_reach_a_running_number(hass, monkeypatch):
    """Rediscovery delivers new bounds; the entity published its
    construction-time ones forever - so a value the device now accepts was
    refused by Home Assistant before this integration was ever asked."""
    monkeypatch.setattr(
        WemPortalApi,
        "fetch_data",
        lambda self, *_args, **_kwargs: _writeable_rows(
            number_row=_number_row(21.0, 0.0, 100.0, 1)
        ),
    )
    entry = await _setup(hass, _entry(hass))
    komfort = next(
        state
        for state in hass.states.async_all("number")
        if "komfort" in state.entity_id
    )
    assert komfort.attributes["min"] == 0.0
    assert komfort.attributes["max"] == 100.0

    entry.runtime_data.coordinator.async_set_updated_data(
        _writeable_rows(number_row=_number_row(22.0, 5.0, 35.0, 0.5))
    )
    await hass.async_block_till_done()

    komfort = hass.states.get(komfort.entity_id)
    assert komfort.state == "22.0"
    assert komfort.attributes["min"] == 5.0, (
        "the new lower bound never reached the running entity"
    )
    assert komfort.attributes["max"] == 35.0
    assert komfort.attributes["step"] == 0.5


async def test_a_reading_that_appears_on_a_later_cycle_gets_an_entity(hass):
    """The platforms walked coordinator.data once, during setup, and never
    looked again.

    Four ordinary situations produce a reading only on a LATER cycle: a
    device that was unreachable at startup (get_parameters skips it), the
    parameter re-discovery that deliberately waits for the second cycle, the
    hourly statistics whose first attempt failed, and the scrape half of
    `both` mode. Each of them ended as coordinator data that no entity ever
    rendered - permanently, until someone reloaded the entry by hand.
    """
    entry = await _setup(hass, _entry(hass))
    before = {state.entity_id for state in hass.states.async_all("sensor")}

    data = {
        device_id: dict(rows)
        for device_id, rows in entry.runtime_data.coordinator.data.items()
    }
    data["1234"]["Heat pump-Latecomer"] = Reading(
        value=7.0,
        unit="°C",
        friendly_name="Latecomer",
        parameter_id="Latecomer",
        platform="sensor",
    )
    entry.runtime_data.coordinator.async_set_updated_data(data)
    await hass.async_block_till_done()

    added = {state.entity_id for state in hass.states.async_all("sensor")} - before
    assert len(added) == 1, (
        f"a reading that arrived after setup got no entity at all: {added}"
    )
    assert hass.states.get(added.pop()).state == "7"


async def test_fresh_options_from_the_portal_reach_a_running_select(hass, monkeypatch):
    """The counterpart for selects: an option added by rediscovery was
    missing from the entity, and a device already ON that option read as
    unknown - indistinguishable from a failure."""
    monkeypatch.setattr(
        WemPortalApi,
        "fetch_data",
        lambda self, *_args, **_kwargs: _writeable_rows(
            select_row=_select_row("0", ["0", "1"], ["Aus", "Ein"])
        ),
    )
    entry = await _setup(hass, _entry(hass))
    betriebsart = next(
        state
        for state in hass.states.async_all("select")
        if "betriebsart" in state.entity_id
    )
    assert betriebsart.state == "Aus"

    entry.runtime_data.coordinator.async_set_updated_data(
        _writeable_rows(
            select_row=_select_row("2", ["0", "1", "2"], ["Aus", "Ein", "Party"])
        )
    )
    await hass.async_block_till_done()

    betriebsart = hass.states.get(betriebsart.entity_id)
    assert betriebsart.state == "Party", (
        "the device is on the new option and the entity cannot say so"
    )
    assert "Party" in betriebsart.attributes["options"]


async def test_diagnostics_carry_no_credentials_and_no_installation_ids(hass):
    """The diagnostics download is written to be attached to a public issue.

    Whatever else it contains, three things must not leave the house: the
    login (username, password), the configured expert ids, and the device
    ids - the latter are dict KEYS, which the redaction helper cannot touch,
    so they are replaced by positional aliases.
    """
    import json as json_module

    from custom_components.wemportal.const import CONF_EXPERT_MODULE_LIST
    from custom_components.wemportal.diagnostics import (
        async_get_config_entry_diagnostics,
    )

    # The discovered-module cache lives in the options and carries an
    # entityvalue per entry - under the key "value", which is far too
    # generic to redact by name (every reading has one).
    options = {
        **_expert_options(),
        CONF_EXPERT_MODULE_LIST: [{"value": EV_B, "label": "Heating"}],
    }
    entry = await _setup(hass, _entry(hass, options))
    # A row keyed the way production keys its status rows. _fake_data() has no
    # such key, so without this the report simply never contains one - and
    # the assertion below would pass while the aliasing did nothing. The
    # mutation run is what said so: breaking the row-key aliasing left the
    # suite green.
    entry.runtime_data.coordinator.data["1234"]["1234-ConnectionStatus"] = Reading(
        value="online",
        friendly_name="Connection Status",
        parameter_id="ConnectionStatus",
        platform="sensor",
    )

    result = await async_get_config_entry_diagnostics(hass, entry)

    dump = json_module.dumps(result, default=str)
    assert "secret" not in dump, "the password is in the report"
    assert USER not in dump, "the username is in the report"
    assert EV_A not in dump, "a configured expert id is in the report"
    assert EV_B not in dump, "a cached expert id from discovery is in the report"
    # No quotes: the device id also sits INSIDE the row keys
    # ("1234-ConnectionStatus"), where the outer aliasing does not reach it.
    assert "1234" not in dump, "a device id survived somewhere in the report"
    assert '"device_1"' in dump, "the aliased device data is missing entirely"
    assert "outside temperature" in dump.lower(), (
        "the readings are gone - a report without data helps nobody"
    )


async def test_expert_service_refuses_while_another_operation_runs(hass):
    """The shared per-account lock must reject a second concurrent expert
    operation instead of opening a parallel portal session."""
    entry = await _setup(hass, _entry(hass, _expert_options()))

    lock: threading.Lock = entry.runtime_data.expert.lock
    assert lock.acquire(blocking=False)
    try:
        with pytest.raises(HomeAssistantError) as excinfo:
            await hass.services.async_call(
                DOMAIN,
                SERVICE_SET_EXPERT_PARAMETER,
                {"entityvalue": EV_A, "value": 30},
                blocking=True,
            )
    finally:
        lock.release()

    # Busy is the system, not the caller: trying again later is the answer.
    assert not isinstance(excinfo.value, ServiceValidationError)
    assert excinfo.value.translation_key == "expert_operation_in_progress"


# --- config flow ------------------------------------------------------


# --- options flow -----------------------------------------------------


async def _open_options(hass, entry, step):
    """Open the options flow and pick one of the menu entries."""
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    return await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": step}
    )


def test_the_auto_poll_stops_at_the_START_of_an_unload():
    """The two teardown flags sit at opposite ends of the unload.

    `unloading` is set before the platforms come down; `stop()` runs last,
    through async_on_unload. Reading only the second let a poll that began
    just before an unload keep navigating the portal through the whole slow
    part in between - which is the window begin_unload() exists to close, and
    which every other write gate already respects.
    """
    import types

    from custom_components.wemportal.exceptions import ExpertOperationAborted
    from custom_components.wemportal.expert_controller import ExpertController

    controller = ExpertController()
    store = types.SimpleNamespace(unloading=False)
    controller.bind(store)

    controller._raise_if_stopped()  # nothing announced yet

    store.unloading = True

    with pytest.raises(ExpertOperationAborted):
        controller._raise_if_stopped()


async def test_first_refresh_does_not_filter_devices_away(hass, monkeypatch):
    """On the first refresh nothing is known yet, so no device filter may be
    sent.

    The coordinator builds the "enabled devices" list from `api.data`, which
    is empty until `get_devices()` runs INSIDE the fetch. Passing that empty
    list as a filter means "poll nothing", so discovery never runs and no
    entity is ever created - permanently, because platform setup does not
    run again.
    """
    seen = []

    def record(self, enabled_devices=None):
        seen.append(enabled_devices)
        return _fake_data()

    monkeypatch.setattr(WemPortalApi, "fetch_data", record)

    await _setup(hass, _entry(hass))

    assert seen, "the coordinator never fetched"
    assert seen[0] is None, (
        "an empty device list was passed as a filter on the first refresh; "
        "None means 'no filter', [] means 'poll nothing'"
    )
    assert hass.states.async_all("sensor"), "no entities were created"


async def test_a_disabled_device_is_filtered_out_on_the_first_cycle(hass, monkeypatch):
    """Restarting must not buy a disabled device one more poll.

    `api.data` is empty until get_devices() runs inside the fetch, so keying
    "do we know any devices?" off it answered "no" after every restart - and
    a disabled device was polled once per restart, forever. The persisted
    module cache knows the same devices and survives the restart.
    """
    from homeassistant.helpers import device_registry

    from custom_components.wemportal.utils import device_identifier

    entry = await _setup(hass, _entry(hass))
    registry = device_registry.async_get(hass)
    # The entry-aware lookup: the plain async_get_device is deprecated and
    # raises when called from a test.
    device = registry.async_get_device_by_identifier(
        device_identifier(entry.entry_id, "1234"), entry.entry_id
    )
    assert device is not None, "setup did not register the device to disable"
    registry.async_update_device(
        device.id, disabled_by=device_registry.DeviceEntryDisabler.USER
    )
    await hass.async_block_till_done()

    coordinator = entry.runtime_data.coordinator
    # What a restart looks like: readings gone, the module cache still there.
    coordinator.api.data = {}
    coordinator.api.modules = {"1234": {(0, 1): {"Index": 0, "Type": 1}}}

    seen = []

    def record(self, enabled_devices=None):
        seen.append(enabled_devices)
        return _fake_data()

    monkeypatch.setattr(WemPortalApi, "fetch_data", record)
    await coordinator._async_update_data()

    assert seen == [[]], (
        f"the disabled device was polled anyway (filter was {seen}); "
        "[] means 'poll nothing', None means 'no filter'"
    )


async def test_the_persisted_scraper_id_survives_a_restart_in_the_device_filter(
    hass, monkeypatch
):
    """A `web`->`both` install goes silently API-only without this.

    The device filter read api.data OR api.modules, never the scraper's own
    device id, which is persisted apart from both. After a restart api.data is
    empty and api.modules holds only the API device, so the scrape's pseudo-
    device dropped out of the filter, _scraper_enabled said no, and the web
    half never ran again - and because it never ran, its id never came back
    into api.data to fix itself.
    """
    entry = await _setup(hass, _entry(hass))
    coordinator = entry.runtime_data.coordinator
    # A restart in `both` mode: readings gone, the API module cache still
    # there, and the scraper's own id persisted separately from both.
    coordinator.api.data = {}
    coordinator.api.modules = {"1234": {(0, 1): {"Index": 0, "Type": 1}}}
    coordinator.api.scraper_device_id = "0000"

    seen = []

    def record(self, enabled_devices=None):
        seen.append(enabled_devices)
        return _fake_data()

    monkeypatch.setattr(WemPortalApi, "fetch_data", record)
    await coordinator._async_update_data()

    assert seen, "the poll never ran"
    assert coordinator.api._scraper_enabled(seen[0]), (
        f"the scraper's device 0000 was dropped from the filter {seen[0]}, so "
        "`both` mode went silently API-only after the restart"
    )


async def test_failed_first_refresh_closes_its_sessions(hass, monkeypatch):
    """The api is not in hass.data yet when the first refresh fails, so the
    normal unload path cannot close it - every setup retry leaked another."""
    closed = []
    monkeypatch.setattr(
        WemPortalApi, "close_transport", lambda self: closed.append(self)
    )

    def boom(self, *_args, **_kwargs):
        raise ConnectionError("portal unreachable")

    monkeypatch.setattr(WemPortalApi, "fetch_data", boom)

    entry = _entry(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is not ConfigEntryState.LOADED
    assert closed, "a failed first refresh leaked its HTTP sessions"


async def test_a_setup_cancelled_in_its_first_refresh_closes_its_sessions(
    hass, monkeypatch
):
    """A cancellation - shutdown, or a setup that took too long - is not an
    Exception, so a cleanup that caught only those let it through with the
    sessions the first refresh had opened, and nothing was published yet for
    an unload to close them."""
    from custom_components.wemportal.coordinator import (
        WemPortalDataUpdateCoordinator,
    )

    closed = []
    monkeypatch.setattr(
        WemPortalApi, "close_transport", lambda self: closed.append(self)
    )

    async def cancelled(*_args, **_kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(
        WemPortalDataUpdateCoordinator, "async_config_entry_first_refresh", cancelled
    )
    entry = _entry(hass)

    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is not ConfigEntryState.LOADED
    assert closed, "a cancelled setup leaked the first refresh's sessions"


async def test_unloaded_entry_does_not_rearm_the_auto_poll(hass, monkeypatch):
    """A poll in flight during unload must not schedule a successor.

    `_poll` reschedules in a `finally`, which also runs on cancellation - and
    it wrote the new timer into the store `_cancel` had already emptied, so
    nothing could cancel it. One immortal chain per reload.

    Through _auto_poll_entry, which waits the initial poll out: set up on its
    own, this test asserted before that background task had rescheduled and
    failed on a fast runner. The slow read makes that race certain here.
    """

    def slow_read(_ids):
        # Not time.sleep, which the suite makes instant.
        threading.Event().wait(0.2)
        return {}

    entry, scheduled, _issues = await _auto_poll_entry(hass, monkeypatch, slow_read)
    data = entry.runtime_data
    assert data.expert._started, "auto-poll never started"
    assert scheduled, "no poll was ever scheduled"
    poll = scheduled[-1]

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    # Assert the BEHAVIOUR, not just that a flag was set: run the poll that
    # was already in flight when the entry went away. Its `finally` must not
    # arm a successor. (Asserting only the flag passed even with the guard
    # removed - the flag was still being set, just ignored.)
    before = len(scheduled)
    await poll(None)

    assert len(scheduled) == before, "an unloaded entry re-armed the auto-poll timer"


async def _auto_poll_entry(hass, monkeypatch, read_many, entityvalues=None):
    """An entry with the auto-poll armed, plus the list of scheduled polls.

    Returns (entry, scheduled, raised_issues). `read_many` stands in for the
    portal round trip and may raise. `entityvalues` configures more than one
    parameter, which is what the "one bad batch" rule needs to be visible at
    all - with a single id there is nothing to compare it against.

    `raised_issues` records every async_create_issue CALL, not the registry's
    end state: the registry de-duplicates by issue_id, so a controller that
    re-raises the same issue every cycle still ends at one entry - only the
    call count can see the difference the once-per-streak rule makes.
    """
    from custom_components.wemportal import expert_controller
    from custom_components.wemportal.const import CONF_EXPERT_AUTO_POLL

    scheduled = []
    # Patched where it is USED, not where it is defined: the controller
    # imports async_call_later at module level, so the name it calls is
    # the one bound here.
    monkeypatch.setattr(
        expert_controller,
        "async_call_later",
        lambda _hass, _delay, action: scheduled.append(action) or (lambda: None),
    )
    monkeypatch.setattr(
        expert_writer.WemPortalExpertClient,
        "read_many",
        lambda self, ids: read_many(ids),
    )

    raised_issues = []
    real_create_issue = expert_controller.async_create_issue

    def record(hass_argument, domain, issue_id, **kwargs):
        raised_issues.append({"issue_id": issue_id, **kwargs})
        return real_create_issue(hass_argument, domain, issue_id, **kwargs)

    monkeypatch.setattr(expert_controller, "async_create_issue", record)

    entry = await _setup(
        hass,
        _entry(
            hass,
            {
                CONF_EXPERT_WRITE: True,
                CONF_EXPERT_AUTO_POLL: True,
                **{
                    CONF_EXPERT_SLOT_ID_TEMPLATE % (slot + 1): ev
                    for slot, ev in enumerate(entityvalues or [EV_A])
                },
            },
        ),
    )
    await hass.async_block_till_done()
    # The initial poll runs as a background task (async_create_background_task)
    # doing an executor read, and async_block_till_done does not reliably wait a
    # BACKGROUND task out on the minimum Home Assistant - which left `scheduled`
    # empty and a caller's scheduled[-1] raising IndexError intermittently (seen
    # on the 2024.12 job, the minimum at the time). Await the task itself: the
    # signal that the poll's finally has run and the first reschedule is
    # recorded, rather than hoping block_till_done covered it.
    initial_poll = entry.runtime_data.expert._initial_task
    if initial_poll is not None:
        await initial_poll
    await hass.async_block_till_done()
    # Setup fires an initial poll of its own. Reset to a known point so the
    # counts a test asserts are the ones it caused, not one more.
    entry.runtime_data.expert.fail_counts.clear()
    entry.runtime_data.expert.fail_notified.clear()
    raised_issues.clear()
    return entry, scheduled, raised_issues


# One reading per platform, in the shape the mapper produces for it. Enough
# to be built into an entity and no more - what is under test is that each
# platform picks its own up at all.
A_READING_PER_PLATFORM = {
    "sensor": {"value": 21.0, "unit": "°C"},
    "number": {
        "value": 21.0,
        "min_value": 5.0,
        "max_value": 30.0,
        "step": 1,
    },
    "select": {"value": "Auto", "options": ["0"], "options_names": ["Auto"]},
    "switch": {"value": 1.0},
    "date": {"value": 1785715200.0},
}


@pytest.mark.parametrize("platform", sorted(A_READING_PER_PLATFORM))
async def test_every_platform_builds_an_entity_for_a_late_reading(hass, platform):
    """Driven through the real setup of every platform, not read off the AST.

    The guard this replaces looked for a call to the shared helper somewhere
    in each module - which the import line alone satisfied, and which says
    nothing about the platform being the right one, the entity class being
    the right one, or the call being reachable at all. Four ordinary
    situations produce a reading only on a LATER cycle, and each of them ends
    as coordinator data nobody renders if a platform gets this wrong.
    """
    entry = await _setup(hass, _entry(hass))
    coordinator = entry.runtime_data.coordinator
    before = len(hass.states.async_entity_ids(platform))

    coordinator.data["1234"]["Late-Parameter"] = Reading(
        friendly_name="Late parameter",
        parameter_id="Late",
        platform=platform,
        module_index=0,
        module_type=1,
        **A_READING_PER_PLATFORM[platform],
    )
    coordinator.async_update_listeners()
    await hass.async_block_till_done()

    assert len(hass.states.async_entity_ids(platform)) == before + 1, (
        f"{platform} did not build an entity for a reading that arrived after "
        "setup, so it stays invisible until someone reloads by hand"
    )


async def _retire_an_api_key_by_a_merge(hass, entry):
    """Build an entity for an api key, then let the scrape's merge retire it.

    Returns the retired entity's unique id."""
    coordinator = entry.runtime_data.coordinator
    from homeassistant.helpers import entity_registry

    registry = entity_registry.async_get(hass)

    coordinator.api.modules = {
        "1234": {ModuleRef(0, 1): {"Name": "Heat pump", "Index": 0, "Type": 1}}
    }
    # An api reading arrives under its own key and gets an entity built for it.
    coordinator.data["1234"]["Heat pump-Outside"] = Reading(
        value=11.0,
        platform="sensor",
        friendly_name="Heat pump Outside",
        parameter_id="Outside",
        module_index=0,
        module_type=1,
    )
    coordinator.async_update_listeners()
    await hass.async_block_till_done()

    unique_id = get_wemportal_unique_id(entry.entry_id, "1234", "Heat pump-Outside")
    assert registry.async_get_entity_id("sensor", DOMAIN, unique_id) is not None, (
        "precondition: no entity was built for the api key"
    )

    # The scrape arrives and the merge retires the api key: its value moves to
    # the scraped row and its own row is dropped.
    coordinator.api.scraping_mapper = {
        ("1234", ModuleRef(0, 1), "Outside"): ["heat_pump-outside"]
    }
    del coordinator.data["1234"]["Heat pump-Outside"]
    coordinator.data["1234"]["heat_pump-outside"] = Reading(
        value=11.0, platform="sensor", parameter_id="heat_pump-outside"
    )
    coordinator.async_update_listeners()
    await hass.async_block_till_done()
    return unique_id


async def test_an_entity_a_merge_orphaned_is_taken_down(hass):
    """The wiring for the retired-api-key cleanup.

    In `both` mode the value read merges an api reading into a scraped row and
    drops the api row under its own key. The add-only builder never takes the
    entity it already made down, so it shows unknown for good. The migration
    listener removes it - driven by the merge record, not by the key being
    absent, so a reading gone for one bad cycle keeps its entity.
    """
    from homeassistant.helpers import entity_registry

    entry = await _setup(hass, _entry(hass))
    unique_id = await _retire_an_api_key_by_a_merge(hass, entry)

    registry = entity_registry.async_get(hass)
    assert registry.async_get_entity_id("sensor", DOMAIN, unique_id) is None, (
        "the entity the merge retired is still registered, showing unknown "
        "for the life of the installation"
    )


async def test_an_entity_a_merge_retired_is_not_reported_missing(hass, caplog):
    """Seen after a restart whose first web login was refused: the api-only
    cycles built the api rows' entities, the first scrape merged them away,
    and each warned "Can't find" on the update that went out while the
    migration was taking it down - about a row nothing is missing from."""
    entry = await _setup(hass, _entry(hass))

    with caplog.at_level(logging.WARNING, logger="custom_components.wemportal"):
        unique_id = await _retire_an_api_key_by_a_merge(hass, entry)

    missing = [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.WARNING and unique_id in record.getMessage()
    ]
    assert not missing, missing


async def test_two_entries_of_one_account_share_the_expert_lock(hass):
    """One account is one Fachmann session, however many entries hold it.

    A legacy duplicate entry of the same account is deliberately still
    allowed to load - and it built a second controller with a lock of its
    own, so an auto-poll on one entry and an entity write on the other could
    drive the portal at the same time. That is the single thing this lock
    exists to prevent.
    """
    first = await _setup(hass, _entry(hass, {CONF_EXPERT_WRITE: True}))
    second = await _setup(hass, _entry(hass, {CONF_EXPERT_WRITE: True}))
    assert first.data[CONF_USERNAME] == second.data[CONF_USERNAME]

    assert first.runtime_data.expert.lock is second.runtime_data.expert.lock, (
        "the two entries of one account each got a lock of their own, which "
        "serialises nothing"
    )


async def test_an_entity_the_user_disabled_is_not_polled(hass, monkeypatch):
    """Disabling the entity is how a user says stop, and it was not heard.

    A registry-disabled entity is still constructed and still handed to the
    controller; what it never gets is a `hass`, so it publishes nothing. The
    poll went on asking the portal for its id every cycle - a login and a
    form read against an account the portal blocks after 10,000 requests -
    and could raise a repair issue about a parameter nobody is looking at.
    """
    asked = []
    entry, scheduled, raised_issues = await _auto_poll_entry(
        hass,
        monkeypatch,
        lambda ids: asked.append(list(ids)) or {},
        entityvalues=[EV_A, EV_B],
    )
    controller = entry.runtime_data.expert
    # Disabled the way a user does it, through the registry - not by poking
    # the entity. Home Assistant clears `hass` only when ADDING is aborted, so
    # a check for that saw a later disable as still live, and a test that sets
    # it by hand would agree with the check instead of with Home Assistant.
    from homeassistant.helpers import entity_registry

    registry = entity_registry.async_get(hass)
    disabled = controller.entities[0]
    still_polled = controller.entities[1].entityvalue
    registry.async_update_entity(
        disabled.entity_id,
        disabled_by=entity_registry.RegistryEntryDisabler.USER,
    )
    await hass.async_block_till_done()
    asked.clear()

    await scheduled[-1](None)
    await hass.async_block_till_done()

    assert asked == [[still_polled]], (
        f"the disabled parameter was still requested: {asked}"
    )
    assert disabled.entityvalue not in controller.fail_counts, (
        "an entity nobody can see was counted as a failing parameter"
    )
    assert raised_issues == []


async def test_a_failed_read_does_not_count_as_a_broken_parameter(hass, monkeypatch):
    """The distinction a decomposition is most likely to invert.

    Per-id failure counting exists to spot a typo'd entityvalue: after three
    consecutive failures the user is told to check the ID. But that only
    applies when the batch SUCCEEDED and the portal returned nothing for that
    one id. A failed read - portal down, 403, timeout - returns early and
    counts nothing, because it says nothing about any individual id.

    The obvious clean shape ("read returns {} on failure, then always apply
    the results") inverts exactly this: after three outages every configured
    parameter would raise "Check the configured entityvalue ID". Wrong, and
    alarming on a heating system.
    """

    def always_fails(_ids):
        raise RuntimeError("portal unavailable")

    entry, scheduled, raised_issues = await _auto_poll_entry(
        hass, monkeypatch, always_fails
    )
    poll = scheduled[-1]

    for _ in range(4):
        await poll(None)
        await hass.async_block_till_done()

    assert entry.runtime_data.expert.fail_counts == {}, (
        "an outage was counted against the individual parameters"
    )
    assert raised_issues == [], "an outage produced a 'check your ID' issue"


async def test_a_read_that_keeps_failing_is_announced_once(hass, monkeypatch, caplog):
    """A login that stays broken warned on every hourly poll - 24 times a day
    for one outage - although the log policy is once when it breaks and once
    when it heals. The damping existed, on the path for a dead batch; this
    one, where the read itself raises, was left out."""
    import logging

    reads = []

    def reader(_ids):
        reads.append(True)
        if len(reads) <= 3:
            raise RuntimeError("expert login keeps failing")
        return {}

    _entry, scheduled, _issues = await _auto_poll_entry(hass, monkeypatch, reader)
    poll = scheduled[-1]

    with caplog.at_level(logging.DEBUG):
        for _ in range(4):
            await poll(None)
            await hass.async_block_till_done()

    warned = [
        record
        for record in caplog.records
        if record.levelno >= logging.WARNING and "read failed" in record.getMessage()
    ]
    assert len(warned) == 1, f"one outage was announced {len(warned)} times"
    assert "reads again" in caplog.text, "the recovery was never said"


async def test_a_parameter_the_portal_keeps_omitting_is_reported_once(
    hass, monkeypatch
):
    """The case the counting DOES exist for: the batch works, one id never
    comes back. After three of those the user hears about it - once, also
    when the daily read of a reported id finds it failing again."""
    from homeassistant.helpers import issue_registry

    from custom_components.wemportal import expert_controller

    now = [1000.0]
    monkeypatch.setattr(expert_controller, "monotonic", lambda: now[0])
    entry, scheduled, raised_issues = await _auto_poll_entry(
        hass,
        monkeypatch,
        lambda ids: {},
    )
    poll = scheduled[-1]

    for _ in range(3):
        await poll(None)
        await hass.async_block_till_done()
    for _ in range(2):
        now[0] += expert_controller.REPORTED_ID_RETRY_SECONDS
        await poll(None)
        await hass.async_block_till_done()

    assert entry.runtime_data.expert.fail_counts[EV_A] == 5
    assert len(raised_issues) == 1, (
        f"{len(raised_issues)} repair issues for one persistent failure"
    )
    # An id that is not in the result at all was never requested - read_many
    # rejects one it cannot read before sending anything - so the issue may
    # point at the configuration (the unreadable-id wording does exactly that).
    assert raised_issues[0]["translation_key"] == "expert_poll_unreadable_id"
    assert (DOMAIN, raised_issues[0]["issue_id"]) in issue_registry.async_get(
        hass
    ).issues, "the recorded call never reached the real issue registry"


async def test_a_recovered_parameter_clears_its_failure_streak(hass, monkeypatch):
    """Otherwise a parameter that failed once could never notify again, and
    a recurring problem would go quiet after its first streak - and the
    repair issue would outlive the problem it reports."""
    from homeassistant.helpers import issue_registry

    from custom_components.wemportal import expert_controller

    now = [1000.0]
    monkeypatch.setattr(expert_controller, "monotonic", lambda: now[0])
    state = {"fail": True}

    def sometimes(_ids):
        return (
            {}
            if state["fail"]
            else {EV_A: expert_writer.ExpertParameterState(21.0, [0.0, 100.0], {})}
        )

    entry, scheduled, raised_issues = await _auto_poll_entry(
        hass, monkeypatch, sometimes
    )
    poll = scheduled[-1]

    for _ in range(3):
        await poll(None)
        await hass.async_block_till_done()
    assert entry.runtime_data.expert.fail_counts[EV_A] == 3
    assert len(raised_issues) == 1, "three consecutive misses raised no issue"

    state["fail"] = False
    # A reported id is next asked a day later.
    now[0] += expert_controller.REPORTED_ID_RETRY_SECONDS
    await poll(None)
    await hass.async_block_till_done()

    assert EV_A not in entry.runtime_data.expert.fail_counts
    assert EV_A not in entry.runtime_data.expert.fail_notified
    assert (DOMAIN, raised_issues[0]["issue_id"]) not in issue_registry.async_get(
        hass
    ).issues, "the repair issue survived the recovery it reports on"


async def test_a_failed_poll_still_arms_the_next_one(hass, monkeypatch):
    """A transient error must not end the chain - that would silently stop
    the feature until the next restart."""

    def always_fails(_ids):
        raise RuntimeError("portal unavailable")

    _entry_obj, scheduled, _ = await _auto_poll_entry(hass, monkeypatch, always_fails)
    # The setup poll failed too; without this its missing successor would
    # surface as an IndexError, not as the chain dying.
    assert scheduled, "the poll chain died on its first failure"
    before = len(scheduled)

    await scheduled[-1](None)
    await hass.async_block_till_done()

    assert len(scheduled) == before + 1, "the poll chain died on one failure"


async def test_a_poll_does_not_touch_the_portal_while_a_write_runs(hass, monkeypatch):
    """Reading in parallel with a write can push the pre-write value back
    into the entity right after the write was verified."""
    reads = []

    entry, scheduled, _ = await _auto_poll_entry(
        hass,
        monkeypatch,
        lambda ids: reads.append(ids) or {},
    )
    reads.clear()  # the initial poll already ran during setup
    for entity in entry.runtime_data.expert.entities:
        entity._write_in_progress = True

    await scheduled[-1](None)
    await hass.async_block_till_done()

    assert reads == [], "the auto-poll read while a write was in flight"


async def test_a_poll_skips_when_another_expert_operation_holds_the_lock(
    hass, monkeypatch
):
    """One portal session per account. Skipping also must not release a lock
    this cycle never acquired."""
    reads = []

    entry, scheduled, _ = await _auto_poll_entry(
        hass,
        monkeypatch,
        lambda ids: reads.append(ids) or {},
    )
    reads.clear()  # the initial poll already ran during setup
    lock = entry.runtime_data.expert.lock
    assert lock.acquire(blocking=False), "lock was already held"

    await scheduled[-1](None)
    await hass.async_block_till_done()

    assert reads == [], "the auto-poll opened a second portal session"
    assert not lock.acquire(blocking=False), (
        "the skipped cycle released a lock it never took"
    )
    lock.release()


async def _an_expert_write_held_in_the_portal(hass, monkeypatch):
    """An expert entity whose write is in the portal and stays there until
    `release` is set. Returns the entity, the write's task and `release`."""
    entry = await _setup(hass, _entry(hass, _expert_options()))
    entity = entry.runtime_data.expert.entities[0]
    reached = threading.Event()
    release = threading.Event()

    def held_write(self, entityvalue, value, **_kwargs):
        reached.set()
        release.wait(timeout=5)
        return expert_writer.ExpertParameterState(value, [10.0, 20.0, 30.0], {})

    monkeypatch.setattr(
        expert_writer.WemPortalExpertClient, "write_parameter", held_write
    )
    task = asyncio.create_task(entity.async_set_native_value(20))
    for _ in range(500):
        if reached.is_set():
            break
        await asyncio.sleep(0.01)
    assert reached.is_set(), "the write never reached the portal"
    return entity, task, release


async def test_a_second_expert_write_while_the_first_runs_is_refused(hass, monkeypatch):
    """Let through, the second write ended in its finally while the first was
    still in the portal - clearing the flag that keeps a poll result from
    overwriting the value the first one is about to confirm."""
    entity, task, release = await _an_expert_write_held_in_the_portal(hass, monkeypatch)
    try:
        with pytest.raises(HomeAssistantError) as refused:
            await entity.async_set_native_value(30)
        assert refused.value.translation_key == "expert_write_in_progress"
    finally:
        release.set()
        await task


async def test_a_poll_result_during_an_expert_write_is_discarded(hass, monkeypatch):
    """A poll that started before the write carries the value from before it;
    applied, it overwrote the one the write was about to confirm."""
    entity, task, release = await _an_expert_write_held_in_the_portal(hass, monkeypatch)
    try:
        entity.apply_read_state(
            expert_writer.ExpertParameterState(99.0, [10.0, 20.0, 99.0], {})
        )
        assert entity.native_value != 99.0, (
            "a poll result from before the write was applied during it"
        )
    finally:
        release.set()
        await task


def _service_write(hass, entry, monkeypatch, in_portal):
    monkeypatch.setattr(
        expert_writer.WemPortalExpertClient,
        "write_parameter",
        lambda self, entityvalue, value, **_kwargs: in_portal(),
    )
    return hass.services.async_call(
        DOMAIN,
        SERVICE_SET_EXPERT_PARAMETER,
        {"entityvalue": EV_A, "value": 30},
        blocking=True,
    )


def _entity_write(hass, entry, monkeypatch, in_portal):
    monkeypatch.setattr(
        expert_writer.WemPortalExpertClient,
        "write_parameter",
        lambda self, entityvalue, value, **_kwargs: in_portal(),
    )
    return entry.runtime_data.expert.entities[0].async_set_native_value(30)


def _auto_poll(hass, entry, monkeypatch, in_portal):
    monkeypatch.setattr(
        expert_writer.WemPortalExpertClient, "read_many", lambda self, ids: in_portal()
    )
    return entry.runtime_data.expert.poll()


def _discovery(hass, entry, monkeypatch, in_portal):
    from custom_components.wemportal.options_flow import WemportalOptionsFlow

    flow = WemportalOptionsFlow()
    flow.hass = hass
    monkeypatch.setattr(type(flow), "config_entry", property(lambda self: entry))
    return flow._run_expert(in_portal)


@pytest.mark.parametrize(
    "start", [_service_write, _entity_write, _auto_poll, _discovery]
)
async def test_a_cancelled_expert_operation_keeps_the_lock_until_the_worker_ends(
    hass, monkeypatch, start
):
    """A lock taken on the event loop and released in the awaiting coroutine's
    finally is freed by a cancellation - a reload, an unload, or shutdown
    cancelling the automation - while the executor thread is still driving the
    portal, so the next expert operation opens a second session beside it.
    The service path was fixed and tested alone; the entity write, the
    auto-poll and discovery could have gone back to that shape unnoticed.
    """
    from custom_components.wemportal import expert_controller
    from custom_components.wemportal.const import CONF_EXPERT_AUTO_POLL

    # No real timer: the poll case calls poll() itself, beside the one armed.
    monkeypatch.setattr(
        expert_controller, "async_call_later", lambda *_args: lambda: None
    )
    # The auto-poll armed for every path, so all four meet the same entry; its
    # first read is waited out, or it could hold the lock the case needs.
    entry = await _setup(
        hass, _entry(hass, {**_expert_options(), CONF_EXPERT_AUTO_POLL: True})
    )
    if entry.runtime_data.expert._initial_task is not None:
        await entry.runtime_data.expert._initial_task
    lock = entry.runtime_data.expert.lock
    reached = threading.Event()
    release = threading.Event()

    def in_portal(*_args):
        reached.set()
        release.wait(timeout=5)
        return {}

    task = asyncio.create_task(start(hass, entry, monkeypatch, in_portal))
    for _ in range(500):
        if reached.is_set():
            break
        await asyncio.sleep(0.01)
    assert reached.is_set(), "the worker never reached the portal"

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    try:
        assert not lock.acquire(blocking=False), (
            "the account lock was freed on cancellation while the worker "
            "thread was still driving the portal"
        )
    finally:
        release.set()  # let the worker finish and release the lock itself
        await hass.async_block_till_done()


async def _submit_options(hass, entry, changes, omit=()):
    """Submit the configure form with `changes` applied to what is stored.

    `omit` drops keys entirely, which is what a browser does for an empty
    optional field - the distinction the slot handling depends on, and one a
    payload built from defaults would never produce.
    """
    result = await _open_options(hass, entry, "configure")
    schema_keys = {str(marker) for marker in result["data_schema"].schema}
    payload = {key: value for key, value in entry.options.items() if key in schema_keys}
    payload.update(changes)
    for key in omit:
        payload.pop(key, None)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], payload
    )
    await hass.async_block_till_done()
    return result


async def test_clearing_a_slot_id_actually_clears_it(hass):
    """The form's slot fields are Optional with no default, so a field the
    browser leaves empty is absent from user_input entirely.

    The step materialises them anyway, and that is load-bearing: the options
    are stored as {**current, **user_input}, so without the materialisation
    the STORED id survives the merge and clearing a slot silently does
    nothing. That was a real bug once (1.8.3); this is what keeps it fixed.
    """
    entry = await _setup(
        hass,
        _entry(
            hass,
            {
                CONF_EXPERT_WRITE: True,
                CONF_EXPERT_SLOT_ID_TEMPLATE % 1: EV_A,
                CONF_EXPERT_SLOT_NAME_TEMPLATE % 1: "Slot one",
            },
        ),
    )

    await _submit_options(hass, entry, {}, omit=[CONF_EXPERT_SLOT_ID_TEMPLATE % 1])

    assert entry.options[CONF_EXPERT_SLOT_ID_TEMPLATE % 1] == "", (
        "the cleared slot kept its stored id"
    )


async def test_a_cleared_slot_name_is_actually_cleared(hass):
    """The same trap as the slot id, one field over.

    An emptied optional field is absent from the form data, and
    _save_configure merges over the stored options - so without writing the
    name back explicitly the old one came straight back, and a name could be
    replaced but never removed.
    """
    entry = await _setup(
        hass,
        _entry(
            hass,
            {
                CONF_EXPERT_WRITE: True,
                CONF_EXPERT_SLOT_ID_TEMPLATE % 1: EV_A,
                CONF_EXPERT_SLOT_NAME_TEMPLATE % 1: "Slot one",
            },
        ),
    )

    await _submit_options(hass, entry, {}, omit=[CONF_EXPERT_SLOT_NAME_TEMPLATE % 1])

    assert entry.options[CONF_EXPERT_SLOT_NAME_TEMPLATE % 1] == "", (
        "the cleared slot name came back from the stored options"
    )
    assert entry.options[CONF_EXPERT_SLOT_ID_TEMPLATE % 1] == EV_A, (
        "clearing the name took the id with it"
    )


async def test_a_cleared_module_menu_index_is_actually_cleared(hass):
    """The form promises that an empty index means the default menu entry.

    With the stored value as the field's `default`, the emptied field came
    back as that value, so a wrong index kept steering the expert navigation
    and could only be replaced by another number, never removed.
    """
    entry = await _setup(hass, _entry(hass, {CONF_EXPERT_MODULE_ARG: "7"}))

    await _submit_options(hass, entry, {}, omit=[CONF_EXPERT_MODULE_ARG])

    assert entry.options[CONF_EXPERT_MODULE_ARG] == "", (
        "the cleared module menu index kept its stored value"
    )


@pytest.mark.parametrize(
    ("key", "kept"),
    [
        (CONF_SCAN_INTERVAL, MAX_INTERVAL_SECONDS),
        (CONF_SCAN_INTERVAL_API, MAX_INTERVAL_SECONDS),
        (CONF_STATISTICS_INTERVAL, MAX_INTERVAL_SECONDS),
        (CONF_EXPERT_POLL_INTERVAL, MAX_INTERVAL_SECONDS // 60),
    ],
)
async def test_an_interval_too_large_for_a_timer_still_loads(hass, key, kept):
    """The intervals had a floor and no ceiling. A number with fifteen digits
    passed the form, and the reload that saving it starts failed on a timer
    that large, leaving the entry in a setup error."""
    entry = await _setup(
        hass, _entry(hass, {CONF_EXPERT_WRITE: True, CONF_EXPERT_AUTO_POLL: True})
    )

    await _submit_options(hass, entry, {key: 10**15})

    assert entry.state is ConfigEntryState.LOADED, entry.state
    assert entry.options[key] == kept, "the form kept a value that is not used"


@pytest.mark.parametrize(
    ("key", "floor"),
    [
        (CONF_SCAN_INTERVAL, MIN_SCAN_INTERVAL_SECONDS),
        (CONF_SCAN_INTERVAL_API, MIN_SCAN_INTERVAL_API_SECONDS),
        (CONF_STATISTICS_INTERVAL, MIN_SCAN_INTERVAL_API_SECONDS),
        (CONF_EXPERT_POLL_INTERVAL, MIN_EXPERT_POLL_INTERVAL_MINUTES),
    ],
)
async def test_an_interval_below_its_floor_is_saved_as_the_floor(hass, key, floor):
    """A stray "1" would poll the portal continuously; the form raises it."""
    entry = await _setup(
        hass, _entry(hass, {CONF_EXPERT_WRITE: True, CONF_EXPERT_AUTO_POLL: True})
    )

    await _submit_options(hass, entry, {key: 1})

    assert entry.options[key] == floor


async def test_a_slot_name_is_stored_stripped(hass):
    """Whitespace around a name would travel into the entity name."""
    entry = await _setup(
        hass,
        _entry(
            hass,
            {
                CONF_EXPERT_WRITE: True,
                CONF_EXPERT_SLOT_ID_TEMPLATE % 1: EV_A,
            },
        ),
    )

    await _submit_options(
        hass, entry, {CONF_EXPERT_SLOT_NAME_TEMPLATE % 1: "  Living room  "}
    )

    assert entry.options[CONF_EXPERT_SLOT_NAME_TEMPLATE % 1] == "Living room"


async def test_a_slot_id_is_stored_stripped(hass):
    """Whitespace from a copy/paste would otherwise travel into the request
    URL."""
    entry = await _setup(hass, _entry(hass, {CONF_EXPERT_WRITE: True}))

    await _submit_options(
        hass, entry, {CONF_EXPERT_SLOT_ID_TEMPLATE % 1: f"  {EV_A}  "}
    )

    assert entry.options[CONF_EXPERT_SLOT_ID_TEMPLATE % 1] == EV_A


async def test_a_rejected_form_shows_what_the_user_typed(hass):
    """The redisplay prefills from user_input, not from the stored options -
    otherwise a validation error would throw away everything else the user
    had just entered."""
    entry = await _setup(hass, _entry(hass, {CONF_EXPERT_WRITE: True}))

    result = await _submit_options(
        hass,
        entry,
        {
            CONF_EXPERT_SLOT_ID_TEMPLATE % 1: "abc",
            CONF_EXPERT_SLOT_NAME_TEMPLATE % 2: "typed but not saved",
        },
    )

    suggestions = {
        str(marker): (marker.description or {}).get("suggested_value")
        for marker in result["data_schema"].schema
    }
    assert suggestions[CONF_EXPERT_SLOT_NAME_TEMPLATE % 2] == "typed but not saved"


async def test_saving_keeps_options_that_are_not_form_fields(hass):
    """The options dict is REPLACED with what the step returns, so anything
    not on the form has to be merged back in. The cached module list is the
    one that matters: losing it costs another portal login on the next
    discovery."""
    from custom_components.wemportal.const import CONF_EXPERT_MODULE_LIST

    cached = [{"index": "6", "label": "Heat pump"}]
    entry = await _setup(
        hass, _entry(hass, {CONF_EXPERT_WRITE: True, CONF_EXPERT_MODULE_LIST: cached})
    )

    await _submit_options(hass, entry, {CONF_SCAN_INTERVAL_API: 600})

    assert entry.options[CONF_EXPERT_MODULE_LIST] == cached
    assert entry.options[CONF_SCAN_INTERVAL_API] == 600


async def test_update_timeout_is_counted_and_reported(hass, monkeypatch):
    """asyncio.timeout CANCELS the task; CancelledError is a BaseException,
    so the coordinator's `except Exception` never saw it and num_failed was
    never incremented - the extra backoff stayed off for the one failure mode
    where waiting longer matters most.
    """
    import asyncio as _asyncio

    from homeassistant.helpers.update_coordinator import UpdateFailed

    from custom_components.wemportal import coordinator as coord_mod

    entry = await _setup(hass, _entry(hass))
    coordinator = entry.runtime_data.coordinator
    before = coordinator.num_failed

    monkeypatch.setattr(coord_mod, "DEFAULT_TIMEOUT", 0.05)

    async def never_returns(*_args, **_kwargs):
        await _asyncio.sleep(5)

    # Only for this one cycle: left in place, it also swallows what Home
    # Assistant writes to disk when the test's instance stops.
    with monkeypatch.context() as hanging:
        hanging.setattr(hass, "async_add_executor_job", never_returns)
        with pytest.raises(UpdateFailed, match="[Tt]imed out"):
            await coordinator._async_update_data()

    assert coordinator.num_failed == before + 1, (
        "a timeout did not count as a failure, so the backoff never engages"
    )


async def test_a_busy_api_does_not_trigger_the_recovery_swap(hass, monkeypatch):
    """A lock timeout means "still busy", not "session corrupted".

    Treated as the latter, the coordinator re-instantiated the api - closing
    the HTTP sessions the still-running thread was using and handing the next
    poll a FRESH lock, so the two ran concurrently against a portal that was
    already too slow.
    """
    from homeassistant.helpers.update_coordinator import UpdateFailed

    from custom_components.wemportal.exceptions import ApiBusyError

    entry = await _setup(hass, _entry(hass))
    coordinator = entry.runtime_data.coordinator
    api_before = coordinator.api
    coordinator.num_failed = 1  # one more failure would trip the swap

    def busy(self, *_args, **_kwargs):
        raise ApiBusyError("Timed out waiting for the connection to become free")

    monkeypatch.setattr(WemPortalApi, "fetch_data", busy)

    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()

    assert coordinator.api is api_before, "a busy api was replaced as if broken"


async def test_a_tick_that_read_nothing_does_not_end_an_outage(hass, monkeypatch):
    """`both` mode with the API not due and the scrape failed or held back:
    nothing was read, and counting it as a working cycle cleared the failure
    count of an API that failed on every tick it was due."""
    entry = await _setup(hass, _entry(hass))
    coordinator = entry.runtime_data.coordinator
    coordinator.num_failed = 2
    coordinator.num_auth_failed = 2

    def read_nothing(self, *_args, **_kwargs):
        self.last_cycle_read_nothing = True
        return self.data

    monkeypatch.setattr(WemPortalApi, "fetch_data", read_nothing)

    await coordinator._async_update_data()

    assert coordinator.num_failed == 2, "a tick that read nothing ended the outage"
    assert coordinator.num_auth_failed == 2


def _read_nothing(logged_in):
    def fetch(self, *_args, **_kwargs):
        self.last_cycle_read_nothing = True
        self.login_went_through = logged_in
        return self.data

    return fetch


async def test_a_login_that_worked_ends_the_auth_streak_even_if_nothing_was_read(
    hass, monkeypatch
):
    """The streak counts logins refused IN A ROW, and a login that went
    through ends it whatever else the tick read. Left standing across such a
    tick, a later refusal asked for new credentials that had just worked."""
    entry = await _setup(hass, _entry(hass))
    coordinator = entry.runtime_data.coordinator
    coordinator.num_failed = 2
    coordinator.num_auth_failed = 2
    monkeypatch.setattr(WemPortalApi, "fetch_data", _read_nothing(logged_in=True))

    await coordinator._async_update_data()

    assert coordinator.num_auth_failed == 0
    assert coordinator.num_failed == 2


async def test_a_login_made_by_a_write_ends_the_auth_streak(hass, monkeypatch):
    """The streak counts refusals IN A ROW. A write that logged in between two
    refused cycles broke the row, and the next refusal was still counted as
    the third - asking for new credentials that had just worked."""
    from homeassistant.helpers.update_coordinator import UpdateFailed

    from custom_components.wemportal.exceptions import AuthError

    entry = await _setup(hass, _entry(hass))
    coordinator = entry.runtime_data.coordinator
    coordinator.num_auth_failed = 2
    coordinator.api.login_went_through = True  # what the write's login left

    def refused(self, *_args, **_kwargs):
        raise AuthError("login refused")

    monkeypatch.setattr(WemPortalApi, "fetch_data", refused)

    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()

    assert coordinator.num_auth_failed == 1


async def test_a_login_earlier_in_the_refused_cycle_ends_the_auth_streak(
    hass, monkeypatch
):
    """A cycle that logged in, then had its relogin after a 401 refused: the
    login broke the row, yet the refusal was counted onto the old streak as
    the third - asking for new credentials that had worked moments before."""
    from homeassistant.helpers.update_coordinator import UpdateFailed

    from custom_components.wemportal.exceptions import AuthError

    entry = await _setup(hass, _entry(hass))
    coordinator = entry.runtime_data.coordinator
    coordinator.num_auth_failed = 2

    def logged_in_then_refused(self, *_args, **_kwargs):
        self.login_went_through = True
        raise AuthError("relogin refused")

    monkeypatch.setattr(WemPortalApi, "fetch_data", logged_in_then_refused)

    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()

    assert coordinator.num_auth_failed == 1


async def test_a_login_before_a_turned_away_relogin_ends_the_auth_streak(
    hass, monkeypatch
):
    """The firewall's refusal says nothing about the password, but the login
    before it did. Left on the api, that proof went with it when a failed
    setup rebuilt the api, while the account kept the count - and the next
    setup's refusal asked for new credentials that had just worked."""
    from homeassistant.helpers.update_coordinator import UpdateFailed

    from custom_components.wemportal.exceptions import LoginRefused

    entry = await _setup(hass, _entry(hass))
    coordinator = entry.runtime_data.coordinator
    coordinator.num_auth_failed = 2
    coordinator._account_state.auth_failures = 2

    def logged_in_then_turned_away(self, *_args, **_kwargs):
        self.login_went_through = True
        raise LoginRefused("HTTP 403, no status or message in the answer")

    monkeypatch.setattr(WemPortalApi, "fetch_data", logged_in_then_turned_away)

    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()

    assert coordinator._account_state.auth_failures == 0
    assert coordinator.num_auth_failed == 0


async def test_a_tick_that_read_nothing_still_publishes_what_it_changed(
    hass, monkeypatch
):
    """A scrape failing for the third time blanks its values in place, in a
    cycle that read nothing. Staying in the outage must not keep that from
    the entities, which went on showing the old values."""
    from homeassistant.helpers.update_coordinator import UpdateFailed

    entry = await _setup(hass, _entry(hass))
    coordinator = entry.runtime_data.coordinator
    coordinator.last_update_success = False
    coordinator.last_exception = UpdateFailed("the portal answered 500")
    told = []
    coordinator.async_add_listener(lambda: told.append(1))
    monkeypatch.setattr(WemPortalApi, "fetch_data", _read_nothing(logged_in=False))

    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()

    assert told, "the entities were not told"


async def test_a_tick_that_read_nothing_leaves_home_assistant_in_its_outage(
    hass, monkeypatch
):
    """Returned normally, it told Home Assistant the outage was over: a
    "recovered" line, and a fresh error the next time the API failed."""
    from homeassistant.helpers.update_coordinator import UpdateFailed

    entry = await _setup(hass, _entry(hass))
    coordinator = entry.runtime_data.coordinator
    coordinator.num_failed = 2
    coordinator.last_update_success = False
    coordinator.last_exception = UpdateFailed("the portal answered 500")
    monkeypatch.setattr(WemPortalApi, "fetch_data", _read_nothing(logged_in=False))

    with pytest.raises(UpdateFailed, match="answered 500"):
        await coordinator._async_update_data()
    assert coordinator.num_failed == 2


async def test_ticks_that_read_nothing_keep_the_outage_reason_as_it_was(
    hass, monkeypatch
):
    """Each such tick wrapped the reason Home Assistant held, which was the
    previous tick's own wrapping: "still: still: still: ..." as the
    coordinator's last_exception, one layer per cycle of the outage."""
    from homeassistant.helpers.update_coordinator import UpdateFailed

    entry = await _setup(hass, _entry(hass))
    coordinator = entry.runtime_data.coordinator
    coordinator.last_update_success = False
    coordinator.last_exception = UpdateFailed("the portal answered 500")
    monkeypatch.setattr(WemPortalApi, "fetch_data", _read_nothing(logged_in=False))

    await coordinator.async_refresh()
    await coordinator.async_refresh()

    assert str(coordinator.last_exception) == "the portal answered 500"


async def test_a_tick_that_read_nothing_is_not_logged_as_skipped(
    hass, monkeypatch, caplog
):
    """It ran - only nothing was due or the scrape failed - yet the debug log
    said "Skipping this cycle" with an error from cycles ago, as if that error
    had stopped this one."""
    from homeassistant.helpers.update_coordinator import UpdateFailed

    entry = await _setup(hass, _entry(hass))
    coordinator = entry.runtime_data.coordinator
    coordinator.last_update_success = False
    coordinator.last_exception = UpdateFailed("the portal answered 500")
    monkeypatch.setattr(WemPortalApi, "fetch_data", _read_nothing(logged_in=False))
    caplog.set_level(logging.DEBUG, logger="custom_components.wemportal")

    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()

    assert "Skipping this cycle" not in caplog.text
    assert "Nothing read this cycle" in caplog.text


async def test_a_busy_api_counts_neither_for_nor_against_the_credentials(
    hass, monkeypatch
):
    """A cycle that never took the lock asked the portal nothing.

    Both counters answer questions this cycle has no evidence about.
    num_failed drives the backoff and, since the tolerance, whether the
    entities stay visible - and nothing is broken, so raising it would make a
    busy moment look like an outage. num_auth_failed is reset by any cycle
    that reached the portal WITHOUT an auth failure, because that is evidence
    the credentials are fine; a cycle that sent no request is not.

    Written down as a test because the code says only why this clause comes
    before the WemPortalError one, and a review read the two silences as
    oversights.
    """
    from homeassistant.helpers.update_coordinator import UpdateFailed

    from custom_components.wemportal.exceptions import ApiBusyError

    entry = await _setup(hass, _entry(hass))
    coordinator = entry.runtime_data.coordinator
    failures_before = coordinator.num_failed
    coordinator.num_auth_failed = 2  # a streak that must neither grow nor end

    def busy(self, *_args, **_kwargs):
        raise ApiBusyError("Timed out waiting for the connection to become free")

    monkeypatch.setattr(WemPortalApi, "fetch_data", busy)

    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()

    assert coordinator.num_failed == failures_before, (
        "a cycle that sent no request was counted as a failed one, which "
        "backs the portal off and can take the entities off the dashboard"
    )
    assert coordinator.num_auth_failed == 2, (
        "a cycle that never asked the portal was taken as proof the "
        "credentials are fine"
    )


async def test_a_cycle_that_ran_out_of_time_keeps_its_connection(hass, monkeypatch):
    """A worker that stopped on its own deadline says "too slow", not
    "session broken".

    Handled by the generic WemPortalError branch it would trip the transport
    reset on the second failure - throwing away a warm session, and making
    the next cycle open a fresh login at the very portal that was already
    answering too slowly to finish in time.
    """
    from homeassistant.helpers.update_coordinator import UpdateFailed

    from custom_components.wemportal.exceptions import PollDeadlineExceeded

    entry = await _setup(hass, _entry(hass))
    coordinator = entry.runtime_data.coordinator
    coordinator.num_failed = 1  # one more failure would trip the reset

    resets = []
    monkeypatch.setattr(
        WemPortalApi, "reset_transport", lambda self: resets.append(True)
    )

    def out_of_time(self, *_args, **_kwargs):
        raise PollDeadlineExceeded("passed its 330s budget and stopped")

    monkeypatch.setattr(WemPortalApi, "fetch_data", out_of_time)

    with pytest.raises(UpdateFailed, match="budget"):
        await coordinator._async_update_data()

    assert resets == [], "a slow cycle had its connection reset as if broken"


async def test_a_cycle_that_ran_out_of_time_still_counts_as_a_failure(
    hass, monkeypatch
):
    """Unlike a busy api, this cycle really did fail to deliver readings.

    The backoff that gives a struggling portal more room is exactly what is
    wanted here, so the failure has to be counted - just not as an AUTH
    failure, which would march towards a reauth prompt for credentials that
    were never in question.
    """
    from homeassistant.helpers.update_coordinator import UpdateFailed

    from custom_components.wemportal.exceptions import PollDeadlineExceeded

    entry = await _setup(hass, _entry(hass))
    coordinator = entry.runtime_data.coordinator
    failures_before = coordinator.num_failed
    coordinator.num_auth_failed = 2

    def out_of_time(self, *_args, **_kwargs):
        raise PollDeadlineExceeded("passed its 330s budget and stopped")

    monkeypatch.setattr(WemPortalApi, "fetch_data", out_of_time)

    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()

    assert coordinator.num_failed == failures_before + 1, (
        "the cycle delivered nothing but did not count as a failure, so the "
        "backoff never engages"
    )
    assert coordinator.num_auth_failed == 0, (
        "a slow portal moved the integration towards a reauth prompt"
    )


async def test_a_good_cycle_between_two_bad_ones_keeps_the_entities(hass, monkeypatch):
    """The tolerated failure is a CONSECUTIVE one, so a success must clear it.

    Every branch that counts a failure was tested; the success that resets
    the count was not. Left standing, the counter only climbs, and the first
    hiccup after weeks of clean polling arrives as the second failure - so
    the tolerance expires on exactly the outage it was written for, and the
    dashboard empties anyway.
    """
    entry = await _setup(hass, _entry(hass))
    coordinator = entry.runtime_data.coordinator

    cycles = iter([ForbiddenError("blocked"), _fake_data(), ForbiddenError("blocked")])

    def next_cycle(self, *_args, **_kwargs):
        outcome = next(cycles)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(WemPortalApi, "fetch_data", next_cycle)

    for _ in range(3):
        await coordinator.async_refresh()
        await hass.async_block_till_done()

    assert coordinator.num_failed == 1, (
        "the successful cycle in between did not clear the failure count"
    )
    outside = next(
        state
        for state in hass.states.async_all("sensor")
        if "outside_temperature" in state.entity_id
    )
    assert outside.state != STATE_UNAVAILABLE, (
        "one failed cycle emptied the dashboard, though it is the one case "
        "the tolerance exists for"
    )


async def test_expert_service_refuses_an_unconfigured_parameter(hass):
    """Without this the service is a generic write primitive for ANY
    parameter of the installation, including ones never surfaced in Home
    Assistant - the opt-in option and a hard-to-guess id are obscurity,
    not access control."""
    await _setup(hass, _entry(hass, _expert_options()))

    with pytest.raises(ServiceValidationError) as excinfo:
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SET_EXPERT_PARAMETER,
            {"entityvalue": EV_B, "value": 30},
            blocking=True,
        )

    assert excinfo.value.translation_key == "expert_parameter_not_configured"


async def test_the_service_calls_a_value_the_device_does_not_offer_a_wrong_request(
    hass, monkeypatch
):
    """Not a failure of the system: the caller asked for something the
    parameter does not take. Home Assistant keeps that out of the error log,
    but only if it is raised as what it is."""
    from custom_components.wemportal.exceptions import ValueNotOffered

    await _setup(hass, _entry(hass, _expert_options()))

    def refuse(self, *_args, **_kwargs):
        raise ValueNotOffered("Value 99 not allowed; device accepts 10..50")

    monkeypatch.setattr(expert_writer.WemPortalExpertClient, "write_parameter", refuse)

    with pytest.raises(ServiceValidationError) as excinfo:
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SET_EXPERT_PARAMETER,
            {"entityvalue": EV_A, "value": 99},
            blocking=True,
        )

    assert excinfo.value.translation_key == "expert_value_not_offered"


async def test_expert_service_refuses_a_non_admin(hass, hass_read_only_user):
    """It writes real settings on a heating system, so it is an admin
    service. A plain registration lets any authenticated user call it."""
    from homeassistant.core import Context
    from homeassistant.exceptions import Unauthorized

    await _setup(hass, _entry(hass, _expert_options()))

    read_only = Context(user_id=hass_read_only_user.id)

    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SET_EXPERT_PARAMETER,
            {"entityvalue": EV_A, "value": 30},
            blocking=True,
            context=read_only,
        )


async def test_auth_failures_survive_setup_retries(hass, monkeypatch):
    """A failed first refresh makes Home Assistant retry the whole setup, and
    every retry builds a fresh coordinator. With the counter living on the
    coordinator it restarted at zero each time, so the reauth threshold was
    unreachable during startup - a password changed while Home Assistant was
    off left the entry retrying forever instead of asking for new credentials.
    """
    from homeassistant.exceptions import ConfigEntryAuthFailed

    from custom_components.wemportal import coordinator as coord_mod
    from custom_components.wemportal.const import AUTH_ERROR_ESCALATION_THRESHOLD

    entry = _entry(hass)
    # Where a retry's first refresh runs: an entry outside it no longer owns
    # the account's auth streak.
    entry.mock_state(hass, ConfigEntryState.SETUP_IN_PROGRESS)

    def bad_credentials(self, *_args, **_kwargs):
        raise AuthError("Login failed: Invalid username or password.")

    monkeypatch.setattr(WemPortalApi, "fetch_data", bad_credentials)

    raised = None
    for _ in range(AUTH_ERROR_ESCALATION_THRESHOLD):
        # A fresh coordinator per attempt, exactly like a setup retry.
        coordinator = coord_mod.WemPortalDataUpdateCoordinator(
            hass, WemPortalApi(USER, "secret"), entry, timedelta(seconds=300)
        )
        try:
            await coordinator._async_update_data()
        except ConfigEntryAuthFailed as exc:
            raised = exc
            break
        except Exception:  # noqa: BLE001, S112
            # Every failure except the one under test is uninteresting here:
            # what is being counted is how many attempts it takes to escalate.
            continue

    assert raised is not None, (
        "the reauth threshold was never reached across setup retries"
    )
    coord_mod.forget_auth_failures(entry.data[CONF_USERNAME])


async def test_a_successful_cycle_clears_the_auth_failure_count(hass):
    """A transient login hiccup must not accumulate towards reauth forever."""
    from custom_components.wemportal.models import account_state

    entry = await _setup(hass, _entry(hass))
    account_state(USER).auth_failures = 2

    await entry.runtime_data.coordinator._async_update_data()

    assert account_state(USER).auth_failures == 0


async def test_entities_of_an_offline_device_go_unavailable(hass, monkeypatch):
    """One device offline among several must not keep serving its last
    readings as current - while the healthy device stays untouched."""
    two_devices = {
        "1234": {
            "1234-ConnectionStatus": Reading(
                value="online",
                unit=None,
                platform="sensor",
                friendly_name="Connection Status",
                parameter_id="ConnectionStatus",
            ),
            "Outside temperature": _sensor(),
        },
        "5678": {
            "5678-ConnectionStatus": Reading(
                value="offline",
                unit=None,
                platform="sensor",
                friendly_name="Connection Status",
                parameter_id="ConnectionStatus",
            ),
            "Outside temperature": _sensor(),
        },
    }
    monkeypatch.setattr(
        WemPortalApi, "fetch_data", lambda self, *_args, **_kwargs: two_devices
    )

    await _setup(hass, _entry(hass))

    def _state(entity_id_part, device):
        return next(
            s
            for s in hass.states.async_all("sensor")
            if entity_id_part in s.entity_id and device in s.entity_id
        )

    assert _state("outside_temperature", "1234").state == "12.5"
    assert _state("outside_temperature", "5678").state == "unavailable"
    # The diagnostic sensor must survive - it is what explains the rest.
    assert _state("connection_status", "5678").state == "offline"


async def test_an_outage_past_the_tolerance_stops_showing_the_last_reading(
    hass, monkeypatch
):
    """The one-failed-cycle tolerance has to be able to expire.

    Home Assistant notifies listeners on the refresh that FAILS FIRST and on
    none after it, so an entity only ever re-reads `available` while the
    count still sits inside the tolerance. Past it nothing is published
    again, and the pre-outage reading stands as current for as long as the
    outage lasts - which is the opposite of what a tolerance is.

    Driven through async_refresh rather than _async_update_data: the part
    under test is Home Assistant's own notification path, and calling the
    update directly steps around it.
    """
    from custom_components.wemportal.exceptions import WemPortalError

    def reading():
        return next(
            state
            for state in hass.states.async_all("sensor")
            if "outside_temperature" in state.entity_id
        )

    entry = await _setup(hass, _entry(hass))
    assert reading().state == "12.5", "the reading under test was never published"

    def refusing_portal(self, *_args, **_kwargs):
        raise WemPortalError("portal unavailable")

    monkeypatch.setattr(WemPortalApi, "fetch_data", refusing_portal)

    for _ in range(3):
        await entry.runtime_data.coordinator.async_refresh()
        await hass.async_block_till_done()

    assert reading().state == "unavailable", (
        f"three failed cycles in, the sensor still reads {reading().state} as "
        "a current value"
    )


async def test_setup_backfills_the_account_unique_id(hass):
    """Entries created before unique_ids were used have none, so the
    duplicate check cannot see them at all."""
    entry = _entry(hass)
    assert entry.unique_id is None

    await _setup(hass, entry)

    assert entry.unique_id == USER


async def test_a_duplicate_account_is_not_given_a_second_unique_id(hass):
    """Two entries for one account is exactly what the unique_id prevents
    from now on - but an installation that already has both must still load
    rather than fail on a duplicate id."""
    first = _entry(hass)
    second = _entry(hass)

    # Setting up the component sets up EVERY entry of the domain, so one
    # call covers both - and which of them is reached first is not defined.
    await _setup(hass, first)

    ids = sorted(
        (e.unique_id for e in (first, second)), key=lambda unique_id: unique_id or ""
    )
    assert ids == [None, USER], "the account id must be claimed exactly once"
    assert first.state is ConfigEntryState.LOADED
    assert second.state is ConfigEntryState.LOADED, (
        "a pre-existing duplicate must still load, not fail on a clashing id"
    )


async def test_an_unload_stops_an_expert_write_before_it_reaches_the_portal(hass):
    """A write in flight when the entry goes away must not reach the portal.

    Nothing here can cancel it: the portal call runs in an executor thread,
    and a thread cannot be killed from outside. What stops it is the abort
    gate the client is handed and checks after the login and again directly
    before the writing request. This is that gate, seen from the outside -
    the entity was removed, so the next check must refuse.

    Used to be phrased as "the background task is cancelled". The write is
    awaited by its caller now, so there is no task to cancel and never was
    the thing that stopped it.
    """
    from custom_components.wemportal.exceptions import ExpertOperationAborted

    entry = await _setup(hass, _entry(hass, _expert_options()))
    entities = entry.runtime_data.expert.entities
    assert entities, "no expert entity was created"
    entity = entities[0]
    owner = entry.runtime_data

    entity._raise_if_gone(owner)  # not removed yet: the gate must let this pass

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    with pytest.raises(ExpertOperationAborted):
        entity._raise_if_gone(owner)


async def test_a_non_auth_failure_breaks_the_auth_streak(hass, monkeypatch):
    """The threshold is documented as CONSECUTIVE auth failures.

    The counter only ever went up, though: a timeout, a maintenance window or
    a 403 in between left it standing, so auth failures spread over hours - a
    portal that hands out the odd login page - still added up to a reauth
    prompt for credentials that were correct the whole time.
    """
    from homeassistant.helpers.update_coordinator import UpdateFailed

    from custom_components.wemportal.exceptions import WemPortalError

    entry = await _setup(hass, _entry(hass))
    coordinator = entry.runtime_data.coordinator

    failures = []

    def flaky(self, *_args, **_kwargs):
        raise failures.pop(0)

    monkeypatch.setattr(WemPortalApi, "fetch_data", flaky)

    # Two auth failures, then something entirely unrelated.
    failures.extend(
        [
            AuthError("login page"),
            AuthError("login page"),
            WemPortalError("portal unreachable"),
        ]
    )
    # UpdateFailed, not a bare Exception: catching anything would pass just as
    # happily on a TypeError from a mistyped test double.
    for _ in range(3):
        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()

    assert coordinator.num_auth_failed == 0, "the streak was not broken"
    from custom_components.wemportal.models import account_state

    assert account_state(USER).auth_failures == 0


async def test_the_entry_carries_no_update_listener(hass):
    """Home Assistant's own deprecation check is `if entry.update_listeners`.

    Keeping one while the flows reload is what breaks in 2026.12, so this
    pins the decision rather than the symptom - a listener added back later
    would reintroduce the double reload silently.
    """
    entry = await _setup(hass, _entry(hass))

    assert not entry.update_listeners


async def test_recovery_resets_the_connection_and_keeps_everything_else(
    hass, monkeypatch
):
    """After repeated errors the integration recovers by dropping its HTTP
    state - not by rebuilding the api object.

    Rebuilding meant copying nine pieces of state across by hand, so every new
    field was a new chance to forget one, and two were forgotten in practice.
    It also reset things nobody intended: the statistics and circuit-times
    timestamps are portal RATE LIMITS, and a fresh object handed out a fresh
    lock while a poll thread still held the old one.

    So this pins both halves: the transport is gone, everything else is not.
    """

    from homeassistant.helpers.update_coordinator import UpdateFailed

    from custom_components.wemportal.exceptions import WemPortalError

    entry = await _setup(hass, _entry(hass))
    coordinator = entry.runtime_data.coordinator
    api = coordinator.api

    # Aware, like the value the api itself stores: a naive one would raise
    # TypeError the moment _scrape_is_due subtracts it.
    stamp = dt_util.as_local(datetime(2026, 8, 2, 12, 0, 0, tzinfo=UTC))
    api.spider_wait_interval, api.spider_retry_count = 3, 3
    api.last_scraping_update = stamp
    api.last_statistics_fetch = 111.0
    api._last_circuit_times_fetch = {"1234-x": 222.0}
    api._blocked_until, api._expert_blocked_until = 333.0, 444.0
    api.expert_cookies = {"cookies": {"ASP.NET_SessionId": "abc"}}
    api.device_types = {"1234": 2}
    api.scraper_device_id = "1234"
    api.modules = {"1234": {}}
    api.valid_login = True
    lock_before = api._api_lock

    # Rebinding a field is not the same as releasing the socket behind it.
    closed_transports = []

    class _ClosingSession:
        def close(self):
            closed_transports.append("session")

    class _ClosingScraper:
        def close(self):
            closed_transports.append("scraper")

    api.session = _ClosingSession()
    api._scraper = _ClosingScraper()

    monkeypatch.setattr(
        WemPortalApi,
        "fetch_data",
        lambda self, *_args, **_kwargs: (_ for _ in ()).throw(
            WemPortalError("portal broken")
        ),
    )

    # The recovery runs from the second consecutive failure onwards.
    for _ in range(2):
        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()

    # The transport is what recovery is for.
    assert api.valid_login is False, "the login was not invalidated"
    assert api.session is None
    assert api._scraper is None
    # An attribute check alone passes for a recovery that only drops the
    # reference and leaves both connections open to the collector.
    assert closed_transports == ["session", "scraper"], closed_transports

    # Everything else has to survive, or the recovery becomes the problem.
    assert (api.spider_wait_interval, api.spider_retry_count) == (3, 3)
    assert api.last_scraping_update == stamp
    assert api.last_statistics_fetch == 111.0, "an hourly rate limit was reset"
    assert api._last_circuit_times_fetch == {"1234-x": 222.0}, "rate limit reset"
    assert (api._blocked_until, api._expert_blocked_until) == (333.0, 444.0)
    assert api.expert_cookies["cookies"]["ASP.NET_SessionId"] == "abc"
    assert api.device_types == {"1234": 2}
    assert api.scraper_device_id == "1234"
    assert api.modules == {"1234": {}}
    assert api._api_lock is lock_before, "a running poll would hold the old lock"

    # And the object everyone else refers to is still the one in use.
    assert coordinator.api is api
    assert entry.runtime_data.api is api


async def test_a_setup_that_fails_late_leaves_no_service_behind(hass, monkeypatch):
    """The service is registered one line before the auto-poll is set up.

    A failure between the two never reaches async_unload_entry - Home
    Assistant only unloads entries that finished setting up - so the domain
    service stayed registered with nothing loaded to serve it. The next call
    to it then failed somewhere deeper instead of simply not existing.
    """
    from custom_components.wemportal.coordinator import (
        WemPortalDataUpdateCoordinator,
    )
    from custom_components.wemportal.expert_controller import ExpertController

    monkeypatch.setattr(
        ExpertController,
        "setup_auto_poll",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError("poll setup broke")
        ),
    )

    coordinators = []
    original = WemPortalDataUpdateCoordinator.__init__

    def _remember(self, *args, **kwargs):
        original(self, *args, **kwargs)
        coordinators.append(self)

    monkeypatch.setattr(WemPortalDataUpdateCoordinator, "__init__", _remember)

    entry = _entry(hass, {CONF_EXPERT_WRITE: True})
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert coordinators, "no coordinator was built, so this proves nothing"
    coordinator = coordinators[-1]

    from custom_components.wemportal.holiday import SERVICE_SET_HOLIDAY

    assert not hass.services.has_service(DOMAIN, SERVICE_SET_EXPERT_PARAMETER), (
        "a failed setup left its expert service registered"
    )
    assert not hass.services.has_service(DOMAIN, SERVICE_SET_HOLIDAY), (
        "a failed setup left its holiday service registered"
    )

    # And nothing may keep polling for it. Home Assistant does not unload an
    # entry whose setup failed, so by this point the platforms are forwarded,
    # their entities have subscribed, and the coordinator's refresh timer is
    # armed - it would go on asking the portal on its interval for an entry
    # the user sees as failed, against an account blocked for 12 hours past
    # 10,000 requests.
    #
    # Found on HA 2024.12, which left the timer running (its harness reported
    # it as lingering); releases from 2026.7 tear it down themselves, so with
    # the 2026.9 floor this assertion is a statement of the contract rather
    # than the thing that catches it - kept, because the shutdown call it
    # vouches for is still ours to make. No mutation for it: one would survive
    # on every version the harness runs.
    assert coordinator._unsub_refresh is None, (
        "the coordinator of a failed entry is still scheduled to poll"
    )


async def test_the_recovery_runs_off_the_event_loop(hass, monkeypatch):
    """The reset takes the shared api lock, so it must not run on the loop.

    Waiting for a threading lock on the event loop stalls everything Home
    Assistant does for as long as the write it waits for takes - which is
    precisely the situation the lock exists for. Asserting on the THREAD
    rather than on the call: patching async_add_executor_job away would make
    a direct call look identical.
    """
    from homeassistant.helpers.update_coordinator import UpdateFailed

    from custom_components.wemportal.exceptions import WemPortalError

    entry = await _setup(hass, _entry(hass))
    coordinator = entry.runtime_data.coordinator

    loop_thread = threading.get_ident()
    seen = []
    monkeypatch.setattr(
        WemPortalApi,
        "reset_transport",
        lambda self: seen.append(threading.get_ident()),
    )
    monkeypatch.setattr(
        WemPortalApi,
        "fetch_data",
        lambda self, *_args, **_kwargs: (_ for _ in ()).throw(
            WemPortalError("portal broken")
        ),
    )

    for _ in range(2):
        with pytest.raises(UpdateFailed):
            await coordinator._async_update_data()

    assert seen, "the recovery never ran"
    assert loop_thread not in seen, "the recovery ran on the event loop"


async def test_a_failed_platform_setup_does_not_leak_the_store(hass, monkeypatch):
    """Home Assistant only calls async_unload_entry for an entry that
    finished setting up.

    Everything after the store is published therefore has to clean up after
    itself; without that the store and its two HTTP sessions were left
    behind - once more on every setup retry, which is exactly when platform
    setup tends to fail.
    """
    entry = _entry(hass)

    async def boom(*_args, **_kwargs):
        raise RuntimeError("platform setup exploded")

    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", boom)

    # Home Assistant catches the failure and marks the entry as errored
    # rather than propagating, which is exactly why the cleanup has to happen
    # inside async_setup_entry.
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert not hasattr(entry, "runtime_data")


async def test_a_write_is_abandoned_when_its_entry_is_reloaded(hass, monkeypatch):
    """Checking that the entry id is still present is not enough.

    A reload puts a NEW store under the SAME id while the running write still
    holds the old entry and api, and the store is removed only after the
    platforms are down - so for the whole teardown the id is still there too.
    """
    entry = await _setup(
        hass,
        _entry(
            hass,
            options={
                CONF_EXPERT_WRITE: True,
                CONF_EXPERT_SLOT_ID_TEMPLATE % 1: EV_A,
                CONF_EXPERT_SLOT_NAME_TEMPLATE % 1: "Slot",
            },
        ),
    )

    def reload_midway(self, *_args, **_kwargs):
        # The reload happens WHILE the write runs, which is the whole point:
        # the store the handler captured is replaced by an equivalent one
        # under the same id. Swapping it before the call would simply hand
        # the handler the new store and prove nothing.
        import dataclasses

        entry.runtime_data = dataclasses.replace(entry.runtime_data)
        self._abort_check()
        raise AssertionError("the write continued after the reload")

    monkeypatch.setattr(
        expert_writer.WemPortalExpertClient, "write_parameter", reload_midway
    )

    with pytest.raises(HomeAssistantError) as excinfo:
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SET_EXPERT_PARAMETER,
            {"entityvalue": EV_A, "value": 21.0},
            blocking=True,
        )

    assert excinfo.value.translation_key == "expert_write_stopped"
    assert "reloaded" in excinfo.value.translation_placeholders["error"]


async def test_a_write_is_abandoned_while_the_entry_is_unloading(hass, monkeypatch):
    """The store survives until the platforms are down, so its presence says
    nothing during a teardown. The flag is set before that starts."""
    entry = await _setup(
        hass,
        _entry(
            hass,
            options={
                CONF_EXPERT_WRITE: True,
                CONF_EXPERT_SLOT_ID_TEMPLATE % 1: EV_A,
                CONF_EXPERT_SLOT_NAME_TEMPLATE % 1: "Slot",
            },
        ),
    )
    # Exactly what async_unload_entry sets before unloading the platforms.
    entry.runtime_data.unloading = True

    def never(self, *_args, **_kwargs):
        raise AssertionError("the write continued during the unload")

    monkeypatch.setattr(expert_writer.WemPortalExpertClient, "write_parameter", never)

    with pytest.raises(HomeAssistantError) as excinfo:
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SET_EXPERT_PARAMETER,
            {"entityvalue": EV_A, "value": 21.0},
            blocking=True,
        )

    assert excinfo.value.translation_key == "expert_write_stopped"
    assert "unloaded" in excinfo.value.translation_placeholders["error"]


async def test_unloading_is_flagged_before_the_platforms_come_down(hass, monkeypatch):
    """Ordering is the whole point, so the flag is checked at the moment the
    platforms start unloading.

    Unloading the platforms is the slow part, and the store is only removed
    afterwards - so anything already talking to the portal in a worker thread
    has to learn about the teardown at its next gate, not at the end of it.
    A test that sets the flag itself would pass with the production code
    removed; this one drives the real unload.
    """
    entry = await _setup(hass, _entry(hass))
    # Held by reference: Home Assistant drops runtime_data once the unload
    # finishes, but this object is what a running write is looking at.
    data = entry.runtime_data
    seen = {}
    original = hass.config_entries.async_unload_platforms

    async def check_when_platforms_unload(entry_arg, platforms):
        seen["flagged"] = data.unloading
        return await original(entry_arg, platforms)

    monkeypatch.setattr(
        hass.config_entries, "async_unload_platforms", check_when_platforms_unload
    )

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert seen["flagged"] is True, "the teardown was only announced afterwards"


async def test_a_refused_unload_leaves_the_entry_writeable(hass, monkeypatch):
    """A platform may refuse to unload, and Home Assistant then leaves the
    entry loaded and polling. It has to stay writeable too.

    The teardown is announced before the platforms come down, which is right -
    but the announcement was never taken back. A refused unload therefore left
    an entry that kept working in every respect except that every write, from
    an entity or from the service, answered "the integration is being
    unloaded" until Home Assistant restarted.
    """
    entry = await _setup(hass, _entry(hass))
    data = entry.runtime_data

    async def refuse(*_args, **_kwargs):
        return False

    monkeypatch.setattr(hass.config_entries, "async_unload_platforms", refuse)

    assert await hass.config_entries.async_unload(entry.entry_id) is False
    await hass.async_block_till_done()

    assert data.unloading is False, (
        "the entry stayed flagged as unloading and can no longer be written to"
    )
    assert data.why_not_current(entry) is None

    # The refusal left the entry running with its refresh timer armed - which
    # is exactly why the flag has to be taken back. Home Assistant now holds
    # the entry in FAILED_UNLOAD and refuses to unload it again, so the only
    # way to leave a clean event loop behind is to stop the coordinator
    # directly.
    await data.coordinator.async_shutdown()
    await hass.async_block_till_done()


async def test_a_refused_unload_restores_services_a_concurrent_unload_removed(
    hass, monkeypatch
):
    """A refused unload has to put the shared services back, not just the flag.

    `unloading` is set before the slow platform unload. A second entry coming
    down in that window sees this one as already gone - is_still_serving reads
    the flag - and releases the shared domain services. If this entry's own
    unload is then refused, it stays loaded, but the services it needs left
    with the other entry and never came back: every write and every set_holiday
    call failed until a restart. The two proofs either side of this each cover
    one half - a parallel release, and the flag being taken back - but not
    their composition, which is the only order that leaves a loaded entry
    without its services.
    """
    import custom_components.wemportal as integration
    from custom_components.wemportal import holiday
    from custom_components.wemportal.holiday import SERVICE_SET_HOLIDAY

    entry_a = await _setup(hass, _entry(hass, {CONF_EXPERT_WRITE: True}))
    entry_b = await _setup(hass, _entry(hass, {CONF_EXPERT_WRITE: True}))
    data_a = entry_a.runtime_data
    data_b = entry_b.runtime_data
    assert hass.services.has_service(DOMAIN, SERVICE_SET_EXPERT_PARAMETER)
    assert hass.services.has_service(DOMAIN, SERVICE_SET_HOLIDAY)

    async def release_from_the_other_entry_then_refuse(*_args, **_kwargs):
        # The other entry, unloading in the window this one has opened, sees it
        # as already gone and takes the shared services down - and only then is
        # this entry's own unload refused.
        integration._async_release_expert_service(hass, entry_a)
        holiday.async_release_holiday_service(hass, entry_a)
        assert not hass.services.has_service(DOMAIN, SERVICE_SET_EXPERT_PARAMETER)
        assert not hass.services.has_service(DOMAIN, SERVICE_SET_HOLIDAY)
        return False

    monkeypatch.setattr(
        hass.config_entries,
        "async_unload_platforms",
        release_from_the_other_entry_then_refuse,
    )

    assert await hass.config_entries.async_unload(entry_b.entry_id) is False
    await hass.async_block_till_done()

    assert hass.services.has_service(DOMAIN, SERVICE_SET_EXPERT_PARAMETER), (
        "the refused unload left the expert service gone though the entry stays"
    )
    assert hass.services.has_service(DOMAIN, SERVICE_SET_HOLIDAY), (
        "the refused unload left the holiday service gone though the entry stays"
    )

    await data_a.coordinator.async_shutdown()
    await data_b.coordinator.async_shutdown()
    await hass.async_block_till_done()


async def test_a_setup_that_fails_after_forwarding_takes_the_platforms_back_down(
    hass, monkeypatch
):
    """Home Assistant does not unload an entry whose setup failed.

    Everything forwarded before the failure therefore stayed registered:
    entities belonging to an entry the user sees as failed, unavailable and
    un-reloadable, and one more set of them on every setup retry. The failure
    is injected at the same place as the service test above - the only window
    in which the platforms are up and the setup can still fail.
    """
    from custom_components.wemportal.expert_controller import ExpertController

    monkeypatch.setattr(
        ExpertController,
        "setup_auto_poll",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError("poll setup broke")
        ),
    )

    unloaded = []
    original = hass.config_entries.async_unload_platforms

    async def record(entry_arg, platforms):
        unloaded.append(list(platforms))
        return await original(entry_arg, platforms)

    monkeypatch.setattr(hass.config_entries, "async_unload_platforms", record)

    entry = _entry(hass, {CONF_EXPERT_WRITE: True})
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert unloaded, "the platforms were left registered on a failed setup"
    assert set(unloaded[0]) == set(PLATFORMS)


async def test_a_cancelled_setup_is_rolled_back_like_a_failed_one(hass, monkeypatch):
    """A setup can end without an Exception, and that is not a rare corner.

    Home Assistant cancels a setup task on shutdown and when the setup takes
    too long, and asyncio.CancelledError is a BaseException - so `except
    Exception` around the rollback is simply not entered. What the failure
    path exists to take back is then left exactly where it was: the platforms
    forwarded so far, the coordinator with its refresh timer armed, the store
    with two open HTTP sessions. Injected at the same place as the test above,
    which is the only window where the platforms are up and setup can still
    end early.
    """
    from custom_components.wemportal.expert_controller import ExpertController

    monkeypatch.setattr(
        ExpertController,
        "setup_auto_poll",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(asyncio.CancelledError()),
    )

    unloaded = []
    original = hass.config_entries.async_unload_platforms

    async def record(entry_arg, platforms):
        unloaded.append(list(platforms))
        return await original(entry_arg, platforms)

    monkeypatch.setattr(hass.config_entries, "async_unload_platforms", record)

    entry = _entry(hass, {CONF_EXPERT_WRITE: True})
    # Not asserted as raising: Home Assistant handles the cancellation of a
    # setup task itself, so what reaches this line says nothing about whether
    # the rollback ran. What the entry is left holding does.
    await hass.config_entries.async_setup(entry.entry_id)

    assert unloaded, "a cancelled setup left its platforms registered"
    assert not hasattr(entry, "runtime_data"), (
        "a cancelled setup left its store published"
    )


async def test_one_bad_batch_is_not_blamed_on_every_configured_id(hass, monkeypatch):
    """Two ids requested, both failed: that is one bad batch, not two bad ids.

    Counting it per id told the user to go and fix settings that were fine -
    a persistent notification per parameter, on a portal hiccup.
    """
    entry, scheduled, raised_issues = await _auto_poll_entry(
        hass,
        monkeypatch,
        lambda ids: {entityvalue: None for entityvalue in ids},
        entityvalues=[EV_A, EV_B],
    )
    poll = scheduled[-1]

    for _ in range(5):
        await poll(None)
        await hass.async_block_till_done()

    assert not entry.runtime_data.expert.fail_counts, (
        "a failed batch was counted against the ids it consists of"
    )
    assert raised_issues == []


async def test_a_single_configured_id_is_still_reported(hass, monkeypatch):
    """The rule above needs a second id to mean anything.

    With one configured parameter "all of them failed" is true every time it
    fails, so applying the batch rule there would silence the notification for
    exactly the installation that has the least other evidence - the same trap
    as refusing a read that named no JobID.
    """
    entry, scheduled, raised_issues = await _auto_poll_entry(
        hass,
        monkeypatch,
        lambda ids: {entityvalue: None for entityvalue in ids},
    )
    poll = scheduled[-1]

    for _ in range(4):
        await poll(None)
        await hass.async_block_till_done()

    assert entry.runtime_data.expert.fail_counts[EV_A] == 3
    assert len(raised_issues) == 1
    # It was requested and failed, so the portal is a candidate too - the
    # read-failures wording must not assert the configuration is wrong.
    assert raised_issues[0]["translation_key"] == "expert_poll_read_failures"


async def test_the_rescan_option_also_marks_a_refused_module(hass):
    """The module this button exists for is the one with an EMPTY list.

    A module the portal refused keeps `parameters: {}` plus its timestamp, so
    it is retried once a day rather than never. Testing the stored list for
    truthiness instead of presence skipped exactly those - the button did
    nothing for the only case where waiting a day is the wrong answer.
    """
    entry = await _setup(hass, _entry(hass))
    api = entry.runtime_data.api
    api.modules = {
        "1234": {
            (0, 1): {
                "Index": 0,
                "Type": 1,
                "Name": "Heat pump",
                "parameters": {},
                "parameters_fetched_at": 9999.0,
            }
        }
    }

    await _open_options(hass, entry, "rescan_parameters")

    assert api.modules["1234"][(0, 1)]["parameters_fetched_at"] == 0


async def test_a_requested_rescan_outlives_the_reload_the_dialog_triggers(hass):
    """The request went to the api object and nowhere else.

    That object is rebuilt from the persisted module cache on every reload -
    and the step this button hands the user back to is the settings form,
    whose save schedules exactly that reload. The most natural next click
    therefore undid the rescan, as did any restart before the next cycle,
    with nothing anywhere saying so.
    """
    from custom_components.wemportal.coordinator import get_modules_store
    from custom_components.wemportal.utils import deserialize_modules

    entry = await _setup(hass, _entry(hass))
    entry.runtime_data.api.modules = {
        "1234": {
            (0, 1): {
                "Index": 0,
                "Type": 1,
                "Name": "Heat pump",
                "parameters": {"P": {}},
                "parameters_fetched_at": 9999.0,
            }
        }
    }

    await _open_options(hass, entry, "rescan_parameters")

    persisted = deserialize_modules(
        await get_modules_store(hass, entry.entry_id).async_load()
    )
    module = persisted.get("1234", {}).get((0, 1), {})
    assert module.get("parameters_fetched_at") == 0, (
        "the rescan was never written to disk, so the reload the settings "
        f"form schedules puts the old timestamp straight back: {module}"
    )


async def test_the_rescan_save_takes_the_coordinator_store_lock(hass):
    """The rescan opened the module store itself, outside _store_writes - the
    lock the unload awaits. A write there could re-create a store a removal had
    just deleted, or an older cycle save could land on top of the marks.
    Through the coordinator it takes the lock: held, it holds the rescan back,
    and it is the coordinator's OWN store that gets written, not a fresh handle
    that sidesteps the lock.
    """
    entry = await _setup(hass, _entry(hass))
    coordinator = entry.runtime_data.coordinator
    coordinator.api.modules = {
        "1234": {
            (0, 1): {
                "Index": 0,
                "Type": 1,
                "Name": "Heat pump",
                "parameters": {"P": {}},
                "parameters_fetched_at": 9999.0,
            }
        }
    }

    saved = asyncio.Event()

    async def record_save(_data):
        saved.set()

    coordinator._modules_store.async_save = record_save

    await coordinator._store_writes.acquire()
    try:
        rescan = hass.async_create_task(_open_options(hass, entry, "rescan_parameters"))
        # The rescan should reach the store lock and block there; give it time
        # to, and to finish early if it wrongly sidesteps the lock.
        for _ in range(50):
            await asyncio.sleep(0.01)
            if rescan.done() or saved.is_set():
                break
        assert not saved.is_set() and not rescan.done(), (
            "the rescan wrote / finished while _store_writes was held, so it "
            "does not go through the lock the unload waits on"
        )
    finally:
        coordinator._store_writes.release()
        await rescan
    assert saved.is_set(), (
        "the rescan never wrote the coordinator's own store - it opened a "
        "fresh handle that sidesteps the store lock"
    )


async def test_the_rescan_option_makes_no_portal_requests(hass):
    """Doing the reads here would put a multi-second round trip inside a
    dialog and duplicate the rate limiting the normal path already has."""
    entry = await _setup(hass, _entry(hass))
    api = entry.runtime_data.api
    api.modules = {
        "1234": {
            (0, 1): {
                "Index": 0,
                "Type": 1,
                "Name": "Heat pump",
                "parameters": {"P": {}},
                "parameters_fetched_at": 1.0,
            }
        }
    }
    calls = []
    api.make_api_call = lambda url, **_kwargs: calls.append(url)

    await _open_options(hass, entry, "rescan_parameters")

    assert calls == []


async def test_an_unreadable_scraper_device_id_stops_setup_instead_of_re_deciding(
    hass, monkeypatch
):
    """The stored id is what keeps scraped sensors on one device across mode
    switches - and with it, their history.

    A read that fails was logged at debug and setup carried on as if nothing
    had ever been stored, which makes the api decide the id again. Where
    that decision now lands somewhere else, every scraped sensor gets a new
    unique_id: new entities, and the old history orphaned. Refusing to set
    up is recoverable; that is not.
    """
    import custom_components.wemportal as integration

    class _UnreadableStore:
        async def async_load(self):
            raise HomeAssistantError("the file is not readable")

    # The module that READS the name, not the one that defines it: __init__
    # imports it by name, so patching coordinator would leave this test
    # watching something the setup path never looks at.
    monkeypatch.setattr(
        integration,
        "get_scraper_device_store",
        lambda *_args, **_kwargs: _UnreadableStore(),
    )

    entry = _entry(hass, {CONF_MODE: "web"})
    # Home Assistant catches ConfigEntryNotReady itself and parks the entry
    # for a retry, so the state is what says whether setup refused.
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY, (
        "setup carried on without the stored id, which re-decides it"
    )


class _MovedAsideStore:
    """A store whose file Home Assistant could not decode: moved aside as
    `.corrupt.<time>` and loading as None. A stand-in, because the test
    harness replaces the file storage with a dict and never decodes."""

    def __init__(self, directory, name="wemportal_entry_scraper_device"):
        self.key = name
        self.path = str(directory / name)
        self.corrupt_copy = directory / f"{name}.corrupt.2026-10-31T00:00:00+00:00"
        self.corrupt_copy.write_text('{"version": 1, "data": "12', encoding="utf-8")

    async def async_load(self):
        return None

    async def async_remove(self):
        pass


async def test_a_corrupt_scraper_device_id_stops_setup_instead_of_re_deciding(
    hass, monkeypatch, tmp_path
):
    """The same loss by another road: Home Assistant does not raise on a
    corrupt store file. It moves the file aside as `.corrupt.<time>`, raises
    a repair issue and loads None - which reads exactly like a fresh install,
    so the api decided the id again.
    """
    import custom_components.wemportal as integration

    store = _MovedAsideStore(tmp_path)
    monkeypatch.setattr(
        integration, "get_scraper_device_store", lambda *_args, **_kwargs: store
    )

    entry = _entry(hass, {CONF_MODE: "web"})
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY, (
        "setup read a corrupt id as no id at all, which re-decides it"
    )


async def test_a_corrupt_scraper_device_id_does_not_stop_an_api_entry(
    hass, monkeypatch, tmp_path
):
    """`api` mode never reads the id and never saves one, so nothing replaces
    the moved file: a copy left from an earlier mode shut the entry out for
    good, over an id it does not use. Moving to a scraping mode asks again."""
    import custom_components.wemportal as integration

    store = _MovedAsideStore(tmp_path)
    monkeypatch.setattr(
        integration, "get_scraper_device_store", lambda *_args, **_kwargs: store
    )

    entry = await _setup(hass, _entry(hass, {CONF_MODE: "api"}))

    assert entry.state is ConfigEntryState.LOADED


async def test_an_unreadable_scraper_device_id_does_not_stop_an_api_entry(
    hass, monkeypatch
):
    """The same reasoning for a file that cannot be read at all."""
    import custom_components.wemportal as integration

    class _UnreadableStore:
        async def async_load(self):
            raise HomeAssistantError("the file is not readable")

    monkeypatch.setattr(
        integration,
        "get_scraper_device_store",
        lambda *_args, **_kwargs: _UnreadableStore(),
    )

    entry = await _setup(hass, _entry(hass, {CONF_MODE: "api"}))

    assert entry.state is ConfigEntryState.LOADED


async def test_a_corrupt_copy_that_cannot_be_deleted_does_not_stop_a_removal(
    hass, monkeypatch, tmp_path, caplog
):
    """The steps after it clean up the issues and the account's state, and a
    copy left behind says so itself the next time it matters."""
    from custom_components.wemportal import coordinator as coordinator_module

    store = _MovedAsideStore(tmp_path)
    monkeypatch.setattr(
        coordinator_module, "get_scraper_device_store", lambda *_args: store
    )

    def refuse(_path):
        raise PermissionError("read-only")

    monkeypatch.setattr(coordinator_module.os, "remove", refuse)

    await coordinator_module.async_remove_scraper_device_store(hass, "entry")

    assert "could not be deleted" in caplog.text


async def test_removing_an_entry_takes_the_corrupt_copy_with_it(
    hass, monkeypatch, tmp_path
):
    from custom_components.wemportal import coordinator as coordinator_module

    store = _MovedAsideStore(tmp_path)
    monkeypatch.setattr(
        coordinator_module, "get_scraper_device_store", lambda *_args: store
    )
    entry = await _setup(hass, _entry(hass))

    await hass.config_entries.async_remove(entry.entry_id)

    assert not store.corrupt_copy.exists()


async def test_removing_an_entry_takes_the_day_cycles_corrupt_copy_with_it(
    hass, monkeypatch, tmp_path
):
    from custom_components.wemportal import coordinator as coordinator_module

    store = _MovedAsideStore(tmp_path, "wemportal_entry_statistics")
    monkeypatch.setattr(
        coordinator_module, "get_statistics_store", lambda *_args: store
    )
    entry = await _setup(hass, _entry(hass))

    await hass.config_entries.async_remove(entry.entry_id)

    assert not store.corrupt_copy.exists()


@pytest.mark.parametrize(
    ("failure_name", "said"),
    [
        ("PortalMaintenanceError", "maintenance"),
        ("PollDeadlineExceeded", "deadline"),
    ],
)
async def test_a_lasting_outage_is_announced_once_not_every_cycle(
    hass, caplog, monkeypatch, failure_name, said
):
    """Both of these last far longer than one cycle.

    A maintenance window runs for hours while the poll runs every few
    minutes, and a portal too slow to answer stays too slow. Each cycle wrote
    its own warning, which is the same flood the API paths were carrying -
    and a real maintenance window in August produced exactly that.
    """
    import logging

    from custom_components.wemportal import exceptions

    failure = getattr(exceptions, failure_name)("the portal is not answering")
    entry = await _setup(hass, _entry(hass))

    def fails(*_args, **_kwargs):
        raise failure

    monkeypatch.setattr(entry.runtime_data.api, "fetch_data", fails)

    announced = []
    for _cycle in range(3):
        caplog.clear()
        with caplog.at_level(logging.DEBUG):
            await entry.runtime_data.coordinator.async_refresh()
        announced.append(
            [
                record
                for record in caplog.records
                # Ours only, told apart by the FILE. Home Assistant's own
                # coordinator logs the same failure through the logger it was
                # handed - ours - so the name cannot separate them, which is
                # also why its lines reach the user as "from a custom
                # integration". Its once-per-outage line is the behaviour
                # being copied here, not the one under test.
                if record.filename == "coordinator.py"
                and record.levelno >= logging.INFO
                and said in record.getMessage().lower()
            ]
        )

    assert len(announced[0]) == 1, f"the start of the outage must be said: {announced}"
    assert not announced[1] and not announced[2], (
        f"the same outage was announced again: {announced[1:]}"
    )


async def test_an_outage_after_a_good_cycle_is_announced_again(
    hass, caplog, monkeypatch
):
    """The record must be forgotten when the portal answers, or it only ever
    grows and the second maintenance window of the week passes in silence.

    One failed cycle, not three: past the tolerated number of failures the
    coordinator resets the transport before the next attempt, so the "good"
    cycle in the middle would not be one.
    """
    import logging

    from custom_components.wemportal.exceptions import PortalMaintenanceError

    entry = await _setup(hass, _entry(hass))
    coordinator = entry.runtime_data.coordinator
    readings = dict(coordinator.data)

    def fails(*_args, **_kwargs):
        raise PortalMaintenanceError("down until 18:00")

    def works(*_args, **_kwargs):
        return readings

    monkeypatch.setattr(entry.runtime_data.api, "fetch_data", fails)
    await coordinator.async_refresh()

    monkeypatch.setattr(entry.runtime_data.api, "fetch_data", works)
    await coordinator.async_refresh()
    assert coordinator.last_update_success, (
        "the cycle in between has to actually succeed, or this proves nothing"
    )

    monkeypatch.setattr(entry.runtime_data.api, "fetch_data", fails)
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        await coordinator.async_refresh()

    assert [
        record
        for record in caplog.records
        if record.filename == "coordinator.py"
        and record.levelno >= logging.INFO
        and "maintenance" in record.getMessage().lower()
    ], "an outage after a good cycle was not announced"


async def test_a_failed_cycle_is_not_introduced_twice(hass, monkeypatch):
    """Home Assistant logs a failed refresh as "Error fetching <name> data:"
    followed by the reason. Our reason began with "Error fetching data from
    wemportal:" as well, so every such line said it twice."""
    from homeassistant.helpers.update_coordinator import UpdateFailed

    from custom_components.wemportal.exceptions import WemPortalError

    entry = await _setup(hass, _entry(hass))
    coordinator = entry.runtime_data.coordinator

    def fails(self, *_args, **_kwargs):
        raise WemPortalError("the portal said no")

    monkeypatch.setattr(WemPortalApi, "fetch_data", fails)

    with pytest.raises(UpdateFailed) as excinfo:
        await coordinator._async_update_data()

    assert str(excinfo.value) == "the portal said no"


async def test_an_unexpected_failure_is_not_introduced_twice(hass, monkeypatch):
    from homeassistant.helpers.update_coordinator import UpdateFailed

    entry = await _setup(hass, _entry(hass))
    coordinator = entry.runtime_data.coordinator

    def breaks(self, *_args, **_kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(WemPortalApi, "fetch_data", breaks)

    with pytest.raises(UpdateFailed) as excinfo:
        await coordinator._async_update_data()

    assert str(excinfo.value) == "Unexpected error: boom"


def _coordinator_lines(caplog, at_least):
    return [
        record
        for record in caplog.records
        if record.name.endswith("wemportal.coordinator") and record.levelno >= at_least
    ]


async def test_a_portal_that_keeps_timing_out_is_announced_once(
    hass, monkeypatch, caplog
):
    """A cycle that runs out of time wrote a warning every cycle, beside the
    error Home Assistant writes once - a hanging portal filled the log."""
    import asyncio as _asyncio
    import logging

    from homeassistant.helpers.update_coordinator import UpdateFailed

    from custom_components.wemportal import coordinator as coord_mod

    entry = await _setup(hass, _entry(hass))
    coordinator = entry.runtime_data.coordinator
    monkeypatch.setattr(coord_mod, "DEFAULT_TIMEOUT", 0.05)

    async def never_returns(*_args, **_kwargs):
        await _asyncio.sleep(5)

    async def time_out_once():
        coordinator.num_failed = 0  # past the backoff gate, which is not tested here
        caplog.clear()
        with monkeypatch.context() as hanging, caplog.at_level(logging.DEBUG):
            hanging.setattr(hass, "async_add_executor_job", never_returns)
            with pytest.raises(UpdateFailed):
                await coordinator._async_update_data()
        return _coordinator_lines(caplog, logging.INFO)

    said = [await time_out_once() for _cycle in range(3)]
    assert len(said[0]) == 1, "the first timeout must be announced"
    assert not said[1] and not said[2], f"announced again: {said[1:]}"

    await coordinator._async_update_data()
    assert len(await time_out_once()) == 1, "a new outage after a good cycle is news"


async def test_an_unexpected_failure_is_warned_once_with_its_traceback(
    hass, monkeypatch, caplog
):
    """A bug, so a warning and the traceback that makes it findable - once,
    not on every cycle it keeps happening."""
    import logging

    from homeassistant.helpers.update_coordinator import UpdateFailed

    entry = await _setup(hass, _entry(hass))
    coordinator = entry.runtime_data.coordinator

    def breaks(self, *_args, **_kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(WemPortalApi, "fetch_data", breaks)
    said = []
    for _cycle in range(3):
        coordinator.num_failed = 0
        caplog.clear()
        with caplog.at_level(logging.DEBUG), pytest.raises(UpdateFailed):
            await coordinator._async_update_data()
        said.append(_coordinator_lines(caplog, logging.INFO))

    (first,) = said[0]
    assert first.levelno == logging.WARNING and first.exc_info, first
    assert not said[1] and not said[2], f"warned again: {said[1:]}"


async def test_a_login_turned_away_once_is_neither_a_warning_nor_a_password(
    hass, monkeypatch, caplog
):
    """The cycle failed and is counted, so the one-cycle tolerance and the
    backoff apply as to any failure. It is not an auth failure - nothing was
    said about the password - and not a warning of ours either: Home
    Assistant's own "Error fetching" line already reports the failed cycle."""
    import logging

    from homeassistant.helpers.update_coordinator import UpdateFailed

    from custom_components.wemportal.exceptions import LoginRefused

    entry = await _setup(hass, _entry(hass))
    coordinator = entry.runtime_data.coordinator
    failures_before = coordinator.num_failed
    coordinator.num_auth_failed = 2

    def turned_away(self, *_args, **_kwargs):
        raise LoginRefused("HTTP 403, no status or message in the answer")

    monkeypatch.setattr(WemPortalApi, "fetch_data", turned_away)
    caplog.clear()

    with caplog.at_level(logging.INFO), pytest.raises(UpdateFailed):
        await coordinator._async_update_data()

    assert coordinator.num_failed == failures_before + 1
    assert coordinator.num_auth_failed == 2, (
        "a firewall's refusal moved the integration towards a reauth prompt, "
        "or cleared a streak it knows nothing about"
    )
    ours = [
        record
        for record in caplog.records
        if record.name.startswith("custom_components.wemportal")
        and record.levelno >= logging.WARNING
    ]
    assert not ours, [record.getMessage() for record in ours]


async def test_a_refused_expert_write_is_not_logged_again_as_an_error(
    hass, monkeypatch, caplog
):
    """The client says a refusal once, at the volume the streak calls for.
    The service then logged the same 403 as an ERROR "write failed" - the
    entity's write, which says it through the raised error alone, did not."""
    import logging

    entry = await _setup(hass, _entry(hass, _expert_options()))
    assert entry.state is ConfigEntryState.LOADED

    def refused(self, entityvalue, value, **_kwargs):
        raise ForbiddenError("WEM Portal returned 403 for the parameter write.")

    monkeypatch.setattr(expert_writer.WemPortalExpertClient, "write_parameter", refused)

    with caplog.at_level(logging.WARNING), pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SET_EXPERT_PARAMETER,
            {"entityvalue": EV_A, "value": 30},
            blocking=True,
        )

    ours = [
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("custom_components.wemportal")
        and record.levelno >= logging.ERROR
    ]
    assert not ours, ours


async def test_an_expert_id_reported_as_failing_is_asked_once_a_day(hass, monkeypatch):
    """An id whose dialog never fills costs seven requests per read, against
    one for a working id, and the poll went on asking every cycle after the
    repair had already said it was broken - with ten such slots at the
    15-minute floor, about a third of the portal's budget. Once reported it
    is asked once a day; a write that works brings it back at once."""
    from custom_components.wemportal import expert_controller

    now = [1000.0]
    monkeypatch.setattr(expert_controller, "monotonic", lambda: now[0], raising=False)
    reads = []

    def never_answers(ids):
        reads.append(list(ids))
        return dict.fromkeys(ids)

    _entry_obj, scheduled, _ = await _auto_poll_entry(hass, monkeypatch, never_answers)
    for _ in range(expert_controller.FAILURES_BEFORE_NOTIFYING):
        await scheduled[-1](None)
    reads.clear()

    await scheduled[-1](None)
    assert reads == [], f"a reported id was asked again on the next cycle: {reads}"

    now[0] += 24 * 3600
    await scheduled[-1](None)
    assert reads == [[EV_A]], "a reported id was never asked again"

    await scheduled[-1](None)
    assert reads == [[EV_A]], "the daily read started a new day of asking"


async def test_an_outage_after_one_id_was_reported_is_not_blamed_on_the_other(
    hass, monkeypatch
):
    """With one of two ids reported and sitting out, a cycle asks only the
    other - and an outage then failed it alone, outside the "whole batch
    failed" rule. Three hours of outage reported a healthy parameter and set
    it aside for a day."""
    from custom_components.wemportal import expert_controller

    now = [1000.0]
    monkeypatch.setattr(expert_controller, "monotonic", lambda: now[0], raising=False)
    healthy = expert_writer.ExpertParameterState(21.0, [0.0, 100.0], {})
    outage = {"on": False}

    def reader(ids):
        answers = dict.fromkeys(ids)
        if EV_B in ids and not outage["on"]:
            answers[EV_B] = healthy
        return answers

    entry, scheduled, _ = await _auto_poll_entry(
        hass, monkeypatch, reader, entityvalues=[EV_A, EV_B]
    )
    controller = entry.runtime_data.expert
    for _ in range(expert_controller.FAILURES_BEFORE_NOTIFYING):
        await scheduled[-1](None)
        await hass.async_block_till_done()
    assert EV_A in controller.fail_notified, "the control case reported nothing"

    outage["on"] = True
    for _ in range(expert_controller.FAILURES_BEFORE_NOTIFYING + 1):
        await scheduled[-1](None)
        await hass.async_block_till_done()

    assert EV_B not in controller.fail_notified
    assert controller.fail_counts.get(EV_B, 0) == 0, (
        "an outage was counted against the one id the cycle asked for"
    )


async def test_a_cycle_that_stops_before_reading_keeps_the_days_try(hass, monkeypatch):
    """A reported id is asked once a day, and the day's try was taken when
    the list was built. A cycle that then stopped before reading - a write
    in progress, a busy lock, a refusal - used it up, and the id waited
    another day without having been asked."""
    from custom_components.wemportal import expert_controller

    now = [1000.0]
    monkeypatch.setattr(expert_controller, "monotonic", lambda: now[0], raising=False)
    reads = []

    def never_answers(ids):
        reads.append(list(ids))
        return dict.fromkeys(ids)

    entry, scheduled, _ = await _auto_poll_entry(hass, monkeypatch, never_answers)
    for _ in range(expert_controller.FAILURES_BEFORE_NOTIFYING):
        await scheduled[-1](None)
    entity = entry.runtime_data.expert.entities[0]
    now[0] += expert_controller.REPORTED_ID_RETRY_SECONDS
    reads.clear()

    entity._write_in_progress = True
    await scheduled[-1](None)
    entity._write_in_progress = False
    assert reads == [], "the control case read during a write"
    await scheduled[-1](None)

    assert reads == [[EV_A]], "a cycle that never read used up the day's try"


async def test_an_id_that_answered_again_is_asked_every_cycle_again(hass, monkeypatch):
    """The once-a-day rule is for an id that keeps failing. One that answered
    has ended its streak, and kept on the daily clock it would go unasked
    for a day the next time it failed."""
    from custom_components.wemportal import expert_controller

    now = [1000.0]
    monkeypatch.setattr(expert_controller, "monotonic", lambda: now[0], raising=False)
    healthy = expert_writer.ExpertParameterState(21.0, [0.0, 100.0], {})
    answers = {"on": False}
    reads = []

    def reader(ids):
        reads.append(list(ids))
        return {EV_A: healthy if answers["on"] else None}

    _entry_obj, scheduled, _ = await _auto_poll_entry(hass, monkeypatch, reader)
    for _ in range(expert_controller.FAILURES_BEFORE_NOTIFYING):
        await scheduled[-1](None)
    now[0] += expert_controller.REPORTED_ID_RETRY_SECONDS
    answers["on"] = True
    await scheduled[-1](None)
    answers["on"] = False
    reads.clear()

    await scheduled[-1](None)
    await scheduled[-1](None)

    assert reads == [[EV_A], [EV_A]], f"an id that answered was rationed: {reads}"


async def test_an_id_left_out_of_a_cycle_is_not_counted_against_it(hass, monkeypatch):
    """A reported id sits out the cycles between its daily reads, and an id
    that was not asked for is missing from the answer as well - the tally
    read that as one more unreadable id on every cycle it sat out."""
    healthy = expert_writer.ExpertParameterState(21.0, [0.0, 100.0], {})
    entry, scheduled, _ = await _auto_poll_entry(
        hass,
        monkeypatch,
        lambda ids: {EV_B: healthy} if EV_B in ids else {},
        entityvalues=[EV_A, EV_B],
    )
    for _ in range(5):
        await scheduled[-1](None)
        await hass.async_block_till_done()

    assert entry.runtime_data.expert.fail_counts[EV_A] == 3, (
        "an id the cycle never asked for was counted against it"
    )


async def test_a_refused_poll_is_not_announced_a_second_time(hass, monkeypatch, caplog):
    """The refusal already said itself (expert_writer). The failed poll it
    caused was the third warning for the one event. What the missed polls
    MEAN - values no longer current - is news of its own and stays."""
    import logging

    def refused(_ids):
        raise ForbiddenError("WEM Portal returned 403 for an expert request.")

    # From the setup on: the first refused poll runs there, and a repeat of
    # the same failure is quiet anyway now - checked after it, a refusal
    # handled like any failure would pass unseen.
    with caplog.at_level(logging.WARNING):
        _entry_obj, scheduled, _ = await _auto_poll_entry(hass, monkeypatch, refused)
        await scheduled[-1](None)
        await hass.async_block_till_done()

    said = [
        record.getMessage()
        for record in caplog.records
        if record.name == "custom_components.wemportal.expert_controller"
        and "read failed" in record.getMessage()
    ]
    assert not said, said


@pytest.mark.parametrize(
    ("language", "name", "state"),
    [("en", "Has Errors", "no"), ("de", "Störung vorhanden", "no")],
)
async def test_the_status_sensors_speak_home_assistants_language(
    hass, monkeypatch, language, name, state
):
    """Home Assistant itself has to find the translation - a key it does not
    load shows the entity without a name, whatever the file says."""
    hass.config.language = language
    with_status = {
        "1234": {
            "1234-HasErrors": Reading(
                value="no",
                platform="sensor",
                friendly_name="Has Errors",
                parameter_id="HasErrors",
            ),
        }
    }
    monkeypatch.setattr(
        WemPortalApi, "fetch_data", lambda self, *_args, **_kwargs: with_status
    )

    await _setup(hass, _entry(hass))

    states = [
        found
        for found in hass.states.async_all("sensor")
        if found.attributes.get("friendly_name", "").endswith(name)
    ]
    assert states, [
        found.attributes.get("friendly_name") for found in hass.states.async_all()
    ]
    assert states[0].state == state


@pytest.mark.parametrize("route", ["entity", "service"])
async def test_a_confirmed_write_is_announced_in_home_assistants_language(
    hass, monkeypatch, route
):
    """The success notification was English text built in code, also in a
    German Home Assistant."""
    from custom_components.wemportal import expert_number
    import custom_components.wemportal as integration
    from custom_components.wemportal.const import CONF_EXPERT_NOTIFY_ON_SUCCESS

    hass.config.language = "de"
    announced = []

    def record(_hass, message, title=None, notification_id=None):
        announced.append((title, message))

    monkeypatch.setattr(expert_number.persistent_notification, "async_create", record)
    monkeypatch.setattr(integration.persistent_notification, "async_create", record)
    monkeypatch.setattr(
        expert_writer.WemPortalExpertClient,
        "write_parameter",
        lambda self, entityvalue, value, **_kwargs: expert_writer.ExpertParameterState(
            float(value), [10.0, 20.0, 30.0], {}
        ),
    )
    entry = await _setup(
        hass, _entry(hass, {**_expert_options(), CONF_EXPERT_NOTIFY_ON_SUCCESS: True})
    )

    if route == "entity":
        await entry.runtime_data.expert.entities[0].async_set_native_value(30)
    else:
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SET_EXPERT_PARAMETER,
            {"entityvalue": EV_A, "value": 30},
            blocking=True,
        )
    await hass.async_block_till_done()

    assert announced, "a confirmed write with notifications on announced nothing"
    title, message = announced[0]
    assert title == "WEM-Portal-Fachmann-Schreibvorgang"
    assert message.endswith("gesetzt."), message
    if route == "entity":
        # The slot has no name of its own, so the text names it as Home
        # Assistant does - it said "Expert Parameter 1" in German.
        assert message.startswith("Fachmann-Parameter 1 "), message
