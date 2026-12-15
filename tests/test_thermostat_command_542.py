"""Thermostat requests must honor requested mode before selecting a setpoint."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.components.climate import ClimateEntity, ClimateEntityFeature, HVACMode
from homeassistant.const import UnitOfTemperature
from homeassistant.exceptions import ServiceValidationError
from homeassistant.setup import async_setup_component

from custom_components.alarmdotcom import climate

pyadc = climate.pyadc


def _entity(current_mode):
    bridge = SimpleNamespace(post=AsyncMock(), request_reconcile=MagicMock())
    controller = pyadc.ThermostatController(bridge)
    controller._resources["synthetic-thermostat"] = MagicMock()
    entity = climate.AdcClimateEntity.__new__(climate.AdcClimateEntity)
    entity.controller = controller
    entity.resource_id = "synthetic-thermostat"
    entity.entity_description = climate.ENTITY_DESCRIPTIONS[0]
    entity._attr_hvac_mode = current_mode
    entity._attr_hvac_modes = [HVACMode.OFF, HVACMode.HEAT, HVACMode.COOL, HVACMode.HEAT_COOL]
    return entity, bridge


@pytest.mark.parametrize(("current", "requested", "fields", "mode", "targets"), [
    (HVACMode.COOL, HVACMode.HEAT, {"temperature": 20}, 2, {"desiredHeatSetpoint": 20}),
    (HVACMode.HEAT, HVACMode.COOL, {"temperature": 24}, 3, {"desiredCoolSetpoint": 24}),
    (HVACMode.OFF, HVACMode.HEAT, {"temperature": 0}, 2, {"desiredHeatSetpoint": 0}),
    (HVACMode.COOL, HVACMode.HEAT_COOL, {"target_temp_low": 18, "target_temp_high": 24}, 4,
     {"desiredHeatSetpoint": 18, "desiredCoolSetpoint": 24}),
])
async def test_explicit_mode_and_correct_target_share_one_request(current, requested, fields, mode, targets):
    """Use the requested mode even while the reported mode has not refreshed."""
    entity, bridge = _entity(current)
    await entity.async_set_temperature(hvac_mode=requested, **fields)
    assert [call.kwargs["json"] for call in bridge.post.await_args_list] == [
        {"statePollOnly": False, "desiredState": mode, **targets},
    ]
    assert entity.hvac_mode == current


@pytest.mark.parametrize("fields", [
    {"hvac_mode": HVACMode.DRY, "temperature": 20},
    {"hvac_mode": HVACMode.HEAT_COOL, "temperature": 20},
    {"hvac_mode": HVACMode.HEAT, "target_temp_low": 18, "target_temp_high": 24},
    {"hvac_mode": HVACMode.HEAT_COOL, "target_temp_low": 24, "target_temp_high": 18},
])
async def test_invalid_combined_request_never_changes_mode_or_target(fields):
    """Validate the entire request before sending the first device command."""
    entity, bridge = _entity(HVACMode.COOL)
    with pytest.raises(ServiceValidationError):
        await entity.async_set_temperature(**fields)
    bridge.post.assert_not_awaited()


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"), True])
async def test_invalid_numeric_target_never_reaches_transport(value):
    """Non-finite and boolean targets must not become device setpoints."""
    entity, bridge = _entity(HVACMode.HEAT)
    with pytest.raises(ServiceValidationError):
        await entity.async_set_temperature(temperature=value)
    bridge.post.assert_not_awaited()


async def test_combined_request_failure_does_not_send_followup_commands():
    """A failed combined request cannot trigger follow-up writes or optimistic state."""
    entity, bridge = _entity(HVACMode.COOL)
    bridge.post.side_effect = TimeoutError("synthetic")
    with pytest.raises(TimeoutError, match="synthetic"):
        await entity.async_set_temperature(hvac_mode=HVACMode.HEAT, temperature=20)
    assert bridge.post.await_count == 1
    bridge.request_reconcile.assert_not_called()
    assert entity.hvac_mode == HVACMode.COOL


@pytest.mark.parametrize(("mode", "value", "key"), [
    (HVACMode.HEAT, 20.5, "desiredHeatSetpoint"),
    (HVACMode.COOL, 75.5, "desiredCoolSetpoint"),
])
async def test_single_target_without_mode_keeps_existing_request(mode, value, key):
    """Preserve current-mode requests and the supplied profile-unit value."""
    entity, bridge = _entity(mode)
    await entity.async_set_temperature(temperature=value)
    bridge.post.assert_awaited_once()
    assert bridge.post.await_args.kwargs["json"] == {"statePollOnly": False, key: value}


async def test_explicit_mode_must_be_supported_by_device():
    """A valid HA mode is still invalid if this device does not offer it."""
    entity, bridge = _entity(HVACMode.COOL)
    entity._attr_hvac_modes = [HVACMode.COOL]
    with pytest.raises(ServiceValidationError, match="not supported"):
        await entity.async_set_temperature(hvac_mode=HVACMode.HEAT, temperature=20)
    bridge.post.assert_not_awaited()


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"), True])
async def test_controller_rejects_invalid_target_even_without_ha_entity(value):
    """Direct/CLI callers must not bypass transport-level numeric validation."""
    entity, bridge = _entity(HVACMode.HEAT)
    with pytest.raises(ValueError, match="finite"):
        await entity.controller.set_state(entity.resource_id, heat_setpoint=value)
    bridge.post.assert_not_awaited()
    bridge.request_reconcile.assert_not_called()


@pytest.mark.parametrize(("heat", "cool"), [(20, 20), (25, 20)])
async def test_controller_rejects_invalid_range(heat, cool):
    """The controller cannot send an inverted or zero-width auto range."""
    entity, bridge = _entity(HVACMode.HEAT_COOL)
    with pytest.raises(ValueError, match="lower"):
        await entity.controller.set_state(entity.resource_id, heat_setpoint=heat, cool_setpoint=cool)
    bridge.post.assert_not_awaited()


@pytest.mark.parametrize(("requested", "durations", "indefinite", "fan", "duration"), [
    ("on", [1, 2, 3, 24], False, 1, 1),
    ("auto", [1, 2, 3, 24], False, 0, 0),
    ("on", [], True, 1, 0),
])
async def test_working_fan_payload_path_with_real_capability_property(requested, durations, indefinite, fan, duration):
    """Compare the working fork's fields while preserving beta duration policy."""
    entity, bridge = _entity(HVACMode.HEAT)
    resource = pyadc.thermostat.Thermostat.__new__(pyadc.thermostat.Thermostat)
    resource.attributes = SimpleNamespace(supported_fan_durations=durations, supports_indefinite_fan_on=indefinite)
    entity.controller._resources[entity.resource_id] = resource
    await entity.async_set_fan_mode(requested)
    bridge.post.assert_awaited_once()
    assert bridge.post.await_args.kwargs["json"] == {
        "statePollOnly": False, "desiredFanMode": fan, "desiredFanDuration": duration,
    }


