"""Doorbell button press events."""
# ruff: noqa: I001

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import custom_components.alarmdotcom  # noqa: F401  (puts the bundled library on sys.path)
from _pyalarmdotcomajax.events import DeviceActivityMessage, EventBroker, EventBrokerTopic
from _pyalarmdotcomajax.websocket.client import WebSocketClient
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.alarmdotcom import event as platform
from custom_components.alarmdotcom.const import DOMAIN

DOORBELL = "12345-2048"
INDOOR_CAMERA = "12345-2049"

# Shape of a real press frame from an ADC-VDB750, with identifiers replaced.
PRESS_FRAME = {
    "EventDateUtc": "2026-12-01T00:41:39.663Z",
    "UnitId": 12345,
    "DeviceId": 2048,
    "EventType": 136,
    "DeviceType": 11,
    "EventValue": 0,
    "QstringForExtraData": "",
}


def test_unmapped_device_events_are_published_without_being_consumed():
    """Events with no dedicated handler reach DEVICE_ACTIVITY but still continue to normal processing."""
    broker = EventBroker()
    client = WebSocketClient(SimpleNamespace(events=broker))
    received = []
    broker.subscribe(EventBrokerTopic.DEVICE_ACTIVITY, received.append)

    assert not client._emit_device_activity(PRESS_FRAME)
    assert received == [DeviceActivityMessage(id=DOORBELL, event_type=136, value=0.0)]

    # Scene and camera analytics events are still consumed.
    assert client._emit_device_activity({"UnitId": 12345, "DeviceId": 2048, "EventType": 71})
    # Frames without a device or an event type publish nothing.
    assert not client._emit_device_activity({"EventType": 136})
    assert not client._emit_device_activity({"UnitId": 1, "DeviceId": 2, "Property": 3})
    assert len(received) == 2


async def _setup_platform(hass, cameras=None, camera_list_error=None):
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    lights = MagicMock()
    lights.__iter__.return_value = []
    hub = SimpleNamespace(api=SimpleNamespace(lights=lights, events=EventBroker()), available=True)
    get_camera_list = AsyncMock(return_value=cameras or [], side_effect=camera_list_error)
    entry.runtime_data = SimpleNamespace(hub=hub, camera_session=SimpleNamespace(get_camera_list=get_camera_list))
    entities = []
    await platform.async_setup_entry(hass, entry, entities.extend)
    return hub, entities


async def _added(hass, entity):
    entity.hass = hass
    entity.entity_id = "event.front_door_doorbell"
    entity.async_write_ha_state = MagicMock()
    await entity.async_added_to_hass()
    return entity


async def test_only_doorbell_cameras_get_a_doorbell_entity(hass):
    """The camera list's isDoorbellCamera flag decides which cameras get the entity."""
    _, entities = await _setup_platform(hass, [
        {"id": DOORBELL, "isDoorbellCamera": True, "deviceModel": "ADC-VDB750"},
        {"id": INDOOR_CAMERA, "isDoorbellCamera": False, "deviceModel": "ADC-V523"},
    ])
    assert [entity.unique_id for entity in entities] == [f"{DOORBELL}_doorbell"]
    assert entities[0].device_info["identifiers"] == {(DOMAIN, f"camera_{DOORBELL}")}


async def test_press_frame_rings_end_to_end(hass):
    """A press frame travels from the WebSocket client to a ring on the doorbell entity."""
    hub, entities = await _setup_platform(hass, [{"id": DOORBELL, "isDoorbellCamera": True}])
    doorbell = await _added(hass, entities[0])

    WebSocketClient(SimpleNamespace(events=hub.api.events))._emit_device_activity(PRESS_FRAME)

    assert doorbell.state_attributes["event_type"] == "ring"
    assert doorbell.async_write_ha_state.call_count == 1


async def test_other_camera_events_do_not_ring(hass, caplog):
    """Motion, analytics and other cameras' presses never ring this doorbell; unmapped codes are logged."""
    hub, entities = await _setup_platform(hass, [{"id": DOORBELL, "isDoorbellCamera": True}])
    doorbell = await _added(hass, entities[0])

    caplog.set_level("DEBUG", logger="custom_components.alarmdotcom.event")
    hub.api.events.publish(DeviceActivityMessage(id=DOORBELL, event_type=78))
    hub.api.events.publish(DeviceActivityMessage(id=DOORBELL, event_type=71, extra="cnff=human"))
    hub.api.events.publish(DeviceActivityMessage(id=INDOOR_CAMERA, event_type=136))

    assert doorbell.async_write_ha_state.call_count == 0
    assert "unmapped event type 78" in caplog.text


async def test_camera_list_failure_does_not_break_the_event_platform(hass):
    """Video permission errors leave the scene events intact and add no doorbell entities."""
    _, entities = await _setup_platform(hass, camera_list_error=RuntimeError("forbidden"))
    assert entities == []


async def test_without_a_camera_session_no_doorbell_is_set_up(hass):
    """Accounts without a camera session skip doorbell setup."""
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    lights = MagicMock()
    lights.__iter__.return_value = []
    hub = SimpleNamespace(api=SimpleNamespace(lights=lights, events=EventBroker()), available=True)
    entry.runtime_data = SimpleNamespace(hub=hub, camera_session=None)
    entities = []
    await platform.async_setup_entry(hass, entry, entities.extend)
    assert entities == []
