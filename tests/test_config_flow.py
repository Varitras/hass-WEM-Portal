"""The config, reauth and options flows through the real flow manager.

Everything a user ever types at this integration arrives here: the account
in the config flow, a new password in reauth, and every setting - scan
intervals, mode, the expert slots and their discovery - in the options flow.
They are tested against a real Home Assistant so the flow manager itself is
part of the test: which step comes next, what a form reports back, when an
entry is written and when it is reloaded are its rules, not ours.

Split out of test_e2e.py, where they had grown to a third of the file. The
harness they share with the rest of the end-to-end suite - a mock entry, a
finished setup - still lives there and is imported.

Marked `e2e` for the same reason as its neighbour: each test boots a full
Home Assistant instance; the everyday run deselects them (see pytest.ini),
CI runs them with `-m ""`.
"""

import asyncio
from datetime import timedelta

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    CONF_PASSWORD,
    CONF_SCAN_INTERVAL,
    CONF_USERNAME,
)
from homeassistant.data_entry_flow import FlowResultType
from tests.ha_helpers import MockConfigEntry

from custom_components.wemportal.const import (
    CONF_EXPERT_MODULE_ARG,
    CONF_EXPERT_MODULE_LIST,
    CONF_EXPERT_SLOT_ID_TEMPLATE,
    CONF_EXPERT_SLOT_NAME_TEMPLATE,
    CONF_EXPERT_WRITE,
    CONF_LANGUAGE,
    CONF_MODE,
    CONF_SCAN_INTERVAL_API,
    DOMAIN,
)
from custom_components.wemportal.exceptions import (
    AuthError,
    ForbiddenError,
    PortalMaintenanceError,
)
from custom_components.wemportal.wemportalapi import WemPortalApi

# The end-to-end harness these flows are driven through. The two fixtures
# are autouse where they are defined and stay autouse here - importing a
# fixture is how pytest registers it in a second module - which is why they
# look unused to a linter and are not.
from .test_e2e import (  # noqa: F401
    BASE_OPTIONS,
    EV_A,
    EV_B,
    USER,
    _enable_custom_integrations,
    _entry,
    _mock_portal,
    _open_options,
    _setup,
    _submit_options,
)

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(120)]


async def test_config_flow_creates_entry(hass):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    assert result["type"] is FlowResultType.FORM

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_USERNAME: USER,
            CONF_PASSWORD: "secret",
            CONF_LANGUAGE: "en",
            CONF_MODE: "api",
        },
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    # Not the login: Home Assistant names the entry by its title in its own
    # log lines, a setup retry among them.
    assert result["title"] == "WEM Portal"
    assert result["data"][CONF_USERNAME] == USER


async def test_config_flow_rejects_second_entry_for_same_account(hass):
    _entry(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_USERNAME: USER,
            CONF_PASSWORD: "secret",
            CONF_LANGUAGE: "en",
            CONF_MODE: "api",
        },
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


def _blocked_ip(monkeypatch):
    """A portal that is refusing this IP, on whichever login is tried."""

    def refuse(self, *_args, **_kwargs):
        raise ForbiddenError("Rate limited")

    monkeypatch.setattr(WemPortalApi, "api_login", refuse)
    monkeypatch.setattr(WemPortalApi, "web_login", refuse)


async def test_setup_names_a_blocked_ip_as_one(hass, monkeypatch):
    """Reported as "cannot connect", a rate limit reads like a network fault
    and invites an immediate retry - against an IP the portal is refusing for
    twelve hours, where every attempt makes it last longer.

    Driven through the real flow on purpose. The check that existed counted
    occurrences of the error key in the SOURCE and verified the translations,
    which stays green while the handler that produces it is unreachable -
    and a reordered pair of except clauses makes it exactly that.
    """
    _blocked_ip(monkeypatch)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_USERNAME: USER,
            CONF_PASSWORD: "secret",
            CONF_LANGUAGE: "en",
            CONF_MODE: "api",
        },
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "rate_limited"}


async def test_setup_does_not_call_one_turned_away_login_a_block(hass, monkeypatch):
    """A bare 403 on a single login is not the IP block, and "rate limited"
    would send somebody away for hours over a refusal the next attempt does
    not repeat. Driven through the real login, which decides what it was."""
    from custom_components.wemportal import transport

    from .test_hardening import FakeResponse, RecordingSession

    class TurnedAway(RecordingSession):
        def post(self, url, **kwargs):
            return FakeResponse({}, status_code=403, content=b"<html>")

    monkeypatch.setattr(transport.requests, "Session", TurnedAway)
    # The shared fixture stubs the login; this test is about the real one.
    monkeypatch.setattr(
        WemPortalApi, "api_login", transport.WemPortalTransport.api_login
    )

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_USERNAME: USER,
            CONF_PASSWORD: "secret",
            CONF_LANGUAGE: "en",
            CONF_MODE: "api",
        },
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}


async def test_web_setup_does_not_call_one_turned_away_login_a_block(hass, monkeypatch):
    """The `web` twin of the API case above: the setup's web login answered
    403 once and paused everything for fifteen minutes, telling the user the
    network was refused."""
    from custom_components.wemportal import scraper, transport

    from .test_hardening import FakeResponse

    class TurnedAway:
        cookies = {}

        def __init__(self, *_args, **_kwargs):
            self.headers = {}

        def get(self, url, **_kwargs):
            return FakeResponse({}, status_code=403, url=url, content=b"<html>")

        def post(self, url, **_kwargs):
            return FakeResponse({}, status_code=403, url=url, content=b"<html>")

        def close(self):
            pass

    monkeypatch.setattr(scraper.requests, "Session", TurnedAway)
    monkeypatch.setattr(
        WemPortalApi, "web_login", transport.WemPortalTransport.web_login
    )

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_USERNAME: USER,
            CONF_PASSWORD: "secret",
            CONF_LANGUAGE: "en",
            CONF_MODE: "web",
        },
    )

    assert result["errors"] == {"base": "cannot_connect"}
    assert not WemPortalApi(USER, "secret").is_rate_limited()


def _in_maintenance(monkeypatch):
    """A portal down for maintenance, on whichever login is tried."""

    def down(self, *_args, **_kwargs):
        raise PortalMaintenanceError("The portal is down for maintenance")

    monkeypatch.setattr(WemPortalApi, "api_login", down)
    monkeypatch.setattr(WemPortalApi, "web_login", down)


async def test_setup_names_maintenance_as_such(hass, monkeypatch):
    """Reported as "failed to connect" and logged nowhere, maintenance read
    like a network fault - the one cause nothing on this side can fix."""
    _in_maintenance(monkeypatch)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_USERNAME: USER,
            CONF_PASSWORD: "secret",
            CONF_LANGUAGE: "en",
            CONF_MODE: "api",
        },
    )

    assert result["errors"] == {"base": "portal_maintenance"}


async def test_reauthentication_names_maintenance_as_such(hass, monkeypatch):
    entry = await _setup(hass, _entry(hass))
    _in_maintenance(monkeypatch)

    result = await entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: USER, CONF_PASSWORD: "secret"}
    )

    assert result["errors"] == {"base": "portal_maintenance"}


async def test_a_mode_change_names_maintenance_as_such(hass, monkeypatch):
    entry = await _setup(hass, _entry(hass))
    _in_maintenance(monkeypatch)

    result = await _submit_options(hass, entry, {CONF_MODE: "web"})

    assert result["errors"] == {"base": "portal_maintenance"}


async def test_reauthentication_names_a_blocked_ip_as_one(hass, monkeypatch):
    """The same, for the step somebody reaches after the entry has already
    failed - which is where a blocked IP sends them."""
    entry = await _setup(hass, _entry(hass))
    _blocked_ip(monkeypatch)

    result = await entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: USER, CONF_PASSWORD: "secret"}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "rate_limited"}


async def test_a_genuine_connection_problem_is_still_reported_as_one(hass, monkeypatch):
    """The counter-test: naming everything a rate limit would pass the two
    above and tell users to wait twelve hours for a DNS failure."""

    def unreachable(self, *_args, **_kwargs):
        raise OSError("no route to host")

    monkeypatch.setattr(WemPortalApi, "api_login", unreachable)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_USERNAME: USER,
            CONF_PASSWORD: "secret",
            CONF_LANGUAGE: "en",
            CONF_MODE: "api",
        },
    )

    assert result["errors"] == {"base": "cannot_connect"}


async def test_reauth_refuses_a_different_account(hass):
    """Reauth must re-authenticate the SAME account: the username field is
    editable, and silently repointing an entry at another login would move
    every entity to a different installation."""
    entry = await _setup(hass, _entry(hass))

    result = await entry.start_reauth_flow(hass)
    assert result["type"] is FlowResultType.FORM

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_USERNAME: "someone-else@example.org", CONF_PASSWORD: "new"},
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "wrong_account"}
    assert entry.data[CONF_PASSWORD] == "secret", "password must not change"


def _configure_input(**overrides):
    """A complete, valid payload for the `configure` step."""
    data = {
        CONF_SCAN_INTERVAL: 1800,
        CONF_SCAN_INTERVAL_API: 300,
        CONF_LANGUAGE: "en",
        CONF_MODE: "api",
    }
    data.update(overrides)
    return data


