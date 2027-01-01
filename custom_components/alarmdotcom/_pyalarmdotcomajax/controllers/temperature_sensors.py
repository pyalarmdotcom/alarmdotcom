"""Catalog-backed, read-only remote temperature sensor discovery and updates."""

from _pyalarmdotcomajax.controllers.base import BaseController, device_controller
from _pyalarmdotcomajax.models.base import ResourceType
from _pyalarmdotcomajax.models.remote_temperature_sensor import RemoteTemperatureSensor
from _pyalarmdotcomajax.websocket.client import SupportedResourceEvents
from _pyalarmdotcomajax.websocket.messages import BaseWSMessage, PropertyChangeWSMessage, ResourcePropertyChangeType


@device_controller(ResourceType.REMOTE_TEMPERATURE_SENSOR, RemoteTemperatureSensor)
class RemoteTemperatureSensorController(BaseController[RemoteTemperatureSensor]):
    """Read catalog values without probing an undocumented sensor endpoint."""

    _supported_resource_events = SupportedResourceEvents(property_changes=[ResourcePropertyChangeType.AmbientTemperature])

    async def _inject_attributes(self, resource: RemoteTemperatureSensor) -> RemoteTemperatureSensor:
        """Web ambientTemp follows the authenticated account's temperature units."""
        resource.attributes.uses_celsius = self._bridge.auth_controller.use_celsius
        return resource

    async def _handle_event(self, adc_resource: RemoteTemperatureSensor, message: BaseWSMessage) -> RemoteTemperatureSensor:
        """Reconcile temperature notifications using authoritative catalog readings."""
        if isinstance(message, PropertyChangeWSMessage) and message.subtype == ResourcePropertyChangeType.AmbientTemperature:
            # Do not apply the raw WebSocket value as if it used web/profile units.
            # A refresh also updates humidity and malfunction information together.
            self._request_reconcile("remote temperature sensor changed")
        return adc_resource
