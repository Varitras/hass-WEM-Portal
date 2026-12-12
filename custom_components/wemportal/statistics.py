"""The statistics half of the portal client (Umbau P9, K8).

Everything about the energy statistics groups: the throttle, the
refresh-then-read request pair per group, the never-invent-a-zero rule and
the sensor rows they produce. Cut along the same seam as transport.py -
its state (last_statistics_fetch, data) lives on the ONE WemPortalApi
instance, so this is a move of code, not a change of object shape. The
pacing here is load-bearing: Weishaupt blocks by IP, and the golden file
freezes the exact traffic.
"""

import logging
import math
import threading
import time
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

import requests
from homeassistant.components.sensor import SensorStateClass
from homeassistant.util import dt as dt_util

from .exceptions import AuthError, ForbiddenError, WemPortalError
from .models import CycleEnd, HeavyFetchTurns, Reading
from .translations import translate
from .utils import (
    failure_is_new,
    failure_is_over,
    latest_statistics_entry,
    portal_list,
    short_device_id,
)

_LOGGER = logging.getLogger(__name__)

API_STATISTICS_READ_URL: Final = "https://www.wemportal.com/app/Statistics/Read"

API_STATISTICS_REFRESH_URL: Final = "https://www.wemportal.com/app/Statistics/Refresh"

# How long to wait before retrying when a statistics cycle failed for EVERY
# device. The rate-limit timestamp is deliberately set BEFORE the fetch (so a
# persistently failing portal can never be hammered), which would otherwise
# make a single failure cost a full refresh interval. Shortening the wait on
# failure keeps that protection while recovering sooner. A chosen interval
# shorter than this is the sooner one and is used instead.
STATISTICS_RETRY_INTERVAL_SECONDS: Final = 900  # 15 minutes

# Server-side status code returned by Statistics/Read for a statistics
# group that isn't valid for the queried module (ModuleType 7/Index 0).
# The refresh call lists such groups, but reading them is rejected with
# this code. It's an expected, harmless per-group condition - skipped
# quietly rather than logged as a warning on every startup.
WEM_INVALID_PARAMETER_STATUS: Final = 3001
# The portal's answer for an installation that is currently off the net.
# A state, not a fault: the heat pump is unreachable and the portal says
# so cleanly. Reported as a failure it filled a user's error log all day.
WEM_INSTALLATION_OFFLINE_STATUS: Final = 5001

# Below this share of the value shown, a day's value has fallen - the
# counter started again - rather than been corrected a little. Home
# Assistant's own rule for a meter that resets.
STATISTICS_RESET_RATIO: Final = 0.9
# How long a fall must still show before it is believed: the first read at
# least this long after it was seen must still find it. Wrong for one read
# and taken as a reset, it would book the whole day before it a second time;
# a real reset is still there half an hour later.
STATISTICS_RESET_CONFIRM_SECONDS: Final = 1800
# How many days past Home Assistant's today a statistics entry may be dated:
# the portal's day may already have begun where Home Assistant's has not.
STATISTICS_DAYS_AHEAD_ALLOWED: Final = 1


def _statistics_key(device_id: str) -> str:
    """The bookkeeping key for one device's statistics failures."""
    return f"statistics:{device_id}"


def _statistics_group_key(device_id: str, group_id: Any) -> str:
    """The bookkeeping key for one statistics group's failures."""
    return f"statistics:{device_id}:group:{group_id}"


def statistics_row_key(device_id: str, group_id: Any) -> str:
    """Where one statistics group of a device lives in its data."""
    return f"{device_id}-Energy_{group_id}"


# What a group name ends in when it does not say energy yet - in German too,
# where "energy" never appeared and every name got the English word added.
_ENERGY_WORD: Final = {"en": "Energy", "de": "Energie"}


