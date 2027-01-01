"""Check the distinction between a timeout and removal of camera access."""

from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from _pyalarmdotcomajax.controllers.cameras import CameraController


@pytest.mark.parametrize("outcome", ["timeout", "empty", "forbidden", "reauth_timeout"])
async def test_inventory_refresh_outcomes(outcome, caplog):
    """Keep cached cameras only for an ordinary timeout."""
    bridge = MagicMock()
    bridge.login = AsyncMock()
    camera = MagicMock()
    controller = CameraController(bridge)
    controller._resources["camera"] = camera
    response = MagicMock()
    response.status = {"forbidden": 403, "reauth_timeout": 401}.get(outcome, 200)
    response.text = AsyncMock(return_value='{"data":[]}')
    failure = aiohttp.ConnectionTimeoutError("private-value")
    bridge.create_request.return_value.__aenter__.side_effect = [failure] if outcome == "timeout" else [response, failure]
    await controller._refresh()
    assert controller._resources == ({"camera": camera} if outcome == "timeout" else {})
    assert "private-value" not in caplog.text
    assert bridge.login.await_count == int(outcome == "reauth_timeout")
