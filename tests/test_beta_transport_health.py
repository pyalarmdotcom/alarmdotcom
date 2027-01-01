"""Transport observations and explicit Ember device flags."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from _pyalarmdotcomajax.models.jsonapi import Resource
from _pyalarmdotcomajax.models.water_meter import WaterMeter
from _pyalarmdotcomajax.websocket.client import WebSocketClient, WebSocketState

from custom_components.alarmdotcom.climate import AdcClimateEntity
from custom_components.alarmdotcom.sensor import WATER_METER_SENSOR_DESCRIPTIONS, AdcWaterMeterSensorEntity


@pytest.mark.asyncio
async def test_brief_recovery_is_visible_before_stability():
    """A short connection still completed a handshake."""
    client = WebSocketClient(MagicMock())
    client._set_state(WebSocketState.CONNECTED)
    assert client.last_handshake is not None
    assert client.retry_handshakes == 0
    client._set_state(WebSocketState.DISCONNECTED)
    client._set_state(WebSocketState.RECONNECTED)
    client._set_state(WebSocketState.DISCONNECTED)
    assert client.retry_handshakes == 1
    assert not client.connected
    assert client.last_device_event is None
    client._record_device_event()
    assert client.device_events == 1
    assert client.last_device_event is not None


@pytest.mark.parametrize("flag", [True, False, None])
def test_ember_flags(flag):
    """Only publish explicit values. Preserve other thermostat attributes."""
    data = {"description": "Meter"}
    if flag is not None:
        data["requiresCalibrationSetup"] = flag
    meter = WaterMeter(Resource.from_dict({"type": "devices/water-meter", "id": "meter", "attributes": data}))
    hub = SimpleNamespace(api=SimpleNamespace(water_meters={meter.id: meter}), available=True)
    sensor = AdcWaterMeterSensorEntity(hub, meter.id, WATER_METER_SENSOR_DESCRIPTIONS[2])
    assert sensor.extra_state_attributes == ({} if flag is None else {"requires_calibration_setup": flag})
    resource = SimpleNamespace(attributes=SimpleNamespace(has_rts_issue=flag))
    entity = SimpleNamespace(controller={"t": resource}, resource_id="t", _attr_extra_state_attributes={"existing": 1})
    expected = {"existing": 1}
    if flag is not None:
        expected["has_rts_issue"] = flag
    assert AdcClimateEntity.extra_state_attributes.fget(entity) == expected
