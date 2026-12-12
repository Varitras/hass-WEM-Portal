"""What Home Assistant's own recorder makes of the states the statistics
sensors write.

The fixes for a day's last value and for a reset in the middle of the day
both rest on how the recorder sums a `total`: every state of a five-minute
window is taken one by one, a new `last_reset` starts a cycle counted from
zero, and anything else that falls is negative energy. Checked here against
the real recorder rather than a model of it, with the states the real
sensor writes.
"""

from datetime import datetime, timedelta

import pytest
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from tests.ha_helpers import (
    async_wait_recording_done,
    do_adhoc_statistics,
    statistics_during_period,
)
from tests.test_statistics_cycles import DAY, NEXT_DAY, _api, _published, _read

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(120)]

ENTITY = "sensor.hot_water_energy"
START = datetime(2026, 10, 7, 8, 0, tzinfo=dt_util.UTC)


def _states_of_a_day_change_and_a_reset(freezer) -> list[tuple]:
    """(time, value, last_reset) of every state the sensor writes while the
    old day closes 0.2 kWh after the last read, the new day reaches 2.0, is
    corrected to 1.9, and its counter then starts again from zero and reaches
    0.4."""
    written = []
    freezer.move_to(START + timedelta(minutes=1))
    api = _api()
    _read(api, (DAY, 86.6))
    sensor = _published(api)
    written.append((dt_util.utcnow(), sensor.native_value, sensor.last_reset))

    def write():
        written.append((dt_util.utcnow(), sensor.native_value, sensor.last_reset))
        freezer.tick(1)

    sensor.async_write_ha_state = write
    for minute, days in (
        (6, [(DAY, 86.8), (NEXT_DAY, 0.3)]),
        (11, [(NEXT_DAY, 2.0)]),
        (13, [(NEXT_DAY, 1.9)]),
        (16, [(NEXT_DAY, 0.0)]),
        (51, [(NEXT_DAY, 0.4)]),
    ):
        freezer.move_to(START + timedelta(minutes=minute))
        _read(api, *days)
        sensor._handle_coordinator_update()
    return written


async def test_the_recorder_counts_the_true_energy_of_the_states_written(
    recorder_mock, hass, freezer
):
    written = _states_of_a_day_change_and_a_reset(freezer)
    assert await async_setup_component(hass, "sensor", {})

    for when, value, last_reset in written:
        freezer.move_to(when)
        hass.states.async_set(
            ENTITY,
            str(value),
            {
                "state_class": "total",
                "device_class": "energy",
                "unit_of_measurement": "kWh",
                "last_reset": last_reset.isoformat(),
            },
        )
        await hass.async_block_till_done()
    await async_wait_recording_done(hass)

    freezer.move_to(START + timedelta(hours=1, minutes=30))
    for period in range(12):
        do_adhoc_statistics(hass, start=START + timedelta(minutes=5 * period))
    await async_wait_recording_done(hass)
    stats = await hass.async_add_executor_job(
        statistics_during_period, hass, START, None, {ENTITY}, "5minute", None, {"sum"}
    )

    assert stats[ENTITY][-1]["sum"] == pytest.approx(0.2 + 2.0 + 0.4), (
        "the old day's last 0.2 kWh, the new day's 2.0 before its reset - the "
        "correction to 1.9 is held, never booked negative - and the 0.4 after "
        "the reset"
    )
