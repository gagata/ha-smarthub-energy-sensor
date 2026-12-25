"""Startup, multi-account and slow-report behaviour."""
import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.smarthub.api import Aggregation, SmartHubAPI, SmartHubLocation
from custom_components.smarthub.const import DOMAIN, MAX_PENDING_POLLS
from custom_components.smarthub.exceptions import SmartHubAuthenticationError, SmartHubConnectionError

API = "custom_components.smarthub.api.SmartHubAPI."


def loc(id, account="A1", description="Home"):
    return SmartHubLocation(id=id, service="electric", description=description, provider="Coop", account=account)


def usage(value):
    return {"USAGE": [{"reading_time": datetime(2026, 12, 1, tzinfo=timezone.utc), "consumption": value}]}


def make_entry(hass):
    entry = MockConfigEntry(domain=DOMAIN, title="SmartHub", unique_id=None, data={
        "email": "t@example.com", "password": "p", "account_id": "A1",
        "host": "t.smarthub.coop", "poll_interval": 360, "timezone": "UTC"})
    entry.add_to_hass(hass)
    return entry


def client():
    return SmartHubAPI(email="t@example.com", password="p", account_id="A1", timezone="UTC", mfa_totp="", host="t.smarthub.coop")


def session(responses):
    """Fake session answering each POST with the next response (or raising it)."""
    s = MagicMock()
    queue = list(responses)

    def post(url, headers=None, json=None):
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=MagicMock(status=200, json=AsyncMock(return_value=item)))
        cm.__aexit__ = AsyncMock(return_value=False)
        return cm

    s.post = MagicMock(side_effect=post)
    return s


async def test_setup_does_not_wait_for_usage(hass):
    """Setup finishes while usage is still loading; meters then appear one by one."""
    gate = asyncio.Event()

    async def energy(self, location, aggregation, start_datetime=None):
        if location.id == "2":
            await gate.wait()
        return usage(10 * int(location.id))

    entry = make_entry(hass)
    login = AsyncMock(return_value="t")
    with patch(API + "get_token", login), \
         patch(API + "get_service_locations", AsyncMock(return_value=[loc("1"), loc("2", "A2")])), \
         patch(API + "get_energy_data", energy):
        assert await asyncio.wait_for(hass.config_entries.async_setup(entry.entry_id), 10)
        assert entry.state is ConfigEntryState.LOADED

        def state(i):
            from homeassistant.helpers import entity_registry as er
            eid = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"None_{i}_energy")
            return hass.states.get(eid)

        for _ in range(200):
            if state(1).state == "10.0":
                break
            await asyncio.sleep(0.02)
        assert state(1).state == "10.0"
        assert state(2).state == "unavailable"
        gate.set()
        for _ in range(200):
            if state(2).state == "20.0":
                break
            await asyncio.sleep(0.02)
        assert state(2).state == "20.0"
        assert state(2).attributes["account_id"] == "A2"
        assert login.await_count == 1
        await hass.async_block_till_done(wait_background_tasks=True)
        assert entry.runtime_data.update_interval is not None
        assert entry.runtime_data._unsub_refresh is not None  # next poll is scheduled
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_unload_cancels_loading(hass):
    never = asyncio.Event()

    async def energy(self, **kwargs):
        await never.wait()

    entry = make_entry(hass)
    with patch(API + "get_token", AsyncMock()), \
         patch(API + "get_service_locations", AsyncMock(return_value=[loc("1")])), \
         patch(API + "get_energy_data", energy):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await asyncio.sleep(0.05)
        assert await asyncio.wait_for(hass.config_entries.async_unload(entry.entry_id), 10)
        assert entry.state is ConfigEntryState.NOT_LOADED


@pytest.mark.parametrize(("error", "state"), [
    (SmartHubConnectionError("down"), ConfigEntryState.SETUP_RETRY),
    (SmartHubAuthenticationError("bad"), ConfigEntryState.SETUP_ERROR),
])
async def test_setup_failure_state(hass, error, state):
    entry = make_entry(hass)
    with patch(API + "get_token", AsyncMock(side_effect=error)):
        await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is state


async def test_bad_and_slow_locations_are_isolated(hass):
    """A slow or failing location keeps its old value and the rest still update."""
    from datetime import timedelta
    from custom_components.smarthub.sensor import SmartHubDataUpdateCoordinator
    answers = {"1": usage(1), "2": usage(2), "3": usage(3)}

    async def energy(location, aggregation, start_datetime=None):
        a = answers[location.id]
        if isinstance(a, Exception):
            raise a
        return a

    api = MagicMock(timezone="UTC", get_energy_data=energy,
                    get_service_locations=AsyncMock(return_value=[loc("1"), loc("2"), loc("3")]))
    c = SmartHubDataUpdateCoordinator(hass, api, timedelta(hours=6), make_entry(hass))
    await c.async_refresh()
    answers.update({"1": None, "2": RuntimeError("x"), "3": usage(30)})
    await c.async_refresh()
    assert c.last_update_success
    assert {k: v["current_energy_usage"] for k, v in c.data.items()} == {"1": 1, "2": 2, "3": 30}
    answers["3"] = None
    await c.async_refresh()
    assert not c.last_update_success


