"""What one configured account holds while it is loaded.

This used to be a bare dict under `hass.data[DOMAIN][entry_id]`, created with
three keys and grown to ten - the other seven added from wherever needed one,
each spelled out as a string at every use. A dict access that misses returns
None instead of failing, so a typo is silent: the auto-poll simply never
starts, or a lock is silently absent and two portal operations run at once.

Home Assistant's own answer is `entry.runtime_data`, available on the minimum
version this integration supports. It also removes the attribute itself when
the entry unloads, which makes "is this entry still loaded?" a question the
framework answers rather than one this integration tracks by hand.
"""

from __future__ import annotations

import math
import threading
from collections.abc import Iterable
from dataclasses import dataclass, field, fields, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final, NamedTuple

from homeassistant.config_entries import ConfigEntry

from .expert_controller import ExpertController

if TYPE_CHECKING:
    from .coordinator import WemPortalDataUpdateCoordinator
    from .wemportalapi import WemPortalApi


def account_unique_id(username: str | None) -> str:
    """Normalised account id: the config entry's unique_id AND the key the
    per-account state lives under.

    Portal usernames are email addresses, so casing and stray whitespace are
    not meaningful - but a raw comparison treated "Max@example.org" and
    "max@example.org" as two accounts, which meant two entries polling the
    same installation twice.
    """
    return (username or "").strip().lower()


@dataclass
class AccountState:
    """What one portal account remembers ACROSS reloads.

    Every field here used to be its own module-level global in the module
    that used it - six of them across five files, each invisible from the
    others. They exist because a reload rebuilds every object while the
    portal's memory does not reset: a 403 backoff must not be forgotten by
    the very reload it caused, and a warning already given must not
    repeat after every options change.

    NOT here on purpose: the API-wide 403 backoff
    (transport._BLOCKED_UNTIL). The portal rate-limits per IP, not per
    account, so that one is shared by every account of the installation.
    """

    # Consecutive auth failures, seeding the coordinator's reauth counter -
    # a failed setup triggers the very reload that would otherwise reset it.
    auth_failures: int = 0
    # Monotonic deadline of the expert (web) 403 backoff. Per account, with
    # a test pinning that one account's backoff does not spread to another.
    expert_blocked_until: float = 0.0
    # API logins turned away in a row, reset by one that works: the first
    # bare refusal is let pass, the next is the block. See LoginRefused.
    refused_logins: int = 0

    def note_refused_login(self) -> bool:
        """Count a refused API login; True for the first of a streak."""
        self.refused_logins += 1
        return self.refused_logins == 1

    # Expert requests refused in a row, reset by an expert operation that went
    # through (not by its login): the first is said as info, a repeat as a
    # warning.
    expert_refusals: int = 0

    def note_expert_refusal(self) -> bool:
        """Count a refused expert request; True for the first of a streak."""
        self.expert_refusals += 1
        return self.expert_refusals == 1

    # Web (scraper) logins turned away in a row, reset by a scrape that
    # works: the first retries in five minutes, the next is the block.
    refused_web_logins: int = 0
    # Monotonic; no scrape before it after such a refusal. Here rather than on
    # the api: a reload or a repeated setup builds a new api at once.
    web_login_retry_at: float | None = None

    def note_refused_web_login(self) -> bool:
        """Count a refused web login; True for the first of a streak."""
        self.refused_web_logins += 1
        return self.refused_web_logins == 1

    # NOT here either, and that is a decision rather than an oversight: the
    # two gates on statistics and schedules. They were moved here and
    # moved back out. A reload builds a new api with no readings - it gets
    # the module cache and the scraper id, never the data - so a gate that
    # survived it held back the very fetch that would have refilled the
    # sensors, leaving them unknown for up to an hour. What it saved was
    # about eleven requests per options save against ten thousand per twelve
    # hours. The gates belong with the data they guard, and that is the api
    # object.
    # One warning per subject, surviving the reload that rebuilds the
    # objects doing the warning.
    duplicate_rows_reported: set[str] = field(default_factory=set)
    unreadable_values_reported: set[tuple[str, str]] = field(default_factory=set)
    maintenance_announcements_reported: set[str] = field(default_factory=set)
    missing_job_ids_reported: set[str] = field(default_factory=set)
    # Per expert id, the reason its read last failed - see read_many.
    expert_reads_failing: dict[str, str] = field(default_factory=dict)
    # Only one expert portal operation per ACCOUNT at a time - the poll, an
    # entity write and the domain service all drive the same Fachmann
    # session. It lived on the controller, which is per ENTRY, and a legacy
    # duplicate entry of one account is still allowed to load: two entries
    # meant two locks and therefore no serialisation at all, which is the one
    # thing this lock exists for.
    expert_lock: threading.Lock = field(default_factory=threading.Lock)