async def test_switching_mode_checks_the_transport_it_switches_to(hass, monkeypatch):
    """The two logins are separate, so one working says nothing about the
    other. Setup validates exactly the transport the mode will use; switching
    later did not, so an entry could be moved to a connection its credentials
    do not work on - the dialog reporting success and every update failing.
    """
    entry = await _setup(hass, _entry(hass))

    def refuse_web(self, *_args, **_kwargs):
        raise AuthError("no web login for this account")

    monkeypatch.setattr(WemPortalApi, "web_login", refuse_web)

    result = await _open_options(hass, entry, "configure")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], _configure_input(**{CONF_MODE: "web"})
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_MODE: "invalid_auth"}
    assert entry.options[CONF_MODE] == "api", "the broken mode was saved anyway"


async def test_saving_without_touching_the_mode_costs_no_login(hass, monkeypatch):
    """A save that leaves the mode alone must not spend a portal request -
    least of all the one the portal is most likely to refuse."""
    entry = await _setup(hass, _entry(hass))

    def no_login(self, *_args, **_kwargs):
        raise AssertionError("an unchanged mode was validated against the portal")

    monkeypatch.setattr(WemPortalApi, "api_login", no_login)
    monkeypatch.setattr(WemPortalApi, "web_login", no_login)

    result = await _open_options(hass, entry, "configure")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], _configure_input(**{CONF_SCAN_INTERVAL: 900})
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_options_flow_saves_expert_slots(hass):
    entry = await _setup(hass, _entry(hass))

    result = await _open_options(hass, entry, "configure")
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "configure"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        _configure_input(
            **{
                CONF_EXPERT_WRITE: True,
                CONF_EXPERT_SLOT_NAME_TEMPLATE % 1: "Power limit",
                CONF_EXPERT_SLOT_ID_TEMPLATE % 1: EV_A,
            }
        ),
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_EXPERT_SLOT_ID_TEMPLATE % 1] == EV_A
    assert entry.options[CONF_EXPERT_WRITE] is True


async def test_options_flow_rejects_duplicate_entityvalue(hass):
    """The same parameter in two slots would create two entities writing the
    same value - the dropdown is meant to prevent it, so the save must too."""
    entry = await _setup(hass, _entry(hass))

    result = await _open_options(hass, entry, "configure")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        _configure_input(
            **{
                CONF_EXPERT_SLOT_ID_TEMPLATE % 1: EV_A,
                CONF_EXPERT_SLOT_ID_TEMPLATE % 2: EV_A,
            }
        ),
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"][CONF_EXPERT_SLOT_ID_TEMPLATE % 1] == "duplicate_entityvalue"
    assert result["errors"][CONF_EXPERT_SLOT_ID_TEMPLATE % 2] == "duplicate_entityvalue"


async def test_options_flow_rejects_two_spellings_of_one_entityvalue(hass):
    """Neither slot has to be spelled the canonical way for it to be a duplicate.

    The duplicate set is built canonically - two spellings collapse to one
    entry - but the loop that marks the offending slots compared the raw
    value against that set. Both slots below differ from the canonical
    spelling, so neither matched, no error was set, and the save went
    through with one parameter in two slots. A single UPPERCASE slot beside
    a lowercase one happened to work, because the lowercase one IS the
    canonical spelling and matched - which is why this went unnoticed.
    """
    entry = await _setup(hass, _entry(hass))

    result = await _open_options(hass, entry, "configure")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        _configure_input(
            **{
                CONF_EXPERT_SLOT_ID_TEMPLATE % 1: EV_A.upper(),
                CONF_EXPERT_SLOT_ID_TEMPLATE % 2: "aA" * 18,
            }
        ),
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"][CONF_EXPERT_SLOT_ID_TEMPLATE % 1] == "duplicate_entityvalue"
    assert result["errors"][CONF_EXPERT_SLOT_ID_TEMPLATE % 2] == "duplicate_entityvalue"


async def test_options_flow_rejects_malformed_entityvalue(hass):
    entry = await _setup(hass, _entry(hass))

    result = await _open_options(hass, entry, "configure")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        _configure_input(**{CONF_EXPERT_SLOT_ID_TEMPLATE % 1: "nothex!"}),
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"][CONF_EXPERT_SLOT_ID_TEMPLATE % 1] == "invalid_entityvalue"


async def test_options_flow_without_changes_does_not_reload(hass):
    """Saving an unchanged form must abort instead of writing new options:
    a write reloads the integration and triggers a fresh portal login, which
    counts against the portal's rate limit for nothing.

    The first save is a real change (a fresh entry's options hold only the
    four setup keys, while the form also submits every expert default), so
    the no-op case is the SECOND, identical save.
    """
    entry = await _setup(hass, _entry(hass))

    result = await _open_options(hass, entry, "configure")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], _configure_input()
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY

    result = await _open_options(hass, entry, "configure")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], _configure_input()
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_changes"


async def test_the_expert_client_is_actually_buildable(hass, monkeypatch):
    """The one test that runs _expert_client itself.

    Every discovery test replaces the method with a stub, so its body was
    never executed - including the function-local import that keeps
    curl_cffi out of a normal entry setup. Deleting that import left the
    whole suite green and would have raised NameError on a real user's first
    discovery run.
    """
    from custom_components.wemportal.options_flow import WemportalOptionsFlow

    entry = await _setup(hass, _entry(hass, {CONF_EXPERT_WRITE: True}))
    flow = WemportalOptionsFlow()
    monkeypatch.setattr(type(flow), "config_entry", property(lambda self: entry))

    client = flow._expert_client()

    assert type(client).__name__ == "WemPortalExpertClient"


async def test_an_aborted_discovery_ends_the_flow_instead_of_escaping(
    hass, monkeypatch
):
    """Stopping the worker is half of it; the flow has to end too.

    ExpertOperationAborted is a BaseException, so the `except Exception`
    around both discovery calls does not see it, and Home Assistant's flow
    manager translates only AbortFlow. The teardown therefore stopped the
    portal work and left the flow to die of an uncaught exception - a
    traceback where the user should get a sentence.

    Driven through _run_expert, which both discovery calls go through, rather
    than through the gate: the gate was already covered and is not where this
    went wrong.
    """
    from homeassistant.data_entry_flow import AbortFlow

    from custom_components.wemportal.options_flow import WemportalOptionsFlow
    from custom_components.wemportal.exceptions import ExpertOperationAborted

    entry = await _setup(hass, _entry(hass, {CONF_EXPERT_WRITE: True}))
    flow = WemportalOptionsFlow()
    flow.hass = hass
    monkeypatch.setattr(type(flow), "config_entry", property(lambda self: entry))

    def the_entry_went_away():
        raise ExpertOperationAborted("the integration is being unloaded")

    with pytest.raises(AbortFlow):
        await flow._run_expert(the_entry_went_away)


@pytest.mark.parametrize(
    "step, user_input",
    [
        # A refresh is what makes the module step fetch the list at all; the
        # discovery step calls the portal on any input.
        ("async_step_discover_modules", {"refresh": True}),
        ("async_step_run_discovery", {"modules": ["1"]}),
    ],
)
async def test_the_abort_survives_the_step_that_calls_it(
    hass, monkeypatch, step, user_input
):
    """The translation above is only half the journey - it has to arrive.

    Driven through the FLOW STEP, not through _run_expert: both callers wrap
    it in `except Exception`, and AbortFlow reaches Exception through
    FlowError and HomeAssistantError. So the deliberate stop was caught one
    frame above where it was raised and shown as "discovery_failed" - the
    exact wording the translation exists to avoid. The test that called
    _run_expert directly could not see that, because the swallowing happens
    in the caller.
    """
    from homeassistant.data_entry_flow import AbortFlow

    from custom_components.wemportal import config_flow as flow_module
    from custom_components.wemportal.options_flow import WemportalOptionsFlow
    from custom_components.wemportal.exceptions import ExpertOperationAborted

    entry = await _setup(hass, _entry(hass, {CONF_EXPERT_WRITE: True}))
    flow = WemportalOptionsFlow()
    flow.hass = hass
    monkeypatch.setattr(type(flow), "config_entry", property(lambda self: entry))
    flow._modules = ["1"]
    flow._selected_modules = ["1"]

    class _AbortingClient:
        def __init__(self, *_args, **_kwargs):
            pass

        def __getattr__(self, _name):
            def stop(*_args, **_kwargs):
                raise ExpertOperationAborted("the integration is being unloaded")

            return stop

    monkeypatch.setattr(
        flow_module, "WemPortalExpertClient", _AbortingClient, raising=False
    )
    monkeypatch.setattr(flow, "_expert_client", lambda: _AbortingClient())

    run_step = getattr(flow, step)

    with pytest.raises(AbortFlow):
        await run_step(user_input)