@pytest.mark.parametrize("mode", [HVACMode.HEAT, HVACMode.COOL, HVACMode.OFF])
async def test_range_without_mode_preserves_existing_preconfiguration(mode):
    """A paired target update must not require or imply an HVAC mode change."""
    entity, bridge = _entity(mode)
    await entity.async_set_temperature(target_temp_low=18, target_temp_high=24)
    bridge.post.assert_awaited_once()
    assert bridge.post.await_args.kwargs["json"] == {
        "statePollOnly": False, "desiredHeatSetpoint": 18, "desiredCoolSetpoint": 24,
    }


@pytest.mark.parametrize(("requested_mode", "targets", "expected"), [
    ("heat", {"temperature": 20}, {"desiredState": 2, "desiredHeatSetpoint": 68}),
    ("cool", {"temperature": 25}, {"desiredState": 3, "desiredCoolSetpoint": 77}),
    ("heat_cool", {"target_temp_low": 20, "target_temp_high": 25},
     {"desiredState": 4, "desiredHeatSetpoint": 68, "desiredCoolSetpoint": 77}),
])
async def test_real_ha_service_converts_units_once_and_honors_requested_mode(hass, requested_mode, targets, expected):
    """Exercise HA's service conversion before the entity sends profile-unit JSON."""
    assert await async_setup_component(hass, "climate", {})
    entity, bridge = _entity(HVACMode.COOL)
    entity.entity_id = "climate.synthetic_thermostat"
    entity._attr_should_poll = False
    entity._attr_supported_features = ClimateEntityFeature.TARGET_TEMPERATURE | ClimateEntityFeature.TARGET_TEMPERATURE_RANGE
    entity._attr_native_temperature_unit = UnitOfTemperature.FAHRENHEIT
    entity._attr_native_target_temperature_low = 65
    entity._attr_native_target_temperature_high = 78
    entity._attr_native_min_temp = 45
    entity._attr_native_max_temp = 90
    if not hasattr(ClimateEntity, "native_current_temperature"):
        entity._attr_temperature_unit = UnitOfTemperature.FAHRENHEIT
        entity._attr_target_temperature_low = 65
        entity._attr_target_temperature_high = 78
    entity.async_added_to_hass = AsyncMock()
    await hass.data["climate"].async_add_entities([entity])
    assert hass.states.get(entity.entity_id) is not None
    # The fixture's metric profile sends Celsius; the entity/API use Fahrenheit.
    assert hass.config.units.temperature_unit == UnitOfTemperature.CELSIUS
    await hass.services.async_call("climate", "set_temperature", {
        "entity_id": entity.entity_id, "hvac_mode": requested_mode, **targets,
    }, blocking=True)
    assert [call.kwargs["json"] for call in bridge.post.await_args_list] == [
        {"statePollOnly": False, **expected},
    ]


async def test_combined_request_has_no_separate_target_or_rollback_write():
    """Mode and target must leave the client together, in exactly one request."""
    entity, bridge = _entity(HVACMode.COOL)
    bridge.post.side_effect = [None, AssertionError("unexpected follow-up request")]
    await entity.async_set_temperature(hvac_mode=HVACMode.HEAT, temperature=20)
    assert bridge.post.await_count == 1
    assert bridge.request_reconcile.call_count == 1
    assert entity.hvac_mode == HVACMode.COOL


@pytest.mark.parametrize("other", ["fan", "schedule"])
async def test_combined_mode_and_targets_do_not_allow_other_command_groups(other):
    """Allow the supported mode/target group without enabling unrelated mixtures."""
    entity, bridge = _entity(HVACMode.HEAT)
    fields = {"state": pyadc.thermostat.ThermostatState.HEAT, "heat_setpoint": 20}
    if other == "fan":
        fields.update(fan_mode=pyadc.thermostat.ThermostatFanMode.ON, fan_mode_duration=0)
    else:
        fields.update(schedule_mode=pyadc.thermostat.ThermostatScheduleMode.SCHEDULED)
    with pytest.raises(ValueError, match="cannot be mixed"):
        await entity.controller.set_state(entity.resource_id, **fields)
    bridge.post.assert_not_awaited()
