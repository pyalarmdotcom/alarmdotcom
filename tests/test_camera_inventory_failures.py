"""Share invalid inventory failures without treating unknown JSON as empty."""
import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from custom_components.alarmdotcom import binary_sensor, camera, event, pyadc
from custom_components.alarmdotcom.camera_api import (
    AlarmCameraSession,
    CameraInventoryNotProvided,
    CameraInventoryResponseError,
)
from custom_components.alarmdotcom.const import DOMAIN
from custom_components.alarmdotcom.diagnostics import _camera_diagnostics


def _response(body):
    response = MagicMock(status=200)
    response.json = AsyncMock(return_value=body)
    return response


async def test_three_consumers_share_invalid_response_and_one_warning(caplog):
    """The startup platform race must cause one request, not three."""
    session = AlarmCameraSession("synthetic", session=MagicMock())
    response = _response({"message": "PRIVATE-SENTINEL"})
    session.get = AsyncMock(return_value=response)
    with caplog.at_level(logging.WARNING):
        results = await asyncio.gather(*(session.get_camera_list() for _ in range(3)), return_exceptions=True)
    assert all(isinstance(result, CameraInventoryResponseError) for result in results)
    assert len({id(result) for result in results}) == 3
    session.get.assert_awaited_once()
    response.release.assert_called_once()
    assert session._camera_list_cache is None
    warnings = [record for record in caplog.records if record.levelno >= logging.WARNING]
    assert len(warnings) == 1
    assert "missing_data" in warnings[0].message


async def test_failure_expires_and_does_not_replace_last_successful_inventory():
    """An unknown response must not erase known cameras or suppress later recovery."""
    clock = [0.0]
    session = AlarmCameraSession("synthetic", session=MagicMock())
    session.get = AsyncMock(side_effect=[_response({"data": [{"id": "cam", "attributes": {}}]}), _response({}), _response({"data": []})])
    with patch("custom_components.alarmdotcom.camera_api.monotonic", side_effect=lambda: clock[0]):
        assert await session.get_camera_list() == [{"id": "cam"}]
        clock[0] = 31
        with pytest.raises(CameraInventoryResponseError):
            await session.get_camera_list()
        assert session._camera_list_cache == [{"id": "cam"}]
        clock[0] = 60
        with pytest.raises(CameraInventoryResponseError):
            await session.get_camera_list()
        assert session.get.await_count == 2
        clock[0] = 61
        assert await session.get_camera_list() == []
        assert session._camera_list_failure is None
        assert session.get.await_count == 3


async def test_valid_empty_inventory_is_shared_and_diagnostics_are_ok(caplog):
    """A real JSON:API empty list stays a successful zero-camera result."""
    session = AlarmCameraSession("synthetic", session=MagicMock())
    session.get = AsyncMock(return_value=_response({"data": []}))
    assert await asyncio.gather(*(session.get_camera_list() for _ in range(3))) == [[], [], []]
    assert await _camera_diagnostics(session) == {"status": "ok", "cameras": []}
    session.get.assert_awaited_once()
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


@pytest.mark.parametrize("body", [
    {"message": "PRIVATE-SENTINEL"}, {"data": None}, {"data": "PRIVATE-SENTINEL"},
    {"data": [], "errors": [{"detail": "PRIVATE-SENTINEL"}]},
    {"data": [], "error": {"detail": "PRIVATE-SENTINEL"}}, {"data": [], "success": False},
    {"errors": [{"detail": "PRIVATE-SENTINEL"}]},
    {"data": [{"id": "PRIVATE-SENTINEL"}]}, [], "PRIVATE-SENTINEL",
])
async def test_unknown_shapes_remain_failures_without_response_values(body, caplog):
    """Diagnostics expose structural facts, never arbitrary keys or values."""
    session = AlarmCameraSession("synthetic", session=MagicMock())
    response = _response(body)
    session.get = AsyncMock(return_value=response)
    result = await _camera_diagnostics(session)
    assert result["status"] == "fetch_failed"
    assert result["error"] == "CameraInventoryResponseError"
    assert result["response_shape"]["http_status"] == 200
    assert result["response_shape"]["json_type"] == type(body).__name__
    assert "PRIVATE-SENTINEL" not in json.dumps(result)
    assert "PRIVATE-SENTINEL" not in caplog.text
    assert session._camera_list_cache is None
    response.release.assert_called_once()