# The ONE sanctioned module-level mutable in this package: the registry the
# per-account state survives reloads in. Anything else that wants to outlive
# its object belongs in here - the guard test enforces exactly that.
_ACCOUNT_STATES: dict[str, AccountState] = {}


def account_state(username: str | None) -> AccountState:
    """The reload-surviving state of one portal account."""
    return _ACCOUNT_STATES.setdefault(account_unique_id(username), AccountState())


def forget_account_state(username: str | None) -> None:
    """Drop one account's remembered state - config entry removal only.

    The state exists to survive reloads, so nothing short of the account
    actually leaving the installation may call this.
    """
    _ACCOUNT_STATES.pop(account_unique_id(username), None)


def reset_account_states_for_tests() -> None:
    """Only the test suite has any business calling this - production has no
    other situation in which forgetting EVERY account's memory is correct."""
    _ACCOUNT_STATES.clear()


# Claimed by no kind, so every kind that asks is turned away.
_TURN_HELD_FOR_SETUP: Final = "setup"


class HeavyFetchTurns:
    """Which burst of requests a poll cycle has already spent.

    The daily parameter re-read, the weekly programmes and the statistics
    each cost a burst, and their guards - hourly or as chosen, daily - line up
    and then stay lined up, so every hour's extra traffic left inside one
    minute. One kind per cycle; the others stay due and take the next.

    The kinds turned away queue up, oldest first, and only the head of the
    queue may take the next turn. Anything less was not fair: first come,
    first served let a programme retried every cycle - it comes first in the
    cycle - starve the statistics, and a set of waiting kinds still let the
    earlier caller win whenever three were waiting.

    The queue moves only in cycles where some kind asked. A `both`-mode tick
    that scrapes without reading the API asks nothing, and settling the
    queue there wiped what the statistics were owed. A queued kind that did
    not ask in a cycle where others did leaves the queue - it is no longer
    due, and holding the head for it would block everyone.
    """

    def __init__(self) -> None:
        self._claimed: str | None = None
        self._queue: list[str] = []
        self._asked: set[str] = set()

    @property
    def waiting(self) -> bool:
        """Whether a kind was turned away and still has its burst to spend."""
        return bool(self._queue)

    def hold_for_setup(self) -> None:
        """Spend this cycle's turn on nothing: the setup is waiting for it.
        The kinds that ask queue up as usual, in the order they asked."""
        self._claimed = _TURN_HELD_FOR_SETUP

    def new_cycle(self) -> None:
        if self._asked:
            self._queue = [kind for kind in self._queue if kind in self._asked]
        self._claimed = None
        self._asked = set()

    def claim(self, kind: str) -> bool:
        """Whether `kind` may spend its burst now; claims the cycle if so."""
        self._asked.add(kind)
        if self._claimed == kind:
            return True
        head = self._queue[0] if self._queue else kind
        if self._claimed is not None or head != kind:
            if kind not in self._queue:
                self._queue.append(kind)
            return False
        self._claimed = kind
        if self._queue:
            self._queue.pop(0)
        return True


class ModuleRef(NamedTuple):
    """One module of one device, as the portal addresses it.

    The pair travelled as a bare `(index, type)` tuple in memory and as an
    "index:type" string in the persisted module cache, both assembled by
    hand wherever needed. A NamedTuple gives the two numbers their names
    back while every existing tuple comparison, unpacking and dict lookup
    keeps working - which is what lets the migration happen in slices.
    """

    module_index: int
    module_type: int

    @classmethod
    def from_storage_key(cls, key: str) -> ModuleRef:
        """The reference a persisted "index:type" cache key names.

        Raises ValueError on anything else: an unreadable key means the
        store is not ours to guess about.
        """
        index_text, type_text = key.split(":", 1)
        return cls(module_index=int(index_text), module_type=int(type_text))

    def as_storage_key(self) -> str:
        """The "index:type" spelling the persisted module cache uses.

        Pinned by test: existing installations have these strings on disk,
        so order and separator are a compatibility contract, not a style
        choice.
        """
        return f"{self.module_index}:{self.module_type}"


