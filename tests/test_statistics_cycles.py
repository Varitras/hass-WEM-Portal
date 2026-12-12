"""A day's energy that falls mid-day, and the day's last value at midnight.

Each statistics group is published as `total` with `last_reset` at the start
of the cycle. Home Assistant books every fall of such a value as negative
energy, unless `last_reset` moves with it - then it counts the whole new
value from zero. Two things went wrong with that:

- The portal's day counter sometimes falls to 0 in the middle of the day
  (the heating system restarted). `last_reset` stayed at midnight, so the
  fall was booked as negative energy.
- At the day change only the new day was published. What the old day gained
  after the last read before the change never reached Home Assistant.

A fall is believed only once a later read, half an hour on, still shows it:
a value that is wrong for one read would otherwise count the day twice. A
smaller value within the day is held, so nothing is booked as negative.
"""

import threading
from zoneinfo import ZoneInfo

import pytest
from homeassistant.util import dt as dt_util

from custom_components.wemportal.models import CycleEnd
from custom_components.wemportal.wemportalapi import WemPortalApi
from tests.test_idle_dash import USER, _sensor
from tests.test_mapper import DEVICE
from tests.test_statistics_days import _start_of

KEY = f"{DEVICE}-Energy_2"
DAY = "2026-10-06T00:00:00"
NEXT_DAY = "2026-10-07T00:00:00"


def _api() -> WemPortalApi:
    api = WemPortalApi(USER, "secret")
    api.data = {DEVICE: {}}
    return api


def _read(api, *days):
    """One statistics read answering `days`: (date, value) pairs."""
    api._store_statistics_group(
        DEVICE,
        2,
        "Hot Water Energy Yield",
        {"Unit": "kWh", "Values": [{"Date": d, "Value": v} for d, v in days]},
    )
    return api.data[DEVICE][KEY]


def _published(api):
    """The sensor for the row, with every state it writes recorded."""
    sensor = _sensor(api.data[DEVICE], KEY)
    sensor.written = []
    sensor.async_write_ha_state = lambda: sensor.written.append(
        (sensor.native_value, sensor.last_reset)
    )
    return sensor


def test_a_counter_reset_in_the_middle_of_the_day_starts_a_new_cycle(freezer):
    api = _api()
    freezer.move_to("2026-10-06T10:00:00+00:00")
    _read(api, (DAY, 86.8))
    freezer.move_to("2026-10-06T10:10:00+00:00")
    fell = dt_util.now()
    row = _read(api, (DAY, 0.0))
    assert (row.value, row.last_reset) == (86.8, _start_of(DAY)), (
        "a fall seen once is not believed yet"
    )

    freezer.move_to("2026-10-06T10:45:00+00:00")
    row = _read(api, (DAY, 0.4))

    assert row.value == 0.4
    assert row.last_reset == fell, (
        "last_reset stayed at midnight, so Home Assistant booked the fall as "
        "negative energy"
    )


def test_a_value_wrong_for_one_read_does_not_start_a_cycle(freezer):
    api = _api()
    freezer.move_to("2026-10-06T10:00:00+00:00")
    _read(api, (DAY, 86.8))
    freezer.move_to("2026-10-06T10:10:00+00:00")
    _read(api, (DAY, 0.0))
    freezer.move_to("2026-10-06T10:45:00+00:00")

    row = _read(api, (DAY, 87.0))

    assert (row.value, row.last_reset) == (87.0, _start_of(DAY))


def test_a_fall_is_believed_only_half_an_hour_after_it_was_seen(freezer):
    """With a one-minute interval, two reads of a wrong value are two minutes:
    counted as a reset, the day before it would be booked a second time."""
    api = _api()
    freezer.move_to("2026-10-06T10:00:00+00:00")
    _read(api, (DAY, 86.8))
    freezer.move_to("2026-10-06T10:10:00+00:00")
    _read(api, (DAY, 0.0))
    freezer.move_to("2026-10-06T10:39:00+00:00")
    row = _read(api, (DAY, 0.1))
    assert (row.value, row.last_reset) == (86.8, _start_of(DAY))

    freezer.move_to("2026-10-06T10:41:00+00:00")
    row = _read(api, (DAY, 0.2))
    assert row.value == 0.2
    assert row.last_reset > _start_of(DAY)


def test_a_smaller_value_within_the_day_is_held_not_booked_negative(freezer):
    api = _api()
    freezer.move_to("2026-10-06T10:00:00+00:00")
    _read(api, (DAY, 86.8))
    freezer.move_to("2026-10-06T11:00:00+00:00")

    row = _read(api, (DAY, 86.6))
    assert (row.value, row.last_reset) == (86.8, _start_of(DAY))

    freezer.move_to("2026-10-06T12:00:00+00:00")
    row = _read(api, (DAY, 87.1))
    assert row.value == 87.1


