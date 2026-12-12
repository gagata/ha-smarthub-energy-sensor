"""Transient failed updates and empty mid-month polls keep the last good values."""
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.smarthub.api import SmartHubAPIError, SmartHubLocation
from custom_components.smarthub.const import (
    ATTR_LAST_READING_TIME,
    DOMAIN,
    ELECTRIC_SERVICE,
    ENERGY_SENSOR_KEY,
)
from custom_components.smarthub.exceptions import (
    SmartHubAuthenticationError,
    SmartHubConfigError,
    SmartHubConnectionError,
    SmartHubDataError,
    SmartHubTimeoutError,
)
from custom_components.smarthub.sensor import SmartHubDataUpdateCoordinator


def _coordinator(hass, api):
    entry = MockConfigEntry(domain=DOMAIN, data={"account_id": "123456"})
    return SmartHubDataUpdateCoordinator(
        hass, api=api, update_interval=timedelta(minutes=60), config_entry=entry
    )


def _current_month_start(tz_name: str = "UTC") -> datetime:
    return datetime.now().replace(
        day=1, hour=0, minute=0, second=0, microsecond=0, tzinfo=ZoneInfo(tz_name)
    )


def _previous_month_time(tz_name: str = "UTC") -> datetime:
    first = datetime.now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return (first - timedelta(days=1)).replace(tzinfo=ZoneInfo(tz_name))


@pytest.mark.parametrize(
    "error",
    [
        SmartHubConnectionError("HTTP 503"),
        SmartHubTimeoutError("request timed out"),
        TimeoutError("timed out"),
    ],
)
async def test_transient_error_keeps_previous_data(hass, error):
    api = AsyncMock()
    api.timezone = "UTC"
    api.get_service_locations.side_effect = error
    coordinator = _coordinator(hass, api)
    previous = {
        "1": {
            ENERGY_SENSOR_KEY: 123.4,
            ATTR_LAST_READING_TIME: _current_month_start(),
        }
    }
    coordinator.data = previous
    assert await coordinator._async_update_data() is previous


async def test_transient_error_without_previous_data_raises(hass):
    api = AsyncMock()
    api.timezone = "UTC"
    api.get_service_locations.side_effect = SmartHubConnectionError("timeout")
    with pytest.raises(UpdateFailed):
        await _coordinator(hass, api)._async_update_data()


async def test_transient_error_with_previous_month_data_raises(hass):
    api = AsyncMock()
    api.timezone = "UTC"
    api.get_service_locations.side_effect = SmartHubConnectionError("HTTP 503")
    coordinator = _coordinator(hass, api)
    coordinator.data = {
        "1": {
            ENERGY_SENSOR_KEY: 850.0,
            ATTR_LAST_READING_TIME: _previous_month_time(),
        }
    }
    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()


@pytest.mark.parametrize(
    "error",
    [
        SmartHubAuthenticationError("invalid credentials"),
        SmartHubDataError("invalid json"),
        SmartHubConfigError("missing host"),
        SmartHubAPIError("unexpected api failure"),
        RuntimeError("unexpected bug"),
    ],
)
async def test_non_transient_error_raises_even_with_previous_data(hass, error):
    api = AsyncMock()
    api.timezone = "UTC"
    api.get_service_locations.side_effect = error
    coordinator = _coordinator(hass, api)
    coordinator.data = {
        "1": {
            ENERGY_SENSOR_KEY: 123.4,
            ATTR_LAST_READING_TIME: _current_month_start(),
        }
    }
    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()


@pytest.mark.parametrize("empty_response", [{}, {"USAGE": []}, None])
async def test_empty_usage_keeps_previous_value_in_current_billing_period(
    hass, empty_response
):
    location = SmartHubLocation(
        id="1", service=ELECTRIC_SERVICE, description="home", provider="coop"
    )
    api = AsyncMock()
    api.timezone = "UTC"
    api.get_service_locations.return_value = [location]
    api.get_energy_data.return_value = empty_response
    coordinator = _coordinator(hass, api)
    coordinator._insert_statistics = AsyncMock()
    previous_reading_time = _current_month_start()
    coordinator.data = {
        "1": {
            ENERGY_SENSOR_KEY: 55.5,
            ATTR_LAST_READING_TIME: previous_reading_time,
        }
    }
    result = await coordinator._async_update_data()
    assert result["1"][ENERGY_SENSOR_KEY] == 55.5
    assert result["1"][ATTR_LAST_READING_TIME] == previous_reading_time


async def test_empty_usage_resets_to_zero_on_new_billing_period(hass):
    location = SmartHubLocation(
        id="1", service=ELECTRIC_SERVICE, description="home", provider="coop"
    )
    api = AsyncMock()
    api.timezone = "UTC"
    api.get_service_locations.return_value = [location]
    api.get_energy_data.return_value = {}
    coordinator = _coordinator(hass, api)
    coordinator._insert_statistics = AsyncMock()
    coordinator.data = {
        "1": {
            ENERGY_SENSOR_KEY: 850.0,
            ATTR_LAST_READING_TIME: _previous_month_time(),
        }
    }
    result = await coordinator._async_update_data()
    assert result["1"][ENERGY_SENSOR_KEY] == 0
    assert result["1"][ATTR_LAST_READING_TIME] == _current_month_start()


async def test_empty_usage_resets_to_zero_without_previous_reading_time(hass):
    location = SmartHubLocation(
        id="1", service=ELECTRIC_SERVICE, description="home", provider="coop"
    )
    api = AsyncMock()
    api.timezone = "UTC"
    api.get_service_locations.return_value = [location]
    api.get_energy_data.return_value = {}
    coordinator = _coordinator(hass, api)
    coordinator._insert_statistics = AsyncMock()
    coordinator.data = {"1": {ENERGY_SENSOR_KEY: 55.5}}
    result = await coordinator._async_update_data()
    assert result["1"][ENERGY_SENSOR_KEY] == 0


async def test_empty_usage_uses_api_timezone_for_billing_period_check(hass):
    location = SmartHubLocation(
        id="1", service=ELECTRIC_SERVICE, description="home", provider="coop"
    )
    api = AsyncMock()
    api.timezone = "America/New_York"
    api.get_service_locations.return_value = [location]
    api.get_energy_data.return_value = {}
    coordinator = _coordinator(hass, api)
    coordinator._insert_statistics = AsyncMock()
    first_day_naive = datetime.now().replace(
        day=1, hour=0, minute=0, second=0, microsecond=0
    )
    previous_month_in_ny = first_day_naive.replace(tzinfo=timezone.utc) + timedelta(
        hours=2
    )
    coordinator.data = {
        "1": {
            ENERGY_SENSOR_KEY: 700.0,
            ATTR_LAST_READING_TIME: previous_month_in_ny,
        }
    }
    result = await coordinator._async_update_data()
    assert result["1"][ENERGY_SENSOR_KEY] == 0
    assert result["1"][ATTR_LAST_READING_TIME] == _current_month_start(
        "America/New_York"
    )
