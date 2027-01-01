"""Reject duplicate systems before their service devices enter the registry."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.repairs import issue_handler, repairs_flow_manager
from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.core import CoreState
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import label_registry as lr
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry

import custom_components.alarmdotcom as component
from custom_components.alarmdotcom.const import CONF_MFA_TOKEN, DOMAIN
from custom_components.alarmdotcom.hub import AlarmHub
from custom_components.alarmdotcom.repairs import async_create_fix_flow


def _bridge(system_id):
    """Supply read-only initialized data without logging into a real account."""
    api = MagicMock()
    api.initialize = AsyncMock()
    api.close = AsyncMock()
    api.start_event_monitoring = AsyncMock()
    api.active_system = SimpleNamespace(id=system_id, name="Synthetic system")
    api.locks = []
    return api


@pytest.mark.parametrize("duplicate_count", [1, 2])
async def test_duplicate_real_hub_initialization_does_not_leave_registry_device(hass, duplicate_count):
    """Real setup retires empty legacy entries while preserving the loaded owner."""
    hass.set_state(CoreState.not_running)
    registry = dr.async_get(hass)
    entries = [MockConfigEntry(domain=DOMAIN, data={"username": "synthetic", "password": "synthetic"}) for _ in range(duplicate_count + 1)]
    first, *duplicates = entries
    for entry in entries:
        entry.add_to_hass(hass)
    stale = [registry.async_get_or_create(config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "synthetic-system")}, entry_type=dr.DeviceEntryType.SERVICE, model="Security System") for entry in duplicates]
    bridges = [_bridge("synthetic-system") for _ in entries]
    camera = MagicMock(owns_session=False, ajax_key="synthetic")
    camera.close = AsyncMock()
    with (
        patch("custom_components.alarmdotcom.hub._HAAlarmBridge", side_effect=bridges),
        patch.object(component.AlarmCameraSession, "from_alarm_bridge", return_value=camera),
        patch("homeassistant.config_entries.ConfigEntries.async_forward_entry_setups", return_value=True),
        patch("homeassistant.config_entries.ConfigEntries.async_unload_platforms", return_value=True),
    ):
        assert await hass.config_entries.async_setup(first.entry_id)
        await hass.async_block_till_done()
        for entry in duplicates:
            if entry.state == ConfigEntryState.NOT_LOADED:
                assert not await hass.config_entries.async_setup(entry.entry_id)
            assert entry.state == ConfigEntryState.SETUP_ERROR
        assert first.state == ConfigEntryState.LOADED
        assert all(registry.async_get(device.id) is not None for device in stale)
        assert await async_setup_component(hass, "automation", {})
        assert await async_setup_component(hass, "script", {})
        await hass.async_start()
        await hass.async_block_till_done()
        assert len(dr.async_entries_for_config_entry(registry, first.entry_id)) == 1
        for entry, device, bridge in zip(duplicates, stale, bridges[1:], strict=True):
            assert hass.config_entries.async_get_entry(entry.entry_id) is entry
            assert registry.async_get(device.id) is not None
            assert ir.async_get(hass).async_get_issue(DOMAIN, f"duplicate_entry_{entry.entry_id}") is not None
            assert await component._recover_empty_duplicate_entry(hass, entry, "synthetic-system", confirmed_owner_id=first.entry_id)
            assert hass.config_entries.async_get_entry(entry.entry_id) is None
            assert registry.async_get(device.id) is None
            bridge.close.assert_awaited_once()
        assert hass.config_entries.async_get_entry(first.entry_id) is first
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
        patch("custom_components.alarmdotcom.hub._HAAlarmBridge", return_value=api),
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
        patch("custom_components.alarmdotcom.hub._HAAlarmBridge", side_effect=bridges),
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


@pytest.mark.parametrize("preserve", [None, "options", "credentials", "entity", "disabled_entity", "device", "owner_failed", "startup", "busy"])
async def test_empty_duplicate_entry_recovery_preserves_required_configuration(hass, preserve):
    """Only empty interchangeable duplicates can retire; IDs and owner survive."""
    hass.set_state(CoreState.not_running if preserve == "startup" else CoreState.running)
    hass.config.components.update({"automation", "script"})
    owner = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.SETUP_ERROR if preserve == "owner_failed" else ConfigEntryState.LOADED, data={"username": "synthetic", "password": "synthetic"})
    duplicate = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.SETUP_ERROR,
        data={"username": "synthetic", "password": "different" if preserve == "credentials" else "synthetic"},
        options={"synthetic": True} if preserve == "options" else {})
    for entry in (owner, duplicate):
        entry.add_to_hass(hass)
    registry = dr.async_get(hass)
    original = registry.async_get_or_create(config_entry_id=owner.entry_id,
        identifiers={(DOMAIN, "synthetic-system")}, entry_type=dr.DeviceEntryType.SERVICE, model="Security System")
    registry.async_update_device(original.id, name_by_user="Keep my hub")
    component._claim_system(hass, owner, "synthetic-system")
    if preserve in ("entity", "disabled_entity"):
        er.async_get(hass).async_get_or_create("sensor", DOMAIN, "synthetic-orphan", config_entry=duplicate,
            disabled_by=er.RegistryEntryDisabler.USER if preserve == "disabled_entity" else None)
    if preserve == "device":
        registry.async_get_or_create(config_entry_id=duplicate.entry_id, identifiers={(DOMAIN, "other-device")})
    if preserve == "busy":
        await duplicate.setup_lock.acquire()
    try:
        with patch("homeassistant.config_entries.ConfigEntries.async_unload", new=AsyncMock(return_value=True)):
            await component._recover_empty_duplicate_entry(hass, duplicate, "synthetic-system", confirmed_owner_id=owner.entry_id)
    finally:
        if preserve == "busy":
            duplicate.setup_lock.release()
    assert (hass.config_entries.async_get_entry(duplicate.entry_id) is duplicate) == (preserve is not None)
    assert hass.config_entries.async_get_entry(owner.entry_id) is owner
    assert registry.async_get(original.id).name_by_user == "Keep my hub"


async def test_legacy_populated_entry_wins_even_when_empty_duplicate_starts_first(hass):
    """Restore original registry ownership rather than choosing the first login."""
    hass.set_state(CoreState.not_running)
    old, new = [MockConfigEntry(domain=DOMAIN, data={"username": "synthetic", "password": "synthetic"}) for _ in range(2)]
    for entry in (new, old):
        entry.add_to_hass(hass)
    registry = dr.async_get(hass)
    original_hub = registry.async_get_or_create(config_entry_id=old.entry_id,
        identifiers={(DOMAIN, "synthetic-system")}, entry_type=dr.DeviceEntryType.SERVICE, model="Security System")
    device = registry.async_get_or_create(config_entry_id=old.entry_id,
        identifiers={(DOMAIN, "synthetic-contact")}, via_device_id=original_hub.id)
    entity = er.async_get(hass).async_get_or_create("binary_sensor", DOMAIN, "synthetic-contact",
        config_entry=old, device_id=device.id, suggested_object_id="keep_contact")
    registry.async_update_device(original_hub.id, name_by_user="Original hub")
    camera = MagicMock(owns_session=False, ajax_key="synthetic")
    camera.close = AsyncMock()
    with (
        patch("custom_components.alarmdotcom.hub._HAAlarmBridge", side_effect=lambda **kwargs: _bridge("synthetic-system")),
        patch.object(component.AlarmCameraSession, "from_alarm_bridge", return_value=camera),
        patch("homeassistant.config_entries.ConfigEntries.async_forward_entry_setups", return_value=True),
        patch("homeassistant.config_entries.ConfigEntries.async_unload_platforms", return_value=True),
    ):
        assert not await hass.config_entries.async_setup(new.entry_id)
        assert new.state == ConfigEntryState.SETUP_RETRY
        if old.state == ConfigEntryState.NOT_LOADED:
            assert await hass.config_entries.async_setup(old.entry_id)
        assert not await hass.config_entries.async_reload(new.entry_id)
        await hass.async_block_till_done()
        assert old.state == ConfigEntryState.LOADED
        assert hass.data[DOMAIN + "_system_owners"]["synthetic-system"] == old.entry_id
        assert registry.async_get(original_hub.id).name_by_user == "Original hub"
        assert registry.async_get(device.id).via_device_id == original_hub.id
        restored = er.async_get(hass).async_get(entity.entity_id)
        assert restored.id == entity.id
        assert restored.config_entry_id == old.entry_id
        assert restored.device_id == device.id
        await hass.config_entries.async_unload(old.entry_id)


@pytest.mark.parametrize("reason", ["ambiguous", "different_system", "disabled", "no_entities", "already_owned"])
async def test_original_owner_selection_never_guesses(hass, reason):
    """Ambiguous, foreign and deliberately disabled records cannot take ownership."""
    incoming = MockConfigEntry(domain=DOMAIN)
    incoming.add_to_hass(hass)
    registry = dr.async_get(hass)
    for _ in range(2 if reason == "ambiguous" else 1):
        old = MockConfigEntry(domain=DOMAIN, disabled_by=ConfigEntryDisabler.USER if reason == "disabled" else None)
        old.add_to_hass(hass)
        hub = registry.async_get_or_create(config_entry_id=old.entry_id,
            identifiers={(DOMAIN, "other-system" if reason == "different_system" else "synthetic-system")},
            entry_type=dr.DeviceEntryType.SERVICE, model="Security System")
        if reason != "no_entities":
            er.async_get(hass).async_get_or_create("sensor", DOMAIN, old.entry_id,
                config_entry=old, device_id=hub.id)
    if reason == "already_owned":
        component._claim_system(hass, incoming, "synthetic-system")
    with patch("homeassistant.config_entries.ConfigEntries.async_setup", new=AsyncMock()) as setup:
        await component._restore_registered_system_owner(hass, incoming, "synthetic-system")
    setup.assert_not_awaited()




async def test_duplicate_entry_without_hub_gets_repair_after_owner_loads(hass):
    """Credential-matched duplicates rejected before hub creation still get Repairs."""
    hass.set_state(CoreState.running)
    hass.config.components.update({"automation", "script"})
    owner = MockConfigEntry(
        domain=DOMAIN,
        state=ConfigEntryState.LOADED,
        data={"username": "synthetic", "password": "synthetic"},
    )
    duplicate = MockConfigEntry(
        domain=DOMAIN,
        state=ConfigEntryState.SETUP_ERROR,
        data={"username": "synthetic", "password": "synthetic"},
    )
    for entry in (owner, duplicate):
        entry.add_to_hass(hass)
    registry = dr.async_get(hass)
    registry.async_get_or_create(
        config_entry_id=owner.entry_id,
        identifiers={(DOMAIN, "synthetic-system")},
        entry_type=dr.DeviceEntryType.SERVICE,
        model="Security System",
    )
    component._claim_system(hass, owner, "synthetic-system")
    await component._scan_duplicate_entry_repairs(hass)
    assert (
        ir.async_get(hass).async_get_issue(DOMAIN, f"duplicate_entry_{duplicate.entry_id}") is not None
    )


async def test_setup_retry_duplicate_does_not_get_repair(hass):
    """SETUP_RETRY may still be retrying; do not offer destructive cleanup yet."""
    hass.set_state(CoreState.running)
    hass.config.components.update({"automation", "script"})
    creds = {"username": "synthetic", "password": "synthetic"}
    owner = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.LOADED, data=creds)
    duplicate = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.SETUP_RETRY, data=creds)
    for entry in (owner, duplicate):
        entry.add_to_hass(hass)
    registry = dr.async_get(hass)
    registry.async_get_or_create(
        config_entry_id=owner.entry_id,
        identifiers={(DOMAIN, "synthetic-system")},
        entry_type=dr.DeviceEntryType.SERVICE,
        model="Security System",
    )
    component._claim_system(hass, owner, "synthetic-system")
    await component._scan_duplicate_entry_repairs(hass)
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"duplicate_entry_{duplicate.entry_id}") is None


async def test_duplicate_with_extra_entity_still_surfaces_repair(hass):
    """Leftover entities must not hide the Repair; confirmation remains gated."""
    hass.set_state(CoreState.running)
    hass.config.components.update({"automation", "script"})
    owner = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.LOADED)
    duplicate = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.SETUP_ERROR)
    for entry in (owner, duplicate):
        entry.add_to_hass(hass)
    registry = dr.async_get(hass)
    registry.async_get_or_create(
        config_entry_id=owner.entry_id,
        identifiers={(DOMAIN, "synthetic-system")},
        entry_type=dr.DeviceEntryType.SERVICE,
        model="Security System",
    )
    stale = registry.async_get_or_create(
        config_entry_id=duplicate.entry_id,
        identifiers={(DOMAIN, "synthetic-system")},
        entry_type=dr.DeviceEntryType.SERVICE,
        model="Security System",
    )
    er.async_get(hass).async_get_or_create(
        "sensor", DOMAIN, "leftover-on-duplicate", config_entry=duplicate, device_id=stale.id
    )
    component._claim_system(hass, owner, "synthetic-system")
    await component._recover_empty_duplicate_entry(hass, duplicate, "synthetic-system")
    issue_id = f"duplicate_entry_{duplicate.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None
    flow = await async_create_fix_flow(hass, issue_id, ir.async_get(hass).async_get_issue(DOMAIN, issue_id).data)
    flow.hass = hass
    await flow.async_step_init()
    result = await flow.async_step_confirm({})
    assert result["type"] == "abort"
    assert result["reason"] == "cleanup_not_safe"


async def test_mfa_token_does_not_block_duplicate_inference(hass):
    """Credential-matched duplicates with extra setup metadata still infer ownership."""
    hass.set_state(CoreState.running)
    owners = hass.data.setdefault(DOMAIN + "_system_owners", {})
    owner = MockConfigEntry(
        domain=DOMAIN,
        state=ConfigEntryState.LOADED,
        data={"username": "synthetic", "password": "synthetic", CONF_MFA_TOKEN: "keep"},
    )
    duplicate = MockConfigEntry(
        domain=DOMAIN,
        state=ConfigEntryState.SETUP_ERROR,
        data={"username": "synthetic", "password": "synthetic"},
    )
    for entry in (owner, duplicate):
        entry.add_to_hass(hass)
    owners["synthetic-system"] = owner.entry_id
    registry = dr.async_get(hass)
    registry.async_get_or_create(
        config_entry_id=owner.entry_id,
        identifiers={(DOMAIN, "synthetic-system")},
        entry_type=dr.DeviceEntryType.SERVICE,
        model="Security System",
    )
    assert component._infer_duplicate_system_id(hass, registry, duplicate) == "synthetic-system"


async def test_shared_duplicate_hub_cannot_be_removed(hass):
    """A service record attached to another entry is never an unused artifact."""
    hass.set_state(CoreState.running)
    hass.config.components.update({"automation", "script"})
    owner = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.LOADED)
    duplicate = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.SETUP_ERROR)
    for entry in (owner, duplicate):
        entry.add_to_hass(hass)
    registry = dr.async_get(hass)
    live = registry.async_get_or_create(config_entry_id=owner.entry_id,
        identifiers={(DOMAIN, "synthetic-system")}, entry_type=dr.DeviceEntryType.SERVICE, model="Security System")
    shared = SimpleNamespace(id="synthetic-shared-hub", identifiers=live.identifiers,
        entry_type=live.entry_type, model=live.model, config_entries={duplicate.entry_id, "another-entry"},
        connections=set(), name_by_user=None, area_id=None, labels=set(), disabled_by=None)
    component._claim_system(hass, owner, "synthetic-system")
    with patch.object(registry, "async_get_device_by_identifier", side_effect=lambda identifier, entry_id: live if entry_id == owner.entry_id else shared), patch.object(registry, "async_remove_device") as remove:
        component._remove_unused_duplicate_hub(hass, duplicate, "synthetic-system")
    remove.assert_not_called()


async def test_original_owner_retry_never_waits_for_another_setup_lock(hass):
    """Concurrent setup cannot form cross-entry lock cycles."""
    hass.set_state(CoreState.not_running)
    original = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.SETUP_IN_PROGRESS)
    incoming = MockConfigEntry(domain=DOMAIN)
    for entry in (original, incoming):
        entry.add_to_hass(hass)
    registry = dr.async_get(hass)
    hub = registry.async_get_or_create(config_entry_id=original.entry_id,
        identifiers={(DOMAIN, "synthetic-system")}, entry_type=dr.DeviceEntryType.SERVICE, model="Security System")
    er.async_get(hass).async_get_or_create("sensor", DOMAIN, "synthetic-original", config_entry=original, device_id=hub.id)
    await original.setup_lock.acquire()
    try:
        with pytest.raises(ConfigEntryNotReady, match="Waiting for the existing"):
            async with asyncio.timeout(1):
                await component._restore_registered_system_owner(hass, incoming, "synthetic-system")
    finally:
        original.setup_lock.release()
    assert not hass.data.get(DOMAIN + "_system_owners")


@pytest.mark.parametrize("change", [None, "entity", "disabled_entity", "child", "custom_name", "owner", "settings", "remove_failure"])
async def test_duplicate_repair_requires_confirmation_and_rechecks_changes(hass, change):
    """Showing/dismissing a Repair never deletes; stale confirmation is refused."""
    hass.set_state(CoreState.running)
    hass.config.components.update({"automation", "script"})
    owner = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.LOADED)
    duplicate = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.SETUP_ERROR)
    for entry in (owner, duplicate):
        entry.add_to_hass(hass)
    registry = dr.async_get(hass)
    live = registry.async_get_or_create(config_entry_id=owner.entry_id,
        identifiers={(DOMAIN, "synthetic-system")}, entry_type=dr.DeviceEntryType.SERVICE, model="Security System")
    stale = registry.async_get_or_create(config_entry_id=duplicate.entry_id,
        identifiers={(DOMAIN, "synthetic-system")}, entry_type=dr.DeviceEntryType.SERVICE, model="Security System")
    component._claim_system(hass, owner, "synthetic-system")
    await component._recover_empty_duplicate_entry(hass, duplicate, "synthetic-system")
    issue_id = f"duplicate_entry_{duplicate.entry_id}"
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    flow = await async_create_fix_flow(hass, issue_id, issue.data)
    flow.hass = hass
    result = await flow.async_step_init()
    assert result["type"] == "form"
    assert hass.config_entries.async_get_entry(duplicate.entry_id) is duplicate
    assert registry.async_get(stale.id) is not None
    if change == "entity":
        er.async_get(hass).async_get_or_create("sensor", DOMAIN, "keep-late-entity", config_entry=duplicate, device_id=stale.id)
    elif change == "disabled_entity":
        er.async_get(hass).async_get_or_create("sensor", DOMAIN, "keep-disabled-entity", config_entry=duplicate, device_id=stale.id, disabled_by=er.RegistryEntryDisabler.USER)
    elif change == "child":
        registry.async_get_or_create(config_entry_id=duplicate.entry_id, identifiers={(DOMAIN, "late-child")}, via_device_id=stale.id)
    elif change == "custom_name":
        registry.async_update_device(stale.id, name_by_user="Keep this hub")
    elif change == "owner":
        hass.data[DOMAIN + "_system_owners"]["synthetic-system"] = duplicate.entry_id
    elif change == "settings":
        hass.config_entries.async_update_entry(duplicate, options={"keep": True})
    if change == "remove_failure":
        with (
            patch("homeassistant.config_entries.ConfigEntries.async_remove", new=AsyncMock(side_effect=RuntimeError("synthetic failure"))),
            pytest.raises(RuntimeError, match="synthetic failure"),
        ):
            await flow.async_step_confirm({})
        assert registry.async_get(stale.id) is not None
        assert hass.config_entries.async_get_entry(duplicate.entry_id) is duplicate
        return
    with patch("homeassistant.config_entries.ConfigEntries.async_unload", new=AsyncMock(return_value=True)):
        result = await flow.async_step_confirm({})
    if change:
        assert result["type"] == "abort"
        assert result["reason"] == "cleanup_not_safe"
        assert hass.config_entries.async_get_entry(duplicate.entry_id) is duplicate
        assert registry.async_get(stale.id) is not None
    else:
        assert result["type"] == "create_entry"
        assert hass.config_entries.async_get_entry(duplicate.entry_id) is None
        assert registry.async_get(stale.id) is None
        assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    assert registry.async_get(live.id) is not None
    assert hass.config_entries.async_get_entry(owner.entry_id) is owner


async def test_real_repairs_manager_waits_for_confirmation_and_retains_original_ids(hass):
    """Exercise HA's Repair loader/flow manager, not only direct step calls."""
    hass.set_state(CoreState.running)
    hass.config.components.update({"automation", "script"})
    hass.config.components.add(DOMAIN)
    owner = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.LOADED)
    duplicate = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.SETUP_ERROR)
    for entry in (owner, duplicate):
        entry.add_to_hass(hass)
    registry = dr.async_get(hass)
    live = registry.async_get_or_create(config_entry_id=owner.entry_id,
        identifiers={(DOMAIN, "synthetic-system")}, entry_type=dr.DeviceEntryType.SERVICE, model="Security System")
    stale = registry.async_get_or_create(config_entry_id=duplicate.entry_id,
        identifiers={(DOMAIN, "synthetic-system")}, entry_type=dr.DeviceEntryType.SERVICE, model="Security System")
    entity = er.async_get(hass).async_get_or_create("sensor", DOMAIN, "original-identity", config_entry=owner, device_id=live.id)
    component._claim_system(hass, owner, "synthetic-system")
    await component._recover_empty_duplicate_entry(hass, duplicate, "synthetic-system")
    issue_handler.async_setup(hass)
    manager = repairs_flow_manager(hass)
    issue_id = f"duplicate_entry_{duplicate.entry_id}"
    result = await manager.async_init(DOMAIN, context={"issue_id": issue_id}, data={"issue_id": issue_id})
    assert result["type"] == "form"
    assert result["step_id"] == "confirm"
    assert registry.async_get(stale.id) is not None
    assert hass.config_entries.async_get_entry(duplicate.entry_id) is duplicate
    manager.async_abort(result["flow_id"])
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None
    assert registry.async_get(stale.id) is not None
    assert hass.config_entries.async_get_entry(duplicate.entry_id) is duplicate
    result = await manager.async_init(DOMAIN, context={"issue_id": issue_id}, data={"issue_id": issue_id})
    with patch("homeassistant.config_entries.ConfigEntries.async_unload", new=AsyncMock(return_value=True)):
        result = await manager.async_configure(result["flow_id"], {})
    assert result["type"] == "create_entry"
    assert hass.config_entries.async_get_entry(duplicate.entry_id) is None
    assert registry.async_get(stale.id) is None
    assert registry.async_get(live.id) is not None
    assert er.async_get(hass).async_get(entity.entity_id) == entity


