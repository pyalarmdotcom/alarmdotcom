"""Legacy MJPEG routing, credential isolation and request lifecycle regressions."""

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from aiohttp import web
from homeassistant.setup import async_setup_component
from yarl import URL

from custom_components.alarmdotcom.camera import AlarmDotComCamera
from custom_components.alarmdotcom.camera_api import AlarmCameraSession, validated_mjpeg_url

PROXY = "https://legacyvideostream-na01.devicetask.com/ProxyLiveVideoMobile.ashx?signature=synthetic%2Fsecret"
CONTENT_TYPE = 'multipart/x-mixed-replace; boundary="frame"'


def make_camera():
    """Make camera."""
    session = MagicMock(session_generation=4, owns_session=True)
    session.get_stream_info = AsyncMock(return_value={"streamType": "mjpeg"})
    session.get_mjpeg_url = AsyncMock(return_value=URL(PROXY, encoded=True))
    session.ensure_login = AsyncMock()
    camera = AlarmDotComCamera(session, {"id": "cam-1"}, "entry", timedelta(minutes=30))
    camera.async_write_ha_state = MagicMock()
    camera._mjpeg_available = True
    return camera


def relay_context(chunks=None, status=200, content_type=CONTENT_TYPE):
    """Mock only HTTP I/O; use the real entity and session lifecycle."""
    upstream = MagicMock(status=status, content_type=content_type.split(";")[0], headers={"Content-Type": content_type})

    async def content(_size):
        for chunk in chunks or [b"--frame\r\n", b"jpeg bytes"]:
            yield chunk

    upstream.content.iter_chunked = content
    download = MagicMock()
    download.__aenter__ = AsyncMock(return_value=upstream)
    download.__aexit__ = AsyncMock(return_value=False)
    client = MagicMock()
    client.get.return_value = download
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=client)
    context.__aexit__ = AsyncMock(return_value=False)
    relay = MagicMock()
    relay.prepare = AsyncMock()
    relay.write = AsyncMock()
    return upstream, download, client, context, relay


@pytest.mark.parametrize("url", [
    None, 123, "", "http://legacyvideostream-na01.devicetask.com/ProxyLiveVideoMobile.ashx",
    "https://evil.test/ProxyLiveVideoMobile.ashx",
    "https://legacyvideostream-na01.devicetask.com.evil.test/ProxyLiveVideoMobile.ashx",
    "https://user:secret@legacyvideostream-na01.devicetask.com/ProxyLiveVideoMobile.ashx",
    "https://legacyvideostream-na01.devicetask.com:444/ProxyLiveVideoMobile.ashx",
    "https://legacyvideostream-na01.devicetask.com/other",
    PROXY + "#fragment", "https://[invalid", PROXY + "\n",
])
def test_unverified_proxy_urls_are_rejected(url):
    """Unverified proxy urls are rejected."""
    assert validated_mjpeg_url(url) is None


def test_signed_proxy_encoding_is_preserved():
    """Signed proxy encoding is preserved."""
    assert str(validated_mjpeg_url(PROXY)) == PROXY


@pytest.mark.parametrize("mjpeg", [True, False, 1, "true", None])
async def test_api_marker_never_exposes_signed_url(mjpeg):
    """Api marker never exposes signed url."""
    session = AlarmCameraSession("synthetic", session=MagicMock())
    response = MagicMock()
    response.json = AsyncMock(return_value={"data": {"attributes": {"isMjpeg": mjpeg, "proxyUrl": PROXY}}})
    session.get = AsyncMock(return_value=response)
    assert await session.get_stream_info("cam-1") == ({"streamType": "mjpeg"} if mjpeg is True else None)
    assert await session.get_mjpeg_url("cam-1") == (URL(PROXY, encoded=True) if mjpeg is True else None)
    assert response.release.call_count == 2


@pytest.mark.parametrize("document", [None, [], {}, {"data": []}, {"data": {"attributes": []}},
    {"data": {"attributes": {"isMjpeg": True, "proxyUrl": "https://evil.test"}}}])
