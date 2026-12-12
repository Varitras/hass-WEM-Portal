"""
Sensor platform for wemportal component
"""

import logging

import json
import math
import re
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorStateClass,
)
from homeassistant.components.sensor.const import (
    ATTR_LAST_RESET,
    NON_NUMERIC_DEVICE_CLASSES,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_USERNAME,
    MAX_LENGTH_STATE_STATE,
    EntityCategory,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import GITHUB_PROJECT_URL
from .entity import async_add_readings_as_they_appear, WemPortalEntity
from .models import CycleEnd, Reading, account_state
from .wemportalapi import (
    CONNECTION_STATES,
    DEVICE_STATUS_CONNECTION,
    DEVICE_STATUS_ERROR_MESSAGES,
    DEVICE_STATUS_HAS_ERRORS,
    DEVICE_STATUS_ROWS,
    HAS_ERRORS_STATES,
)
from .utils import (
    build_device_info,
    device_is_reachable,
    device_model,
    fix_value_and_unit,
    is_nothing_active,
    kept_unit,
    takes_a_unit,
    unit_from_name,
    unit_to_device_class,
    unit_to_state_class,
)

_LOGGER = logging.getLogger(__name__)

# Zero is unlimited, and that is what a coordinator platform already does:
# the readings come from one shared refresh, so no entity fetches on its own.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Sensor entry setup."""

    async_add_readings_as_they_appear(
        config_entry, async_add_entities, "sensor", WemPortalSensor
    )


# One of these payloads carries THREE kinds of key, and only the first is a
# time window:
#
#   "MO-1": "00:00-24:00"     the n-th window of a day
#   "MO":   "HLL"             one letter per window, in the same order
#   "zone", "type", "mode", "cmd", "status", "TransferId"
#                             how the programme was transferred - not the
#                             programme
#
# Splitting every key on "-" and keeping the first part put all three in one
# basket: the letters were rendered as a period of Monday, and the transfer
# fields became weekdays of their own. What the letters MEAN is not
# established - only that they line up with the windows by position - so
# they are passed through and not interpreted.
_WINDOW_KEY = re.compile(r"^(?P<day>.+)-(?P<slot>\d+)$")

# How the portal spells a slot that is not in use.
_UNUSED_WINDOW = "00:00-00:00"

# The portal numbers the days 1..6 for Monday..Saturday and 0 for Sunday, and
# the JSON lists them in exactly that order. Taking the day NAMES from there
# means no weekday table lives here and nothing has to know which language the
# portal speaks.
_DAY_ORDER = (1, 2, 3, 4, 5, 6, 0)


def _is_a_finite_number(value) -> bool:
    """Whether Home Assistant can take `value` as a numeric state.

    Not finite counts as unreadable: the API hands over numbers that never
    pass parse_portal_number, and Home Assistant raises on a NaN or infinite
    state.
    """
    try:
        return math.isfinite(float(value))
    except TypeError, ValueError:
        return False


def _a_unit_guessed_onto_a_word(raw, row, stored) -> bool:
    """Whether the stored unit is one an older release guessed onto a word.

    Releases up to 1.15.0 gave a scraped word such as "Nein" the unit its
    row's name suggests, and stored it with the entity. Brought back, it made
    the word unreadable for good: every later answer keeps the unit the
    entity has. Narrow on purpose - a word whose last stored state was a
    number, or whose stored unit is not the one the name suggests ("Stop" on
    a kW reading), keeps the unit. A numeric row that shows a word across the
    restart cannot be told apart and shows it as text until its next number.
    """
    return (
        not takes_a_unit(raw)
        and stored.native_value is None
        and row is not None
        and stored.native_unit_of_measurement == unit_from_name(row.parameter_id or "")
    )


def _report_unreadable_value(name, value, reported) -> None:
    """Say once that a reading could not be made into a number.

    The portal sometimes sends a word this integration does not know - a pump
    speed reading "Stop" is the one in upstream issue #146, on an
    installation whose portal writes "Aus" and "off" everywhere else. That is
    a legitimate answer, not a fault, and it arrives on every single cycle
    for as long as the condition lasts. Warning each time filled the log with
    a line that never changes and never resolves, which is how a real problem
    goes unnoticed.

    Once per sensor and value instead - and the one line is worth reading:
    it names the word and asks for it, so adding it to the vocabulary later
    rests on a report rather than on a guess about somebody else's heat pump.

    The value is keyed by its repr, because what arrives here is whatever the
    portal sent and need not be hashable.
    """
    key = (name, repr(value))
    if key in reported:
        return
    reported.add(key)
    _LOGGER.warning(
        'Cannot read %r as a number for "%s", so it shows as unknown. If the '
        "WEM Portal shows something meaningful there, please report that word "
        "at %s - it is probably a state this integration does not know yet.",
        value,
        name,
        GITHUB_PROJECT_URL,
    )


def _parse_schedule(raw):
    """A weekly programme as day -> [(window, letter), ...], or None.

    Days come back in the order the portal sent them, which is also the order
    of the week - so nothing here has to know what a week looks like, or
    which language the day abbreviations are in.

    Returns None when the value is not a schedule after all. What is built
    from this is decoration around a reading: getting it wrong must never
    cost the reading itself.
    """
    try:
        parsed = json.loads(raw)
    except TypeError, ValueError:
        return None
    if not isinstance(parsed, dict):
        return None

    windows: dict[str, dict[int, str]] = {}
    marks: dict[str, str] = {}
    for key, value in parsed.items():
        if not isinstance(key, str) or not isinstance(value, str):
            continue
        match = _WINDOW_KEY.match(key)
        if match:
            windows.setdefault(match["day"], {})[int(match["slot"])] = value
        else:
            marks[key] = value

    schedule = {}
    for day, slots in windows.items():
        # Looked up only for days that actually HAVE windows, which is what
        # keeps "zone" and "status" from becoming days of the week.
        letters = marks.get(day, "")
        periods = []
        for slot in sorted(slots):
            period = slots[slot].strip()
            if period in ("", _UNUSED_WINDOW):
                continue
            # By position, and only where there is one to take: a payload
            # whose letters do not line up must not silently borrow the
            # wrong one.
            letter = letters[slot - 1] if 0 < slot <= len(letters) else ""
            periods.append((period, letter))
        if periods:
            schedule[day] = periods
    return schedule or None


def _day_labels(raw):
    """Day number -> the name the portal gives that day, or None.

    Built from the window keys in the order they arrive, which is the order
    of the week. Refuses anything that is not exactly seven days: a wrong
    label would file a whole day's programme under the wrong heading, and
    falling back to the JSON view is the better failure.
    """
    try:
        parsed = json.loads(raw)
    except TypeError, ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    days = []
    for key in parsed:
        if not isinstance(key, str):
            continue
        match = _WINDOW_KEY.match(key)
        if match and match["day"] not in days:
            days.append(match["day"])
    if len(days) != len(_DAY_ORDER):
        return None
    # strict, although the length was just checked: the guarantee then lives
    # on this line rather than two above it, where a later edit can move it
    # out from under this one. Pairing seven day numbers with six names would
    # file a whole day's programme under the wrong heading.
    return dict(zip(_DAY_ORDER, days, strict=True))


def _level_names(possible_values) -> dict[Any, str]:
    """Level number -> the portal's own word for it.

    The portal ships this alongside the programme, which is what makes the
    names right rather than guessed - and right in the portal's language
    rather than in one this file would have had to pick.
    """
    names = {}
    for entry in possible_values or []:
        if not isinstance(entry, dict):
            continue
        text = entry.get("Text")
        # Not str() of it: a null became the word "None" and passed as a name.
        text = text.strip() if isinstance(text, str) else ""
        if text:
            names[entry.get("Value")] = text
    return names


def _clock(minutes: int) -> str:
    """Minutes since midnight as the portal writes a time. 1440 is 24:00."""
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _stretches(circuit_times):
    """A day as (start, end, level), reading each entry as an END.

    Measured against the portal's own view of the same programme:
    360/610/810/1440 carrying 3/2/1/3 is exactly the four cycles it lists -
    00:00-06:00 comfort, 06:00-10:10 normal, 10:10-13:30 reduced, then
    comfort again. The reduced stretch has no window in the JSON at all,
    which is the whole reason this source is worth preferring.
    """
    stretches = []
    start = 0
    for entry in circuit_times or []:
        if not isinstance(entry, dict):
            continue
        end = entry.get("MinutesSinceMidnight")
        if not isinstance(end, (int, float)) or isinstance(end, bool) or end <= start:
            continue
        stretches.append((start, int(end), entry.get("Value")))
        start = int(end)
    return stretches


def _stretch_text(start, end, level, names) -> str:
    """One stretch of a day, named where the portal named its level."""
    span = f"{_clock(start)}-{_clock(end)}"
    level_name = names.get(level)
    if level_name:
        return f"{span} {level_name}"
    return span


def _window_text(period: str, letter) -> str:
    """One programmed window, with the letter the portal put on it."""
    if letter:
        return f"{period} ({letter})"
    return period


def _schedule_from_circuit_times(row: Reading):
    """The whole week from what the DEVICE reported, or None.

    None whenever anything is missing or does not line up - the JSON view is
    a complete answer in its own right, so degrading to it costs detail and
    nothing else.
    """
    days = row.circuit_times_day
    if not isinstance(days, list) or not days:
        return None
    labels = _day_labels(row.value)
    if labels is None:
        return None

    names = _level_names(row.possible_values)
    schedule = {}
    for day in days:
        if not isinstance(day, dict):
            continue
        label = labels.get(day.get("Day"))
        if label is None:
            continue
        entries = [
            _stretch_text(start, end, level, names)
            for start, end, level in _stretches(day.get("CircuitTimes"))
        ]
        if entries:
            schedule[label] = entries
    return schedule or None


def _schedule_from_json(raw):
    """The week as the value read delivers it: windows only, bare letters.

    Incomplete by construction - the base level is a GAP here, not an entry,
    so a day that is reduced from ten past ten until half one shows nothing
    for those three hours. What the letters mean is not readable from this
    side either. It is the fallback until the schedule fetch has run: for a
    minute or two after a start, or for as long as that fetch fails.
    """
    schedule = _parse_schedule(raw)
    if schedule is None:
        return None
    return {
        day: [_window_text(period, letter) for period, letter in periods]
        for day, periods in schedule.items()
    }


def _readable_schedule(row: Reading | None):
    """Every day with its stretches, from the best source the row carries."""
    if row is None:
        return None
    return _schedule_from_circuit_times(row) or _schedule_from_json(row.value)


def _schedule_summary(row):
    """The state: the whole week on one line, or None.

    "Programmed" was the entire state of these sensors, which says only that
    the parameter exists. Consecutive days that read the same are collapsed,
    so a week that is programmed alike throughout reads once instead of seven
    times.
    """
    schedule = _readable_schedule(row)
    if not schedule:
        return None

    # Lists, not tuples: a day that repeats the previous text extends the
    # group in place.
    groups: list[list[str]] = []
    for day, entries in schedule.items():
        text = ", ".join(entries)
        if groups and groups[-1][2] == text:
            groups[-1][1] = day
        else:
            groups.append([day, day, text])
    return "; ".join(
        f"{first} {text}" if first == last else f"{first}-{last} {text}"
        for first, last, text in groups
    )


def _whole_number_shown_whole(value: Any) -> Any:
    """12.0 as 12, 21.5 as it is.

    A counter the portal shows as 12 read "12,0" in Home Assistant, which
    prints a float with its decimal. Decided where every reading leaves for
    Home Assistant, so a row the web page and the API both fill - one writes
    12, the other 12.0 - cannot switch between the two spellings.
    """
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


# The same three sensors on every installation, unlike the parameters, so
# Home Assistant names them - and states two of them - in its own language.
_STATUS_TRANSLATIONS: dict[str, tuple[str, tuple[str, ...] | None]] = {
    DEVICE_STATUS_CONNECTION: ("connection_status", CONNECTION_STATES),
    DEVICE_STATUS_HAS_ERRORS: ("has_errors", HAS_ERRORS_STATES),
    DEVICE_STATUS_ERROR_MESSAGES: ("error_messages", None),
}


class WemPortalSensor(WemPortalEntity, RestoreSensor):
    """Representation of a WEM Portal Sensor."""

    def _validated_native_value(self, value, unit):
        """Return a Home Assistant-safe native value."""
        # Home Assistant's own rule, asked through the same properties it
        # reads: any unit, the empty one included, or a state or device
        # class. The unit alone missed a sensor whose empty unit earned it a
        # measurement class - a word there passed as text and Home Assistant
        # refused the state on every cycle. `unit` is the one about to be
        # stored, which only ever replaces the old one with a real unit.
        is_numeric_sensor = (
            unit not in (None, "")
            or self.native_unit_of_measurement is not None
            or self.state_class is not None
            or self.device_class not in (None, *NON_NUMERIC_DEVICE_CLASSES)
        )

        # A MISSING reading is expected, not invalid: an empty value, or a
        # counter's "--", is deliberately mapped to None so the sensor shows
        # as unknown instead of a fabricated 0.0. Logging this at
        # warning level (as an "invalid value") made a normal condition look
        # like a defect and drowned out real problems - so it is debug.
        # Genuinely un-coercible values are still warned about below.
        #
        # "unknown", not "unavailable": those are different states, and the
        # log used to name the wrong one. A None native value is an available
        # entity with no reading; unavailable comes only from `available`
        # below, i.e. a failed cycle or an unreachable device. Saying
        # "unavailable" here sent a reader looking for a fault in the wrong
        # half of the integration.
        if value is None:
            _LOGGER.debug('No value for "%s" this cycle -> unknown', self._label)
            return None

        if is_nothing_active(value):
            return self._idle_reading()

        if isinstance(value, str):
            value = value.strip()
            if value == "":
                _LOGGER.debug('Empty value for "%s" this cycle -> unknown', self._label)
                return None
            if value.startswith("{"):
                # The whole row, not just this value: the schedule fetch adds
                # the device's own view of the programme to the same row.
                summary = _schedule_summary(self._coordinator_row())
                # Home Assistant refuses a state longer than this, and a
                # refused state is no reading at all. Seven days that differ
                # from one another, three windows each, can get there. The
                # bare word is worse than the summary and better than
                # nothing - and the Schedule attribute keeps every window
                # either way.
                if summary and len(summary) <= MAX_LENGTH_STATE_STATE:
                    return summary
                return "Programmed"

        if is_numeric_sensor and not _is_a_finite_number(value):
            _report_unreadable_value(
                self._label,
                value,
                account_state(
                    self._config_entry.data.get(CONF_USERNAME)
                ).unreadable_values_reported,
            )
            return None

        return _whole_number_shown_whole(value)

    def _idle_reading(self):
        """0 for the portal's "--", like "Aus" - but nothing on a counter.

        Home Assistant reads a counter that drops to 0 as reset and books the
        next real reading as consumption from zero, a jump in the long-term
        statistics that does not go away. Asked of the state class this
        sensor ends up with, not of the unit the "--" came with: a scraped
        cell has none, an API answer may omit it, and the entity keeps the
        previous one.
        """
        # By value: a reading may state its class as the plain text Home
        # Assistant also accepts - the statistics rows do - and that text is
        # never the same object as the enum member.
        if self.state_class in (
            SensorStateClass.TOTAL_INCREASING,
            SensorStateClass.TOTAL,
        ):
            return None
        return 0

    def __init__(
        self, coordinator, config_entry: ConfigEntry, device_id, _unique_id, entity_data
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, config_entry, device_id, _unique_id, entity_data)

        value, unit = fix_value_and_unit(entity_data.value, entity_data.unit)

        self._attr_native_unit_of_measurement = unit
        # Set device_class/state_class BEFORE validating the native value:
        # _validated_native_value() uses them (in addition to unit) to
        # decide whether a numeric value is required, so they must already
        # be in place the first time it runs, not just on later updates.
        self._attr_device_class = entity_data.device_class
        self._attr_state_class = entity_data.state_class
        self._attr_last_reset = entity_data.last_reset
        self._name_by_translation()
        self._attr_native_value = self._validated_native_value(value, unit)

        _LOGGER.debug(
            'Init sensor: %s: "%s" [%s]',
            self._label,
            self._attr_native_value,
            self._attr_native_unit_of_measurement,
        )

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        # Home Assistant counts the opt-in per class that overrides a
        # lifecycle hook, so the base's does not cover the override below.
        super().async_entity_id_changed(old_entity_id)

    async def async_added_to_hass(self) -> None:
        """Restore what the last state knew - the unit first: the closing a
        statistics sensor may start from is checked against it."""
        await super().async_added_to_hass()
        await self._restore_the_unit()
        last_state = await self.async_get_last_state()
        last_reset_shown = None
        if last_state is not None:
            last_reset_shown = dt_util.parse_datetime(
                str(last_state.attributes.get(ATTR_LAST_RESET))
            )
        self._open_with_the_closing(last_reset_shown)

    async def _restore_the_unit(self) -> None:
        """Restore the unit of measurement from the last known state, if needed.

        On a fresh Home Assistant restart, the very first coordinator
        update might briefly report a value without a unit (e.g. "--" from
        the portal). Without this, that would flash the sensor's unit as
        blank/unknown for one cycle. RestoreSensor lets us fall back to
        whatever unit was last recorded, avoiding that.
        """
        if self._attr_native_unit_of_measurement not in (None, ""):
            return
        # From the row, not the value already decided: a "--" became 0
        # before the unit said it belongs to a counter.
        row = self._coordinator_row()
        raw = row.value if row is not None else self._attr_native_value
        last_sensor_data = await self.async_get_last_sensor_data()
        if last_sensor_data is None or not last_sensor_data.native_unit_of_measurement:
            return
        if _a_unit_guessed_onto_a_word(raw, row, last_sensor_data):
            return
        self._attr_native_unit_of_measurement = (
            last_sensor_data.native_unit_of_measurement
        )
        # Checked again: the value was checked without this unit.
        self._attr_native_value = self._validated_native_value(raw, None)
        _LOGGER.debug(
            "Restored unit %s for %s from previous session",
            self._attr_native_unit_of_measurement,
            self._label,
        )

    def _open_with_the_closing(self, last_reset_shown: datetime | None) -> None:
        """Start from the final value of a statistics day that ended before
        this sensor was added - after a restart they are added only after the
        first read, and what the day gained since its last state is lost
        otherwise.

        Only where Home Assistant was last shown that very cycle: a sensor
        added again after it showed the new day would step back a cycle, and
        a cycle change is counted from zero - the old day a second time.
        """
        row = self._coordinator_row()
        if row is None or row.closing is None:
            return
        if row.closing.last_reset != last_reset_shown:
            return
        self._attr_last_reset = row.closing.last_reset
        self._attr_native_value = self._value_of_the_closing(row.closing, row.unit)

    def _publish_the_closing(self, row: Reading) -> None:
        """Write the final value of the day that just ended, under its own
        cycle, before the new day's. Only while this sensor still shows that
        cycle - once the new day is out, the same state again would be a
        cycle change backwards."""
        closing = row.closing
        if closing is None or closing.last_reset != self._attr_last_reset:
            return
        self._attr_native_value = self._value_of_the_closing(closing, row.unit)
        self.async_write_ha_state()

    def _value_of_the_closing(self, closing: CycleEnd, unit: str | None) -> Any:
        """The closing as every reading leaves for Home Assistant: checked
        against the unit, and a whole number shown whole."""
        value, unit = fix_value_and_unit(closing.value, unit)
        return self._validated_native_value(value, unit)

    @property
    def device_info(self) -> DeviceInfo:
        """Get device information."""
        sw_version = None
        if (
            hasattr(self.coordinator.api, "api_version")
            and self.coordinator.api.api_version
        ):
            sw_version = self.coordinator.api.api_version
        info: DeviceInfo = build_device_info(
            self._config_entry.entry_id,
            self._device_id,
            sw_version=sw_version,
            model=device_model(self.coordinator.api, self._device_id),
            hub_device_id=self._config_entry.runtime_data.hub_device_id,
        )
        return info

    @property
    def available(self):
        """Return if entity is available.

        Overrides the base for the second rule below, and asks the base for
        the first: the tolerance of a single failed cycle lives there, and
        spelling it out again here is how it came to apply to every platform
        except this one - which is most of the entities on an installation.
        """
        if not self._cycle_is_worth_showing():
            return False
        # The diagnostic sensors stay available even for an unreachable
        # device: they are what explains WHY everything else went away.
        # Matched on the parameter id rather than as a substring of the
        # unique_id, which also carries the entry id and the device id.
        if self._parameter_id in DEVICE_STATUS_ROWS:
            return True
        return device_is_reachable(self.coordinator.data, self._device_id)

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""

        row = self._coordinator_row()
        if row is None:
            self._attr_native_value = None
            self._report_no_reading()
            self.async_write_ha_state()
            return

        value, unit = fix_value_and_unit(row.value, row.unit)
        # The unit before the value, as in __init__: a "--" is decided by the
        # state class the unit gives, and taken afterwards the first one of a
        # counter whose unit had not arrived yet read as 0 - a reset.
        # A cell that started as "--" was built as text; its first number
        # brings the empty unit, which kept_unit takes where none is known.
        self._attr_native_unit_of_measurement = kept_unit(
            unit, self._attr_native_unit_of_measurement
        )
        # Only while available: a state written unavailable carries no
        # value, and the closing it took the place of would be lost.
        if self.available:
            self._publish_the_closing(row)
            # A new day of a statistics group is a new cycle, whatever the
            # size of its value - see statistics._start_of_the_day.
            self._attr_last_reset = row.last_reset
        self._attr_native_value = self._validated_native_value(value, unit)

        _LOGGER.debug(
            'Update sensor: %s: "%s" [%s]',
            self._label,
            self._attr_native_value,
            self._attr_native_unit_of_measurement,
        )
        self.async_write_ha_state()

    @property
    def entity_category(self):
        """Return the entity category.

        Decided on the parameter id, like `available` above. The former
        substring match on the unique_id also carried the entry id and the
        device id, so any device whose portal name happened to contain one
        of these words would have turned every one of its sensors into a
        diagnostic entity.
        """
        if self._parameter_id in DEVICE_STATUS_ROWS:
            return EntityCategory.DIAGNOSTIC
        return None

    def _name_by_translation(self) -> None:
        """A status sensor takes name and states from the translations.

        Without the name set here: Home Assistant takes a set name over the
        translation, and the value read gives these rows an English one."""
        status = _STATUS_TRANSLATIONS.get(self._parameter_id)
        if status is None:
            return
        del self._attr_name
        self._attr_translation_key, states = status
        if states is not None:
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_options = list(states)

    @property
    def device_class(self):
        """Return the device class of the sensor."""
        if self._attr_device_class is not None:
            return self._attr_device_class
        return unit_to_device_class(self._attr_native_unit_of_measurement)

    @property
    def state_class(self):
        """Return the state class of the sensor."""
        if self._attr_state_class is not None:
            return self._attr_state_class
        return unit_to_state_class(self._attr_native_unit_of_measurement)

    @property
    def suggested_display_precision(self):
        """No decimals on hours, which the portal only counts whole.

        Suggesting nothing lets Home Assistant derive a precision from the
        device class, and for a duration in hours that comes out as two
        decimals.
        """
        if self._attr_native_unit_of_measurement == UnitOfTime.HOURS:
            return 0
        return None

    @property
    def extra_state_attributes(self):
        """Return the state attributes of this device."""
        attributes: dict[str, Any] = {}

        entity_data = self._coordinator_row()
        if entity_data is None:
            return attributes
        if entity_data.circuit_times_day is not None:
            attributes["CircuitTimesDay"] = entity_data.circuit_times_day
        if entity_data.possible_values is not None:
            attributes["PossibleValues"] = entity_data.possible_values
        # Every active fault, whatever the state had room for. The state
        # is capped by Home Assistant and says how many it dropped; this
        # is where the dropped ones are.
        if entity_data.errors is not None:
            attributes["Errors"] = entity_data.errors
        if isinstance(entity_data.value, str) and entity_data.value.startswith("{"):
            attributes["Raw_JSON"] = entity_data.value
            schedule = _readable_schedule(entity_data)
            if schedule:
                attributes["Schedule"] = schedule

        return attributes
