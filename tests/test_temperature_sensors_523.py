"""Standalone temperature resources from issue 523's catalog shape."""
import asyncio
from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import custom_components.alarmdotcom  # noqa: F401  # isort: skip
from _pyalarmdotcomajax.controllers.device_catalogs import DeviceCatalogController
from _pyalarmdotcomajax.controllers.temperature_sensors import RemoteTemperatureSensorController
from _pyalarmdotcomajax.events import EventBroker
from _pyalarmdotcomajax.models.jsonapi import Resource
from _pyalarmdotcomajax.websocket.client import RawResourceEventMessage
from _pyalarmdotcomajax.websocket.messages import PropertyChangeWSMessage, ResourcePropertyChangeType
from homeassistant.const import UnitOfTemperature
from homeassistant.setup import async_setup_component

from custom_components.alarmdotcom import sensor


def resource(index=1, **changes):
    """Synthetic values with observed field names; no reporter identifiers."""
    attributes = {
        "description": f"Synthetic temperature {index}", "ambientTemp": 20 + index,
        "state": 1, "isPaired": False, "supportsPairing": False,
        "tempForwardingActive": False, "supportsHumidity": index > 5,
        "humidityLevel": 40 if index > 5 else 0, "isMalfunctioning": False,
        "hasState": True, "batteryLevelNull": None, "batteryLevelClassification": None,
        "canBeSaved": False, "canConfirmStateChange": False,
        "canReceiveCommands": False, "hasPermissionToChangeState": False,
        "remoteCommandsEnabled": False,
    }
    attributes.update(changes)
    return Resource.from_dict({"id": f"synthetic-system-{index}",
        "type": "devices/remote-temperature-sensor", "attributes": attributes,
        "relationships": {"system": {"data": {"id": "synthetic-system", "type": "systems/system"}},
                          "thermostat": {"data": None}, "stateInfo": {"data": None}}})


def controllers(*, celsius=True):
    """Build real controllers with read-only mocked transport."""
    bridge = SimpleNamespace(events=EventBroker(), auth_controller=SimpleNamespace(use_celsius=celsius),
                             get=AsyncMock(), post=AsyncMock(), request_reconcile=MagicMock())
    catalog = DeviceCatalogController(bridge)
    temperature = RemoteTemperatureSensorController(bridge, catalog)
    return bridge, catalog, temperature


def make_hub(hass, temperature):
    """Keep managed-device lookup connected to the real controller storage."""
    return SimpleNamespace(hass=hass, config_entry=SimpleNamespace(entry_id="synthetic-entry"),
        api=SimpleNamespace(managed_devices=temperature._resources,
            remote_temperature_sensors=temperature,
            active_system=SimpleNamespace(id="synthetic-system"),
            partitions=SimpleNamespace(get_device_partition=lambda _: None),
            get_controller=lambda _: temperature), available=True)


async def test_catalog_initialization_is_complete_before_entities_are_discovered():
    """The first catalog delivery is awaited, not a race against HA platform setup."""
    bridge, catalog, temperature = controllers()
    catalog._included_resources = [resource(i) for i in range(1, 8)]
    await temperature.initialize()
    assert len(temperature.items) == 7
    assert temperature.items[0].attributes.ambient_temp == 21
    assert all(item.attributes.uses_celsius for item in temperature.items)
    bridge.get.assert_not_awaited()
    bridge.post.assert_not_awaited()


@pytest.mark.parametrize(("celsius", "unit"), [(True, UnitOfTemperature.CELSIUS), (False, UnitOfTemperature.FAHRENHEIT)])
async def test_entity_reports_account_unit_and_updates_without_thermostat_commands(hass, celsius, unit):
    """Expose native profile units without double conversion or a writable climate entity."""
    bridge, _catalog, temperature = controllers(celsius=celsius)
    await temperature._refresh(pre_fetched=[resource(1, ambientTemp=0)])
    hub = make_hub(hass, temperature)
    description = next(d for d in sensor.ENTITY_DESCRIPTIONS if d.key == "ambient_temp")
    entity = sensor.AdcSensorEntity(hub=hub, resource_id=temperature.items[0].id, description=description)
    assert entity.native_value == 0
    assert entity.native_unit_of_measurement == unit
    await temperature._refresh(pre_fetched=[resource(1, ambientTemp=23.5)])
    hub.api.managed_devices = {x.id: x for x in temperature}
    entity.update_state(sensor.pyadc.ResourceEventMessage(topic=sensor.pyadc.EventBrokerTopic.RESOURCE_UPDATED, id=entity.resource_id))
    assert entity.native_value == 23.5
    bridge.post.assert_not_awaited()


