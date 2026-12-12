"""A camera rejection must not detach healthy shared account authentication."""
from __future__ import annotations

import asyncio
import contextlib
import json
from datetime import timedelta
from http.cookies import SimpleCookie
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from aiohttp import web
from yarl import URL

from custom_components.alarmdotcom import pyadc
from custom_components.alarmdotcom.camera import AlarmDotComCamera
from custom_components.alarmdotcom.camera_api import API_URL_BASE, AlarmCameraSession


def _bridge(http):
    return SimpleNamespace(
        _websession=http, ajax_key="synthetic-old", telus=False,
        auth_controller=SimpleNamespace(mfa_cookie="synthetic-mfa"),
        get=AsyncMock(return_value={}),
    )


def _camera(session, name="synthetic-camera"):
    camera = AlarmDotComCamera(session, {"id": name}, "synthetic-entry", timedelta(minutes=30))
    camera.async_write_ha_state = MagicMock()
    return camera


@pytest.mark.parametrize("status", [401, 403])
async def test_camera_only_rejections_do_not_login_or_detach(status):
    """An account identity read succeeds while camera permission keeps failing."""
    async with aiohttp.ClientSession() as http:
        bridge = _bridge(http)
        shared = AlarmCameraSession.from_alarm_bridge(bridge, "synthetic-user", "synthetic-password")
        camera = _camera(shared)
        rejection = aiohttp.ClientResponseError(MagicMock(), (), status=status)
        with patch.object(AlarmCameraSession, "get_stream_info", new=AsyncMock(side_effect=rejection)), patch.object(AlarmCameraSession, "login", new=AsyncMock()) as login:
            for _ in range(3):
                await camera._async_refresh_tokens()
            login.assert_not_awaited()
        assert camera._session is shared
        assert not shared.owns_session
        assert shared.session is http
        assert camera._webrtc_config is None
        assert bridge.get.await_count == 3
        bridge.get.assert_awaited_with(path="identities/", id=None)
        await shared.close()
        assert not http.closed  # The bridge still owns this session.


async def test_concurrent_cameras_share_account_auth_check():
    """Cameras with the same failed generation issue one shared health read."""
    async with aiohttp.ClientSession() as http:
        bridge = _bridge(http)
        entered, release = asyncio.Event(), asyncio.Event()
        async def health(**kwargs):
            entered.set()
            await release.wait()
        bridge.get.side_effect = health
        shared = AlarmCameraSession.from_alarm_bridge(bridge, "synthetic-user", "synthetic-password")
        first, second = _camera(shared, "first"), _camera(shared, "second")
        rejection = aiohttp.ClientResponseError(MagicMock(), (), status=403)
        config = {"streamType": "janus", "janusToken": "synthetic"}
        fetch = AsyncMock(side_effect=[rejection, rejection, config, config])
        with patch.object(AlarmCameraSession, "get_stream_info", new=fetch), patch.object(AlarmCameraSession, "login", new=AsyncMock()) as login:
            tasks = [asyncio.create_task(c._fetch_stream_info()) for c in (first, second)]
            await asyncio.wait_for(entered.wait(), timeout=1)
            await asyncio.sleep(0)
            release.set()
            await asyncio.gather(*tasks)
            login.assert_not_awaited()
        bridge.get.assert_awaited_once_with(path="identities/", id=None)
        assert first._session is shared
        assert second._session is shared
        assert first._webrtc_config == config
        assert second._webrtc_config == config


async def test_bridge_recovery_updates_camera_session_and_auth_before_retry():
    """A genuine bridge recovery can replace its session and rotate headers."""
    async with aiohttp.ClientSession() as old, aiohttp.ClientSession() as new:
        bridge = _bridge(old)
        shared = AlarmCameraSession.from_alarm_bridge(bridge, "synthetic-user", "synthetic-password")
        async def repaired(**kwargs):
            bridge._websession = new
            bridge.ajax_key = "synthetic-new"
            bridge.auth_controller.mfa_cookie = "synthetic-mfa-new"
        bridge.get.side_effect = repaired
        with patch.object(AlarmCameraSession, "login", new=AsyncMock()) as login:
            assert await shared.repair_shared_session(0) is shared
            login.assert_not_awaited()
        assert shared.session is new
        assert shared.ajax_key == "synthetic-new"
        assert shared.mfa_cookie == "synthetic-mfa-new"
        assert not shared.owns_session
        assert not old.closed
        assert not new.closed


