"""
wemportal integration

Author: erikkastelec
https://github.com/erikkastelec/hass-WEM-Portal

"""

from typing import Any, Final
import logging

from datetime import timedelta

import homeassistant.helpers.config_validation as cv
import probatio as vol
from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_SCAN_INTERVAL, CONF_USERNAME
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import (
    ConfigEntryNotReady,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import device_registry, issue_registry
from homeassistant.helpers.service import async_register_admin_service

from .const import (
    CONF_EXPERT_NOTIFY_ON_SUCCESS,
    CONF_EXPERT_SLOT_ID_TEMPLATE,
    CONF_EXPERT_WRITE,
    CONF_MODE,
    CONF_SCAN_INTERVAL_API,
    DEFAULT_CONF_SCAN_INTERVAL_API_VALUE,
    DEFAULT_CONF_SCAN_INTERVAL_VALUE,
    DEFAULT_MODE,
    DOMAIN,
    EXPERT_SLOT_COUNT,
    MIN_SCAN_INTERVAL_API_SECONDS,
    MIN_SCAN_INTERVAL_SECONDS,
    PLATFORMS,
)
from .coordinator import (
    WemPortalDataUpdateCoordinator,
    another_entry_shares_this_account,
    async_remove_scraper_device_store,
    corrupt_scraper_device_copies,
    forget_account_state_if_last_entry,
    forget_auth_failures,
    get_modules_store,
    get_scraper_device_store,
    get_statistics_store,
)
from .exceptions import ExpertOperationAborted, ForbiddenError, ValueNotOffered
from .migration import (
    ENTRY_TITLE,
    migrate_unique_ids,
    retitle_an_entry_named_after_its_login,
)
from .models import (
    account_unique_id,
    WemPortalConfigEntry,
    WemPortalData,
    is_still_serving,
)
from .utils import (
    async_translated_message,
    clamped_scan_interval,
    device_identifier,
    deserialize_modules,
)
from .wemportalapi import WemPortalApi

_LOGGER = logging.getLogger(__name__)

SERVICE_SET_EXPERT_PARAMETER: Final = "set_expert_parameter"


# This integration is configured exclusively through the UI. Declaring that
# explicitly is what rejects a stray `wemportal:` block in configuration.yaml
# with a clear message instead of accepting it silently.
#
# It used to sit beside an async_setup whose whole body was
# `hass.data.setdefault(DOMAIN, {})`, and the comment justified the schema
# with that function's existence. Nothing has read hass.data since the
# rebuild moved the entry state to runtime_data (see models.py), so the
# function did nothing and the reason given for the schema was circular. The
# schema stands on its own; the function is gone.
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup_entry(hass: HomeAssistant, entry: WemPortalConfigEntry) -> bool:
    """Set up the wemportal component."""
    # Set proper update_interval, based on selected mode. Clamped rather than
    # taken verbatim: the floors are enforced by the options-flow schema,
    # which only sees values entered now - an interval stored by an older
    # release keeps its old, possibly far too small value forever.
    scan_interval = clamped_scan_interval(
        entry.options,
        CONF_SCAN_INTERVAL,
        DEFAULT_CONF_SCAN_INTERVAL_VALUE,
        MIN_SCAN_INTERVAL_SECONDS,
    )
    scan_interval_api = clamped_scan_interval(
        entry.options,
        CONF_SCAN_INTERVAL_API,
        DEFAULT_CONF_SCAN_INTERVAL_API_VALUE,
        MIN_SCAN_INTERVAL_API_SECONDS,
    )
    if entry.options.get(CONF_MODE) == "web":
        update_interval = scan_interval
    elif entry.options.get(CONF_MODE) == "api":
        update_interval = scan_interval_api
    else:
        update_interval = min(scan_interval, scan_interval_api)

    _backfill_account_unique_id(hass, entry)
    # Before anything can fail: a setup retry is logged under the title.
    retitle_an_entry_named_after_its_login(hass, entry)

    registry = device_registry.async_get(hass)
    # The public helper, unchanged from 2026.8 through 2026.9.
    # Both shapes it replaces are deprecated now: DeviceEntry.config_entries
    # (2026.8) and the registry mapping's own lookup (2026.9, gone 2027.9) -
    # the latter was chosen to escape the former and landed in the next
    # announcement.
    devices = device_registry.async_entries_for_config_entry(registry, entry.entry_id)
    if not devices:
        _LOGGER.warning(
            "No devices found for %s. Starting first time initialization.", DOMAIN
        )
    else:
        # A count, not the names: this line lands in logs people share, and
        # a device's name is whatever its owner called it in the portal.
        _LOGGER.info("Found %d devices for %s", len(devices), DOMAIN)

    # Load any previously persisted device/module/parameter metadata, so we
    # can skip the slow, rate-limited per-module discovery in
    # get_parameters() on this restart (see coordinator.py / wemportalapi.py
    # for where this cache is used and re-saved).
    cached_modules = None
    try:
        modules_store = get_modules_store(hass, entry.entry_id)
        cached_modules_raw = await modules_store.async_load()
        cached_modules = (
            deserialize_modules(cached_modules_raw) if cached_modules_raw else None
        )
    except Exception as exc:  # noqa: BLE001
        # A corrupted/unreadable cache file must never prevent the
        # integration from starting - worst case, we just lose the
        # startup-time optimization for this one restart and fall back to
        # a full discovery, exactly like a first-ever install.
        _LOGGER.warning(
            "Could not load cached WEM Portal module data, falling back to full "
            "discovery for this restart: %s",
            exc,
        )
    if cached_modules:
        _LOGGER.info(
            "Loaded cached module/parameter definitions for %s devices. "
            "Skipping full discovery for this restart.",
            len(cached_modules),
        )

    scraper_device_id = await _load_scraper_device_id(hass, entry)

    # Creating API object
    api = WemPortalApi(
        entry.data[CONF_USERNAME],
        entry.data[CONF_PASSWORD],
        config=entry.options,
        cached_modules=cached_modules,
        scraper_device_id=scraper_device_id,
    )
    api.restore_statistics_cycles(await _load_statistics_cycles(hass, entry))
    # Create custom coordinator
    coordinator = WemPortalDataUpdateCoordinator(
        hass, api, entry, timedelta(seconds=update_interval)
    )

    try:
        await coordinator.async_config_entry_first_refresh()
        _LOGGER.info("Migrating entity unique ids for wemportal")
        try:
            migrate_unique_ids(hass, entry, coordinator)
        except Exception as exc:  # noqa: BLE001
            # Migration is a best-effort cleanup step (renames old unique_ids
            # to the new format). A failure here should never prevent the
            # integration from loading - worst case, some entities keep their
            # old unique_id until the next successful migration attempt.
            _LOGGER.warning(
                "Unique_id migration failed, continuing without it: %s", exc
            )
    except BaseException:
        # The api is not in entry.runtime_data yet, so async_unload_entry cannot close
        # it: a failed first refresh (portal down, 403, auth) would leak its
        # HTTP sessions, once more per setup retry.
        #
        # BaseException, not Exception: Home Assistant cancels a setup task on
        # shutdown and when it takes too long, and CancelledError is not an
        # Exception - so the one ending that leaves the most behind was the
        # one this never ran for. Re-raised immediately, so a cancellation
        # still cancels.
        await hass.async_add_executor_job(api.close_transport)
        raise

    entry.runtime_data = WemPortalData(api=api, coordinator=coordinator)
    coordinator.publish_in(entry.runtime_data)

    # Everything past this point runs with the store already PUBLISHED, so a
    # failure here cannot be left to async_unload_entry: Home Assistant only
    # calls that for an entry that finished setting up. Without this the
    # store and its two HTTP sessions were leaked - once more on every setup
    # retry, which is exactly when platform setup tends to fail.
    try:
        # The hub the child devices link to. Kept by registry id: current
        # Home Assistant links children through via_device_id, and an entity
        # property cannot look that id up when it builds its DeviceInfo.
        hub = device_registry.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, entry.entry_id)},
            manufacturer="Weishaupt",
            name=entry.title or ENTRY_TITLE,
            model="WEM Portal",
        )
        entry.runtime_data.hub_device_id = hub.id

        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        # Deliberately NO update listener. Home Assistant deprecated combining one
        # with a reloading flow method in 2026.6 and rejects it from 2026.12, and
        # its check is literally `if entry.update_listeners`. Of the sanctioned
        # ways out, this is the one that holds in every case: the reauth flow
        # reloads explicitly, and the options flow is an OptionsFlowWithReload,
        # which the manager reloads after writing - and which refuses to
        # coexist with a listener.
        #
        # Relying on the listener instead looked equivalent and was not. It only
        # fires when the entry actually CHANGED, so re-authenticating with the
        # same password reloaded nothing while the flow still reported success -
        # and it is registered here, at the end of a successful setup, so a reauth
        # that fixes a failed setup had no listener to fire at all. That is the
        # case reauth exists for.

        # Expert write access (web): register the service only while the
        # option is enabled. Everything lives in expert_writer.py - the
        # polling paths (scraper/API/coordinator) are untouched.
        # Needs no option: it writes through the same mobile API the number,
        # select and switch entities already use. Registered BEFORE the
        # expert block, which is the part of this setup that can still fail -
        # so whatever fails below leaves a service registered that the
        # failure path has to take back, and the test for that covers both.
        from .holiday import async_register_holiday_service

        async_register_holiday_service(hass)

        if entry.options.get(CONF_EXPERT_WRITE, False):
            await _async_register_expert_service(hass)
            entry.runtime_data.expert.setup_auto_poll(hass, entry)
        coordinator.async_start_heavy_follow_ups()
    except BaseException:
        # BaseException for the same reason as the block above: a setup task
        # cancelled on shutdown or on the setup timeout ends without an
        # Exception, and this is the half where everything that was already
        # published stays behind. Re-raised at the end, so a cancellation
        # still cancels.
        #
        # Take the platforms back down FIRST, while runtime_data is still
        # readable - their entities were built from it, and unloading them is
        # the only thing that can raise here, so it must not be starved of
        # what it needs.
        #
        # Home Assistant does not unload an entry whose setup failed, so
        # nothing else does this. Without it, everything forwarded before the
        # failure stayed registered: entities of an entry the user sees as
        # failed, unavailable and un-reloadable, one more set per setup retry.
        try:
            await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
        except Exception as unload_exc:  # noqa: BLE001
            # Best effort. The original failure is the one worth raising, and
            # losing it to a secondary error while cleaning up would hide why
            # the setup failed at all.
            _LOGGER.debug(
                "Could not unload the platforms after a failed setup: %s", unload_exc
            )
        # Home Assistant clears runtime_data only when a LOADED entry unloads,
        # so a setup that fails after publishing it has to clear it itself.
        if hasattr(entry, "runtime_data"):
            del entry.runtime_data
        await hass.async_add_executor_job(api.close_transport)
        # Home Assistant does not unload an entry whose setup failed, so
        # nothing else stops the coordinator - and by this point the
        # platforms have been forwarded, their entities have subscribed, and
        # its refresh timer is armed. It would keep polling the portal on its
        # interval for an entry the user sees as failed, against an account
        # that is blocked for 12 hours past 10,000 requests. Available since
        # well before the 2026.9 floor (checked in both).
        await coordinator.async_shutdown()
        # The service is registered one line before the auto-poll setup, so a
        # failure between the two left a domain service behind with no loaded
        # entry to serve it. Runs after runtime_data is gone, so this entry
        # already counts as not loaded.
        _async_release_expert_service(hass, entry)
        from .holiday import async_release_holiday_service

        async_release_holiday_service(hass, entry)
        raise

    return True


