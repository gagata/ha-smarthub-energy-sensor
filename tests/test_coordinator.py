"""Test file for SmartHub sensor (statistics)"""
import pytest
from unittest.mock import Mock, patch, AsyncMock
from collections.abc import Generator
from homeassistant.core import HomeAssistant
from homeassistant.config_entries import ConfigEntry
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.smarthub import async_setup_entry
from custom_components.smarthub.api import Aggregation, SmartHubAPI, SmartHubAPIError, SmartHubLocation
from custom_components.smarthub.const import (
    DOMAIN,
    ELECTRIC_SERVICE,
    ENERGY_SENSOR_KEY,
    HISTORICAL_IMPORT_DAYS,
)

from custom_components.smarthub.sensor import (
    SmartHubDataUpdateCoordinator,
    _STATISTIC_OVERLAP,
    _fill_empty_usage_from_daily,
)
from custom_components.smarthub.sensor import async_setup_entry as async_setup_sensor
from custom_components.smarthub.utils import assign_unique_meter_fragments
from homeassistant.components.recorder import Recorder
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    statistics_during_period,
)
from datetime import datetime, timedelta, timezone
from homeassistant.const import UnitOfEnergy
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import EnergyConverter


from homeassistant.components.recorder import get_instance

@pytest.fixture(autouse=True)
def mock_smarthub_api(hass) -> Generator[AsyncMock]:
    """Mock the config entry ..."""

    api = SmartHubAPI(
        email="test@example.com",
        password="testpass",
        account_id="123456",
        timezone="UTC",
        mfa_totp="",
        host="test.smarthub.coop"
    )

    with patch(
        "custom_components.smarthub.api.SmartHubAPI", autospec=True
    ) as mock_api:

        mock_api.timezone="UTC"
        mock_api.parse_usage = api.parse_usage
        mock_api.get_service_locations.return_value = []
        mock_api.get_energy_data.return_value = {}
        yield mock_api


@pytest.fixture()
def mock_config_entry(hass) -> MockConfigEntry:
    """Create a mock config entry."""
    return MockConfigEntry(
        version=1,
        domain=DOMAIN,
        title="SmartHub Test",
        data={
            "email": "test@example.com",
            "password": "testpass",
            "account_id": "123456",
            "location_id": "789012",
            "host": "test.smarthub.coop",
            "poll_interval": 60,
            "timezone": "UTC",
            "mfa_totp": "",
        },
        unique_id="test@example.com_test.smarthub.coop_123456",
    )

async def test_coordinator_first_run_forward_meter(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_smarthub_api: AsyncMock,
) -> None:
    """Test the coordinator on its first run with no existing statistics."""
    mock_smarthub_api.get_service_locations.return_value = [
      SmartHubLocation(
        id="11111",
        service=ELECTRIC_SERVICE,
        description="test location",
        provider="test provider",
      )
    ]

    test_data = {
        "data": {
            "ELECTRIC": [
                {
                    "type": "USAGE",
                    "meters": [
                     {'meterNumber': '1ND91111111', 'seriesId': '1ND91111111', 'flowDirection': 'FORWARD', 'isNetMeter': False}, # Forward meter is full consumption.
                    ],
                    "series": [
                        {
                            "meterNumber": "1ND91111111", "name": "1ND91111111",
                            "data": [
                                {"x": 1762215300000, "y":   1},
                                {"x": 1762216200000, "y":  10},
                                {"x": 1762217100000, "y": 100},
                                {"x": 1762218900000, "y": 1},
                            ]
                        },
                    ]
                }
            ]
        }
    }

    mock_smarthub_api.get_energy_data.return_value = mock_smarthub_api.parse_usage(test_data)

    coordinator = SmartHubDataUpdateCoordinator(hass, api=mock_smarthub_api, update_interval=timedelta(minutes=720), config_entry=mock_config_entry)

    data = await coordinator._async_update_data()

    await async_wait_recording_done(hass)

    legacy_id = "smarthub:smarthub_energy_sensor_daily_123456_11111"
    # Uppercase meter numbers are lowercased so the external statistic id is valid.
    per_meter_id = "smarthub:smarthub_energy_sensor_daily_123456_11111_1nd91111111"
    stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        dt_util.utc_from_timestamp(0),
        None,
        {legacy_id, per_meter_id},
        "hour",
        None,
        {"state", "sum"},
    )

    # The first hour's statistics summary is...
    assert stats[legacy_id][0]["sum"] == 111.0
    assert stats[per_meter_id][0]["sum"] == 111.0
    # Single meter keeps the historical location-id lookup key.
    assert set(data) == {"11111"}
    assert data["11111"]["meter_id"] == "1ND91111111"


async def test_coordinator_first_run_net_meter(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_smarthub_api: AsyncMock,
) -> None:
    """Test the coordinator on its first run with no existing statistics."""
    mock_smarthub_api.get_service_locations.return_value = [
      SmartHubLocation(
        id="11111",
        service=ELECTRIC_SERVICE,
        description="test location",
        provider="test provider",
      )
    ]

    test_data = {
        "data": {
            "ELECTRIC": [
                {
                    "type": "USAGE",
                    "meters": [
                     {'meterNumber': '1ND81111111', 'seriesId': '1ND81111111', 'flowDirection': 'NET', 'isNetMeter': True}, # Includes in and out bound flows (posirive/negative)
                     {'meterNumber': '1ND91111111', 'seriesId': '1ND91111111', 'flowDirection': 'FORWARD', 'isNetMeter': False}, # Forward meter is full consumption.
                    ],
                    "series": [
                        {
                            "meterNumber": "1ND91111111", "name": "1ND91111111",
                            "data": [
                                {"x": 1762215300000, "y":   1},
                                {"x": 1762216200000, "y":  10},
                                {"x": 1762217100000, "y": 100},
                                {"x": 1762218900000, "y": 1},
                                {"x": 1762219800000, "y": 1},
                            ]
                        },
                        {
                            "meterNumber": "1ND81111111", "name": "1ND81111111",
                            "data": [
                                {"x": 1762215300000, "y":   1},
                                {"x": 1762216200000, "y":  -5}, # generated 15 KW of power this hour - returned 5 to the grid
                                {"x": 1762217100000, "y": 100},
                                {"x": 1762218900000, "y": 1},
                                {"x": 1762219800000, "y":  -1}, # generated 2 KW of power this hour - returned 1 to the grid
                            ]
                        },
                    ]
                }
            ]
        }
    }

    mock_smarthub_api.get_energy_data.return_value = mock_smarthub_api.parse_usage(test_data)
    assert mock_smarthub_api.get_energy_data.return_value["USAGE_RETURN"][0]['consumption'] == 5
    assert mock_smarthub_api.get_energy_data.return_value["USAGE_RETURN"][1]['consumption'] == 1

    coordinator = SmartHubDataUpdateCoordinator(hass, api=mock_smarthub_api, update_interval=timedelta(minutes=720), config_entry=mock_config_entry)

    await coordinator._async_update_data()

    await async_wait_recording_done(hass)

    # Check stats for electric account '111111'
    stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        dt_util.utc_from_timestamp(0),
        None,
        {
            "smarthub:smarthub_energy_sensor_daily_123456_11111",
            "smarthub:smarthub_energy_return_sensor_daily_123456_11111",
        },
        "hour",
        None,
        {"state", "sum"},
    )

    # The first hour's statistics summary is...
    assert stats["smarthub:smarthub_energy_sensor_daily_123456_11111"][0]["sum"] == 101.0
    assert stats["smarthub:smarthub_energy_sensor_daily_123456_11111"][1]["sum"] == 102.0
    assert stats["smarthub:smarthub_energy_return_sensor_daily_123456_11111"][0]["sum"] == 5
    assert stats["smarthub:smarthub_energy_return_sensor_daily_123456_11111"][1]["sum"] == 6

