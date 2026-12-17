"""Reject duplicate systems before their service devices enter the registry."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import CoreState
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import label_registry as lr
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry

import custom_components.alarmdotcom as component
from custom_components.alarmdotcom.const import DOMAIN
from custom_components.alarmdotcom.hub import AlarmHub


def _bridge(system_id):
    """Supply read-only initialized data without logging into a real account."""
    api = MagicMock()
    api.initialize = AsyncMock()
    api.close = AsyncMock()
    api.start_event_monitoring = AsyncMock()
    api.active_system = SimpleNamespace(id=system_id, name="Synthetic system")
    api.locks = []
    return api


async def test_duplicate_real_hub_initialization_does_not_leave_registry_device(hass):
    """Exercise actual hub initialization, HA setup failure and device persistence."""
    hass.set_state(CoreState.not_running)
    registry = dr.async_get(hass)
    first, second = [MockConfigEntry(domain=DOMAIN, data={"username": "synthetic", "password": "synthetic"}) for _ in range(2)]
    for entry in (first, second):
        entry.add_to_hass(hass)
    # An artifact left by the old ordering must be removed, not only avoided.
    stale = registry.async_get_or_create(config_entry_id=second.entry_id,
        identifiers={(DOMAIN, "synthetic-system")}, entry_type=dr.DeviceEntryType.SERVICE, model="Security System")
    bridges = [_bridge("synthetic-system"), _bridge("synthetic-system")]
    camera = MagicMock(owns_session=False, ajax_key="synthetic")
    camera.close = AsyncMock()
    with (
        patch("custom_components.alarmdotcom.hub._AlarmBridgeWithHeartbeat", side_effect=bridges),
        patch.object(component.AlarmCameraSession, "from_alarm_bridge", return_value=camera),
        patch("homeassistant.config_entries.ConfigEntries.async_forward_entry_setups", return_value=True),
        patch("homeassistant.config_entries.ConfigEntries.async_unload_platforms", return_value=True),
    ):
        assert await hass.config_entries.async_setup(first.entry_id)
        await hass.async_block_till_done()
        if second.state == ConfigEntryState.NOT_LOADED:
            assert not await hass.config_entries.async_setup(second.entry_id)
        assert first.state == ConfigEntryState.LOADED
        assert second.state == ConfigEntryState.SETUP_ERROR
        # Cleanup is deferred until reference-bearing integrations are loaded.
        assert registry.async_get(stale.id) is not None
        assert await async_setup_component(hass, "automation", {})
        assert await async_setup_component(hass, "script", {})
        await hass.async_start()
        await hass.async_block_till_done()
        assert len(dr.async_entries_for_config_entry(registry, first.entry_id)) == 1
        assert dr.async_entries_for_config_entry(registry, second.entry_id) == []
        assert registry.async_get(stale.id) is None
        bridges[1].close.assert_awaited_once()
        bridges[0].close.assert_not_awaited()
        await hass.config_entries.async_unload(first.entry_id)
        assert not hass.data[DOMAIN + "_system_owners"]


async def test_registration_reuses_existing_device_and_preserves_metadata(hass):
    """The accepted entry keeps its existing registry ID, name and device links."""
    entry = MockConfigEntry(domain=DOMAIN, data={"username": "synthetic", "password": "synthetic"})
    entry.add_to_hass(hass)
    registry = dr.async_get(hass)
    old = registry.async_get_or_create(config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "synthetic-system")}, name="Old name", entry_type=dr.DeviceEntryType.SERVICE)
    registry.async_update_device(old.id, name_by_user="User chosen name")
    child = registry.async_get_or_create(config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "synthetic-child")}, via_device_id=old.id)
    hub = AlarmHub(hass, entry)
    hub.api = _bridge("synthetic-system")
    hub.register_system_device()
    assert registry.async_get(old.id).name_by_user == "User chosen name"
    assert registry.async_get(child.id).via_device_id == old.id
    assert len(dr.async_entries_for_config_entry(registry, entry.entry_id)) == 2


async def test_registration_failure_closes_session_and_releases_claim_for_retry(hass):
    """A registry error must not leave a live session or permanently reserve the system."""
    entry = MockConfigEntry(domain=DOMAIN, data={"username": "synthetic", "password": "synthetic"})
    entry.add_to_hass(hass)
    api = _bridge("synthetic-system")
    camera = MagicMock(owns_session=False, ajax_key="synthetic")
    camera.close = AsyncMock()
    with (
        patch("custom_components.alarmdotcom.hub._AlarmBridgeWithHeartbeat", return_value=api),
        patch.object(component.AlarmCameraSession, "from_alarm_bridge", return_value=camera),
        patch("homeassistant.config_entries.ConfigEntries.async_forward_entry_setups", return_value=True),
        patch("homeassistant.config_entries.ConfigEntries.async_unload_platforms", return_value=True),
    ):
        with patch.object(AlarmHub, "register_system_device", side_effect=OSError("synthetic-registry-error")):
            assert not await hass.config_entries.async_setup(entry.entry_id)
        assert entry.state == ConfigEntryState.SETUP_ERROR
        api.close.assert_awaited_once()
        assert not hass.data[DOMAIN + "_system_owners"]
        assert dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id) == []
        assert await hass.config_entries.async_reload(entry.entry_id)
        assert entry.state == ConfigEntryState.LOADED
        await hass.config_entries.async_unload(entry.entry_id)
        assert not hass.data[DOMAIN + "_system_owners"]


async def test_different_systems_still_register_their_own_hubs(hass):
    """Multiple real systems remain supported without false duplicate rejection."""
    entries = [MockConfigEntry(domain=DOMAIN, data={"username": "synthetic", "password": "synthetic"}) for _ in range(2)]
    for entry in entries:
        entry.add_to_hass(hass)
    bridges = [_bridge("first-system"), _bridge("second-system")]
    camera = MagicMock(owns_session=False, ajax_key="synthetic")
    camera.close = AsyncMock()
    with (
        patch("custom_components.alarmdotcom.hub._AlarmBridgeWithHeartbeat", side_effect=bridges),
        patch.object(component.AlarmCameraSession, "from_alarm_bridge", return_value=camera),
        patch("homeassistant.config_entries.ConfigEntries.async_forward_entry_setups", return_value=True),
        patch("homeassistant.config_entries.ConfigEntries.async_unload_platforms", return_value=True),
    ):
        assert await hass.config_entries.async_setup(entries[0].entry_id)
        await hass.async_block_till_done()
        if entries[1].state == ConfigEntryState.NOT_LOADED:
            assert await hass.config_entries.async_setup(entries[1].entry_id)
        assert all(entry.state == ConfigEntryState.LOADED for entry in entries)
        registry = dr.async_get(hass)
        hubs = [dr.async_entries_for_config_entry(registry, entry.entry_id) for entry in entries]
        assert all(len(devices) == 1 for devices in hubs)
        assert hubs[0][0].id != hubs[1][0].id
        for entry in entries:
            await hass.config_entries.async_unload(entry.entry_id)
        assert not hass.data[DOMAIN + "_system_owners"]


@pytest.mark.parametrize("reason", ["entity", "disabled_entity", "child", "native_child", "custom_name", "different_system", "no_owner", "owner_loading", "owner_failed", "active_candidate", "candidate_reloading", "shared_record", "startup", "references_not_loaded", "no_owner_hub", "extra_identifier", "connection", "wrong_type", "wrong_model", "automation_ref", "script_ref", "labels", "area", "disabled_device"])
async def test_duplicate_cleanup_preserves_used_or_unverified_hubs(hass, reason):
    """Verified identity alone never authorizes deleting a hub with dependencies."""
    owner_state = ConfigEntryState.SETUP_IN_PROGRESS if reason == "owner_loading" else ConfigEntryState.LOADED
    if reason == "owner_failed":
        owner_state = ConfigEntryState.SETUP_ERROR
    first = MockConfigEntry(domain=DOMAIN, state=owner_state)
    candidate_state = ConfigEntryState.LOADED if reason == "active_candidate" else ConfigEntryState.SETUP_ERROR
    if reason == "candidate_reloading":
        candidate_state = ConfigEntryState.SETUP_IN_PROGRESS
    second = MockConfigEntry(domain=DOMAIN, state=candidate_state)
    hass.set_state(CoreState.not_running if reason == "startup" else CoreState.running)
    hass.config.components.add("automation")
    hass.config.components.add("script")
    for entry in (first, second):
        entry.add_to_hass(hass)
        entry.runtime_data = SimpleNamespace(hub=SimpleNamespace(close=AsyncMock(return_value=True)),
            camera_session=None, auto_off_manager=SimpleNamespace(async_unload=AsyncMock()),
            activity_feed_tracker=SimpleNamespace(async_stop=MagicMock()))
    registry = dr.async_get(hass)
    if reason == "references_not_loaded":
        hass.config.components.remove("script")
    if reason != "no_owner_hub":
        registry.async_get_or_create(config_entry_id=first.entry_id, identifiers={(DOMAIN, "synthetic-system")},
            entry_type=dr.DeviceEntryType.SERVICE, model="Security System")
    system = "other-system" if reason == "different_system" else "synthetic-system"
    identifiers = {(DOMAIN, system)}
    if reason == "extra_identifier":
        identifiers.add((DOMAIN, "synthetic-other-id"))
    extra = {} if reason == "wrong_type" else {"entry_type": dr.DeviceEntryType.SERVICE}
    duplicate = registry.async_get_or_create(config_entry_id=second.entry_id, identifiers=identifiers,
        connections={("mac", "02:00:00:00:00:01")} if reason == "connection" else set(),
        model="Other" if reason == "wrong_model" else "Security System", **extra)
    if reason in ("entity", "disabled_entity"):
        kwargs = {"disabled_by": er.RegistryEntryDisabler.USER} if reason == "disabled_entity" else {}
        er.async_get(hass).async_get_or_create("sensor", DOMAIN, "synthetic-entity", device_id=duplicate.id,
            config_entry=second, **kwargs)
    if reason == "child":
        registry.async_get_or_create(config_entry_id=second.entry_id,
            identifiers={(DOMAIN, "synthetic-child")}, via_device_id=duplicate.id)
    if reason == "native_child":
        registry.async_get_or_create_child(config_entry_id=second.entry_id,
            identifiers={(DOMAIN, "synthetic-native-child")}, parent_device_id=duplicate.id)
    if reason == "custom_name":
        registry.async_update_device(duplicate.id, name_by_user="User chosen hub")
    if reason == "labels":
        registry.async_update_device(duplicate.id, labels={lr.async_get(hass).async_create("Synthetic label").label_id})
    if reason == "area":
        registry.async_update_device(duplicate.id, area_id=ar.async_get(hass).async_create("Synthetic area").id)
    if reason == "disabled_device":
        registry.async_update_device(duplicate.id, disabled_by=dr.DeviceEntryDisabler.USER)
    if reason != "no_owner":
        component._claim_system(hass, first, "synthetic-system")
    with (
        patch.object(component, "automations_with_device", return_value=["automation.synthetic"] if reason == "automation_ref" else []),
        patch.object(component, "scripts_with_device", return_value=["script.synthetic"] if reason == "script_ref" else []),
    ):
        if reason == "shared_record":
            owner = registry.async_get_device_by_identifier((DOMAIN, "synthetic-system"), first.entry_id)
            with patch.object(registry, "async_get_device_by_identifier", return_value=owner):
                component._remove_unused_duplicate_hub(hass, second, "synthetic-system")
        else:
            component._remove_unused_duplicate_hub(hass, second, "synthetic-system")
    assert registry.async_get(duplicate.id) is not None


async def test_cleanup_preserves_real_script_device_reference(hass):
    """A loaded script can reference a zero-entity hub directly by device ID."""
    first = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.LOADED)
    second = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.SETUP_ERROR)
    for entry in (first, second):
        entry.add_to_hass(hass)
        entry.runtime_data = SimpleNamespace(hub=SimpleNamespace(close=AsyncMock(return_value=True)),
            camera_session=None, auto_off_manager=SimpleNamespace(async_unload=AsyncMock()),
            activity_feed_tracker=SimpleNamespace(async_stop=MagicMock()))
    registry = dr.async_get(hass)
    for entry in (first, second):
        registry.async_get_or_create(config_entry_id=entry.entry_id, identifiers={(DOMAIN, "synthetic-system")},
            entry_type=dr.DeviceEntryType.SERVICE, model="Security System")
    duplicate = registry.async_get_device_by_identifier((DOMAIN, "synthetic-system"), second.entry_id)
    component._claim_system(hass, first, "synthetic-system")
    assert await async_setup_component(hass, "automation", {})
    assert await async_setup_component(hass, "script", {"script": {"keep_hub": {"sequence": [
        {"action": "homeassistant.update_entity", "target": {"device_id": duplicate.id}},
    ]}}})
    assert component.scripts_with_device(hass, duplicate.id)
    component._remove_unused_duplicate_hub(hass, second, "synthetic-system")
    assert registry.async_get(duplicate.id) is not None
