"""Regression coverage for the full refresh diagnostic."""

from unittest.mock import MagicMock

from custom_components.alarmdotcom.sensor import AdcRefreshErrorSensor


async def test_refresh_errors_wait_for_first_result_and_recover() -> None:
    """A pending first refresh must not look like a successful one."""
    hub = MagicMock()
    hub.api.active_system.id = "test-system"
    hub.api.has_completed_refresh = False
    sensor = AdcRefreshErrorSensor(hub)
    await sensor.async_update()
    assert sensor.native_value is None

    hub.api.has_completed_refresh = True
    for errors in (2, 0):
        hub.api.last_refresh_errors = errors
        await sensor.async_update()
        assert sensor.native_value == errors
    hub.api.refresh_all_resources.assert_not_called()