async def test_malformed_metadata_has_no_proxy(document):
    """Malformed metadata has no proxy."""
    session = AlarmCameraSession("synthetic", session=MagicMock())
    response = MagicMock()
    response.json = AsyncMock(return_value=document)
    session.get = AsyncMock(return_value=response)
    assert await session.get_mjpeg_url("cam-1") is None
    response.release.assert_called_once()


async def test_metadata_decode_failure_releases_response():
    """Metadata decode failure releases response."""
    session = AlarmCameraSession("synthetic", session=MagicMock())
    response = MagicMock()
    response.json = AsyncMock(side_effect=ValueError("synthetic"))
    session.get = AsyncMock(return_value=response)
    with pytest.raises(ValueError, match="synthetic"):
        await session.get_mjpeg_url("cam-1")
    response.release.assert_called_once()


async def test_mjpeg_availability_stays_out_of_webrtc_and_state():
    """Mjpeg availability stays out of webrtc and state."""
    camera = make_camera()
    assert await camera.async_get_webrtc_config() is None
    assert camera.is_on
    assert camera.extra_state_attributes == {}
    assert camera._empty_streams == 0
    camera._session.get_stream_info.return_value = {"streamType": "janus", "janusToken": "synthetic"}
    await camera._fetch_stream_info()
    assert not camera._mjpeg_available
    assert camera._webrtc_config["streamType"] == "janus"
    camera._session.get_stream_info.return_value = None
    await camera._fetch_stream_info()
    assert not camera.is_on


async def test_relay_preserves_multipart_and_uses_isolated_client():
    """Relay preserves multipart and uses isolated client."""
    camera = make_camera()
    _upstream, download, client, context, relay = relay_context()
    with patch("custom_components.alarmdotcom.camera.aiohttp.ClientSession", return_value=context) as constructor, patch("custom_components.alarmdotcom.camera.web.StreamResponse", return_value=relay) as response:
        assert await camera.handle_async_mjpeg_stream(MagicMock()) is relay
    options = constructor.call_args.kwargs
    assert isinstance(options["cookie_jar"], aiohttp.DummyCookieJar)
    assert options["trust_env"] is False
    assert options["timeout"].total is None
    assert options["timeout"].connect == 15
    assert options["timeout"].sock_read == 30
    assert set(options) == {"cookie_jar", "trust_env", "timeout"}
    assert client.get.call_args.args == (URL(PROXY, encoded=True),)
    assert client.get.call_args.kwargs == {"allow_redirects": False}
    assert response.call_args.kwargs["headers"] == {"Content-Type": CONTENT_TYPE, "Cache-Control": "no-store"}
    assert [call.args[0] for call in relay.write.await_args_list] == [b"--frame\r\n", b"jpeg bytes"]
    download.__aexit__.assert_awaited_once()
    context.__aexit__.assert_awaited_once()
    assert not camera._mjpeg_tasks


@pytest.mark.parametrize(("status", "content_type"), [
    (302, CONTENT_TYPE), (403, CONTENT_TYPE), (200, "text/html"),
    (200, "multipart/x-mixed-replace"), (200, "multipart/x-mixed-replace; boundary=" + "x" * 71),
])
async def test_upstream_errors_do_not_prepare_success_response(status, content_type):
    """Upstream errors do not prepare success response."""
    camera = make_camera()
    _, download, _, context, _ = relay_context(status=status, content_type=content_type)
    with patch("custom_components.alarmdotcom.camera.aiohttp.ClientSession", return_value=context):
        result = await camera.handle_async_mjpeg_stream(MagicMock())
    assert result.status == 502
    download.__aexit__.assert_awaited_once()