async def test_generic_failure_and_authentication_keep_existing_retry_behavior():
    """Only recognized inventory-structure failures are briefly memoized."""
    session = AlarmCameraSession("synthetic", session=MagicMock())
    session._fetch_camera_list = AsyncMock(side_effect=[TimeoutError("synthetic-outage"), []])
    with pytest.raises(TimeoutError):
        await session.get_camera_list()
    assert await session.get_camera_list() == []
    assert session._fetch_camera_list.await_count == 2


@pytest.mark.parametrize("body", [{"message": "PRIVATE-SENTINEL"}, {"data": [], "error": {}}])
async def test_real_platform_startup_shares_warning_and_preserves_detections(hass, caplog, body):
    """Run all three setup consumers against one invalid inventory response."""
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    detection = registry.async_get_or_create("binary_sensor", DOMAIN, "synthetic_person_detected", config_entry=entry)
    session = AlarmCameraSession("synthetic", session=MagicMock())
    session.get = AsyncMock(return_value=_response(body))
    hub = SimpleNamespace(api=SimpleNamespace(
        managed_devices={}, cameras=[], lights={}, events=pyadc.EventBroker(),
        auth_controller=SimpleNamespace(has_trouble_conditions_service=False),
    ))
    entry.runtime_data = SimpleNamespace(hub=hub, camera_session=session)
    entities = []
    with caplog.at_level(logging.WARNING):
        await asyncio.gather(*(platform.async_setup_entry(hass, entry, entities.extend) for platform in (binary_sensor, camera, event)))
    session.get.assert_awaited_once()
    assert registry.async_get(detection.entity_id) is not None
    warnings = [record for record in caplog.records if record.levelno >= logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].name == "custom_components.alarmdotcom.camera_api"


@pytest.mark.parametrize("status", [401, 403])
async def test_authentication_retry_is_not_memoized_as_invalid_inventory(status):
    """Authentication failures still get their existing one bounded recovery."""
    session = AlarmCameraSession("synthetic", session=MagicMock())
    rejection = aiohttp.ClientResponseError(MagicMock(), (), status=status)
    session._fetch_camera_list = AsyncMock(side_effect=[rejection, []])
    session.ensure_login = AsyncMock()
    assert await session.get_camera_list() == []
    assert await session.get_camera_list() == []
    session.ensure_login.assert_awaited_once_with(0)
    assert session._fetch_camera_list.await_count == 2
    assert session._camera_list_failure is None


async def test_cancelled_discovery_releases_lock_without_caching_failure():
    """An unload must not leave a cached error or locked discovery state."""
    session = AlarmCameraSession("synthetic", session=MagicMock())
    session._fetch_camera_list = AsyncMock(side_effect=[asyncio.CancelledError(), []])
    with pytest.raises(asyncio.CancelledError):
        await session.get_camera_list()
    assert not session._camera_list_lock.locked()
    assert session._camera_list_failure is None
    assert await session.get_camera_list() == []


@pytest.mark.parametrize("body", [{}, {"meta": {}}, {"links": {}}, {"jsonapi": {"version": "1.0"}}, {"meta": {"synthetic": "PRIVATE-SENTINEL"}, "links": {}}])
async def test_successful_omission_is_not_provided_not_empty_or_failed(body, caplog):
    """An omitted optional representation must not claim zero cameras."""
    session = AlarmCameraSession("synthetic", session=MagicMock())
    session.get = AsyncMock(return_value=_response(body))
    results = await asyncio.gather(*(session.get_camera_list() for _ in range(3)), return_exceptions=True)
    assert all(isinstance(result, CameraInventoryNotProvided) for result in results)
    result = await _camera_diagnostics(session)
    assert result["status"] == "not_provided"
    assert "error" not in result
    assert "cameras" not in result
    assert "PRIVATE-SENTINEL" not in json.dumps(result)
    assert session._camera_list_cache is None
    session.get.assert_awaited_once()
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


