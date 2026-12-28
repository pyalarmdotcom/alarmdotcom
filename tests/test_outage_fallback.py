"""Regression tests for bounded fallback reads and value-free diagnostic counts."""

# isort: skip_file
import custom_components.alarmdotcom  # noqa: F401

import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from _pyalarmdotcomajax.controllers.device_catalogs import DeviceCatalogController
from _pyalarmdotcomajax.controllers.thermostats import ThermostatController
from _pyalarmdotcomajax.websocket.messages import PropertyChangeWSMessage, ResourcePropertyChangeType

from custom_components.alarmdotcom.hub import AlarmHub, pyadc


@pytest.mark.parametrize(
    ("state", "delay", "errors", "enabled", "expected"),
    [
        (pyadc.WebSocketState.WAITING, 60, 0, True, 1),
        (pyadc.WebSocketState.WAITING, 10, 0, True, 0),
        (pyadc.WebSocketState.WAITING, None, 0, True, 0),
        (pyadc.WebSocketState.WAITING, 90, 1, True, 0),
        (pyadc.WebSocketState.WAITING, 90, 0, False, 0),
        (pyadc.WebSocketState.CONNECTED, 90, 0, True, 0),
    ],
)
def test_fallback_read(state, delay, errors, enabled, expected):
    """Only request an extra read during extended backoff with healthy polling."""
    client = SimpleNamespace(state=state, retry_delay_s=delay)
    api = SimpleNamespace(ws_controller=client, last_refresh_errors=errors, request_reconcile=Mock())
    hub = SimpleNamespace(
        api=api, available=True, _refresh_lock=asyncio.Lock(), _fallback_enabled=enabled, fallback_requests=0
    )
    AlarmHub._fallback_read(hub)
    assert api.request_reconcile.call_count == expected
    assert hub.fallback_requests == expected
    assert hub._fallback_timer is None


def test_environmental_inventory():
    """Count fields including false and zero without disclosing values."""

    controller = SimpleNamespace(_included_resources=[
        SimpleNamespace(type="devices/sensor", attributes={"device_type": 8, "state": 0, "is_monitoring_enabled": False}),
        SimpleNamespace(type="devices/sensor", attributes={"device_type": 1, "state": 1}),
        SimpleNamespace(type="devices/water-sensor", attributes={}),
        SimpleNamespace(type="devices/thermostat", attributes={"humidity_level": 37, "name": "private"}),
    ])
    assert DeviceCatalogController.environmental_inventory(controller) == {
        "freeze_sensors": {"count": 1, "state": 1, "is_monitoring_enabled": 1, "missing_or_zero_state": 1},
        "thermostats": {"count": 1, "humidity_level": 1, "missing_or_zero_state": 1},
        "water_sensors": {"count": 1, "missing_or_zero_state": 1},
    }


@pytest.mark.asyncio
async def test_unmapped_property():
    """Read authoritative values at most once per minute without guessing humidity."""

    controller = SimpleNamespace(_request_reconcile=Mock())
    event = Mock(spec=PropertyChangeWSMessage, subtype=ResourcePropertyChangeType.UNKNOWN, value=9700)
    device = SimpleNamespace()
    for _ in range(2):
        assert await ThermostatController._handle_event(controller, device, event) is device
    controller._request_reconcile.assert_called_once()


@pytest.mark.asyncio
async def test_poll_replaces_pending_read_and_stops_on_error():
    """Schedule once after success and remove the old timer on a failed poll."""
    api = SimpleNamespace(last_refresh_errors=0)

    async def refresh():
        return None

    api.refresh_all_resources = refresh
    hub = SimpleNamespace(
        _fallback_enabled=True,
        _refresh_lock=asyncio.Lock(),
        _fallback_timer=None,
        _fallback_read=Mock(),
        _update_availability=Mock(),
        api=api,
    )
    await AlarmHub._async_refresh_state(hub)
    timer = hub._fallback_timer
    assert timer is not None
    try:
        assert 140 < timer.when() - asyncio.get_running_loop().time() <= 150
        api.last_refresh_errors = 1
        await AlarmHub._async_refresh_state(hub)
        assert timer.cancelled()
        assert hub._fallback_timer is None
    finally:
        timer.cancel()