def is_statistics_row(device_id: str, key: str) -> bool:
    """Whether a row is one this fetch owns - see the device-level ageing,
    which must leave it to the statistics read that keeps it."""
    return key.startswith(statistics_row_key(device_id, ""))


def _start_of_the_day(entry: dict[str, Any]) -> datetime | None:
    """Midnight of the day a statistics entry reports, in Home Assistant's
    time zone - the portal dates its days without one.

    Each entry is one day's energy, not a meter reading. Home Assistant would
    read a `total_increasing` sensor as a meter and start a new cycle only on
    a drop below 90 % - and the portal does not drop at midnight: it ships
    the new day as null until it has a value, so two similar days in a row
    booked only their difference. The day starts a cycle; a reset within it
    starts another - see next_cycle."""
    try:
        day = datetime.fromisoformat(str(entry.get("Date")))
    except ValueError:
        return None
    return day.replace(tzinfo=dt_util.get_default_time_zone())


def _portal_day(entry: dict[str, Any]) -> date | None:
    """The calendar day a statistics entry reports. A cycle is known by this
    date, not by its midnight: the same day under another time zone is
    another instant, and taken for a new day its whole value counts again."""
    start = _start_of_the_day(entry)
    return None if start is None else start.date()


def _numeric(value: Any) -> float | None:
    """A day's energy as a number, or None where it is none - the portal's
    "--" included, which as 0 would be a reset, and a negative one, which no
    day's energy is."""
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        number = float(value)
    except ValueError:
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return number


def _aware(text: Any) -> datetime:
    """A saved time, refused without its zone: one without cannot be compared
    with the times it is checked against."""
    moment = datetime.fromisoformat(text)
    if moment.tzinfo is None:
        raise ValueError(f"no time zone in {text!r}")
    return moment


@dataclass(frozen=True, slots=True)
class DayCycle:
    """What one statistics group has published for its portal day: the cycle
    Home Assistant counts it in, a fall not believed yet, and the day before's
    final value until a new day replaces it."""

    day: date
    # The last_reset published: midnight, or the time a reset was first seen.
    started: datetime
    # The value published. Within a cycle it never falls - a smaller one is
    # held, because Home Assistant books every fall as negative energy.
    value: float
    # When a value below the reset ratio was first seen, until it is believed.
    fell_at: datetime | None = None
    # Kept for the whole day, not for the one read that found it: a sensor
    # unavailable at that read still has to publish it once it is back.
    closing: CycleEnd | None = None

    def as_saved(self) -> dict[str, Any]:
        """The cycle in the form the store keeps."""
        closing = None
        if self.closing is not None:
            closing = {
                "value": self.closing.value,
                "last_reset": self.closing.last_reset.isoformat(),
            }
        return {
            "day": self.day.isoformat(),
            "started": self.started.isoformat(),
            "value": self.value,
            "fell_at": None if self.fell_at is None else self.fell_at.isoformat(),
            "closing": closing,
        }

    @classmethod
    def from_saved(cls, saved: Any) -> DayCycle | None:
        """A cycle the store kept, or None where it cannot be read back."""
        if not isinstance(saved, dict):
            return None
        try:
            fell_at = saved.get("fell_at")
            closing = saved.get("closing")
            return cls(
                day=date.fromisoformat(saved["day"]),
                started=_aware(saved["started"]),
                value=float(saved["value"]),
                fell_at=None if fell_at is None else _aware(fell_at),
                closing=None
                if closing is None
                else CycleEnd(float(closing["value"]), _aware(closing["last_reset"])),
            )
        except KeyError, TypeError, ValueError:
            return None


def _same_day(cycle: DayCycle, value: float, now: datetime) -> DayCycle:
    """The next read of the same portal day."""
    if value >= cycle.value:
        return replace(cycle, value=value, fell_at=None)
    if value >= STATISTICS_RESET_RATIO * cycle.value:
        return replace(cycle, fell_at=None)
    if cycle.fell_at is None:
        return replace(cycle, fell_at=now)
    waited = now - cycle.fell_at
    if waited < timedelta(seconds=STATISTICS_RESET_CONFIRM_SECONDS):
        return cycle
    return replace(cycle, started=cycle.fell_at, value=value, fell_at=None)