async def test_two_duplicate_entries_without_hubs_get_repairs(hass):
    """Three integration entries with two SETUP_ERROR duplicates surface two Repairs."""
    hass.set_state(CoreState.running)
    hass.config.components.update({"automation", "script"})
    creds = {"username": "synthetic", "password": "synthetic"}
    owner = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.LOADED, data=creds)
    dup_a = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.SETUP_ERROR, data=creds)
    dup_b = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.SETUP_ERROR, data=creds)
    for entry in (owner, dup_a, dup_b):
        entry.add_to_hass(hass)
    registry = dr.async_get(hass)
    registry.async_get_or_create(
        config_entry_id=owner.entry_id,
        identifiers={(DOMAIN, "synthetic-system")},
        entry_type=dr.DeviceEntryType.SERVICE,
        model="Security System",
    )
    component._claim_system(hass, owner, "synthetic-system")
    await component._scan_duplicate_entry_repairs(hass)
    issues = ir.async_get(hass)
    assert issues.async_get_issue(DOMAIN, f"duplicate_entry_{dup_a.entry_id}") is not None
    assert issues.async_get_issue(DOMAIN, f"duplicate_entry_{dup_b.entry_id}") is not None




async def test_duplicate_inference_rejects_different_provider(hass):
    """Matching credentials alone do not establish the same provider configuration."""
    hass.set_state(CoreState.running)
    hass.config.components.update({"automation", "script"})
    creds = {"username": "synthetic", "password": "synthetic"}
    owner = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.LOADED, data={**creds, "provider": "alarmcom"})
    duplicate = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.SETUP_ERROR, data={**creds, "provider": "telus"})
    for entry in (owner, duplicate):
        entry.add_to_hass(hass)
    registry = dr.async_get(hass)
    registry.async_get_or_create(
        config_entry_id=owner.entry_id,
        identifiers={(DOMAIN, "synthetic-system")},
        entry_type=dr.DeviceEntryType.SERVICE,
        model="Security System",
    )
    component._claim_system(hass, owner, "synthetic-system")
    await component._scan_duplicate_entry_repairs(hass)
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"duplicate_entry_{duplicate.entry_id}") is None