async def test_discovery_stops_when_its_entry_goes_away(hass, monkeypatch):
    """Discovery was the one expert client built without a way to stop.

    It is also the longest sequence there is - a login, the module navigation
    and a form read per module - so an entry unloaded or reloaded while it ran
    had it navigate the portal to the end on credentials and options that were
    no longer current. Every other expert caller had this gate.
    """
    from custom_components.wemportal.options_flow import WemportalOptionsFlow
    from custom_components.wemportal.exceptions import ExpertOperationAborted

    entry = await _setup(hass, _entry(hass, {CONF_EXPERT_WRITE: True}))
    flow = WemportalOptionsFlow()
    monkeypatch.setattr(type(flow), "config_entry", property(lambda self: entry))
    client = flow._expert_client()

    client._check_gates()  # still loaded: the gate has to let this through

    entry.runtime_data.begin_unload()

    with pytest.raises(ExpertOperationAborted):
        client._check_gates()


async def test_discovery_on_an_entry_that_is_not_loaded_honours_the_403_pause(
    hass, monkeypatch
):
    """After a 403 the entry sits in setup retry with no runtime data, and
    discovery built its client without any gate - a full web login and the
    module navigation, sent to a portal refusing this network. The pause is
    the account's and the network's, not the loaded entry's."""
    from custom_components.wemportal.options_flow import WemportalOptionsFlow

    entry = _entry(hass, {CONF_EXPERT_WRITE: True})
    flow = WemportalOptionsFlow()
    monkeypatch.setattr(type(flow), "config_entry", property(lambda self: entry))
    client = flow._expert_client()
    WemPortalApi(USER, "secret")._activate_cooldown("a test")

    with pytest.raises(ForbiddenError):
        client._check_gates()


async def test_discovery_on_an_entry_that_is_not_loaded_starts_the_pause(
    hass, monkeypatch
):
    """The other half: a 403 the search itself meets has to pause the
    account's expert path, or the next search walks straight into it."""
    import time

    from custom_components.wemportal.models import account_state
    from custom_components.wemportal.options_flow import WemportalOptionsFlow

    entry = _entry(hass, {CONF_EXPERT_WRITE: True})
    flow = WemportalOptionsFlow()
    monkeypatch.setattr(type(flow), "config_entry", property(lambda self: entry))
    account_state(USER).expert_blocked_until = 0.0

    refused = type("Refused", (), {"status_code": 403, "url": "", "text": ""})()

    with pytest.raises(ForbiddenError):
        flow._expert_client()._raise_if_forbidden(refused)

    assert account_state(USER).expert_blocked_until > time.monotonic()


async def test_discovery_on_an_entry_that_is_not_loaded_waits_its_turn(
    hass, monkeypatch
):
    """The lock is the account's too: a sibling entry's write or poll holds
    it, and discovery went in beside it on the same portal session."""
    from custom_components.wemportal.config_flow import ExpertBusy
    from custom_components.wemportal.models import account_state
    from custom_components.wemportal.options_flow import WemportalOptionsFlow

    entry = _entry(hass, {CONF_EXPERT_WRITE: True})
    flow = WemportalOptionsFlow()
    flow.hass = hass
    monkeypatch.setattr(type(flow), "config_entry", property(lambda self: entry))
    lock = account_state(USER).expert_lock
    lock.acquire()
    try:
        with pytest.raises(ExpertBusy):
            await flow._run_expert(lambda: None)
    finally:
        lock.release()


def test_two_options_flows_do_not_share_their_discovery():
    """Each flow gets its own lists, because one of them holds entityvalues.

    They used to be class attributes - one list object for every options flow
    in the process. Nothing mutated them, so nothing leaked, but the fix is
    cheaper than the failure: on a Home Assistant running two WEM Portal
    accounts, the first `.append()` anyone wrote would have offered one
    account's installation-specific parameter ids in the other's dropdown.
    """
    from custom_components.wemportal.options_flow import WemportalOptionsFlow

    first = WemportalOptionsFlow()
    second = WemportalOptionsFlow()

    first._discovered.append({"entityvalue": "AAAA"})
    first._selected_modules.append({"index": 1})

    assert second._discovered == [], "one flow's discovery reached another"
    assert second._selected_modules == [], "one flow's selection reached another"


async def test_options_flow_discovery_fills_slot_dropdown(hass, monkeypatch):
    """The discovery path: pick modules, run discovery, and land back on the
    configure form with the found parameters offered in the slot dropdowns."""
    entry = await _setup(hass, _entry(hass))

    modules = [{"index": 6, "value": "m6", "label": "Heat pump"}]
    discovered = [
        {
            "entityvalue": EV_B,
            "name": "Power limit",
            "group": "Heating",
            "value": "30 %",
        }
    ]

    class _StubClient:
        def list_modules(self):
            return modules

        def discover(self, selected):
            assert selected == modules, "only the picked module may be fetched"
            return discovered

    monkeypatch.setattr(
        "custom_components.wemportal.options_flow.WemportalOptionsFlow._expert_client",
        lambda self: _StubClient(),
    )

    result = await _open_options(hass, entry, "discover_modules")
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "discover_modules"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"modules": ["6"], "refresh": False}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "configure"

    # The discovered parameter must be offered as a dropdown option on the
    # slot id fields, labelled "group / name (value)".
    schema = result["data_schema"].schema
    slot_key = next(
        key for key in schema if str(key) == CONF_EXPERT_SLOT_ID_TEMPLATE % 1
    )
    options = schema[slot_key].config["options"]
    assert {"value": EV_B, "label": "Heating / Power limit (30 %)"} in options
    assert not result["errors"], "a successful discovery must not report an error"


async def _run_discovery_with(hass, entry, monkeypatch, discover):
    """Drive the discovery path with a stubbed client's discover()."""
    modules = [{"index": 6, "value": "m6", "label": "Heat pump"}]

    class _StubClient:
        def list_modules(self):
            return modules

        discover = None  # replaced below

    _StubClient.discover = lambda self, selected: discover(selected)
    monkeypatch.setattr(
        "custom_components.wemportal.options_flow.WemportalOptionsFlow._expert_client",
        lambda self: _StubClient(),
    )

    result = await _open_options(hass, entry, "discover_modules")
    return await hass.config_entries.options.async_configure(
        result["flow_id"], {"modules": ["6"], "refresh": False}
    )


def _forbidden_expert_client(monkeypatch):
    """Stub whose every portal call fails the test if it is reached."""

    class _StubClient:
        def list_modules(self):
            raise AssertionError("the portal was contacted while the lock was held")

        def discover(self, _selected):
            raise AssertionError("the portal was contacted while the lock was held")

    monkeypatch.setattr(
        "custom_components.wemportal.options_flow.WemportalOptionsFlow._expert_client",
        lambda self: _StubClient(),
    )


async def test_reading_the_module_list_waits_for_the_shared_expert_lock(
    hass, monkeypatch
):
    """One expert operation per account at a time. The entity write and the
    auto-poll both take the lock; discovery - the heaviest of the three, and
    the only one a user starts by hand - did not, so it could open a second
    portal session beside a running poll or write."""
    entry = await _setup(hass, _entry(hass))
    _forbidden_expert_client(monkeypatch)

    assert entry.runtime_data.expert.lock.acquire(blocking=False)
    try:
        result = await _open_options(hass, entry, "discover_modules")
    finally:
        entry.runtime_data.expert.lock.release()

    assert result["errors"] == {"base": "discovery_busy"}


async def test_the_parameter_search_waits_for_the_shared_expert_lock(hass, monkeypatch):
    """The second of the two portal calls in this flow, with the module list
    already stored so only the search itself is exercised."""
    from custom_components.wemportal.const import CONF_EXPERT_MODULE_LIST

    modules = [{"index": 6, "value": "m6", "label": "Heat pump"}]
    entry = await _setup(hass, _entry(hass, {CONF_EXPERT_MODULE_LIST: modules}))
    _forbidden_expert_client(monkeypatch)

    result = await _open_options(hass, entry, "discover_modules")
    assert entry.runtime_data.expert.lock.acquire(blocking=False)
    try:
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"modules": ["6"], "refresh": False}
        )
    finally:
        entry.runtime_data.expert.lock.release()

    assert result["errors"] == {"base": "discovery_busy"}


async def test_discovery_blocked_by_cooldown_is_reported(hass, monkeypatch):
    """A 403 cooldown aborts discovery BEFORE any request is sent. Silently
    showing an empty dropdown made that indistinguishable from "the portal
    has no parameters" - the user must be told the search never ran."""
    entry = await _setup(hass, _entry(hass))

    from custom_components.wemportal.exceptions import PausedAfterRefusal

    def blocked(_selected):
        raise PausedAfterRefusal(
            "backing off (~4 min remaining)", remaining="~4 min", expert_only=True
        )

    result = await _run_discovery_with(hass, entry, monkeypatch, blocked)

    assert result["step_id"] == "configure"
    assert result["errors"] == {"base": "discovery_blocked"}
    # How long it still holds reaches the form, so the user does not have
    # to read the log to find out.
    status = result["description_placeholders"]["status"]
    assert "~4 min" in status
    # In the form's words, not the log line the pause raised with.
    assert status.startswith("Expert access is paused"), status