def next_cycle(
    cycle: DayCycle | None,
    day: date,
    value: float,
    finals: dict[date, float],
    now: datetime,
) -> DayCycle:
    """Where a read of `value` for the portal `day` leaves the cycle.

    `finals` is every day of the same answer with its value. A read that
    ends the day keeps that day's final value as the closing - but not a
    final below what was shown: that is a reset nobody saw, and published
    under the old cycle it would be negative energy.
    """
    if cycle is None:
        return DayCycle(day=day, started=_midnight(day), value=value)
    if day < cycle.day:
        return cycle
    if day == cycle.day:
        return _same_day(cycle, value, now)
    final = finals.get(cycle.day)
    closing = None
    if final is not None and final > cycle.value:
        closing = CycleEnd(final, cycle.started)
    return DayCycle(day=day, started=_midnight(day), value=value, closing=closing)


def _midnight(day: date) -> datetime:
    """The start of a portal day in Home Assistant's time zone."""
    return datetime.combine(
        day, datetime.min.time(), tzinfo=dt_util.get_default_time_zone()
    )


def _finals(values: list[Any]) -> dict[date, float]:
    """Each day of a statistics answer with its value, where it has both."""
    finals = {}
    for entry in values:
        if not isinstance(entry, dict):
            continue
        day = _portal_day(entry)
        value = _numeric(entry.get("Value"))
        if day is not None and value is not None:
            finals[day] = value
    return finals


def _plausible(values: list[Any]) -> list[Any]:
    """The entries of an answer without the ones dated after tomorrow. The
    portal's clock may run a little ahead of Home Assistant's; a day further
    out is a fault, and taken as the newest it would hold every real day
    after it back as an older one - in the store too."""
    latest = dt_util.now().date() + timedelta(days=STATISTICS_DAYS_AHEAD_ALLOWED)
    return [
        entry
        for entry in values
        if not isinstance(entry, dict)
        or (day := _portal_day(entry)) is None
        or day <= latest
    ]


def _state_class_for(day_started: datetime | None) -> str:
    """`total` where the day is known; without it there is no cycle to name,
    and a meter is the reading of last resort. The plain value, as a Reading
    carries its state class - the sensor compares it by value."""
    if day_started is None:
        return SensorStateClass.TOTAL_INCREASING.value
    return SensorStateClass.TOTAL.value