async def test_camera_follows_bridge_recovery_before_another_camera_failure():
    """Normal requests pick up a session replaced by a device poll."""
    async with aiohttp.ClientSession() as old, aiohttp.ClientSession() as new:
        bridge = _bridge(old)
        shared = AlarmCameraSession.from_alarm_bridge(bridge, "synthetic-user", "synthetic-password")
        bridge._websession = new
        new.cookie_jar.update_cookies({"afg": "synthetic-rotated"}, URL(API_URL_BASE))
        response = MagicMock(cookies={})
        with patch.object(new, "get", new=AsyncMock(return_value=response)) as request, patch.object(old, "get", new=AsyncMock()) as stale:
            await shared.get(API_URL_BASE + "video/devices/cameras")
            stale.assert_not_awaited()
            assert request.call_args.kwargs["headers"]["Ajaxrequestuniquekey"] == "synthetic-rotated"
        assert shared.session is new


async def test_failed_account_read_does_not_start_independent_login():
    """A provider outage preserves ownership and propagates the original error."""
    async with aiohttp.ClientSession() as http:
        bridge = _bridge(http)
        bridge.get.side_effect = TimeoutError("synthetic-outage")
        shared = AlarmCameraSession.from_alarm_bridge(bridge, "synthetic-user", "synthetic-password")
        with patch.object(AlarmCameraSession, "login", new=AsyncMock()) as login:
            with pytest.raises(TimeoutError):
                await shared.repair_shared_session(0)
            login.assert_not_awaited()
        assert shared.session is http
        assert not shared.owns_session
        assert shared.session_generation == 0


@pytest.mark.parametrize("telus", [False, True])
async def test_genuine_expiry_uses_existing_bridge_repair_once(telus):
    """Exercise the real bridge's 403 repair and retry, without network access."""
    async with aiohttp.ClientSession() as old, aiohttp.ClientSession() as new:
        bridge = pyadc.AlarmBridge("synthetic-user", "synthetic-password", telus=telus)
        bridge._websession = old
        bridge.ajax_key = "synthetic-old"
        shared = AlarmCameraSession.from_alarm_bridge(bridge, "synthetic-user", "synthetic-password")
        bodies = iter([
            json.dumps({"errors": [{"status": "403", "code": "403"}]}),
            json.dumps({"data": []}),
        ])
        requests = []
        class Response:
            status = 200
            def __init__(self, body):
                self.body = body
            async def text(self):
                return self.body
            def raise_for_status(self):
                return None
        @contextlib.asynccontextmanager
        async def request(method, url, accept_types=None, **kwargs):
            requests.append((method, url))
            await asyncio.sleep(0)
            yield Response(next(bodies))
        async def login():
            bridge._websession = new
            bridge.ajax_key = "synthetic-new"
        bridge.create_request = request
        bridge.auth_controller.login = AsyncMock(side_effect=login)
        with patch.object(AlarmCameraSession, "login", new=AsyncMock()) as camera_login:
            results = await asyncio.gather(shared.repair_shared_session(0), shared.repair_shared_session(0))
            camera_login.assert_not_awaited()
        bridge.auth_controller.login.assert_awaited_once()
        assert bridge._login_generation == 1
        assert len(requests) == 2
        assert all(url.startswith(bridge.api_url) for _, url in requests)
        assert results == [shared, shared]
        assert shared.session is new
        assert shared.ajax_key == "synthetic-new"
        assert not shared.owns_session


@pytest.mark.parametrize("status", [401, 403])
async def test_camera_inventory_rejection_uses_shared_auth_check(status):
    """Inventory refresh must not bypass shared auth through ensure_login()."""
    async with aiohttp.ClientSession() as http:
        bridge = _bridge(http)
        shared = AlarmCameraSession.from_alarm_bridge(bridge, "synthetic-user", "synthetic-password")
        rejection = aiohttp.ClientResponseError(MagicMock(), (), status=status)
        with patch.object(shared, "_fetch_camera_list", new=AsyncMock(side_effect=rejection)), patch.object(AlarmCameraSession, "login", new=AsyncMock()) as login:
            with pytest.raises(aiohttp.ClientResponseError):
                await shared.get_camera_list()
            login.assert_not_awaited()
        bridge.get.assert_awaited_once_with(path="identities/", id=None)
        assert shared.session is http
        assert not shared.owns_session
        assert shared._camera_list_cache is None