def _warnings_of_ours(caplog):
    import logging

    return [
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("custom_components.wemportal")
        and record.levelno >= logging.WARNING
    ]


async def test_a_refused_module_list_is_not_said_again_as_a_cooldown(
    hass, monkeypatch, caplog
):
    """The client already said the refusal. The flow said it a second time at
    WARNING, and blamed "the 403 cooldown" for a 403 that had just happened -
    the reason reaches the form, where the user is looking anyway."""
    import logging

    entry = await _setup(hass, _entry(hass))

    class _RefusingClient:
        def list_modules(self):
            raise ForbiddenError("WEM Portal returned 403 for the module list.")

    monkeypatch.setattr(
        "custom_components.wemportal.options_flow.WemportalOptionsFlow._expert_client",
        lambda self: _RefusingClient(),
    )

    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        result = await _open_options(hass, entry, "discover_modules")

    assert result["errors"] == {"base": "discovery_blocked"}
    assert not _warnings_of_ours(caplog), _warnings_of_ours(caplog)


async def test_a_refused_discovery_is_not_said_a_second_time(hass, monkeypatch, caplog):
    """The same for the parameter search after the module list."""
    import logging

    entry = await _setup(hass, _entry(hass))

    def refused(_selected):
        raise ForbiddenError("WEM Portal returned 403 for a module page.")

    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        result = await _run_discovery_with(hass, entry, monkeypatch, refused)

    assert result["errors"] == {"base": "discovery_blocked"}
    assert not _warnings_of_ours(caplog), _warnings_of_ours(caplog)


async def test_discovery_status_is_not_carried_into_the_next_form(hass, monkeypatch):
    """A stale error from a previous run must not reappear later."""
    entry = await _setup(hass, _entry(hass))

    def blocked(_selected):
        raise ForbiddenError("backing off")

    await _run_discovery_with(hass, entry, monkeypatch, blocked)

    result = await _open_options(hass, entry, "configure")

    assert not result["errors"]
    assert result["description_placeholders"]["status"] == ""


async def test_discovery_failure_is_reported(hass, monkeypatch):
    entry = await _setup(hass, _entry(hass))

    def boom(_selected):
        raise RuntimeError("parsing went wrong")

    result = await _run_discovery_with(hass, entry, monkeypatch, boom)

    assert result["errors"] == {"base": "discovery_failed"}


async def test_discovery_without_results_is_reported(hass, monkeypatch):
    """The search ran but found nothing - a distinct case from a failure,
    and the one that tells us the module page parsing needs work."""
    entry = await _setup(hass, _entry(hass))

    result = await _run_discovery_with(hass, entry, monkeypatch, lambda _s: [])

    assert result["errors"] == {"base": "discovery_empty"}


async def test_saving_options_keeps_options_that_are_not_form_fields(hass):
    """Home Assistant REPLACES the options dict with what the flow returns.

    Passing only the form fields silently dropped the cached module list, so
    the next discovery had to read it from the portal again - an extra login,
    which is the request the portal is most likely to reject.
    """
    from custom_components.wemportal.const import CONF_EXPERT_MODULE_LIST

    modules = [{"index": 6, "value": "m6", "label": "Heat pump"}]
    entry = await _setup(hass, _entry(hass, {CONF_EXPERT_MODULE_LIST: modules}))

    result = await _open_options(hass, entry, "configure")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], _configure_input(**{CONF_SCAN_INTERVAL: 900})
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_SCAN_INTERVAL] == 900
    assert entry.options[CONF_EXPERT_MODULE_LIST] == modules


async def test_submitting_no_module_is_reported(hass, monkeypatch):
    """Distinct from "searched and found nothing": here the search never ran.

    Submitting with nothing ticked used to fall through silently to an empty
    dropdown. Note the existing "found nothing" test ticks a module, so it
    exercises a DIFFERENT branch that happens to set the same error key.
    """
    entry = await _setup(hass, _entry(hass))

    class _StubClient:
        def list_modules(self):
            return [{"index": 6, "value": "m6", "label": "Heat pump"}]

        def discover(self, _selected):
            raise AssertionError("nothing was selected, so nothing may be searched")

    monkeypatch.setattr(
        "custom_components.wemportal.options_flow.WemportalOptionsFlow._expert_client",
        lambda self: _StubClient(),
    )

    result = await _open_options(hass, entry, "discover_modules")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"modules": [], "refresh": False}
    )

    assert result["step_id"] == "configure"
    assert result["errors"] == {"base": "discovery_empty"}


async def test_an_invalid_slot_id_is_rejected_and_nothing_is_stored(hass):
    """A short or non-hex entry is a typo, not an id, and would only produce
    a failing portal request later."""
    entry = await _setup(hass, _entry(hass, {CONF_EXPERT_WRITE: True}))
    before = dict(entry.options)

    result = await _submit_options(
        hass, entry, {CONF_EXPERT_SLOT_ID_TEMPLATE % 1: "abc"}
    )

    assert result["type"] is FlowResultType.FORM
    assert (
        result["errors"].get(CONF_EXPERT_SLOT_ID_TEMPLATE % 1) == "invalid_entityvalue"
    )
    assert entry.options == before, "a rejected form still changed the options"


async def test_saving_without_a_change_is_not_a_write(hass):
    """Every save reloads the integration - a full login and scrape. A form
    submitted unchanged must not pay that."""
    entry = await _setup(hass, _entry(hass, {CONF_EXPERT_WRITE: True}))
    # The first save is NOT a no-op: it materialises the ten slot keys that
    # the form is the sole producer of. From then on an unchanged form must
    # change nothing.
    await _submit_options(hass, entry, {})

    result = await _submit_options(hass, entry, {})

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_changes"


async def test_a_differently_capitalised_account_is_still_a_duplicate(hass):
    """Portal usernames are email addresses, so casing is not meaningful -
    but the check compared them verbatim, so the same account added with a
    different capitalisation became a second entry polling the same
    installation twice."""
    _entry(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_USERNAME: "  USER@Example.ORG ",
            CONF_PASSWORD: "secret",
            CONF_LANGUAGE: "en",
            CONF_MODE: "api",
        },
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_reauth_reloads_the_entry_exactly_once(hass, monkeypatch):
    """Updating the entry already fires the update listener, which reloads.

    Reloading from the flow as well is the double reload (and race) Home
    Assistant deprecated in 2026.6 and rejects from 2026.12.
    """
    entry = await _setup(hass, _entry(hass))
    reloads = []
    original = hass.config_entries.async_reload

    async def counting_reload(entry_id):
        reloads.append(entry_id)
        return await original(entry_id)

    monkeypatch.setattr(hass.config_entries, "async_reload", counting_reload)
    monkeypatch.setattr(WemPortalApi, "api_login", lambda self: None)

    result = await entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: USER, CONF_PASSWORD: "new-secret"}
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_PASSWORD] == "new-secret"
    assert reloads == [entry.entry_id], f"reloaded {len(reloads)} times"


async def test_a_successful_reauth_clears_the_auth_failure_streak(hass, monkeypatch):
    """The streak outlives a reload on purpose - and that is what bit here.

    It is kept on the account rather than the coordinator because a failed
    SETUP triggers a reload that would otherwise reset it, so the escalation
    to a reauth prompt could never be reached. Nothing then cleared it when
    that prompt was answered CORRECTLY: the count is dropped on unload, and
    an entry whose setup failed is not loaded, so its reload unloads nothing.

    A cycle that succeeds afterwards does clear it, which is why this drives
    the case where the next one does NOT: the portal hands out one more login
    page. That single failure arrived on top of three the new credentials had
    already answered, so it escalated straight back to a reauth prompt - for
    a password the portal had just accepted.
    """
    from custom_components.wemportal.models import account_state

    def refusing_portal(self, *_args, **_kwargs):
        raise AuthError("Login failed")

    monkeypatch.setattr(WemPortalApi, "fetch_data", refusing_portal)
    entry = _entry(hass)
    # Seeded past the escalation threshold, so the first cycle raises
    # ConfigEntryAuthFailed and the entry ends up NOT loaded - which is the
    # state this is about: nothing unloads, so nothing clears the count.
    account_state(USER).auth_failures = 3
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is not ConfigEntryState.LOADED, (
        "the entry loaded, so the reload would clear the count on its own"
    )

    # The credentials check passes - fetch_data keeps failing, so the reload
    # after the reauth runs into one more login page.
    monkeypatch.setattr(WemPortalApi, "api_login", lambda self: None)

    result = await entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: USER, CONF_PASSWORD: "new-secret"}
    )
    await hass.async_block_till_done()

    assert result["reason"] == "reauth_successful"
    assert account_state(USER).auth_failures == 1, (
        f"the accepted credentials started at {account_state(USER).auth_failures} "
        "failed logins, so one more asks for them again"
    )


