"""Alarm.com controller for partitions."""

# ruff: noqa: FBT002

import asyncio
import logging
import time
from copy import copy
from enum import StrEnum
from types import MappingProxyType
from typing import Annotated, Any

import typer
from _pyalarmdotcomajax.adc.util import Param_Id, cli_action
from _pyalarmdotcomajax.const import ATTR_DESIRED_STATE, ATTR_STATE
from _pyalarmdotcomajax.controllers.base import BaseController, device_controller
from _pyalarmdotcomajax.exceptions import CommandRejected, UnsupportedOperation
from _pyalarmdotcomajax.models.base import ResourceType
from _pyalarmdotcomajax.models.jsonapi import Resource
from _pyalarmdotcomajax.models.partition import (
    ExtendedArmingOptionItems,
    Partition,
    PartitionState,
)
from _pyalarmdotcomajax.websocket.client import SupportedResourceEvents
from _pyalarmdotcomajax.websocket.messages import BaseWSMessage, EventWSMessage, ResourceEventType

log = logging.getLogger(__name__)

ARMOPT_BYPASS_SENSORS = "forceBypass"
ARMOPT_NO_ENTRY_DELAY = "noEntryDelay"
ARMOPT_SILENT_ARMING = "silentArming"
ARMOPT_NIGHT_ARMING = "nightArming"
ARMOPT_SELECTIVELY_BYPASS_SENSORS = "selectiveBypass"
ARMOPT_FORCE_ARM = "forceArm"


class PartitionCommand(StrEnum):
    """Commands for ADC partitions."""

    DISARM = "disarm"
    ARM_STAY = "armStay"
    ARM_AWAY = "armAway"


STATE_COMMAND_MAP = {
    PartitionState.DISARMED: PartitionCommand.DISARM,
    PartitionState.ARMED_STAY: PartitionCommand.ARM_STAY,
    PartitionState.ARMED_AWAY: PartitionCommand.ARM_AWAY,
    PartitionState.ARMED_NIGHT: PartitionCommand.ARM_STAY,  # Armed Night is Arm Stay with Night Arming extended option.
}

ARMING_EXTENSION_BODY_MAP = {
    ExtendedArmingOptionItems.BYPASS_SENSORS: ARMOPT_BYPASS_SENSORS,
    ExtendedArmingOptionItems.NO_ENTRY_DELAY: ARMOPT_NO_ENTRY_DELAY,
    ExtendedArmingOptionItems.SILENT_ARMING: ARMOPT_SILENT_ARMING,
    ExtendedArmingOptionItems.NIGHT_ARMING: ARMOPT_NIGHT_ARMING,
    ExtendedArmingOptionItems.SELECTIVELY_BYPASS_SENSORS: ARMOPT_SELECTIVELY_BYPASS_SENSORS,
    ExtendedArmingOptionItems.FORCE_ARM: ARMOPT_FORCE_ARM,
}

ARMING_OPTIONS_BODY = {
    ARMOPT_BYPASS_SENSORS: False,
    ARMOPT_NO_ENTRY_DELAY: False,
    ARMOPT_SILENT_ARMING: False,
    ARMOPT_NIGHT_ARMING: False,
    ARMOPT_SELECTIVELY_BYPASS_SENSORS: False,
    ARMOPT_FORCE_ARM: False,
}


# A catalog response may lag a genuine panel event by several minutes (#576, #585).
# An unresolved disagreement is unknown, not a claim that the panel stayed armed/disarmed.
PARTITION_EVENT_CONFLICT_WINDOW_S = 240.0
PARTITION_CONFLICT_RECHECK_S = 15.0
TERMINAL_PARTITION_STATES = frozenset({
    PartitionState.DISARMED, PartitionState.ARMED_STAY, PartitionState.ARMED_AWAY, PartitionState.ARMED_NIGHT,
})

# TODO: EventBrokerTopic.Alarm | EventBrokerTopic.PolicePanic:


