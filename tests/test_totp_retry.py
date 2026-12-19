from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.smarthub.api import SmartHubAPI
from custom_components.smarthub.exceptions import SmartHubAuthenticationError


def _make_post_response(status: int, json_data: dict) -> MagicMock:
    """Create a mock aiohttp response usable as an async context manager."""
    response = MagicMock()
    response.status = status
    response.text = AsyncMock(return_value="")
    response.json = AsyncMock(return_value=json_data)

    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=response)
    ctx.__aexit__ = AsyncMock(return_value=None)
    return ctx


@pytest.mark.asyncio
async def test_get_token_retries_once_on_tokenless_response_and_succeeds() -> None:
    """A tokenless 200 response with TOTP enabled triggers one retry and succeeds."""
    api = SmartHubAPI(
        email="user@example.com",
        password="secret",
        account_id="12345",
        timezone="UTC",
        mfa_totp="JBSWY3DPEHPK3PXP",
        host="example.smarthub.coop",
    )

    mock_session = MagicMock()
    mock_session.closed = False
    mock_session.post = MagicMock(
        side_effect=[
            _make_post_response(200, {}),  # Attempt 1: missing authorizationToken
            _make_post_response(200, {"authorizationToken": "valid-token"}),  # Attempt 2
        ]
    )

    fixed_now = datetime(2026, 1, 1, 0, 0, 10, tzinfo=timezone.utc)

    with (
        patch.object(api, "_get_session", AsyncMock(return_value=mock_session)),
        patch("custom_components.smarthub.api.asyncio.sleep", AsyncMock()) as mock_sleep,
        patch("custom_components.smarthub.api.pyotp.TOTP") as mock_totp_cls,
        patch("custom_components.smarthub.api.datetime") as mock_datetime,
    ):
        mock_datetime.now.return_value = fixed_now
        mock_totp_cls.return_value.now.side_effect = ["111111", "222222"]

        token = await api.get_token()

    assert token == "valid-token"
    assert mock_session.post.call_count == 2
    assert mock_sleep.await_count == 1


@pytest.mark.asyncio
async def test_get_token_retries_exactly_once_then_raises_on_repeated_tokenless_response() -> None:
    """Two consecutive tokenless 200 responses stop after exactly one retry and raise."""
    api = SmartHubAPI(
        email="user@example.com",
        password="secret",
        account_id="12345",
        timezone="UTC",
        mfa_totp="JBSWY3DPEHPK3PXP",
        host="example.smarthub.coop",
    )

    mock_session = MagicMock()
    mock_session.closed = False
    mock_session.post = MagicMock(
        side_effect=[
            _make_post_response(200, {}),
            _make_post_response(200, {}),
            _make_post_response(200, {"authorizationToken": "should-not-be-reached"}),
        ]
    )

    fixed_now = datetime(2026, 1, 1, 0, 0, 10, tzinfo=timezone.utc)

    with (
        patch.object(api, "_get_session", AsyncMock(return_value=mock_session)),
        patch("custom_components.smarthub.api.asyncio.sleep", AsyncMock()) as mock_sleep,
        patch("custom_components.smarthub.api.pyotp.TOTP") as mock_totp_cls,
        patch("custom_components.smarthub.api.datetime") as mock_datetime,
    ):
        mock_datetime.now.return_value = fixed_now
        mock_totp_cls.return_value.now.side_effect = ["111111", "222222"]

        with pytest.raises(SmartHubAuthenticationError, match="No authorization token in response"):
            await api.get_token()

    # 1 initial attempt + 1 retry = 2 total POST calls
    assert mock_session.post.call_count == 2
    assert mock_sleep.await_count == 1


@pytest.mark.asyncio
async def test_get_token_no_retry_on_tokenless_response_without_totp() -> None:
    """Without TOTP configured, a tokenless 200 response fails immediately with no retry."""
    api = SmartHubAPI(
        email="user@example.com",
        password="secret",
        account_id="12345",
        timezone="UTC",
        mfa_totp="",
        host="example.smarthub.coop",
    )

    mock_session = MagicMock()
    mock_session.closed = False
    mock_session.post = MagicMock(
        side_effect=[
            _make_post_response(200, {}),
            _make_post_response(200, {"authorizationToken": "should-not-be-reached"}),
        ]
    )

    with (
        patch.object(api, "_get_session", AsyncMock(return_value=mock_session)),
        patch("custom_components.smarthub.api.asyncio.sleep", AsyncMock()) as mock_sleep,
    ):
        with pytest.raises(SmartHubAuthenticationError, match="No authorization token in response"):
            await api.get_token()

    assert mock_session.post.call_count == 1
    assert mock_sleep.await_count == 0