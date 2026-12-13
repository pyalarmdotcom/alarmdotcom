"""Regression coverage for shared camera discovery and explicit sensor states."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from _pyalarmdotcomajax.models.sensor import SensorState, SensorSubtype
from homeassistant.components.binary_sensor import BinarySensorDeviceClass

from custom_components.alarmdotcom.binary_sensor import device_class_fn, is_on_fn
from custom_components.alarmdotcom.camera_api import AlarmCameraSession, CameraInventoryNotProvided


async def test_concurrent_camera_discovery_shares_success():
    """Camera, detection and event setup reuse one inventory."""
    session = AlarmCameraSession("synthetic", session=MagicMock())
    session._fetch_camera_list = AsyncMock(return_value=[{"id": "cam", "description": "Porch"}])
    first, second, third = await asyncio.gather(*(session.get_camera_list() for _ in range(3)))
    assert first == second == third
    session._fetch_camera_list.assert_awaited_once()
    first[0]["id"] = "changed"
    assert second[0]["id"] == "cam"


async def test_camera_discovery_retries_failed_inventory():
    """An unsuccessful discovery must not be cached as an empty inventory."""
    session = AlarmCameraSession("synthetic", session=MagicMock())
    session._fetch_camera_list = AsyncMock(side_effect=[ValueError("bad inventory"), []])
    with pytest.raises(ValueError, match="bad inventory"):
        await session.get_camera_list()
    assert await session.get_camera_list() == []
    assert await session.get_camera_list() == []
    assert session._fetch_camera_list.await_count == 2


@pytest.mark.parametrize(
    ("state", "expected"),
    [(SensorState.UNKNOWN, None), (SensorState.OPENED_CLOSED, None),
     (SensorState.OPEN, True), (SensorState.CLOSED, False),
     (SensorState.ACTIVE, True), (SensorState.IDLE, False),
     (SensorState.WET, True), (SensorState.DRY, False),
     (SensorState.ISSUE, True), (SensorState.OK, False),
     (SensorState.LOW, True), (SensorState.FULL, False)],
)
def test_sensor_states_are_explicit(state, expected):
    """Ambiguous states must not report a closed contact."""
    hub = SimpleNamespace(api=SimpleNamespace(sensors={"zone": SimpleNamespace(
        attributes=SimpleNamespace(state=state, device_type=SensorSubtype.CONTACT_SENSOR),
    )}, water_sensors={}))
    assert is_on_fn(hub, "zone") is expected


@pytest.mark.parametrize("subtype", [SensorSubtype.GLASS_BREAK_DETECTOR, SensorSubtype.PANEL_GLASS_BREAK_DETECTOR])
def test_glass_break_device_class_is_compatible(subtype):
    """Both glass-break types use the available device class."""
    hub = SimpleNamespace(api=SimpleNamespace(sensors={"zone": SimpleNamespace(
        attributes=SimpleNamespace(device_type=subtype),
    )}, water_sensors={}))
    assert device_class_fn(hub, "zone") == getattr(
        BinarySensorDeviceClass, "GLASS_BREAK", BinarySensorDeviceClass.VIBRATION,
    )


@pytest.mark.parametrize("body", [{}, {"meta": {}}])
async def test_optional_inventory_is_shared_but_never_authorizes_cleanup(body):
    """Only explicit inventory data can confirm that cameras were removed."""
    session = AlarmCameraSession("synthetic", session=MagicMock())
    response = MagicMock(status=200)
    response.json = AsyncMock(side_effect=[body, {"data": []}])
    session.get = AsyncMock(return_value=response)
    results = await asyncio.gather(*(session.get_camera_list() for _ in range(3)), return_exceptions=True)
    assert all(isinstance(result, CameraInventoryNotProvided) for result in results)
    session.get.assert_awaited_once()
    assert not session.camera_inventory_complete
    session._camera_list_failed_at -= 31
    assert await session.get_camera_list() == []
    assert session.camera_inventory_complete


@pytest.mark.parametrize(("status", "body"), [(503, {}), (200, {"errors": [{}]}), (200, {"data": None})])
async def test_camera_inventory_errors_are_retryable(status, body):
    """Never cache failures as evidence that video is unavailable."""
    session = AlarmCameraSession("synthetic", session=MagicMock())
    response = MagicMock(status=status)
    response.json = AsyncMock(return_value=body)
    session.get = AsyncMock(return_value=response)
    with pytest.raises((ValueError, TypeError)):
        await session.get_camera_list()
    assert session._camera_list_cache is None