async def _load_statistics_cycles(
    hass: HomeAssistant, entry: WemPortalConfigEntry
) -> Any:
    """The statistics groups' day cycles as the last run saved them. A file
    that cannot be read starts every group afresh - warned about, since the
    day then begins at midnight again and a cycle begun by a reset is
    counted twice."""
    try:
        return await get_statistics_store(hass, entry.entry_id).async_load()
    except Exception as exc:  # noqa: BLE001
        _LOGGER.warning("Could not load the energy statistics' day cycles: %s", exc)
        return None


async def _load_scraper_device_id(
    hass: HomeAssistant, entry: WemPortalConfigEntry
) -> str | None:
    """The stable scraper device id, decided once and then persisted, so
    scraped sensors keep a constant device id - and history - across mode
    switches.

    None on a fresh install / first run after upgrade: the api then decides
    it deterministically on the first scrape (preferring the real API device
    id, else the placeholder) and the coordinator persists it. Existing
    installs therefore lock in whatever id they already use.

    Every other None is refused. Carrying on with None does not mean "no id
    yet" - it means the api decides one again, and where that decision lands
    somewhere else, every scraped sensor gets a new unique_id and its history
    is orphaned. Refusing to set up is recoverable and Home Assistant retries
    on its own; losing the history is not. A file Home Assistant could not
    decode is one of these: it is moved aside as `.corrupt.<time>` and
    loads as None, with a repair issue that says to restore a backup.

    `api` mode is let through: it neither reads the id nor saves a new one,
    so a file from an earlier mode would shut it out for good. Moving to a
    scraping mode reloads, and this asks again.
    """
    store = get_scraper_device_store(hass, entry.entry_id)
    uses_the_id = entry.options.get(CONF_MODE, DEFAULT_MODE) != "api"
    try:
        scraper_device_id: str | None = await store.async_load()
    except Exception as exc:  # noqa: BLE001
        if not uses_the_id:
            return None
        raise ConfigEntryNotReady(
            "The stored scraper device id could not be read. Setting up "
            "without it would re-decide the id and move every scraped "
            f"sensor to a new one, so this account is not loaded: {exc}"
        ) from exc
    if scraper_device_id is not None:
        return scraper_device_id
    if uses_the_id and await hass.async_add_executor_job(
        corrupt_scraper_device_copies, store
    ):
        raise ConfigEntryNotReady(
            "The stored scraper device id was corrupt and has been moved aside. "
            "Restore a backup, or delete the .corrupt file to let the id be "
            "decided again, which moves every scraped sensor to a new one."
        )
    return None