async def test_adding_a_configured_account_says_so(hass):
    """AbortFlow is how Home Assistant ENDS a flow, not an error in it.

    Caught by the step's catch-all, the abort raised by
    _abort_if_unique_id_configured turned into a bare "unknown" - the user
    was told something went wrong instead of that the account is already set
    up.
    """
    await _setup(hass, _entry(hass))

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_USERNAME: USER.upper(), CONF_PASSWORD: "secret", CONF_MODE: "api"},
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_reauth_with_the_same_password_still_reloads(hass, monkeypatch):
    """The case reauth exists for.

    Relying on the update listener looked equivalent to reloading and was
    not: Home Assistant only fires it when the entry actually CHANGED, so
    re-entering the same password reloaded nothing while the flow still
    reported success. Someone whose portal had been rejecting a correct
    password was left with a dead entry and a green confirmation.
    """
    entry = await _setup(hass, _entry(hass))
    reloads = []
    original = hass.config_entries.async_reload

    async def counting_reload(entry_id):
        reloads.append(entry_id)
        return await original(entry_id)

    monkeypatch.setattr(hass.config_entries, "async_reload", counting_reload)
    monkeypatch.setattr(WemPortalApi, "api_login", lambda self: None)

    result = await entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        # Deliberately unchanged - this is the whole point.
        {CONF_USERNAME: USER, CONF_PASSWORD: entry.data[CONF_PASSWORD]},
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert reloads == [entry.entry_id], f"reloaded {len(reloads)} times"


async def test_saving_options_reloads_the_entry(hass, monkeypatch):
    """With no listener doing it implicitly, the options flow has to.

    Every option is read during setup - scan intervals, mode, expert access -
    so without a reload the form would appear to save and change nothing.
    """
    entry = await _setup(hass, _entry(hass))
    reloads = []
    original = hass.config_entries.async_reload

    async def counting_reload(entry_id):
        reloads.append(entry_id)
        return await original(entry_id)

    monkeypatch.setattr(hass.config_entries, "async_reload", counting_reload)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "configure"}
    )
    # Submit what the form itself declares, so this does not have to track
    # every field the options step happens to offer.
    schema_keys = {str(marker) for marker in result["data_schema"].schema}
    payload = {key: value for key, value in entry.options.items() if key in schema_keys}
    # The API interval, because this entry runs in `api` mode - so the value
    # is observable in the coordinator afterwards.
    payload[CONF_SCAN_INTERVAL_API] = 600
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], payload
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_SCAN_INTERVAL_API] == 600
    assert reloads == [entry.entry_id], f"reloaded {len(reloads)} times"
    # The reload has to see the NEW options. Asserting only that a reload
    # happened would pass just as well on one scheduled early enough to read
    # the old ones - which is the actual risk with a scheduled task.
    coordinator = entry.runtime_data.coordinator
    assert coordinator.update_interval == timedelta(seconds=600)


async def test_the_rescan_option_marks_the_cached_lists_as_due(hass):
    """The button is for the moment right after something changed in the
    portal, when waiting a day for the interval is the wrong answer.

    It does no portal work of its own: setting the timestamps back is enough,
    and the next update cycle re-reads through the normal path, with the
    normal rate limiting and the normal "keep what we have if the re-read
    fails" rule.
    """
    entry = await _setup(hass, _entry(hass))
    api = entry.runtime_data.api
    api.modules = {
        "1234": {
            (0, 1): {
                "Index": 0,
                "Type": 1,
                "Name": "Heat pump",
                "parameters": {"P": {}},
                "parameters_fetched_at": 9999.0,
            },
            (0, 7): {"Index": 0, "Type": 7, "Name": "Boiler"},
        }
    }

    result = await _open_options(hass, entry, "rescan_parameters")

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "configure", (
        "the re-scan should hand the user back to the settings form"
    )
    assert api.modules["1234"][(0, 1)]["parameters_fetched_at"] == 0, (
        "the cached list was not marked for a re-read"
    )
    # A module with no discovered list needs no marking - it is read anyway.
    assert "parameters_fetched_at" not in api.modules["1234"][(0, 7)]


# --- every way the flows can be answered ----------------------------------
#
# The quality scale asks for the config flow to be covered in full, and the
# point is not the number: each of these is a message the user reads instead
# of the error that caused it, and a reordered pair of except clauses turns
# one into another without anything else noticing.

_USER_INPUT = {
    CONF_USERNAME: USER,
    CONF_PASSWORD: "secret",
    CONF_LANGUAGE: "en",
    CONF_MODE: "api",
}


def _login_refused(self, *_args, **_kwargs):
    raise AuthError("Login failed")


def _no_route(self, *_args, **_kwargs):
    raise OSError("no route to host")


async def test_a_wrong_password_on_setup_says_so(hass, monkeypatch):
    monkeypatch.setattr(WemPortalApi, "api_login", _login_refused)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], _USER_INPUT
    )

    assert result["errors"] == {"base": "invalid_auth"}


async def test_something_unforeseen_on_setup_is_a_message_not_a_crash(
    hass, monkeypatch
):
    """validate_input turns anything it does not know into cannot_connect, so
    this is the flow's own safety net: whatever breaks outside it must still
    end on the form, not as a server error in the browser."""
    from custom_components.wemportal import config_flow

    async def broken(*_args, **_kwargs):
        raise RuntimeError("something nobody planned for")

    monkeypatch.setattr(config_flow, "validate_input", broken)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], _USER_INPUT
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "unknown"}


@pytest.mark.parametrize(
    ("login", "error"),
    [(_no_route, "cannot_connect"), (_login_refused, "invalid_auth")],
)
async def test_reauth_names_what_went_wrong(hass, monkeypatch, login, error):
    entry = await _setup(hass, _entry(hass))
    monkeypatch.setattr(WemPortalApi, "api_login", login)
    monkeypatch.setattr(WemPortalApi, "web_login", login)

    result = await entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: USER, CONF_PASSWORD: "secret"}
    )

    assert result["errors"] == {"base": error}


async def test_something_unforeseen_during_reauth_is_a_message_not_a_crash(
    hass, monkeypatch
):
    from custom_components.wemportal import config_flow

    entry = await _setup(hass, _entry(hass))

    async def broken(*_args, **_kwargs):
        raise RuntimeError("something nobody planned for")

    monkeypatch.setattr(config_flow, "validate_input", broken)

    result = await entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: USER, CONF_PASSWORD: "secret"}
    )

    assert result["errors"] == {"base": "unknown"}


async def test_a_reauth_for_an_entry_that_is_gone_ends_cleanly(hass):
    """The entry can be removed while its reauth dialog is still open, and the
    dialog is then answered for something that no longer exists."""
    from custom_components.wemportal.config_flow import WemPortalConfigFlow

    flow = WemPortalConfigFlow()
    flow.hass = hass

    result = await flow.async_step_reauth_confirm()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "unknown"


# --- reconfigure: change the account without removing the entry ------------
#
# Reauth is for a password that stopped working and refuses another username
# on purpose. Reconfigure is the other case: the portal account's e-mail
# changed, or the user wants to update the login before anything fails.


async def test_reconfigure_takes_a_new_password_and_reloads(hass):
    entry = await _setup(hass, _entry(hass))

    result = await entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: USER, CONF_PASSWORD: "new-secret"}
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_PASSWORD] == "new-secret"
    assert entry.state is ConfigEntryState.LOADED


async def test_reconfigure_can_move_the_entry_to_a_new_login(hass):
    """The one thing reauth will not do: the e-mail of the portal account
    changed, and the entry follows it - its identity, not its title, which
    is not the login any more."""
    entry = await _setup(hass, _entry(hass))

    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: "New@Example.org", CONF_PASSWORD: "pw"}
    )
    await hass.async_block_till_done()

    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_USERNAME] == "New@Example.org"
    assert entry.unique_id == "new@example.org"
    assert entry.title == "WEM Portal"


async def test_a_move_renames_an_entry_still_named_after_its_old_login(hass):
    """An entry that was never set up since the update still carries the old
    login as its title. Moved to another login, the setup's own rename no
    longer recognises that title - the old address would stay for good."""
    entry = _entry(hass)
    assert entry.title == USER

    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: "New@Example.org", CONF_PASSWORD: "pw"}
    )
    await hass.async_block_till_done()

    assert result["reason"] == "reconfigure_successful"
    assert entry.title == "WEM Portal"


async def test_reconfigure_to_a_new_login_takes_the_corrupt_copy_with_it(
    hass, monkeypatch, tmp_path
):
    """The new login is meant to decide its id afresh. A corrupt copy of the
    old one left behind would refuse exactly that on the setup that follows."""
    from custom_components.wemportal import coordinator as coordinator_module

    from .test_e2e import _MovedAsideStore

    store = _MovedAsideStore(tmp_path)
    monkeypatch.setattr(
        coordinator_module, "get_scraper_device_store", lambda *_args: store
    )
    entry = await _setup(hass, _entry(hass))

    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_USERNAME: "someone-else@example.org", CONF_PASSWORD: "new"},
    )
    await hass.async_block_till_done()

    assert result["reason"] == "reconfigure_successful"
    assert not store.corrupt_copy.exists()


