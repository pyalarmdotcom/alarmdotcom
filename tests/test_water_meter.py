"""Water-meter regression coverage, including a combined valve/meter."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from _pyalarmdotcomajax import AlarmBridge
from _pyalarmdotcomajax.events import EventBrokerTopic, ResourceEventMessage
from _pyalarmdotcomajax.models.jsonapi import Resource
from _pyalarmdotcomajax.models.water_meter import WaterMeter
from homeassistant.const import UnitOfVolume

from custom_components.alarmdotcom.sensor import WATER_METER_SENSOR_DESCRIPTIONS, AdcWaterMeterSensorEntity


def _meter(unit: int = 0, count: int = 2) -> WaterMeter:
    """Build a synthetic combined water meter."""
    return WaterMeter(Resource.from_dict({
        "type": "devices/water-meter", "id": "unit-42",
        "attributes": {"description": "Meter", "volumeUnit": unit, "waterUsageToday": 65.0,
                       "averageDailyWaterUsage": 85.0, "hasValve": True},
        "relationships": {"waterIssues": {"data": [], "links": None, "meta": {"count": count}}},
    }))


@pytest.mark.parametrize(("unit", "expected"), [(0, UnitOfVolume.GALLONS), (1, None), (99, None)])
def test_water_meter_units_are_not_guessed(unit, expected):
    """Only the confirmed gallon code receives a unit label."""
    meter = _meter(unit)
    hub = SimpleNamespace(api=SimpleNamespace(water_meters={meter.id: meter}), available=True)
    sensor = AdcWaterMeterSensorEntity(hub, meter.id, WATER_METER_SENSOR_DESCRIPTIONS[0])
    assert sensor.native_unit_of_measurement == expected
    assert sensor.native_value == 65.0
    assert sensor.unique_id == "unit-42_water_usage_today"


def test_issue_count_changes_typed_attributes():
    """Relationship-only changes must be visible to the base controller."""
    first, second = _meter(count=1), _meter(count=2)
    assert first.attributes.water_issues_count == 1
    assert second.attributes.water_issues_count == 2
    assert first.attributes != second.attributes


def test_shared_id_preserves_valve_controller():
    """Legacy ID lookup still prioritizes the valve on combined devices."""
    bridge = AlarmBridge()
    meter = _meter()
    bridge.water_meters._resources[meter.id] = meter
    valve = MagicMock()
    bridge.water_valves._resources[meter.id] = valve
    assert bridge.get_controller(meter.id) is bridge.water_valves
    assert bridge.water_meters.get(meter.id) is meter


def test_meter_ignores_other_resource_events():
    """A co-located valve event cannot delete a meter sensor."""
    meter = _meter()
    hub = SimpleNamespace(api=SimpleNamespace(water_meters={meter.id: meter}), available=True)
    sensor = AdcWaterMeterSensorEntity(hub, meter.id, WATER_METER_SENSOR_DESCRIPTIONS[0])
    sensor.hass = MagicMock()
    sensor.async_write_ha_state = MagicMock()
    sensor._event_handler(ResourceEventMessage(
        topic=EventBrokerTopic.RESOURCE_DELETED, id=meter.id, resource=MagicMock(),
    ))
    sensor.hass.async_create_task.assert_not_called()
    sensor.async_write_ha_state.assert_not_called()
