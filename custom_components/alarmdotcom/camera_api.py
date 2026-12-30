"""Alarm.com camera API, WebRTC session manager."""

from __future__ import annotations

import asyncio
import json
import logging
from enum import Enum
from time import monotonic
from typing import Any

import aiohttp
from _pyalarmdotcomajax import AlarmBridge
from _pyalarmdotcomajax.const import TELUS_URL_BASE
from bs4 import BeautifulSoup
from yarl import URL

from .mobile_video import (
    MobileVideoClient,
    first_playable_endpoint,
    first_webrtc_endpoint,
    summarize_live_video_stream,
    webrtc_config_from_mobile,
)

from .native_relay import NativeH264Relay

URL_BASE = "https://www.alarm.com/"
API_URL_BASE = URL_BASE + "web/api/"

MFA_COOKIE_KEY = "twoFactorAuthenticationId"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/123.0.0.0 Safari/537.36"
)
REFERER = "https://www.alarm.com/web/system/home"

VIEWSTATE_FIELD = "__VIEWSTATE"
VIEWSTATEGENERATOR_FIELD = "__VIEWSTATEGENERATOR"
EVENTVALIDATION_FIELD = "__EVENTVALIDATION"
PREVIOUSPAGE_FIELD = "__PREVIOUSPAGE"

TWO_FACTOR_PATH = "engines/twoFactorAuthentication/twoFactorAuthentications"

_LOGGER = logging.getLogger(__name__)
# Raw camera stream responses contain live, unexpired session credentials
# (janusToken, cameraAuthToken, signallingServerToken, TURN credentials) and
# are extremely verbose (fire on every WebRTC token refresh, roughly every
# 20-30 seconds per camera). Logged through a separate child logger so they
# don't show up just because someone enabled debug logging for
# custom_components.alarmdotcom generally - see get_stream_info() below.
_RAW_RESPONSE_LOGGER = logging.getLogger(f"{__name__}.raw_responses")
# Default this child logger to WARNING so it does NOT inherit DEBUG just
# because someone enabled Home Assistant's standard "Enable debug logging"
# toggle for the integration (which sets custom_components.alarmdotcom to
# DEBUG, and child loggers inherit their effective level from the nearest
# ancestor with an explicit level). Only set the default if nothing more
# specific has already been configured for this exact logger name (e.g. via
# configuration.yaml's `logger:` integration) - checking .level (not
# .getEffectiveLevel()) distinguishes "explicitly set on this logger" from
# "inherited," so this never overwrites a user's own explicit choice
# regardless of which runs first at startup.
if _RAW_RESPONSE_LOGGER.level == logging.NOTSET:
    _RAW_RESPONSE_LOGGER.setLevel(logging.WARNING)

_REDACTED = "[REDACTED]"
_SENSITIVE_ATTRIBUTE_KEYS = {
    "proxyUrl",
    "janusToken",
    "signallingServerToken",
    "cameraAuthToken",
}


def _redact_stream_info(body: dict) -> dict:
    """
    Return a deep copy of a get_stream_info response with credentials masked.

    Safe to log at normal debug level. Masks the known sensitive attribute
    keys plus iceServers TURN credentials/usernames (which are themselves
    time-limited but still live access credentials while valid).
    """

    redacted: dict = json.loads(json.dumps(body))  # cheap deep copy via round-trip

    def _redact_attributes(attributes: dict) -> None:
        for key in _SENSITIVE_ATTRIBUTE_KEYS:
            if key in attributes:
                attributes[key] = _REDACTED
        ice_servers_s = attributes.get("iceServers")
        if ice_servers_s:
            try:
                ice_servers = json.loads(ice_servers_s)
                for server in ice_servers:
                    if "credential" in server:
                        server["credential"] = _REDACTED
                    if "username" in server:
                        server["username"] = _REDACTED
                attributes["iceServers"] = json.dumps(ice_servers)
            except Exception:
                attributes["iceServers"] = _REDACTED

    data_attrs = redacted.get("data", {}).get("attributes")
    if isinstance(data_attrs, dict):
        _redact_attributes(data_attrs)

    for item in redacted.get("included", []):
        item_attrs = item.get("attributes")
        if isinstance(item_attrs, dict):
            _redact_attributes(item_attrs)

    return redacted



def validated_mjpeg_url(value: Any) -> URL | None:
    """Allow only the HTTPS web proxy endpoint evidenced in issue #592."""
    if not isinstance(value, str) or not value or any(ord(char) < 32 for char in value):
        return None
    try:
        url = URL(value, encoded=True)
        if (url.scheme == "https" and url.host == "legacyvideostream-na01.devicetask.com"
                and url.port == 443 and url.user is None and url.password is None
                and url.raw_path == "/ProxyLiveVideoMobile.ashx" and not url.fragment):
            return url
    except ValueError:
        pass
    return None


class OtpType(Enum):
    """MFA types supported by Alarm.com."""

    disabled = 0
    app = 1
    sms = 2
    email = 4


