"""Alarm.com controller for water sensors."""

from types import MappingProxyType
from typing import TYPE_CHECKING

from _pyalarmdotcomajax.const import ATTR_DESIRED_STATE, ATTR_STATE
from _pyalarmdotcomajax.controllers.base import BaseController, device_controller
from _pyalarmdotcomajax.models.base import ResourceType
from _pyalarmdotcomajax.models.sensor import SensorState
from _pyalarmdotcomajax.models.water_sensor import WaterSensor
from _pyalarmdotcomajax.websocket.client import SupportedResourceEvents
from _pyalarmdotcomajax.websocket.messages import BaseWSMessage, EventWSMessage, ResourceEventType

if TYPE_CHECKING:
    from _pyalarmdotcomajax.models import AdcResourceT

WATER_SENSOR_EVENT_STATE_MAP = MappingProxyType(
    {
        ResourceEventType.Opened: SensorState.OPEN,
        ResourceEventType.Closed: SensorState.CLOSED,
    }
)


@device_controller(ResourceType.WATER_SENSOR, WaterSensor)
class WaterSensorController(BaseController[WaterSensor]):
    """Controller for water sensors."""

    # This controller subscribed to Opened/Closed but defined neither a state
    # map nor a _handle_event override, so every water-leak event reached
    # _base_handle_event and was discarded with the resource unmodified.
    _event_state_map = WATER_SENSOR_EVENT_STATE_MAP
    _supported_resource_events = SupportedResourceEvents(events=[*WATER_SENSOR_EVENT_STATE_MAP.keys()])

    async def _handle_event(self, adc_resource: "AdcResourceT", message: BaseWSMessage) -> "AdcResourceT":
        """Refresh explicit issue status rather than translating generic water events."""
        if (
            isinstance(adc_resource, WaterSensor)
            and adc_resource.attributes.state in (SensorState.ISSUE, SensorState.OK)
            and isinstance(message, EventWSMessage)
            and message.subtype in WATER_SENSOR_EVENT_STATE_MAP
        ):
            # These events establish water activation, not the meaning of an
            # aggregate issue indicator. Undo the generic base-handler mapping
            # and retain the last reported values until REST reconciles them.
            desired = adc_resource.attributes.desired_state
            adc_resource.api_resource.attributes.update({
                ATTR_STATE: adc_resource.attributes.state.value,
                ATTR_DESIRED_STATE: desired.value if desired is not None else None,
            })
            self._request_reconcile("water issue status event")
        return adc_resource
