"""Alarm.com controller for thermostats."""


import logging
import math
import time
from copy import copy
from typing import TYPE_CHECKING, Annotated, Any

import typer
from _pyalarmdotcomajax.adc.util import ValueEnum, cli_action
from _pyalarmdotcomajax.const import ATTR_DESIRED_STATE, ATTR_STATE
from _pyalarmdotcomajax.controllers.base import BaseController, device_controller
from _pyalarmdotcomajax.models.base import ResourceType
from _pyalarmdotcomajax.models.thermostat import (
    Thermostat,
    ThermostatFanMode,
    ThermostatScheduleMode,
    ThermostatState,
)
from _pyalarmdotcomajax.websocket.client import SupportedResourceEvents
from _pyalarmdotcomajax.websocket.messages import (
    BaseWSMessage,
    EventWSMessage,
    PropertyChangeWSMessage,
    ResourceEventType,
    ResourcePropertyChangeType,
)

if TYPE_CHECKING:
    from _pyalarmdotcomajax import AlarmBridge
    from _pyalarmdotcomajax.models import AdcResourceT
    from _pyalarmdotcomajax.models.jsonapi import Resource

log = logging.getLogger(__name__)

ATTR_FAN_MODE = "fanMode"
ATTR_SETPOINT_OFFSET = "setpointOffset"
ATTR_COOL_SETPOINT = "coolSetpoint"
ATTR_DESIRED_COOL_SETPOINT = "desiredCoolSetpoint"
ATTR_HEAT_SETPOINT = "heatSetpoint"
ATTR_DESIRED_HEAT_SETPOINT = "desiredHeatSetpoint"
ATTR_DESIRED_SCHEDULE_MODE = "desiredScheduleMode"


