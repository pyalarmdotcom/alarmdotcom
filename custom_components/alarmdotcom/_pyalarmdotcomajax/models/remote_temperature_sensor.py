"""Read-only remote temperature resources observed in the web device catalog."""

import math
from dataclasses import dataclass, field
from typing import Any

from _pyalarmdotcomajax.models.base import AdcDeviceResource, BaseManagedDeviceAttributes, ResourceType


@dataclass(kw_only=True)
class RemoteTemperatureSensorAttributes(BaseManagedDeviceAttributes):
    """Keep the web state opaque; it is not a contact open/closed enum."""

    state: Any
    ambient_temp: float | None = None
    supports_humidity: bool = False
    humidity_level: float | None = None
    uses_celsius: bool = False

    @classmethod
    def __pre_deserialize__(cls, data: dict[str, Any]) -> dict[str, Any]:
        """Missing or malformed readings remain unknown, never a fabricated zero."""
        data = super().__pre_deserialize__(dict(data))
        data["supports_humidity"] = data.get("supports_humidity") is True
        for key in ("ambient_temp", "humidity_level"):
            value = data.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                data[key] = None
        humidity = data.get("humidity_level")
        if humidity is not None and not 0 <= humidity <= 100:
            data["humidity_level"] = None
        return data

    @property
    def loading(self) -> bool:
        """The shared web loading-state marker is -1."""
        return self.state == -1


@dataclass
class RemoteTemperatureSensor(AdcDeviceResource[RemoteTemperatureSensorAttributes]):
    """A standalone sensor, independent of thermostat pairing."""

    resource_type = ResourceType.REMOTE_TEMPERATURE_SENSOR
    attributes_type = RemoteTemperatureSensorAttributes
    model: str | None = field(init=False, default=None)
