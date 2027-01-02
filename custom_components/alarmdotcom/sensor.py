"""Interfaces with Alarm.com sensors."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Generic

import _pyalarmdotcomajax as pyadc
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfTemperature, UnitOfVolume
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import DiscoveryInfoType

from .const import DOMAIN
from .entity import (
    AdcControllerT,
    AdcEntity,
    AdcEntityDescription,
    AdcManagedDeviceT,
    available_fn,
)
from .util import cleanup_orphaned_entities_and_devices

if TYPE_CHECKING:
    from .activity_history import ActivityFeedTracker
    from .auto_off import AutoOffManager
    from .hub import AlarmHub

# Entities are updated via push (websocket events), not per-entity polling -
# PARALLEL_UPDATES has no effect on update frequency here, but setting it
# to 0 is still the correct, explicit signal for a push-based integration.
PARALLEL_UPDATES = 0

log = logging.getLogger(__name__)

BATTERY_CLASSIFICATION_LABELS: dict[pyadc.base.BatteryLevel, str] = {
    pyadc.base.BatteryLevel.CRITICAL: "Critical",
    pyadc.base.BatteryLevel.LOW: "Low",
    pyadc.base.BatteryLevel.MEDIUM: "Medium",
    pyadc.base.BatteryLevel.HIGH: "High",
    pyadc.base.BatteryLevel.NONE: "None",
}

BATTERY_CLASSIFICATION_OPTIONS = list(BATTERY_CLASSIFICATION_LABELS.values())


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
    discovery_info: DiscoveryInfoType | None = None,
) -> None:
    """Set up the sensor platform."""

    hub: AlarmHub = config_entry.runtime_data.hub
    auto_off_manager: AutoOffManager = config_entry.runtime_data.auto_off_manager
    activity_feed_tracker: ActivityFeedTracker = config_entry.runtime_data.activity_feed_tracker

    entities: list[AdcSensorEntity] = []
    for entity_description in ENTITY_DESCRIPTIONS:
        entities.extend(
            AdcSensorEntity(hub=hub, resource_id=device.id, description=entity_description)
            for device in hub.api.managed_devices.values()
            if entity_description.supported_fn(hub, device.id)
        )

    battery_summary_entities: list[AdcBatterySummarySensor] = [
        AdcBatterySummarySensor(hub=hub, level=pyadc.base.BatteryLevel.LOW, name="Low Battery Count"),
        AdcBatterySummarySensor(hub=hub, level=pyadc.base.BatteryLevel.CRITICAL, name="Critical Battery Count"),
    ]

    auto_off_summary_entities: list[AdcActiveAutoOffTimersSensor] = [
        AdcActiveAutoOffTimersSensor(hub=hub, auto_off_manager=auto_off_manager),
    ]

    activity_feed_entities: list[AdcRecentActivitySensor] = [
        AdcRecentActivitySensor(hub=hub, activity_feed_tracker=activity_feed_tracker),
    ]

    water_meter_entities: list[AdcWaterMeterSensorEntity] = [
        AdcWaterMeterSensorEntity(hub=hub, resource_id=meter.id, description=description)
        for meter in hub.api.water_meters
        for description in WATER_METER_SENSOR_DESCRIPTIONS
    ]

    all_entities = [
        *entities,
        *water_meter_entities,
        *battery_summary_entities,
        *auto_off_summary_entities,
        *activity_feed_entities,
        AdcRefreshErrorSensor(hub),
        AdcHealthSensor(hub, "last_successful_refresh", "Last successful refresh", lambda h: h.api.last_successful_refresh),
        AdcHealthSensor(hub, "websocket_status", "WebSocket status", websocket_status),
        AdcHealthSensor(hub, "websocket_reconnections", "WebSocket reconnections", lambda h: h.api.ws_controller.retry_handshakes),
        AdcHealthSensor(hub, "last_websocket_connection", "Last WebSocket connection", lambda h: h.api.ws_controller.last_handshake),
        AdcHealthSensor(hub, "session_repair_attempts", "Session repair attempts", lambda h: h.api.session_repair_attempts),
    ]
    async_add_entities(all_entities)

    current_entity_ids = {entity.entity_id for entity in all_entities}
    current_unique_ids = {uid for uid in (entity.unique_id for entity in all_entities) if uid is not None}
    # A missing meter on a transiently incomplete inventory is not proof it was removed.
    await cleanup_orphaned_entities_and_devices(
        hass, config_entry, current_entity_ids, current_unique_ids, "sensor",
        preserve_unique_id_suffixes=("_water_usage_today", "_average_daily_water_usage", "_water_issues_count"),
    )


@callback
def battery_percentage_supported_fn(hub: AlarmHub, resource_id: str) -> bool:
    """Check if the battery percentage sensor is supported."""

    resource = hub.api.managed_devices.get(resource_id)
    if resource is None:
        return False

    return getattr(resource.attributes, "battery_level_pct", None) is not None


@callback
def battery_percentage_native_value_fn(hub: AlarmHub, resource_id: str) -> int | None:
    """Return the native battery percentage value."""

    resource = hub.api.managed_devices.get(resource_id)
    if resource is None:
        return None

    return getattr(resource.attributes, "battery_level_pct", None)


@callback
def battery_classification_supported_fn(hub: AlarmHub, resource_id: str) -> bool:
    """Check if the battery classification sensor is supported."""

    resource = hub.api.managed_devices.get(resource_id)
    if resource is None:
        return False

    classification = getattr(resource.attributes, "battery_level_classification", None)
    return isinstance(resource, pyadc.partition.Partition) or classification not in (None, pyadc.base.BatteryLevel.NONE)


@callback
def battery_classification_native_value_fn(hub: AlarmHub, resource_id: str) -> str | None:
    """Return the battery classification label."""

    resource = hub.api.managed_devices.get(resource_id)
    if resource is None:
        return None

    classification = getattr(resource.attributes, "battery_level_classification", None)
    if classification is None:
        return None
    if classification is pyadc.base.BatteryLevel.NONE and not isinstance(resource, pyadc.partition.Partition):
        return None

    return BATTERY_CLASSIFICATION_LABELS.get(classification, str(classification).title())


@callback
def remote_temperature_supported_fn(hub: AlarmHub, resource_id: str) -> bool:
    """Only the observed remote resource type provides these entities."""
    return isinstance(hub.api.managed_devices.get(resource_id), pyadc.remote_temperature_sensor.RemoteTemperatureSensor)


@callback
def remote_humidity_supported_fn(hub: AlarmHub, resource_id: str) -> bool:
    """Expose humidity only when the sensor explicitly advertises support."""
    resource = hub.api.managed_devices.get(resource_id)
    return remote_temperature_supported_fn(hub, resource_id) and resource.attributes.supports_humidity


@callback
def remote_temperature_available_fn(hub: AlarmHub, resource_id: str) -> bool:
    """Do not present the cached reading from an offline/malfunctioning sensor as live."""
    resource = hub.api.managed_devices.get(resource_id)
    return available_fn(hub, resource_id) and not resource.attributes.is_malfunctioning


@callback
def remote_temperature_native_value_fn(hub: AlarmHub, resource_id: str) -> float | None:
    """Return a reading, retaining zero and negative temperatures."""
    resource = hub.api.managed_devices.get(resource_id)
    return resource.attributes.ambient_temp if isinstance(resource, pyadc.remote_temperature_sensor.RemoteTemperatureSensor) else None


@callback
def remote_humidity_native_value_fn(hub: AlarmHub, resource_id: str) -> float | None:
    """Return humidity only from the supported remote sensor model."""
    resource = hub.api.managed_devices.get(resource_id)
    return resource.attributes.humidity_level if isinstance(resource, pyadc.remote_temperature_sensor.RemoteTemperatureSensor) else None


@dataclass(frozen=True, kw_only=True)
class AdcSensorEntityDescription(
    Generic[AdcManagedDeviceT, AdcControllerT],
    AdcEntityDescription[AdcManagedDeviceT, AdcControllerT],
    SensorEntityDescription,
):
    """Base Alarm.com sensor entity description."""

    native_value_fn: Callable[[AlarmHub, str], str | int | float | None]
    """Return the sensor native value."""


ENTITY_DESCRIPTIONS: list[AdcSensorEntityDescription] = [
    AdcSensorEntityDescription[pyadc.remote_temperature_sensor.RemoteTemperatureSensor, pyadc.RemoteTemperatureSensorController](
        key="ambient_temp",
        controller_fn=lambda hub, resource_id: hub.api.remote_temperature_sensors,
        name=None,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        supported_fn=remote_temperature_supported_fn,
        available_fn=remote_temperature_available_fn,
        native_value_fn=remote_temperature_native_value_fn,
    ),
    AdcSensorEntityDescription[pyadc.remote_temperature_sensor.RemoteTemperatureSensor, pyadc.RemoteTemperatureSensorController](
        key="humidity_level",
        controller_fn=lambda hub, resource_id: hub.api.remote_temperature_sensors,
        name="Humidity",
        device_class=SensorDeviceClass.HUMIDITY,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        supported_fn=remote_humidity_supported_fn,
        available_fn=remote_temperature_available_fn,
        native_value_fn=remote_humidity_native_value_fn,
    ),
    AdcSensorEntityDescription[pyadc.base.AdcDeviceResource, pyadc.BaseController](
        key="battery_level_pct",
        controller_fn=lambda hub, resource_id: hub.api.get_controller(resource_id),
        name="Battery",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=SensorDeviceClass.BATTERY,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        supported_fn=battery_percentage_supported_fn,
        native_value_fn=battery_percentage_native_value_fn,
    ),
    AdcSensorEntityDescription[pyadc.base.AdcDeviceResource, pyadc.BaseController](
        key="battery_level_classification",
        controller_fn=lambda hub, resource_id: hub.api.get_controller(resource_id),
        name="Battery Status",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=SensorDeviceClass.ENUM,
        options=BATTERY_CLASSIFICATION_OPTIONS,
        supported_fn=battery_classification_supported_fn,
        native_value_fn=battery_classification_native_value_fn,
    ),
]


class AdcSensorEntity(AdcEntity[AdcManagedDeviceT, AdcControllerT], SensorEntity):
    """Base Alarm.com sensor entity."""

    entity_description: AdcSensorEntityDescription

    @callback
    def initiate_state(self) -> None:
        """Initiate entity state."""

        self._attr_native_value = self.entity_description.native_value_fn(self.hub, self.resource_id)

        super().initiate_state()

    @callback
    def update_state(self, message: pyadc.EventBrokerMessage | None = None) -> None:
        """Update entity state."""

        if isinstance(message, pyadc.ResourceEventMessage):
            if self.entity_description.device_class == SensorDeviceClass.TEMPERATURE:
                resource = self.hub.api.managed_devices.get(self.resource_id)
                if resource is not None:
                    self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS if resource.attributes.uses_celsius else UnitOfTemperature.FAHRENHEIT
            self._attr_native_value = self.entity_description.native_value_fn(self.hub, self.resource_id)


def websocket_status(hub: AlarmHub) -> str | None:
    """Report the live socket independently of polling health."""
    controller = hub.api.ws_controller
    if controller is None:
        return None
    return "connected" if controller.connected else "disconnected"


class AdcHealthSensor(SensorEntity):
    """Read cached health values without requesting cloud updates."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_should_poll = True

    def __init__(self, hub: AlarmHub, key: str, name: str,
                 read: Callable[[AlarmHub], datetime | int | str | None]) -> None:
        """Associate the diagnostic with the existing system device."""
        self.hub = hub
        self._read = read
        self._attr_name = name
        self._attr_unique_id = f"{hub.config_entry.entry_id}_{key}"
        if key in {"last_successful_refresh", "last_websocket_connection"}:
            self._attr_device_class = SensorDeviceClass.TIMESTAMP
        system_id = getattr(hub.api.active_system, "id", None)
        if isinstance(system_id, str) and system_id:
            self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, system_id)})

    async def async_update(self) -> None:
        """Sample the local bridge during the Home Assistant polling cycle."""
        self._attr_native_value = self._read(self.hub)
        if self._read is websocket_status:
            reconciled = getattr(self.hub.api, "last_successful_reconcile", None)
            client = self.hub.api.ws_controller
            self._attr_extra_state_attributes = {} if client is None else {
                "transport_state": client.state.value,
                "last_close_code": getattr(client, "last_close_code", None),
                "last_failure_stage": getattr(client, "last_failure_stage", None),
                "last_failure_type": getattr(client, "last_failure_type", None),
                "last_1008_category": getattr(client, "last_1008_category", None),
                "last_1008_text_frames": getattr(client, "last_1008_text_frames", None),
                "policy_closures": getattr(client, "policy_closures", None),
                "handshake_timeouts": getattr(client, "handshake_timeouts", None),
                "retry_delay_s": getattr(client, "retry_delay_s", None),
                "stable_reconnections": self.hub.websocket_reconnections,
                "last_1008_stream_s": getattr(client, "last_1008_stream_s", None),
                "last_1008_token_request_age_s": getattr(client, "last_1008_token_request_age_s", None),
                "stale_context_discards": getattr(client, "stale_context_discards", 0),
                "last_successful_reconcile": reconciled.isoformat() if isinstance(reconciled, datetime) else None,
                "fallback_requests": getattr(self.hub, "fallback_requests", 0),
                "reconcile_failures": getattr(self.hub.api, "reconcile_failures", 0),
                "device_events": client.device_events,
                "last_device_event": client.last_device_event.isoformat() if client.last_device_event else None,
            }


