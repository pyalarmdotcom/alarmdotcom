"""
Mobile live-video source for cameras the website stream document cannot play.

The Alarm.com and TELUS apps request doorbell live view with GetLiveVideoStream
on the mobile servlet. This module follows that credential path when the website
live-video document has no playable MJPEG, end-to-end WebRTC, or Janus
configuration, and plays compatible WebRTC streams in the bundled card.
"""

from __future__ import annotations

import asyncio
import gzip
import logging
import uuid
from typing import Any
from urllib.parse import parse_qs, urljoin, urlsplit

from bs4 import BeautifulSoup
from yarl import URL

from .native_relay import build_srtp_sdp

_LOGGER = logging.getLogger(__name__)

ALARM_MOBILE_HOST = "https://alarm-android-mobile.alarm.com"
TELUS_MOBILE_HOST = "https://mobile.alarm.com"
SUBMIT_PATH = "/MobileServlet/SubmitRequest.aspx"
SSO_PATH = "/MobileServlet/SSO/SSORedirectHandler.ashx"

ALARM_HAIKU = "Man-like robot phone. Envies iPredecessor. Impossible dream?"
TELUS_HAIKU = "uMzUuT0HFZg8cIDxJ2mQVTPh2RIf2IwvkTUe94xwjvLEQnAZrtejsJPOnMLfkNqeiq4DFl"
ALARM_BUILD = "2550"
TELUS_BUILD = "2452"
ALARM_VERSION = "5.12"
TELUS_VERSION = "5.11.3"
ALARM_APP_TYPE = 4
TELUS_APP_TYPE = 66

FOR_DEVICE_DOORBELL = 0
FOR_DEVICE_WEBRTC = 2

STREAM_RTSPS = 6

_MAX_XML_BYTES = 512 * 1024
_TOKEN_STATUS_OK = 0


def mobile_device_id(camera_id: str) -> int | None:
    """
    Return the APK camera-list device ID from a website camera ID.

    Website camera IDs are ``<deviceId>-<channel>``. The apps send the camera
    list ``did`` value as GetLiveVideoStream DeviceId.
    """
    head = str(camera_id).split("-", 1)[0]
    if not head.isdigit():
        return None
    value = int(head)
    return value if value > 0 else None


def decode_mws_body(raw: bytes) -> str:
    """Decode a mobile servlet body, including undeclared gzip."""
    if len(raw) > _MAX_XML_BYTES:
        raise ValueError("mobile response too large")
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
        if len(raw) > _MAX_XML_BYTES:
            raise ValueError("mobile response too large")
    return raw.decode("utf-8", errors="replace")


def _soup(xml_text: str) -> BeautifulSoup:
    return BeautifulSoup(xml_text, "html.parser")


def _attr(element: Any, name: str, default: str = "") -> str:
    if element is None:
        return default
    value = element.get(name)
    if value is None:
        lowered = name.lower()
        for key, candidate in element.attrs.items():
            if str(key).lower() == lowered:
                value = candidate
                break
    if isinstance(value, list):
        value = value[0] if value else default
    return str(value) if value not in (None, "") else default


def _int_attr(element: Any, name: str, default: int) -> int:
    raw = _attr(element, name, "")
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def parse_login_response(xml_text: str) -> dict[str, Any]:
    """Read SessionToken, SeamlessLoginToken, and CustomerId from a login XML."""
    soup = _soup(xml_text)
    token = ""
    root = soup.find(st=True) or soup.find(sessiontoken=True) or soup
    token = _attr(root, "st") or _attr(root, "SessionToken")
    login_result = _int_attr(root, "lr", _int_attr(root, "LoginResult", 2))
    version_status = _int_attr(root, "cvs", _int_attr(root, "ClientVersionStatus", 0))
    if not token:
        raise ValueError("mobile login returned no SessionToken")
    if _attr(root, "asu"):
        raise ValueError("mobile login requires account setup")
    if login_result != 2:
        raise ValueError("mobile login failed")
    if version_status not in {0, 1}:
        raise ValueError("mobile login client version rejected")
    customer_raw = _attr(root, "dcid") or _attr(root, "CustomerId") or "-1"
    try:
        customer_id = int(customer_raw)
    except ValueError:
        customer_id = -1
    return {
        "session_token": token,
        "seamless_login_token": _attr(root, "slt") or _attr(root, "SeamlessLoginToken") or None,
        "customer_id": customer_id if customer_id > 0 else None,
    }


