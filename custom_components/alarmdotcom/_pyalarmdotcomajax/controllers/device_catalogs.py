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