@pytest.mark.parametrize("shared", [False, True])
@pytest.mark.parametrize("status", [401, 403])
async def test_metadata_auth_recovery_uses_shared_owner_once(shared, status):
    """Metadata auth recovery uses shared owner once."""
    camera = make_camera()
    original = camera._session
    original.owns_session = not shared
    error = aiohttp.ClientResponseError(MagicMock(), (), status=status)
    replacement = make_camera()._session
    original.repair_shared_session = AsyncMock(return_value=replacement)
    original.get_mjpeg_url.side_effect = [error, URL(PROXY)]
    _, _, _, context, relay = relay_context()
    with patch("custom_components.alarmdotcom.camera.aiohttp.ClientSession", return_value=context), patch("custom_components.alarmdotcom.camera.web.StreamResponse", return_value=relay):
        assert await camera.handle_async_mjpeg_stream(MagicMock()) is relay
    if shared:
        original.repair_shared_session.assert_awaited_once_with(4)
        original.ensure_login.assert_not_awaited()
        replacement.get_mjpeg_url.assert_awaited_once_with("cam-1")
    else:
        original.ensure_login.assert_awaited_once_with(4)
        assert original.get_mjpeg_url.await_count == 2


async def test_repeated_metadata_rejection_is_bounded_and_private(caplog):
    """Repeated metadata rejection is bounded and private."""
    camera = make_camera()
    camera._session.get_mjpeg_url.side_effect = aiohttp.ClientResponseError(MagicMock(real_url=PROXY), (), status=403, message=PROXY)
    with caplog.at_level("DEBUG"), patch("custom_components.alarmdotcom.camera.aiohttp.ClientSession") as constructor:
        assert (await camera.handle_async_mjpeg_stream(MagicMock())).status == 502
    assert camera._session.get_mjpeg_url.await_count == 2
    camera._session.ensure_login.assert_awaited_once_with(4)
    constructor.assert_not_called()
    assert "synthetic%2Fsecret" not in caplog.text


@pytest.mark.parametrize("failure", [asyncio.TimeoutError, ConnectionResetError])
async def test_failure_after_prepare_closes_existing_response(failure):
    """Failure after prepare closes existing response."""
    camera = make_camera()
    _, download, _, context, relay = relay_context()
    relay.write.side_effect = failure(PROXY)
    with patch("custom_components.alarmdotcom.camera.aiohttp.ClientSession", return_value=context), patch("custom_components.alarmdotcom.camera.web.StreamResponse", return_value=relay):
        assert await camera.handle_async_mjpeg_stream(MagicMock()) is relay
    relay.force_close.assert_called_once()
    download.__aexit__.assert_awaited_once()


@pytest.mark.parametrize("stop", ["turn_off", "unload", "cancel"])
async def test_stop_closes_active_viewers(hass, stop):
    """Stop closes active viewers."""
    camera = make_camera()
    camera.hass = hass
    camera.entity_id = "camera.synthetic"
    ready = asyncio.Event()
    _, download, _, context, relay = relay_context()

    async def blocked_write(_chunk):
        ready.set()
        await asyncio.Event().wait()

    relay.write.side_effect = blocked_write
    with patch("custom_components.alarmdotcom.camera.aiohttp.ClientSession", return_value=context), patch("custom_components.alarmdotcom.camera.web.StreamResponse", return_value=relay):
        task = asyncio.create_task(camera.handle_async_mjpeg_stream(MagicMock()))
        await ready.wait()
        if stop == "turn_off":
            await camera.async_turn_off()
        elif stop == "unload":
            await camera.async_will_remove_from_hass()
            await camera._async_refresh_tokens()
            camera._session.get_stream_info.assert_not_awaited()
            assert not camera.is_on
        else:
            task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not camera._mjpeg_tasks
    download.__aexit__.assert_awaited_once()
    context.__aexit__.assert_awaited_once()


async def test_turn_off_prevents_late_metadata_and_background_restart():
    """Turn off prevents late metadata and background restart."""
    camera = make_camera()
    started = asyncio.Event()
    finish = asyncio.Event()

    async def metadata(*args, **kwargs):
        started.set()
        await finish.wait()
        return {"streamType": "mjpeg"}

    camera._session.get_stream_info.side_effect = metadata
    task = asyncio.create_task(camera._fetch_stream_info())
    await started.wait()
    await camera.async_turn_off()
    finish.set()
    await task
    assert not camera.is_on
    await camera._async_refresh_tokens()
    assert await camera.async_get_webrtc_config() is None
    assert camera._session.get_stream_info.await_count == 1
    camera._session.get_stream_info.side_effect = None
    await camera.async_turn_on()
    assert camera.is_on