async def test_coordinator_first_run_return_meter(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_smarthub_api: AsyncMock,
) -> None:
    """Test the coordinator on its first run with no existing statistics."""
    mock_smarthub_api.get_service_locations.return_value = [
      SmartHubLocation(
        id="11111",
        service=ELECTRIC_SERVICE,
        description="test location",
        provider="test provider",
      )
    ]

    test_data = {
        "data": {
            "ELECTRIC": [
                {
                    "type": "USAGE",
                    "meters": [
                     {'meterNumber': '1ND91111111', 'seriesId': '1ND87334444', 'flowDirection': 'RETURN', 'isNetMeter': False}, # Includes in and out bound flows (posirive/negative)
                     {'meterNumber': '1ND91111111', 'seriesId': '1ND86200137', 'flowDirection': 'FORWARD', 'isNetMeter': False}, # Forward meter is full consumption.
                    ],
                    "series": [
                        {
                            "meterNumber": "1ND86200137", "name": "1ND86200137",
                            "data": [
                                {"x": 1762215300000, "y":   1},
                                {"x": 1762216200000, "y":  10},
                                {"x": 1762217100000, "y": 100},
                                {"x": 1762218900000, "y": 1},
                                {"x": 1762219800000, "y": 1},
                            ]
                        },
                        {
                            "meterNumber": "1ND87334444", "name": "1ND87334444",
                            "data": [
                                {"x": 1762215300000, "y":   0},
                                {"x": 1762216200000, "y":  5}, # generated 15 KW of power this hour - returned 5 to the grid
                                {"x": 1762217100000, "y": 0},
                                {"x": 1762218900000, "y": 0},
                                {"x": 1762219800000, "y":  1}, # generated 2 KW of power this hour - returned 1 to the grid
                            ]
                        },
                    ]
                }
            ]
        }
    }

    mock_smarthub_api.get_energy_data.return_value = mock_smarthub_api.parse_usage(test_data)
    assert mock_smarthub_api.get_energy_data.return_value["USAGE_RETURN"][0]['consumption'] == 5
    assert mock_smarthub_api.get_energy_data.return_value["USAGE_RETURN"][1]['consumption'] == 1

    coordinator = SmartHubDataUpdateCoordinator(hass, api=mock_smarthub_api, update_interval=timedelta(minutes=720), config_entry=mock_config_entry)

    await coordinator._async_update_data()

    await async_wait_recording_done(hass)

    # Check stats for electric account '111111'
    stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        dt_util.utc_from_timestamp(0),
        None,
        {
            "smarthub:smarthub_energy_sensor_daily_123456_11111",
            "smarthub:smarthub_energy_return_sensor_daily_123456_11111",
        },
        "hour",
        None,
        {"state", "sum"},
    )

    # The first hour's statistics summary is...
    assert stats["smarthub:smarthub_energy_sensor_daily_123456_11111"][0]["sum"] == 111.0
    assert stats["smarthub:smarthub_energy_sensor_daily_123456_11111"][1]["sum"] == 113.0
    assert stats["smarthub:smarthub_energy_return_sensor_daily_123456_11111"][0]["sum"] == 5
    assert stats["smarthub:smarthub_energy_return_sensor_daily_123456_11111"][1]["sum"] == 6

async def test_coordinator_first_run_reverse_meter(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_smarthub_api: AsyncMock,
) -> None:
    """Test the coordinator on its first run with a REVERSE-labeled generation
    meter, as returned by SECO Energy's SmartHub (flowDirection: 'REVERSE'
    instead of 'RETURN' for the same generation/export role). Identical
    fixture to test_coordinator_first_run_return_meter other than the
    flowDirection label -- same expected output, since REVERSE and RETURN
    both route to return_series."""
    mock_smarthub_api.get_service_locations.return_value = [
      SmartHubLocation(
        id="11111",
        service=ELECTRIC_SERVICE,
        description="test location",
        provider="test provider",
      )
    ]

    test_data = {
        "data": {
            "ELECTRIC": [
                {
                    "type": "USAGE",
                    "meters": [
                     {'meterNumber': '1ND91111111', 'seriesId': '1ND87334444', 'flowDirection': 'REVERSE', 'isNetMeter': False}, # Includes in and out bound flows (posirive/negative)
                     {'meterNumber': '1ND91111111', 'seriesId': '1ND86200137', 'flowDirection': 'FORWARD', 'isNetMeter': False}, # Forward meter is full consumption.
                    ],
                    "series": [
                        {
                            "meterNumber": "1ND86200137", "name": "1ND86200137",
                            "data": [
                                {"x": 1762215300000, "y":   1},
                                {"x": 1762216200000, "y":  10},
                                {"x": 1762217100000, "y": 100},
                                {"x": 1762218900000, "y": 1},
                                {"x": 1762219800000, "y": 1},
                            ]
                        },
                        {
                            "meterNumber": "1ND87334444", "name": "1ND87334444",
                            "data": [
                                {"x": 1762215300000, "y":   0},
                                {"x": 1762216200000, "y":  5}, # generated 15 KW of power this hour - returned 5 to the grid
                                {"x": 1762217100000, "y": 0},
                                {"x": 1762218900000, "y": 0},
                                {"x": 1762219800000, "y":  1}, # generated 2 KW of power this hour - returned 1 to the grid
                            ]
                        },
                    ]
                }
            ]
        }
    }

    mock_smarthub_api.get_energy_data.return_value = mock_smarthub_api.parse_usage(test_data)
    assert mock_smarthub_api.get_energy_data.return_value["USAGE_RETURN"][0]['consumption'] == 5
    assert mock_smarthub_api.get_energy_data.return_value["USAGE_RETURN"][1]['consumption'] == 1

    coordinator = SmartHubDataUpdateCoordinator(hass, api=mock_smarthub_api, update_interval=timedelta(minutes=720), config_entry=mock_config_entry)

    await coordinator._async_update_data()

    await async_wait_recording_done(hass)

    # Check stats for electric account '111111'
    stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        dt_util.utc_from_timestamp(0),
        None,
        {
            "smarthub:smarthub_energy_sensor_daily_123456_11111",
            "smarthub:smarthub_energy_return_sensor_daily_123456_11111",
        },
        "hour",
        None,
        {"state", "sum"},
    )

    # The first hour's statistics summary is...
    assert stats["smarthub:smarthub_energy_sensor_daily_123456_11111"][0]["sum"] == 111.0
    assert stats["smarthub:smarthub_energy_sensor_daily_123456_11111"][1]["sum"] == 113.0
    assert stats["smarthub:smarthub_energy_return_sensor_daily_123456_11111"][0]["sum"] == 5
    assert stats["smarthub:smarthub_energy_return_sensor_daily_123456_11111"][1]["sum"] == 6



async def test_coordinator_first_run_reverse_meter_negative_values(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_smarthub_api: AsyncMock,
) -> None:
    """Test the coordinator on its first run with a REVERSE-labeled generation
    meter whose readings are reported as NEGATIVE deltas, as SECO Energy's
    SmartHub actually does in production (confirmed via live debug logging --
    e.g. -24.73, -15.38, -0.67 for a day's generation). test_coordinator_first_run_reverse_meter
    above uses artificially positive test data, which meant it never caught
    that parse_usage_series' value-sign handling treated ParseType.RETURN
    identically to FORWARD (max(0, usage_energy)), silently clamping every
    negative generation reading to zero and permanently zeroing out the
    return/generation statistic. This test uses realistic negative data and
    asserts the parsed/stored values are the positive magnitude, not zero."""
    mock_smarthub_api.get_service_locations.return_value = [
      SmartHubLocation(
        id="11111",
        service=ELECTRIC_SERVICE,
        description="test location",
        provider="test provider",
      )
    ]

    test_data = {
        "data": {
            "ELECTRIC": [
                {
                    "type": "USAGE",
                    "meters": [
                     {'meterNumber': '1ND91111111', 'seriesId': '1ND87334444', 'flowDirection': 'REVERSE', 'isNetMeter': False},
                     {'meterNumber': '1ND91111111', 'seriesId': '1ND86200137', 'flowDirection': 'FORWARD', 'isNetMeter': False},
                    ],
                    "series": [
                        {
                            "meterNumber": "1ND86200137", "name": "1ND86200137",
                            "data": [
                                {"x": 1762215300000, "y":   1},
                                {"x": 1762216200000, "y":  10},
                                {"x": 1762217100000, "y": 100},
                                {"x": 1762218900000, "y": 1},
                                {"x": 1762219800000, "y": 1},
                            ]
                        },
                        {
                            "meterNumber": "1ND87334444", "name": "1ND87334444",
                            "data": [
                                {"x": 1762215300000, "y":   0},
                                {"x": 1762216200000, "y":  -5}, # generated 15 KW of power this hour - returned 5 to the grid (reported as negative, like real SECO data)
                                {"x": 1762217100000, "y": 0},
                                {"x": 1762218900000, "y": 0},
                                {"x": 1762219800000, "y":  -1}, # generated 2 KW of power this hour - returned 1 to the grid (reported as negative)
                            ]
                        },
                    ]
                }
            ]
        }
    }

    mock_smarthub_api.get_energy_data.return_value = mock_smarthub_api.parse_usage(test_data)
    assert mock_smarthub_api.get_energy_data.return_value["USAGE_RETURN"][0]['consumption'] == 5
    assert mock_smarthub_api.get_energy_data.return_value["USAGE_RETURN"][1]['consumption'] == 1

    coordinator = SmartHubDataUpdateCoordinator(hass, api=mock_smarthub_api, update_interval=timedelta(minutes=720), config_entry=mock_config_entry)

    await coordinator._async_update_data()

    await async_wait_recording_done(hass)

    stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        dt_util.utc_from_timestamp(0),
        None,
        {
            "smarthub:smarthub_energy_sensor_daily_123456_11111",
            "smarthub:smarthub_energy_return_sensor_daily_123456_11111",
        },
        "hour",
        None,
        {"state", "sum"},
    )

    assert stats["smarthub:smarthub_energy_sensor_daily_123456_11111"][0]["sum"] == 111.0
    assert stats["smarthub:smarthub_energy_sensor_daily_123456_11111"][1]["sum"] == 113.0
    assert stats["smarthub:smarthub_energy_return_sensor_daily_123456_11111"][0]["sum"] == 5
    assert stats["smarthub:smarthub_energy_return_sensor_daily_123456_11111"][1]["sum"] == 6