def test_a_small_day_that_falls_below_the_ratio_is_still_a_fall(freezer):
    """Early in the day the values are small, and so is the step to zero."""
    api = _api()
    freezer.move_to("2026-10-06T01:00:00+00:00")
    _read(api, (DAY, 0.3))
    freezer.move_to("2026-10-06T01:10:00+00:00")
    row = _read(api, (DAY, 0.0))
    assert row.value == 0.3


def test_the_day_change_publishes_the_old_days_final_value_first(freezer):
    api = _api()
    freezer.move_to("2026-10-06T21:00:00+00:00")
    _read(api, (DAY, 86.6))
    sensor = _published(api)

    freezer.move_to("2026-10-06T23:30:00+00:00")
    _read(api, (DAY, 86.8), (NEXT_DAY, 0.3))
    sensor._handle_coordinator_update()

    assert sensor.written == [
        (86.8, _start_of(DAY)),
        (0.3, _start_of(NEXT_DAY)),
    ], "the 0.2 kWh the old day gained after the last read were never published"


def test_the_old_days_final_value_is_published_once(freezer):
    api = _api()
    freezer.move_to("2026-10-06T21:00:00+00:00")
    _read(api, (DAY, 86.6))
    sensor = _published(api)
    _read(api, (DAY, 86.8), (NEXT_DAY, 0.3))
    sensor._handle_coordinator_update()
    sensor.written.clear()

    sensor._handle_coordinator_update()

    assert sensor.written == [(0.3, _start_of(NEXT_DAY))], (
        "the old day written again after the new one is a new cycle to Home "
        "Assistant, which counts the whole old day a second time"
    )


def test_a_final_value_below_the_last_published_one_is_not_published(freezer):
    """Lower than what was shown means a reset in between: published under the
    old cycle it would be booked as negative energy."""
    api = _api()
    freezer.move_to("2026-10-06T21:00:00+00:00")
    _read(api, (DAY, 86.6))

    row = _read(api, (DAY, 2.0), (NEXT_DAY, 0.3))

    assert row.closing is None
    assert (row.value, row.last_reset) == (0.3, _start_of(NEXT_DAY))


def test_a_fall_still_unconfirmed_at_the_day_change_is_dropped(freezer):
    api = _api()
    freezer.move_to("2026-10-06T21:00:00+00:00")
    _read(api, (DAY, 86.6))
    freezer.move_to("2026-10-06T21:10:00+00:00")
    _read(api, (DAY, 0.0))
    freezer.move_to("2026-10-07T00:30:00+00:00")
    _read(api, (DAY, 0.0), (NEXT_DAY, 0.3))
    freezer.move_to("2026-10-07T01:30:00+00:00")

    row = _read(api, (NEXT_DAY, 0.1))

    assert (row.value, row.last_reset) == (0.3, _start_of(NEXT_DAY)), (
        "the old day's pending fall must not confirm itself on the new day"
    )


def test_a_portal_stepping_back_a_day_keeps_the_cycle(freezer):
    api = _api()
    freezer.move_to("2026-10-07T01:00:00+00:00")
    _read(api, (DAY, 86.8), (NEXT_DAY, 0.3))

    row = _read(api, (DAY, 86.8))

    assert (row.value, row.last_reset) == (0.3, _start_of(NEXT_DAY))
    assert row.closing is None


def test_a_read_without_a_value_keeps_the_cycle_and_its_pending_fall(freezer):
    api = _api()
    freezer.move_to("2026-10-06T10:00:00+00:00")
    _read(api, (DAY, 86.8))
    freezer.move_to("2026-10-06T10:10:00+00:00")
    _read(api, (DAY, 0.0))
    freezer.move_to("2026-10-06T10:30:00+00:00")
    row = _read(api, (DAY, None))
    assert (row.value, row.last_reset) == (86.8, _start_of(DAY))

    freezer.move_to("2026-10-06T10:45:00+00:00")
    row = _read(api, (DAY, 0.4))
    assert row.value == 0.4