async def test_non_mjpeg_uses_native_snapshot_fallback():
    """Non mjpeg uses native snapshot fallback."""
    camera = make_camera()
    camera._mjpeg_available = False
    with patch("homeassistant.components.camera.Camera.handle_async_mjpeg_stream", new_callable=AsyncMock, return_value="fallback") as fallback:
        assert await camera.handle_async_mjpeg_stream(MagicMock()) == "fallback"
    fallback.assert_awaited_once()
    camera._session.get_mjpeg_url.assert_not_awaited()


@pytest.mark.enable_socket
async def test_real_loopback_relay_preserves_frames_and_drops_credentials():
    """Exercise actual aiohttp streaming against local synthetic servers only."""
    camera = make_camera()
    observed = []
    payload = b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: 4\r\n\r\njpeg\r\n--frame--\r\n"

    async def source(request):
        observed.append((request.method, dict(request.headers)))
        response = web.StreamResponse(headers={"Content-Type": CONTENT_TYPE})
        await response.prepare(request)
        await response.write(payload[:17])
        await response.write(payload[17:])
        return response

    source_app = web.Application()
    source_app.router.add_get("/synthetic-proxy", source)
    source_runner = web.AppRunner(source_app)
    await source_runner.setup()
    relay_app = web.Application()
    relay_app.router.add_get("/camera_proxy_stream/camera.synthetic", camera.handle_async_mjpeg_stream)
    relay_runner = web.AppRunner(relay_app)
    await relay_runner.setup()
    try:
        await web.TCPSite(source_runner, "127.0.0.1", 0).start()
        # The API validator is tested separately. Substitute a loopback source
        # after that boundary so no vendor or other live endpoint is contacted.
        camera._session.get_mjpeg_url.return_value = URL(f"http://127.0.0.1:{source_runner.addresses[0][1]}/synthetic-proxy")
        await web.TCPSite(relay_runner, "127.0.0.1", 0).start()
        async with aiohttp.ClientSession() as client:
            for _ in range(2):
                async with client.get(f"http://127.0.0.1:{relay_runner.addresses[0][1]}/camera_proxy_stream/camera.synthetic", headers={"Cookie": "ha-secret=synthetic", "Authorization": "Bearer synthetic"}) as response:
                    assert response.status == 200
                    assert response.headers["Content-Type"] == CONTENT_TYPE
                    assert response.headers["Cache-Control"] == "no-store"
                    assert await response.read() == payload
        assert camera._session.get_mjpeg_url.await_count == 2
        assert len(observed) == 2
        for method, headers in observed:
            assert method == "GET"
            assert "Authorization" not in headers
            assert "Cookie" not in headers
            assert "Ajaxrequestuniquekey" not in headers
        assert not camera._mjpeg_tasks
    finally:
        await relay_runner.cleanup()
        await source_runner.cleanup()


async def test_metadata_missing_or_non_auth_failure_never_opens_proxy():
    """Only account API 401/403 responses may invoke account repair."""
    camera = make_camera()
    with patch("custom_components.alarmdotcom.camera.aiohttp.ClientSession") as constructor:
        for failure in [None, aiohttp.ClientResponseError(MagicMock(), (), status=500)]:
            camera._session.get_mjpeg_url.side_effect = failure
            camera._session.get_mjpeg_url.return_value = None
            assert (await camera.handle_async_mjpeg_stream(MagicMock())).status == 502
    constructor.assert_not_called()
    camera._session.ensure_login.assert_not_awaited()


async def test_proxy_rejection_does_not_reauthenticate_account():
    """A signed video-host rejection must not cause an account login loop."""
    camera = make_camera()
    _, _, client, context, _ = relay_context(status=403)
    with patch("custom_components.alarmdotcom.camera.aiohttp.ClientSession", return_value=context):
        assert (await camera.handle_async_mjpeg_stream(MagicMock())).status == 502
    assert client.get.call_count == 1
    camera._session.ensure_login.assert_not_awaited()


