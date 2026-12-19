"""Regression tests for bounded incremental hourly history imports."""
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import statistics_during_period

from custom_components.smarthub.api import Aggregation, SmartHubAPI, SmartHubLocation
from custom_components.smarthub.const import DOMAIN
from custom_components.smarthub.sensor import SmartHubDataUpdateCoordinator

from test_coordinator import async_wait_recording_done


@pytest.mark.parametrize("hours", [24, 240])
async def test_poll_end_is_capped_at_current_hour(freezer, hours):
    """Honor an explicit upper bound without requesting future readings."""
    freezer.move_to("2026-12-09T06:27:00+00:00")
    api = SmartHubAPI("test@example.com", "password", "123456", "UTC", "", "test.example.com")
    api.token = "test-token"
    response = MagicMock(status=200, json=AsyncMock(return_value={"status": "COMPLETE"}))
    session = MagicMock()
    session.post.return_value.__aenter__ = AsyncMock(return_value=response)
    session.post.return_value.__aexit__ = AsyncMock()
    api._get_session = AsyncMock(return_value=session)
    api.parse_usage = MagicMock(return_value={})
    location = SmartHubLocation("11111", "electric", "Test home", "Co-op")
    start = datetime(2026, 12, 7, tzinfo=timezone.utc)
    upper_bound = start + timedelta(hours=hours)

    await api.get_energy_data(location, Aggregation.HOURLY, start, end_datetime=upper_bound)

    payload = session.post.call_args.kwargs["json"]
    latest_hour = datetime.now().replace(minute=0, second=0, microsecond=0)
    assert int(payload["startDateTime"]) == int(start.timestamp()) * 1000
    assert int(payload["endDateTime"]) == int(
        min(upper_bound.timestamp(), latest_hour.timestamp())
    ) * 1000


async def test_hourly_catchup_resumes_after_pending_without_double_counting(hass):
    """A pending chunk doesn't discard a completed chunk or move its checkpoint."""
    start = datetime(2026, 12, 9, tzinfo=timezone.utc)
    hour = timedelta(hours=1)
    location = SmartHubLocation("11111", "electric", "Test home", "Co-op")
    api = AsyncMock(spec=SmartHubAPI)
    api.timezone = "UTC"
    coordinator = SmartHubDataUpdateCoordinator(
        hass, api, timedelta(hours=6), MockConfigEntry(domain=DOMAIN, data={"account_id": "123456"})
    )

    def readings(first, end):
        selected = [start + i * hour for i in range(61) if first <= start + i * hour < end]
        return {
            key: [{"reading_time": ts, "consumption": amount} for ts in selected]
            for key, amount in (("USAGE", 2), ("USAGE_RETURN", 1))
        }

    consumption = "smarthub:smarthub_energy_sensor_123456_11111"
    returned = "smarthub:smarthub_energy_return_sensor_123456_11111"

    async def recorder_rows():
        await async_wait_recording_done(hass)
        return await get_instance(hass).async_add_executor_job(
            statistics_during_period,
            hass, start, None, {consumption, returned}, "hour", None, {"sum"},
        )

    # Seed the recorder with historical data, then restore the provider's feed.
    api.get_energy_data.return_value = readings(start, start + 8 * hour)
    await coordinator._insert_statistics(location, Aggregation.HOURLY)
    assert len((await recorder_rows())[consumption]) == 8

    windows = []

    async def poll(*, location, aggregation, start_datetime, end_datetime=None):
        assert end_datetime is not None
        windows.append((start_datetime, end_datetime))
        assert end_datetime - start_datetime == timedelta(days=3)
        if len(windows) == 2:
            return None  # The provider exhausted polling retries on this window.
        return readings(start_datetime, end_datetime)

    api.get_energy_data.side_effect = poll
    await coordinator._insert_statistics(location, Aggregation.HOURLY)
    first_chunk = await recorder_rows()
    assert len(first_chunk[consumption]) > 8

    await coordinator._insert_statistics(location, Aggregation.HOURLY)
    assert await recorder_rows() == first_chunk

    await coordinator._insert_statistics(location, Aggregation.HOURLY)
    recovered = await recorder_rows()
    assert windows[0][0] < windows[1][0]
    assert windows[1] == windows[2]

    for statistic_id, increment in ((consumption, 2), (returned, 1)):
        actual = recovered[statistic_id]
        assert len(actual) > len(first_chunk[statistic_id])
        assert [row["start"] for row in actual] == [
            (start + i * hour).timestamp() for i in range(len(actual))
        ]
        assert [row["sum"] for row in actual] == [
            increment * (i + 1) for i in range(len(actual))
        ]