class CycleEnd(NamedTuple):
    """The last value of a cycle that has just ended, under the reset it was
    counted from - published before the cycle that follows it."""

    value: float
    last_reset: datetime


@dataclass(slots=True)
class Reading:
    """One portal value, in the one shape every entity platform consumes.

    This used to be a dict grown by four different writers - the mapper's
    control form, its plain-sensor form, the scraped row and the statistics
    row - each with its own key set, so every reader guarded every access
    with .get() and a missing key was indistinguishable from a typo'd one.
    Attribute access fails loudly, mypy can check it, and "which fields can
    a reading carry" is answered here instead of by grepping the writers.

    Deliberately mutable: value aging, the scraped-row translation pass and
    the schedule-detail attach all update a reading in place, and each of
    those writers is itself pinned by tests.

    Not every device entry is a Reading: the per-device dict also carries
    the raw ConnectionStatus gate as a plain int, so iteration filters with
    isinstance(..., Reading) - one uniform guard instead of per-key checks.
    """

    value: Any = None
    unit: str | None = None
    icon: str | None = None
    friendly_name: str | None = None
    parameter_id: str | None = None
    platform: str = "sensor"
    data_type: int | None = None
    module_index: int | None = None
    module_type: int | None = None
    min_value: float | None = None
    max_value: float | None = None
    # The bounds the portal describes for this parameter, kept where the
    # range above is not them - see share_the_room_setpoint_range.
    described_min: float | None = None
    described_max: float | None = None
    step: float | None = None
    options: list[str] | None = None
    options_names: list[str] | None = None
    circuit_times_day: list[Any] | None = None
    possible_values: list[Any] | None = None
    device_class: str | None = None
    state_class: str | None = None
    # Where the cycle of a `total` reading began: the statistics groups
    # report one day's energy each.
    last_reset: datetime | None = None
    # A statistics day that ended after the last read: its final value goes
    # out before this reading's, or what the day gained since is lost.
    closing: CycleEnd | None = None
    # The full fault list of the error-messages status sensor - the state is
    # capped by Home Assistant, this attribute is not.
    errors: list[Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        """Compact dict form for diagnostics and the golden snapshot.

        Only fields that carry something - except `value`, which stays even
        when None: a reading with no value this cycle is a statement about
        the portal, not an omission of this serialisation.
        """
        compact = {
            f.name: getattr(self, f.name)
            for f in fields(self)
            if getattr(self, f.name) is not None
        }
        return {"value": self.value, **compact}


# The room setpoints of a heating circuit by parameter id, lowest first:
# reduced, normal, comfort. The portal keeps them in this order.
ROOM_SETPOINTS: Final = ("Absenk", "Normal", "Komfort")


def _described_bounds(parameter: Any) -> tuple[float, float] | None:
    """Both bounds of one parameter description, or None unless the portal
    gave two finite numbers."""
    if not isinstance(parameter, dict):
        return None
    try:
        bounds = float(parameter["MinValue"]), float(parameter["MaxValue"])
    except KeyError, TypeError, ValueError:
        return None
    return bounds if all(math.isfinite(bound) for bound in bounds) else None


def share_the_room_setpoint_range(
    api_data: dict[str, dict[str, Any]],
    device_id: str,
    names: Iterable[str],
    module: dict[str, Any],
) -> None:
    """Give the room setpoints among one module's `names` one range.

    The portal describes each with bounds of its own, and they are not the
    ones it holds to. Seen on two installations, as reduced / normal /
    comfort: 16-20 / 18-21 / 20-28 on one and 16-21 / 16-22 / 21-28 on the
    other, a normal temperature of 23 above its described 21, and the
    portal's own page offering 16 to 28 for each. Home Assistant checks a
    value against the range before this integration is asked, so the
    described bounds made values the portal takes unsettable.

    The lowest minimum to the highest maximum is the range the page showed on
    the one installation it was compared on. Taken from the descriptions
    of `module`, not from the rows: an answer that leaves a
    setpoint out would otherwise narrow the others for that cycle, and a
    setpoint the portal gave no bounds for would spread a guessed range.
    What does hold between the three is their order, which the write checks.
    """
    parameters = module.get("parameters") or {}
    described = {
        parameter_id: bounds
        for parameter_id in ROOM_SETPOINTS
        if (bounds := _described_bounds(parameters.get(parameter_id))) is not None
    }
    if len(described) < 2:
        return
    lowest = min(low for low, _high in described.values())
    highest = max(high for _low, high in described.values())
    rows = api_data[device_id]
    for name in names:
        row = rows[name]
        if row.platform != "number" or row.parameter_id not in ROOM_SETPOINTS:
            continue
        own_low, own_high = described.get(row.parameter_id, (None, None))
        rows[name] = replace(
            row,
            min_value=lowest,
            max_value=highest,
            described_min=own_low,
            described_max=own_high,
        )


def room_setpoint_neighbours(
    rows: dict[str, Any],
    module_index: int | None,
    module_type: int | None,
    parameter_id: str,
) -> list[str]:
    """The other room setpoints of the module `parameter_id` is one of.

    Empty for a parameter that is not a room setpoint. Asked of the rows'
    existence, whatever they hold and whatever platform they are on: a
    neighbour without a value just now, or one the portal lets nobody write,
    is still there to be crossed.
    """
    if parameter_id not in ROOM_SETPOINTS:
        return []
    return [
        row.parameter_id
        for row in rows.values()
        if isinstance(row, Reading)
        and row.parameter_id in ROOM_SETPOINTS
        and row.parameter_id != parameter_id
        and (row.module_index, row.module_type) == (module_index, module_type)
    ]


def crossed_room_setpoint(
    parameter_id: str, value: float, held: dict[str, float]
) -> str | None:
    """Why `value` cannot be written to this room setpoint, or None.

    `held` is what its neighbours hold now. The written one has to stay
    above every setpoint before it in ROOM_SETPOINTS and below every one
    after it; equal counts as crossed, as on the portal's own page.
    """
    place = ROOM_SETPOINTS.index(parameter_id)
    for other_place, other in enumerate(ROOM_SETPOINTS):
        if other not in held:
            continue
        must_stay_above = other_place < place
        in_order = value > held[other] if must_stay_above else value < held[other]
        if not in_order:
            side = "above" if must_stay_above else "below"
            return (
                f"{value} does not stay {side} {other} ({held[other]}). The "
                f"portal keeps {' < '.join(ROOM_SETPOINTS)}."
            )
    return None


def date_companions(
    rows: dict[str, Any],
    module_index: int | None,
    module_type: int | None,
    exclude_key: str,
) -> dict[str, float]:
    """The date parameters of one module in `rows`, at their current value,
    excluding `exclude_key`.

    These are the other dates a single-date write carries along: a holiday is a
    range the portal will not take a half of (see WemPortalDate). `rows` is one
    device's readings keyed by their data key - read by the caller from the
    api's own rows under the api lock, not the coordinator's published snapshot,
    which lags a rebind behind after a transport reset and would repeat a stale
    value that undid a concurrent write.
    """
    companions: dict[str, float] = {}
    for key, row in rows.items():
        # Some rows are plain counters, not parameters - skip anything that is
        # not one, and the row being written itself.
        if not isinstance(row, Reading) or key == exclude_key:
            continue
        if row.platform != "date":
            continue
        if (row.module_index, row.module_type) != (module_index, module_type):
            continue
        try:
            companions[row.parameter_id or key] = float(row.value)
        except TypeError, ValueError:
            # No readable value to repeat; a guess would set a date nobody
            # asked for.
            continue
    return companions


@dataclass
class WemPortalData:
    """Runtime state of one loaded config entry."""

    api: WemPortalApi
    coordinator: WemPortalDataUpdateCoordinator

    # Everything the expert path owns: the shared lock, the entities, the
    # optional poll timer and the per-id failure tally. Nine fields sat here
    # before, each reachable from anywhere that could reach this store, and
    # "is the poll running" was a question you answered by reading three.
    expert: ExpertController = field(default_factory=ExpertController)

    # Set before the platforms are unloaded, which is the slow part - anything
    # already talking to the portal in a worker thread has to learn about the
    # teardown at its next gate rather than at the end of it. Home Assistant
    # only drops runtime_data once the unload has finished, so its presence
    # alone cannot answer this.
    unloading: bool = False

    # The hub device's registry id, kept from the moment setup creates it:
    # child devices link to the hub by that id on current Home Assistant, and
    # an entity property cannot look it up when it builds its DeviceInfo.
    # None only for test doubles that never register a hub.
    hub_device_id: str | None = None

    def __post_init__(self) -> None:
        # The controller holds the store, not the entry: an in-flight poll
        # must still find the api it was using AFTER the entry was unloaded,
        # because Home Assistant drops runtime_data at the end of the
        # teardown while the read is still running. Reading it back through
        # the entry raised AttributeError there instead of skipping.
        self.expert.bind(self)

    def begin_unload(self) -> None:
        """Announce the teardown, before the platforms come down.

        A named operation rather than a bare flag assignment: it is set at
        one moment and read at four gates, and the reason it has to be set
        THIS early is what gets lost when it is one line in the middle of
        async_unload_entry.
        """
        self.unloading = True

    def abort_unload(self) -> None:
        """Take the announcement back when the teardown did not happen.

        A platform may refuse to unload, and Home Assistant then leaves the
        entry loaded and running. Without this the flag stayed set for the
        life of that entry: polling carried on, but every write - entity and
        service alike - answered "the integration is being unloaded" forever,
        and only a restart cleared it.
        """
        self.unloading = False

    def why_not_current(self, config_entry: ConfigEntry) -> str | None:
        """Why an operation holding THIS state may no longer act, or None.

        The entry id answers neither of the two ways it can happen. Home
        Assistant removes runtime_data only once the platforms are down, so
        for the whole teardown the id is still there; and a reload puts a NEW
        state under the SAME id while the operation still holds the old one.
        Identity plus the flag covers both.
        """
        if getattr(config_entry, "runtime_data", None) is not self:
            return "the integration was reloaded"
        if self.unloading:
            return "the integration is being unloaded"
        return None


# The entry type carrying the above, so `entry.runtime_data` is typed at every
# use instead of being an untyped dict lookup.
WemPortalConfigEntry = ConfigEntry[WemPortalData]


def is_still_serving(config_entry: ConfigEntry) -> bool:
    """Whether this entry can still answer a call for a domain-wide service.

    `runtime_data is not None` is not that question, and the difference only
    shows when two entries come down together: Home Assistant drops
    runtime_data AFTER async_unload_entry returns, so each of the two saw the
    other as loaded, neither released the shared service, and it stayed
    registered with nothing behind it. `unloading` is set at the very top of
    the teardown, which is exactly the window that has to be visible - and
    why_not_current already knows it, along with the reload case.
    """
    data: WemPortalData | None = getattr(config_entry, "runtime_data", None)
    return data is not None and data.why_not_current(config_entry) is None


def raise_if_not_writable(config_entry: ConfigEntry, what: str) -> WemPortalData:
    """The gate every write from an entity passes through.

    `unloading` is set at the very top of async_unload_entry, before the
    platforms come down - and that gap is real time: tearing down four
    platforms and their entities takes long enough for a frontend click to
    land in the middle of it. Only the domain service used to check, so
    Number, Select, Switch and the expert entity could each still start a
    write into a session that was about to be closed.

    Returns the runtime data so the caller does not look it up twice.
    """
    from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

    from .const import DOMAIN

    data: WemPortalData | None = getattr(config_entry, "runtime_data", None)
    if data is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="account_not_loaded",
            translation_placeholders={"parameter": what},
        )
    if data.why_not_current(config_entry) is not None:
        # Only the unload can be the reason here: `data` was read from this
        # entry a line above, so it cannot be a state a reload replaced. A
        # fixed key rather than the reason's own words, which are English.
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="account_unloading",
            translation_placeholders={"parameter": what},
        )
    return data