def _location():
    return SmartHubLocation(
        id="11111",
        service=ELECTRIC_SERVICE,
        description="test location",
        provider="test provider",
    )


def _two_forward_payload():
    """Main then off-peak. The legacy stream must follow the last FORWARD meter."""
    return {
        "data": {
            "ELECTRIC": [
                {
                    "type": "USAGE",
                    "meters": [
                        {"meterNumber": "MAIN-1", "seriesId": "series-main", "flowDirection": "FORWARD"},
                        {"meterNumber": "OFF-2", "seriesId": "series-off", "flowDirection": "FORWARD"},
                        {"meterNumber": "MAIN-1", "seriesId": "series-ret", "flowDirection": "RETURN"},
                    ],
                    "series": [
                        {
                            "name": "series-main",
                            "data": [
                                {"x": 1762218000000, "y": 2},
                                {"x": 1762221600000, "y": 3},
                            ],
                        },
                        {
                            "name": "series-off",
                            "data": [
                                {"x": 1762218000000, "y": 10},
                                {"x": 1762221600000, "y": 1},
                            ],
                        },
                        {
                            "name": "series-ret",
                            "data": [
                                {"x": 1762218000000, "y": 4},
                            ],
                        },
                    ],
                }
            ]
        }
    }


async def test_coordinator_legacy_statistic_follows_last_forward_meter(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_smarthub_api: AsyncMock,
) -> None:
    """Legacy statistic ids keep updating from the last FORWARD meter, not the first."""
    mock_smarthub_api.get_service_locations.return_value = [_location()]
    mock_smarthub_api.get_energy_data.return_value = mock_smarthub_api.parse_usage(_two_forward_payload())

    coordinator = SmartHubDataUpdateCoordinator(
        hass, api=mock_smarthub_api, update_interval=timedelta(minutes=720), config_entry=mock_config_entry
    )
    data = await coordinator._async_update_data()
    await async_wait_recording_done(hass)

    legacy_usage = "smarthub:smarthub_energy_sensor_daily_123456_11111"
    legacy_return = "smarthub:smarthub_energy_return_sensor_daily_123456_11111"
    main_usage = "smarthub:smarthub_energy_sensor_daily_123456_11111_main_1"
    main_return = "smarthub:smarthub_energy_return_sensor_daily_123456_11111_main_1"
    off_usage = "smarthub:smarthub_energy_sensor_daily_123456_11111_off_2"
    stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        dt_util.utc_from_timestamp(0),
        None,
        {legacy_usage, legacy_return, main_usage, main_return, off_usage},
        "hour",
        None,
        {"state", "sum"},
    )

    assert stats[legacy_usage][0]["sum"] == 10.0
    assert stats[legacy_usage][1]["sum"] == 11.0
    assert stats[off_usage][0]["sum"] == 10.0
    assert stats[main_usage][0]["sum"] == 2.0
    assert stats[main_usage][1]["sum"] == 5.0
    assert stats[legacy_return][0]["sum"] == 4.0
    assert stats[main_return][0]["sum"] == 4.0
    assert data["11111"][ENERGY_SENSOR_KEY] == 1
    assert data["11111_main_1"][ENERGY_SENSOR_KEY] == 3
    assert "11111_MAIN-1" not in data
    assert "11111_OFF-2" not in data


async def test_daily_fallback_when_monthly_usage_lists_are_empty(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_smarthub_api: AsyncMock,
) -> None:
    """Empty USAGE lists (not just a missing meters list) still sum DAILY points."""
    mock_smarthub_api.get_service_locations.return_value = [_location()]
    parsed_daily = mock_smarthub_api.parse_usage(_two_forward_payload())

    async def _get_energy_data(location=None, aggregation=None, start_datetime=None, **kwargs):
        if aggregation == Aggregation.MONTHLY:
            return {
                "meters": [
                    {"meter_id": "MAIN-1", "meter_name": "Main", "USAGE": [], "legacy_meter": False},
                    {"meter_id": "OFF-2", "meter_name": "Off Peak", "USAGE": [], "legacy_meter": True},
                ],
                "USAGE": [],
            }
        return parsed_daily

    mock_smarthub_api.get_energy_data.side_effect = _get_energy_data

    coordinator = SmartHubDataUpdateCoordinator(
        hass, api=mock_smarthub_api, update_interval=timedelta(minutes=720), config_entry=mock_config_entry
    )
    data = await coordinator._async_update_data()

    # Last FORWARD meter is the legacy entity; its month-to-date is the daily sum (10+1).
    assert data["11111"][ENERGY_SENSOR_KEY] == 11
    assert data["11111_main_1"][ENERGY_SENSOR_KEY] == 5


async def test_empty_startup_keeps_lookup_key_and_adds_later_meters(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_smarthub_api: AsyncMock,
) -> None:
    """A location-id sensor created with no data recovers, and new meters are added."""
    mock_smarthub_api.get_service_locations.return_value = [_location()]
    phase = {"have_data": False}
    parsed = mock_smarthub_api.parse_usage(_two_forward_payload())

    async def _get_energy_data(location=None, aggregation=None, start_datetime=None, **kwargs):
        if not phase["have_data"]:
            return {}
        return parsed

    mock_smarthub_api.get_energy_data.side_effect = _get_energy_data

    coordinator = SmartHubDataUpdateCoordinator(
        hass, api=mock_smarthub_api, update_interval=timedelta(minutes=720), config_entry=mock_config_entry
    )
    empty = await coordinator._async_update_data()
    assert set(empty) == {"11111"}
    assert empty["11111"][ENERGY_SENSOR_KEY] == 0

    added = []

    def _add_entities(entities, update_before_add=False):
        added.extend(entities)

    coordinator.data = empty
    coordinator.last_update_success = True
    mock_config_entry.runtime_data = coordinator
    await async_setup_sensor(hass, mock_config_entry, _add_entities)

    assert len(added) == 1
    assert added[0].unique_id == f"{mock_config_entry.unique_id}_11111_energy"
    assert added[0]._entity_key == "11111"

    phase["have_data"] = True
    populated = await coordinator._async_update_data()
    coordinator.async_set_updated_data(populated)
    await hass.async_block_till_done()

    assert len(added) == 2
    assert added[0].native_value == 1
    assert added[0].unique_id == f"{mock_config_entry.unique_id}_11111_energy"
    extra_ids = {entity.unique_id for entity in added[1:]}
    assert extra_ids == {f"{mock_config_entry.unique_id}_11111_main_1_energy"}
    assert added[1]._entity_key == "11111_main_1"
    assert added[1].native_value == 3


