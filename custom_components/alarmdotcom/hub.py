"""Controller interfaces with the Alarm.com API via pyalarmdotcomajax."""

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import _pyalarmdotcomajax as pyadc
import aiohttp
from _pyalarmdotcomajax import AlarmBridge
from _pyalarmdotcomajax.websocket.client import WS_CONNECT_TIMEOUT_S, WS_UPGRADE_READ_TIMEOUT_S
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.event import async_track_time_interval

from .const import (
    CONF_FULL_STATE_POLL_INTERVAL,
    CONF_MFA_TOKEN,
    CONF_OPTIONS_DEFAULT,
    CONF_PROVIDER,
    DOMAIN,
    PLATFORMS,
    PROVIDER_TELUS,
)
from .websocket_timing import create_websocket_trace_config, timed_websocket_connect

log = logging.getLogger(__name__)

# Default full-state poll interval (minutes), used until a user configures
# their own via the options flow (see config_flow.py's
# ADCOptionsFlowHandler.async_step_polling) - a safety net against missed
# websocket events, not this integration's primary source of state.
DEFAULT_POLLING_INTERVAL_MINUTES = CONF_OPTIONS_DEFAULT[CONF_FULL_STATE_POLL_INTERVAL]

# Reconnect backoff: wait this long before reloading after a websocket death
WS_RECONNECT_DELAY = 30  # seconds
WS_MAX_RECONNECT_ATTEMPTS = 5
# A refresh that fails with an authentication error reconnects, which logs in again. A refresh that keeps failing that
# way after a successful login would otherwise log in every few minutes; each login also signs the account's browser
# sessions out. Between two such reconnects the periodic refresh simply tries again later.
REFRESH_AUTH_RECONNECT_MIN_INTERVAL_S = 10 * 60


# Sign-in plus the first full device load. Some provider paths take tens of seconds per sign-in read (issue #157);
# the old 10s bound turned a slow but working connection into an endless setup retry.
INITIALIZE_TIMEOUT_S = 300

class _HAAlarmBridge(AlarmBridge):
    """Apply HA socket policies with app-style automatic ping disabled."""

    def __init__(self, *args: Any, hass: HomeAssistant, **kwargs: Any) -> None:
        """Retain HA's session factory for connection-specific HTTP budgets."""
        super().__init__(*args, **kwargs)
        self._hass = hass

    @contextlib.asynccontextmanager
    async def ws_connect(self, url: str, **kwargs: Any) -> AsyncIterator[aiohttp.ClientWebSocketResponse]:
        if self._websession is None:
            raise pyadc.NotInitialized(
                "Cannot initiate WebSocket connection without an existing session."
            )
        if self._websession.closed or self._websession.connector is None:
            raise pyadc.NotInitialized("Cannot initiate WebSocket connection with a closed session.")
        # Both app clients use pingInterval=0. Keep automatic client PINGs
        # disabled while retaining automatic PONG replies to server PINGs.
        kwargs.setdefault("heartbeat", None)
        kwargs.setdefault("autoping", True)
        # Match the portal's WebSocket handshake. Use only the configured
        # account site (including TELUS), never the token response or a path.
        site = getattr(self, "base_url", None)
        if isinstance(site, str) and site.startswith("https://"):
            kwargs.setdefault("origin", f"https://{urlsplit(site).netloc}")
        # Keep the integration's client identity consistent with token requests.
        # Do not copy the portal's AJAX key, referrer or other request headers.
        if "headers" not in kwargs and not self.telus:
            request = self.build_request_headers(accept_types=None, use_ajax_key=False)
            kwargs["headers"] = {"User-Agent": request["headers"]["User-Agent"]}
        # ws_connect(timeout=...) controls WebSocket close/receive behavior,
        # not HTTP connect/read deadlines. Isolate the HTTP budget in a borrowed-
        # connector session; never mutate the shared REST session's timeout.
        socket_session = async_create_clientsession(
            self._hass, auto_cleanup=False, connector_owner=False,
            timeout=aiohttp.ClientTimeout(
                total=None, connect=WS_CONNECT_TIMEOUT_S,
                sock_connect=WS_CONNECT_TIMEOUT_S, sock_read=WS_UPGRADE_READ_TIMEOUT_S,
            ),
            cookie_jar=self._websession.cookie_jar,
            headers=self._websession.headers,
            auth=self._websession.auth,
            trust_env=self._websession.trust_env,
            trace_configs=[create_websocket_trace_config()],
        )
        try:
            async with timed_websocket_connect(socket_session, url, **kwargs) as res:
                yield res
        finally:
            # HA owns the shared connector. Detach only this short-lived client
            # after its WebSocket response context has closed.
            socket_session.detach()


