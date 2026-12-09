"""Button-press event regression coverage, based on upstream PR #575."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from _pyalarmdotcomajax.events import DeviceActivityMessage, EventBroker, EventBrokerTopic
from _pyalarmdotcomajax.websocket.client import WebSocketClient
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.alarmdotcom import event as platform
from custom_components.alarmdotcom.const import DOMAIN

DOORBELL = "test-unit-21"
OTHER_CAMERA = "test-unit-22"
# Use numeric synthetic IDs in the frame (as the API does).
PRESS_FRAME = {"UnitId": 12345, "DeviceId": 21, "EventType": 136, "DeviceType": 11}


def test_doorbell_press_uses_narrow_activity_path():
    """Known press events are published; unrelated events keep their existing path."""
    broker = EventBroker()
    client = WebSocketClient(SimpleNamespace(events=broker))
    received = []
    broker.subscribe(EventBrokerTopic.DEVICE_ACTIVITY, received.append)
    assert client._emit_device_activity(PRESS_FRAME)
    assert received == [DeviceActivityMessage(id="12345-21", event_type=136)]
    assert not client._emit_device_activity({"UnitId": 12345, "DeviceId": 21, "EventType": 78})
    assert len(received) == 1


async def test_only_doorbell_entities_ring(hass):
    """The shared inventory yields named doorbells only, and presses are ID scoped."""
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    hub = SimpleNamespace(api=SimpleNamespace(lights=[], events=EventBroker()), available=True)
    session = SimpleNamespace(get_camera_list=AsyncMock(return_value=[
        {"id": DOORBELL, "description": "Porch", "isDoorbellCamera": True},
        {"id": OTHER_CAMERA, "isDoorbellCamera": False},
    ]))
    entry.runtime_data = SimpleNamespace(hub=hub, camera_session=session)
    entities = []
    await platform.async_setup_entry(hass, entry, entities.extend)
    assert [entity.unique_id for entity in entities] == [f"{DOORBELL}_doorbell"]
    doorbell = entities[0]
    assert doorbell.device_info["name"] == "Porch"
    assert doorbell.device_info["identifiers"] == {(DOMAIN, f"camera_{DOORBELL}")}
    doorbell.hass = hass
    doorbell.entity_id = "event.porch_doorbell"
    doorbell.async_write_ha_state = MagicMock()
    await doorbell.async_added_to_hass()
    hub.api.events.publish(DeviceActivityMessage(id=OTHER_CAMERA, event_type=136))
    hub.api.events.publish(DeviceActivityMessage(id=DOORBELL, event_type=71))
    doorbell.async_write_ha_state.assert_not_called()
    hub.api.events.publish(DeviceActivityMessage(id=DOORBELL, event_type=136))
    assert doorbell.state_attributes["event_type"] == "ring"
    doorbell.async_write_ha_state.assert_called_once()
    await doorbell.async_will_remove_from_hass()