async def test_reconfigure_will_not_merge_two_entries_into_one_account(hass):
    """An account another entry already holds would leave two entries polling
    one installation under one identity."""
    other = MockConfigEntry(
        domain=DOMAIN,
        title="other@example.org",
        unique_id="other@example.org",
        data={CONF_USERNAME: "other@example.org", CONF_PASSWORD: "x"},
    )
    other.add_to_hass(hass)
    entry = await _setup(hass, _entry(hass))

    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: "Other@Example.org", CONF_PASSWORD: "pw"}
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_USERNAME] == USER, "the entry was changed anyway"


async def test_reconfigure_keeps_the_entry_when_the_login_fails(hass, monkeypatch):
    entry = await _setup(hass, _entry(hass))
    monkeypatch.setattr(WemPortalApi, "api_login", _login_refused)
    monkeypatch.setattr(WemPortalApi, "web_login", _login_refused)

    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: USER, CONF_PASSWORD: "wrong"}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}
    assert entry.data[CONF_PASSWORD] != "wrong"


async def test_reconfiguring_a_legacy_duplicate_keeps_its_free_unique_id(hass, caplog):
    """Two entries of one account from before unique_ids: the first got the
    account id, the second was left without one, because assigning it twice
    is not allowed. A new password for the second then assigned it anyway -
    Home Assistant logs that as an integration bug and raises a repair, and
    has announced it will refuse it outright."""
    import logging

    first = await _setup(hass, _entry(hass))
    duplicate = MockConfigEntry(
        domain=DOMAIN,
        title="WEM Portal 2",
        data={CONF_USERNAME: USER, CONF_PASSWORD: "secret"},
    )
    duplicate.add_to_hass(hass)
    assert first.unique_id is not None and duplicate.unique_id is None

    result = await duplicate.start_reconfigure_flow(hass)
    with caplog.at_level(logging.ERROR):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_USERNAME: USER, CONF_PASSWORD: "new-secret"}
        )
        await hass.async_block_till_done()

    assert result["reason"] == "reconfigure_successful", result
    assert duplicate.unique_id is None, "the duplicate took an id already in use"
    clashes = [
        r.getMessage() for r in caplog.records if "already in use" in r.getMessage()
    ]
    assert not clashes, clashes


async def test_reconfigure_sees_an_older_entry_that_has_no_unique_id_yet(hass):
    """An entry from before unique_ids only gets one when it is set up, so a
    disabled one is invisible to the unique_id check. The login it holds is
    taken all the same.

    Disabled on purpose: an enabled one is set up together with the entry
    below and gets its unique_id on the way, which tests the other check.
    """
    from homeassistant.config_entries import ConfigEntryDisabler

    legacy = MockConfigEntry(
        domain=DOMAIN,
        title="other@example.org",
        data={CONF_USERNAME: "other@example.org", CONF_PASSWORD: "x"},
        disabled_by=ConfigEntryDisabler.USER,
    )
    legacy.add_to_hass(hass)
    entry = await _setup(hass, _entry(hass))

    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: "other@example.org", CONF_PASSWORD: "pw"}
    )

    assert result["reason"] == "already_configured"
    assert entry.data[CONF_USERNAME] == USER


async def test_moving_to_another_login_forgets_what_was_cached_for_the_old_one(
    hass, hass_storage
):
    """Two things are kept on disk per entry: the discovered module list and
    the device id the scraped readings are filed under. Both belong to the
    installation behind the OLD login. Kept across a move, a different
    installation started on the old one's modules, and in web mode its
    scraped readings went to the old installation's device."""
    entry = _entry(hass)
    scraper_key = f"{DOMAIN}_{entry.entry_id}_scraper_device"
    modules_key = f"{DOMAIN}_{entry.entry_id}_modules"
    statistics_key = f"{DOMAIN}_{entry.entry_id}_statistics"
    hass_storage[scraper_key] = {"version": 1, "key": scraper_key, "data": "9999"}
    await _setup(hass, entry)
    # Written by the setup cycle, so it holds what the old login discovered.
    hass_storage[modules_key] = {
        "version": 1,
        "key": modules_key,
        "data": {"old-installation": {}},
    }
    hass_storage[statistics_key] = {
        "version": 1,
        "key": statistics_key,
        "data": {
            "old-installation-Energy_1": {
                "day": "2026-10-06",
                "started": "2026-10-06T00:00:00+00:00",
                "value": 1.0,
            }
        },
    }

    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: "new@example.org", CONF_PASSWORD: "pw"}
    )
    await hass.async_block_till_done()

    assert result["reason"] == "reconfigure_successful"
    assert hass_storage.get(scraper_key, {}).get("data") != "9999", (
        "the old installation's device id survived the move"
    )
    assert "old-installation" not in str(hass_storage.get(modules_key, {})), (
        "the old installation's module list survived the move"
    )
    assert "old-installation" not in str(hass_storage.get(statistics_key, {})), (
        "the old installation's day cycles survived the move"
    )
    assert entry.state is ConfigEntryState.LOADED


async def test_a_new_password_for_the_same_login_keeps_the_cache(hass, hass_storage):
    """The counter-case: same account, same installation, and rediscovering
    its modules would only cost the portal requests the cache exists to save."""
    entry = _entry(hass)
    scraper_key = f"{DOMAIN}_{entry.entry_id}_scraper_device"
    hass_storage[scraper_key] = {"version": 1, "key": scraper_key, "data": "9999"}
    await _setup(hass, entry)

    result = await entry.start_reconfigure_flow(hass)
    await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: USER, CONF_PASSWORD: "new-secret"}
    )
    await hass.async_block_till_done()

    assert hass_storage[scraper_key]["data"] == "9999"


_OLD_INSTALLATION_EXPERT_OPTIONS = {
    CONF_EXPERT_WRITE: True,
    CONF_EXPERT_SLOT_ID_TEMPLATE % 1: EV_A,
    CONF_EXPERT_SLOT_NAME_TEMPLATE % 1: "hot_water",
    CONF_EXPERT_MODULE_ARG: "old-module",
    CONF_EXPERT_MODULE_LIST: [{"index": 0, "value": "old-module", "label": "Old"}],
}


async def _reconfigure(hass, entry, username, password="pw"):
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: username, CONF_PASSWORD: password}
    )
    await hass.async_block_till_done()
    return result


async def test_moving_to_another_login_drops_the_old_installations_expert_slots(
    hass,
):
    """The slots name parameters of the installation behind the OLD login and
    are the write action's allowlist. Kept across a move, a parameter chosen
    for one heating system stayed writable through the login of another."""
    entry = await _setup(hass, _entry(hass, options=_OLD_INSTALLATION_EXPERT_OPTIONS))

    result = await _reconfigure(hass, entry, "new@example.org")

    assert result["reason"] == "reconfigure_successful"
    kept = {
        key
        for key in _OLD_INSTALLATION_EXPERT_OPTIONS
        if key != CONF_EXPERT_WRITE and key in entry.options
    }
    assert not kept, f"{sorted(kept)} of the old installation survived the move"
    assert entry.options[CONF_EXPERT_WRITE] is True, "a preference was dropped too"
    assert entry.options[CONF_LANGUAGE] == BASE_OPTIONS[CONF_LANGUAGE]


async def test_a_new_password_for_the_same_login_keeps_the_expert_slots(hass):
    entry = await _setup(hass, _entry(hass, options=_OLD_INSTALLATION_EXPERT_OPTIONS))

    await _reconfigure(hass, entry, USER, "new-secret")

    assert entry.options[CONF_EXPERT_SLOT_ID_TEMPLATE % 1] == EV_A


async def test_moving_to_another_login_forgets_the_old_accounts_memory(hass):
    """The old account's cooldown and warning markers live beside the entry,
    keyed by the account. Once no entry holds that account they described
    nothing - and re-adding it later inherited a cooldown and swallowed an
    announcement as already reported."""
    from custom_components.wemportal.models import account_state

    entry = await _setup(hass, _entry(hass))
    account_state(USER).expert_blocked_until = 1e12
    account_state(USER).maintenance_announcements_reported.add("notice")

    await _reconfigure(hass, entry, "new@example.org")

    assert account_state(USER).expert_blocked_until == 0.0
    assert not account_state(USER).maintenance_announcements_reported


async def test_a_new_password_for_the_same_login_keeps_the_accounts_memory(hass):
    from custom_components.wemportal.models import account_state

    entry = await _setup(hass, _entry(hass))
    account_state(USER).maintenance_announcements_reported.add("notice")

    await _reconfigure(hass, entry, USER, "new-secret")

    assert account_state(USER).maintenance_announcements_reported == {"notice"}


