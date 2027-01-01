"""Alarm.com controller for water sensors."""

import time
from types import MappingProxyType
from typing import TYPE_CHECKING

from _pyalarmdotcomajax.const import ATTR_DESIRED_STATE, ATTR_STATE
from _pyalarmdotcomajax.controllers.base import BaseController, device_controller
from _pyalarmdotcomajax.models.base import ResourceType
from _pyalarmdotcomajax.models.jsonapi import Resource
from _pyalarmdotcomajax.models.sensor import SensorState
from _pyalarmdotcomajax.models.water_sensor import WaterSensor
from _pyalarmdotcomajax.websocket.client import SupportedResourceEvents
from _pyalarmdotcomajax.websocket.messages import BaseWSMessage, EventWSMessage, ResourceEventType

if TYPE_CHECKING:
    from _pyalarmdotcomajax.models import AdcResourceT

WATER_SENSOR_EVENT_STATE_MAP = MappingProxyType(
    {
        ResourceEventType.Opened: SensorState.WET,
        ResourceEventType.Closed: SensorState.DRY,
    }
)


@device_controller(ResourceType.WATER_SENSOR, WaterSensor)
class WaterSensorController(BaseController[WaterSensor]):
    """Controller for water sensors."""

    # The mobile water handlers distinguish activation and restoration from
    # contact position. Use the web enum's WET/DRY values, not mobile numbers.
    _event_state_map = WATER_SENSOR_EVENT_STATE_MAP
    _supported_resource_events = SupportedResourceEvents(events=[*WATER_SENSOR_EVENT_STATE_MAP.keys()])

    async def initialize(self, target_device_ids: list[str] | None = None) -> None:
        """Retain advertised IDs before subscribing to initial catalog delivery."""
        if target_device_ids is not None:
            self._target_device_ids.update(target_device_ids)
        await super().initialize(target_device_ids)

    async def _refresh(
        self,
        pre_fetched: list[Resource] | None = None,
        resource_id: str | None = None,
        fetch_started: float | None = None,
    ) -> None:
        """Use catalog resources first and fetch only missing advertised detectors."""
        if self._api_data_provider is not None and pre_fetched is not None:
            resources = list(pre_fetched)
            present = {resource.id for resource in resources if resource.type == self.resource_type}
            if fetch_started is None:
                fetch_started = time.monotonic()
            for missing_id in sorted(self._target_device_ids - present):
                response = await self._bridge.get(self.resource_type, missing_id)
                data = response.data if isinstance(response.data, list) else [response.data]
                resources.extend(
                    resource for resource in data
                    if resource.type == self.resource_type and resource.id == missing_id
                )
            pre_fetched = resources
        await super()._refresh(pre_fetched, resource_id, fetch_started)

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
