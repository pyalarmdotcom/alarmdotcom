"""Regression checks for post-command reads and unmonitored freeze zones."""

import asyncio
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock, patch

from _pyalarmdotcomajax.controllers.partitions import PartitionController, PartitionState
from _pyalarmdotcomajax.models.base import BatteryLevel
from _pyalarmdotcomajax.models.jsonapi import Resource
from _pyalarmdotcomajax.models.sensor import Sensor, SensorState, SensorSubtype

from custom_components.alarmdotcom.binary_sensor import is_on_fn, sensor_extra_attrib_fn
from custom_components.alarmdotcom.entity import available_fn
from custom_components.alarmdotcom.sensor import (
    battery_classification_native_value_fn,
    battery_classification_supported_fn,
)


class TestPanelReads(IsolatedAsyncioTestCase):
    """Exercise the bounded partition checks."""

    def setUp(self):
        """Create a controller without network access."""
        self.panel = SimpleNamespace(attributes=SimpleNamespace(state=PartitionState.DISARMED))
        self.controller = object.__new__(PartitionController)
        self.controller._command_checks = {}
        self.controller._state_rechecks = {}
        self.controller._recent_partition_events = {}
        self.controller.get = Mock(return_value=self.panel)
        self.controller._request_reconcile = Mock()

    async def test_bounded(self):
        """Stop after five requests without changing state."""
        with patch.object(asyncio, "sleep", new_callable=AsyncMock):
            await self.controller._check_command("p", PartitionState.ARMED_STAY)
        assert self.controller._request_reconcile.call_count == 5
        calls = self.controller._request_reconcile.call_args_list
        assert calls[0].kwargs == {"delay_s": 0.5}
        assert all(not call.kwargs for call in calls[1:])
        assert self.panel.attributes.state == PartitionState.DISARMED

    async def test_confirmed(self):
        """Skip reads when the state already matches."""
        with patch.object(asyncio, "sleep", new_callable=AsyncMock):
            await self.controller._check_command("p", PartitionState.DISARMED)
        self.controller._request_reconcile.assert_not_called()

    async def test_replacement_and_close(self):
        """Cancel obsolete and outstanding checks."""
        self.controller._schedule_command_checks("p", PartitionState.ARMED_STAY)
        first = self.controller._command_checks["p"]
        self.controller._schedule_command_checks("p", PartitionState.DISARMED)
        second = self.controller._command_checks["p"]
        self.controller.cancel_state_rechecks()
        await asyncio.gather(first, second, return_exceptions=True)
        assert first.cancelled()
        assert second.cancelled()
        assert not self.controller._command_checks


class TestFreeze(TestCase):
    """Check freeze-zone availability."""

    def test_unknown_is_not_normal(self):
        """Preserve missing readings and respect loading."""
        attrs = SimpleNamespace(
            loading=False,
            state=SensorState.UNKNOWN,
            device_type=SensorSubtype.FREEZE_SENSOR,
            open_closed_status=0,
        )
        devices = {"z": SimpleNamespace(attributes=attrs)}
        hub = SimpleNamespace(available=True, api=SimpleNamespace(managed_devices=devices, sensors=devices))
        assert available_fn(hub, "z")
        assert is_on_fn(hub, "z") is None
        attrs.loading = True
        assert not available_fn(hub, "z")
        attrs.loading = False
        attrs.device_type = SensorSubtype.CONTACT_SENSOR
        assert not available_fn(hub, "z")

    def test_explicit_open_closed_status_when_state_unknown(self):
        """Use the APK rest/open codes only when freeze numeric state is unknown."""
        attrs = SimpleNamespace(
            loading=False,
            state=SensorState.UNKNOWN,
            device_type=SensorSubtype.FREEZE_SENSOR,
            open_closed_status=2,
        )
        devices = {"z": SimpleNamespace(attributes=attrs)}
        hub = SimpleNamespace(available=True, api=SimpleNamespace(managed_devices=devices, sensors=devices))
        assert is_on_fn(hub, "z") is False
        attrs.open_closed_status = 3
        assert is_on_fn(hub, "z") is True
        attrs.open_closed_status = 0
        assert is_on_fn(hub, "z") is None

    def test_reporter_payload_requires_explicit_ok_label(self):
        """Require explicit normal provider label and normal flags before clearing a zone."""
        payload = {
            "id": "z1",
            "type": "devices/sensor",
            "attributes": {
                "description": "Low Temp",
                "deviceType": 8,
                "state": 0,
                "openClosedStatus": 0,
                "displayStateText": "OK",
                "isMonitoringEnabled": False,
                "isMalfunctioning": False,
                "hasState": True,
                "batteryLevelNull": None,
                "batteryLevelClassification": None,
                "canBeSaved": False,
                "canConfirmStateChange": False,
                "canReceiveCommands": False,
                "hasPermissionToChangeState": False,
                "remoteCommandsEnabled": False,
            },
        }
        sensor = Sensor(api_resource=Resource.from_dict(payload))
        devices = {sensor.id: sensor}
        hub = SimpleNamespace(
            available=True,
            api=SimpleNamespace(managed_devices=devices, sensors=devices, water_sensors={}),
        )
        assert sensor.attributes.device_type is SensorSubtype.FREEZE_SENSOR
        assert sensor.attributes.state is SensorState.UNKNOWN
        assert sensor.attributes.display_state_text == "OK"
        assert available_fn(hub, sensor.id)
        assert is_on_fn(hub, sensor.id) is False
        assert sensor_extra_attrib_fn(sensor)["display_state_text"] == "OK"
        sensor.attributes.display_state_text = "Status Unknown"
        assert is_on_fn(hub, sensor.id) is None
        sensor.attributes.display_state_text = "OK"
        sensor.attributes.is_malfunctioning = True
        assert is_on_fn(hub, sensor.id) is None
        sensor.attributes.is_malfunctioning = False
        sensor.attributes.is_monitoring_enabled = True
        assert is_on_fn(hub, sensor.id) is None
        sensor.attributes.is_monitoring_enabled = False
        assert not battery_classification_supported_fn(hub, sensor.id)
        assert battery_classification_native_value_fn(hub, sensor.id) is None
        sensor.attributes.battery_level_classification = BatteryLevel.LOW
        assert battery_classification_supported_fn(hub, sensor.id)
        assert battery_classification_native_value_fn(hub, sensor.id) == "Low"