def test_fill_empty_usage_from_daily_keeps_monthly_readings():
    """Only the empty meter is replaced with its own daily points."""
    monthly = [
        {"meter_id": "MAIN-1", "USAGE": [{"consumption": 40}], "legacy_meter": False, "meter_name": "Main"},
        {"meter_id": "OFF-2", "USAGE": [], "legacy_meter": True, "meter_name": "Off Peak"},
    ]
    daily = [
        {"meter_id": "MAIN-1", "USAGE": [{"consumption": 5}, {"consumption": 6}]},
        {"meter_id": "OFF-2", "USAGE": [{"consumption": 10}, {"consumption": 1}], "meter_name": "daily name"},
    ]

    filled = _fill_empty_usage_from_daily(monthly, daily)

    assert filled[0] == (monthly[0], False)
    assert filled[1][1] is True
    assert [point["consumption"] for point in filled[1][0]["USAGE"]] == [10, 1]
    assert filled[1][0]["legacy_meter"] is True
    assert filled[1][0]["meter_name"] == "Off Peak"
    # The monthly object for the populated meter is left as it was.
    assert monthly[0]["USAGE"] == [{"consumption": 40}]


async def test_daily_fallback_for_individual_empty_meter(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_smarthub_api: AsyncMock,
) -> None:
    """A meter with monthly readings must not keep an empty sibling at zero."""
    mock_smarthub_api.get_service_locations.return_value = [_location()]
    month_start = datetime(2026, 11, 1, tzinfo=timezone.utc)
    next_day = datetime(2026, 11, 2, tzinfo=timezone.utc)
    monthly = {
        "meters": [
            {
                "meter_id": "MAIN-1",
                "meter_name": "Main",
                "USAGE": [{"reading_time": month_start, "consumption": 40}],
                "legacy_meter": False,
            },
            {
                "meter_id": "OFF-2",
                "meter_name": "Off Peak",
                "USAGE": [],
                "legacy_meter": True,
            },
        ],
        "USAGE": [{"reading_time": month_start, "consumption": 40}],
    }
    daily = {
        "meters": [
            {
                "meter_id": "MAIN-1",
                "meter_name": "Main",
                "USAGE": [
                    {"reading_time": month_start, "consumption": 5},
                    {"reading_time": next_day, "consumption": 6},
                ],
                "legacy_meter": False,
            },
            {
                "meter_id": "OFF-2",
                "meter_name": "Off Peak",
                "USAGE": [
                    {"reading_time": month_start, "consumption": 10},
                    {"reading_time": next_day, "consumption": 1},
                ],
                "legacy_meter": True,
            },
        ],
    }

    async def _get_energy_data(location=None, aggregation=None, start_datetime=None, **kwargs):
        if aggregation == Aggregation.MONTHLY:
            return monthly
        return daily

    mock_smarthub_api.get_energy_data.side_effect = _get_energy_data
    coordinator = SmartHubDataUpdateCoordinator(
        hass, api=mock_smarthub_api, update_interval=timedelta(minutes=720), config_entry=mock_config_entry
    )
    data = await coordinator._async_update_data()

    # MAIN keeps the monthly reading (40), not the daily sum (11).
    assert data["11111_main_1"][ENERGY_SENSOR_KEY] == 40
    # OFF had no monthly points, so its month-to-date is the daily sum.
    assert data["11111"][ENERGY_SENSOR_KEY] == 11


async def test_colliding_meter_ids_do_not_share_statistics(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_smarthub_api: AsyncMock,
) -> None:
    """A-B and A B must get distinct statistic ids, entity keys, and unique ids."""
    mock_smarthub_api.get_service_locations.return_value = [_location()]
    first = datetime(2026, 11, 1, tzinfo=timezone.utc)
    second = datetime(2026, 11, 2, tzinfo=timezone.utc)
    mock_smarthub_api.get_energy_data.return_value = {
        "meters": [
            {
                "meter_id": "A-B",
                "meter_name": "Hyphen",
                "USAGE": [
                    {"reading_time": first, "consumption": 2},
                    {"reading_time": second, "consumption": 3},
                ],
                "USAGE_RETURN": [{"reading_time": first, "consumption": 4}],
                "legacy_meter": False,
            },
            {
                "meter_id": "A B",
                "meter_name": "Space",
                "USAGE": [
                    {"reading_time": first, "consumption": 10},
                    {"reading_time": second, "consumption": 1},
                ],
                "USAGE_RETURN": [{"reading_time": first, "consumption": 7}],
                "legacy_meter": True,
            },
        ],
    }
    fragments = assign_unique_meter_fragments(["A-B", "A B"])
    assert fragments["A-B"] != fragments["A B"]
    assert "a_b" in fragments.values()

    coordinator = SmartHubDataUpdateCoordinator(
        hass, api=mock_smarthub_api, update_interval=timedelta(minutes=720), config_entry=mock_config_entry
    )
    data = await coordinator._async_update_data()
    await async_wait_recording_done(hass)

    hyphen = f"smarthub:smarthub_energy_sensor_daily_123456_11111_{fragments['A-B']}"
    space = f"smarthub:smarthub_energy_sensor_daily_123456_11111_{fragments['A B']}"
    hyphen_return = f"smarthub:smarthub_energy_return_sensor_daily_123456_11111_{fragments['A-B']}"
    space_return = f"smarthub:smarthub_energy_return_sensor_daily_123456_11111_{fragments['A B']}"
    legacy = "smarthub:smarthub_energy_sensor_daily_123456_11111"
    legacy_return = "smarthub:smarthub_energy_return_sensor_daily_123456_11111"
    bare = "smarthub:smarthub_energy_sensor_daily_123456_11111_a_b"
    stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        dt_util.utc_from_timestamp(0),
        None,
        {hyphen, space, hyphen_return, space_return, legacy, legacy_return, bare},
        "hour",
        None,
        {"state", "sum"},
    )

    assert stats[hyphen][0]["sum"] == 2
    assert stats[hyphen][1]["sum"] == 5
    assert stats[space][0]["sum"] == 10
    assert stats[space][1]["sum"] == 11
    assert stats[legacy][0]["sum"] == 10
    assert stats[legacy][1]["sum"] == 11
    assert stats[hyphen_return][0]["sum"] == 4
    assert stats[space_return][0]["sum"] == 7
    assert stats[legacy_return][0]["sum"] == 7
    # The unsuffixed id belongs to whichever meter claimed it first. It is not
    # a third series that mixes both meters.
    assert bare in {space, hyphen}

    assert data["11111"][ENERGY_SENSOR_KEY] == 1
    assert data[f"11111_{fragments['A-B']}"][ENERGY_SENSOR_KEY] == 3
    assert "11111_a_b" not in data

    added = []
    coordinator.data = data
    coordinator.last_update_success = True
    mock_config_entry.runtime_data = coordinator
    await async_setup_sensor(hass, mock_config_entry, lambda entities, update_before_add=False: added.extend(entities))
    unique_ids = {entity.unique_id for entity in added}
    assert unique_ids == {
        f"{mock_config_entry.unique_id}_11111_energy",
        f"{mock_config_entry.unique_id}_11111_{fragments['A-B']}_energy",
    }


def _statistic_metadata(statistic_id: str) -> StatisticMetaData:
    return StatisticMetaData(
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        name=statistic_id,
        source=DOMAIN,
        statistic_id=statistic_id,
        unit_class=EnergyConverter.UNIT_CLASS,
        unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    )


def _is_wide_window(start_datetime) -> bool:
    if start_datetime is None:
        return False
    if start_datetime.tzinfo is None:
        start_datetime = start_datetime.astimezone()
    age = datetime.now(timezone.utc) - start_datetime.astimezone(timezone.utc)
    return age > timedelta(days=45)