@pytest.mark.parametrize("value", [None, True, "bad", "23", float("nan"), float("inf"), float("-inf")])
async def test_unusable_readings_stay_unknown(value):
    """Malformed or absent readings must not turn into a plausible temperature."""
    _bridge, _catalog, temperature = controllers()
    await temperature._refresh(pre_fetched=[resource(1, ambientTemp=value)])
    assert temperature.items[0].attributes.ambient_temp is None


@pytest.mark.parametrize("value", [-20, -1, 0, 22.5])
async def test_real_negative_and_zero_temperatures_are_retained(value):
    """Do not import mobile sentinel rules into the web resource."""
    _bridge, _catalog, temperature = controllers()
    await temperature._refresh(pre_fetched=[resource(1, ambientTemp=value)])
    assert temperature.items[0].attributes.ambient_temp == value


@pytest.mark.parametrize("value", [None, True, -1, 101, float("nan")])
async def test_invalid_humidity_stays_unknown(value):
    """Bad humidity cannot become an apparently valid measurement."""
    _bridge, _catalog, temperature = controllers()
    await temperature._refresh(pre_fetched=[resource(6, humidityLevel=value)])
    assert temperature.items[0].attributes.humidity_level is None


async def test_real_platform_creates_temperature_humidity_and_updates_via_catalog(hass):
    """Exercise platform discovery, HA state, controller events and malfunction recovery."""
    bridge, catalog, temperature = controllers()
    catalog._included_resources = [resource(i) for i in range(1, 8)]
    await temperature.initialize()
    hub = make_hub(hass, temperature)
    hub.api.water_meters = []
    hub.api.subscribe = lambda callback, ids: bridge.events.subscribe([
        sensor.pyadc.EventBrokerTopic.RESOURCE_ADDED,
        sensor.pyadc.EventBrokerTopic.RESOURCE_UPDATED,
        sensor.pyadc.EventBrokerTopic.RESOURCE_DELETED], callback, ids)
    entry = SimpleNamespace(runtime_data=SimpleNamespace(hub=hub,
        auto_off_manager=SimpleNamespace(get_all_active=dict),
        activity_feed_tracker=SimpleNamespace(get_recent_activity=list)))
    added = []
    with patch.object(sensor, "cleanup_orphaned_entities_and_devices", AsyncMock()):
        await sensor.async_setup_entry(hass, entry, added.extend)
    temperature_entities = [e for e in added if isinstance(e, sensor.AdcSensorEntity) and e.entity_description.key == "ambient_temp"]
    humidity_entities = [e for e in added if isinstance(e, sensor.AdcSensorEntity) and e.entity_description.key == "humidity_level"]
    assert len(temperature_entities) == 7
    assert len(humidity_entities) == 2
    assert len({e.unique_id for e in temperature_entities + humidity_entities}) == 9
    assert await async_setup_component(hass, "sensor", {})
    await hass.data["sensor"].async_add_entities(temperature_entities + humidity_entities)
    entity = temperature_entities[0]
    assert hass.states.get(entity.entity_id).state == "21.0"
    assert hass.states.get(entity.entity_id).attributes["unit_of_measurement"] == UnitOfTemperature.CELSIUS
    assert entity.device_info.identifiers == {(sensor.DOMAIN, "synthetic-system-1")}

    # Use the real provider refresh, including asynchronous delivery to dependents.
    bridge.get.return_value = SimpleNamespace(data=Resource.from_dict({
        "id": "synthetic-system", "type": "settings/manage-devices/device-catalog", "attributes": {}}),
        included=[resource(i, ambientTemp=25 if i == 1 else 22) for i in range(1, 8)])
    catalog._target_device_ids.add("synthetic-system")
    await catalog._refresh()
    await asyncio.gather(*list(catalog._background_tasks))
    await hass.async_block_till_done()
    assert hass.states.get(entity.entity_id).state == "25.0"

    await temperature._refresh(pre_fetched=[resource(i, isMalfunctioning=i == 1) for i in range(1, 8)])
    await hass.async_block_till_done()
    assert hass.states.get(entity.entity_id).state == "unavailable"
    await temperature._refresh(pre_fetched=[resource(i, ambientTemp=0) for i in range(1, 8)])
    await hass.async_block_till_done()
    assert hass.states.get(entity.entity_id).state == "0.0"
    bridge.post.assert_not_awaited()
    temperature._api_data_unsubscribe()


async def test_temperature_notification_reconciles_instead_of_copying_raw_units():
    """A hundredths-F delta must not become a profile-unit reading."""
    bridge, _catalog, temperature = controllers()
    await temperature._refresh(pre_fetched=[resource(1)])
    message = PropertyChangeWSMessage(unit_id="synthetic-system", device_id=1,
        subtype=ResourcePropertyChangeType.AmbientTemperature, value=7700)
    await temperature._base_handle_event(RawResourceEventMessage(ws_message=message))
    assert temperature.items[0].attributes.ambient_temp == 21
    bridge.request_reconcile.assert_called_once()
    bridge.post.assert_not_awaited()