@device_controller(ResourceType.PARTITION, Partition)
class PartitionController(BaseController[Partition]):
    """Controller for partitions."""

    _event_state_map = MappingProxyType(
        {
            ResourceEventType.Disarmed: PartitionState.DISARMED,
            ResourceEventType.ArmedAway: PartitionState.ARMED_AWAY,
            ResourceEventType.ArmedStay: PartitionState.ARMED_STAY,
            ResourceEventType.ArmedNight: PartitionState.ARMED_NIGHT,
        }
    )
    _supported_resource_events = SupportedResourceEvents(events=[*_event_state_map.keys()])

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Track actual partition events separately from general resource updates."""
        super().__init__(*args, **kwargs)
        self._recent_partition_events: dict[str, tuple[PartitionState, float]] = {}
        self._command_checks: dict[str, asyncio.Task[None]] = {}
        self._state_rechecks: dict[str, asyncio.Task] = {}

    async def _handle_event(self, adc_resource: Partition, message: BaseWSMessage) -> Partition:
        """Apply a recognized WebSocket state immediately."""
        if isinstance(message, EventWSMessage) and message.subtype in self._event_state_map:
            state = self._event_state_map[message.subtype]
            # Duplicate same-state events do not indefinitely extend the window.
            previous = self._recent_partition_events.get(adc_resource.id)
            if previous is None or previous[0] != state or time.monotonic() - previous[1] >= PARTITION_EVENT_CONFLICT_WINDOW_S:
                self._recent_partition_events[adc_resource.id] = (state, time.monotonic())
            adc_resource.api_resource.attributes["desired_state"] = state.value
            adc_resource.api_resource.attributes["state_conflict"] = False
            if task := self._state_rechecks.pop(adc_resource.id, None):
                task.cancel()
        return adc_resource

    def _prepare_refresh_resource(self, resource: Resource, fetch_started: float | None) -> Resource:
        """Report conflicting recent event/REST states as unknown and recheck."""
        event = self._recent_partition_events.get(resource.id)
        if event is None or self.get(resource.id) is None:
            return resource
        state, event_at = event
        # A request sent during the conflict window may finish after it expires.
        # Only a new sample requested after expiry should retire the guard.
        requested_at = fetch_started if fetch_started is not None else time.monotonic()
        if requested_at - event_at >= PARTITION_EVENT_CONFLICT_WINDOW_S:
            self._recent_partition_events.pop(resource.id, None)
            if task := self._state_rechecks.pop(resource.id, None):
                task.cancel()
            return resource
        # Do not suppress alarm indicators, transitions, or an unknown report.
        reported = PartitionState(resource.attributes.get(ATTR_STATE))
        desired = PartitionState(resource.attributes.get("desired_state", resource.attributes.get(ATTR_DESIRED_STATE)))
        if (
            reported not in TERMINAL_PARTITION_STATES
            or reported == state
            or desired not in (reported, PartitionState.UNKNOWN)
            or resource.attributes.get("has_active_alarm", resource.attributes.get("hasActiveAlarm"))
            or resource.attributes.get("is_malfunctioning", resource.attributes.get("isMalfunctioning"))
        ):
            if task := self._state_rechecks.pop(resource.id, None):
                task.cancel()
            return resource
        # Copy the shared API object so another controller cannot see the qualified state.
        qualified = copy(resource)
        qualified.attributes = {
            **resource.attributes,
            ATTR_STATE: PartitionState.UNKNOWN.value,
            "desired_state": PartitionState.UNKNOWN.value,
            ATTR_DESIRED_STATE: PartitionState.UNKNOWN.value,
            "state_conflict": True,
        }
        if resource.id not in self._state_rechecks:
            log.warning("Alarm.com panel event and refresh disagree; reporting unknown until rechecked.")
            task = asyncio.create_task(self._recheck_state(resource.id))
            self._state_rechecks[resource.id] = task
        return qualified

    async def _recheck_state(self, resource_id: str) -> None:
        """Request a bounded-rate catalog recheck while a conflict persists."""
        try:
            await asyncio.sleep(PARTITION_CONFLICT_RECHECK_S)
            self._request_reconcile("partition state disagreement")
        finally:
            # Do not remove a replacement task installed after cancellation.
            if self._state_rechecks.get(resource_id) is asyncio.current_task():
                self._state_rechecks.pop(resource_id, None)

    def cancel_state_rechecks(self) -> None:
        """Stop delayed checks when the bridge closes."""
        for task in self._command_checks.values():
            task.cancel()
        self._command_checks.clear()
        for task in self._state_rechecks.values():
            task.cancel()
        self._state_rechecks.clear()
        self._recent_partition_events.clear()

    async def _unregister_resource(self, resource_id: str) -> None:
        """Forget observations for a removed partition."""
        if pending := self._command_checks.pop(resource_id, None):
            pending.cancel()
        self._recent_partition_events.pop(resource_id, None)
        if task := self._state_rechecks.pop(resource_id, None):
            task.cancel()
        await super()._unregister_resource(resource_id)

    # Special handling of 422 status.
    # 422 sometimes occurs when forceBypass is True but there's nothing to bypass.

    def get_device_partition(self, resource_id: str) -> str | None:
        """Get the partition to which a device belongs."""

        for partition in self.items:
            if resource_id in partition.items:
                return partition.id

        return None

    @cli_action()
    async def clear_faults(self, id: Param_Id) -> None:
        """Clear all faults on a partition."""

        await self._send_command(id, "clearIssues")

    @cli_action()
    async def disarm(self, id: Param_Id) -> None:
        """Disarm a partition."""

        await self.set_state(id, PartitionState.DISARMED)

    @cli_action()
    async def arm_stay(
        self,
        id: Param_Id,
        force_bypass: Annotated[
            bool,
            typer.Option(help="Bypass all open zones before arming.", show_default=False),
        ] = False,
        no_entry_delay: Annotated[
            bool,
            typer.Option(
                help="Bypass entry delay. This will sound the alarm immediately when an entry zone triggers.",
                show_default=False,
            ),
        ] = False,
        silent_arming: Annotated[
            bool,
            typer.Option(
                help="Arm the system without emitting arming \\ exit delay tones at the panel.",
                show_default=False,
            ),
        ] = False,
    ) -> None:
        """Arm a partition in stay mode."""

        extended_arming_options: list[ExtendedArmingOptionItems | None] = [
            ExtendedArmingOptionItems.BYPASS_SENSORS if force_bypass else None,
            ExtendedArmingOptionItems.NO_ENTRY_DELAY if no_entry_delay else None,
            ExtendedArmingOptionItems.SILENT_ARMING if silent_arming else None,
        ]

        await self.set_state(
            id,
            PartitionState.ARMED_STAY,
            [option for option in extended_arming_options if option is not None],
        )

    @cli_action()
    async def arm_away(
        self,
        id: Param_Id,
        force_bypass: Annotated[
            bool,
            typer.Option(help="Bypass all open zones before arming.", show_default=False),
        ] = False,
        no_entry_delay: Annotated[
            bool,
            typer.Option(
                help="Bypass entry delay. This will sound the alarm immediately when an entry zone triggers.",
                show_default=False,
            ),
        ] = False,
        silent_arming: Annotated[
            bool,
            typer.Option(
                help="Arm the system without emitting arming \\ exit delay tones at the panel.",
                show_default=False,
            ),
        ] = False,
    ) -> None:
        """Arm a partition in away mode."""

        extended_arming_options: list[ExtendedArmingOptionItems | None] = [
            ExtendedArmingOptionItems.BYPASS_SENSORS if force_bypass else None,
            ExtendedArmingOptionItems.NO_ENTRY_DELAY if no_entry_delay else None,
            ExtendedArmingOptionItems.SILENT_ARMING if silent_arming else None,
        ]

        await self.set_state(
            id,
            PartitionState.ARMED_AWAY,
            [option for option in extended_arming_options if option is not None],
        )

    @cli_action()
    async def arm_night(
        self,
        id: Param_Id,
        force_bypass: Annotated[
            bool,
            typer.Option(help="Bypass all open zones before arming.", show_default=False),
        ] = False,
        no_entry_delay: Annotated[
            bool,
            typer.Option(
                help="Bypass entry delay. This will sound the alarm immediately when an entry zone triggers.",
                show_default=False,
            ),
        ] = False,
        silent_arming: Annotated[
            bool,
            typer.Option(
                help="Arm the system without emitting arming \\ exit delay tones at the panel.",
                show_default=False,
            ),
        ] = False,
    ) -> None:
        """Arm a partition in night mode."""

        extended_arming_options: list[ExtendedArmingOptionItems | None] = [
            ExtendedArmingOptionItems.BYPASS_SENSORS if force_bypass else None,
            ExtendedArmingOptionItems.NO_ENTRY_DELAY if no_entry_delay else None,
            ExtendedArmingOptionItems.SILENT_ARMING if silent_arming else None,
            ExtendedArmingOptionItems.NIGHT_ARMING,
        ]

        await self.set_state(
            id,
            PartitionState.ARMED_NIGHT,
            [option for option in extended_arming_options if option is not None],
        )

    async def set_state(
        self,
        id: str,
        state: PartitionState,
        extended_arming_options: list[ExtendedArmingOptionItems] | None = None,
    ) -> None:
        """Change partition state."""

        # Send only the options being turned on, as the upstream library does. Some panels answer an arming
        # request that names an option they do not offer, even set to false, with 422 (issue #157).
        msg_body: dict[str, Any] = {}

        extended_arming_options = extended_arming_options or []

        # Disarm does not support extended arming options.
        if state == PartitionState.DISARMED and extended_arming_options:
            raise UnsupportedOperation("Extended arming options not supported for disarm.")

        # Add extended arming options to body.
        # Check that each requested arming option is supported for the partition.
        profiles = self[id].attributes.extended_arming_options
        supported_options = getattr(profiles, state.name.lower()) or []
        if state == PartitionState.ARMED_NIGHT and not any(
            ExtendedArmingOptionItems.NIGHT_ARMING in (item if isinstance(item, list) else [item])
            for item in supported_options
        ):
            # Use only the profile that actually advertises Night.
            supported_options = profiles.armed_stay or []
        flattened_supported_options: list[ExtendedArmingOptionItems] = []
        for supported_option in supported_options:
            if isinstance(supported_option, list):
                flattened_supported_options.extend(supported_option)
            else:
                flattened_supported_options.append(supported_option)

        for option in extended_arming_options:
            if option == ExtendedArmingOptionItems.BYPASS_SENSORS and option not in flattened_supported_options:
                log.debug("Omitting Force Bypass because the panel does not advertise it for this mode.")
                continue
            if option in flattened_supported_options and option in ARMING_EXTENSION_BODY_MAP:
                msg_body.update({ARMING_EXTENSION_BODY_MAP[option]: True})
            else:
                raise UnsupportedOperation(f"Extended arming option {option} not supported for {state}.")

        if not (command := STATE_COMMAND_MAP.get(state)):
            raise UnsupportedOperation(f"State {state} not implemented.")

        try:
            await self._send_command(id, command.value, msg_body)
        except CommandRejected:
            # The original library meant to retry without forceBypass when Alarm.com declines a forced arm (422 is
            # returned when there is nothing to bypass), but its raise_for_status=True fired before that code ran.
            # Retry once, without the option, and only for that case.
            if msg_body.get(ARMOPT_BYPASS_SENSORS) is not True:
                raise
            log.debug("Alarm.com declined %s with force bypass; retrying once without it.", command.value)
            msg_body.pop(ARMOPT_BYPASS_SENSORS)
            await self._send_command(id, command.value, msg_body)

        self._schedule_command_checks(id, state)

    def _schedule_command_checks(self, resource_id: str, target: PartitionState) -> None:
        """Replace checks for an older command on the same partition."""
        if pending := self._command_checks.pop(resource_id, None):
            pending.cancel()
        self._command_checks[resource_id] = asyncio.create_task(self._check_command(resource_id, target))

    async def _check_command(self, resource_id: str, target: PartitionState) -> None:
        """Request debounced catalog reads only. Never replay a command or infer success."""
        try:
            # First read at about one second including debounce. Later reads
            # retain the normal shared debounce and cover a typical exit delay.
            for index, delay in enumerate((0.5, 4.5, 10, 15, 35)):
                await asyncio.sleep(delay)
                partition = self.get(resource_id)
                if partition is None or partition.attributes.state == target:
                    return
                if index == 0:
                    self._request_reconcile("partition command follow-up", delay_s=0.5)
                else:
                    self._request_reconcile("partition command follow-up")
        finally:
            if self._command_checks.get(resource_id) is asyncio.current_task():
                self._command_checks.pop(resource_id, None)

    @cli_action()
    async def change_sensor_bypass(
        self,
        partition_id: Param_Id,
        bypass_ids: Annotated[
            list[str] | None,
            typer.Option(help="List of sensors to bypass.", show_default=True),
        ] = None,
        unbypass_ids: Annotated[
            list[str] | None,
            typer.Option(help="List of sensors to unbypass.", show_default=True),
        ] = None,
    ) -> None:
        """Bypass or unbypass sensors on a partition."""

        if not (bypass_ids or unbypass_ids):
            raise ValueError("Either bypass_ids or unbypass_ids must be provided.")

        await self._send_command(
            partition_id,
            "bypassSensors",
            {
                "bypass": "|".join(bypass_ids) if bypass_ids else "",
                "unbypass": "|".join(unbypass_ids) if unbypass_ids else "",
            },
        )