def _async_release_expert_service(
    hass: HomeAssistant, config_entry: ConfigEntry
) -> None:
    """Drop the domain-wide expert service unless another entry still needs it.

    Called from two places, and the second one is why it is a function: an
    entry whose SETUP failed after the service was registered never reaches
    async_unload_entry, so the service used to stay behind with nothing loaded
    to serve it.
    """
    if not hass.services.has_service(DOMAIN, SERVICE_SET_EXPERT_PARAMETER):
        return
    still_enabled = any(
        other.entry_id != config_entry.entry_id
        and other.options.get(CONF_EXPERT_WRITE, False)
        and is_still_serving(other)
        for other in hass.config_entries.async_entries(DOMAIN)
    )
    if not still_enabled:
        hass.services.async_remove(DOMAIN, SERVICE_SET_EXPERT_PARAMETER)


def _resolve_expert_entry(
    hass: HomeAssistant,
) -> tuple[WemPortalConfigEntry, WemPortalApi] | None:
    """Return (entry, api) of the single expert-write-enabled, loaded entry.

    Returns None if none - or MORE THAN ONE - entry currently has expert
    write enabled. The service is a single domain-wide registration; closing
    over one specific entry (the former behaviour) meant a second account
    could never be targeted and, worse, a write could hit the wrong account.
    Resolving at call time and refusing when ambiguous makes mis-addressing a
    heating parameter impossible rather than silent.
    """
    candidates = []
    for entry in hass.config_entries.async_entries(DOMAIN):
        if not entry.options.get(CONF_EXPERT_WRITE, False):
            continue
        data = getattr(entry, "runtime_data", None)
        if data is not None:
            candidates.append((entry, data.api))
    return candidates[0] if len(candidates) == 1 else None