class AdcRefreshErrorSensor(SensorEntity):
    """Report controller failures from the most recent completed full refresh."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_name = "Last refresh errors"
    _attr_should_poll = True

    def __init__(self, hub: AlarmHub) -> None:
        """Attach the diagnostic to the existing system device."""
        self.hub = hub
        self._attr_unique_id = f"{hub.config_entry.entry_id}_last_refresh_errors"
        system_id = getattr(hub.api.active_system, "id", None)
        if isinstance(system_id, str) and system_id:
            self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, system_id)})

    async def async_update(self) -> None:
        """Sample the cached count without issuing another cloud request."""
        api = self.hub.api
        self._attr_native_value = api.last_refresh_errors if api.has_completed_refresh else None


class AdcBatterySummarySensor(SensorEntity):
    """
    Aggregate count of devices at a given battery-level classification, account-wide.

    Unlike every other entity in this platform, this is a single, permanent
    entity per classification (not one per device) - it doesn't fit the
    per-resource_id AdcEntity base class, which is hard-wired to react to
    updates for one specific device. Subscribes with ids=None (matching
    AlarmBridge.subscribe's own documented "all resource controllers"
    behavior) so it recomputes whenever any device's battery status
    changes, not just at startup.
    """

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "devices"

    def __init__(self, hub: AlarmHub, level: pyadc.base.BatteryLevel, name: str) -> None:
        """Initialize the battery summary sensor."""

        self.hub = hub
        self._level = level
        self._attr_name = name
        self._attr_unique_id = f"{hub.config_entry.entry_id}_battery_summary_{level.name.lower()}"

        system_id = getattr(hub.api.active_system, "id", None)
        self._attr_device_info = (
            DeviceInfo(identifiers={(DOMAIN, system_id)}) if isinstance(system_id, str) else None
        )

        self._recompute()

    @callback
    def _recompute(self, message: pyadc.EventBrokerMessage | None = None) -> None:
        """Recount matching devices and refresh the device-name attribute list."""

        matching = [
            device
            for device in self.hub.api.managed_devices.values()
            if getattr(device.attributes, "battery_level_classification", None) == self._level
        ]
        self._attr_native_value = len(matching)
        self._attr_extra_state_attributes = {"devices": sorted(device.name for device in matching)}

    async def async_added_to_hass(self) -> None:
        """Subscribe to updates for every resource, not just one device."""

        self.async_on_remove(self.hub.api.subscribe(self._event_handler, None))

    @callback
    def _event_handler(self, message: pyadc.EventBrokerMessage) -> None:
        """Refresh the summary when a resource is added, updated, or removed."""

        if message.topic in (
            pyadc.EventBrokerTopic.RESOURCE_ADDED,
            pyadc.EventBrokerTopic.RESOURCE_UPDATED,
            pyadc.EventBrokerTopic.RESOURCE_DELETED,
        ):
            self._recompute(message)
            self.async_write_ha_state()


class AdcActiveAutoOffTimersSensor(SensorEntity):
    """
    Count of currently-pending auto-off timers, account-wide.

    Same architecture as AdcBatterySummarySensor (a single, permanent,
    account-level entity rather than one per device) but reacts to a
    different source of change: AutoOffManager's own listener mechanism,
    since a timer being set or cancelled via the set_auto_off/cancel_auto_off
    services isn't an Alarm.com resource event at all - hub.api.subscribe
    would never see it.
    """

    _attr_has_entity_name = True
    _attr_name = "Active Auto-Off Timers"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "timers"
    _attr_icon = "mdi:timer-outline"

    def __init__(self, hub: AlarmHub, auto_off_manager: AutoOffManager) -> None:
        """Initialize the active auto-off timers sensor."""

        self.hub = hub
        self._auto_off_manager = auto_off_manager
        self._attr_unique_id = f"{hub.config_entry.entry_id}_active_auto_off_timers"

        system_id = getattr(hub.api.active_system, "id", None)
        self._attr_device_info = (
            DeviceInfo(identifiers={(DOMAIN, system_id)}) if isinstance(system_id, str) else None
        )

        self._recompute()

    @callback
    def _recompute(self) -> None:
        """Recount active timers and refresh the per-light off-time attribute list."""

        active = self._auto_off_manager.get_all_active()
        self._attr_native_value = len(active)
        self._attr_extra_state_attributes = {
            "timers": {
                self._friendly_name(entity_id): off_at.isoformat()
                for entity_id, off_at in sorted(active.items(), key=lambda item: item[1])
            }
        }

    def _friendly_name(self, entity_id: str) -> str:
        """Return the light's current friendly name, falling back to its entity_id if unavailable."""

        state = self.hub.hass.states.get(entity_id)
        return state.name if state is not None else entity_id

    async def async_added_to_hass(self) -> None:
        """Subscribe to the auto-off manager's own change notifications."""

        self.async_on_remove(self._auto_off_manager.add_listener(self._on_change))

    @callback
    def _on_change(self) -> None:
        """Recompute and push state whenever a timer is set, cancelled, or fires."""

        self._recompute()
        self.async_write_ha_state()