async def test_omission_during_real_startup_is_quiet_and_preserves_entities(hass, caplog):
    """All platforms skip omitted optional video without deleting old sensors."""
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    detection = registry.async_get_or_create("binary_sensor", DOMAIN, "synthetic_person_detected", config_entry=entry)
    session = AlarmCameraSession("synthetic", session=MagicMock())
    session.get = AsyncMock(return_value=_response({}))
    hub = SimpleNamespace(api=SimpleNamespace(managed_devices={}, cameras=[], lights={}, events=pyadc.EventBroker(), auth_controller=SimpleNamespace(has_trouble_conditions_service=False)))
    entry.runtime_data = SimpleNamespace(hub=hub, camera_session=session)
    entities = []
    await asyncio.gather(*(platform.async_setup_entry(hass, entry, entities.extend) for platform in (binary_sensor, camera, event)))
    session.get.assert_awaited_once()
    assert registry.async_get(detection.entity_id) is not None
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


async def test_authoritative_empty_inventory_still_cleans_up_removed_detections(hass):
    """A real data:[] response remains distinct from an omitted collection."""
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    detection = registry.async_get_or_create("binary_sensor", DOMAIN, "synthetic_person_detected", config_entry=entry)
    session = AlarmCameraSession("synthetic", session=MagicMock())
    session.get = AsyncMock(return_value=_response({"data": []}))
    hub = SimpleNamespace(api=SimpleNamespace(managed_devices={}, cameras=[], lights={}, events=pyadc.EventBroker(), auth_controller=SimpleNamespace(has_trouble_conditions_service=False)))
    entry.runtime_data = SimpleNamespace(hub=hub, camera_session=session)
    await binary_sensor.async_setup_entry(hass, entry, [].extend)
    assert registry.async_get(detection.entity_id) is None


async def test_omission_recovers_to_camera_inventory_after_short_cache_expires():
    """Optional absence must not permanently disable later camera discovery."""
    clock = [0.0]
    session = AlarmCameraSession("synthetic", session=MagicMock())
    session.get = AsyncMock(side_effect=[_response({}), _response({"data": [{"id": "synthetic", "attributes": {}}]})])
    with patch("custom_components.alarmdotcom.camera_api.monotonic", side_effect=lambda: clock[0]):
        with pytest.raises(CameraInventoryNotProvided):
            await session.get_camera_list()
        clock[0] = 31
        assert await session.get_camera_list() == [{"id": "synthetic"}]
        assert session._camera_list_failure is None


@pytest.mark.parametrize("body", [{"meta": None}, {"links": "PRIVATE-SENTINEL"}, {"jsonapi": []}, {"error": "PRIVATE-SENTINEL"}, {"success": False}, {"status": "PRIVATE-SENTINEL"}])
async def test_invalid_or_error_envelopes_are_not_quiet_optional_omissions(body, caplog):
    """Do not hide malformed metadata or application error documents."""
    session = AlarmCameraSession("synthetic", session=MagicMock())
    session.get = AsyncMock(return_value=_response(body))
    result = await _camera_diagnostics(session)
    assert result["status"] == "fetch_failed"
    assert "PRIVATE-SENTINEL" not in json.dumps(result)
    assert len([record for record in caplog.records if record.levelno >= logging.WARNING]) == 1


async def test_no_content_response_is_not_provided_without_json_decode(caplog):
    """HTTP No Content supplies no representation, rather than invalid JSON."""
    session = AlarmCameraSession("synthetic", session=MagicMock())
    response = MagicMock(status=204, json=AsyncMock(side_effect=AssertionError("Must not decode")))
    session.get = AsyncMock(return_value=response)
    result = await _camera_diagnostics(session)
    assert result["status"] == "not_provided"
    assert result["response_shape"]["http_status"] == 204
    response.json.assert_not_awaited()
    response.release.assert_called_once()
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


@pytest.mark.parametrize("body", [
    {"data": [], "errors": {}},
    {"data": [], "success": 0}, {"data": [], "success": "false"},
    {"data": [{"id": True, "attributes": {}}]},
    {"data": [{"id": {"synthetic": "PRIVATE-SENTINEL"}, "attributes": {}}]},
    {"data": [{"id": ["PRIVATE-SENTINEL"], "attributes": {}}]},
])
async def test_ambiguous_error_envelopes_and_invalid_ids_are_not_authoritative(body):
    """Malformed successes must never become discovery-complete inventories."""
    session = AlarmCameraSession("synthetic", session=MagicMock())
    session.get = AsyncMock(return_value=_response(body))
    with pytest.raises(CameraInventoryResponseError):
        await session.get_camera_list()
    assert session._camera_list_cache is None


