"""Regression tests for bounded fallback reads and value-free diagnostic counts."""

# isort: skip_file
import custom_components.alarmdotcom  # noqa: F401

import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import aiohttp
import pytest
from _pyalarmdotcomajax.controllers.device_catalogs import DeviceCatalogController
from _pyalarmdotcomajax.controllers.thermostats import ThermostatController
from _pyalarmdotcomajax.websocket.client import WebSocketClient, _policy_category
from custom_components.alarmdotcom.alarm_control_panel import panel_available, state_fn
from custom_components.alarmdotcom.binary_sensor import SYSTEM_TROUBLE_SENSORS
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
        SimpleNamespace(type="devices/sensor", attributes={"device_type": 8, "state": 0, "is_monitoring_enabled": False, "display_state_text": "OK"}),
        SimpleNamespace(type="devices/sensor", attributes={"device_type": 1, "state": 1}),
        SimpleNamespace(type="devices/water-sensor", attributes={}),
        SimpleNamespace(type="devices/thermostat", attributes={"humidity_level": 37, "name": "private"}),
    ])
    assert DeviceCatalogController.environmental_inventory(controller) == {
        "freeze_sensors": {
            "count": 1, "state": 1, "is_monitoring_enabled": 1, "missing_or_zero_state": 1,
            "is_monitoring_enabled_false": 1, "zero_state": 1, "display_state_text": 1,
        },
        "thermostats": {"count": 1, "humidity_level": 1, "missing_or_zero_state": 1},
        "water_sensors": {"count": 1, "missing_or_zero_state": 1},
        "remote_temperature_sensors": {"count": 0},
        "commercial_temperature_sensors": {"count": 0},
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


@pytest.mark.parametrize(
    ("reason", "label"),
    [("Rejected Token", "token_rejected"), ("", "empty"), ("unknown private-text", "other"), (None, "empty")],
)
def test_policy_privacy(reason, label):
    """Never expose server-provided close text."""
    assert _policy_category(reason) == label


@pytest.mark.asyncio
async def test_close_frame_before_iterator_discards_it():
    """Observe only a bounded label from the terminal frame."""
    client = WebSocketClient(Mock())
    socket = Mock(spec=aiohttp.ClientWebSocketResponse)
    socket.receive.side_effect = [
        SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data="{}"),
        SimpleNamespace(type=aiohttp.WSMsgType.CLOSE, data=1008, extra="invalid token"),
    ]
    await client._read_messages(socket)
    assert client._close_category == "token_invalid"
    assert client._text_frames == 1
    assert client._event_queue.qsize() == 1


def test_panel_conflict_preserves_unknown():
    """Only a live, non-malfunctioning conflict can be shown as an unknown reading."""
    attrs = SimpleNamespace(state_conflict=True, loading=False, is_malfunctioning=False)
    devices = {"p": SimpleNamespace(attributes=attrs)}
    hub = SimpleNamespace(available=True, api=SimpleNamespace(managed_devices=devices, partitions=devices))
    assert panel_available(hub, "p")
    assert state_fn(hub, "p") is None
    attrs.loading = True
    assert not panel_available(hub, "p")
    attrs.loading = False
    hub.available = False
    assert not panel_available(hub, "p")


def test_freeze_reports_are_distinct():
    """Do not equate a panel freeze alarm with a sensor service issue."""
    names = {kind.value: name for kind, name in SYSTEM_TROUBLE_SENSORS}
    assert names[5] == "Panel Freeze Alarm Reported"
    assert names[67] == "Freeze Sensor Trouble"

