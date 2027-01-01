"""Camera platform for Alarm.com (WebRTC and legacy MJPEG)."""
from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from time import monotonic
from typing import TYPE_CHECKING, Any

import aiohttp
from aiohttp import web
from aiohttp.helpers import parse_mimetype
from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_time_interval
from yarl import URL

from .camera_api import CameraInventoryResponseError
from .const import (
    CONF_CAMERA_MOBILE_LIVE_VIEW,
    CONF_CAMERA_ON_DEMAND,
    CONF_CAMERA_STREAM_TRANSPORT,
    CONF_CAMERA_TOKEN_REFRESH_INTERVAL,
    CONF_OPTIONS_DEFAULT,
    DOMAIN,
    is_vdb105_camera,
)

if TYPE_CHECKING:
    from .camera_api import AlarmCameraSession

# Entities are updated via push (websocket events), not per-entity polling -
# PARALLEL_UPDATES has no effect on update frequency here, but setting it
# to 0 is still the correct, explicit signal for a push-based integration.
PARALLEL_UPDATES = 0

_LOGGER = logging.getLogger(__name__)



async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Alarm.com cameras from a config entry."""
    camera_session: AlarmCameraSession | None = entry.runtime_data.camera_session

    if camera_session is None:
        _LOGGER.debug(
            "No camera session available for entry %s, skipping camera setup.",
            entry.entry_id,
        )
        return

    try:
        cameras = await camera_session.get_camera_list()
    except CameraInventoryResponseError:
        # The shared inventory reports this once; do not repeat it per platform.
        return
    except Exception as err:
        # Discovery and the bounded authentication retry are shared with the
        # detection and event platforms. Never log server response contents.
        _LOGGER.warning("Camera list fetch failed (%s); skipping camera setup.", type(err).__name__)
        return

    if not cameras:
        _LOGGER.debug("No cameras found for entry %s, skipping camera setup.", entry.entry_id)
        return

    # User-configurable via the options flow (#93); the entry reloads on change.
    refresh_interval = timedelta(
        minutes=entry.options.get(
            CONF_CAMERA_TOKEN_REFRESH_INTERVAL,
            CONF_OPTIONS_DEFAULT[CONF_CAMERA_TOKEN_REFRESH_INTERVAL],
        )
    )

    async_add_entities(
        [
            AlarmDotComCamera(
                camera_session, cam, entry.entry_id, refresh_interval,
                source_number=source_number,
                on_demand=entry.options.get(CONF_CAMERA_ON_DEMAND, False) is True,
                mobile_live_view=(
                    is_vdb105_camera(cam)
                    and isinstance(entry.options.get(CONF_CAMERA_MOBILE_LIVE_VIEW, []), list)
                    and str(cam["id"]) in entry.options.get(CONF_CAMERA_MOBILE_LIVE_VIEW, [])
                ),
                preferred_transport=str(entry.options.get(CONF_CAMERA_STREAM_TRANSPORT, "endToEnd")),
            )
            for source_number, cam in enumerate(cameras, start=1)
        ]
    )


class AlarmDotComCamera(Camera):
    """Alarm.com WebRTC and MJPEG camera entity."""

    _attr_has_entity_name = False
    _attr_supported_features = CameraEntityFeature.ON_OFF

    def __init__(
        self,
        session: AlarmCameraSession,
        info: dict,
        entry_id: str,
        token_refresh_interval: timedelta,
        *,
        source_number: int = 1,
        preferred_transport: str = "endToEnd",
        on_demand: bool = False,
        mobile_live_view: bool = False,
    ) -> None:
        """Initialize the camera."""
        super().__init__()
        self._source_number = source_number
        self._session = session
        self._id = info["id"]
        self._name = info.get("description", self._id)
        self._entry_id = entry_id
        self._token_refresh_interval = token_refresh_interval
        self._preferred_transport = preferred_transport
        self._mobile_eligible = is_vdb105_camera(info)
        self._mobile_live_view = self._mobile_eligible and mobile_live_view
        if self._mobile_live_view:
            self._attr_supported_features |= CameraEntityFeature.STREAM
        self._on_demand = on_demand

        self._attr_unique_id = f"{entry_id}_camera_{self._id}"
        self._attr_name = self._name
        self._webrtc_config: dict | None = None
        self._mjpeg_available = False
        self._mjpeg_tasks: set[asyncio.Task] = set()
        self._last_mjpeg_viewer_refresh = float("-inf")
        self._stream_generation = 0
        self._turned_off = False
        self._empty_streams = 0
        self._retry_stream_after = 0.0
        self._last_empty_stream_warning: float | None = None
        self._remove_refresh: CALLBACK_TYPE | None = None

        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"camera_{self._id}")},
            name=self._name,
            manufacturer="Alarm.com",
            model=info.get("deviceModel"),
            sw_version=info.get("firmwareVersion"),
        )

        self._fetch_lock = asyncio.Lock()

    async def async_added_to_hass(self) -> None:
        """Start periodic token refresh when entity is added."""
        await super().async_added_to_hass()
        self.hass.data.setdefault(DOMAIN + '_camera_entities', {})[self.entity_id] = self

        await self._fetch_stream_info()

        if self._on_demand:
            return
        self._remove_refresh = async_track_time_interval(
            self.hass,
            self._async_refresh_tokens,
            self._token_refresh_interval,
        )

    async def async_will_remove_from_hass(self) -> None:
        """Cancel periodic refresh when entity is removed."""
        self._turned_off = True
        self._stream_generation += 1
        self._mjpeg_available = False
        self._webrtc_config = None
        if self._remove_refresh is not None:
            self._remove_refresh()
            self._remove_refresh = None
        await self._async_stop_mjpeg_streams()
        stop_mobile = getattr(self._session, "stop_mobile_stream", None)
        if callable(stop_mobile):
            result = stop_mobile(self._id)
            if asyncio.iscoroutine(result):
                await result
        self.hass.data.get(DOMAIN + '_camera_entities', {}).pop(self.entity_id, None)

    async def _async_refresh_tokens(self, _now: Any = None) -> None:
        """Back off repeated empty background requests. Browser opens always fetch."""
        if self._turned_off or monotonic() < self._retry_stream_after:
            return
        _LOGGER.debug("Refreshing WebRTC tokens for camera %s", self._id)
        await self._fetch_stream_info()

    async def _fetch_stream_info(self, *, viewer: bool = False, native: bool = False) -> None:
        """Fetch stream info from Alarm.com with one auth retry."""
        if self._fetch_lock.locked():
            _LOGGER.debug(
                "Waiting for token fetch already in progress for camera %s.",
                self._id,
            )
            # Share the in-flight result rather than returning stale credentials.
            async with self._fetch_lock:
                pass
            return

        async with self._fetch_lock:
            native_options: dict[str, Any] = {"allow_native": True} if native and viewer and self._mobile_live_view else {}
            stream_generation = self._stream_generation
            try:
                login_generation = self._session.session_generation
                config = await self._session.get_stream_info(self._id, preferred_transport=self._preferred_transport, allow_mobile=viewer and self._mobile_live_view, **native_options)

            except aiohttp.ClientResponseError as err:
                if stream_generation != self._stream_generation:
                    return
                if err.status in (401, 403):
                    _LOGGER.info(
                        "WebRTC auth failure for camera %s (HTTP %s), checking authentication.",
                        self._id,
                        err.status,
                    )
                    try:
                        if self._session.owns_session:
                            # self._fetch_lock only guards this one camera entity.
                            # All cameras on this config entry share one AlarmCameraSession,
                            # so ensure_login() (rather than login() directly) is required
                            # here: it lets concurrent cameras hitting this same 401/403 at
                            # the same moment collapse into a single real login instead of
                            # each independently re-authenticating.
                            await self._session.ensure_login(login_generation)
                        else:
                            # A camera rejection does not prove account expiry.
                            # Let the owning bridge check and repair shared auth;
                            # retain its session and keep-alive lifecycle.
                            self._session = await self._session.repair_shared_session(
                                login_generation
                            )

                        if stream_generation != self._stream_generation:
                            return
                        config = await self._session.get_stream_info(self._id, preferred_transport=self._preferred_transport, allow_mobile=viewer and self._mobile_live_view, **native_options)

                    except Exception as retry_err:
                        if stream_generation != self._stream_generation:
                            return
                        _LOGGER.error(
                            "WebRTC auth recovery failed for camera %s: %s",
                            self._id,
                            type(retry_err).__name__,
                        )
                        self._mjpeg_available = False
                        self._webrtc_config = None
                        self.async_write_ha_state()
                        return
                else:
                    _LOGGER.error(
                        "WebRTC token fetch failed for camera %s: HTTP %s",
                        self._id,
                        err.status,
                    )
                    self._mjpeg_available = False
                    self._webrtc_config = None
                    self.async_write_ha_state()
                    return

            except Exception as err:
                if stream_generation != self._stream_generation:
                    return
                _LOGGER.error(
                    "WebRTC token fetch error (%s)",
                    type(err).__name__,
                )
                self._mjpeg_available = False
                self._webrtc_config = None
                self.async_write_ha_state()
                return

            if stream_generation != self._stream_generation:
                if config and config.get("streamType") == "nativeH264":
                    await self._session.stop_mobile_stream(self._id)
                return
            self._mjpeg_available = bool(config and config.get("streamType") == "mjpeg")
            if not config:
                now = monotonic()
                self._empty_streams = min(5, self._empty_streams + 1)
                interval = self._token_refresh_interval.total_seconds()
                self._retry_stream_after = now + min(7200, interval * 2 ** (self._empty_streams - 1))
                if (self._last_empty_stream_warning is None
                        or now - self._last_empty_stream_warning >= 1800):
                    _LOGGER.warning(
                        "Empty stream info returned for camera source %s (%s). Background retry eligible in %.0f seconds. "
                        "Opening the Alarm.com WebRTC card requests fresh stream information.",
                        self._source_number,
                        getattr(self._session, "stream_failures", {}).get(self._id, "no_supported_stream"),
                        self._retry_stream_after - now,
                    )
                    self._last_empty_stream_warning = now
                self._mjpeg_available = False
                self._webrtc_config = None
            else:
                self._webrtc_config = None if self._mjpeg_available or config.get("streamType") == "nativeH264" else config
                self._empty_streams = 0
                self._retry_stream_after = 0.0
                self._last_empty_stream_warning = None
                _LOGGER.debug("WebRTC tokens refreshed for camera %s", self._id)

            self.async_write_ha_state()

    @property
    def is_on(self) -> bool:
        """Return true if a supported stream is available."""
        return (
            self._mjpeg_available
            or self._webrtc_config is not None
            or (self._mobile_live_view and bool(self._native_stream_url()))
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Never expose ephemeral stream credentials in HA state or recorder."""
        return {}

    @property
    def mobile_opt_in_required(self) -> bool:
        """Indicate a verified unsupported VDB105 website stream to the viewer."""
        return (
            self._mobile_eligible
            and not self._mobile_live_view
            and self._session.stream_failures.get(self._id) == "mobile_opt_in_available"
        )

    async def async_get_webrtc_config(self) -> dict | None:
        """
        Fetch current credentials for a new authorized browser session.

        Cached credentials may have expired or been consumed by a previous
        stream. Dashboard reconnects must not depend on the periodic refresh.
        Concurrent callers share a fetch already in progress for this camera.
        """
        if self._turned_off:
            return None
        await self._fetch_stream_info(viewer=True)
        return self._webrtc_config

    def _native_stream_url(self) -> str | None:
        getter = getattr(self._session, "get_native_stream_url", None)
        url = getter(self._id) if callable(getter) else None
        return url if isinstance(url, str) else None

    async def stream_source(self) -> str | None:
        """
        Return a native HA stream source.

        WebRTC uses the authenticated configuration command; legacy MJPEG
        uses handle_async_mjpeg_stream. Keep signed URLs out of native stream
        sources and frontend state.
        """
        if self._turned_off or not self._mobile_live_view:
            return None
        if url := self._native_stream_url():
            return url
        await self._fetch_stream_info(viewer=True, native=True)
        return self._native_stream_url()

    async def async_turn_on(self) -> None:
        """Enable the camera and fetch fresh stream metadata."""
        self._turned_off = False
        await self._fetch_stream_info()

    async def async_turn_off(self) -> None:
        """Disable the camera and close active MJPEG viewers."""
        self._turned_off = True
        self._stream_generation += 1
        self._mjpeg_available = False
        self._webrtc_config = None
        await self._async_stop_mjpeg_streams()
        stop_mobile = getattr(self._session, "stop_mobile_stream", None)
        if callable(stop_mobile):
            result = stop_mobile(self._id)
            if asyncio.iscoroutine(result):
                await result
        self.async_write_ha_state()

    async def _async_stop_mjpeg_streams(self) -> None:
        """Close active viewers and in-flight requests on turn-off or unload."""
        tasks = self._mjpeg_tasks - {asyncio.current_task()}
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _refresh_mjpeg_viewer_url(self, token: str, generation: int, *, failed: bool) -> None:
        """Invalidate an ended native stream through Camera's public token API."""
        if (self._turned_off or generation != self._stream_generation
                or self.hass is None or token != self.access_tokens[-1]):
            return
        now = monotonic()
        if failed and now - self._last_mjpeg_viewer_refresh < 30:
            return
        # Core uses this same token/state update pair for native camera URLs.
        # Old sibling closes retain their old token and cannot cascade updates.
        self._last_mjpeg_viewer_refresh = now
        self.async_update_token()
        self.async_write_ha_state()

    async def handle_async_mjpeg_stream(self, request: web.Request) -> web.StreamResponse | None:
        """Relay legacy MJPEG through HA without sharing account credentials."""
        if not self._mjpeg_available:
            return await super().handle_async_mjpeg_stream(request)
        task = asyncio.current_task()
        if task is None:
            return web.Response(status=503)
        self._mjpeg_tasks.add(task)
        request_token = request.query.get("token")
        native_token = request_token if isinstance(request_token, str) else self.access_tokens[-1]
        stream_generation = self._stream_generation
        failed = False
        response: web.StreamResponse | None = None
        try:
            generation = self._session.session_generation
            try:
                proxy = await self._session.get_mjpeg_url(self._id)
            except aiohttp.ClientResponseError as err:
                if err.status not in (401, 403):
                    raise
                if self._session.owns_session:
                    await self._session.ensure_login(generation)
                else:
                    self._session = await self._session.repair_shared_session(generation)
                proxy = await self._session.get_mjpeg_url(self._id)
            if proxy is None:
                return web.Response(status=502)
            # The signed web URL is sufficient. Mobile APK proxy POSTs use a
            # different protocol and must not be mixed into this GET request.
            async with aiohttp.ClientSession(
                cookie_jar=aiohttp.DummyCookieJar(),
                timeout=aiohttp.ClientTimeout(total=None, connect=15, sock_read=30),
                trust_env=False,
            ) as client, client.get(proxy, allow_redirects=False) as upstream:
                content_type = upstream.headers.get("Content-Type", "")
                boundary = parse_mimetype(content_type).parameters.get("boundary", "")
                if (upstream.status != 200 or upstream.content_type != "multipart/x-mixed-replace"
                        or not boundary or len(boundary) > 70
                        or any(ord(char) < 32 or ord(char) > 126 for char in boundary)):
                    return web.Response(status=502)
                relay = web.StreamResponse(headers={
                    "Content-Type": content_type, "Cache-Control": "no-store",
                })
                await relay.prepare(request)
                response = relay
                failed = True
                async for chunk in upstream.content.iter_chunked(16384):
                    try:
                        await response.write(chunk)
                    except (ConnectionResetError, BrokenPipeError):
                        failed = False
                        raise
                return response
        except asyncio.CancelledError:
            failed = False
            raise
        except Exception as err:
            # Exception messages may contain signed URLs. Once headers are
            # sent, terminate this response instead of trying to send a 502.
            _LOGGER.debug("MJPEG stream ended (%s)", type(err).__name__)
            if response is not None:
                response.force_close()
                return response
            return web.Response(status=502)
        finally:
            self._mjpeg_tasks.discard(task)
            if response is not None:
                self._refresh_mjpeg_viewer_url(native_token, stream_generation, failed=failed)

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        """Return a still snapshot image from the camera."""
        try:
            signed_url = await self._session.get_snapshot_url(self._id)
            if not signed_url:
                return None
            url = URL(signed_url)
            if url.scheme != "https" or not url.host or url.user is not None:
                return None

            # The signed URL belongs to a video host, not the authenticated API.
            # A separate cookie-free client prevents session cookies, MFA tokens,
            # and AJAX headers from being forwarded with the image request.
            async with aiohttp.ClientSession(
                cookie_jar=aiohttp.DummyCookieJar(),
                timeout=aiohttp.ClientTimeout(total=15),
            ) as image_session, image_session.get(url, allow_redirects=False) as response:
                response.raise_for_status()
                if response.status != 200 or not response.content_type.startswith("image/"):
                    return None
                # Bound the download and do not return HTML/JSON error pages
                # as a successful camera snapshot.
                chunks: list[bytes] = []
                size = 0
                async for chunk in response.content.iter_chunked(64 * 1024):
                    size += len(chunk)
                    if size > 10 * 1024 * 1024:
                        return None
                    chunks.append(chunk)
                return b"".join(chunks) or None
        except aiohttp.ClientResponseError as err:
            _LOGGER.debug("Snapshot request failed with HTTP %s", err.status)
        except Exception as err:
            # Exceptions can contain signed URLs. Log only the exception type.
            _LOGGER.debug("Snapshot request failed (%s)", type(err).__name__)

        return None