async def test_new_meter_imports_full_history_without_rewriting_existing(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_smarthub_api: AsyncMock,
) -> None:
    """Legacy statistics must not shorten history for a meter that has none of its own.

    The meter that already has statistics stays on the short window, so older
    points from the backfill are not written over it.
    """
    mock_smarthub_api.get_service_locations.return_value = [_location()]
    # Midnight keeps both the hourly and daily statistic periods aligned.
    now = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    legacy_start = now - timedelta(days=5)
    recent_point = now - timedelta(days=1)
    old_point = now - timedelta(days=40)

    async def _seed(statistic_id: str) -> None:
        async_add_external_statistics(
            hass,
            _statistic_metadata(statistic_id),
            [StatisticData(start=legacy_start, state=5, sum=100)],
        )

    for suffix in ("", "_daily"):
        await _seed(f"smarthub:smarthub_energy_sensor{suffix}_123456_11111")
        await _seed(f"smarthub:smarthub_energy_sensor{suffix}_123456_11111_off_2")
    await async_wait_recording_done(hass)

    def _meters(include_old: bool) -> dict:
        # The short window still repeats the latest stored reading. The older
        # point exists only in the full-history response.
        off_usage = [
            {"reading_time": legacy_start, "consumption": 5},
            {"reading_time": recent_point, "consumption": 2},
        ]
        main_usage = [{"reading_time": recent_point, "consumption": 4}]
        if include_old:
            off_usage.insert(0, {"reading_time": old_point, "consumption": 40})
            main_usage.insert(0, {"reading_time": old_point, "consumption": 50})
        return {
            "meters": [
                {"meter_id": "MAIN-1", "meter_name": "Main", "USAGE": main_usage, "legacy_meter": False},
                {"meter_id": "OFF-2", "meter_name": "Off Peak", "USAGE": off_usage, "legacy_meter": True},
            ]
        }

    calls = []

    async def _get_energy_data(location=None, aggregation=None, start_datetime=None, **kwargs):
        wide = _is_wide_window(start_datetime)
        calls.append({"aggregation": aggregation, "wide": wide})
        return _meters(include_old=wide)

    mock_smarthub_api.get_energy_data.side_effect = _get_energy_data
    coordinator = SmartHubDataUpdateCoordinator(
        hass, api=mock_smarthub_api, update_interval=timedelta(minutes=720), config_entry=mock_config_entry
    )
    await coordinator._async_update_data()
    await async_wait_recording_done(hass)

    stat_calls = [call for call in calls if call["aggregation"] in (Aggregation.HOURLY, Aggregation.DAILY)]
    assert len([call for call in stat_calls if call["wide"]]) == 2
    assert len([call for call in stat_calls if not call["wide"]]) == 2

    async def _load(statistic_ids: set[str]):
        return await get_instance(hass).async_add_executor_job(
            statistics_during_period,
            hass,
            dt_util.utc_from_timestamp(0),
            None,
            statistic_ids,
            "hour",
            None,
            {"state", "sum"},
        )

    def _starts(rows) -> list[datetime]:
        starts = []
        for row in rows:
            start = row["start"]
            if isinstance(start, (int, float)):
                start = datetime.fromtimestamp(start, tz=timezone.utc)
            elif start.tzinfo is None:
                start = start.replace(tzinfo=timezone.utc)
            else:
                start = start.astimezone(timezone.utc)
            starts.append(start)
        return starts

    daily_legacy = "smarthub:smarthub_energy_sensor_daily_123456_11111"
    daily_off = "smarthub:smarthub_energy_sensor_daily_123456_11111_off_2"
    daily_main = "smarthub:smarthub_energy_sensor_daily_123456_11111_main_1"
    hourly_off = "smarthub:smarthub_energy_sensor_123456_11111_off_2"
    hourly_main = "smarthub:smarthub_energy_sensor_123456_11111_main_1"
    stats = await _load({daily_legacy, daily_off, daily_main, hourly_off, hourly_main})

    def _close(start: datetime, target: datetime) -> bool:
        return abs((start - target).total_seconds()) < 1

    for existing in (daily_legacy, daily_off, hourly_off):
        assert stats[existing][-1]["sum"] == 102
        assert not any(_close(start, old_point) for start in _starts(stats[existing]))
    for created in (daily_main, hourly_main):
        assert stats[created][0]["sum"] == 50
        assert stats[created][-1]["sum"] == 54
        assert any(_close(start, old_point) for start in _starts(stats[created]))

    calls.clear()
    await coordinator._async_update_data()
    await async_wait_recording_done(hass)
    second_stat_calls = [call for call in calls if call["aggregation"] in (Aggregation.HOURLY, Aggregation.DAILY)]
    assert [call for call in second_stat_calls if call["wide"]] == []

    again = await _load({daily_legacy, daily_off, daily_main, hourly_off, hourly_main})
    assert again[daily_legacy][-1]["sum"] == 102
    assert again[daily_off][-1]["sum"] == 102
    assert again[daily_main][-1]["sum"] == 54
    assert again[hourly_main][-1]["sum"] == 54
    assert not any(_close(start, old_point) for start in _starts(again[daily_off]))


def _reading(start: datetime, consumption: float) -> dict:
    return {"reading_time": start, "consumption": consumption}


async def test_return_reading_is_not_skipped_when_consumption_has_that_timestamp(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_smarthub_api: AsyncMock,
) -> None:
    """Export data that shows up after consumption for the same hour is stored."""
    mock_smarthub_api.get_service_locations.return_value = [_location()]
    first = datetime(2025, 11, 3, 0, 0, tzinfo=timezone.utc)
    second = datetime(2025, 11, 3, 1, 0, tzinfo=timezone.utc)
    phase = {"with_return": False}

    async def _get_energy_data(location=None, aggregation=None, start_datetime=None, **kwargs):
        meter = {
            "meter_id": "MAIN-1",
            "meter_name": "Main",
            "USAGE": [_reading(first, 10), _reading(second, 1)],
            "legacy_meter": True,
        }
        if phase["with_return"]:
            meter["USAGE_RETURN"] = [_reading(second, 4)]
        return {"meters": [meter]}

    mock_smarthub_api.get_energy_data.side_effect = _get_energy_data
    coordinator = SmartHubDataUpdateCoordinator(
        hass, api=mock_smarthub_api, update_interval=timedelta(minutes=720), config_entry=mock_config_entry
    )
    await coordinator._async_update_data()
    await async_wait_recording_done(hass)

    phase["with_return"] = True
    await coordinator._async_update_data()
    await async_wait_recording_done(hass)

    consumption_id = "smarthub:smarthub_energy_sensor_daily_123456_11111_main_1"
    return_id = "smarthub:smarthub_energy_return_sensor_daily_123456_11111_main_1"
    legacy_return = "smarthub:smarthub_energy_return_sensor_daily_123456_11111"
    stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        dt_util.utc_from_timestamp(0),
        None,
        {consumption_id, return_id, legacy_return},
        "hour",
        None,
        {"state", "sum"},
    )
    assert stats[consumption_id][0]["sum"] == 10
    assert stats[consumption_id][-1]["sum"] == 11
    assert stats[return_id][-1]["state"] == 4
    assert stats[return_id][-1]["sum"] == 4
    assert stats[legacy_return][-1]["sum"] == 4


async def test_overlap_rewrites_a_corrected_reading_without_double_counting(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_smarthub_api: AsyncMock,
) -> None:
    """A utility correction inside the overlap replaces the stored sum."""
    mock_smarthub_api.get_service_locations.return_value = [_location()]
    now = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    older = now - timedelta(days=10)
    corrected_at = now - timedelta(days=1)

    async def _seed(statistic_id: str) -> None:
        async_add_external_statistics(
            hass,
            _statistic_metadata(statistic_id),
            [
                StatisticData(start=older, state=100, sum=100),
                StatisticData(start=corrected_at, state=4, sum=104),
            ],
        )

    for suffix in ("", "_daily"):
        await _seed(f"smarthub:smarthub_energy_sensor{suffix}_123456_11111")
        await _seed(f"smarthub:smarthub_energy_sensor{suffix}_123456_11111_off_2")
    await async_wait_recording_done(hass)

    async def _get_energy_data(location=None, aggregation=None, start_datetime=None, **kwargs):
        return {
            "meters": [{
                "meter_id": "OFF-2",
                "meter_name": "Off Peak",
                "USAGE": [_reading(corrected_at, 9)],
                "legacy_meter": True,
            }]
        }

    mock_smarthub_api.get_energy_data.side_effect = _get_energy_data
    coordinator = SmartHubDataUpdateCoordinator(
        hass, api=mock_smarthub_api, update_interval=timedelta(minutes=720), config_entry=mock_config_entry
    )
    await coordinator._async_update_data()
    await async_wait_recording_done(hass)

    daily_off = "smarthub:smarthub_energy_sensor_daily_123456_11111_off_2"
    hourly_off = "smarthub:smarthub_energy_sensor_123456_11111_off_2"
    stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        dt_util.utc_from_timestamp(0),
        None,
        {daily_off, hourly_off},
        "hour",
        None,
        {"state", "sum"},
    )
    for statistic_id in (daily_off, hourly_off):
        assert stats[statistic_id][0]["sum"] == 100
        assert stats[statistic_id][0]["state"] == 100
        assert stats[statistic_id][-1]["state"] == 9
        assert stats[statistic_id][-1]["sum"] == 109