async def test_duplicate_inference_includes_unclaimed_other_system(hass):
    """A claimed owner does not hide a second possible account/system."""
    hass.set_state(CoreState.running)
    hass.config.components.update({"automation", "script"})
    creds = {"username": "synthetic", "password": "synthetic"}
    owners = [MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.LOADED, data=creds) for _ in range(2)]
    duplicate = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.SETUP_ERROR, data=creds)
    for entry in (*owners, duplicate):
        entry.add_to_hass(hass)
    registry = dr.async_get(hass)
    for owner, system_id in zip(owners, ("system-one", "system-two"), strict=True):
        registry.async_get_or_create(
            config_entry_id=owner.entry_id,
            identifiers={(DOMAIN, system_id)},
            entry_type=dr.DeviceEntryType.SERVICE,
            model="Security System",
        )
    component._claim_system(hass, owners[0], "system-one")
    await component._scan_duplicate_entry_repairs(hass)
    assert component._infer_duplicate_system_id(hass, registry, duplicate) is None
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"duplicate_entry_{duplicate.entry_id}") is None


async def test_duplicate_repair_rejects_multiple_loaded_owners(hass):
    """Even a claimed owner cannot authorize cleanup when two loaded entries match."""
    hass.set_state(CoreState.running)
    hass.config.components.update({"automation", "script"})
    creds = {"username": "synthetic", "password": "synthetic"}
    owners = [MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.LOADED, data=creds) for _ in range(2)]
    duplicate = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.SETUP_ERROR, data=creds)
    for entry in (*owners, duplicate):
        entry.add_to_hass(hass)
    registry = dr.async_get(hass)
    for owner in owners:
        registry.async_get_or_create(
            config_entry_id=owner.entry_id,
            identifiers={(DOMAIN, "synthetic-system")},
            entry_type=dr.DeviceEntryType.SERVICE,
            model="Security System",
        )
    component._claim_system(hass, owners[0], "synthetic-system")
    assert component._owner_entry_id_for_system(hass, "synthetic-system", duplicate=duplicate) is None
    await component._scan_duplicate_entry_repairs(hass)
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"duplicate_entry_{duplicate.entry_id}") is None