class AuthResult(Enum):
    """Result of an authentication attempt."""

    SUCCESS = "success"
    MFA_REQUIRED = "mfa_required"
    ERROR = "error"


ACCEPT_HTML = {"Accept": "text/html,application/xhtml+xml,application/xml"}
ACCEPT_JSON = {"Accept": "application/json", "charset": "utf-8"}
ACCEPT_JSONAPI = {"Accept": "application/vnd.api+json", "charset": "utf-8"}
CONTENT_FORM = {"Content-Type": "application/x-www-form-urlencoded", "charset": "utf-8"}


def _build_headers(
    accept: dict[str, str] | None = None,
    ajax_key: str | None = None,
    referer: str = REFERER,
) -> dict[str, str]:
    headers: dict[str, str] = {
        "User-Agent": USER_AGENT,
        "Referer": referer,
        "Connection": "keep-alive",
    }
    if accept:
        headers.update(accept)
    if ajax_key:
        headers["Ajaxrequestuniquekey"] = ajax_key
    return headers


class CameraInventoryResponseError(ValueError):
    """Unrecognized inventory JSON, with value-free diagnostic metadata."""

    def __init__(self, reason: str, shape: dict) -> None:
        """Keep only a fixed reason and structural metadata, never the body."""
        super().__init__(f"Invalid camera inventory response ({reason})")
        self.reason = reason
        self.shape = dict(shape)


class CameraInventoryNotProvided(CameraInventoryResponseError):
    """Successful optional endpoint response without an inventory representation."""

    def __str__(self) -> str:
        """Do not describe an omitted optional collection as malformed."""
        return "Camera inventory was not provided"


# Alarm.com web client, VideoSourceError.ts and video-source.ts.
# Only expose known live-video labels. The provider may add codes over time.
LIVE_VIDEO_ERRORS = {
    1: "device_not_found",
    2: "device_not_connected",
    3: "live_stream_connection_failed",
    4: "stream_disconnected",
    5: "live_stream_timeout",
    6: "no_permissions",
    14: "stream_not_available",
    17: "webrtc_ice_negotiation_failed",
    19: "autoplay_failed",
    20: "stun_reconnection_failed",
    24: "data_usage_critical",
}


def summarize_website_stream(body: Any) -> dict[str, Any]:
    """Return a log-safe summary of a website live-video document."""
    if not isinstance(body, dict):
        return {"document": type(body).__name__}
    raw_data = body.get("data")
    data = raw_data if isinstance(raw_data, dict) else {}
    raw_attrs = data.get("attributes")
    attrs = raw_attrs if isinstance(raw_attrs, dict) else {}
    included = [
        item.get("type")
        for item in body.get("included") or []
        if isinstance(item, dict) and item.get("type")
    ]
    return {
        "has_attributes": bool(attrs),
        "attribute_keys": sorted(str(key) for key in attrs),
        "isMjpeg": attrs.get("isMjpeg"),
        "has_janus_gateway": bool(attrs.get("janusGatewayUrl")),
        "has_janus_token": bool(attrs.get("janusToken")),
        "errorEnum": attrs.get("errorEnum"),
        "included_types": included,
    }


def live_video_error(code: Any) -> str:
    """Describe an empty stream without inferring a cause from a missing code."""
    if type(code) is not int or code == 0:
        return "no_supported_stream"
    return LIVE_VIDEO_ERRORS.get(code, "unknown_video_error")


