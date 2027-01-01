"""
Momentary object classification sensors from Alarm.com camera events.

Classification IDs and query-string names follow the HA-ADC/pyadc camera
implementation. Type 71 notification filters are not object-detection evidence. Explicit
type210 categories and per-event history classifications drive detection pulses.
Rule-setting events and historical startup backfill are excluded.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs

from _pyalarmdotcomajax.events import CameraDetectionMessage, DeviceActivityMessage, EventBrokerTopic
from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.core import CALLBACK_TYPE, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from .const import DOMAIN

if TYPE_CHECKING:
    from .hub import AlarmHub

CATEGORY_NAMES = {
    "human": "person", "familiarface": "person", "unknownface": "person",
    "vehicle": "vehicle", "familiarvehicle": "vehicle", "deliveryvehicle": "vehicle",
    "animal": "animal", "parcel": "package",
}
CATEGORY_IDS = {0: "person", 104: "person", 105: "person", 1: "vehicle", 102: "vehicle", 103: "vehicle", 101: "animal", 4: "package"}
DETECTION_CLEAR_SECONDS = 10
_LOGGER = logging.getLogger(__name__)


def detected_objects(event_type: int, extra: str) -> set[str]:
    """Decode named classifications or numeric analytics categories."""
    fields = parse_qs(extra.lstrip("?"))
    result = set()
    if event_type == 210:
        for value in fields.get("category", []):
            try:
                category = int(value)
            except ValueError:
                continue
            if category in CATEGORY_IDS:
                result.add(CATEGORY_IDS[category])
    return result


def _metadata_summary(extra: str) -> tuple[str, str, str, str]:
    """Describe only allowlisted class values and fixed metadata states."""
    fields = parse_qs(extra.lstrip("?"), keep_blank_values=True)
    names = [name.strip().lower() for value in fields.get("cnff", [])
             for name in value.split(",") if name.strip()]
    if "cnff" not in fields:
        named_status = "missing"
    elif not names:
        named_status = "empty"
    elif all(name in CATEGORY_NAMES for name in names):
        named_status = "recognized"
    elif any(name in CATEGORY_NAMES for name in names):
        named_status = "mixed"
    else:
        named_status = "unsupported"
    numeric_statuses = set()
    for value in fields.get("category", []):
        if not value.strip():
            numeric_statuses.add("empty")
            continue
        try:
            category = int(value)
        except ValueError:
            numeric_statuses.add("invalid")
        else:
            numeric_statuses.add("recognized" if category in CATEGORY_IDS else "unsupported")
    return (
        named_status,
        "+".join(sorted(numeric_statuses)) if numeric_statuses else "missing",
        ", ".join(sorted({CATEGORY_NAMES[name] for name in names if name in CATEGORY_NAMES})) or "none",
        ", ".join(sorted(detected_objects(210, extra))) or "none",
    )


@callback
def log_camera_detection(message: Any, *, sources: dict[str, int] | None = None) -> None:
    """Log only the event type and allowlisted object classes."""
    if (
        not _LOGGER.isEnabledFor(logging.DEBUG)
        or not isinstance(message, DeviceActivityMessage)
        or message.event_type not in (71, 210)
    ):
        return
    classifications = detected_objects(message.event_type, message.extra)
    named_status, numeric_status, named_classes, numeric_classes = _metadata_summary(message.extra)
    _LOGGER.debug(
        "Camera analytics event type=%s classifications=%s%s "
        "cnff_status=%s category_status=%s cnff_classes=%s category_classes=%s",
        message.event_type,
        ", ".join(sorted(classifications)) or "none",
        f" source={sources[message.id]}" if sources and message.id in sources else "",
        named_status, numeric_status, named_classes, numeric_classes,
    )


class CameraDetectionSensor(BinarySensorEntity):
    """A classification pulse, extended by each subsequent detection."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_device_class = BinarySensorDeviceClass.MOTION
    _attr_is_on = False

    def __init__(
        self, hub: AlarmHub, resource_id: str, classification: str, *, camera_name: str | None = None,
        ignore_mixed: bool = False,
    ) -> None:
        """Attach to the existing camera device without changing its entity ID."""
        self._hub = hub
        self._resource_id = resource_id
        self._classification = classification
        self._ignore_mixed = ignore_mixed
        self._started_at = dt_util.utcnow()
        self._last_detection_at: datetime | None = None
        self._detection_source: str | None = None
        self._last_classes: str | None = None
        self._cancel_clear: CALLBACK_TYPE | None = None
        self._attr_unique_id = f"{resource_id}_{classification}_detected"
        self._attr_name = f"{classification.title()} detected"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, f"camera_{resource_id}")}, name=camera_name)

    @property
    def available(self) -> bool:
        """Do not report usable analytics after the camera disappears."""
        return self._hub.available

    @property
    def extra_state_attributes(self) -> dict[str, str | None]:
        """Expose occurrence time so a delayed history event is identifiable."""
        return {
            "last_detection_at": self._last_detection_at.isoformat() if self._last_detection_at else None,
            "classification_source": self._detection_source,
            "reported_classifications": self._last_classes,
        }

    async def async_added_to_hass(self) -> None:
        """Listen only for this camera and release both subscriptions and timers."""
        await super().async_added_to_hass()
        self.async_on_remove(self._hub.api.events.subscribe(
            [EventBrokerTopic.DEVICE_ACTIVITY, EventBrokerTopic.CAMERA_DETECTION],
            self._handle_activity, ids=self._resource_id,
        ))
        self.async_on_remove(self._stop_timer)

    @callback
    def _stop_timer(self) -> None:
        """Cancel a pending clear during unload or a repeated detection."""
        if self._cancel_clear is not None:
            self._cancel_clear()
            self._cancel_clear = None

    @callback
    def _handle_activity(self, message: Any) -> None:
        """Refresh the pulse only for this sensor's classification."""
        now = dt_util.utcnow()
        if isinstance(message, CameraDetectionMessage):
            if type(message.classification) is not int:
                return
            classes = {CATEGORY_IDS[message.classification]} if message.classification in CATEGORY_IDS else set()
            occurred_at = message.occurred_at
        elif isinstance(message, DeviceActivityMessage):
            classes = detected_objects(message.event_type, message.extra)
            occurred_at = dt_util.parse_datetime(message.event_date_utc) if message.event_date_utc else now
        else:
            return
        if message.id != self._resource_id or self._classification not in classes:
            return
        if self._ignore_mixed and len(classes) > 1:
            return
        if occurred_at is None or occurred_at.tzinfo is None:
            return
        if not self._started_at <= occurred_at <= now or now - occurred_at > timedelta(minutes=5):
            return
        if self._last_detection_at is not None and occurred_at <= self._last_detection_at:
            return
        self._last_detection_at = occurred_at
        self._last_classes = ", ".join(sorted(classes))
        self._detection_source = "activity_history" if isinstance(message, CameraDetectionMessage) else "websocket"
        self._stop_timer()
        self._attr_is_on = True
        self.async_write_ha_state()
        self._cancel_clear = async_call_later(self.hass, DETECTION_CLEAR_SECONDS, self._clear)

    @callback
    def _clear(self, _now: Any) -> None:
        """End the pulse without requiring a nonexistent ADC clear event."""
        self._cancel_clear = None
        self._attr_is_on = False
        self.async_write_ha_state()