async def test_duplicate_repair_without_system_owners_map(hass):
    """Registry-backed owner lookup works when ownership has not been claimed yet."""
    hass.set_state(CoreState.running)
    hass.config.components.update({"automation", "script"})
    creds = {"username": "synthetic", "password": "synthetic"}
    owner = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.LOADED, data=creds)
    duplicate = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.SETUP_ERROR, data=creds)
    for entry in (owner, duplicate):
        entry.add_to_hass(hass)
    registry = dr.async_get(hass)
    registry.async_get_or_create(
        config_entry_id=owner.entry_id,
        identifiers={(DOMAIN, "synthetic-system")},
        entry_type=dr.DeviceEntryType.SERVICE,
        model="Security System",
    )
    hass.data.pop(DOMAIN + "_system_owners", None)
    await component._run_duplicate_entry_maintenance(hass)
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"duplicate_entry_{duplicate.entry_id}") is not None


async def test_late_failed_duplicate_gets_repair_on_maintenance_rescan(hass):
    """Duplicates that fail after the first scan still get a Repair on the next pass."""
    hass.set_state(CoreState.running)
    hass.config.components.update({"automation", "script"})
    creds = {"username": "synthetic", "password": "synthetic"}
    owner = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.LOADED, data=creds)
    duplicate = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.SETUP_IN_PROGRESS, data=creds)
    for entry in (owner, duplicate):
        entry.add_to_hass(hass)
    registry = dr.async_get(hass)
    registry.async_get_or_create(
        config_entry_id=owner.entry_id,
        identifiers={(DOMAIN, "synthetic-system")},
        entry_type=dr.DeviceEntryType.SERVICE,
        model="Security System",
    )
    component._claim_system(hass, owner, "synthetic-system")
    await component._scan_duplicate_entry_repairs(hass)
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"duplicate_entry_{duplicate.entry_id}") is None
    duplicate.mock_state(hass, ConfigEntryState.SETUP_ERROR)
    await component._run_duplicate_entry_maintenance(hass)
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"duplicate_entry_{duplicate.entry_id}") is not None