def _configured_expert_ids(config_entry: ConfigEntry) -> dict[str, Any]:
    """The ids the user put in slots, keyed by their canonical spelling.

    Both halves of what the service needs: the keys answer "may this be
    written at all", the values are the spelling to send - the one discovery
    produced and the portal has therefore accepted.
    """
    from .expert_options import canonical_entityvalue

    configured = {}
    for slot in range(1, EXPERT_SLOT_COUNT + 1):
        slot_id = config_entry.options.get(CONF_EXPERT_SLOT_ID_TEMPLATE % slot)
        if canonical_entityvalue(slot_id):
            configured[canonical_entityvalue(slot_id)] = slot_id
    return configured


def _load_expert_writer() -> Any:
    """Import the expert client module. Runs in an executor - see the caller."""
    from . import expert_writer

    return expert_writer


async def _async_register_expert_service(hass: HomeAssistant) -> None:
    """Register wemportal.set_expert_parameter (idempotent).

    Takes no entry and no api on purpose: one global registration serves every
    configured account, so the handler resolves its target per call (see
    _resolve_expert_entry) and refuses when it cannot tell which is meant.
    """
    if hass.services.has_service(DOMAIN, SERVICE_SET_EXPERT_PARAMETER):
        return

    # Deferred because the module pulls curl_cffi and lxml (~140 ms,
    # measured) - but deferring moved only WHEN, not onto which thread, so
    # those 140 ms were spent on the event loop. Below the idempotence check
    # as well, so a second account does not arrange for it again.
    expert_writer = await hass.async_add_import_executor_job(_load_expert_writer)
    expert_client = expert_writer.WemPortalExpertClient
    from .expert_options import entityvalue_digest

    short_entityvalue = expert_writer.short_entityvalue

    async def _handle_set_expert_parameter(call: ServiceCall) -> None:
        # Strip once at the boundary: the validity check strips internally,
        # but the raw value is what ends up in the request URL - stray
        # whitespace from a copy/paste would otherwise travel along.
        entityvalue = call.data["entityvalue"].strip()
        value = call.data["value"]

        resolved = _resolve_expert_entry(hass)
        if resolved is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="expert_account_ambiguous",
            )
        target_entry, target_api = resolved

        # Only ids the user configured in a slot may be written. Without this
        # the service is a generic write primitive for ANY parameter of the
        # installation, including ones never surfaced in Home Assistant.
        # Compared in the canonical spelling: hex is case-insensitive, so a
        # caller passing the id in the other case names the same parameter
        # and was refused for a difference that means nothing.
        from .expert_options import canonical_entityvalue

        configured = _configured_expert_ids(target_entry)
        if canonical_entityvalue(entityvalue) not in configured:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="expert_parameter_not_configured",
                translation_placeholders={
                    "entityvalue": short_entityvalue(entityvalue)
                },
            )
        # From here on the CONFIGURED spelling, not the one that was typed.
        # The comparison above is case-insensitive because hex ids mean the
        # same parameter either way - and passing the caller's spelling on
        # from there sent the portal the one thing about this write nothing
        # had checked. The configured id came out of discovery, so the portal
        # has accepted it; that is what makes it the safe one to send under
        # exactly the uncertainty canonical_entityvalue's own comment names.
        entityvalue = configured[canonical_entityvalue(entityvalue)]

        data = getattr(target_entry, "runtime_data", None)
        if data is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="account_not_loaded",
                translation_placeholders={"parameter": short_entityvalue(entityvalue)},
            )
        lock = data.expert.lock
        ev_short = short_entityvalue(entityvalue)

        def _raise_if_unloaded() -> None:
            """Abort gate for a write whose entry is going away.

            The write runs in an executor thread and cannot be cancelled, so
            the only way to stop it is to look before each step.

            Checking that the entry id is still present is NOT enough, in two
            different ways. The store is removed only after the platforms have
            been unloaded, so for the whole teardown the id is still there;
            and a reload puts a NEW store under the SAME id while this write
            still holds the old entry and api. Identity plus the unloading
            flag covers both: a different object means the configuration this
            write belongs to is gone, whatever its id says.

            The reason and nothing more: asked before every request, the
            confirming read included, it cannot say how far the write got.
            """
            reason = data.why_not_current(target_entry)
            if reason is not None:
                raise ExpertOperationAborted(reason)

        from .expert_controller import ExpertBusy

        def _do_write() -> Any:
            # Own short-lived session per write; honors the shared 403
            # cooldown (check) and ENGAGES it on a 403 (activate).
            from .expert_options import expert_client_options

            _raise_if_unloaded()
            # Take AND release the shared per-account lock here, in the worker
            # thread - not on the event loop around the await. Only one expert
            # portal operation per account at a time (shared with the entity
            # writes and the auto-poll), so concurrent calls don't collide on
            # the same parameter or open parallel portal sessions. Held on the
            # loop and released in the awaiting coroutine's finally, a
            # cancellation - a reload, an unload, or shutdown cancelling the
            # calling automation - freed it while this thread was still driving
            # the portal, letting the next operation open a second session
            # beside it. Owned here, it is held for exactly as long as the work
            # is, the way the entity write and the auto-poll already own it.
            if lock is not None and not lock.acquire(blocking=False):
                raise ExpertBusy(
                    "another expert operation is already in progress for this "
                    "account; try again shortly."
                )
            try:
                client = expert_client(
                    target_entry.data.get(CONF_USERNAME),
                    target_entry.data.get(CONF_PASSWORD),
                    cooldown_check=target_api.check_expert_cooldown,
                    cooldown_activate=target_api.activate_expert_cooldown,
                    cookie_jar=target_api.expert_cookies,
                    abort_check=_raise_if_unloaded,
                    **expert_client_options(target_entry.options),
                )
                return client.write_parameter(entityvalue, value)
            finally:
                if lock is not None:
                    lock.release()

        # Run synchronously and RAISE on failure so an automation calling this
        # action can tell whether the write actually succeeded (HA action-
        # exception guidance), instead of the old fire-and-forget that always
        # reported success. An expert write takes ~5-15s (login + Fachmann
        # navigation + write + verify) - acceptable for an explicit, on-demand
        # action. Only a SHORTENED entityvalue appears in any user-facing text.
        try:
            state = await hass.async_add_executor_job(_do_write)
        except ExpertBusy as exc:
            # The worker refused because another expert operation holds the
            # account lock. Surface the same user-facing error the event loop
            # used to raise, not the generic "failed" of the catch-all below.
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="expert_operation_in_progress",
            ) from exc
        except ExpertOperationAborted as exc:
            # The configuration went away mid-write. Usually nothing reached
            # the portal; stopped during the confirming read, the value was
            # already posted, and the message says so. Either way the
            # caller is still waiting on this call, so it has to be told, in
            # the kind of error Home Assistant surfaces.
            # It used to arrive here as an ordinary Exception and be wrapped
            # by the handler below; now that it travels as a control-flow
            # signal it needs saying explicitly, which is clearer anyway.
            _LOGGER.debug("Expert write for %s stopped: %s", ev_short, exc)
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="expert_write_stopped",
                translation_placeholders={"parameter": ev_short, "error": str(exc)},
            ) from exc
        except ValueNotOffered as exc:
            # The caller asked for something the device does not offer - a
            # wrong request, which Home Assistant keeps out of the error log.
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="expert_value_not_offered",
                translation_placeholders={
                    "parameter": ev_short,
                    "value": str(value),
                    "error": str(exc),
                },
            ) from exc
        except ForbiddenError as exc:
            # Already said by the client that met it, at the volume its
            # refusal streak calls for; the caller gets the reason below.
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="expert_write_failed",
                translation_placeholders={
                    "parameter": ev_short,
                    "value": str(value),
                    "error": str(exc),
                },
            ) from exc
        except Exception as exc:
            _LOGGER.error("Expert write failed for %s: %s", ev_short, exc)
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="expert_write_failed",
                translation_placeholders={
                    "parameter": ev_short,
                    "value": str(value),
                    "error": str(exc),
                },
            ) from exc
        # The write verified itself against the portal; that answer is exactly
        # what the entity for this id should be showing.
        data.expert.apply_verified_write(entityvalue, state)
        # The dialog's own wording, which is the number for an ordinary
        # parameter and the only readable answer for one set beside the
        # scale - where `current` is empty by design.
        written = state.portal_text or state.current
        _LOGGER.info(
            "Expert parameter %s set to %s (allowed range %s..%s)",
            ev_short,
            written,
            state.min_value,
            state.max_value,
        )
        if target_entry.options.get(CONF_EXPERT_NOTIFY_ON_SUCCESS, False):
            persistent_notification.async_create(
                hass,
                await async_translated_message(
                    hass,
                    "expert_write_succeeded",
                    parameter=ev_short,
                    value=str(written),
                ),
                title=await async_translated_message(
                    hass, "expert_write_succeeded_title"
                ),
                notification_id=f"wemportal_expert_{entityvalue_digest(entityvalue)}",
            )

    # Registered as an ADMIN service: it writes real settings on a heating
    # system. A plain async_register lets any authenticated user call it, and
    # nothing in the handler checked call.context.user_id - the opt-in option
    # and the installation-specific id are obscurity, not access control.
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_SET_EXPERT_PARAMETER,
        _handle_set_expert_parameter,
        schema=vol.Schema(
            {
                vol.Required("entityvalue"): cv.string,
                # A number, or the word the dialog shows for an option that
                # is not one ("Aus"). Coerce first, so "30" stays a number
                # and only what cannot be one travels on as text.
                vol.Required("value"): vol.Any(vol.Coerce(float), cv.string),
            }
        ),
    )


