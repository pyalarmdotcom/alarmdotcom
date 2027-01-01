"""Alarm.com model for WaterMeters."""

from dataclasses import dataclass
from enum import Enum

from _pyalarmdotcomajax.models.base import (
    AdcDeviceResource,
    AdcResourceAttributes,
    ResourceType,
)


class WaterVolumeUnit(Enum):
    """Volume unit reported by Alarm.com water meters."""

    GALLONS = 0
    UNKNOWN = -1

    @classmethod
    def _missing_(cls: type, value: object) -> "WaterVolumeUnit":
        """Return UNKNOWN for unmapped volume unit values."""
        return WaterVolumeUnit.UNKNOWN


@dataclass(kw_only=True)
class WaterMeterAttributes(AdcResourceAttributes):
    """Attributes of a water meter."""

    water_usage_today: float | None = None
    average_daily_water_usage: float | None = None
    daily_usage_display_minimum: float | None = None
    daily_usage_display_maximum: float | None = None
    volume_unit: WaterVolumeUnit = WaterVolumeUnit.UNKNOWN
    requires_calibration_setup: bool | None = None
    has_valve: bool = False
    device_model_id: int | None = None
    water_issues_count: int | None = None


@dataclass
class WaterMeter(AdcDeviceResource[WaterMeterAttributes]):
    """WaterMeter resource."""

    resource_type = ResourceType.WATER_METER
    attributes_type = WaterMeterAttributes

    def __post_init__(self) -> None:
        """Initialize the resource."""
        super().__post_init__()
        water_issues = (self.api_resource.relationships or {}).get("water_issues")
        if water_issues and water_issues.meta is not None:
            try:
                count = water_issues.meta.count
                if count is not None:
                    self.attributes.water_issues_count = max(0, int(count))
            except (TypeError, ValueError, OverflowError):
                self.attributes.water_issues_count = None