async def test_meter_fragment_stays_when_a_colliding_meter_appears(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_smarthub_api: AsyncMock,
) -> None:
    """A-B keeps a_b after A B appears, and still keeps it after a reload."""
    mock_smarthub_api.get_service_locations.return_value = [_location()]
    hour = datetime(2025, 11, 4, 0, 0, tzinfo=timezone.utc)
    phase = {"both": False}

    async def _get_energy_data(location=None, aggregation=None, start_datetime=None, **kwargs):
        meters = [{
            "meter_id": "A-B",
            "meter_name": "Hyphen",
            "USAGE": [_reading(hour, 2)],
            "legacy_meter": not phase["both"],
        }]
        if phase["both"]:
            meters.append({
                "meter_id": "A B",
                "meter_name": "Space",
                "USAGE": [_reading(hour, 10)],
                "legacy_meter": True,
            })
        return {"meters": meters}

    mock_smarthub_api.get_energy_data.side_effect = _get_energy_data
    coordinator = SmartHubDataUpdateCoordinator(
        hass, api=mock_smarthub_api, update_interval=timedelta(minutes=720), config_entry=mock_config_entry
    )
    await coordinator._async_update_data()
    await async_wait_recording_done(hass)
    assert coordinator._meter_fragments["11111:A-B"] == "a_b"

    phase["both"] = True
    await coordinator._async_update_data()
    await async_wait_recording_done(hass)
    assert coordinator._meter_fragments["11111:A-B"] == "a_b"
    space_fragment = coordinator._meter_fragments["11111:A B"]
    assert space_fragment != "a_b"
    assert space_fragment.startswith("a_b_")

    original = "smarthub:smarthub_energy_sensor_daily_123456_11111_a_b"
    space_id = f"smarthub:smarthub_energy_sensor_daily_123456_11111_{space_fragment}"
    stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        dt_util.utc_from_timestamp(0),
        None,
        {original, space_id},
        "hour",
        None,
        {"state", "sum"},
    )
    assert stats[original][-1]["sum"] == 2
    assert stats[space_id][-1]["sum"] == 10

    reloaded = SmartHubDataUpdateCoordinator(
        hass, api=mock_smarthub_api, update_interval=timedelta(minutes=720), config_entry=mock_config_entry
    )
    await reloaded._async_load_fragments()
    assert reloaded._meter_fragments["11111:A-B"] == "a_b"
    assert reloaded._meter_fragments["11111:A B"] == space_fragment


def _series_id(kind: str, fragment: str | None, suffix: str) -> str:
    statistic_id = f"smarthub:{kind}{suffix}_123456_11111"
    if fragment:
        statistic_id = f"{statistic_id}_{fragment}"
    return statistic_id


def _stat_points(rows: list[tuple[datetime, float, float]]) -> list[StatisticData]:
    return [
        StatisticData(start=start, state=state, sum=total)
        for start, state, total in rows
    ]


async def _seed_statistic(hass: HomeAssistant, statistic_id: str, points: list[StatisticData]) -> None:
    async_add_external_statistics(hass, _statistic_metadata(statistic_id), points)


async def _load_statistics(hass: HomeAssistant, statistic_ids: set[str]) -> dict:
    stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        dt_util.utc_from_timestamp(0),
        None,
        statistic_ids,
        "hour",
        None,
        {"state", "sum"},
    )
    return stats or {}


def _row_start(row) -> datetime:
    start = row["start"]
    if isinstance(start, (int, float)):
        return datetime.fromtimestamp(float(start), tz=timezone.utc)
    if start.tzinfo is None:
        return start.replace(tzinfo=timezone.utc)
    return start.astimezone(timezone.utc)


def _row_near(rows, target: datetime):
    for row in rows:
        if abs((_row_start(row) - target).total_seconds()) < 1:
            return row
    raise AssertionError(f"no statistic at {target}")


async def test_omitted_overlap_hour_does_not_pull_the_sum_backward(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_smarthub_api: AsyncMock,
) -> None:
    """A stored hour SmartHub leaves out of the overlap must stay in the sum.

    History ends at 110 kWh. The replay omits an hour that already contributed
    2 kWh, which used to rebuild the total as 108 kWh. Consumption and return
    are both covered, on the legacy meter and on a second meter.
    """
    mock_smarthub_api.get_service_locations.return_value = [_location()]
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    base = now - timedelta(days=10)
    hour_a = now - timedelta(hours=30)
    hour_b = now - timedelta(hours=29)
    hour_c = now - timedelta(hours=28)

    # state, then the cumulative sum after that hour.
    off_usage = [(base, 100, 100), (hour_a, 6, 106), (hour_b, 2, 108), (hour_c, 2, 110)]
    off_return = [(base, 30, 30), (hour_a, 4, 34), (hour_b, 2, 36), (hour_c, 4, 40)]
    main_usage = [(base, 20, 20), (hour_a, 5, 25), (hour_b, 3, 28), (hour_c, 2, 30)]
    main_return = [(base, 1, 1), (hour_a, 1, 2), (hour_b, 2, 4), (hour_c, 1, 5)]

    seeded = {
        ("smarthub_energy_sensor", "off_2"): off_usage,
        ("smarthub_energy_sensor", None): off_usage,
        ("smarthub_energy_return_sensor", "off_2"): off_return,
        ("smarthub_energy_return_sensor", None): off_return,
        ("smarthub_energy_sensor", "main_1"): main_usage,
        ("smarthub_energy_return_sensor", "main_1"): main_return,
    }
    for (kind, fragment), points in seeded.items():
        for suffix in ("", "_daily"):
            await _seed_statistic(
                hass, _series_id(kind, fragment, suffix), _stat_points(points)
            )
    await async_wait_recording_done(hass)

    def _present(points):
        # Drop the middle hour. Its energy is already in the stored sum.
        return [_reading(start, state) for start, state, _total in points if start != hour_b]

    async def _get_energy_data(location=None, aggregation=None, start_datetime=None, **kwargs):
        return {
            "meters": [
                {
                    "meter_id": "MAIN-1",
                    "meter_name": "Main",
                    "USAGE": _present(main_usage),
                    "USAGE_RETURN": _present(main_return),
                    "legacy_meter": False,
                },
                {
                    "meter_id": "OFF-2",
                    "meter_name": "Off Peak",
                    "USAGE": _present(off_usage),
                    "USAGE_RETURN": _present(off_return),
                    "legacy_meter": True,
                },
            ]
        }

    mock_smarthub_api.get_energy_data.side_effect = _get_energy_data
    coordinator = SmartHubDataUpdateCoordinator(
        hass, api=mock_smarthub_api, update_interval=timedelta(minutes=720), config_entry=mock_config_entry
    )
    await coordinator._async_update_data()
    await async_wait_recording_done(hass)

    expected = {
        ("smarthub_energy_sensor", "off_2"): (hour_b, 2, 108, 110),
        ("smarthub_energy_sensor", None): (hour_b, 2, 108, 110),
        ("smarthub_energy_return_sensor", "off_2"): (hour_b, 2, 36, 40),
        ("smarthub_energy_return_sensor", None): (hour_b, 2, 36, 40),
        ("smarthub_energy_sensor", "main_1"): (hour_b, 3, 28, 30),
        ("smarthub_energy_return_sensor", "main_1"): (hour_b, 2, 4, 5),
    }
    ids = {
        _series_id(kind, fragment, suffix)
        for kind, fragment in expected
        for suffix in ("", "_daily")
    }
    stats = await _load_statistics(hass, ids)
    for (kind, fragment), (omitted_at, omitted_state, omitted_sum, final_sum) in expected.items():
        for suffix in ("", "_daily"):
            statistic_id = _series_id(kind, fragment, suffix)
            rows = stats[statistic_id]
            omitted = _row_near(rows, omitted_at)
            latest = max(rows, key=_row_start)
            assert omitted["state"] == omitted_state
            assert omitted["sum"] == omitted_sum
            assert latest["state"] == _row_near(rows, hour_c)["state"]
            assert latest["sum"] == final_sum
            assert _row_near(rows, hour_c)["sum"] == final_sum
            assert final_sum >= omitted_sum