@pytest.mark.parametrize("empty", [{}, {"USAGE": []}])
async def test_empty_report_keeps_last_reading(hass, empty):
    """An empty report is neither a zero reading nor a failure, even for a single location."""
    from datetime import timedelta
    from custom_components.smarthub.sensor import SmartHubDataUpdateCoordinator
    api = MagicMock(timezone="UTC", get_energy_data=AsyncMock(return_value=empty),
                    get_service_locations=AsyncMock(return_value=[loc("1")]))
    c = SmartHubDataUpdateCoordinator(hass, api, timedelta(hours=6), make_entry(hass))
    await c.async_refresh()
    assert c.last_update_success and c.data == {}
    api.get_energy_data.return_value = usage(5)
    await c.async_refresh()
    before = c.data["1"]
    api.get_energy_data.return_value = empty
    await c.async_refresh()
    assert c.last_update_success
    assert c.data == {"1": before}


async def test_removed_location_is_forgotten(hass):
    """A location that is no longer returned loses its reading; a failing one keeps it."""
    from datetime import timedelta
    from custom_components.smarthub.sensor import SmartHubDataUpdateCoordinator, SmartHubEnergySensor
    api = MagicMock(timezone="UTC", get_energy_data=AsyncMock(return_value=usage(5)),
                    get_service_locations=AsyncMock(return_value=[loc("1"), loc("2")]))
    entry = make_entry(hass)
    c = SmartHubDataUpdateCoordinator(hass, api, timedelta(hours=6), entry)
    await c.async_refresh()
    sensors = [SmartHubEnergySensor(c, entry, entry.data, location) for location in c.locations]
    assert [s.available for s in sensors] == [True, True]
    api.get_service_locations.return_value = [loc("1")]
    await c.async_refresh()
    assert set(c.data) == {"1"}
    assert [s.available for s in sensors] == [True, False]


async def test_request_uses_location_account():
    api = client(); api.token = "t"
    done = {"status": "COMPLETE", "data": {"ELECTRIC": []}}
    s = session([done, done])
    with patch.object(api, "_get_session", AsyncMock(return_value=s)):
        await api.get_energy_data(loc("9", "A9"), Aggregation.DAILY)
        await api.get_energy_data(loc("8", None), Aggregation.DAILY)
    assert [c.kwargs["json"]["accountNumber"] for c in s.post.call_args_list] == ["A9", "A1"]


async def test_pending_and_connection_limits():
    api = client(); api.token = "t"
    pending = {"status": "PENDING"}
    done = {"status": "COMPLETE", "data": {"ELECTRIC": []}}
    with patch("custom_components.smarthub.api.asyncio.sleep", AsyncMock()):
        for responses, calls, result in (
            ([pending] * (MAX_PENDING_POLLS - 1) + [done], MAX_PENDING_POLLS, {}),
            ([pending] * MAX_PENDING_POLLS, MAX_PENDING_POLLS, None),
            ([TimeoutError(), TimeoutError(), done], 3, {}),
        ):
            s = session(responses)
            with patch.object(api, "_get_session", AsyncMock(return_value=s)):
                assert await api.get_energy_data(loc("1"), Aggregation.HOURLY) == result
            assert s.post.call_count == calls
        s = session([TimeoutError()] * 3)
        with patch.object(api, "_get_session", AsyncMock(return_value=s)), pytest.raises(SmartHubConnectionError):
            await api.get_energy_data(loc("1"), Aggregation.HOURLY)


def test_parse_locations_accounts_and_duplicates():
    def account(number, location, inactive=False):
        return {"account": number, "inactive": inactive, "services": ["ELEC", "1ELEC"],
                "serviceToProviders": {"ELEC": ["P"], "1ELEC": ["P"]}, "providerToDescription": {"P": "Coop"},
                "serviceToServiceDescription": {"ELEC": "Electric Service"},
                "serviceLocationToUserDataServiceLocationSummaries": {
                    location: [{"description": "Home", "services": ["ELEC", "1ELEC"]}]}}
    got = client().parse_locations([account(111, "L1"), account("222", "L2"), account("333", "L3", True)])
    assert [(l.id, l.account) for l in got] == [("L1", "111"), ("L2", "222")]


def test_location_labels():
    def named(id, customer, address, description="Home"):
        return SmartHubLocation(id=id, service="electric", description=description, provider="Coop",
                                account="1", customer=customer, address=address)

    def labels(*locations):
        SmartHubAPI._label_locations(list(locations))
        return [l.label for l in locations]

    assert labels(named("1", "Ann", "1 Main St")) == [""]  # a single location keeps the default name
    assert labels(named("1", "Ann", "1 Main St"), named("2", "Ann", "2 Main St", "")) == [
        "1 Main St - Home", "2 Main St"]
    assert labels(named("1", "Ann", "1 Main St"), named("2", "HOA", "1 Main St"), named("3", "HOA", "1 Main St")) == [
        "Ann - 1 Main St - Home", "HOA - 1 Main St - Home (2)", "HOA - 1 Main St - Home (3)"]
    assert labels(named("1", "", "", ""), named("2", "", "", "")) == ["1 (1)", "1 (2)"]


@pytest.mark.parametrize(("address", "expected"), [
    ({"addr1": " 1 Main St ", "city": "X"}, "1 Main St"), ({"city": "X"}, ""), ("1 Main St", "1 Main St"), (None, "")])
def test_street_address(address, expected):
    assert SmartHubAPI._street_address(address) == expected