@dataclass(frozen=True, kw_only=True)
class AdcWaterMeterSensorEntityDescription(SensorEntityDescription):
    """Alarm.com water meter sensor entity description."""

    native_value_fn: Callable[[pyadc.water_meter.WaterMeter], int | float | None]
    volume_device_class: SensorDeviceClass | None = None


WATER_METER_SENSOR_DESCRIPTIONS: tuple[AdcWaterMeterSensorEntityDescription, ...] = (
    AdcWaterMeterSensorEntityDescription(
        key="water_usage_today",
        name="Water Usage Today",
        volume_device_class=SensorDeviceClass.WATER,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_value_fn=lambda meter: meter.attributes.water_usage_today,
    ),
    AdcWaterMeterSensorEntityDescription(
        key="average_daily_water_usage",
        name="Average Daily Water Usage",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:water",
        native_value_fn=lambda meter: meter.attributes.average_daily_water_usage,
    ),
    AdcWaterMeterSensorEntityDescription(
        key="water_issues_count",
        name="Water Issues",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:water-alert",
        native_value_fn=lambda meter: meter.attributes.water_issues_count,
    ),
)


class AdcWaterMeterSensorEntity(SensorEntity):
    """Alarm.com water meter sensor entity supporting standalone and shared-ID meters."""

    entity_description: AdcWaterMeterSensorEntityDescription
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self,
        hub: AlarmHub,
        resource_id: str,
        description: AdcWaterMeterSensorEntityDescription,
    ) -> None:
        """Initialize the water meter sensor."""
        self.hub = hub
        self.resource_id = resource_id
        self.entity_description = description
        self._removal_requested = False

        meter = hub.api.water_meters.get(resource_id)
        name = meter.name if meter is not None else resource_id
        self._attr_unique_id = f"{resource_id}_{description.key}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, resource_id)}, name=name)
        self._refresh_from_meter()

    @callback
    def _refresh_from_meter(self) -> None:
        """Refresh state, availability, and unit from the WaterMeter resource."""
        meter = self.hub.api.water_meters.get(self.resource_id)
        if self.entity_description.key == "water_issues_count":
            required = getattr(meter.attributes, "requires_calibration_setup", None) if meter else None
            self._attr_extra_state_attributes = {"requires_calibration_setup": required} if isinstance(required, bool) else {}
        self._attr_available = self.hub.available and meter is not None
        if meter is None:
            self._attr_native_value = None
            return

        self._attr_native_value = self.entity_description.native_value_fn(meter)
        if self.entity_description.key in ("water_usage_today", "average_daily_water_usage"):
            if meter.attributes.volume_unit == pyadc.water_meter.WaterVolumeUnit.GALLONS:
                self._attr_native_unit_of_measurement = UnitOfVolume.GALLONS
                self._attr_device_class = self.entity_description.volume_device_class
            else:
                self._attr_native_unit_of_measurement = None
                self._attr_device_class = None

    async def async_added_to_hass(self) -> None:
        """Subscribe to updates for this resource ID."""
        self.async_on_remove(self.hub.api.subscribe(self._event_handler, self.resource_id))

    @callback
    def _event_handler(self, message: pyadc.EventBrokerMessage) -> None:
        """Handle resource events scoped strictly to WaterMeter resources."""
        if message.topic == pyadc.EventBrokerTopic.CONNECTION_EVENT:
            self._refresh_from_meter()
            self.async_write_ha_state()
            return

        if (
            isinstance(message, pyadc.ResourceEventMessage)
            and message.resource is not None
            and not isinstance(message.resource, pyadc.water_meter.WaterMeter)
        ):
            return

        if message.topic in (
            pyadc.EventBrokerTopic.RESOURCE_ADDED,
            pyadc.EventBrokerTopic.RESOURCE_UPDATED,
        ):
            self._refresh_from_meter()
            self.async_write_ha_state()
        elif (
            message.topic == pyadc.EventBrokerTopic.RESOURCE_DELETED
            and self.hub.api.water_meters.get(self.resource_id) is None
            and not self._removal_requested
        ):
            self._removal_requested = True
            self.hass.async_create_task(self.async_remove(force_remove=True))


