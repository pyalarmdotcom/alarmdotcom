"""Keep camera credentials behind per-entity permission checks."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.alarmdotcom.const import DOMAIN
from custom_components.alarmdotcom.webrtc_ws import async_get_webrtc_config


@pytest.mark.parametrize("allowed", [False, True])
async def test_webrtc_credentials_require_camera_permission(hass, allowed):
    """Denied users cannot trigger a token fetch or receive credentials."""
    camera = MagicMock()
    config = {"janusToken": "fake-camera-secret"}
    camera.async_get_webrtc_config = AsyncMock(return_value=config)
    hass.data[DOMAIN + "_camera_entities"] = {"camera.porch": camera}
    connection = MagicMock()
    connection.user.permissions.check_entity.return_value = allowed

    async_get_webrtc_config(hass, connection, {"id": 1, "entity_id": "camera.porch"})
    await hass.async_block_till_done()

    if allowed:
        camera.async_get_webrtc_config.assert_awaited_once()
        connection.send_result.assert_called_once_with(1, config)
    else:
        camera.async_get_webrtc_config.assert_not_awaited()
        connection.send_result.assert_not_called()
        connection.send_error.assert_called_once_with(1, "unauthorized", "Camera access denied")


@pytest.mark.parametrize("opt_in_required", [False, True])
async def test_viewer_gets_opt_in_guidance_only_for_eligible_unsupported_camera(hass, opt_in_required):
    """The authorized card sees specific guidance only for the eligible case."""
    camera = MagicMock()
    camera.async_get_webrtc_config = AsyncMock(return_value=None)
    camera.mobile_opt_in_required = opt_in_required
    hass.data[DOMAIN + "_camera_entities"] = {"camera.porch": camera}
    connection = MagicMock()
    connection.user.permissions.check_entity.return_value = True
    async_get_webrtc_config(hass, connection, {"id": 2, "entity_id": "camera.porch"})
    await hass.async_block_till_done()
    code = "mobile_opt_in_required" if opt_in_required else "stream_unavailable"
    assert connection.send_error.call_args.args[1] == code
    connection.send_result.assert_not_called()