async def test_acharest_three_entries_two_failed_duplicates_get_repairs(hass):
    """Three integration entries with two SETUP_ERROR duplicates surface two Repairs."""
    hass.set_state(CoreState.running)
    hass.config.components.update({"automation", "script"})
    creds = {"username": "securitas", "password": "synthetic"}
    owner = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.LOADED, data=creds, title="Working")
    dup_a = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.SETUP_ERROR, data=creds, title="Failed A")
    dup_b = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.SETUP_ERROR, data=creds, title="Failed B")
    for entry in (owner, dup_a, dup_b):
        entry.add_to_hass(hass)
    registry = dr.async_get(hass)
    registry.async_get_or_create(
        config_entry_id=owner.entry_id,
        identifiers={(DOMAIN, "synthetic-system")},
        entry_type=dr.DeviceEntryType.SERVICE,
        model="Security System",
    )
    component._claim_system(hass, owner, "synthetic-system")
    await component._run_duplicate_entry_maintenance(hass)
    issues = ir.async_get(hass)
    assert issues.async_get_issue(DOMAIN, f"duplicate_entry_{dup_a.entry_id}") is not None
    assert issues.async_get_issue(DOMAIN, f"duplicate_entry_{dup_b.entry_id}") is not None


async def test_scan_extra_service_hubs_removes_spare_hub(hass):
    """Drop an unused second Security System device on the loaded entry."""
    hass.set_state(CoreState.running)
    hass.config.components.update({"automation", "script"})
    entry = MockConfigEntry(
        domain=DOMAIN, state=ConfigEntryState.LOADED, data={"username": "synthetic", "password": "synthetic"}
    )
    entry.add_to_hass(hass)
    registry = dr.async_get(hass)
    keeper = registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "synthetic-system")},
        entry_type=dr.DeviceEntryType.SERVICE,
        model="Security System",
    )
    spare = registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "legacy-orphan-system")},
        entry_type=dr.DeviceEntryType.SERVICE,
        model="Security System",
    )
    component._claim_system(hass, entry, "synthetic-system")
    await component._scan_extra_service_hubs(hass, entry)
    assert registry.async_get(keeper.id) is not None
    assert registry.async_get(spare.id) is None


