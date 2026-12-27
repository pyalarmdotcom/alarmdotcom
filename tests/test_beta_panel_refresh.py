"""Regression checks for post-command reads and unmonitored freeze zones."""

import asyncio
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock, patch

from _pyalarmdotcomajax.controllers.partitions import PartitionController, PartitionState
from _pyalarmdotcomajax.models.sensor import SensorState, SensorSubtype

from custom_components.alarmdotcom.binary_sensor import is_on_fn
from custom_components.alarmdotcom.entity import available_fn


class TestPanelReads(IsolatedAsyncioTestCase):
    def setUp(self):
        self.panel = SimpleNamespace(attributes=SimpleNamespace(state=PartitionState.DISARMED))
        self.controller = object.__new__(PartitionController)
        self.controller._command_checks = {}
        self.controller._state_rechecks = {}
        self.controller._recent_partition_events = {}
        self.controller.get = Mock(return_value=self.panel)
        self.controller._request_reconcile = Mock()

    async def test_bounded(self):
        with patch.object(asyncio, "sleep", new_callable=AsyncMock):
            await self.controller._check_command("p", PartitionState.ARMED_STAY)
        self.assertEqual(self.controller._request_reconcile.call_count, 5)
        self.assertEqual(self.panel.attributes.state, PartitionState.DISARMED)

    async def test_confirmed(self):
        with patch.object(asyncio, "sleep", new_callable=AsyncMock):
            await self.controller._check_command("p", PartitionState.DISARMED)
        self.controller._request_reconcile.assert_not_called()

    async def test_replacement_and_close(self):
        self.controller._schedule_command_checks("p", PartitionState.ARMED_STAY)
        first = self.controller._command_checks["p"]
        self.controller._schedule_command_checks("p", PartitionState.DISARMED)
        second = self.controller._command_checks["p"]
        self.controller.cancel_state_rechecks()
        await asyncio.gather(first, second, return_exceptions=True)
        self.assertTrue(first.cancelled() and second.cancelled())
        self.assertFalse(self.controller._command_checks)


class TestFreeze(TestCase):
    def test_unknown_is_not_normal(self):
        attrs = SimpleNamespace(loading=False, state=SensorState.UNKNOWN, device_type=SensorSubtype.FREEZE_SENSOR)
        devices = {"z": SimpleNamespace(attributes=attrs)}
        hub = SimpleNamespace(available=True, api=SimpleNamespace(managed_devices=devices, sensors=devices))
        self.assertTrue(available_fn(hub, "z"))
        self.assertIsNone(is_on_fn(hub, "z"))
        attrs.loading = True
        self.assertFalse(available_fn(hub, "z"))
        attrs.loading = False
        attrs.device_type = SensorSubtype.CONTACT_SENSOR
        self.assertFalse(available_fn(hub, "z"))