class AlarmHub:
    """Config-entry initiated Alarm Hub."""

    def __init__(self, hass: HomeAssistant, config_entry: ConfigEntry) -> None:
        """Initialize the system."""
        self.hass: HomeAssistant = hass
        self.config_entry: ConfigEntry = config_entry

        self.api = _HAAlarmBridge(
            hass=hass,
            username=config_entry.data[CONF_USERNAME],
            password=config_entry.data[CONF_PASSWORD],
            mfa_token=config_entry.data.get(CONF_MFA_TOKEN),
            session_factory=lambda: async_create_clientsession(hass, connector_owner=False),
            telus=config_entry.data.get(CONF_PROVIDER) == PROVIDER_TELUS,
        )

        self.close_jobs: list[CALLBACK_TYPE] = []
        self.available: bool = True
        self._refresh_auth_failed = False
        self.websocket_reconnections = 0
        self.last_websocket_connection: datetime | None = None
        self._ws_dead = False
        self._reconnect_attempts: int = 0
        self._reconnect_task: asyncio.Task | None = None
        self._refresh_lock = asyncio.Lock()
        self.fallback_requests = 0
        self._fallback_timer: asyncio.TimerHandle | None = None
        self._fallback_enabled = False
        self._last_refresh_auth_reconnect: float | None = None

    async def login(self) -> bool:
        """Log in to alarm.com."""
        try:
            await self.api.login()
        except pyadc.AuthenticationFailed as err:
            raise ConfigEntryAuthFailed from err
        except pyadc.MustConfigureMfa:
            log.error(
                "Alarm.com requires that two-factor authentication be set up on your account. "
                "Please log in to Alarm.com and set up two-factor authentication."
            )
            return False
        except Exception as err:
            log.error("Unexpected error during Alarm.com login (%s).", type(err).__name__)
            return False

        return True

    def _connect_detail(self, started: float) -> str:
        """Describe where a slow or failed connection stopped, without account data."""

        auth = self.api.auth_controller
        detail = f"after {time.monotonic() - started:.1f}s"
        if timings := auth.login_step_timings():
            detail += f"; sign-in steps: {timings}"
        if auth.login_step == "signed in":
            detail += "; stopped while loading devices"
        return detail

    async def initialize(self) -> bool:
        """Initialize connection to Alarm.com."""
        setup_ok = False
        started = time.monotonic()

        try:
            async with asyncio.timeout(INITIALIZE_TIMEOUT_S):
                await self.api.initialize()
            setup_ok = True
        except (
            TimeoutError,
            pyadc.UnexpectedResponse,
            pyadc.ServiceUnavailable,
        ) as err:
            detail = self._connect_detail(started)
            log.warning("Alarm.com setup could not connect (%s; %s).", type(err).__name__, detail)
            raise ConfigEntryNotReady(f"Could not connect to Alarm.com ({detail}).") from err
        except pyadc.AuthenticationException as err:
            raise ConfigEntryAuthFailed from err
        except Exception as err:
            # Returning False here left the entry "Loaded" with no websocket, no periodic refresh and no retry
            # (async_setup_entry ignores the return value). Not-ready makes Home Assistant retry setup with backoff,
            # which is what a dropped connection or DNS failure during a reboot needs.
            log.error("Unexpected error during Alarm.com initialization (%s).", type(err).__name__)
            raise ConfigEntryNotReady("Unexpected error while connecting to Alarm.com.") from err
        finally:
            if not setup_ok:
                log.debug("Closing Alarm.com session because entry setup did not complete.")
                await self.api.close()

        await self.api.start_event_monitoring(self._ws_state_handler)

        self.close_jobs.append(
            self.api.events.subscribe(pyadc.EventBrokerTopic.RESOURCE_DELETED, self._remove_deleted_device)
        )

        # Periodic full state refresh as a safety net for missed websocket events
        full_state_interval_minutes = self.config_entry.options.get(
            CONF_FULL_STATE_POLL_INTERVAL, DEFAULT_POLLING_INTERVAL_MINUTES
        )
        self.close_jobs.append(
            async_track_time_interval(
                self.hass,
                self._async_refresh_state,
                timedelta(minutes=full_state_interval_minutes),
            )
        )

        self._fallback_enabled = full_state_interval_minutes == 5
        self.close_jobs.append(self.config_entry.add_update_listener(_update_listener))

        self._reconnect_attempts = 0
        return True

    @callback
    def register_system_device(self) -> None:
        """Register the system device only after this entry has claimed ownership."""
        device_registry = dr.async_get(self.hass)
        device_registry.async_get_or_create(
            config_entry_id=self.config_entry.entry_id,
            identifiers={(DOMAIN, str(self.api.active_system.id))},
            manufacturer="Alarm.com",
            name=self.api.active_system.name,
            entry_type=dr.DeviceEntryType.SERVICE,
            model="Security System",
        )

    @callback
    def _remove_deleted_device(self, message: pyadc.EventBrokerMessage) -> None:
        """
        Remove a device Alarm.com no longer lists, together with every entity on it.

        Only the device's main entity removed itself before. Its trouble, malfunction, battery and debug entities
        stayed behind, and the ones still subscribed to the vanished resource raised on every connection event.
        A delete only arrives after several refreshes in a row without the device (MISSING_REFRESHES_BEFORE_REMOVAL).
        """
        if not isinstance(message, pyadc.ResourceEventMessage):
            return

        device_registry = dr.async_get(self.hass)
        device = device_registry.async_get_device_by_identifier((DOMAIN, message.id), self.config_entry.entry_id)
        if device is None or device.entry_type == dr.DeviceEntryType.SERVICE:
            return

        log.info("Alarm.com no longer lists a device; removing its registry entry.")
        device_registry.async_remove_device(device.id)

    @callback
    def _update_availability(self) -> None:
        """Publish changes from HTTP health as well as the event connection."""
        available = not (self._refresh_auth_failed or self._ws_dead)
        if available != self.available:
            self.available = available
            self.api.events.publish(
                pyadc.EventBrokerMessage(topic=pyadc.EventBrokerTopic.CONNECTION_EVENT)
            )

    @callback
    def _fallback_read(self) -> None:
        """Ask for one coalesced catalog read halfway between healthy five-minute polls."""
        self._fallback_timer = None
        if not self._fallback_enabled or self._refresh_lock.locked() or not self.available:
            return
        client = self.api.ws_controller
        if client is None or client.state != pyadc.WebSocketState.WAITING:
            return
        if self.api.last_refresh_errors or client.retry_delay_s is None or client.retry_delay_s < 60:
            return
        self.api.request_reconcile("prolonged websocket outage")
        self.fallback_requests += 1

    async def _async_refresh_state(self, _now: datetime | None = None) -> None:
        """Periodically poll full state as a safety net against missed websocket events."""
        try:
            log.debug("Alarm.com: performing periodic full state refresh.")
            # NOTE: fetch_full_state() routes through each resource controller's initialize(),
            # which no-ops after the very first call (see pyalarmdotcomajax#22 discussion / hub
            # bug found while investigating ha-alarmdotcom#42). refresh_all_resources() instead
            # calls each controller's _refresh() directly, the same mechanism used when the
            # WebSocket reconnects, so it actually re-fetches and re-publishes state every time
            # this runs instead of being a silent no-op.
            async with self._refresh_lock:
                if getattr(self, "_fallback_timer", None) is not None:
                    self._fallback_timer.cancel()
                    self._fallback_timer = None
                started = time.monotonic()
                await self.api.refresh_all_resources()
                if (getattr(self, "_fallback_enabled", False) and self.api.last_refresh_errors == 0
                        and time.monotonic() - started < 60):
                    self._fallback_timer = asyncio.get_running_loop().call_later(150, self._fallback_read)
                self._refresh_auth_failed = False
                self._update_availability()
        except pyadc.NotAuthorized as err:
            # 406/423: an endpoint this account may not use. The session is fine, so logging in again cannot help.
            log.debug("Alarm.com: periodic refresh refused by Alarm.com (%s).", type(err).__name__)
        except pyadc.AuthenticationException:
            self._refresh_auth_failed = True
            self._update_availability()
            now = time.monotonic()
            if (
                self._last_refresh_auth_reconnect is not None
                and now - self._last_refresh_auth_reconnect < REFRESH_AUTH_RECONNECT_MIN_INTERVAL_S
            ):
                log.warning(
                    "Alarm.com: periodic refresh failed — auth error again soon after reconnecting. "
                    "Not logging in again yet; the next refresh will retry."
                )
                return
            self._last_refresh_auth_reconnect = now
            log.warning("Alarm.com: periodic refresh failed — auth error. Will attempt reconnect.")
            await self._async_handle_ws_death()
        except Exception as err:
            log.warning("Alarm.com: periodic refresh failed (%s).", type(err).__name__)

    async def _ws_state_handler(self, message: pyadc.EventBrokerMessage) -> None:
        """Handle websocket state changes with automatic reconnect."""
        if not isinstance(message, pyadc.ConnectionEvent):
            return

        if message.current_state == pyadc.WebSocketState.DEAD:
            log.warning(
                "Alarm.com websocket died. Will attempt reconnect in %s seconds (attempt %d/%d).",
                WS_RECONNECT_DELAY,
                self._reconnect_attempts + 1,
                WS_MAX_RECONNECT_ATTEMPTS,
            )
            self._ws_dead = True
            self._update_availability()
            await self._async_handle_ws_death()

        elif message.current_state in (pyadc.WebSocketState.CONNECTED, pyadc.WebSocketState.RECONNECTED):
            self.last_websocket_connection = datetime.now(UTC)
            if message.current_state == pyadc.WebSocketState.RECONNECTED:
                self.websocket_reconnections += 1
            was_dead = self._ws_dead
            if was_dead:
                log.info("Alarm.com websocket reconnected. Reconciling device state.")
            self._ws_dead = False
            self._update_availability()
            self._reconnect_attempts = 0
            if was_dead:
                self.hass.async_create_task(self._async_refresh_state())

        elif message.current_state not in (
            pyadc.WebSocketState.CONNECTED,
            pyadc.WebSocketState.CONNECTING,
        ):
            log.info("Alarm.com websocket state: %s", message.current_state)

        log.debug("Alarm.com websocket state: %s", message.current_state)

    async def _async_handle_ws_death(self) -> None:
        """Schedule a reconnect attempt with backoff. Reloads the entry if all attempts fail."""
        if self._reconnect_task and not self._reconnect_task.done():
            return  # Already a reconnect in progress

        self._reconnect_task = self.hass.async_create_task(
            self._async_reconnect_with_backoff()
        )

    async def _async_reconnect_with_backoff(self) -> None:
        """Attempt to reconnect with exponential backoff, then reload entry if exhausted."""
        while self._reconnect_attempts < WS_MAX_RECONNECT_ATTEMPTS:
            self._reconnect_attempts += 1
            delay = WS_RECONNECT_DELAY * self._reconnect_attempts
            log.info(
                "Alarm.com: reconnect attempt %d/%d in %d seconds...",
                self._reconnect_attempts,
                WS_MAX_RECONNECT_ATTEMPTS,
                delay,
            )
            await asyncio.sleep(delay)

            try:
                log.debug("Closing Alarm.com session before reconnect attempt %d.", self._reconnect_attempts)
                await self.api.close()
                async with asyncio.timeout(INITIALIZE_TIMEOUT_S):
                    await self.api.initialize()
                await self.api.start_event_monitoring(self._ws_state_handler)
            except pyadc.AuthenticationException:
                log.error("Alarm.com: reconnect failed — authentication error. Triggering reauth.")
                self.hass.async_create_task(
                    self.hass.config_entries.async_reload(self.config_entry.entry_id)
                )
                return
            except Exception as err:
                log.warning(
                    "Alarm.com: reconnect attempt %d failed: %s",
                    self._reconnect_attempts,
                    type(err).__name__,
                )
            else:
                self._ws_dead = False
                self._update_availability()
                self._reconnect_attempts = 0
                log.info("Alarm.com: reconnect successful.")
                # initialize() skips controllers that are already set up, so nothing above re-fetched state.
                # Anything that changed while disconnected would otherwise wait for the next periodic refresh.
                await self._async_refresh_state()
                return

        # All attempts exhausted — schedule a full entry reload.
        # async_schedule_reload is a sync @callback that already schedules its
        # own task internally (it returns None) - wrapping it in
        # async_create_task() would pass None where a coroutine is expected,
        # raising TypeError immediately after the reload had already fired as
        # a side effect. Call it directly.
        log.error(
            "Alarm.com: all %d reconnect attempts failed. Scheduling integration reload.",
            WS_MAX_RECONNECT_ATTEMPTS,
        )
        self.hass.config_entries.async_schedule_reload(self.config_entry.entry_id)

    async def close(self) -> bool:
        """Close the hub and unload platforms."""
        self._fallback_enabled = False
        if getattr(self, "_fallback_timer", None) is not None:
            self._fallback_timer.cancel()
            self._fallback_timer = None
        # Cancel any in-progress reconnect
        if self._reconnect_task and not self._reconnect_task.done():
            self._reconnect_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reconnect_task

        while self.close_jobs:
            self.close_jobs.pop()()

        log.debug("Closing Alarm.com session because Home Assistant is unloading the entry.")
        await self.api.close()

        unload_success: bool = await self.hass.config_entries.async_unload_platforms(
            self.config_entry,
            PLATFORMS,
        )

        return unload_success


async def _update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Handle ConfigEntry options update."""
    await hass.config_entries.async_reload(entry.entry_id)