async def test_scan_extra_service_hubs_keeps_hub_with_entities(hass):
    """Never delete a spare hub that still owns entities."""
    hass.set_state(CoreState.running)
    hass.config.components.update({"automation", "script"})
    entry = MockConfigEntry(
        domain=DOMAIN, state=ConfigEntryState.LOADED, data={"username": "synthetic", "password": "synthetic"}
    )
    entry.add_to_hass(hass)
    registry = dr.async_get(hass)
    _keeper = registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "synthetic-system")},
        entry_type=dr.DeviceEntryType.SERVICE,
        model="Security System",
    )
    spare = registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "legacy-orphan-system")},
        entry_type=dr.DeviceEntryType.SERVICE,
        model="Security System",
    )
    er.async_get(hass).async_get_or_create(
        "sensor", DOMAIN, "still-here", config_entry=entry, device_id=spare.id
    )
    component._claim_system(hass, entry, "synthetic-system")
    await component._scan_extra_service_hubs(hass, entry)
    assert registry.async_get(spare.id) is not None



async def test_scan_extra_service_hubs_preserves_shared_and_customized_hubs(hass):
    """Unused-looking devices may still have user metadata or another owner."""
    hass.set_state(CoreState.running)
    hass.config.components.update({"automation", "script"})
    entry = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.LOADED, data={})
    other = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.LOADED, data={})
    entry.add_to_hass(hass)
    other.add_to_hass(hass)
    registry = dr.async_get(hass)
    registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "synthetic-system")},
        entry_type=dr.DeviceEntryType.SERVICE,
        model="Security System",
    )
    shared = registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "shared")},
        entry_type=dr.DeviceEntryType.SERVICE,
        model="Security System",
    )
    # Current HA creates distinct records for identical identifiers on separate
    # entries. Replay a legacy shared record explicitly for compatibility.
    legacy_shared = SimpleNamespace(
        id=shared.id, identifiers=shared.identifiers,
        entry_type=shared.entry_type, model=shared.model,
        config_entries={entry.entry_id, other.entry_id}, via_device_id=None,
    )
    customized = registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "customized")},
        entry_type=dr.DeviceEntryType.SERVICE,
        model="Security System",
    )
    registry.async_update_device(customized.id, name_by_user="Keep me")
    component._claim_system(hass, entry, "synthetic-system")
    entries_for_config_entry = dr.async_entries_for_config_entry

    def with_legacy_shared(reg, entry_id):
        return [
            legacy_shared if device.id == shared.id else device
            for device in entries_for_config_entry(reg, entry_id)
        ]

    with patch.object(dr, "async_entries_for_config_entry", side_effect=with_legacy_shared):
        await component._scan_extra_service_hubs(hass, entry)
    assert registry.async_get(shared.id) is not None
    assert registry.async_get(customized.id) is not None
