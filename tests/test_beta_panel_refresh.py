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
        attrs = SimpleNamespace(loading=False, state=SensorState.UNKNOWN, device_type=SensorSubtype.FREEZE_SENSOR)
        devices = {"z": SimpleNamespace(attributes=attrs)}
        hub = SimpleNamespace(available=True, api=SimpleNamespace(managed_devices=devices, sensors=devices))
        assert available_fn(hub, "z")
        assert is_on_fn(hub, "z") is None
        attrs.loading = True
        assert not available_fn(hub, "z")
        attrs.loading = False
        attrs.device_type = SensorSubtype.CONTACT_SENSOR
        assert not available_fn(hub, "z")