async def test_reading_after_lookback_gap_continues_from_last_sum(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_smarthub_api: AsyncMock,
) -> None:
    """The next reading after a gap longer than the lookback keeps the old total.

    The stored consumption sum is 120 kWh. One hundred days later SmartHub
    sends 10 kWh. Starting over at zero used to publish 10 kWh instead of 130.
    Return/export uses the same rule, including a meter that is not the legacy one.
    """
    mock_smarthub_api.get_service_locations.return_value = [_location()]
    now = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    last = now - timedelta(days=100)
    new = now

    off_usage = [(last, 20, 120)]
    off_return = [(last, 4, 50)]
    main_usage = [(last, 10, 80)]
    main_return = [(last, 1, 9)]
    seeded = {
        ("smarthub_energy_sensor", "off_2"): off_usage,
        ("smarthub_energy_sensor", None): off_usage,
        ("smarthub_energy_return_sensor", "off_2"): off_return,
        ("smarthub_energy_return_sensor", None): off_return,
        ("smarthub_energy_sensor", "main_1"): main_usage,
        ("smarthub_energy_return_sensor", "main_1"): main_return,
    }
    for (kind, fragment), points in seeded.items():
        for suffix in ("", "_daily"):
            await _seed_statistic(
                hass, _series_id(kind, fragment, suffix), _stat_points(points)
            )
    await async_wait_recording_done(hass)

    async def _get_energy_data(location=None, aggregation=None, start_datetime=None, **kwargs):
        return {
            "meters": [
                {
                    "meter_id": "MAIN-1",
                    "meter_name": "Main",
                    "USAGE": [_reading(new, 10)],
                    "USAGE_RETURN": [_reading(new, 1)],
                    "legacy_meter": False,
                },
                {
                    "meter_id": "OFF-2",
                    "meter_name": "Off Peak",
                    "USAGE": [_reading(new, 10)],
                    "USAGE_RETURN": [_reading(new, 7)],
                    "legacy_meter": True,
                },
            ]
        }

    mock_smarthub_api.get_energy_data.side_effect = _get_energy_data
    coordinator = SmartHubDataUpdateCoordinator(
        hass, api=mock_smarthub_api, update_interval=timedelta(minutes=720), config_entry=mock_config_entry
    )
    await coordinator._async_update_data()
    await async_wait_recording_done(hass)

    # Old sum, new state, new sum. The new sum is the old total plus the new reading.
    expected = {
        ("smarthub_energy_sensor", "off_2"): (120, 10, 130),
        ("smarthub_energy_sensor", None): (120, 10, 130),
        ("smarthub_energy_return_sensor", "off_2"): (50, 7, 57),
        ("smarthub_energy_return_sensor", None): (50, 7, 57),
        ("smarthub_energy_sensor", "main_1"): (80, 10, 90),
        ("smarthub_energy_return_sensor", "main_1"): (9, 1, 10),
    }
    ids = {
        _series_id(kind, fragment, suffix)
        for kind, fragment in expected
        for suffix in ("", "_daily")
    }
    stats = await _load_statistics(hass, ids)
    for (kind, fragment), (old_sum, new_state, new_sum) in expected.items():
        for suffix in ("", "_daily"):
            statistic_id = _series_id(kind, fragment, suffix)
            rows = sorted(stats[statistic_id], key=_row_start)
            assert rows[0]["sum"] == old_sum
            assert _row_near(rows, last)["sum"] == old_sum
            assert rows[-1]["state"] == new_state
            assert rows[-1]["sum"] == new_sum
            assert new_sum >= old_sum


async def test_late_reading_before_saved_hour_after_long_gap_keeps_prior_sum(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_smarthub_api: AsyncMock,
) -> None:
    """A late hour just before the first saved hour after a long gap keeps the old total.

    The stored consumption sum is 120 kWh. After a gap longer than the lookback,
    one hour of 3 kWh is already saved (sum 123). A 2 kWh reading then arrives
    for the hour just before that saved hour. Restarting the baseline at zero
    rewrites the total as 5 kWh. It must become 125 kWh, and no sum may move
    backward. Return/export uses its own cursor, including on a non-legacy meter.
    """
    mock_smarthub_api.get_service_locations.return_value = [_location()]
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    saved = now - timedelta(hours=2)
    late = saved - timedelta(hours=1)
    # The prior sum has to sit outside the lookback that starts at the late hour,
    # or the existing "row before first" path would already keep it.
    prior = late - timedelta(days=HISTORICAL_IMPORT_DAYS + _STATISTIC_OVERLAP.days + 1)
    assert late - prior > timedelta(days=HISTORICAL_IMPORT_DAYS + _STATISTIC_OVERLAP.days)

    off_usage = [(prior, 20, 120), (saved, 3, 123)]
    off_return = [(prior, 4, 40), (saved, 1, 41)]
    main_usage = [(prior, 20, 120), (saved, 3, 123)]
    main_return = [(prior, 4, 40), (saved, 1, 41)]
    seeded = {
        ("smarthub_energy_sensor", "off_2"): off_usage,
        ("smarthub_energy_sensor", None): off_usage,
        ("smarthub_energy_return_sensor", "off_2"): off_return,
        ("smarthub_energy_return_sensor", None): off_return,
        ("smarthub_energy_sensor", "main_1"): main_usage,
        ("smarthub_energy_return_sensor", "main_1"): main_return,
    }
    for (kind, fragment), points in seeded.items():
        for suffix in ("", "_daily"):
            await _seed_statistic(
                hass, _series_id(kind, fragment, suffix), _stat_points(points)
            )
    await async_wait_recording_done(hass)

    async def _get_energy_data(location=None, aggregation=None, start_datetime=None, **kwargs):
        return {
            "meters": [
                {
                    "meter_id": "MAIN-1",
                    "meter_name": "Main",
                    "USAGE": [_reading(late, 2), _reading(saved, 3)],
                    "USAGE_RETURN": [_reading(late, 2), _reading(saved, 1)],
                    "legacy_meter": False,
                },
                {
                    "meter_id": "OFF-2",
                    "meter_name": "Off Peak",
                    "USAGE": [_reading(late, 2), _reading(saved, 3)],
                    "USAGE_RETURN": [_reading(late, 2), _reading(saved, 1)],
                    "legacy_meter": True,
                },
            ]
        }

    mock_smarthub_api.get_energy_data.side_effect = _get_energy_data
    coordinator = SmartHubDataUpdateCoordinator(
        hass, api=mock_smarthub_api, update_interval=timedelta(minutes=720), config_entry=mock_config_entry
    )
    await coordinator._async_update_data()
    await async_wait_recording_done(hass)

    # prior sum, late state, late sum, saved state, saved sum.
    # Consumption is 120 + 2 + 3 = 125. Return stays on its own totals.
    expected = {
        ("smarthub_energy_sensor", "off_2"): (120, 2, 122, 3, 125),
        ("smarthub_energy_sensor", None): (120, 2, 122, 3, 125),
        ("smarthub_energy_sensor", "main_1"): (120, 2, 122, 3, 125),
        ("smarthub_energy_return_sensor", "off_2"): (40, 2, 42, 1, 43),
        ("smarthub_energy_return_sensor", None): (40, 2, 42, 1, 43),
        ("smarthub_energy_return_sensor", "main_1"): (40, 2, 42, 1, 43),
    }
    ids = {
        _series_id(kind, fragment, suffix)
        for kind, fragment in expected
        for suffix in ("", "_daily")
    }
    stats = await _load_statistics(hass, ids)
    for (kind, fragment), (prior_sum, late_state, late_sum, saved_state, saved_sum) in expected.items():
        for suffix in ("", "_daily"):
            statistic_id = _series_id(kind, fragment, suffix)
            rows = sorted(stats[statistic_id], key=_row_start)
            assert len(rows) == 3
            assert _row_near(rows, prior)["sum"] == prior_sum
            late_row = _row_near(rows, late)
            saved_row = _row_near(rows, saved)
            assert late_row["state"] == late_state
            assert late_row["sum"] == late_sum
            assert saved_row["state"] == saved_state
            assert saved_row["sum"] == saved_sum
            assert rows[-1]["sum"] == saved_sum
            sums = [row["sum"] for row in rows]
            for previous, current in zip(sums, sums[1:]):
                assert current >= previous