class AlarmCameraSession:
    """Manages an authenticated Alarm.com HTTP session for camera/WebRTC access."""

    def __init__(
        self,
        username: str,
        password: str | None = None,
        *,
        cookie_jar: aiohttp.CookieJar | None = None,
        session: aiohttp.ClientSession | None = None,
        ajax_key: str | None = None,
        mfa_cookie: str | None = None,
        identity_id: str | None = None,
        _owns_session: bool = True,
        telus: bool = False,
        bridge: AlarmBridge | None = None,
    ) -> None:
        self.username = username
        self.password = password
        self.ajax_key = ajax_key
        self.mfa_cookie = mfa_cookie
        self.identity_id = identity_id
        self._owns_session = _owns_session
        self._bridge = bridge
        self.telus = telus
        self.base_url = TELUS_URL_BASE if telus else URL_BASE
        self.api_url = self.base_url + "web/api/"

        self.cookie_jar = cookie_jar or aiohttp.CookieJar(unsafe=True)
        self.session = session or aiohttp.ClientSession(cookie_jar=self.cookie_jar)

        # Guards concurrent re-login. All camera entities on a config entry share one
        # AlarmCameraSession, and each schedules its own independent 30-minute token
        # refresh timer starting at entity setup, so their timers fire in near-lockstep.
        # When the shared session's auth ages out, every camera hits 401/403 at once and,
        # without this, each independently calls login() on the same session - producing
        # N simultaneous real logins against Alarm.com every refresh interval. This mirrors
        # the AlarmBridge single-flight fix in _pyalarmdotcomajax/__init__.py.
        self._login_lock = asyncio.Lock()
        self._login_generation = 0
        self.camera_identity_checks = 0
        self.stream_failures: dict[str, str] = {}
        self._replacement_session: AlarmCameraSession | None = None
        # Concurrent platform setup shares one successful camera inventory.
        self._camera_list_lock = asyncio.Lock()
        self._camera_list_cache: list[dict] | None = None
        self._mobile_client: MobileVideoClient | None = None
        self._mobile_streams: dict[str, dict] = {}
        self._mobile_retry_after: dict[str, float] = {}
        self._native_relays: dict[str, NativeH264Relay] = {}
        self._camera_list_cached_at = 0.0
        self.camera_inventory_complete = False
        self._camera_list_failure: CameraInventoryResponseError | None = None
        self._camera_list_failed_at = 0.0

    @property
    def session_generation(self) -> int:
        """
        Return the current login generation.

        Callers should snapshot this before a request that might fail with 401/403,
        then pass the snapshot to ensure_login() on failure. This lets a caller that
        queues on the login lock discover the session was already repaired by another
        concurrent caller while it waited, and skip a redundant login.
        """
        return self._login_generation

    async def ensure_login(self, prior_generation: int) -> None:
        """
        Repair the session by logging in, unless another caller already has.

        See session_generation for the expected snapshot-then-repair usage pattern.
        """
        if self._bridge is not None:
            await self.repair_shared_session(prior_generation)
            return
        async with self._login_lock:
            if prior_generation == self._login_generation:
                await self.login()
                self._login_generation += 1
            else:
                _LOGGER.debug(
                    "Session already repaired by another caller; skipping login."
                )

    async def repair_shared_session(self, prior_generation: int) -> AlarmCameraSession:
        """
        Check shared account auth before treating a camera rejection as expiry.

        A camera 403 can mean insufficient camera permissions while the account
        session is still valid. The bridge's identity read already coordinates
        genuine account-session recovery with other callers. Keep its session
        and keep-alive lifecycle instead of creating an independent login.

        Sessions supplied without a bridge retain the legacy fallback.
        """
        async with self._login_lock:
            if self._bridge is not None:
                if prior_generation == self._login_generation:
                    self.camera_identity_checks += 1
                    await self._bridge.get(path="identities/", id=None)
                    self._sync_bridge_session()
                    self._login_generation += 1
                return self

            if prior_generation == self._login_generation:
                _LOGGER.info(
                    "Shared camera session became stale, creating independent session."
                )
                replacement = AlarmCameraSession(
                    username=self.username,
                    password=self.password,
                    mfa_cookie=self.mfa_cookie,
                    telus=self.telus,
                )
                await replacement.login()
                self._replacement_session = replacement
                self._login_generation += 1
            else:
                _LOGGER.debug(
                    "Independent session already created by another camera; reusing it."
                )
        if self._replacement_session is None:
            raise RuntimeError(
                "repair_shared_session: no replacement session available after repair"
            )
        return self._replacement_session

    @property
    def owns_session(self) -> bool:
        """
        Return whether this instance created its own aiohttp session.

        True unless a session was passed in externally (e.g. reusing the
        vendored library's own session) - determines whether close() should
        actually close the underlying session, and whether a fresh login is
        needed versus reusing credentials already established elsewhere.
        """
        return self._owns_session

    @classmethod
    def from_alarm_bridge(
        cls,
        bridge: AlarmBridge,
        username: str,
        password: str,
        mfa_cookie: str | None = None,
    ) -> AlarmCameraSession:
        """Create a camera session that reuses the pyalarmdotcomajax HTTP session."""

        session_candidates = [
            lambda b: getattr(b, "_websession", None),
            lambda b: getattr(b, "_session", None),
            lambda b: getattr(b, "_http_session", None),
            lambda b: getattr(getattr(b, "_auth_controller", None), "_session", None),
            lambda b: getattr(getattr(b, "_auth_controller", None), "_http_session", None),
            lambda b: getattr(b, "_client", None),
        ]

        ajax_key_candidates = [
            lambda b: getattr(b, "ajax_key", None),
            lambda b: getattr(b, "_ajax_key", None),
            lambda b: getattr(b, "_afg", None),
            lambda b: getattr(getattr(b, "_auth_controller", None), "_ajax_key", None),
            lambda b: getattr(getattr(b, "_auth_controller", None), "_afg", None),
        ]

        mfa_candidates = [
            lambda b: getattr(getattr(b, "_auth_controller", None), "mfa_cookie", None),
        ]

        extracted_session: aiohttp.ClientSession | None = None
        extracted_ajax_key: str | None = None
        extracted_mfa_cookie: str | None = None

        for fn in session_candidates:
            try:
                val = fn(bridge)
                if isinstance(val, aiohttp.ClientSession) and not val.closed:
                    extracted_session = val
                    _LOGGER.debug(
                        "Camera session: reusing pyalarmdotcomajax internal session."
                    )
                    break
            except Exception as err:
                _LOGGER.debug("Camera session: session candidate %s failed: %s", fn, err)
                continue

        for fn in ajax_key_candidates:
            try:
                val = fn(bridge)
                if isinstance(val, str) and val:
                    extracted_ajax_key = val
                    _LOGGER.debug("Camera session: reusing pyalarmdotcomajax ajax key.")
                    break
            except Exception as err:
                _LOGGER.debug("Camera session: ajax key candidate %s failed: %s", fn, err)
                continue

        for fn in mfa_candidates:
            try:
                val = fn(bridge)
                if isinstance(val, str) and val:
                    extracted_mfa_cookie = val
                    break
            except Exception as err:
                _LOGGER.debug("Camera session: MFA cookie candidate %s failed: %s", fn, err)
                continue

        if extracted_session is not None:
            return cls(
                username=username,
                password=password,
                session=extracted_session,
                ajax_key=extracted_ajax_key,
                mfa_cookie=extracted_mfa_cookie or mfa_cookie,
                _owns_session=False,
                telus=getattr(bridge, "telus", False) is True,
                bridge=bridge,
            )

        _LOGGER.warning(
            "Camera session: could not extract session from pyalarmdotcomajax "
            "(library internals may have changed). Falling back to independent login."
        )
        return cls(username=username, password=password, mfa_cookie=mfa_cookie, telus=getattr(bridge, "telus", False) is True)

    @property
    def session_data(self) -> dict:
        """Return session state dict for persistence."""
        return {
            "ajax_key": self.ajax_key,
            "mfa_cookie": self.mfa_cookie,
            "identity_id": self.identity_id,
        }

    def _extra_cookies(self) -> dict[str, str]:
        """Inject MFA cookie explicitly when needed."""
        return {MFA_COOKIE_KEY: self.mfa_cookie} if self.mfa_cookie else {}

    def _sync_bridge_session(self) -> None:
        """Follow the owning bridge when it replaces its session or auth state."""
        if self._bridge is None:
            return
        session = getattr(self._bridge, "_websession", None)
        if isinstance(session, aiohttp.ClientSession) and not session.closed:
            self.session = session
        if isinstance(key := getattr(self._bridge, "ajax_key", None), str) and key:
            self.ajax_key = key
        auth = getattr(self._bridge, "auth_controller", None)
        if isinstance(mfa := getattr(auth, "mfa_cookie", None), str) and mfa:
            self.mfa_cookie = mfa
        # A camera response can rotate the shared cookie before the bridge has
        # observed it. Never overwrite that newer cookie with its copied value.
        if (cookie := self.session.cookie_jar.filter_cookies(URL(self.api_url)).get(MFA_COOKIE_KEY)) and cookie.value:
            self.mfa_cookie = cookie.value

    def _sync_ajax_key(self, url: str) -> None:
        """Use the current anti-forgery cookie before sending an API request."""
        self._sync_bridge_session()
        # The main bridge can renew our shared session between camera requests.
        # Its cookie jar changes, but the key copied at camera setup does not.
        # Sending the old header can cause a 403 and an unnecessary camera login.
        if (afg := self.session.cookie_jar.filter_cookies(URL(url)).get("afg")) and afg.value:
            self.ajax_key = afg.value

    def _extract_cookies(
        self, resp: aiohttp.ClientResponse, *, session: aiohttp.ClientSession | None = None
    ) -> None:
        """Synchronize response cookies with the owner, ignoring retired sessions."""
        request_session = self.session if session is None else session
        if request_session is not self.session:
            return
        if self._bridge is not None and getattr(self._bridge, "_websession", None) is not request_session:
            return
        jar = request_session.cookie_jar.filter_cookies(URL(self.api_url))
        afg = resp.cookies.get("afg") or jar.get("afg")
        if afg and isinstance(afg.value, str) and afg.value:
            self.ajax_key = afg.value
            if self._bridge is not None:
                self._bridge.ajax_key = afg.value

        mfa = resp.cookies.get(MFA_COOKIE_KEY) or jar.get(MFA_COOKIE_KEY)
        if mfa and isinstance(mfa.value, str) and mfa.value:
            self.mfa_cookie = mfa.value
            if self._bridge is not None:
                self._bridge.auth_controller.mfa_cookie = mfa.value

    async def get(
        self,
        url: str,
        *,
        accept: dict[str, str] | None = None,
        use_ajax: bool = True,
    ) -> aiohttp.ClientResponse:
        """
        Perform an authenticated GET request against the Alarm.com API.

        Public because camera.py (a sibling module, not just internal callers)
        also needs this for fetching snapshot images - it was never actually
        private in practice, just named as if it were.
        """
        if use_ajax:
            self._sync_ajax_key(url)
        request_session = self.session
        resp = await request_session.get(
            url,
            headers=_build_headers(
                accept or ACCEPT_JSONAPI,
                self.ajax_key if use_ajax else None,
                f"{self.base_url}web/system/home",
            ),
            cookies=self._extra_cookies(),
            allow_redirects=True,
        )
        self._extract_cookies(resp, session=request_session)
        resp.raise_for_status()
        return resp

    async def _post(
        self,
        url: str,
        *,
        accept: dict[str, str] | None = None,
        use_ajax: bool = True,
        data: dict | None = None,
        json_body: dict | None = None,
    ) -> aiohttp.ClientResponse:
        if use_ajax:
            self._sync_ajax_key(url)
        kwargs: dict = {
            "headers": _build_headers(
                accept or ACCEPT_JSONAPI,
                self.ajax_key if use_ajax else None,
                f"{self.base_url}web/system/home",
            ),
            "cookies": self._extra_cookies(),
            "allow_redirects": True,
        }
        if data is not None:
            kwargs["data"] = data
        if json_body is not None:
            kwargs["json"] = json_body

        request_session = self.session
        resp = await request_session.post(url, **kwargs)
        self._extract_cookies(resp, session=request_session)
        resp.raise_for_status()
        return resp

    async def login(self) -> AuthResult:
        """Perform full scraper login."""
        if not self.password:
            raise ValueError("Password required for independent login")

        if self.telus:

            bridge = AlarmBridge(self.username, self.password, telus=True, session_factory=lambda: self.session)
            await bridge.login()
            self.ajax_key = bridge.ajax_key
            return AuthResult.SUCCESS

        _LOGGER.debug("Loading login page...")
        resp = await self.get(f"{URL_BASE}login", accept=ACCEPT_HTML, use_ajax=False)
        html = await resp.text()
        soup = BeautifulSoup(html, "html.parser")

        fields: dict[str, str] = {}
        for fid in (
            VIEWSTATE_FIELD,
            VIEWSTATEGENERATOR_FIELD,
            EVENTVALIDATION_FIELD,
            PREVIOUSPAGE_FIELD,
        ):
            el = soup.select_one(f"#{fid}")
            if el is None:
                raise RuntimeError(f"Could not find #{fid} in login page HTML")
            fields[fid] = str(el.attrs.get("value", ""))

        _LOGGER.debug("Submitting credentials...")
        resp = await self._post(
            f"{URL_BASE}web/Default.aspx",
            accept=CONTENT_FORM,
            use_ajax=True,
            data={
                "ctl00$ContentPlaceHolder1$loginform$txtUserName": self.username,
                "txtPassword": self.password,
                VIEWSTATE_FIELD: fields[VIEWSTATE_FIELD],
                VIEWSTATEGENERATOR_FIELD: fields[VIEWSTATEGENERATOR_FIELD],
                EVENTVALIDATION_FIELD: fields[EVENTVALIDATION_FIELD],
                PREVIOUSPAGE_FIELD: fields[PREVIOUSPAGE_FIELD],
                "__EVENTTARGET": "",
                "__EVENTARGUMENT": "",
                "__VIEWSTATEENCRYPTED": "",
                "IsFromNewSite": "1",
            },
        )

        url_str = str(resp.url)
        if "m=login_fail" in url_str:
            raise RuntimeError("Login failed, bad username or password.")
        if "m=LockedOut" in url_str:
            raise RuntimeError("Account is locked out.")

        await self._load_identity()
        return await self._check_mfa()

    async def _load_identity(self) -> None:
        _LOGGER.debug("Loading user identity...")
        resp = await self.get(f"{self.api_url}identities")
        body = await resp.json()
        data = body.get("data")

        if isinstance(data, list) and data:
            self.identity_id = data[0]["id"]
        elif isinstance(data, dict):
            self.identity_id = data["id"]
        else:
            raise RuntimeError("No identity data returned")

    async def _check_mfa(self) -> AuthResult:
        """Check MFA requirement."""
        _LOGGER.debug("Checking MFA requirements...")
        resp = await self.get(f"{self.api_url}{TWO_FACTOR_PATH}/{self.identity_id}")
        body = await resp.json()
        attrs = body.get("data", {}).get("attributes", {})

        enabled_mask: int = attrs.get("enabledTwoFactorTypes", 0) or 0
        device_trusted: bool = attrs.get("isCurrentDeviceTrusted", False)

        if enabled_mask == 0 or device_trusted:
            _LOGGER.info("MFA not required (trusted device).")
            return AuthResult.SUCCESS

        _LOGGER.warning(
            "MFA required on camera session but no interactive "
            "prompt is available. This should not happen if the main integration "
            "has already trusted this device. Camera may be unavailable until "
            "the device is trusted via the main integration's re-auth flow."
        )
        self._pending_mfa_type = None
        return AuthResult.MFA_REQUIRED

    async def get_camera_list(self) -> list[dict]:
        """Share a short-lived, validated camera inventory across platforms."""
        async with self._camera_list_lock:
            # Cache only successful results, including a genuinely empty list.
            if self._camera_list_cache is not None and monotonic() - self._camera_list_cached_at < 30:
                return [dict(camera) for camera in self._camera_list_cache]
            if self._camera_list_failure is not None and monotonic() - self._camera_list_failed_at < 30:
                error = self._camera_list_failure
                raise type(error)(error.reason, error.shape)
            generation = self.session_generation
            self.camera_inventory_complete = False
            try:
                try:
                    cameras = await self._fetch_camera_list()
                except aiohttp.ClientResponseError as err:
                    if err.status not in (401, 403):
                        raise
                    await self.ensure_login(generation)
                    cameras = await self._fetch_camera_list()
            except CameraInventoryResponseError as err:
                self._camera_list_failure = type(err)(err.reason, err.shape)
                self._camera_list_failed_at = monotonic()
                if isinstance(err, CameraInventoryNotProvided) and not self._camera_list_cache:
                    _LOGGER.debug("Optional camera inventory was not provided; existing entities are preserved.")
                else:
                    _LOGGER.warning(
                        "Camera inventory unavailable (%s); discovery consumers share this result for 30 seconds. "
                        "Existing camera entities are preserved; response values are omitted.",
                        err.reason,
                    )
                raise
            self.camera_inventory_complete = True
            self._camera_list_failure = None
            self._camera_list_cache = cameras
            self._camera_list_cached_at = monotonic()
            return [dict(camera) for camera in cameras]

    async def _fetch_camera_list(self) -> list[dict]:
        """Read the complete inventory; malformed responses are not empty inventories."""
        resp = await self.get(f"{self.api_url}video/devices/cameras")
        try:
            body = {} if resp.status == 204 else await resp.json()
        finally:
            resp.release()
        shape = {
            "http_status": resp.status,
            "json_type": type(body).__name__,
            "field_count": len(body) if isinstance(body, dict) else None,
            "data_present": isinstance(body, dict) and "data" in body,
            "errors_present": isinstance(body, dict) and "errors" in body,
        }
        if not isinstance(body, dict):
            raise CameraInventoryResponseError("invalid_document", shape)
        errors = body.get("errors")
        error = body.get("error")
        if (errors or (errors is not None and not isinstance(errors, list))
                or (error is not None and error is not False)
                or ("success" in body and body["success"] is not True)):
            raise CameraInventoryResponseError("error_document", shape)
        if "data" not in body:
            # Omission is not evidence of an empty camera inventory. Accept only
            # a successful empty/metadata-only envelope as "not provided";
            # preserve known entities and keep arbitrary/error documents visible.
            # No-video accounts may return included + meta, with no primary data.
            # The included resources never establish an authoritative camera list.
            metadata_keys = {"meta", "links", "jsonapi"}
            if (200 <= resp.status < 300
                    and body.keys() <= metadata_keys | {"included", "errors", "error", "success"}
                    and all(isinstance(body[key], dict) for key in metadata_keys & body.keys())
                    and ("included" not in body or (isinstance(body["included"], list)
                         and all(isinstance(item, dict) for item in body["included"])))):
                raise CameraInventoryNotProvided("collection_omitted", shape)
            raise CameraInventoryResponseError("missing_data", shape)
        data = body["data"]
        if isinstance(data, dict):
            data = [data]
        if not isinstance(data, list):
            raise CameraInventoryResponseError("invalid_data_type", shape)
        cameras: list[dict] = []
        for cam in data:
            if (not isinstance(cam, dict) or not cam.get("id")
                    or isinstance(cam["id"], bool) or not isinstance(cam["id"], (str, int))
                    or not isinstance(cam.get("attributes"), dict)):
                raise CameraInventoryResponseError("incomplete_item", shape)
            # The JSON:API resource ID is authoritative.
            cameras.append({**cam["attributes"], "id": str(cam["id"])})
        return cameras

    async def get_snapshot_url(self, camera_id: str) -> str | None:
        """Request an ephemeral image URL, keeping it out of logs and HA state."""
        resp = await self.get(f"{self.api_url}video/snapshots/{camera_id}")
        try:
            body = await resp.json()
        finally:
            resp.release()
        if not isinstance(body, dict) or not isinstance(body.get("data"), dict):
            return None
        attributes = body["data"].get("attributes")
        if not isinstance(attributes, dict) or attributes.get("error"):
            return None
        url = attributes.get("url")
        return url if isinstance(url, str) and url else None

    async def _get_stream_document(self, camera_id: str) -> Any:
        """Read stream metadata and release the authenticated API response."""
        resp = await self.get(
            f"{self.api_url}video/videoSources/liveVideoHighestResSources/{camera_id}"
        )
        try:
            return await resp.json()
        finally:
            resp.release()

    async def get_mjpeg_url(self, camera_id: str) -> URL | None:
        """Get a fresh validated web proxy URL, without caching signed credentials."""
        body = await self._get_stream_document(camera_id)
        data = body.get("data") if isinstance(body, dict) else None
        attrs = data.get("attributes") if isinstance(data, dict) else None
        if not isinstance(attrs, dict) or attrs.get("isMjpeg") is not True:
            return None
        return validated_mjpeg_url(attrs.get("proxyUrl"))

    async def get_stream_info(self, camera_id: str, *, preferred_transport: str = "endToEnd", allow_mobile: bool = False, allow_native: bool = False) -> dict | None:
        """
        Fetch WebRTC config for a camera.

        Important: do not swallow ClientResponseError here.
        camera.py needs 401/403 to bubble up so it can retry auth.
        """
        # Do not let an earlier unsupported result mask a later auth/offline failure.
        self.stream_failures.pop(camera_id, None)
        try:
            body = await self._get_stream_document(camera_id)
        except aiohttp.ClientResponseError as err:
            if err.status in (401, 403):
                raise
            _LOGGER.warning(
                "Website live stream request failed for camera %s (HTTP %s)",
                camera_id,
                err.status,
            )
            raise
        except Exception as err:
            _LOGGER.warning(
                "Website live stream request failed for camera %s (%s)",
                camera_id,
                type(err).__name__,
            )
            raise

        # Stream responses contain short-lived authentication secrets. Never
        # emit raw responses, even when DEBUG logging is explicitly enabled.
        if _RAW_RESPONSE_LOGGER.isEnabledFor(logging.INFO):
            _RAW_RESPONSE_LOGGER.info(
                "get_stream_info response received for camera %s",
                camera_id,
            )

        self.stream_failures.pop(camera_id, None)
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, dict) or not isinstance(data.get("attributes"), dict):
            _LOGGER.warning(
                "Website live stream for camera %s has no attributes: %s",
                camera_id,
                summarize_website_stream(body),
            )
            mobile = await self.get_mobile_stream_info(camera_id, **({"allow_native": True} if allow_native else {})) if allow_mobile else None
            if mobile is not None:
                return mobile
            self.stream_failures[camera_id] = "missing_stream_attributes"
            return None
        top_attrs = data["attributes"]
        if top_attrs.get("isMjpeg") is True and validated_mjpeg_url(top_attrs.get("proxyUrl")) is not None:
            # The signed URL stays server-side and is refreshed for each viewer.
            return {"streamType": "mjpeg"}
        ice_servers_s = top_attrs.get("iceServers")

        try:
            ice_servers = json.loads(ice_servers_s) if isinstance(ice_servers_s, str) else ice_servers_s
            if not isinstance(ice_servers, list):
                ice_servers = []
        except Exception as err:
            _LOGGER.warning(
                "Failed to parse iceServers for camera %s: %s",
                camera_id,
                err,
            )
            ice_servers = []

        included = [item for item in body.get("included") or [] if isinstance(item, dict)
                    and isinstance(item.get("attributes"), dict)]

        # Preserve the pre-2026.11.06 transport by default (#177), while letting
        # accounts affected by #172 prefer Janus without editing source files.
        end_to_end = next((item for item in included
                           if item.get("type") == "video/videoSources/endToEndWebrtcConnectionInfo"
                           and all(item["attributes"].get(key) for key in (
                               "cameraAuthToken", "signallingServerUrl", "signallingServerToken"
                           ))), None)
        has_janus = bool(top_attrs.get("janusGatewayUrl") and top_attrs.get("janusToken"))
        if end_to_end is not None and (preferred_transport != "janus" or not has_janus):
            config = dict(end_to_end.get("attributes", {}))
            config["iceServers"] = ice_servers
            config["streamType"] = "endToEnd"
            return config

        if top_attrs.get("janusGatewayUrl") and top_attrs.get("janusToken"):
            # Find the HD stream mountpoint ID from the quality message included items.
            # Alarm.com includes webrtcStreamQualityMessage entries with a streamID field;
            # the HD entry (id suffix "-Hd") carries the Janus mountpoint ID.
            janus_stream_id: int | None = None
            camera_id_hd = f"{camera_id}-Hd"
            for inc in included:
                if (
                    inc.get("type") == "video/videoSources/webrtcStreamQualityMessage"
                    and inc.get("id") == camera_id_hd
                ):
                    janus_stream_id = inc.get("attributes", {}).get("streamID")
                    break
            # Fall back to SD if HD not found
            if janus_stream_id is None:
                camera_id_sd = f"{camera_id}-Sd"
                for inc in included:
                    if (
                        inc.get("type") == "video/videoSources/webrtcStreamQualityMessage"
                        and inc.get("id") == camera_id_sd
                    ):
                        janus_stream_id = inc.get("attributes", {}).get("streamID")
                        break

            # Last resort: parse the numeric suffix from the camera ID itself.
            # e.g. "110353471-2048" → 2048. This is used for cameras that don't
            # include quality message entries in their API response.
            if janus_stream_id is None:
                try:
                    janus_stream_id = int(camera_id.rsplit("-", 1)[-1])
                    _LOGGER.debug(
                        "Derived Janus stream ID %s from camera ID suffix for camera %s",
                        janus_stream_id,
                        camera_id,
                    )
                except (ValueError, IndexError):
                    pass

            config = {
                "streamType": "janus",
                "janusGatewayUrl": top_attrs["janusGatewayUrl"],
                "janusToken": top_attrs["janusToken"],
                "janusStreamId": janus_stream_id,
                "proxyUrl": top_attrs.get("proxyUrl"),
                "iceServers": ice_servers,
            }
            timeout = top_attrs.get("proxyStreamTimeoutTime")
            if type(timeout) is int and 0 < timeout <= 900:
                config["proxyStreamTimeoutTime"] = timeout
            _LOGGER.debug(
                "Found Janus proxy WebRTC config for camera %s (streamId=%s)",
                camera_id,
                janus_stream_id,
            )
            return config

        _LOGGER.warning(
            "Website live stream for camera %s has no playable WebRTC, Janus, or MJPEG source: %s",
            camera_id,
            summarize_website_stream(body),
        )
        if top_attrs.get("errorEnum") in (2, "2"):
            self.stream_failures[camera_id] = "device_not_connected"
            return None
        mobile = await self.get_mobile_stream_info(camera_id, **({"allow_native": True} if allow_native else {})) if allow_mobile else None
        if mobile is not None:
            return mobile
        self.stream_failures[camera_id] = (
            "mobile_opt_in_available"
            if not allow_mobile and top_attrs.get("errorEnum") == 0
            else live_video_error(top_attrs.get("errorEnum"))
        )
        _LOGGER.debug("No supported video configuration (%s).", self.stream_failures[camera_id])
        return None

    def _camera_is_doorbell(self, camera_id: str) -> bool:
        for camera in self._camera_list_cache or []:
            if str(camera.get("id")) == str(camera_id):
                return camera.get("isDoorbellCamera") is True
        return True

    async def get_mobile_stream_info(self, camera_id: str, *, allow_native: bool = False) -> dict | None:
        """Fetch the APK GetLiveVideoStream source when the website document is empty."""
        if monotonic() < self._mobile_retry_after.get(camera_id, 0):
            return None
        if self._mobile_client is None:
            self._mobile_client = MobileVideoClient(self)
        doorbell = self._camera_is_doorbell(camera_id)
        try:
            parsed = await self._mobile_client.get_live_video_stream(
                camera_id, doorbell=doorbell
            )
        except Exception as err:
            self._mobile_retry_after[camera_id] = monotonic() + 300
            _LOGGER.warning(
                "Mobile live stream request failed for camera %s (%s)",
                camera_id,
                type(err).__name__,
            )
            return None
        self._mobile_streams[camera_id] = {"doorbell": doorbell}
        summary = summarize_live_video_stream(parsed)
        endpoint = first_playable_endpoint(parsed) if allow_native else first_webrtc_endpoint(parsed)
        if endpoint is None:
            self._mobile_retry_after[camera_id] = monotonic() + 300
            self.stream_failures[camera_id] = "mobile_no_playable_endpoint"
            _LOGGER.warning(
                "Mobile live stream for camera %s returned no playable endpoint: %s",
                camera_id,
                summary,
            )
            return None
        if endpoint.get("type") == "webrtc":
            return webrtc_config_from_mobile(endpoint)
        relay = NativeH264Relay()
        try:
            previous = self._native_relays.pop(camera_id, None)
            if previous is not None:
                await previous.stop()
            if endpoint["type"] == "srtp":
                await relay.start_srtp(endpoint)
            else:
                await relay.start_rtsp(endpoint["rtspurl"])
        except Exception as err:
            await relay.stop()
            await self.stop_mobile_stream(camera_id)
            self._mobile_retry_after[camera_id] = monotonic() + 300
            self.stream_failures[camera_id] = "mobile_native_relay_failed"
            _LOGGER.warning("Mobile native relay failed (%s)", type(err).__name__)
            return None
        self._native_relays[camera_id] = relay
        return {"streamType": "nativeH264"}

    def get_native_stream_url(self, camera_id: str) -> str | None:
        """Return a private local source, never the provider's URL."""
        relay = self._native_relays.get(camera_id)
        return relay.url if relay is not None else None

    async def stop_mobile_stream(self, camera_id: str) -> None:
        """Stop a mobile live stream started for this camera."""
        relay = self._native_relays.pop(camera_id, None)
        if relay is not None:
            await relay.stop()
        info = self._mobile_streams.pop(camera_id, None) or {}
        if self._mobile_client is not None and info:
            await self._mobile_client.end_live_stream(
                camera_id, doorbell=bool(info.get("doorbell", True))
            )

    async def close(self) -> None:
        """Close the HTTP session only if we own it."""
        for camera_id in list(self._mobile_streams):
            await self.stop_mobile_stream(camera_id)
        if self._owns_session and self.session and not self.session.closed:
            await self.session.close()
