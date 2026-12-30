"""
Tests for alarmdotcom's __init__.py: entry setup, auth-failure handling, and unload.

Contributes toward the Silver quality-scale "test-coverage" requirement.
This isn't full coverage of every code path in __init__.py (the camera
session and debug-event handlers aren't covered here) - it's the core
setup/teardown lifecycle, which is the highest-value part to get right.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryError
from pytest_homeassistant.common import MockConfigEntry

import custom_components.alarmdotcom as component
import custom_components.alarmdotcom._pyalarmdotcomajax as pyadc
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
            *(component.async_setup_entry(hass, entry) for entry in entries)
        )

    assert results == [True, True]
    http.async_register_static_paths.assert_awaited_once()
    resources.async_create_item.assert_awaited_once_with(
        {"url": f"/alarmdotcom/alarm-webrtc-card.js?v={pyadc.__version__}", "res_type": "module"}
    )
    assert mock_hub.initialize.await_count == 2


async def test_existing_camera_card_resource_is_versioned(
    hass: HomeAssistant, mock_hub: MagicMock, mock_camera_session: MagicMock
) -> None:
    """An existing unversioned card resource is updated so the new card loads."""
    entry = MockConfigEntry(domain=DOMAIN, unique_id="12345", data=VALID_DATA)
    entry.add_to_hass(hass)
    http = MagicMock()
    http.async_register_static_paths = AsyncMock()
    resources = MagicMock()
    resources.async_load = AsyncMock()
    resources.async_items.return_value = [
        {"id": "card-1", "url": "/alarmdotcom/alarm-webrtc-card.js", "res_type": "module"}
    ]
    resources.async_create_item = AsyncMock()
    resources.async_update_item = AsyncMock()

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
        result = await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert result is True
    resources.async_create_item.assert_not_called()
    resources.async_update_item.assert_awaited_once_with(
        "card-1",
        {"url": f"/alarmdotcom/alarm-webrtc-card.js?v={pyadc.__version__}", "res_type": "module"},
    )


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
            await component.async_setup_entry(hass, entry)
        assert not hass.data.get(DOMAIN + "_card_static_registered")
        mock_hub.initialize.assert_not_awaited()
        assert await component.async_setup_entry(hass, entry) is True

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


async def test_concurrent_entries_register_camera_route_only_once(hass, mock_hub):
    """The route must not race while two config entries await registration."""
    registered = False
    async def register(_configs):
        nonlocal registered
        await asyncio.sleep(0)
        if registered:
            raise RuntimeError("Added route will never be executed, method GET is already registered")
        registered = True
    http = SimpleNamespace(async_register_static_paths=AsyncMock(side_effect=register))
    mock_hub.initialize.side_effect = component.pyadc.AuthenticationFailed()
    entries = [MockConfigEntry(domain=DOMAIN, data=VALID_DATA) for _ in range(2)]
    with patch.object(hass, "http", http), patch.object(component, "AlarmHub", return_value=mock_hub):
        results = await asyncio.gather(*(component.async_setup_entry(hass, entry) for entry in entries), return_exceptions=True)
    assert all(isinstance(result, ConfigEntryAuthFailed) for result in results)
    http.async_register_static_paths.assert_awaited_once()


async def test_system_ownership_rejects_duplicate_and_releases_after_failed_setup(hass):
    """Prevent duplicate entities without blocking a retry after HA cleanup."""
    first, second = [MockConfigEntry(domain=DOMAIN, data=VALID_DATA) for _ in range(2)]
    component._claim_system(hass, first, "synthetic-system")
    with pytest.raises(ConfigEntryError, match="already loaded"):
        component._claim_system(hass, second, "synthetic-system")
    # Core invokes this same callback path on both failed setup and unload.
    await first._async_process_on_unload(hass)
    component._claim_system(hass, second, "synthetic-system")
    await second._async_process_on_unload(hass)
    assert not hass.data[DOMAIN + "_system_owners"]


def test_different_systems_and_repeat_claim_are_allowed(hass):
    """Do not block multiple systems or repeated initialization of one entry."""
    first, second = [MockConfigEntry(domain=DOMAIN, data=VALID_DATA) for _ in range(2)]
    component._claim_system(hass, first, "first-system")
    component._claim_system(hass, first, "first-system")
    component._claim_system(hass, second, "second-system")
    assert len(hass.data[DOMAIN + "_system_owners"]) == 2


async def test_failed_static_registration_can_retry(hass):
    """Do not cache failure or keep the registration lock held after an error."""
    http = SimpleNamespace(async_register_static_paths=AsyncMock(side_effect=[OSError("synthetic"), None]))
    with patch.object(hass, "http", http):
        with pytest.raises(OSError, match="synthetic"):
            await component._async_register_camera_card(hass)
        assert not hass.data.get(DOMAIN + "_card_static_registered")
        await component._async_register_camera_card(hass)
    assert hass.data[DOMAIN + "_card_static_registered"]
    assert http.async_register_static_paths.await_count == 2


async def test_second_entry_for_same_system_stops_before_platform_setup(hass, mock_hub, mock_camera_session):
    """A duplicate entry closes its session without disturbing the loaded owner."""
    mock_hub.api.active_system.id = "synthetic-system"
    second_hub = MagicMock()
    second_hub.initialize = AsyncMock()
    second_hub.close = AsyncMock()
    second_hub.api.active_system.id = "synthetic-system"
    first, second = [MockConfigEntry(domain=DOMAIN, data=VALID_DATA) for _ in range(2)]
    for entry in (first, second):
        entry.add_to_hass(hass)
    with (
        patch.object(component, "AlarmHub", side_effect=[mock_hub, second_hub]),
        patch.object(component.AlarmCameraSession, "from_alarm_bridge", return_value=mock_camera_session),
        patch("homeassistant.config_entries.ConfigEntries.async_forward_entry_setups", return_value=True) as forward,
        patch("homeassistant.config_entries.ConfigEntries.async_unload_platforms", return_value=True),
    ):
        assert await hass.config_entries.async_setup(first.entry_id)
        await hass.async_block_till_done()
        # Initial domain setup can schedule the second existing entry itself.
        if second.state == ConfigEntryState.NOT_LOADED:
            assert not await hass.config_entries.async_setup(second.entry_id)
        assert first.state == ConfigEntryState.LOADED
        assert second.state == ConfigEntryState.SETUP_ERROR
        assert forward.call_count == 1
        second_hub.close.assert_awaited_once()
        assert hass.data[DOMAIN + "_system_owners"] == {"synthetic-system": first.entry_id}
        await hass.config_entries.async_unload(first.entry_id)
        assert not hass.data[DOMAIN + "_system_owners"]