async def test_late_reading_after_long_gap_keeps_an_omitted_saved_hour(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_smarthub_api: AsyncMock,
) -> None:
    """The saved hour stays in the sum when the late response does not repeat it.

    Same 120 kWh gap as the late-reading case. SmartHub sends only the new
    2 kWh hour. Dropping the stored 3 kWh hour would leave the total at 122
    or 123 instead of 125.
    """
    mock_smarthub_api.get_service_locations.return_value = [_location()]
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    saved = now - timedelta(hours=2)
    late = saved - timedelta(hours=1)
    prior = late - timedelta(days=HISTORICAL_IMPORT_DAYS + _STATISTIC_OVERLAP.days + 1)
    points = [(prior, 20, 120), (saved, 3, 123)]
    for suffix in ("", "_daily"):
        await _seed_statistic(
            hass, _series_id("smarthub_energy_sensor", None, suffix), _stat_points(points)
        )
        await _seed_statistic(
            hass, _series_id("smarthub_energy_sensor", "off_2", suffix), _stat_points(points)
        )
    await async_wait_recording_done(hass)

    async def _get_energy_data(location=None, aggregation=None, start_datetime=None, **kwargs):
        return {
            "meters": [{
                "meter_id": "OFF-2",
                "meter_name": "Off Peak",
                "USAGE": [_reading(late, 2)],
                "legacy_meter": True,
            }]
        }

    mock_smarthub_api.get_energy_data.side_effect = _get_energy_data
    coordinator = SmartHubDataUpdateCoordinator(
        hass, api=mock_smarthub_api, update_interval=timedelta(minutes=720), config_entry=mock_config_entry
    )
    await coordinator._async_update_data()
    await async_wait_recording_done(hass)

    ids = {
        _series_id("smarthub_energy_sensor", fragment, suffix)
        for fragment in (None, "off_2")
        for suffix in ("", "_daily")
    }
    stats = await _load_statistics(hass, ids)
    for statistic_id in ids:
        rows = sorted(stats[statistic_id], key=_row_start)
        assert _row_near(rows, prior)["sum"] == 120
        assert _row_near(rows, late)["state"] == 2
        assert _row_near(rows, late)["sum"] == 122
        assert _row_near(rows, saved)["state"] == 3
        assert _row_near(rows, saved)["sum"] == 125
        sums = [row["sum"] for row in rows]
        for previous, current in zip(sums, sums[1:]):
            assert current >= previous


async def test_late_reading_before_series_start_stays_at_zero_baseline(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_smarthub_api: AsyncMock,
) -> None:
    """A late hour before the first stored hour does not add that hour's sum twice.

    The series starts at a 3 kWh hour whose sum is 3. The hour just before it
    arrives late with 2 kWh. The total is 5. Continuing from the stored sum
    itself would publish 8.
    """
    mock_smarthub_api.get_service_locations.return_value = [_location()]
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    saved = now - timedelta(hours=2)
    late = saved - timedelta(hours=1)
    points = [(saved, 3, 3)]
    for suffix in ("", "_daily"):
        await _seed_statistic(
            hass, _series_id("smarthub_energy_sensor", None, suffix), _stat_points(points)
        )
        await _seed_statistic(
            hass, _series_id("smarthub_energy_sensor", "off_2", suffix), _stat_points(points)
        )
    await async_wait_recording_done(hass)

    async def _get_energy_data(location=None, aggregation=None, start_datetime=None, **kwargs):
        return {
            "meters": [{
                "meter_id": "OFF-2",
                "meter_name": "Off Peak",
                "USAGE": [_reading(late, 2), _reading(saved, 3)],
                "legacy_meter": True,
            }]
        }

    mock_smarthub_api.get_energy_data.side_effect = _get_energy_data
    coordinator = SmartHubDataUpdateCoordinator(
        hass, api=mock_smarthub_api, update_interval=timedelta(minutes=720), config_entry=mock_config_entry
    )
    await coordinator._async_update_data()
    await async_wait_recording_done(hass)

    ids = {
        _series_id("smarthub_energy_sensor", fragment, suffix)
        for fragment in (None, "off_2")
        for suffix in ("", "_daily")
    }
    stats = await _load_statistics(hass, ids)
    for statistic_id in ids:
        rows = sorted(stats[statistic_id], key=_row_start)
        assert len(rows) == 2
        assert _row_near(rows, late)["state"] == 2
        assert _row_near(rows, late)["sum"] == 2
        assert _row_near(rows, saved)["state"] == 3
        assert _row_near(rows, saved)["sum"] == 5
        assert rows[-1]["sum"] >= rows[0]["sum"]


async def test_late_reading_after_long_gap_uses_sum_before_the_first_saved_hour(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_smarthub_api: AsyncMock,
) -> None:
    """The baseline is the sum before the late hour, not the newest hour's sum.

    After the 120 kWh gap, 3 kWh and then 4 kWh are already saved (sums 123
    and 127). A 2 kWh hour arrives just before the 3 kWh hour. Continuing
    from the newest sum would publish 132. The total is 120 + 2 + 3 + 4 = 129.
    """
    mock_smarthub_api.get_service_locations.return_value = [_location()]
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    newest = now - timedelta(hours=2)
    saved = newest - timedelta(hours=1)
    late = saved - timedelta(hours=1)
    prior = late - timedelta(days=HISTORICAL_IMPORT_DAYS + _STATISTIC_OVERLAP.days + 1)
    points = [(prior, 20, 120), (saved, 3, 123), (newest, 4, 127)]
    for suffix in ("", "_daily"):
        await _seed_statistic(
            hass, _series_id("smarthub_energy_sensor", None, suffix), _stat_points(points)
        )
        await _seed_statistic(
            hass, _series_id("smarthub_energy_sensor", "off_2", suffix), _stat_points(points)
        )
    await async_wait_recording_done(hass)

    async def _get_energy_data(location=None, aggregation=None, start_datetime=None, **kwargs):
        return {
            "meters": [{
                "meter_id": "OFF-2",
                "meter_name": "Off Peak",
                "USAGE": [_reading(late, 2), _reading(saved, 3), _reading(newest, 4)],
                "legacy_meter": True,
            }]
        }

    mock_smarthub_api.get_energy_data.side_effect = _get_energy_data
    coordinator = SmartHubDataUpdateCoordinator(
        hass, api=mock_smarthub_api, update_interval=timedelta(minutes=720), config_entry=mock_config_entry
    )
    await coordinator._async_update_data()
    await async_wait_recording_done(hass)

    ids = {
        _series_id("smarthub_energy_sensor", fragment, suffix)
        for fragment in (None, "off_2")
        for suffix in ("", "_daily")
    }
    stats = await _load_statistics(hass, ids)
    for statistic_id in ids:
        rows = sorted(stats[statistic_id], key=_row_start)
        assert len(rows) == 4
        assert _row_near(rows, prior)["sum"] == 120
        assert _row_near(rows, late)["sum"] == 122
        assert _row_near(rows, saved)["sum"] == 125
        assert _row_near(rows, newest)["state"] == 4
        assert _row_near(rows, newest)["sum"] == 129
        sums = [row["sum"] for row in rows]
        for previous, current in zip(sums, sums[1:]):
            assert current >= previous


async def async_wait_recording_done(hass) -> None:
    """Async wait until recording is done."""
    await hass.async_block_till_done()
    get_instance(hass)._async_commit(dt_util.utcnow())
    await hass.async_block_till_done()
    await hass.async_add_executor_job(get_instance(hass).block_till_done)
    await hass.async_block_till_done()