async def test_turn_off_cancels_metadata_request_before_download():
    """Track viewers before metadata I/O so turn-off covers opening streams."""
    camera = make_camera()
    started = asyncio.Event()

    async def metadata(_camera_id):
        started.set()
        await asyncio.Event().wait()

    camera._session.get_mjpeg_url.side_effect = metadata
    with patch("custom_components.alarmdotcom.camera.aiohttp.ClientSession") as constructor:
        task = asyncio.create_task(camera.handle_async_mjpeg_stream(MagicMock()))
        await started.wait()
        await camera.async_turn_off()
        with pytest.raises(asyncio.CancelledError):
            await task
    constructor.assert_not_called()
    assert not camera._mjpeg_tasks


async def test_native_ha_endpoint_streams_only_when_authorized_and_on(hass, hass_client, hass_client_no_auth):
    """Exercise HA camera registration and its real HTTP authentication gate."""
    assert await async_setup_component(hass, "camera", {})
    camera = make_camera()
    # Use the real HA state writer and entity lifecycle for this endpoint test.
    del camera.async_write_ha_state
    camera._on_demand = True
    await hass.data["camera"].async_add_entities([camera])
    await hass.async_block_till_done()
    client = await hass_client()
    anonymous = await hass_client_no_auth()
    path = f"/api/camera_proxy_stream/{camera.entity_id}"
    _, _, _, context, _ = relay_context()
    with patch("custom_components.alarmdotcom.camera.aiohttp.ClientSession", return_value=context):
        denied = await anonymous.get(path)
        assert denied.status == 403
        camera._session.get_mjpeg_url.assert_not_awaited()
        response = await client.get(path)
        assert response.status == 200
        assert response.headers["Content-Type"] == CONTENT_TYPE
        assert await response.read() == b"--frame\r\njpeg bytes"
        await camera.async_turn_off()
        stopped = await client.get(path)
        assert stopped.status == 503
        assert camera._session.get_mjpeg_url.await_count == 1