@pytest.mark.parametrize("camera_id", ["synthetic", 123])
async def test_scalar_resource_ids_still_discover_normally(camera_id):
    """Keep supported string and integer resource IDs working."""
    session = AlarmCameraSession("synthetic", session=MagicMock())
    session.get = AsyncMock(return_value=_response({"data": [{"id": camera_id, "attributes": {"id": "incorrect-attribute"}}]}))
    assert await session.get_camera_list() == [{"id": str(camera_id)}]


@pytest.mark.parametrize("extra", [{"errors": []}, {"errors": None}, {"success": True}, {"error": False}, {"error": None}])
async def test_non_error_markers_do_not_break_valid_empty_inventories(extra):
    """No actual errors and explicit success retain existing compatibility."""
    session = AlarmCameraSession("synthetic", session=MagicMock())
    session.get = AsyncMock(return_value=_response({"data": [], **extra}))
    assert await session.get_camera_list() == []


@pytest.mark.parametrize("body", [{"errors": []}, {"errors": None}, {"success": True}, {"error": False}, {"error": None}, {"meta": {}, "errors": [], "success": True}])
async def test_explicit_non_error_omissions_remain_non_authoritative(body, caplog):
    """No-error status markers do not turn an omission into a discovery failure."""
    session = AlarmCameraSession("synthetic", session=MagicMock())
    session.get = AsyncMock(return_value=_response(body))
    result = await _camera_diagnostics(session)
    assert result["status"] == "not_provided"
    assert "cameras" not in result
    assert session._camera_list_cache is None
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


@pytest.mark.parametrize("body", [{"error": {}}, {"errors": {}}])
async def test_ambiguous_empty_error_object_without_data_is_not_a_quiet_omission(body):
    """An error object is not the same explicit no-error marker as false/null."""
    session = AlarmCameraSession("synthetic", session=MagicMock())
    session.get = AsyncMock(return_value=_response(body))
    result = await _camera_diagnostics(session)
    assert result["status"] == "fetch_failed"


@pytest.mark.parametrize("error", [{}, [], 0, ""])
async def test_falsy_malformed_error_markers_do_not_authorize_empty_cleanup(error):
    """Only explicit null/false are harmless singular error markers."""
    session = AlarmCameraSession("synthetic", session=MagicMock())
    session.get = AsyncMock(return_value=_response({"data": [], "error": error}))
    with pytest.raises(CameraInventoryResponseError):
        await session.get_camera_list()
    assert session._camera_list_cache is None


async def test_generic_inventory_error_diagnostics_hide_details_and_allow_retry(caplog):
    """Transport errors may embed signed URLs; expose only their category."""
    session = AlarmCameraSession("synthetic", session=MagicMock())
    session.get = AsyncMock(side_effect=[TimeoutError("PRIVATE-SENTINEL"), _response({"data": []})])
    with caplog.at_level(logging.DEBUG):
        result = await _camera_diagnostics(session)
    assert result == {"status": "fetch_failed", "error": "TimeoutError"}
    assert "PRIVATE-SENTINEL" not in caplog.text
    assert await _camera_diagnostics(session) == {"status": "ok", "cameras": []}
    assert session.get.await_count == 2


@pytest.mark.parametrize("included", [[], [{"type": "synthetic", "id": "PRIVATE-SENTINEL"}]])
async def test_no_video_provider_included_meta_envelope(included, caplog):
    """The reported #587 shape is optional rather than an empty inventory."""
    session = AlarmCameraSession("synthetic", session=MagicMock())
    session.get = AsyncMock(return_value=_response({"included": included, "meta": {}}))
    results = await asyncio.gather(*(session.get_camera_list() for _ in range(3)), return_exceptions=True)
    assert all(isinstance(result, CameraInventoryNotProvided) for result in results)
    diagnostics = await _camera_diagnostics(session)
    assert diagnostics["status"] == "not_provided"
    assert "PRIVATE-SENTINEL" not in json.dumps(diagnostics)
    assert session.camera_inventory_complete is False
    assert session._camera_list_cache is None
    session.get.assert_awaited_once()
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


@pytest.mark.parametrize("included", [None, {}, "invalid", [None]])
async def test_malformed_included_envelopes_are_not_quiet_omissions(included):
    """Do not suppress warnings for malformed included collections."""
    session = AlarmCameraSession("synthetic", session=MagicMock())
    session.get = AsyncMock(return_value=_response({"included": included, "meta": {}}))
    result = await _camera_diagnostics(session)
    assert result["status"] == "fetch_failed"
    assert session.camera_inventory_complete is False
