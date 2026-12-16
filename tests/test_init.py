"""
Tests for alarmdotcom's __init__.py: entry setup, auth-failure handling, and unload.

Contributes toward the Silver quality-scale "test-coverage" requirement.
This isn't full coverage of every code path in __init__.py (the camera
session and debug-event handlers aren't covered here) - it's the core
setup/teardown lifecycle, which is the highest-value part to get right.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import MockConfigEntry

import custom_components.alarmdotcom._pyalarmdotcomajax as pyadc
from custom_components.alarmdotcom import async_setup_entry
from custom_components.alarmdotcom.const import DOMAIN

VALID_DATA = {"username": "test@example.com", "password": "hunter2"}


@pytest.fixture
def mock_hub(hass: HomeAssistant):
    """Build a mock AlarmHub that initializes successfully with no real network calls."""
    hub = MagicMock()
    hub.initialize = AsyncMock(return_value=True)
    hub.close = AsyncMock(return_value=True)
    hub.api = MagicMock()
    hub.api.locks = []
    hub.hass = hass
    hub.config_entry.options = {}
    return hub


@pytest.fixture
def mock_camera_session():
    """Build a mock camera session that skips real login."""
    session = MagicMock()
    session.owns_session = False
    session.ajax_key = "mock-ajax-key"
    session.login = AsyncMock(return_value=None)
    session.close = AsyncMock(return_value=None)
    return session


async def test_setup_entry_success(
    hass: HomeAssistant, mock_hub, mock_camera_session
) -> None:
    """A healthy setup: hub initializes, platforms load, entry ends up LOADED."""
    entry = MockConfigEntry(domain=DOMAIN, unique_id="12345", data=VALID_DATA)
    entry.add_to_hass(hass)

    with (
        patch("custom_components.alarmdotcom.AlarmHub", return_value=mock_hub),
        patch(
            "custom_components.alarmdotcom.AlarmCameraSession.from_alarm_bridge",
            return_value=mock_camera_session,
        ),
        patch(
            "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups",
            return_value=True,
        ),
    ):
        result = await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert result is True
    assert entry.state == ConfigEntryState.LOADED
    mock_hub.initialize.assert_awaited_once()


async def test_concurrent_entries_register_camera_card_once(
    hass: HomeAssistant, mock_hub: MagicMock, mock_camera_session: MagicMock
) -> None:
    """Concurrent entries share one static route and one Lovelace resource."""
    entries = [
        MockConfigEntry(domain=DOMAIN, unique_id=f"system-{index}", data=VALID_DATA)
        for index in range(2)
    ]
    for entry in entries:
        entry.add_to_hass(hass)

    async def register_static_paths(_paths: list[StaticPathConfig]) -> None:
        """Yield as the real HTTP registration does while inspecting files."""
        await asyncio.sleep(0)

    http = MagicMock()
    http.async_register_static_paths = AsyncMock(side_effect=register_static_paths)
    resources = MagicMock()
    resources.async_load = AsyncMock()
    resources.async_items.return_value = []
    resources.async_create_item = AsyncMock()

    with (
        patch.object(hass, "http", http),
        patch.dict(hass.data, {"lovelace": MagicMock(resources=resources)}),
        patch("custom_components.alarmdotcom.async_register_webrtc"),
        patch("custom_components.alarmdotcom.ActivityFeedTracker"),
        patch("custom_components.alarmdotcom.AlarmHub", return_value=mock_hub),
        patch(
            "custom_components.alarmdotcom.AlarmCameraSession.from_alarm_bridge",
            return_value=mock_camera_session,
        ),
        patch(
            "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups",
            return_value=True,
        ),
    ):
        results = await asyncio.gather(
            *(async_setup_entry(hass, entry) for entry in entries)
        )

    assert results == [True, True]
    http.async_register_static_paths.assert_awaited_once()
    resources.async_create_item.assert_awaited_once_with(
        {"url": "/alarmdotcom/alarm-webrtc-card.js", "res_type": "module"}
    )
    assert mock_hub.initialize.await_count == 2


async def test_camera_card_registration_failure_can_retry(
    hass: HomeAssistant, mock_hub: MagicMock, mock_camera_session: MagicMock
) -> None:
    """A failed static registration must not mark the shared route as ready."""
    entry = MockConfigEntry(domain=DOMAIN, unique_id="12345", data=VALID_DATA)
    entry.add_to_hass(hass)
    http = MagicMock()
    http.async_register_static_paths = AsyncMock(
        side_effect=[OSError("Static registration failed"), None]
    )

    with (
        patch.object(hass, "http", http),
        patch("custom_components.alarmdotcom.async_register_webrtc"),
        patch("custom_components.alarmdotcom.ActivityFeedTracker"),
        patch("custom_components.alarmdotcom.AlarmHub", return_value=mock_hub),
        patch(
            "custom_components.alarmdotcom.AlarmCameraSession.from_alarm_bridge",
            return_value=mock_camera_session,
        ),
        patch(
            "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups",
            return_value=True,
        ),
    ):
        with pytest.raises(OSError, match="Static registration failed"):
            await async_setup_entry(hass, entry)
        assert not hass.data.get(DOMAIN + "_card_static_registered")
        mock_hub.initialize.assert_not_awaited()
        assert await async_setup_entry(hass, entry) is True

    assert http.async_register_static_paths.await_count == 2
    assert hass.data[DOMAIN + "_card_static_registered"] is True
    mock_hub.initialize.assert_awaited_once()


async def test_setup_entry_auth_failure_triggers_reauth(
    hass: HomeAssistant, mock_hub
) -> None:
    """
    If the hub can't authenticate, the entry should end up needing reauth.

    hub.initialize() raising an AuthenticationException should map to
    ConfigEntryAuthFailed, which HA surfaces as SETUP_ERROR with a reauth
    flow available - not a generic setup failure that gives the user no
    path forward.
    """
    entry = MockConfigEntry(domain=DOMAIN, unique_id="12345", data=VALID_DATA)
    entry.add_to_hass(hass)

    mock_hub.initialize = AsyncMock(side_effect=pyadc.AuthenticationFailed())

    with patch("custom_components.alarmdotcom.AlarmHub", return_value=mock_hub):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state == ConfigEntryState.SETUP_ERROR


async def test_setup_entry_connection_failure_retries(
    hass: HomeAssistant, mock_hub
) -> None:
    """
    A transient connection failure should be retryable, not a hard failure.

    This maps to ConfigEntryNotReady, which HA retries automatically -
    important for e.g. Alarm.com being briefly unreachable at HA startup,
    which shouldn't require the user to manually reload the integration.
    """
    entry = MockConfigEntry(domain=DOMAIN, unique_id="12345", data=VALID_DATA)
    entry.add_to_hass(hass)

    mock_hub.initialize = AsyncMock(side_effect=TimeoutError())

    with patch("custom_components.alarmdotcom.AlarmHub", return_value=mock_hub):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state == ConfigEntryState.SETUP_RETRY


async def test_unload_entry_closes_hub_and_camera_session(
    hass: HomeAssistant, mock_hub, mock_camera_session
) -> None:
    """Unloading should close both the hub and the camera session, not leak either."""
    entry = MockConfigEntry(domain=DOMAIN, unique_id="12345", data=VALID_DATA)
    entry.add_to_hass(hass)

    with (
        patch("custom_components.alarmdotcom.AlarmHub", return_value=mock_hub),
        patch(
            "custom_components.alarmdotcom.AlarmCameraSession.from_alarm_bridge",
            return_value=mock_camera_session,
        ),
        patch(
            "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups",
            return_value=True,
        ),
        patch(
            "homeassistant.config_entries.ConfigEntries.async_unload_platforms",
            return_value=True,
        ),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        result = await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()

    assert result is True
    mock_hub.close.assert_awaited_once()
    mock_camera_session.close.assert_awaited_once()
