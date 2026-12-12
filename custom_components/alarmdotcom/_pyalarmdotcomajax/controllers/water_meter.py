"""Alarm.com controller for WaterMeters."""

from _pyalarmdotcomajax.controllers.base import BaseController, device_controller
from _pyalarmdotcomajax.models.base import ResourceType
from _pyalarmdotcomajax.models.water_meter import WaterMeter
from _pyalarmdotcomajax.websocket.client import WebSocketState


@device_controller(ResourceType.WATER_METER, WaterMeter)
class WaterMeterController(BaseController[WaterMeter]):
    """Controller for water meters."""

    _refresh_connection_states = frozenset({WebSocketState.CONNECTED, WebSocketState.RECONNECTED})