async def test_cookie_rotated_by_camera_is_not_overwritten_by_bridge_copy():
    """The current shared MFA cookie takes precedence over a copied old value."""
    async with aiohttp.ClientSession() as http:
        bridge = _bridge(http)
        shared = AlarmCameraSession.from_alarm_bridge(bridge, "synthetic-user", "synthetic-password")
        http.cookie_jar.update_cookies({"twoFactorAuthenticationId": "synthetic-new-mfa"}, URL(API_URL_BASE))
        response = MagicMock(cookies={})
        with patch.object(http, "get", new=AsyncMock(return_value=response)) as request:
            await shared.get(API_URL_BASE + "video/devices/cameras")
        assert request.call_args.kwargs["cookies"]["twoFactorAuthenticationId"] == "synthetic-new-mfa"
        assert shared.mfa_cookie == "synthetic-new-mfa"


async def test_inventory_and_stream_share_one_account_check():
    """Discovery and live-view failures must not start separate recovery paths."""
    async with aiohttp.ClientSession() as http:
        bridge = _bridge(http)
        entered, release = asyncio.Event(), asyncio.Event()
        async def health(**kwargs):
            entered.set()
            await release.wait()
        bridge.get.side_effect = health
        shared = AlarmCameraSession.from_alarm_bridge(bridge, "synthetic-user", "synthetic-password")
        camera = _camera(shared)
        rejection = aiohttp.ClientResponseError(MagicMock(), (), status=403)
        config = {"streamType": "janus", "janusToken": "synthetic"}
        inventory = [{"id": "synthetic-camera"}]
        with patch.object(AlarmCameraSession, "get_stream_info", new=AsyncMock(side_effect=[rejection, config])), patch.object(AlarmCameraSession, "_fetch_camera_list", new=AsyncMock(side_effect=[rejection, inventory])), patch.object(AlarmCameraSession, "login", new=AsyncMock()) as login:
            tasks = [asyncio.create_task(camera._fetch_stream_info()), asyncio.create_task(shared.get_camera_list())]
            try:
                await asyncio.wait_for(entered.wait(), timeout=1)
                await asyncio.sleep(0)
                release.set()
                result = await asyncio.gather(*tasks)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            login.assert_not_awaited()
        bridge.get.assert_awaited_once_with(path="identities/", id=None)
        assert result[1] == inventory
        assert camera._webrtc_config == config
        assert camera._session is shared


async def test_cancelled_account_check_does_not_leave_recovery_locked():
    """Unloading while an account check waits must not poison the next caller."""
    async with aiohttp.ClientSession() as http:
        bridge = _bridge(http)
        entered = asyncio.Event()
        async def health(**kwargs):
            entered.set()
            await asyncio.Event().wait()
        bridge.get.side_effect = health
        shared = AlarmCameraSession.from_alarm_bridge(bridge, "synthetic-user", "synthetic-password")
        task = asyncio.create_task(shared.repair_shared_session(0))
        try:
            await asyncio.wait_for(entered.wait(), timeout=1)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert not shared._login_lock.locked()
        assert shared.session_generation == 0
        bridge.get = AsyncMock(return_value={})
        assert await shared.repair_shared_session(0) is shared
        assert shared.session_generation == 1


async def test_shared_mfa_requirement_propagates_without_camera_login():
    """The bridge's existing MFA result must reach the caller unchanged."""
    async with aiohttp.ClientSession() as http:
        bridge = _bridge(http)
        challenge = pyadc.OtpRequired([])
        bridge.get.side_effect = challenge
        shared = AlarmCameraSession.from_alarm_bridge(bridge, "synthetic-user", "synthetic-password")
        with patch.object(AlarmCameraSession, "login", new=AsyncMock()) as login:
            with pytest.raises(pyadc.OtpRequired) as raised:
                await shared.ensure_login(0)
            login.assert_not_awaited()
        assert raised.value is challenge
        assert shared.session is http
        assert not shared.owns_session


