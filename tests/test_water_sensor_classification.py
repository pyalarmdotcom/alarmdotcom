"""Water issue status must not be presented as a detected leak."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.components.binary_sensor import BinarySensorDeviceClass

from custom_components.alarmdotcom import binary_sensor
from custom_components.alarmdotcom._pyalarmdotcomajax.models.jsonapi import Resource

pyadc = binary_sensor.pyadc
WaterSensorController = pyadc.WaterSensorController
EventWSMessage = pyadc.websocket.messages.EventWSMessage
ResourceEventType = pyadc.websocket.messages.ResourceEventType
RawResourceEventMessage = pyadc.websocket.client.RawResourceEventMessage


def _water_sensor(state, *, model=None, manufacturer=None, name="Synthetic water sensor"):
    return pyadc.water_sensor.WaterSensor(api_resource=Resource.from_dict({
        "id": "synthetic-water", "type": "devices/water-sensor",
        "attributes": {
            "batteryLevelNull": None, "batteryLevelClassification": None,
            "canBeSaved": False, "canConfirmStateChange": False,
            "canReceiveCommands": False, "hasPermissionToChangeState": False,
            "remoteCommandsEnabled": False, "state": state,
            "description": name, "deviceModelId": model, "manufacturer": manufacturer,
        },
    }))


@pytest.mark.parametrize(("state", "device_class", "is_on"), [
    (10, BinarySensorDeviceClass.PROBLEM, True),
    (11, BinarySensorDeviceClass.PROBLEM, False),
    (5, BinarySensorDeviceClass.MOISTURE, False),
    (6, BinarySensorDeviceClass.MOISTURE, True),
    (0, BinarySensorDeviceClass.MOISTURE, None),
    (1, BinarySensorDeviceClass.MOISTURE, False),
    (2, BinarySensorDeviceClass.MOISTURE, True),
])
def test_water_sensor_class_uses_explicit_status_semantics(state, device_class, is_on):
    """Decode real resources while preserving ordinary leak and unknown states."""
    resource = _water_sensor(state)
    hub = SimpleNamespace(api=SimpleNamespace(sensors={}, water_sensors={resource.id: resource}))
    assert binary_sensor.device_class_fn(hub, resource.id) == device_class
    assert binary_sensor.is_on_fn(hub, resource.id) is is_on


@pytest.mark.parametrize(("initial", "opened"), [(10, True), (10, False), (11, True), (11, False)])
async def test_generic_event_reconciles_issue_sensor_without_guessing_status(initial, opened):
    """Exercise the real universal handler and wait for authoritative REST status."""
    resource = _water_sensor(initial)
    bridge = SimpleNamespace(events=pyadc.EventBroker(), request_reconcile=MagicMock(), get=AsyncMock())
    controller = WaterSensorController(bridge)
    controller._resources[resource.id] = resource
    message = MagicMock(spec=EventWSMessage)
    message.subtype = ResourceEventType.Opened if opened else ResourceEventType.Closed
    message.full_device_id = resource.id
    message.device_id = 1
    await controller._base_handle_event(RawResourceEventMessage(ws_message=message))
    current = controller.get(resource.id)
    assert current.attributes.state.value == initial
    assert current.attributes.desired_state is None
    bridge.request_reconcile.assert_called_once_with("water issue status event")
    bridge.get.assert_not_awaited()
    # A fresh REST response can then change the state; the event did not pick it.
    refreshed = _water_sensor(11 if initial == 10 else 10)
    await controller._refresh(pre_fetched=[refreshed.api_resource])
    assert controller.get(resource.id).attributes.state == refreshed.attributes.state


@pytest.mark.parametrize(("initial", "opened"), [(state, opened) for state in range(7) for opened in (True, False)])
async def test_ordinary_water_events_use_water_state_semantics(initial, opened):
    """Water restoration/activation uses DRY/WET, preserving immediate on/off behavior."""
    resource = _water_sensor(initial)
    bridge = SimpleNamespace(events=pyadc.EventBroker(), request_reconcile=MagicMock())
    controller = WaterSensorController(bridge)
    controller._resources[resource.id] = resource
    message = MagicMock(spec=EventWSMessage)
    message.subtype = ResourceEventType.Opened if opened else ResourceEventType.Closed
    message.full_device_id = resource.id
    message.device_id = 1
    await controller._base_handle_event(RawResourceEventMessage(ws_message=message))
    assert controller.get(resource.id).attributes.state.value == (6 if opened else 5)
    bridge.request_reconcile.assert_not_called()


def test_resource_refresh_updates_the_entity_classification(hass):
    """A startup unknown must not permanently freeze the moisture device class."""
    resource = _water_sensor(0)
    hub = SimpleNamespace(available=True, api=SimpleNamespace(
        sensors={}, water_sensors={resource.id: resource},
        managed_devices={resource.id: resource}, active_system=None,
    ))
    entity = binary_sensor.AdcBinarySensorEntity(hub, resource.id, binary_sensor.ENTITY_DESCRIPTIONS[0])
    entity.hass = hass
    entity.entity_id = "binary_sensor.synthetic_water"
    unique_id = entity.unique_id
    message = pyadc.ResourceEventMessage(topic=pyadc.EventBrokerTopic.RESOURCE_UPDATED, id=resource.id)
    for state, expected in [(0, BinarySensorDeviceClass.MOISTURE), (10, BinarySensorDeviceClass.PROBLEM),
                            (11, BinarySensorDeviceClass.PROBLEM), (5, BinarySensorDeviceClass.MOISTURE)]:
        resource.attributes.state = pyadc.sensor.SensorState(state)
        entity.update_state(message)
        assert entity.device_class == expected
        entity.async_write_ha_state()
        assert hass.states.get(entity.entity_id).attributes["device_class"] == expected
        assert entity.unique_id == unique_id
        assert entity.is_on is (True if state == 10 else None if state == 0 else False)


async def test_reconcile_retains_reported_desired_state_until_rest():
    """Generic water events must not fabricate either current or desired issue state."""
    resource = _water_sensor(10)
    resource.attributes.desired_state = pyadc.sensor.SensorState.OK
    resource.api_resource.attributes["desiredState"] = 11
    bridge = SimpleNamespace(events=pyadc.EventBroker(), request_reconcile=MagicMock())
    controller = WaterSensorController(bridge)
    controller._resources[resource.id] = resource
    message = MagicMock(spec=EventWSMessage)
    message.subtype = ResourceEventType.Opened
    message.full_device_id = resource.id
    message.device_id = 1
    await controller._base_handle_event(RawResourceEventMessage(ws_message=message))
    assert controller.get(resource.id).attributes.state == pyadc.sensor.SensorState.ISSUE
    assert controller.get(resource.id).attributes.desired_state == pyadc.sensor.SensorState.OK


@pytest.mark.parametrize(("state", "expected"), [(0, None), (1, False), (2, True), (5, False), (6, True), (10, True), (11, False)])
def test_known_inline_flo_status_is_problem_without_reinterpreting_state(state, expected):
    """Known inline device metadata distinguishes status from a moisture puck."""
    resource = _water_sensor(state, model=10541, manufacturer="Moen")
    hub = SimpleNamespace(api=SimpleNamespace(sensors={}, water_sensors={resource.id: resource}))
    assert binary_sensor.device_class_fn(hub, resource.id) == BinarySensorDeviceClass.PROBLEM
    assert binary_sensor.is_on_fn(hub, resource.id) is expected


@pytest.mark.parametrize(("model", "manufacturer", "name"), [
    (None, "Moen", "Flo Shutoff Sensor"),
    (None, None, "Flo Shutoff Sensor"),
    (10507, "Qolsys", "Water sensor"),
    (99999, "Moen", "Moen leak detector"),
])
def test_names_and_brand_do_not_reclassify_unknown_or_separate_leak_devices(model, manufacturer, name):
    """Only known model identity or explicit Issue/OK status can select Problem."""
    resource = _water_sensor(6, model=model, manufacturer=manufacturer, name=name)
    hub = SimpleNamespace(api=SimpleNamespace(sensors={}, water_sensors={resource.id: resource}))
    assert binary_sensor.device_class_fn(hub, resource.id) == BinarySensorDeviceClass.MOISTURE
    assert binary_sensor.is_on_fn(hub, resource.id) is True


async def test_inline_flo_class_survives_live_generic_water_events(hass):
    """Generic activation/restoration retains Problem without changing state codes."""
    resource = _water_sensor(5, model=10541)
    bridge = SimpleNamespace(events=pyadc.EventBroker(), request_reconcile=MagicMock())
    controller = WaterSensorController(bridge)
    controller._resources[resource.id] = resource
    hub = SimpleNamespace(available=True, api=SimpleNamespace(
        sensors={}, water_sensors=controller, managed_devices={resource.id: resource}, active_system=None,
    ))
    entity = binary_sensor.AdcBinarySensorEntity(hub, resource.id, binary_sensor.ENTITY_DESCRIPTIONS[0])
    entity.hass = hass
    entity.entity_id = "binary_sensor.synthetic_inline_flo"
    unique_id = entity.unique_id
    for subtype, state in [(ResourceEventType.Opened, "on"), (ResourceEventType.Closed, "off")]:
        message = MagicMock(spec=EventWSMessage)
        message.subtype, message.full_device_id, message.device_id = subtype, resource.id, 1
        await controller._base_handle_event(RawResourceEventMessage(ws_message=message))
        entity.update_state(pyadc.ResourceEventMessage(topic=pyadc.EventBrokerTopic.RESOURCE_UPDATED, id=resource.id))
        entity.async_write_ha_state()
        actual = hass.states.get(entity.entity_id)
        assert actual.state == state
        assert actual.attributes["device_class"] == BinarySensorDeviceClass.PROBLEM
        assert entity.unique_id == unique_id
    bridge.request_reconcile.assert_not_called()