def parse_live_video_stream(xml_text: str) -> dict[str, Any]:
    """Parse a GetLiveVideoStream XML document using the APK field names."""
    soup = _soup(xml_text)
    lvsr = soup.find("lvsr")
    if lvsr is None or not hasattr(lvsr, "find_all"):
        raise ValueError("no lvsr element")

    token_raw = _attr(lvsr, "ts") or _attr(lvsr, "TokenStatus")
    token_status = _int_attr(lvsr, "ts", _int_attr(lvsr, "TokenStatus", 3))
    success_raw = _attr(lvsr, "s").lower()
    has_error = _attr(lvsr, "he").lower() == "true"
    endpoints: list[dict[str, Any]] = []
    for vsei in lvsr.find_all("vsei"):
        protocol = _int_attr(vsei, "st", -1)
        webrtc = vsei.find("webrtc")
        srtp = vsei.find("srtp")
        rtsp = vsei.find("rtsp")
        if webrtc is not None:
            endpoints.append(
                {
                    "type": "webrtc",
                    "st": protocol,
                    "signaling_server_url": _attr(webrtc, "SignalingServerUrl"),
                    "signaling_server_token": _attr(webrtc, "SignalingServerToken"),
                    "camera_auth_token": _attr(webrtc, "CameraAuthToken"),
                }
            )
        elif srtp is not None:
            endpoints.append(
                {
                    "type": "srtp",
                    "st": protocol,
                    "sdp": _attr(srtp, "sdp"),
                    "vip": _attr(srtp, "vip", "-1"),
                    "vp": _int_attr(srtp, "vp", 5004),
                    "vck": _attr(srtp, "vck"),
                    "vcc": _attr(srtp, "vcc"),
                    "vca": _attr(srtp, "vca"),
                    "aip": _attr(srtp, "aip"),
                    "ap": _int_attr(srtp, "ap", 5006),
                    "ack": _attr(srtp, "ack"),
                }
            )
        elif rtsp is not None:
            endpoints.append(
                {
                    "type": "rtsps" if protocol == STREAM_RTSPS else "rtsp",
                    "st": protocol,
                    "rtspurl": _attr(rtsp, "rtspurl"),
                }
            )
    # APK live-video playback treats he=true as the error flag. Token status 0
    # and s=true are the other success markers used by mobile responses.
    if has_error:
        ok = False
    elif token_raw:
        ok = token_status == _TOKEN_STATUS_OK
    else:
        ok = success_raw != "false"
    return {
        "ok": ok,
        "token_status": token_status if token_raw else (0 if ok else 3),
        "endpoints": endpoints,
    }


def first_playable_endpoint(parsed: dict[str, Any]) -> dict[str, Any] | None:
    """Return the first APK-ordered endpoint we can attempt to play."""
    if not parsed.get("ok"):
        return None
    for endpoint in parsed.get("endpoints") or []:
        if not isinstance(endpoint, dict):
            continue
        kind = endpoint.get("type")
        if kind == "webrtc" and all(
            endpoint.get(key)
            for key in ("signaling_server_url", "signaling_server_token", "camera_auth_token")
        ):
            return endpoint
        if kind == "srtp":
            try:
                build_srtp_sdp(endpoint)
            except (ValueError, TypeError):
                continue
            return endpoint
        if kind in {"rtsp", "rtsps"} and endpoint.get("rtspurl"):
            try:
                parts = urlsplit(endpoint["rtspurl"])
                if parts.scheme in {"rtsp", "rtsps"} and parts.hostname:
                    return endpoint
            except ValueError:
                continue
    return None