def test_an_aged_row_comes_back_with_its_cycle(freezer):
    """The device pass empties a row it no longer trusts; the next read must
    continue the cycle, not start one at midnight again."""
    api = _api()
    freezer.move_to("2026-10-06T10:00:00+00:00")
    _read(api, (DAY, 86.8))
    freezer.move_to("2026-10-06T10:10:00+00:00")
    _read(api, (DAY, 0.0))
    freezer.move_to("2026-10-06T10:45:00+00:00")
    fell_cycle = _read(api, (DAY, 0.4)).last_reset
    api.data[DEVICE][KEY].value = None

    freezer.move_to("2026-10-06T11:45:00+00:00")
    row = _read(api, (DAY, 1.0))

    assert (row.value, row.last_reset) == (1.0, fell_cycle)


def test_the_cycle_survives_a_restart(freezer):
    """Back at midnight after a restart, the reset cycle's value would be
    counted a second time: a new last_reset is a new cycle."""
    api = _api()
    freezer.move_to("2026-10-06T10:00:00+00:00")
    _read(api, (DAY, 86.8))
    freezer.move_to("2026-10-06T10:10:00+00:00")
    _read(api, (DAY, 0.0))
    freezer.move_to("2026-10-06T10:45:00+00:00")
    fell_cycle = _read(api, (DAY, 0.4)).last_reset
    saved = api.statistics_cycles_snapshot()

    restarted = _api()
    restarted.restore_statistics_cycles(saved)
    freezer.move_to("2026-10-06T12:00:00+00:00")
    row = _read(restarted, (DAY, 1.2))

    assert (row.value, row.last_reset) == (1.2, fell_cycle)


def test_a_pending_fall_survives_a_restart(freezer):
    api = _api()
    freezer.move_to("2026-10-06T10:00:00+00:00")
    _read(api, (DAY, 86.8))
    freezer.move_to("2026-10-06T10:10:00+00:00")
    fell = dt_util.now()
    _read(api, (DAY, 0.0))
    saved = api.statistics_cycles_snapshot()

    restarted = _api()
    restarted.restore_statistics_cycles(saved)
    freezer.move_to("2026-10-06T10:45:00+00:00")
    row = _read(restarted, (DAY, 0.4))

    assert (row.value, row.last_reset) == (0.4, fell)


@pytest.mark.parametrize(
    "saved",
    [
        None,
        [],
        {KEY: "86.8"},
        {KEY: {"day": "yesterday", "started": DAY, "value": 1.0}},
        {KEY: {"day": DAY, "started": DAY}},
        # Written without a zone, a saved time cannot be compared with one
        # that has it: the next read would raise, every cycle after it.
        {KEY: {"day": "2026-10-06", "started": "2026-10-06T00:00:00", "value": 1.0}},
    ],
)
def test_an_unreadable_saved_cycle_is_left_out(saved, freezer):
    api = _api()
    api.restore_statistics_cycles(saved)
    assert api.statistics_cycles_snapshot() == {}

    freezer.move_to("2026-10-06T10:00:00+00:00")
    row = _read(api, (DAY, 86.8))
    assert (row.value, row.last_reset) == (86.8, _start_of(DAY))


def test_a_restart_across_the_day_change_starts_with_the_final_value(freezer):
    """The statistics sensors are added after the first read of a restart, so
    the final value has to be their first state."""
    api = _api()
    freezer.move_to("2026-10-06T21:00:00+00:00")
    _read(api, (DAY, 86.6))
    saved = api.statistics_cycles_snapshot()

    restarted = _api()
    restarted.restore_statistics_cycles(saved)
    freezer.move_to("2026-10-07T01:00:00+00:00")
    _read(restarted, (DAY, 86.8), (NEXT_DAY, 0.3))
    sensor = _published(restarted)

    sensor._open_with_the_closing(_start_of(DAY))
    assert (sensor.native_value, sensor.last_reset) == (86.8, _start_of(DAY))
    sensor._handle_coordinator_update()
    assert sensor.written[-1] == (0.3, _start_of(NEXT_DAY))


def test_an_entity_that_already_showed_the_new_day_does_not_start_old(freezer):
    """Added again within the same run - a renamed entity id - its last state
    is the new day; opening with the old one is a cycle change backwards."""
    api = _api()
    freezer.move_to("2026-10-06T21:00:00+00:00")
    _read(api, (DAY, 86.6))
    _read(api, (DAY, 86.8), (NEXT_DAY, 0.3))
    sensor = _published(api)

    sensor._open_with_the_closing(_start_of(NEXT_DAY))
    sensor._open_with_the_closing(None)

    assert (sensor.native_value, sensor.last_reset) == (0.3, _start_of(NEXT_DAY))