class AdcRecentActivitySensor(SensorEntity):
    """
    Most recent curated Alarm.com activity event, account-wide, with a short rolling history attribute.

    Same account-wide singleton architecture as AdcBatterySummarySensor and
    AdcActiveAutoOffTimersSensor, reacting to ActivityFeedTracker's own
    listener mechanism (the same one lock unlock attribution uses) rather
    than hub.api.subscribe - a curated activity event is sourced from
    Alarm.com's activity history endpoint, not a live resource-update
    event, so hub.api.subscribe would never see it.
    """

    _attr_has_entity_name = True
    _attr_name = "Recent Activity"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:history"

    def __init__(self, hub: AlarmHub, activity_feed_tracker: ActivityFeedTracker) -> None:
        """Initialize the recent activity sensor."""

        self.hub = hub
        self._activity_feed_tracker = activity_feed_tracker
        self._attr_unique_id = f"{hub.config_entry.entry_id}_recent_activity"

        system_id = getattr(hub.api.active_system, "id", None)
        self._attr_device_info = (
            DeviceInfo(identifiers={(DOMAIN, system_id)}) if isinstance(system_id, str) else None
        )

        self._recompute()

    @callback
    def _recompute(self) -> None:
        """Refresh the current-value description and the recent-events attribute list."""

        recent = self._activity_feed_tracker.get_recent_activity()
        self._attr_native_value = recent[0]["description"] if recent else "No recent activity"
        self._attr_extra_state_attributes = {"recent_events": recent}

    async def async_added_to_hass(self) -> None:
        """Subscribe to the activity feed tracker's own change notifications."""

        self.async_on_remove(self._activity_feed_tracker.add_listener(self._on_change))

    @callback
    def _on_change(self) -> None:
        """Recompute and push state whenever new curated activity is found."""

        self._recompute()
        self.async_write_ha_state()