@pytest.mark.parametrize("method", ["get", "post"])
@pytest.mark.parametrize("telus", [False, True])
async def test_camera_cookie_rotation_updates_bridge_before_next_request(method, telus):
    """The main bridge must not send old headers after a camera rotates cookies."""
    async with aiohttp.ClientSession() as http:
        bridge = pyadc.AlarmBridge("synthetic-user", "synthetic-password", telus=telus)
        bridge._websession = http
        bridge.ajax_key = "synthetic-old"
        bridge.auth_controller.mfa_cookie = "synthetic-old-mfa"
        shared = AlarmCameraSession.from_alarm_bridge(bridge, "synthetic-user", "synthetic-password")
        url = bridge.api_url + "video/devices/cameras"
        async def rotated(*args, **kwargs):
            cookies = SimpleCookie()
            cookies["afg"] = "synthetic-new"
            cookies["twoFactorAuthenticationId"] = "synthetic-new-mfa"
            for cookie in cookies.values():
                cookie["path"] = "/"
            http.cookie_jar.update_cookies(cookies, URL(url))
            # Redirects can set the cookies before a final response with none.
            return MagicMock(cookies={})
        with patch.object(http, method, new=AsyncMock(side_effect=rotated)):
            if method == "get":
                await shared.get(url)
            else:
                await shared._post(url)
        assert bridge.build_request_headers()["headers"]["Ajaxrequestuniquekey"] == "synthetic-new"
        assert bridge.auth_controller.mfa_cookie == "synthetic-new-mfa"
        assert shared.ajax_key == "synthetic-new"
        assert shared.mfa_cookie == "synthetic-new-mfa"


async def test_late_camera_response_cannot_overwrite_repaired_bridge_auth():
    """A response from the retired HTTP session must not poison its replacement."""
    async with aiohttp.ClientSession() as old, aiohttp.ClientSession() as new:
        bridge = _bridge(old)
        shared = AlarmCameraSession.from_alarm_bridge(bridge, "synthetic-user", "synthetic-password")
        entered, release = asyncio.Event(), asyncio.Event()
        async def late(*args, **kwargs):
            entered.set()
            await release.wait()
            cookies = SimpleCookie()
            cookies["afg"] = "synthetic-retired"
            cookies["twoFactorAuthenticationId"] = "synthetic-retired-mfa"
            return MagicMock(cookies=cookies)
        with patch.object(old, "get", new=AsyncMock(side_effect=late)):
            task = asyncio.create_task(shared.get(API_URL_BASE + "video/devices/cameras"))
            try:
                await asyncio.wait_for(entered.wait(), timeout=1)
                bridge._websession = new
                bridge.ajax_key = "synthetic-current"
                bridge.auth_controller.mfa_cookie = "synthetic-current-mfa"
                shared._sync_bridge_session()
                release.set()
                await task
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        assert bridge.ajax_key == "synthetic-current"
        assert bridge.auth_controller.mfa_cookie == "synthetic-current-mfa"
        assert shared.ajax_key == "synthetic-current"
        assert shared.mfa_cookie == "synthetic-current-mfa"


@pytest.mark.enable_socket
async def test_real_http_camera_cookie_rotation_does_not_force_bridge_login():
    """Exercise aiohttp cookie merging and the real bridge request on loopback."""
    observed = []
    async def camera_request(request):
        response = web.json_response({"data": []})
        response.set_cookie("afg", "synthetic-current", path="/")
        response.set_cookie("twoFactorAuthenticationId", "synthetic-current-mfa", path="/")
        return response
    async def account_request(request):
        state = (request.headers.get("Ajaxrequestuniquekey"), request.cookies.get("twoFactorAuthenticationId"))
        observed.append(state)
        if state != ("synthetic-current", "synthetic-current-mfa"):
            return web.json_response({"errors": [{"status": "403", "code": "403"}]})
        return web.json_response({"data": []})
    app = web.Application()
    app.router.add_get("/web/api/video/devices/cameras", camera_request)
    app.router.add_get("/web/api/identities/", account_request)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = runner.addresses[0][1]
        base = f"http://127.0.0.1:{port}/"
        async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as http:
            bridge = pyadc.AlarmBridge("synthetic-user", "synthetic-password")
            bridge._websession = http
            bridge.base_url = base
            bridge.api_url = base + "web/api/"
            bridge.ajax_key = "synthetic-old"
            bridge.auth_controller.mfa_cookie = "synthetic-old-mfa"
            bridge.auth_controller.login = AsyncMock(side_effect=AssertionError("Unexpected login"))
            shared = AlarmCameraSession.from_alarm_bridge(bridge, "synthetic-user", "synthetic-password")
            response = await shared.get(bridge.api_url + "video/devices/cameras")
            await response.read()
            response.release()
            await bridge.get(path="identities/", id=None)
            bridge.auth_controller.login.assert_not_awaited()
            assert observed == [("synthetic-current", "synthetic-current-mfa")]
    finally:
        await runner.cleanup()