async def test_two_entries_cannot_both_move_to_one_login_at_once(hass, monkeypatch):
    """The check that the login is free runs before the portal is asked, the
    move after. Two dialogs moving two entries to the same login both passed
    the check while both waited for the portal, and both moved."""
    from custom_components.wemportal.config_flow import WemPortalConfigFlow

    other = MockConfigEntry(
        domain=DOMAIN,
        title="other@example.org",
        unique_id="other@example.org",
        data={CONF_USERNAME: "other@example.org", CONF_PASSWORD: "x"},
        options=BASE_OPTIONS,
    )
    other.add_to_hass(hass)
    entry = await _setup(hass, _entry(hass))
    await hass.async_block_till_done()

    portal_answers = asyncio.Event()
    waiting = []

    async def _slow_portal(self, _entry, _data):
        waiting.append(self.flow_id)
        await portal_answers.wait()
        return None

    monkeypatch.setattr(WemPortalConfigFlow, "_credential_error", _slow_portal)
    flows = [await e.start_reconfigure_flow(hass) for e in (entry, other)]
    moves = [
        asyncio.ensure_future(
            hass.config_entries.flow.async_configure(
                flow["flow_id"],
                {CONF_USERNAME: "shared@example.org", CONF_PASSWORD: "pw"},
            )
        )
        for flow in flows
    ]
    for _ in range(10):
        await asyncio.sleep(0)
    portal_answers.set()
    results = await asyncio.gather(*moves)
    await hass.async_block_till_done()

    reasons = sorted(result["reason"] for result in results)
    assert reasons == ["already_in_progress", "reconfigure_successful"], reasons
    assert entry.unique_id != other.unique_id


async def test_a_refused_unload_leaves_the_entry_as_it_was(
    hass, hass_storage, monkeypatch
):
    """The move unloads the entry before it forgets anything. When a platform
    refuses to unload, the old entities keep running - and the move went on
    anyway: it cleared the old installation's state and wrote the new login
    under entities that still addressed the old heating system."""
    import custom_components.wemportal as integration
    from custom_components.wemportal.models import account_state

    entry = _entry(hass, options=_OLD_INSTALLATION_EXPERT_OPTIONS)
    scraper_key = f"{DOMAIN}_{entry.entry_id}_scraper_device"
    hass_storage[scraper_key] = {"version": 1, "key": scraper_key, "data": "9999"}
    await _setup(hass, entry)
    account_state(USER).maintenance_announcements_reported.add("notice")

    async def refuses(_hass, _entry):
        return False

    monkeypatch.setattr(integration, "async_unload_entry", refuses)

    result = await _reconfigure(hass, entry, "new@example.org")

    assert result["reason"] == "reconfigure_unload_failed"
    assert entry.data[CONF_USERNAME] == USER
    assert entry.options[CONF_EXPERT_SLOT_ID_TEMPLATE % 1] == EV_A
    assert hass_storage[scraper_key]["data"] == "9999"
    assert account_state(USER).maintenance_announcements_reported == {"notice"}
    # Only the refusal was faked. The coordinator is real and still running,
    # and its timer would outlive the test.
    await entry.runtime_data.coordinator.async_shutdown()


async def test_moving_one_of_two_entries_of_an_account_keeps_its_memory(hass):
    """An older duplicate entry of the same account may still be loaded, and
    the account's cooldown and failure streak are its too. Unload and removal
    keep them while another entry uses the account; the move did not, and
    the entry that stayed could resume requests the portal had just paused."""
    from custom_components.wemportal.models import account_state

    staying = await _setup(hass, _entry(hass))
    moving = await _setup(hass, _entry(hass))
    account_state(USER).expert_blocked_until = 1e12
    account_state(USER).auth_failures = 2

    result = await _reconfigure(hass, moving, "new@example.org")

    assert result["reason"] == "reconfigure_successful"
    assert staying.data[CONF_USERNAME] == USER
    assert account_state(USER).expert_blocked_until == 1e12
    assert account_state(USER).auth_failures == 2


async def test_a_move_clears_the_failure_streak_of_the_login_it_checked(
    hass, monkeypatch
):
    """The portal just accepted the NEW login; the old one was not asked.
    Left standing, a streak of two on the new account turned the first
    hiccup after the move into a reauth prompt for a login just accepted."""
    from custom_components.wemportal.exceptions import AuthError
    from custom_components.wemportal.models import account_state

    entry = await _setup(hass, _entry(hass))
    account_state("new@example.org").auth_failures = 2

    def one_hiccup(self, *_args, **_kwargs):
        raise AuthError("transient login page")

    monkeypatch.setattr(WemPortalApi, "fetch_data", one_hiccup)
    await _reconfigure(hass, entry, "new@example.org")

    assert account_state("new@example.org").auth_failures == 1


async def test_a_move_of_an_entry_that_cannot_unload_right_now_says_so(hass):
    """An entry still setting up, or left behind by an unload that failed,
    is one Home Assistant refuses to unload at all - it raises instead of
    answering False. The retry after "restart and try again" is exactly that
    case, and it ended in an unhandled flow error."""
    from homeassistant.config_entries import ConfigEntryState

    entry = await _setup(hass, _entry(hass))
    coordinator = entry.runtime_data.coordinator
    entry.mock_state(hass, ConfigEntryState.FAILED_UNLOAD)

    result = await _reconfigure(hass, entry, "new@example.org")

    assert result["reason"] == "reconfigure_unload_failed"
    assert entry.data[CONF_USERNAME] == USER
    await coordinator.async_shutdown()


# --- a dialog that waited on the portal commits against the entry as it is now


def _hold_validation_of(monkeypatch):
    """Let the listed flows wait in the portal check until released."""
    from custom_components.wemportal.config_flow import WemPortalConfigFlow

    gate = asyncio.Event()
    held: set[str] = set()

    async def _checked(self, _entry, _data):
        if self.flow_id in held:
            await gate.wait()
        return None

    monkeypatch.setattr(WemPortalConfigFlow, "_credential_error", _checked)
    return gate, held


def _submit(hass, flow_id, username, password="pw"):
    return asyncio.ensure_future(
        hass.config_entries.flow.async_configure(
            flow_id, {CONF_USERNAME: username, CONF_PASSWORD: password}
        )
    )


async def _let_it_reach_the_portal():
    for _ in range(10):
        await asyncio.sleep(0)


async def test_a_stale_password_dialog_does_not_undo_a_move(hass, monkeypatch):
    """A password dialog waits on the portal; meanwhile the entry moves to B
    and another entry takes A. The first dialog then wrote A back - two
    loaded entries on one account."""
    other = MockConfigEntry(
        domain=DOMAIN,
        title="other@example.org",
        unique_id="other@example.org",
        data={CONF_USERNAME: "other@example.org", CONF_PASSWORD: "x"},
        options=BASE_OPTIONS,
    )
    other.add_to_hass(hass)
    entry = await _setup(hass, _entry(hass))
    await hass.async_block_till_done()
    gate, held = _hold_validation_of(monkeypatch)

    stale = await entry.start_reconfigure_flow(hass)
    held.add(stale["flow_id"])
    waiting = _submit(hass, stale["flow_id"], USER)
    await _let_it_reach_the_portal()

    assert (await _reconfigure(hass, entry, "b@example.org"))["reason"] == (
        "reconfigure_successful"
    )
    assert (await _reconfigure(hass, other, USER))["reason"] == (
        "reconfigure_successful"
    )
    gate.set()
    result = await waiting
    await hass.async_block_till_done()

    assert result["reason"] == "reconfigure_entry_changed"
    assert entry.unique_id == "b@example.org"
    assert other.unique_id == USER


async def test_two_dialogs_moving_one_entry_do_not_both_succeed(hass, monkeypatch):
    """Forgetting the old installation waits on disk, so a second dialog got
    in between: it saw the entry unchanged, moved it too, and both reported
    success while only the last account stuck. Slowed here the way real
    storage is, or the first dialog finishes before the second starts."""
    from custom_components.wemportal import config_flow as flow_module

    real_store = flow_module.get_modules_store

    class SlowToForget:
        def __init__(self, store):
            self._store = store

        async def async_remove(self):
            await asyncio.sleep(0.05)
            await self._store.async_remove()

    monkeypatch.setattr(
        flow_module,
        "get_modules_store",
        lambda hass, entry_id: SlowToForget(real_store(hass, entry_id)),
    )
    entry = await _setup(hass, _entry(hass))
    gate, held = _hold_validation_of(monkeypatch)
    flows = [await entry.start_reconfigure_flow(hass) for _ in range(2)]
    held.update(flow["flow_id"] for flow in flows)
    moves = [
        _submit(hass, flow["flow_id"], target)
        for flow, target in zip(flows, ("b@example.org", "d@example.org"))
    ]
    await _let_it_reach_the_portal()
    gate.set()
    results = await asyncio.gather(*moves)
    await hass.async_block_till_done()

    reasons = sorted(result["reason"] for result in results)
    assert reasons == ["reconfigure_entry_changed", "reconfigure_successful"], reasons


async def test_options_saved_while_a_dialog_waited_are_kept(hass, monkeypatch):
    """The dialog read the options before asking the portal and wrote that
    copy back afterwards, over whatever the options flow saved meanwhile."""
    entry = await _setup(hass, _entry(hass))
    gate, held = _hold_validation_of(monkeypatch)
    flow = await entry.start_reconfigure_flow(hass)
    held.add(flow["flow_id"])
    waiting = _submit(hass, flow["flow_id"], USER)
    await _let_it_reach_the_portal()

    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_LANGUAGE: "de"}
    )
    gate.set()
    await waiting
    await hass.async_block_till_done()

    assert entry.options[CONF_LANGUAGE] == "de"


