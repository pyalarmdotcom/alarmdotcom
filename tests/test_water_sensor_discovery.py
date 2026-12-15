"""Advertised water sensors must not depend on catalog inclusion."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.alarmdotcom import binary_sensor
from custom_components.alarmdotcom._pyalarmdotcomajax.models.jsonapi import Resource
from custom_components.alarmdotcom.const import DOMAIN

pyadc = binary_sensor.pyadc


def _bridge(ids):
    bridge = pyadc.AlarmBridge(username="synthetic", password="synthetic")  # noqa: S106 -- offline fixture
    system = Resource.from_dict({"id": "system", "type": "systems/system", "attributes": {}, "relationships": {
        "waterSensors": {"data": [{"id": id, "type": "devices/water-sensor"} for id in ids]},
    }})
    bridge._available_device_catalogs = MagicMock(active_system_id="system", initialize=AsyncMock())
    bridge._systems = MagicMock(initialize=AsyncMock(), items=[SimpleNamespace(api_resource=system)])
    bridge._device_catalogs.initialize = AsyncMock()
    bridge._partitions = MagicMock(initialize=AsyncMock())
    bridge._auth_controller = MagicMock(has_trouble_conditions_service=False)
    bridge._lights = MagicMock(items=[object()])
    bridge.get = AsyncMock(return_value=SimpleNamespace(data=Resource.from_dict({
        "id": "unit-water", "type": "devices/water-sensor", "attributes": {
            "state": 5, "openClosedStatus": None, "batteryLevelNull": None,
            "batteryLevelClassification": None, "canBeSaved": False,
            "canConfirmStateChange": False, "canReceiveCommands": False,
            "hasPermissionToChangeState": False, "remoteCommandsEnabled": False,
        },
    }), included=[]))
    return bridge


async def test_advertised_water_sensor_loads_without_catalog_inclusion():
    """Fetch an advertised detector through its existing resource endpoint."""
    bridge = _bridge(["unit-water"])
    with patch.object(pyadc.AlarmBridge, "resource_controllers", new_callable=PropertyMock,
                      return_value=[bridge.water_sensors]):
        await bridge.fetch_full_state()
        assert bridge.water_sensors.get("unit-water") is not None
        bridge.get.assert_awaited_once_with(pyadc.base.ResourceType.WATER_SENSOR, "unit-water")


async def test_account_without_water_sensors_does_not_probe_endpoint():
    """Do not request optional device types absent from the system inventory."""
    bridge = _bridge([])
    with patch.object(pyadc.AlarmBridge, "resource_controllers", new_callable=PropertyMock,
                      return_value=[bridge.water_sensors]):
        await bridge.fetch_full_state()
    bridge.get.assert_not_awaited()


def test_water_sensor_entity_uses_its_own_controller():
    """An ordinary sensor controller cannot own a water-only detector."""
    bridge = _bridge([])
    resource = pyadc.water_sensor.WaterSensor(api_resource=bridge.get.return_value.data)
    bridge.water_sensors._resources[resource.id] = resource
    hub = SimpleNamespace(api=bridge)
    description = binary_sensor.ENTITY_DESCRIPTIONS[0]
    assert description.controller_fn(hub, resource.id) is bridge.water_sensors


async def test_discovered_water_sensor_reaches_real_binary_sensor_platform(hass):
    """An advertised water-only detector creates a usable HA entity with its owner."""
    bridge = _bridge(["unit-water"])
    with patch.object(pyadc.AlarmBridge, "resource_controllers", new_callable=PropertyMock,
                      return_value=[bridge.water_sensors]):
        await bridge.fetch_full_state()
    hub = SimpleNamespace(api=bridge, available=True, hass=hass)
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    entry.runtime_data = SimpleNamespace(hub=hub, camera_session=None)
    entities = []
    await binary_sensor.async_setup_entry(hass, entry, entities.extend)
    detector = next(entity for entity in entities if getattr(entity, "entity_description", None)
                    and entity.entity_description.key == "sensor")
    assert detector.controller is bridge.water_sensors
    assert detector.available
    assert detector.is_on is False
    assert detector.device_class == "moisture"


async def test_catalog_only_water_detector_is_preserved():
    """Do not regress devices supplied only by the catalog instead of the system."""
    bridge = _bridge([])
    bridge._device_catalogs._included_resources = [bridge.get.return_value.data]
    with patch.object(pyadc.AlarmBridge, "resource_controllers", new_callable=PropertyMock,
                      return_value=[bridge.water_sensors]):
        await bridge.fetch_full_state()
    assert bridge.water_sensors.get("unit-water") is not None
    bridge.get.assert_not_awaited()


async def test_complete_advertised_catalog_does_not_request_direct_endpoint():
    """Do not require providers with valid catalog data to support a second read."""
    bridge = _bridge(["unit-water"])
    bridge._device_catalogs._included_resources = [bridge.get.return_value.data]
    with patch.object(pyadc.AlarmBridge, "resource_controllers", new_callable=PropertyMock,
                      return_value=[bridge.water_sensors]):
        await bridge.fetch_full_state()
    assert bridge.water_sensors.get("unit-water") is not None
    bridge.get.assert_not_awaited()


async def test_later_catalog_delivery_still_updates_water_detector():
    """Keep the catalog subscription and fresh readings after initial setup."""
    bridge = _bridge(["unit-water"])
    await bridge.water_sensors.initialize(target_device_ids=["unit-water"])
    assert bridge.get.await_count == 1
    resource = bridge.get.return_value.data
    resource.attributes["state"] = 6
    for receiver in bridge._device_catalogs._api_data_receivers[pyadc.base.ResourceType.WATER_SENSOR]:
        await receiver([resource])
    assert bridge.water_sensors.get("unit-water").attributes.state == pyadc.sensor.SensorState.WET
    assert bridge.get.await_count == 1


async def test_initial_empty_catalog_delivery_is_awaited():
    """Subscribers must finish initialization before platform setup can proceed."""
    bridge = _bridge([])
    entered, release = asyncio.Event(), asyncio.Event()
    async def receive(resources):
        assert resources == []
        entered.set()
        await release.wait()
    task = asyncio.create_task(bridge._device_catalogs.subcontroller_data_subscribe(
        [pyadc.base.ResourceType.WATER_SENSOR], receive,
    ))
    await entered.wait()
    assert not task.done()
    release.set()
    unsubscribe = await task
    unsubscribe()


async def test_failed_initial_fallback_can_retry_without_stale_subscription():
    """An initial read failure must not leave a controller stuck as initialized."""
    bridge = _bridge(["unit-water"])
    response = bridge.get.return_value
    bridge.get.side_effect = TimeoutError("synthetic")
    with pytest.raises(TimeoutError, match="synthetic"):
        await bridge.water_sensors.initialize(target_device_ids=["unit-water"])
    assert not bridge.water_sensors.initialized
    assert not bridge._device_catalogs._api_data_receivers[pyadc.base.ResourceType.WATER_SENSOR]
    bridge.get.side_effect = None
    bridge.get.return_value = response
    await bridge.water_sensors.initialize(target_device_ids=["unit-water"])
    assert bridge.water_sensors.get("unit-water") is not None
    assert len(bridge._device_catalogs._api_data_receivers[pyadc.base.ResourceType.WATER_SENSOR]) == 1


async def test_cancelled_initial_fallback_releases_subscription_for_retry():
    """Cancellation must not leave a half-initialized catalog subscriber behind."""
    bridge = _bridge(["unit-water"])
    entered = asyncio.Event()
    async def blocked_get(*_args, **_kwargs):
        entered.set()
        await asyncio.Future()
    response = bridge.get.return_value
    bridge.get.side_effect = blocked_get
    task = asyncio.create_task(bridge.water_sensors.initialize(target_device_ids=["unit-water"]))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not bridge.water_sensors.initialized
    assert not bridge._device_catalogs._api_data_receivers[pyadc.base.ResourceType.WATER_SENSOR]
    bridge.get.side_effect = None
    bridge.get.return_value = response
    await bridge.water_sensors.initialize(target_device_ids=["unit-water"])
    assert bridge.water_sensors.get("unit-water") is not None
