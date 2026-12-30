"""Alarm.com controller for systems."""

import asyncio
import logging
from typing import Any

from _pyalarmdotcomajax.controllers.base import BaseController
from _pyalarmdotcomajax.models.base import ResourceType
from _pyalarmdotcomajax.models.device_catalog import DeviceCatalog

log = logging.getLogger(__name__)


class DeviceCatalogController(BaseController[DeviceCatalog]):
    """Controller for systems."""

    resource_type = ResourceType.DEVICE_CATALOG
    _resource_class = DeviceCatalog
    _requires_target_ids = True

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._catalog_refresh_lock = asyncio.Lock()

    async def _refresh(self, *args: Any, **kwargs: Any) -> None:
        """Keep periodic, reconciliation and reconnect requests in order per catalog."""
        # The hub lock covers periodic polls only. Other callers can otherwise
        # publish a slow older response after a newer one, even without any
        # intervening WebSocket event. Keep every request, including retries.
        async with self._catalog_refresh_lock:
            await super()._refresh(*args, **kwargs)

    def environmental_inventory(self) -> dict[str, dict[str, int]]:
        """Count environmental field coverage without exposing device identifiers or readings."""
        inventory: dict[str, dict[str, int]] = {}
        groups = {
            "devices/thermostat": "thermostats",
            "devices/water-sensor": "water_sensors",
            "devices/remote-temperature-sensor": "remote_temperature_sensors",
            "devices/commercial-temperature-sensor": "commercial_temperature_sensors",
        }
        for item in self._included_resources:
            attrs = item.attributes or {}
            group = groups.get(item.type)
            if item.type == "devices/sensor" and attrs.get("device_type") in (8, "8"):
                group = "freeze_sensors"
            if group is None:
                continue
            counts = inventory.setdefault(group, {"count": 0})
            counts["count"] += 1
            for key in ("state", "open_closed_status", "is_monitoring_enabled", "is_malfunctioning",
                        "battery_level_classification", "battery_level_null", "ambient_temp", "humidity_level", "supports_humidity"):
                if attrs.get(key) is not None:
                    counts[key] = counts.get(key, 0) + 1
            if group == "freeze_sensors":
                for field in ("is_monitoring_enabled", "is_malfunctioning"):
                    flag = attrs.get(field)
                    if isinstance(flag, bool):
                        bucket = f"{field}_{str(flag).lower()}"
                        counts[bucket] = counts.get(bucket, 0) + 1
                status = attrs.get("open_closed_status")
                if type(status) is int and 0 <= status <= 4:
                    bucket = f"open_closed_status_{status}"
                    counts[bucket] = counts.get(bucket, 0) + 1
                if attrs.get("state") in (0, "0"):
                    counts["zero_state"] = counts.get("zero_state", 0) + 1
                label = attrs.get("display_state_text")
                if isinstance(label, str) and label.strip():
                    counts["display_state_text"] = counts.get("display_state_text", 0) + 1
            if attrs.get("state") in (None, 0, "0"):
                counts["missing_or_zero_state"] = counts.get("missing_or_zero_state", 0) + 1
        for key in (
            "freeze_sensors",
            "water_sensors",
            "thermostats",
            "remote_temperature_sensors",
            "commercial_temperature_sensors",
        ):
            inventory.setdefault(key, {"count": 0})
        return inventory

    def temperature_inventory(self) -> dict[str, dict[str, int]]:
        """Count possible standalone sensors and known field names without values or IDs."""
        inventory: dict[str, dict[str, int]] = {}
        for item in self._included_resources:
            if item.type not in ("devices/remote-temperature-sensor", "devices/commercial-temperature-sensor"):
                continue
            group = inventory.setdefault(item.type, {"count": 0})
            group["count"] += 1
            for key in ("temperature", "ambient_temp", "current_temperature", "temperature_unit", "uses_celsius"):
                if key in (item.attributes or {}):
                    group[key] = group.get(key, 0) + 1
        return inventory