@pytest.mark.parametrize("login", [USER, "b@example.org"])
async def test_a_dialog_whose_entry_was_removed_meanwhile_ends_cleanly(
    hass, monkeypatch, login
):
    """Home Assistant aborts a waiting reauth when its entry is removed, not
    a waiting reconfigure - which then updated an entry that no longer
    existed and ended in an unhandled flow error."""
    entry = await _setup(hass, _entry(hass))
    gate, held = _hold_validation_of(monkeypatch)
    flow = await entry.start_reconfigure_flow(hass)
    held.add(flow["flow_id"])
    waiting = _submit(hass, flow["flow_id"], login)
    await _let_it_reach_the_portal()

    await hass.config_entries.async_remove(entry.entry_id)
    gate.set()
    result = await waiting

    assert result["reason"] == "reconfigure_entry_changed"


async def test_a_waiting_reauth_does_not_undo_a_login_change(hass, monkeypatch):
    """Someone shown the reauth prompt changes the login through reconfigure
    first and then submits the prompt too. The prompt had built its data
    before asking the portal and wrote the old username back, under the new
    login's unique_id."""
    entry = await _setup(hass, _entry(hass))
    gate, held = _hold_validation_of(monkeypatch)
    reauth = await entry.start_reauth_flow(hass)
    held.add(reauth["flow_id"])
    waiting = _submit(hass, reauth["flow_id"], USER)
    await _let_it_reach_the_portal()

    assert (await _reconfigure(hass, entry, "b@example.org"))["reason"] == (
        "reconfigure_successful"
    )
    gate.set()
    result = await waiting
    await hass.async_block_till_done()

    assert result["reason"] == "reauth_entry_changed"
    assert entry.data[CONF_USERNAME] == "b@example.org"


async def test_options_opened_before_a_login_change_are_not_saved_onto_it(hass):
    """The options dialog offers expert slots and a module list read from the
    installation behind the login it was opened for. Saved after a login
    change, those landed on the new login: another heating system's
    parameters on the write allowlist."""
    from .test_e2e import _open_options

    entry = await _setup(hass, _entry(hass))
    form = await _open_options(hass, entry, "configure")
    assert (await _reconfigure(hass, entry, "b@example.org"))["reason"] == (
        "reconfigure_successful"
    )

    schema_keys = {str(marker) for marker in form["data_schema"].schema}
    payload = {key: value for key, value in entry.options.items() if key in schema_keys}
    payload.update({CONF_EXPERT_WRITE: True, CONF_EXPERT_SLOT_ID_TEMPLATE % 1: EV_A})
    result = await hass.config_entries.options.async_configure(form["flow_id"], payload)
    await hass.async_block_till_done()

    assert result["reason"] == "options_entry_changed"
    assert CONF_EXPERT_SLOT_ID_TEMPLATE % 1 not in entry.options


# --- a dialog commits only onto the login state it checked ------------------


async def test_a_waiting_reauth_does_not_undo_a_newer_password(hass, monkeypatch):
    """Same account, so the account check passed - and the prompt that had
    checked the older password saved it over the newer one."""
    entry = await _setup(hass, _entry(hass))
    gate, held = _hold_validation_of(monkeypatch)
    reauth = await entry.start_reauth_flow(hass)
    held.add(reauth["flow_id"])
    waiting = _submit(hass, reauth["flow_id"], USER, "older")
    await _let_it_reach_the_portal()

    await _reconfigure(hass, entry, USER, "newer")
    gate.set()
    result = await waiting
    await hass.async_block_till_done()

    assert result["reason"] == "reauth_entry_changed"
    assert entry.data[CONF_PASSWORD] == "newer"


async def test_a_waiting_reconfigure_does_not_undo_a_newer_password(hass, monkeypatch):
    entry = await _setup(hass, _entry(hass))
    gate, held = _hold_validation_of(monkeypatch)
    older = await entry.start_reconfigure_flow(hass)
    held.add(older["flow_id"])
    waiting = _submit(hass, older["flow_id"], USER, "older")
    await _let_it_reach_the_portal()

    await _reconfigure(hass, entry, USER, "newer")
    gate.set()
    result = await waiting
    await hass.async_block_till_done()

    assert result["reason"] == "reconfigure_entry_changed"
    assert entry.data[CONF_PASSWORD] == "newer"


async def test_a_password_checked_in_one_mode_is_not_saved_under_another(
    hass, monkeypatch
):
    """The login dialog checked the new password on the API; the options
    dialog meanwhile switched to web with the old one. Both saved, leaving a
    web entry with a password nobody had tried on the web."""
    entry = await _setup(hass, _entry(hass))
    gate, held = _hold_validation_of(monkeypatch)
    flow = await entry.start_reconfigure_flow(hass)
    held.add(flow["flow_id"])
    waiting = _submit(hass, flow["flow_id"], USER, "new-password")
    await _let_it_reach_the_portal()

    options = await _open_options(hass, entry, "configure")
    await hass.config_entries.options.async_configure(
        options["flow_id"], _configure_input(**{CONF_MODE: "web"})
    )
    await hass.async_block_till_done()
    gate.set()
    result = await waiting
    await hass.async_block_till_done()

    assert result["reason"] == "reconfigure_entry_changed"
    assert entry.options[CONF_MODE] == "web"
    assert entry.data[CONF_PASSWORD] != "new-password"


async def test_a_mode_checked_with_the_old_password_is_not_saved_over_a_new_one(
    hass, monkeypatch
):
    """The other direction: the options dialog checked web with the old
    password, the login dialog saved a new one meanwhile, and the options
    dialog then switched the entry to web on a password it never tried."""
    from custom_components.wemportal import options_flow as options_module

    entry = await _setup(hass, _entry(hass))
    gate = asyncio.Event()
    real_validate = options_module.validate_input

    async def slow_validate(hass_, data):
        await gate.wait()
        return await real_validate(hass_, data)

    monkeypatch.setattr(options_module, "validate_input", slow_validate)
    options = await _open_options(hass, entry, "configure")
    waiting = asyncio.ensure_future(
        hass.config_entries.options.async_configure(
            options["flow_id"], _configure_input(**{CONF_MODE: "web"})
        )
    )
    await _let_it_reach_the_portal()

    await _reconfigure(hass, entry, USER, "newer")
    gate.set()
    result = await waiting
    await hass.async_block_till_done()

    assert result["reason"] == "options_entry_changed"
    assert entry.options[CONF_MODE] == "api"


async def test_an_entry_removed_while_a_move_cleans_up_ends_the_dialog_cleanly(
    hass, monkeypatch
):
    """The existence check ran before the old installation was forgotten,
    and that waits on disk: removed in between, the update that followed
    raised UnknownEntry."""
    from custom_components.wemportal import config_flow as flow_module

    real_store = flow_module.get_modules_store
    cleaning = asyncio.Event()
    removed = asyncio.Event()

    class RemovedWhileForgetting:
        def __init__(self, store):
            self._store = store

        async def async_remove(self):
            cleaning.set()
            await removed.wait()
            await self._store.async_remove()

    monkeypatch.setattr(
        flow_module,
        "get_modules_store",
        lambda hass, entry_id: RemovedWhileForgetting(real_store(hass, entry_id)),
    )
    entry = await _setup(hass, _entry(hass))
    flow = await entry.start_reconfigure_flow(hass)
    waiting = _submit(hass, flow["flow_id"], "b@example.org")
    await cleaning.wait()
    await hass.config_entries.async_remove(entry.entry_id)
    removed.set()
    result = await waiting

    assert result["reason"] == "reconfigure_entry_changed"


async def test_options_saved_while_a_login_move_cleans_up_wait_for_it(
    hass, monkeypatch
):
    """The login dialog reads the options when it commits, after forgetting
    the old installation - which waits on disk. An options save landing in
    that wait switched the mode under a password checked in the old one."""
    from custom_components.wemportal import config_flow as flow_module

    real_store = flow_module.get_modules_store
    cleaning = asyncio.Event()
    options_sent = asyncio.Event()

    class SavedOverWhileForgetting:
        def __init__(self, store):
            self._store = store

        async def async_remove(self):
            cleaning.set()
            await options_sent.wait()
            await _let_it_reach_the_portal()
            await self._store.async_remove()

    monkeypatch.setattr(
        flow_module,
        "get_modules_store",
        lambda hass, entry_id: SavedOverWhileForgetting(real_store(hass, entry_id)),
    )
    entry = await _setup(hass, _entry(hass))
    options = await _open_options(hass, entry, "configure")
    flow = await entry.start_reconfigure_flow(hass)
    moving = _submit(hass, flow["flow_id"], "b@example.org")
    await cleaning.wait()
    saving = asyncio.ensure_future(
        hass.config_entries.options.async_configure(
            options["flow_id"], _configure_input(**{CONF_MODE: "web"})
        )
    )
    await _let_it_reach_the_portal()
    options_sent.set()
    moved, saved = await asyncio.gather(moving, saving)
    await hass.async_block_till_done()

    assert moved["reason"] == "reconfigure_successful"
    assert saved["reason"] == "options_entry_changed"
    assert entry.options[CONF_MODE] == "api"