def first_webrtc_endpoint(parsed: dict[str, Any]) -> dict[str, Any] | None:
    """Return the first complete WebRTC endpoint from a live-video reply."""
    if not parsed.get("ok"):
        return None
    for endpoint in parsed.get("endpoints") or []:
        if not isinstance(endpoint, dict):
            continue
        if endpoint.get("type") == "webrtc" and all(
            endpoint.get(key) for key in ("signaling_server_url", "signaling_server_token", "camera_auth_token")
        ):
            return endpoint
    return None


def summarize_live_video_stream(parsed: dict[str, Any]) -> dict[str, Any]:
    """
    Return a log-safe summary of a GetLiveVideoStream reply.

    Tokens, keys, hosts, and stream URLs stay out of the summary.
    """
    endpoints: list[dict[str, Any]] = []
    for endpoint in parsed.get("endpoints") or []:
        if not isinstance(endpoint, dict):
            continue
        kind = endpoint.get("type")
        item: dict[str, Any] = {"type": kind, "st": endpoint.get("st")}
        if kind == "webrtc":
            item["has_signaling_url"] = bool(endpoint.get("signaling_server_url"))
            item["has_signaling_token"] = bool(endpoint.get("signaling_server_token"))
            item["has_camera_auth_token"] = bool(endpoint.get("camera_auth_token"))
        elif kind == "srtp":
            item["has_video_host"] = endpoint.get("vip") not in {None, "", "-1"}
            item["has_video_key"] = bool(endpoint.get("vck"))
            item["video_port"] = endpoint.get("vp")
        elif kind in {"rtsp", "rtsps"}:
            item["has_rtsp_url"] = bool(endpoint.get("rtspurl"))
        endpoints.append(item)
    return {
        "ok": bool(parsed.get("ok")),
        "token_status": parsed.get("token_status"),
        "endpoint_count": len(endpoints),
        "endpoints": endpoints,
    }


def webrtc_config_from_mobile(endpoint: dict[str, Any]) -> dict[str, Any]:
    """Map a mobile WebRTC endpoint onto the existing card field names."""
    return {
        "streamType": "endToEnd",
        "signallingServerUrl": endpoint["signaling_server_url"],
        "signallingServerToken": endpoint["signaling_server_token"],
        "cameraAuthToken": endpoint["camera_auth_token"],
        "iceServers": [],
    }


