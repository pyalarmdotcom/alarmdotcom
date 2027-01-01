"""Regression coverage for the full refresh diagnostic."""

from unittest.mock import MagicMock

from custom_components.alarmdotcom.camera_api import live_video_error
from custom_components.alarmdotcom.sensor import AdcHealthSensor, AdcRefreshErrorSensor, websocket_status


async def test_refresh_errors_wait_for_first_result_and_recover() -> None:
    """A pending first refresh must not look like a successful one."""
    hub = MagicMock()
    hub.api.active_system.id = "test-system"
    hub.api.has_completed_refresh = False
    sensor = AdcRefreshErrorSensor(hub)
    await sensor.async_update()
    assert sensor.native_value is None

    hub.api.has_completed_refresh = True
    for errors in (2, 0):
        hub.api.last_refresh_errors = errors
        await sensor.async_update()
        assert sensor.native_value == errors
    hub.api.refresh_all_resources.assert_not_called()


async def test_websocket_status_tracks_cached_connection() -> None:
    """Socket health must be independent of successful HTTP polling."""
    hub = MagicMock()
    hub.api.active_system.id = "test-system"
    sensor = AdcHealthSensor(hub, "websocket_status", "WebSocket status", websocket_status)
    for connected, expected in ((False, "disconnected"), (True, "connected")):
        hub.api.ws_controller.connected = connected
        await sensor.async_update()
        assert sensor.native_value == expected
    hub.api.refresh_all_resources.assert_not_called()


def test_live_video_errors_are_bounded() -> None:
    """Never expose arbitrary response values in logs or diagnostics."""
    assert live_video_error(6) == "no_permissions"
    assert live_video_error(17) == "webrtc_ice_negotiation_failed"
    assert live_video_error(999) == "unknown_video_error"
    for value in (None, True, 0, "private", {}):
        assert live_video_error(value) == "no_supported_stream"