async def test_absent_feature_initializes_without_endpoint_probe():
    """No remote sensors must not cause a speculative API request."""
    bridge, _catalog, temperature = controllers()
    await temperature.initialize(target_device_ids=[])
    assert temperature.items == []
    bridge.get.assert_not_awaited()
    bridge.post.assert_not_awaited()


async def test_initial_delivery_failure_can_be_retried():
    """A failed subscriber is removed and initialization is retriable."""
    _bridge, catalog, temperature = controllers()
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(temperature, "_refresh", AsyncMock(side_effect=TimeoutError))
        with pytest.raises(TimeoutError):
            await temperature.initialize()
    assert not temperature.initialized
    assert not catalog._api_data_receivers[temperature.resource_type]
    catalog._included_resources = [resource(1)]
    await temperature.initialize()
    assert len(temperature.items) == 1


async def test_humidity_zero_and_existing_battery_metadata_are_preserved(hass):
    """Supporting temperature must retain real zero readings and existing diagnostics."""
    _bridge, _catalog, temperature = controllers()
    await temperature._refresh(pre_fetched=[resource(6, humidityLevel=0, batteryLevelNull=0,
        batteryLevelClassification=1)])
    hub = make_hub(hass, temperature)
    device_id = temperature.items[0].id
    assert sensor.remote_humidity_supported_fn(hub, device_id)
    assert sensor.remote_humidity_native_value_fn(hub, device_id) == 0
    assert sensor.battery_percentage_native_value_fn(hub, device_id) == 0
    assert sensor.battery_classification_native_value_fn(hub, device_id) == "Low"


async def test_loading_and_missing_resource_are_unavailable(hass):
    """Loading or removed sensors must not remain apparently available."""
    _bridge, _catalog, temperature = controllers()
    await temperature._refresh(pre_fetched=[resource(1, state=-1)])
    hub = make_hub(hass, temperature)
    assert not sensor.remote_temperature_available_fn(hub, "synthetic-system-1")
    assert not sensor.remote_temperature_available_fn(hub, "missing")
    assert sensor.remote_temperature_native_value_fn(hub, "missing") is None


async def test_non_remote_resources_do_not_create_temperature_entities(hass):
    """Names and unrelated resource types are not proof of standalone support."""
    _bridge, _catalog, temperature = controllers()
    commercial = resource(1)
    commercial.type = "devices/commercial-temperature-sensor"
    await temperature._refresh(pre_fetched=[commercial])
    assert not temperature.items
    hub = make_hub(hass, temperature)
    assert not sensor.remote_temperature_supported_fn(hub, commercial.id)
    assert not sensor.remote_humidity_supported_fn(hub, commercial.id)


@pytest.mark.parametrize("flag", [None, False, 0, 1, "false", "true", [], {}])
async def test_humidity_requires_an_explicit_boolean_capability(hass, flag):
    """Do not expose humidity from truthy malformed capability markers."""
    _bridge, _catalog, temperature = controllers()
    await temperature._refresh(pre_fetched=[resource(6, supportsHumidity=flag)])
    hub = make_hub(hass, temperature)
    assert not sensor.remote_humidity_supported_fn(hub, "synthetic-system-6")


@pytest.mark.parametrize(("celsius", "reading"), [(True, 20), (False, 68)])
async def test_ha_converts_native_temperature_to_display_unit_once(hass, celsius, reading):
    """HA must convert Fahrenheit-native readings once rather than display raw Fahrenheit as Celsius."""
    _bridge, _catalog, temperature = controllers(celsius=celsius)
    await temperature._refresh(pre_fetched=[resource(1, ambientTemp=reading)])
    hub = make_hub(hass, temperature)
    hub.api.subscribe = lambda *_args: lambda: None
    description = next(d for d in sensor.ENTITY_DESCRIPTIONS if d.key == "ambient_temp")
    entity = sensor.AdcSensorEntity(hub=hub, resource_id="synthetic-system-1", description=description)
    assert await async_setup_component(hass, "sensor", {})
    await hass.data["sensor"].async_add_entities([entity])
    state = hass.states.get(entity.entity_id)
    assert float(state.state) == 20
    assert state.attributes["unit_of_measurement"] == UnitOfTemperature.CELSIUS
    assert state.attributes["device_class"] == "temperature"
    assert state.attributes["state_class"] == "measurement"


async def test_resource_metadata_is_fully_initialized():
    """The new resource must remain safe to inspect and serialize as a dataclass."""
    _bridge, _catalog, temperature = controllers()
    await temperature._refresh(pre_fetched=[resource(1)])
    device = temperature.items[0]
    assert device.model is None
    assert asdict(device)["model"] is None
    assert "RemoteTemperatureSensor" in repr(device)