class WemPortalStatistics:
    """The energy statistics path - throttle, traffic and rows.

    What this half needs from the object it is mixed into, declared for the
    same reason as in transport.py: a mixin's dependencies on its host are
    otherwise invisible, and these are the seam the rebuild cut along.
    """

    if TYPE_CHECKING:
        data: dict[str, dict[str, Any]]
        # Optional: None until discovery populates it, which the device
        # filter below treats as "no devices to ask yet".
        modules: dict[str, Any] | None
        language: str
        # Seconds between two reads, from the options.
        statistics_interval: int
        # Optional, because "never fetched in this session" is a state the
        # gate below reads explicitly. Declared as a plain float, the one
        # thing this declaration exists to make visible was wrong.
        last_statistics_fetch: float | None
        # Which failures have already been announced, so a portal that
        # keeps timing out is said once rather than once per cycle.
        _reported_failures: dict[str, str]
        heavy_fetch_turns: HeavyFetchTurns
        # Each group's cycle by row key, and the lock that keeps the store's
        # snapshot from catching one half-written: a read that ran out of
        # time goes on in its worker while the next cycle saves.
        _statistics_cycles: dict[str, DayCycle]
        _statistics_lock: threading.Lock

        # The host's transport half; the full signature so the three mixins
        # agree on it when merged into the one WemPortalApi.
        def make_api_call(
            self,
            url: str,
            headers: Any = None,
            data: Any = None,
            do_retry: bool = True,
            delay: int = 5,
            retry_transport: bool = False,
        ) -> requests.Response: ...

    def _note_group_failure(
        self, device_id: str, group_id: Any, exc: Exception
    ) -> None:
        """Same damping as the device level, one loop further in.

        The whole-device retry is fifteen minutes, so an undamped group
        warning repeated four times an hour per dead group - the flood the
        1.13.2 change quieted above this loop, still coming from beneath it.
        """
        key = _statistics_group_key(device_id, group_id)
        if failure_is_new(self._reported_failures, key, str(exc)):
            _LOGGER.info("Statistics group %s cannot be read: %s", group_id, exc)
        else:
            _LOGGER.debug("Statistics group %s still cannot be read: %s", group_id, exc)

    def _note_statistics_failure(self, device_id: str, exc: Exception) -> None:
        """Say a statistics failure at the volume it deserves.

        Two things are not worth a warning. An installation the portal
        reports as offline is a state, handled here the same way status 3001
        is a few lines up. And a failure that is still the same one as last
        cycle has already been said - repeating it is what turns a slow
        afternoon into a full error log.
        """
        if str(getattr(exc, "server_status", None)) == str(
            WEM_INSTALLATION_OFFLINE_STATUS
        ):
            _LOGGER.debug(
                "Device %s is offline right now, so it has no statistics to read "
                "(status %s).",
                short_device_id(device_id),
                WEM_INSTALLATION_OFFLINE_STATUS,
            )
            return
        key = _statistics_key(device_id)
        if failure_is_new(self._reported_failures, key, str(exc)):
            _LOGGER.info(
                "Statistics for device %s cannot be read: %s",
                short_device_id(device_id),
                exc,
            )
        else:
            _LOGGER.debug(
                "Statistics for device %s still cannot be read: %s",
                short_device_id(device_id),
                exc,
            )

    def _statistics_devices(self, enabled_devices=None) -> list[str]:
        """The devices this cycle should ask the portal about."""
        # `is not None`, NOT truthiness: an EMPTY list means "every device is
        # disabled", and treating that as "no filter given" polled all of them -
        # the exact opposite of what the caller asked for.
        target_devices = (
            enabled_devices if enabled_devices is not None else list(self.data.keys())
        )
        # Same str-normalization as in get_data(): self.data is keyed
        # by str, callers may pass ints. Scraper-only devices (e.g. the "0000"
        # placeholder) have no API statistics; they are skipped so
        # int("0000")=0 isn't sent to the portal.
        # A device the status read found offline is not asked either: the
        # portal answers it with 5001, which counted as a failed cycle and
        # brought the read back every fifteen minutes instead of once per
        # interval.
        return [
            str(device_id)
            for device_id in target_devices
            if self._statistics_reads(str(device_id))
        ]

    def _statistics_reads(self, device_id: str) -> bool:
        """Whether the statistics fetch asks the portal about this device -
        and so whether anything keeps its statistics rows current."""
        return (
            device_id in self.data
            and device_id in (self.modules or {})
            and self.data[device_id].get("ConnectionStatus") in (None, 0)
        )

    def _statistics_group_name(self, group: dict[str, Any]) -> str:
        """The display name for one statistics group: the portal's own
        description where it has one, its number where it is blank."""
        group_id = group.get("GroupType")
        group_name = group.get("Description")
        energy = _ENERGY_WORD.get(self.language, _ENERGY_WORD["en"])
        # Numbered, not named: what each number means differs between
        # installations, and the fixed names once given here were a guess.
        if not group_name or group_name.strip() == "":
            return f"{energy} {group_id}"
        translated_group = translate(self.language, group_name)
        if energy.lower() in translated_group.lower():
            return translated_group
        return f"{translated_group} {energy}"

    def _store_statistics_group(
        self, device_id, group_id, group_name, stats_resp
    ) -> None:
        """Turn one group's read response into its energy sensor.

        Returns without writing wherever the group loop used to `continue`:
        either way there is nothing left to do for this group.
        """
        values = _plausible(stats_resp.get("Values", []))
        if not values:
            return

        # Pick by the Date the entry carries, not by list
        # position - see utils.latest_statistics_entry.
        latest_stat = latest_statistics_entry(values)
        if latest_stat is None:
            return
        day = _portal_day(latest_stat)
        _LOGGER.debug(
            "Statistics group %s: using entry dated %s of %d",
            group_id,
            latest_stat.get("Date", "?"),
            len(values),
        )
        key = statistics_row_key(device_id, group_id)
        unit = stats_resp.get("Unit", "kWh")
        if day is None:
            self._store_meter_reading(
                device_id, group_id, group_name, latest_stat, unit
            )
            return

        with self._statistics_lock:
            cycle = self._statistics_cycles.get(key)
            value = _numeric(latest_stat.get("Value"))
            if value is not None:
                # UTC: the half hour a fall must last is measured across a
                # clock change, where local times of one zone subtract as
                # wall-clock readings.
                cycle = next_cycle(cycle, day, value, _finals(values), dt_util.utcnow())
                self._statistics_cycles[key] = cycle
        if cycle is None:
            # No value yet, ever: skipped rather than invented as 0.0, which
            # the Energy Dashboard reads as a meter reset.
            _LOGGER.debug(
                "Statistics group %s has no value yet; skipping instead of reporting 0.",
                group_id,
            )
            return
        self.data[device_id][key] = Reading(
            friendly_name=group_name,
            parameter_id=f"Energy_{group_id}",
            unit=unit,
            value=cycle.value,
            platform="sensor",
            device_class="energy",
            state_class=_state_class_for(cycle.started),
            last_reset=cycle.started,
            closing=cycle.closing,
        )

    def _store_meter_reading(
        self, device_id, group_id, group_name, latest_stat, unit
    ) -> None:
        """A group whose entry carries no day: published as a meter, the
        reading of last resort, with the last value kept over a missing one."""
        current_value = latest_stat.get("Value")
        if current_value is None:
            old_sensor = self.data.get(device_id, {}).get(
                statistics_row_key(device_id, group_id)
            )
            if not isinstance(old_sensor, Reading) or old_sensor.value is None:
                return
            current_value = old_sensor.value
        # No data_type/module fields on purpose: the -1 placeholders they
        # used to carry existed only to fill the dict shape, and nothing
        # reads a module address off a statistics sensor.
        self.data[device_id][statistics_row_key(device_id, group_id)] = Reading(
            friendly_name=group_name,
            parameter_id=f"Energy_{group_id}",
            unit=unit,
            value=current_value,
            platform="sensor",
            device_class="energy",
            state_class=_state_class_for(None),
        )

    def statistics_cycles_snapshot(self) -> dict[str, Any]:
        """The cycles in the form the store keeps - saved before the readings
        they produced are published, so a restart never finds them older than
        what Home Assistant was shown."""
        with self._statistics_lock:
            return {
                key: cycle.as_saved() for key, cycle in self._statistics_cycles.items()
            }

    def restore_statistics_cycles(self, saved: Any) -> None:
        """Take the cycles back from the store, leaving out what cannot be
        read. Without them the first read after a restart starts its day at
        midnight again, and a cycle that began with a reset is counted twice."""
        if not isinstance(saved, dict):
            return
        with self._statistics_lock:
            for key, kept in saved.items():
                cycle = DayCycle.from_saved(kept)
                if cycle is not None:
                    self._statistics_cycles[str(key)] = cycle

    def _fetch_device_statistics(self, device_id: str) -> None:
        """Read every statistics group the portal lists for one device.

        Lets the refresh call's exception through: a device whose refresh
        failed is a failed device for the retry bookkeeping in get_statistics.
        A single rejected GROUP is a different matter and handled here - the
        portal routinely lists groups it then refuses to read.

        But "a single group" quietly became "all of them": every group error
        was swallowed here, so a device whose every group failed still
        returned normally and counted as a success in get_statistics. The
        shorter retry then never engaged and the readings waited the full
        refresh interval - the one case where waiting is most clearly wrong.
        Raises when nothing came back AND something actually failed.

        Status 3001 is not a failure. It means the group does not apply to
        this module, so there is nothing to fetch sooner; a device whose
        groups are all 3001 has no statistics at all and retrying earlier
        would only cost requests.
        """
        refresh_resp = self.make_api_call(
            API_STATISTICS_REFRESH_URL, data={"DeviceID": int(device_id)}, do_retry=True
        ).json()

        group_types = portal_list(refresh_resp, "GroupTypeDescriptions")
        headers = {"X-Api-Version": "2.0.0.0"}
        read = 0
        failed = 0

        for group in group_types:
            group_id = group.get("GroupType")
            group_name = self._statistics_group_name(group)

            read_payload = {
                "DeviceID": int(device_id),
                "ModuleType": 7,
                "ModuleIndex": 0,
                "GroupType": group_id,
                "Type": 1,
            }

            try:
                time.sleep(2)  # Avoid hammering the API
                stats_resp = self.make_api_call(
                    API_STATISTICS_READ_URL,
                    headers=headers,
                    data=read_payload,
                    do_retry=True,
                ).json()

                if failure_is_over(
                    self._reported_failures, _statistics_group_key(device_id, group_id)
                ):
                    _LOGGER.info("Statistics group %s is being read again.", group_id)
                self._store_statistics_group(
                    device_id, group_id, group_name, stats_resp
                )
                read += 1

            # skipcq: PYL-W0706 - shields the catch-all, not redundant
            except ForbiddenError:
                # The portal is refusing this IP, which is not a fact about
                # this group. Every remaining group would take the same
                # answer - make_api_call's cooldown check now returns it
                # without a request, so the cost is not traffic but a warning
                # per group about one refusal, and a final message blaming
                # the groups rather than the block. Let it out instead: the
                # coordinator has a handler for exactly this.
                raise
            # skipcq: PYL-W0706 - shields the catch-all, not redundant
            except AuthError:
                # Same shape as the refusal above, and the same answer. The
                # session can expire mid-cycle, and transport then logs in
                # again from inside whatever request noticed - so a rejected
                # login surfaces HERE, in the middle of a partial read,
                # rather than at the top of the cycle. Kept, it costs twice:
                # the coordinator's consecutive-failure count is reset
                # instead of raised, so the reauth dialog stays one cycle
                # further away, and every request after this one goes out on
                # the dead session and spends another refused login finding
                # that out.
                raise
            except Exception as exc:  # noqa: BLE001
                # Status 3001 = this statistics group isn't valid for
                # the queried module. The refresh call lists such
                # groups but reading them is rejected; that's expected
                # and harmless, so skip it quietly instead of warning
                # on every startup. Any other error is still surfaced.
                # Compared as str so an int or str server_status both match.
                server_status = getattr(exc, "server_status", None)
                if str(server_status) == str(WEM_INVALID_PARAMETER_STATUS):
                    _LOGGER.debug(
                        "Skipping statistics group %s: not valid for this module (status %s).",
                        group_id,
                        WEM_INVALID_PARAMETER_STATUS,
                    )
                else:
                    failed += 1
                    self._note_group_failure(device_id, group_id, exc)

        if failed and not read:
            raise WemPortalError(
                f"Every statistics group of device {short_device_id(device_id)} "
                "failed to read "
                f"({failed} of {len(group_types)})."
            )

    def get_statistics(self, enabled_devices=None):
        """Fetch historical statistics from the API, at most once per interval.

        The timestamp is set BEFORE fetching, on purpose: it records the last
        ATTEMPT, so a portal that keeps failing (or is rate-limiting us) is
        never asked more than once per interval. The downside is that a single
        failure would otherwise cost a full interval of statistics, so a cycle
        that failed for every device shortens the wait to
        STATISTICS_RETRY_INTERVAL_SECONDS, or to the interval if that is
        shorter (see the end of this method).

        Monotonic, not wall clock: the stamp lives on the api instance, which
        dies with the process, and a wall clock corrected forward - NTP
        right after a boot - would read every stamp as an hour old and
        release the guard for free.
        """
        now = time.monotonic()
        if (
            self.last_statistics_fetch is not None
            and (now - self.last_statistics_fetch) < self.statistics_interval
        ):
            return
        # Before the stamp: a turn given to another heavy fetch leaves the
        # statistics due for the next cycle.
        if not self.heavy_fetch_turns.claim("statistics"):
            return

        self.last_statistics_fetch = now
        _LOGGER.debug("Fetching statistics data")

        # Track per-device outcomes so a completely failed cycle can retry
        # sooner. Only the outer (per-device) call counts: individual
        # statistics groups are routinely rejected (status 3001) for modules
        # they don't apply to, which is expected and not a failure.
        attempted = 0
        succeeded = 0

        try:
            for device_id in self._statistics_devices(enabled_devices):
                attempted += 1
                try:
                    self._fetch_device_statistics(device_id)
                    succeeded += 1
                    if failure_is_over(
                        self._reported_failures, _statistics_key(device_id)
                    ):
                        _LOGGER.info(
                            "Statistics for device %s are being read again.",
                            short_device_id(device_id),
                        )
                # skipcq: PYL-W0706 - shields the catch-all, not redundant
                except AuthError:
                    # An account is one login, so a refused one says nothing
                    # about this device - and every device after it would spend
                    # another login attempt finding that out.
                    raise
                # skipcq: PYL-W0706 - shields the catch-all, not redundant
                except ForbiddenError:
                    # Same shape, and the shield the group loop above is missing
                    # its other half of: it lets a refusal out "because the
                    # coordinator has a handler for exactly this", and the
                    # catch-all below caught it again one frame further up. The
                    # block was then logged as this device's statistics problem,
                    # every remaining device was walked into it, and the
                    # coordinator never learned the network is refused.
                    raise
                except Exception as exc:  # noqa: BLE001
                    # Broad: one device's statistics failing must not stop
                    # the others. `succeeded` stays unincremented, which is
                    # what the retry back-dating below reads.
                    self._note_statistics_failure(device_id, exc)
        finally:
            # Every attempted device failed: back-date the timestamp so the
            # next cycle retries after the shorter retry interval rather than
            # waiting a full refresh interval. In a `finally` so a failure that
            # leaves this method - a re-raised AuthError/ForbiddenError, or the
            # BaseException PollDeadlineExceeded - shortens the retry on the way
            # out too, instead of leaving the full-interval stamp: a 403 arms a
            # 15-minute cooldown, and the old placement kept statistics locked
            # ~45 minutes past its end. The guard itself stays intact - a portal
            # that keeps failing is asked no more often than once per retry
            # interval, or once per interval where that is shorter.
            if attempted and not succeeded:
                self.last_statistics_fetch = now - max(
                    0,
                    self.statistics_interval - STATISTICS_RETRY_INTERVAL_SECONDS,
                )
                _LOGGER.debug(
                    "Statistics failed for all %d device(s); retrying in ~%d min "
                    "instead of %d min.",
                    attempted,
                    min(STATISTICS_RETRY_INTERVAL_SECONDS, self.statistics_interval)
                    // 60,
                    self.statistics_interval // 60,
                )