async def async_migrate_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """Handle schema migrations."""
    # V1 -> V2 needs no data-schema change (entity-id migration happens
    # dynamically in async_setup_entry via migrate_unique_ids). But the entry
    # version must actually be bumped, otherwise HA keeps treating a V1 entry
    # as migration-pending and re-runs this on every startup.
    if config_entry.version < 2:
        hass.config_entries.async_update_entry(config_entry, version=2)
    return True


def _backfill_account_unique_id(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Give an older entry the account unique_id it predates.

    Deliberately NOT in async_migrate_entry: Home Assistant only calls that
    when the entry version differs from the handler's, so every entry already
    at the current version - i.e. everyone who has run a recent release -
    would never be reached. This runs on every setup and does nothing once
    the id is in place.
    """
    if entry.unique_id is not None:
        return
    wanted = account_unique_id(entry.data.get(CONF_USERNAME))
    if not wanted:
        _LOGGER.debug(
            "No username on entry %s; leaving it without an id.", entry.entry_id
        )
        return
    taken = {
        other.unique_id
        for other in hass.config_entries.async_entries(DOMAIN)
        if other.entry_id != entry.entry_id
    }
    if wanted in taken:
        # Two entries for one account - exactly what the unique_id prevents
        # from now on. Assigning it twice is not allowed, so this entry is
        # left as it is rather than failing to load.
        _LOGGER.warning(
            "Another config entry already covers this WEM Portal account, so "
            "this one keeps no account id. Consider removing the duplicate."
        )
        return
    hass.config_entries.async_update_entry(entry, unique_id=wanted)


async def async_unload_entry(
    hass: HomeAssistant, config_entry: WemPortalConfigEntry
) -> bool:
    """Handle removal of an entry."""
    # Flagged BEFORE the platforms come down, not when the store is finally
    # removed below: unloading the platforms is the slow part, and anything
    # already talking to the portal in a worker thread has to learn about the
    # teardown at its next gate rather than at the end of it.
    data = getattr(config_entry, "runtime_data", None)
    if data is not None:
        data.begin_unload()
        # A save that had already passed its gate is on the disk right now.
        # Waited out here rather than left running: what comes after this
        # unload is either the removal that deletes those stores or the
        # reload that writes new ones, and an in-flight write finishing later
        # would land on top of both.
        await data.coordinator.async_wait_for_store_writes()
    unload_ok = bool(
        await hass.config_entries.async_unload_platforms(config_entry, PLATFORMS)
    )
    if not unload_ok:
        # The entry stays loaded and keeps polling, so it must also stay
        # writeable. Leaving the flag set turned a refused unload into an
        # entry whose every write said "the integration is being unloaded"
        # until Home Assistant restarted.
        if data is not None:
            data.abort_unload()
        # `unloading` was set before the slow platform unload, so another entry
        # coming down in that window saw this one as already gone and released
        # the shared domain services. This one is staying, so put back the ones
        # it needs - both registrations are idempotent, a no-op when nothing
        # took them.
        from .holiday import async_register_holiday_service

        async_register_holiday_service(hass)
        if config_entry.options.get(CONF_EXPERT_WRITE, False):
            await _async_register_expert_service(hass)
        return False

    # Not unconditionally: the streak belongs to the ACCOUNT, and a legacy
    # duplicate entry of the same one is still allowed to load. Clearing it
    # here took the count out from under the entry that stays - and the
    # removal logic that protects the rest of the account state runs later, so
    # by the time it decides to keep it, it is already zero.
    if not another_entry_shares_this_account(hass, config_entry):
        forget_auth_failures(config_entry.data.get(CONF_USERNAME))
    # An unloaded entry cannot re-check what its issues report, so they come
    # down with it; whatever still holds after a reload is re-raised within
    # a few cycles by the code that watches it.
    _async_delete_entry_issues(hass, config_entry.entry_id)
    # runtime_data is still readable here - Home Assistant drops it only
    # after this returns True. Close the API + scraper HTTP sessions so
    # they don't linger open after the entry is unloaded/reloaded.
    if data is not None:
        await hass.async_add_executor_job(data.api.close_transport)
    # The expert service is a single domain-wide registration shared by
    # all entries. Only remove it once NO remaining loaded entry still
    # has expert write enabled - previously unloading ANY entry removed
    # it globally, killing the service for other accounts.
    _async_release_expert_service(hass, config_entry)
    from .holiday import async_release_holiday_service

    async_release_holiday_service(hass, config_entry)

    return True


def _async_delete_entry_issues(hass: HomeAssistant, entry_id: str) -> None:
    """Drop every repair issue raised under this entry.

    Issue ids start with the entry id by contract (tests/test_repairs.py
    pins that), which is what makes deleting them by prefix possible.
    Called from unload AND removal: an entry whose setup failed never
    reaches async_unload_entry, but its first refresh can already have
    raised the rate-limit issue.
    """
    registry = issue_registry.async_get(hass)
    stale = [
        issue_id
        for domain, issue_id in registry.issues
        if domain == DOMAIN and issue_id.startswith(f"{entry_id}_")
    ]
    for issue_id in stale:
        issue_registry.async_delete_issue(hass, DOMAIN, issue_id)


async def async_remove_config_entry_device(
    hass: HomeAssistant,
    config_entry: WemPortalConfigEntry,
    device_entry: device_registry.DeviceEntry,
) -> bool:
    """Whether the user may delete this device from the registry by hand.

    Without this the delete button does not exist at all, so a device the
    installation lost - a module taken out, a controller replaced - stayed in
    the list forever with entities that would never update again.

    Two devices are refused. The hub is not a portal device: it stands for
    the entry, and the expert numbers hang off it, so deleting it would take
    entities the portal still serves. And an entry whose coordinator has no
    data yet knows of no device at all, which is indistinguishable from an
    installation that lost every one of them - answering then would offer up
    the whole device list while the integration is still starting.
    """
    if (DOMAIN, config_entry.entry_id) in device_entry.identifiers:
        return False

    data = getattr(config_entry, "runtime_data", None)
    reported = data.coordinator.data if data is not None else None
    if not reported:
        return False

    live = {device_identifier(config_entry.entry_id, str(one)) for one in reported}
    return not (device_entry.identifiers & live)


async def async_remove_entry(
    hass: HomeAssistant, config_entry: WemPortalConfigEntry
) -> None:
    """Delete what a removed entry would otherwise leave behind for good.

    Home Assistant calls this only when the entry is removed, not on an
    unload or reload. Neither store was ever deleted before, so a removed
    entry left its module cache and scraper device id in .storage forever -
    and the account state kept remembering an account that no longer exists
    in this installation.
    """
    await get_modules_store(hass, config_entry.entry_id).async_remove()
    await async_remove_scraper_device_store(hass, config_entry.entry_id)
    await get_statistics_store(hass, config_entry.entry_id).async_remove()
    _async_delete_entry_issues(hass, config_entry.entry_id)
    forget_account_state_if_last_entry(hass, config_entry)