@device_controller(ResourceType.THERMOSTAT, Thermostat)
class ThermostatController(BaseController[Thermostat]):
    """Controller for thermostats."""

    _supported_resource_events = SupportedResourceEvents(
        events=[
            ResourceEventType.ThermostatModeChanged,
            ResourceEventType.ThermostatFanModeChanged,
            ResourceEventType.ThermostatSetPointChanged,
            ResourceEventType.ThermostatOffset,
        ],
        property_changes=[
            ResourcePropertyChangeType.AmbientTemperature,
            ResourcePropertyChangeType.HeatSetPoint,
            ResourcePropertyChangeType.CoolSetPoint,
            ResourcePropertyChangeType.UNKNOWN,
        ],
    )

    def __init__(
        self,
        bridge: "AlarmBridge",
        data_provider: BaseController | None = None,
        target_device_ids: list[str] | None = None,
    ) -> None:
        """Initialize controller."""

        super().__init__(bridge, data_provider, target_device_ids)
        self._recent_temperatures: dict[str, tuple[float, float, float]] = {}

    def _prepare_refresh_resource(self, resource: "Resource", fetch_started: float | None) -> "Resource":
        """Defer one immediate echo of the pre-event reading, preserving unrelated fields."""
        recent = self._recent_temperatures.pop(resource.id, None)
        if recent is None:
            return resource
        previous, current, deadline = recent
        values = resource.attributes
        forwarded = values.get("forwardingAmbientTemp")
        if (time.monotonic() > deadline or values.get("ambientTemp") != previous
                or forwarded not in (None, previous) or values.get("isPaired")):
            return resource

        # The catalog has no reliable sample timestamp. Accept the next read
        # even if it confirms a genuine return to the prior temperature.
        snapshot = copy(resource)
        snapshot.attributes = {**values, "ambientTemp": current}
        if forwarded is not None:
            snapshot.attributes["forwardingAmbientTemp"] = current
        self._request_reconcile("verify thermostat temperature after conflicting snapshot")
        return snapshot

    async def _inject_attributes(self, resource: Thermostat) -> Thermostat:
        """Inject uses_celsius from the Identity model into Thermostats."""

        resource.attributes.uses_celsius = self._bridge.auth_controller.use_celsius

        return resource

    @cli_action()
    async def set_state(
        self,
        id: Annotated[str, typer.Option(help="The ID of the thermostat.", show_default=False)],
        *,
        state: Annotated[
            ThermostatState | None,
            typer.Option(
                click_type=ValueEnum(ThermostatState, "UNKNOWN"),
                case_sensitive=False,
                show_default=False,
                help="The desired state of the thermostat.",
            ),
        ] = None,
        fan_mode: Annotated[
            ThermostatFanMode | None,
            typer.Option(
                click_type=ValueEnum(ThermostatFanMode, ["UNKNOWN"]),
                case_sensitive=False,
                show_default=False,
                help="The desired fan mode.",
            ),
        ] = None,
        fan_mode_duration: Annotated[
            int | None,
            typer.Option(
                help="The duration for which the desired fan mode should run. Fan duration must be in device's list of supported durations.",
                show_default=False,
            ),
        ] = None,
        cool_setpoint: Annotated[
            float | None,
            typer.Option(help="The desired cool setpoint.", show_default=False),
        ] = None,
        heat_setpoint: Annotated[
            float | None,
            typer.Option(help="The desired heat setpoint.", show_default=False),
        ] = None,
        schedule_mode: Annotated[
            ThermostatScheduleMode | None,
            typer.Option(
                click_type=ValueEnum(ThermostatScheduleMode),
                case_sensitive=False,
                show_default=False,
                help="The desired schedule mode.",
            ),
        ] = None,
    ) -> None:
        """
        Set thermostat attributes.

        Mode and setpoints can be sent together. Fan mode/duration form a separate command group, as does schedule mode.
        """
        # A fan request must include both its mode and duration.
        if (fan_mode is None) != (fan_mode_duration is None):
            raise ValueError("fan_mode and fan_mode_duration must be used together.")

        # Mode and temperature targets share one setState command. Fan and
        # programming-mode changes remain separate command groups.
        has_targets = heat_setpoint is not None or cool_setpoint is not None
        groups = sum((state is not None or has_targets, fan_mode is not None, schedule_mode is not None))
        if groups == 0:
            raise ValueError("At least one attribute must be provided.")
        if groups > 1:
            raise ValueError("Fan and schedule changes cannot be mixed with mode/setpoint changes.")

        for target in (heat_setpoint, cool_setpoint):
            if target is not None and (isinstance(target, bool) or not isinstance(target, (int, float)) or not math.isfinite(target)):
                raise ValueError("Thermostat setpoints must be finite numbers.")
        if heat_setpoint is not None and cool_setpoint is not None and heat_setpoint >= cool_setpoint:
            raise ValueError("The heating setpoint must be lower than the cooling setpoint.")

        msg_body: dict[str, Any] = {}

        if state is not None:
            msg_body[ATTR_DESIRED_STATE] = state.value
        if fan_mode is not None and fan_mode_duration is not None:
            if fan_mode != ThermostatFanMode.AUTO and fan_mode_duration not in self._resources[id].supported_fan_durations:
                raise ValueError("Requested fan duration is not supported by the device.")
            msg_body["desiredFanMode"] = fan_mode.value
            msg_body["desiredFanDuration"] = 0 if fan_mode == ThermostatFanMode.AUTO else fan_mode_duration
        if cool_setpoint is not None or heat_setpoint is not None:
            if cool_setpoint is not None:
                msg_body[ATTR_DESIRED_COOL_SETPOINT] = cool_setpoint
            if heat_setpoint is not None:
                msg_body[ATTR_DESIRED_HEAT_SETPOINT] = heat_setpoint
        if schedule_mode is not None:
            msg_body[ATTR_DESIRED_SCHEDULE_MODE] = schedule_mode.value

        await self._send_command(id, "setState", msg_body)
        # Read back a successful write even if the provider omits a WebSocket delta.
        self._request_reconcile("thermostat command")

    async def _handle_event(self, adc_resource: "AdcResourceT", message: BaseWSMessage) -> "AdcResourceT":
        """Handle thermostat updates without guessing undocumented property units."""
        if isinstance(message, PropertyChangeWSMessage) and message.subtype == ResourcePropertyChangeType.UNKNOWN:
            # Some accounts send unmapped property numbers. Read current
            # catalog values (including humidity) instead of decoding guesses.
            now = time.monotonic()
            if now >= getattr(self, "_next_unknown_property_read", 0.0):
                self._next_unknown_property_read = now + 60
                self._request_reconcile("unmapped thermostat property")
            return adc_resource

        updated_data: dict[str, Any] = {}

        # Be careful here. message.value may be 0, so we need to explicitly check for None instead of relying on truthiness.
        if isinstance(message, EventWSMessage) and message.value is not None:
            if message.subtype == ResourceEventType.ThermostatModeChanged:
                updated_data[ATTR_STATE] = int(message.value) + 1
                updated_data[ATTR_DESIRED_STATE] = int(message.value) + 1

            elif message.subtype == ResourceEventType.ThermostatFanModeChanged:
                updated_data[ATTR_FAN_MODE] = int(message.value)

            elif message.subtype == ResourceEventType.ThermostatOffset:
                updated_data[ATTR_SETPOINT_OFFSET] = message.value

        if isinstance(message, PropertyChangeWSMessage) and message.value is not None:
            adjusted_value = message.value / 100

            if self._bridge.auth_controller.use_celsius:
                adjusted_value = round(((adjusted_value - 32) * 5 / 9), 1)

            if message.subtype == ResourcePropertyChangeType.AmbientTemperature:
                updated_data["ambientTemp"] = adjusted_value
                # A body-probe event does not establish the remote-sensor
                # average. Preserve a distinct/paired reading until the
                # coalesced API refresh returns the authoritative value.
                attributes = adc_resource.attributes
                forwarded = attributes.forwarding_ambient_temp
                uses_remote_reading = attributes.is_paired or (
                    forwarded is not None and forwarded != attributes.ambient_temp
                )
                resource_id = getattr(adc_resource, "id", None)
                if isinstance(resource_id, str):
                    self._recent_temperatures.pop(resource_id, None)
                    previous = attributes.ambient_temp
                    if not uses_remote_reading and previous is not None and previous != adjusted_value:
                        self._recent_temperatures[resource_id] = (previous, adjusted_value, time.monotonic() + 10)
                if not uses_remote_reading and forwarded is not None:
                    updated_data["forwardingAmbientTemp"] = adjusted_value
                self._request_reconcile("thermostat temperature changed")

            elif message.subtype == ResourcePropertyChangeType.CoolSetPoint:
                updated_data[ATTR_COOL_SETPOINT] = adjusted_value
                updated_data[ATTR_DESIRED_COOL_SETPOINT] = adjusted_value

            elif message.subtype == ResourcePropertyChangeType.HeatSetPoint:
                updated_data[ATTR_HEAT_SETPOINT] = adjusted_value
                updated_data[ATTR_DESIRED_HEAT_SETPOINT] = adjusted_value

        adc_resource.api_resource.attributes.update(updated_data)

        return adc_resource