def test_the_final_value_waits_while_the_sensor_is_unavailable(freezer):
    api = _api()
    freezer.move_to("2026-10-06T21:00:00+00:00")
    _read(api, (DAY, 86.6))
    sensor = _published(api)
    _read(api, (DAY, 86.8), (NEXT_DAY, 0.3))
    sensor.coordinator.num_failed = 99
    sensor._handle_coordinator_update()

    sensor.coordinator.num_failed = 0
    sensor.written.clear()
    sensor._handle_coordinator_update()

    assert sensor.written == [
        (86.8, _start_of(DAY)),
        (0.3, _start_of(NEXT_DAY)),
    ], "written while unavailable, the final value never reached the recorder"


def test_the_snapshot_is_what_the_cycles_are_rebuilt_from(freezer):
    api = _api()
    freezer.move_to("2026-10-06T10:00:00+00:00")
    _read(api, (DAY, 86.8))
    saved = api.statistics_cycles_snapshot()

    restarted = _api()
    restarted.restore_statistics_cycles(saved)

    assert restarted.statistics_cycles_snapshot() == saved


def test_the_closing_carries_the_old_cycles_reset(freezer):
    """A day with a reset closes under the reset's cycle, not midnight."""
    api = _api()
    freezer.move_to("2026-10-06T10:00:00+00:00")
    _read(api, (DAY, 86.8))
    freezer.move_to("2026-10-06T10:10:00+00:00")
    _read(api, (DAY, 0.0))
    freezer.move_to("2026-10-06T10:45:00+00:00")
    fell_cycle = _read(api, (DAY, 0.4)).last_reset
    freezer.move_to("2026-10-06T23:30:00+00:00")

    row = _read(api, (DAY, 3.0), (NEXT_DAY, 0.1))

    assert row.closing == CycleEnd(3.0, fell_cycle)


def test_no_cycle_without_a_date_keeps_the_meter_reading(freezer):
    api = _api()
    freezer.move_to("2026-10-06T10:00:00+00:00")
    api._store_statistics_group(
        DEVICE, 2, "Hot Water", {"Unit": "kWh", "Values": [{"Value": 5.0}]}
    )
    row = api.data[DEVICE][KEY]

    assert (row.value, row.last_reset, row.closing) == (5.0, None, None)
    assert api.statistics_cycles_snapshot() == {}


@pytest.mark.parametrize(("value", "reset"), [(78.2, False), (78.0, True)])
def test_a_fall_is_one_below_ninety_percent_of_the_value_shown(value, reset, freezer):
    """Home Assistant's own rule for a meter that starts again."""
    api = _api()
    freezer.move_to("2026-10-06T10:00:00+00:00")
    _read(api, (DAY, 86.8))
    freezer.move_to("2026-10-06T10:10:00+00:00")
    _read(api, (DAY, value))
    freezer.move_to("2026-10-06T10:45:00+00:00")

    row = _read(api, (DAY, value))

    assert (row.last_reset > _start_of(DAY)) is reset


def test_the_portals_dash_keeps_the_cycle_and_is_no_fall(freezer):
    api = _api()
    freezer.move_to("2026-10-06T10:00:00+00:00")
    _read(api, (DAY, 86.8))
    freezer.move_to("2026-10-06T10:10:00+00:00")
    _read(api, (DAY, "--"))
    freezer.move_to("2026-10-06T10:45:00+00:00")

    row = _read(api, (DAY, "--"))

    assert (row.value, row.last_reset) == (86.8, _start_of(DAY))


def test_a_value_sent_as_text_is_read_as_its_number(freezer):
    api = _api()
    freezer.move_to("2026-10-06T10:00:00+00:00")

    row = _read(api, (DAY, "12.5"))

    assert (row.value, row.last_reset) == (12.5, _start_of(DAY))


def test_a_snapshot_waits_for_a_read_still_writing_its_cycle(monkeypatch):
    """A read that ran out of time goes on in its worker while the next cycle
    saves; a snapshot taken half-way would store a cycle older than the
    reading that worker then publishes."""
    from custom_components.wemportal import statistics

    api = _api()
    inside, release = threading.Event(), threading.Event()
    real_next_cycle = statistics.next_cycle

    def held(*args):
        inside.set()
        release.wait(5)
        return real_next_cycle(*args)

    monkeypatch.setattr(statistics, "next_cycle", held)
    worker = threading.Thread(target=_read, args=(api, (DAY, 86.8)))
    worker.start()
    assert inside.wait(5)
    snapshots = []
    saver = threading.Thread(
        target=lambda: snapshots.append(api.statistics_cycles_snapshot())
    )
    saver.start()
    saver.join(0.2)
    waited = saver.is_alive()
    release.set()
    worker.join(5)
    saver.join(5)

    assert waited, "the snapshot did not wait for the cycle being written"
    assert KEY in snapshots[0]