@pytest.mark.parametrize("status", [401, 403, 500, None])
@pytest.mark.parametrize("during_retry", [False, True])
async def test_unload_discards_late_metadata_errors(hass, status, during_retry):
    """A removed entity must not repair account auth or publish stale state."""
    camera = make_camera()
    camera.hass = hass
    camera.entity_id = "camera.synthetic"
    started = asyncio.Event()
    finish = asyncio.Event()

    attempts = 0

    async def metadata(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if during_retry and attempts == 1:
            raise aiohttp.ClientResponseError(MagicMock(), (), status=401)
        started.set()
        await finish.wait()
        if status is None:
            raise ValueError("synthetic decoding failure")
        raise aiohttp.ClientResponseError(MagicMock(), (), status=status)

    camera._session.get_stream_info.side_effect = metadata
    task = asyncio.create_task(camera._fetch_stream_info())
    await started.wait()
    await camera.async_will_remove_from_hass()
    finish.set()
    await task
    assert camera._session.ensure_login.await_count == int(during_retry)
    camera.async_write_ha_state.assert_not_called()
    assert not camera.is_on


async def test_unload_during_auth_repair_skips_metadata_retry(hass):
    """Do not start a second metadata request after the entity was removed."""
    camera = make_camera()
    camera.hass = hass
    camera.entity_id = "camera.synthetic"
    started = asyncio.Event()
    finish = asyncio.Event()

    async def repair(_generation):
        started.set()
        await finish.wait()

    camera._session.get_stream_info.side_effect = aiohttp.ClientResponseError(MagicMock(), (), status=401)
    camera._session.ensure_login.side_effect = repair
    task = asyncio.create_task(camera._fetch_stream_info())
    await started.wait()
    await camera.async_will_remove_from_hass()
    finish.set()
    await task
    assert camera._session.get_stream_info.await_count == 1
    camera.async_write_ha_state.assert_not_called()


@pytest.mark.enable_socket
@pytest.mark.parametrize("live_dashboard", [False, True])
async def test_quiet_popup_close_releases_only_its_upstream_and_reopen_is_fresh(live_dashboard):
    """Model Auto versus Live with real, independent local HTTP viewers."""
    camera = make_camera()
    opened = []
    released = []

    async def source(request):
        index = len(opened)
        opened.append(asyncio.Event())
        released.append(asyncio.Event())
        response = web.StreamResponse(headers={"Content-Type": CONTENT_TYPE})
        await response.prepare(request)
        await response.write(f"--frame\r\nContent-Type: image/jpeg\r\n\r\nframe-{index}\r\n".encode())
        opened[index].set()
        try:
            # A quiet source is where write-only disconnect checks cannot run.
            await asyncio.Event().wait()
        finally:
            released[index].set()
        return response

    source_app = web.Application()
    source_app.router.add_get("/synthetic", source)
    source_runner = web.AppRunner(source_app, handler_cancellation=True)
    relay_app = web.Application()
    relay_app.router.add_get("/synthetic", camera.handle_async_mjpeg_stream)
    relay_runner = web.AppRunner(relay_app, handler_cancellation=True)
    await source_runner.setup()
    await relay_runner.setup()
    responses = []
    try:
        await web.TCPSite(source_runner, "127.0.0.1", 0).start()
        camera._session.get_mjpeg_url.return_value = URL(f"http://127.0.0.1:{source_runner.addresses[0][1]}/synthetic")
        await web.TCPSite(relay_runner, "127.0.0.1", 0).start()
        url = f"http://127.0.0.1:{relay_runner.addresses[0][1]}/synthetic"
        async with aiohttp.ClientSession() as client:
            if live_dashboard:
                dashboard = await client.get(url)
                responses.append(dashboard)
                assert b"frame-0" in await dashboard.content.readany()
            popup_index = int(live_dashboard)
            popup = await client.get(url)
            responses.append(popup)
            assert f"frame-{popup_index}".encode() in await popup.content.readany()
            popup.close()
            await asyncio.wait_for(released[popup_index].wait(), 2)
            if live_dashboard:
                assert not released[0].is_set()
            reopened = await client.get(url)
            responses.append(reopened)
            assert f"frame-{popup_index + 1}".encode() in await reopened.content.readany()
            assert camera._session.get_mjpeg_url.await_count == popup_index + 2
            reopened.close()
            await asyncio.wait_for(released[popup_index + 1].wait(), 2)
            if live_dashboard:
                assert not released[0].is_set()
                dashboard.close()
                await asyncio.wait_for(released[0].wait(), 2)
            for _ in range(20):
                if not camera._mjpeg_tasks:
                    break
                await asyncio.sleep(0)
            assert not camera._mjpeg_tasks
    finally:
        for response in responses:
            response.close()
        await camera._async_stop_mjpeg_streams()
        await relay_runner.cleanup()
        await source_runner.cleanup()


async def test_native_viewer_url_changes_after_source_end_without_another_vendor_login(hass):
    """A retained native player gets a different supported HA stream URL."""
    camera = make_camera()
    camera.hass = hass
    camera.entity_id = "camera.synthetic"
    old_token = camera.access_tokens[-1]
    _, _, _, context, relay = relay_context()
    with patch("custom_components.alarmdotcom.camera.aiohttp.ClientSession", return_value=context), patch("custom_components.alarmdotcom.camera.web.StreamResponse", return_value=relay):
        await camera.handle_async_mjpeg_stream(MagicMock())
    assert camera.access_tokens[-1] != old_token
    camera.async_write_ha_state.assert_called_once()
    camera._session.ensure_login.assert_not_awaited()
    assert camera._session.get_mjpeg_url.await_count == 1


async def test_native_viewer_refresh_coalesces_closed_siblings_and_bounds_source_failure(hass):
    """Publishing a new URL cannot make stale sibling closes rotate it again."""
    camera = make_camera()
    camera.hass = hass
    old = camera.access_tokens[-1]
    generation = camera._stream_generation
    camera._refresh_mjpeg_viewer_url(old, generation, failed=True)
    new = camera.access_tokens[-1]
    assert new != old
    camera._refresh_mjpeg_viewer_url(old, generation, failed=False)
    camera._refresh_mjpeg_viewer_url(new, generation, failed=True)
    assert camera.access_tokens[-1] == new
    camera.async_write_ha_state.assert_called_once()


async def test_native_viewer_refresh_skips_removed_generation_and_turned_off(hass):
    """Turn-off and unload do not restart a native viewer through state updates."""
    camera = make_camera()
    camera.hass = hass
    old = camera.access_tokens[-1]
    camera._refresh_mjpeg_viewer_url(old, camera._stream_generation - 1, failed=False)
    camera._turned_off = True
    camera._refresh_mjpeg_viewer_url(old, camera._stream_generation, failed=False)
    assert camera.access_tokens[-1] == old
    camera.async_write_ha_state.assert_not_called()


async def test_closing_native_viewer_refreshes_url_and_releases_its_stream(hass):
    """A canceled browser consumer publishes a fresh native URL for reopen."""
    camera = make_camera()
    camera.hass = hass
    camera.entity_id = "camera.synthetic"
    old = camera.access_tokens[-1]
    ready = asyncio.Event()
    _, download, _, context, relay = relay_context()

    async def blocked(_chunk):
        ready.set()
        await asyncio.Event().wait()

    relay.write.side_effect = blocked
    with patch("custom_components.alarmdotcom.camera.aiohttp.ClientSession", return_value=context), patch("custom_components.alarmdotcom.camera.web.StreamResponse", return_value=relay):
        viewer = asyncio.create_task(camera.handle_async_mjpeg_stream(MagicMock()))
        await ready.wait()
        viewer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await viewer
    assert camera.access_tokens[-1] != old
    camera.async_write_ha_state.assert_called_once()
    download.__aexit__.assert_awaited_once()
    context.__aexit__.assert_awaited_once()
    assert not camera._mjpeg_tasks


async def test_native_url_refresh_is_not_triggered_by_rejected_proxy(hass):
    """An unavailable source must not turn state updates into a retry loop."""
    camera = make_camera()
    camera.hass = hass
    old = camera.access_tokens[-1]
    _, _, _, context, _ = relay_context(status=403)
    with patch("custom_components.alarmdotcom.camera.aiohttp.ClientSession", return_value=context):
        assert (await camera.handle_async_mjpeg_stream(MagicMock())).status == 502
    assert camera.access_tokens[-1] == old
    camera.async_write_ha_state.assert_not_called()


async def test_repeated_source_failure_cooldown_can_recover_later(hass):
    """Source EOF retries remain bounded without permanently disabling refresh."""
    camera = make_camera()
    camera.hass = hass
    with patch("custom_components.alarmdotcom.camera.monotonic", side_effect=[100, 101, 131]):
        camera._refresh_mjpeg_viewer_url(camera.access_tokens[-1], camera._stream_generation, failed=True)
        first = camera.access_tokens[-1]
        camera._refresh_mjpeg_viewer_url(first, camera._stream_generation, failed=True)
        assert camera.access_tokens[-1] == first
        camera._refresh_mjpeg_viewer_url(first, camera._stream_generation, failed=True)
    assert camera.access_tokens[-1] != first
    assert camera.async_write_ha_state.call_count == 2


async def test_native_url_refresh_does_not_log_tokens_or_signed_urls(hass, caplog):
    """Native cache invalidation never discloses HA or vendor credentials."""
    camera = make_camera()
    camera.hass = hass
    old = camera.access_tokens[-1]
    _, _, _, context, relay = relay_context()
    relay.write.side_effect = TimeoutError(PROXY)
    with caplog.at_level("DEBUG"), patch("custom_components.alarmdotcom.camera.aiohttp.ClientSession", return_value=context), patch("custom_components.alarmdotcom.camera.web.StreamResponse", return_value=relay):
        await camera.handle_async_mjpeg_stream(MagicMock())
    assert old not in caplog.text
    assert camera.access_tokens[-1] not in caplog.text
    assert "synthetic%2Fsecret" not in caplog.text


async def test_native_ha_state_publishes_fresh_viewer_and_snapshot_urls(hass, hass_client):
    """Exercise the public Camera token API through HA's real state writer."""
    assert await async_setup_component(hass, "camera", {})
    camera = make_camera()
    del camera.async_write_ha_state
    camera._on_demand = True
    await hass.data["camera"].async_add_entities([camera])
    await hass.async_block_till_done()
    before = hass.states.get(camera.entity_id)
    client = await hass_client()
    _, _, _, context, _ = relay_context()
    with patch("custom_components.alarmdotcom.camera.aiohttp.ClientSession", return_value=context):
        response = await client.get(f"/api/camera_proxy_stream/{camera.entity_id}")
        assert response.status == 200
        await response.read()
    after = hass.states.get(camera.entity_id)
    assert after.attributes["access_token"] != before.attributes["access_token"]
    assert after.attributes["entity_picture"] != before.attributes["entity_picture"]
    assert "synthetic%2Fsecret" not in str(after.attributes)
    camera._session.ensure_login.assert_not_awaited()


async def test_delayed_previous_url_cannot_invalidate_the_current_native_url(hass):
    """HA accepts the previous URL token; its late close must stay in that cohort."""
    camera = make_camera()
    camera.hass = hass
    old = camera.access_tokens[-1]
    camera.async_update_token()
    current = camera.access_tokens[-1]
    request = MagicMock()
    request.query = {"token": old}
    ready = asyncio.Event()
    _, _, _, context, relay = relay_context()

    async def blocked(_chunk):
        ready.set()
        await asyncio.Event().wait()

    relay.write.side_effect = blocked
    with patch("custom_components.alarmdotcom.camera.aiohttp.ClientSession", return_value=context), patch("custom_components.alarmdotcom.camera.web.StreamResponse", return_value=relay):
        viewer = asyncio.create_task(camera.handle_async_mjpeg_stream(request))
        await ready.wait()
        viewer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await viewer
    assert camera.access_tokens[-1] == current
    camera.async_write_ha_state.assert_not_called()


async def test_upstream_reset_obeys_source_failure_cooldown(hass):
    """An upstream reset is not a user close and cannot bypass failure limits."""
    camera = make_camera()
    camera.hass = hass
    camera._last_mjpeg_viewer_refresh = 100
    old = camera.access_tokens[-1]
    upstream, _, _, context, relay = relay_context()

    async def reset(_size):
        yield b"synthetic frame"
        raise ConnectionResetError(PROXY)

    upstream.content.iter_chunked = reset
    with patch("custom_components.alarmdotcom.camera.monotonic", return_value=101), patch("custom_components.alarmdotcom.camera.aiohttp.ClientSession", return_value=context), patch("custom_components.alarmdotcom.camera.web.StreamResponse", return_value=relay):
        await camera.handle_async_mjpeg_stream(MagicMock())
    assert camera.access_tokens[-1] == old
    camera.async_write_ha_state.assert_not_called()
    assert not camera._mjpeg_tasks


@pytest.mark.parametrize("error", [ConnectionResetError, BrokenPipeError])
async def test_client_write_disconnect_allows_immediate_reopen(hass, error):
    """A browser write failure can refresh even inside the source cooldown."""
    camera = make_camera()
    camera.hass = hass
    camera._last_mjpeg_viewer_refresh = 100
    old = camera.access_tokens[-1]
    _, _, _, context, relay = relay_context()
    relay.write.side_effect = error(PROXY)
    with patch("custom_components.alarmdotcom.camera.monotonic", return_value=101), patch("custom_components.alarmdotcom.camera.aiohttp.ClientSession", return_value=context), patch("custom_components.alarmdotcom.camera.web.StreamResponse", return_value=relay):
        await camera.handle_async_mjpeg_stream(MagicMock())
    assert camera.access_tokens[-1] != old
    camera.async_write_ha_state.assert_called_once()
    assert not camera._mjpeg_tasks