def _trusted_sso_url(url: str) -> bool:
    """Only follow HTTPS redirects to known provider login hosts."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    return (parts.scheme == "https" and parts.hostname in
            {"www.alarm.com", "alarm.com", "mobile.alarm.com", "alarm-android-mobile.alarm.com", "auth.alarm.com", "auth-gateway.telus.com", "smarthome-security.telus.com"}
            and port in (None, 443) and not parts.username and not parts.password)


def _login_as_token(url: str) -> str | None:
    parts = urlsplit(url)
    params: dict[str, list[str]] = {}
    for chunk in (parts.query, parts.fragment):
        if chunk:
            for key, values in parse_qs(chunk).items():
                params.setdefault(key.lower(), []).extend(values)
    for name in ("loginaskey", "loginaslogintoken", "token"):
        values = params.get(name) or []
        if values and values[0]:
            return values[0]
    return None


def _longest_opaque_token(url: str) -> str | None:
    parts = urlsplit(url)
    if parts.scheme in {"http", "https"}:
        return None
    params: dict[str, list[str]] = {}
    for chunk in (parts.query, parts.fragment):
        if chunk:
            for key, values in parse_qs(chunk).items():
                params.setdefault(key.lower(), []).extend(values)
    best = None
    for key, values in params.items():
        if key == "loginas":
            continue
        for value in values:
            if value and (best is None or len(value) > len(best)):
                best = value
    return best if best and len(best) >= 16 else None


class MobileVideoClient:
    """Mint a mobile session and request GetLiveVideoStream."""

    def __init__(self, camera_session: Any) -> None:
        """Initialize a client bound to the existing camera HTTP session."""
        self._camera = camera_session
        self.device_uid = f"haadc-{uuid.uuid4().hex[:16]}"
        self.session_token: str | None = None
        self.seamless_login_token: str | None = None
        self.customer_id: int | None = None
        self._lock = asyncio.Lock()
        self._login_retry_after = 0.0

    @property
    def telus(self) -> bool:
        """Return whether this camera session is a TELUS account."""
        return bool(getattr(self._camera, "telus", False))

    @property
    def host(self) -> str:
        """Return the APK mobile host for this provider."""
        return TELUS_MOBILE_HOST if self.telus else ALARM_MOBILE_HOST

    @property
    def submit_url(self) -> str:
        """Return the APK SubmitRequest URL."""
        return self.host + SUBMIT_PATH

    @property
    def sso_url(self) -> str:
        """Return the APK SSO redirect URL."""
        app_type = TELUS_APP_TYPE if self.telus else ALARM_APP_TYPE
        return f"{self.host}{SSO_PATH}?AppType={app_type}"

    @property
    def user_agent(self) -> str:
        """Return a mobile-app User-Agent for the MWS and SSO requests."""
        version = TELUS_VERSION if self.telus else ALARM_VERSION
        flavor = "TELUS" if self.telus else "Alarm.com"
        return f"alarmmobile-android/{version} ({flavor}; Android 14)"

    def _two_factor_id(self) -> str:
        mfa = getattr(self._camera, "mfa_cookie", None) or ""
        return f"{self.device_uid}:{mfa}"

    def _device_fields(self) -> dict[str, str]:
        version = TELUS_VERSION if self.telus else ALARM_VERSION
        return {
            "UseNewSessionManager": "true",
            "MobileDeviceUid": self.device_uid,
            "MobileDeviceOsVersion": "34",
            "MobileDeviceModel": "Pixel 7",
            "MobileManufacturer": "Google",
            "MobileDeviceType": "2",
            "ApplicationBuildNumber": TELUS_BUILD if self.telus else ALARM_BUILD,
            "BuildString": version,
            "MobileBuildString": version,
            "Culture": "en-US",
            "Haiku": TELUS_HAIKU if self.telus else ALARM_HAIKU,
            "TwoFactorId": self._two_factor_id(),
            "IncludeAlarmModeEventsFilter": "false",
            "SuppressTwoFactorCodeIfNecessary": "false",
        }

    def _promote_website_cookies(self) -> None:
        """Copy the website session cookies onto the mobile host."""
        session = self._camera.session
        cookies: dict[str, str] = {}
        for url in (
            getattr(self._camera, "base_url", None),
            getattr(self._camera, "api_url", None),
            "https://www.alarm.com/",
            "https://www.alarm.com/web/api/",
            "https://smarthome-security.telus.com/",
            "https://smarthome-security.telus.com/web/api/",
        ):
            if not url:
                continue
            for name, morsel in session.cookie_jar.filter_cookies(URL(str(url))).items():
                if morsel.value:
                    cookies[name] = morsel.value
        mfa = getattr(self._camera, "mfa_cookie", None)
        if mfa:
            cookies["twoFactorAuthenticationId"] = mfa
        cookies["twoFactorAuthenticationId"] = cookies.get("twoFactorAuthenticationId") or self._two_factor_id()
        if cookies:
            session.cookie_jar.update_cookies(cookies, response_url=URL(self.host + "/"))

    async def ensure_login(self) -> None:
        """Mint or reuse a mobile SessionToken."""
        async with self._lock:
            if self.session_token:
                return
            if asyncio.get_running_loop().time() < self._login_retry_after:
                raise RuntimeError("mobile login is cooling down")
            if self.seamless_login_token:
                try:
                    await self._seamless_login()
                except Exception:
                    self.seamless_login_token = None
                else:
                    return
            try:
                token = await self._sso_login_as_token()
                await self._login_as_login(token)
            except Exception:
                self._login_retry_after = asyncio.get_running_loop().time() + 300
                raise

    async def get_live_video_stream(self, camera_id: str, *, doorbell: bool) -> dict[str, Any]:
        """Request GetLiveVideoStream for one camera."""
        device_id = mobile_device_id(camera_id)
        if device_id is None:
            raise ValueError("camera id has no mobile DeviceId")
        await self.ensure_login()
        form = self._device_fields()
        form.update(
            {
                "Action": "GetLiveVideoStream",
                "SessionToken": self.session_token or "",
                "DeviceId": str(device_id),
                "ForDevice": str(FOR_DEVICE_DOORBELL if doorbell else FOR_DEVICE_WEBRTC),
                "ForceServerError": "false",
            }
        )
        form["CustomerId"] = str(self.customer_id if self.customer_id is not None else -1)
        if self.seamless_login_token:
            form["SeamlessLoginToken"] = self.seamless_login_token
        body = await self._post(form)
        parsed = parse_live_video_stream(body)
        if parsed.get("token_status") == 1:
            self.session_token = None
            self._login_retry_after = asyncio.get_running_loop().time() + 300
            raise RuntimeError("mobile stream token rejected")
        return parsed

    async def end_live_stream(self, camera_id: str, *, doorbell: bool) -> None:
        """Send EndLiveStream for a camera that previously started mobile live view."""
        device_id = mobile_device_id(camera_id)
        if device_id is None or not self.session_token:
            return
        form = self._device_fields()
        form.update(
            {
                "Action": "EndLiveStream",
                "SessionToken": self.session_token,
                "DeviceId": str(device_id),
                "ForDevice": str(FOR_DEVICE_DOORBELL if doorbell else FOR_DEVICE_WEBRTC),
                "ForceServerError": "false",
            }
        )
        form["CustomerId"] = str(self.customer_id if self.customer_id is not None else -1)
        try:
            await self._post(form)
        except Exception as err:
            _LOGGER.debug("EndLiveStream failed (%s)", type(err).__name__)

    async def _seamless_login(self) -> None:
        form = self._device_fields()
        form["Action"] = "SeamlessLoginNew"
        form["SeamlessLoginToken"] = self.seamless_login_token or ""
        self._absorb(parse_login_response(await self._post(form)))

    async def _login_as_login(self, login_as_token: str) -> None:
        form = self._device_fields()
        form.update(
            {
                "Action": "LoginAsLogin",
                "LoginAsLoginToken": login_as_token,
                "RememberMe": "true",
                "HashCode": "0",
                "IncludeDealerBranding": "true",
                "IncludePushSettings": "false",
                "IncludeDashboard": "true",
                "ForceLoadSafetyButton": "false",
            }
        )
        self._absorb(parse_login_response(await self._post(form)))

    async def _sso_login_as_token(self) -> str:
        session = self._camera.session
        self._promote_website_cookies()
        url = self.sso_url
        for _ in range(10):
            if not _trusted_sso_url(url):
                raise ValueError("untrusted mobile SSO destination")
            async with session.get(
                url,
                allow_redirects=False,
                headers={"User-Agent": self.user_agent, "Accept": "*/*"},
            ) as resp:
                location = resp.headers.get("Location", "")
                for candidate in (str(resp.url), urljoin(url, location) if location else ""):
                    if not _trusted_sso_url(candidate):
                        continue
                    token = _login_as_token(candidate)
                    if token:
                        return token
                if resp.status in (301, 302, 303, 307, 308) and location:
                    nxt = urljoin(url, location)
                    if not nxt.startswith("http"):
                        token = _longest_opaque_token(nxt)
                        if token:
                            return token
                        break
                    if not _trusted_sso_url(nxt):
                        raise ValueError("untrusted mobile SSO redirect")
                    url = nxt
                    continue
                break
        raise RuntimeError("mobile SSO handoff returned no login-as token")

    async def _post(self, form: dict[str, str]) -> str:
        session = self._camera.session
        self._promote_website_cookies()
        async with session.post(
            self.submit_url,
            data=form,
            allow_redirects=False,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": self.user_agent,
                "Accept": "*/*",
            },
        ) as resp:
            if 300 <= resp.status < 400:
                raise ValueError("mobile credential POST redirected")
            resp.raise_for_status()
            return decode_mws_body(await resp.read())

    def _absorb(self, parsed: dict[str, Any]) -> None:
        self.session_token = parsed["session_token"]
        if parsed.get("seamless_login_token"):
            self.seamless_login_token = parsed["seamless_login_token"]
        if parsed.get("customer_id"):
            self.customer_id = parsed["customer_id"]