@pytest.fixture
def berlin():
    """Home Assistant in a zone with a clock change, set back afterwards."""
    before = dt_util.get_default_time_zone()
    dt_util.set_default_time_zone(ZoneInfo("Europe/Berlin"))
    yield
    dt_util.set_default_time_zone(before)


def test_the_closing_waits_through_a_read_while_the_sensor_is_unavailable(freezer):
    api = _api()
    freezer.move_to("2026-10-06T21:00:00+00:00")
    _read(api, (DAY, 86.6))
    sensor = _published(api)
    _read(api, (DAY, 86.8), (NEXT_DAY, 0.3))
    sensor.coordinator.num_failed = 99
    sensor._handle_coordinator_update()
    freezer.move_to("2026-10-06T22:00:00+00:00")
    _read(api, (DAY, 86.8), (NEXT_DAY, 0.5))

    sensor.coordinator.num_failed = 0
    sensor.written.clear()
    sensor._handle_coordinator_update()

    assert sensor.written == [
        (86.8, _start_of(DAY)),
        (0.5, _start_of(NEXT_DAY)),
    ], "the next read of the new day dropped the old day's final value"


def test_an_undelivered_closing_survives_a_restart(freezer):
    api = _api()
    freezer.move_to("2026-10-06T21:00:00+00:00")
    _read(api, (DAY, 86.6))
    _read(api, (DAY, 86.8), (NEXT_DAY, 0.3))
    saved = api.statistics_cycles_snapshot()

    restarted = _api()
    restarted.restore_statistics_cycles(saved)
    row = _read(restarted, (NEXT_DAY, 0.5))

    assert row.closing == CycleEnd(86.8, _start_of(DAY))


def test_the_half_hour_is_real_time_across_the_spring_clock_change(berlin, freezer):
    """01:55 winter time to 03:05 summer time is ten minutes, not seventy."""
    spring_day = "2026-03-29T00:00:00"
    api = _api()
    freezer.move_to("2026-03-29T00:40:00+00:00")
    _read(api, (spring_day, 40.0))
    freezer.move_to("2026-03-29T00:55:00+00:00")
    _read(api, (spring_day, 0.0))
    freezer.move_to("2026-03-29T01:05:00+00:00")

    row = _read(api, (spring_day, 0.1))

    assert row.value == 40.0, "a fall ten minutes old was believed"


def test_a_change_of_time_zone_keeps_the_day_it_is_in(berlin, freezer):
    """The same portal day under another zone is a different midnight; taken
    as a new day, its whole value would be counted again."""
    api = _api()
    freezer.move_to("2026-10-06T10:00:00+00:00")
    started = _read(api, (DAY, 40.0)).last_reset
    dt_util.set_default_time_zone(dt_util.UTC)
    freezer.move_to("2026-10-06T11:00:00+00:00")

    row = _read(api, (DAY, 40.2))

    assert (row.value, row.last_reset, row.closing) == (40.2, started, None)


def test_a_day_dated_in_the_future_is_left_out(freezer):
    """Taken as the newest day, it would hold every real day after it back
    as an older one - and the store would keep it so."""
    api = _api()
    freezer.move_to("2026-10-06T10:00:00+00:00")
    _read(api, (DAY, 5.0))

    row = _read(api, (DAY, 5.5), ("2099-01-01T00:00:00", 1.0))

    assert (row.value, row.last_reset) == (5.5, _start_of(DAY))


def test_a_negative_day_is_no_value(freezer):
    api = _api()
    freezer.move_to("2026-10-06T10:00:00+00:00")
    _read(api, (DAY, 40.0))
    freezer.move_to("2026-10-06T10:10:00+00:00")
    _read(api, (DAY, -1.0))
    freezer.move_to("2026-10-06T10:45:00+00:00")

    row = _read(api, (DAY, -1.0))

    assert (row.value, row.last_reset) == (40.0, _start_of(DAY))


def test_a_whole_final_value_is_shown_whole(freezer):
    """Every other reading leaves for Home Assistant as 87, not 87.0."""
    api = _api()
    freezer.move_to("2026-10-06T21:00:00+00:00")
    _read(api, (DAY, 86.5))
    sensor = _published(api)
    _read(api, (DAY, 87.0), (NEXT_DAY, 0.3))

    sensor._handle_coordinator_update()
    sensor._open_with_the_closing(_start_of(DAY))

    assert [type(value) for value, _ in sensor.written[:1]] == [int]
    assert type(sensor.native_value) is int
