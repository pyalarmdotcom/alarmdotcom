"""Event controller."""

import asyncio
import contextlib
import json
import logging
import random
import time
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from functools import partial
from typing import TYPE_CHECKING, Literal, NoReturn

import aiohttp
from _pyalarmdotcomajax.events import DeviceActivityMessage, EventBrokerMessage, EventBrokerTopic
from _pyalarmdotcomajax.exceptions import (
    AuthenticationException,
    AuthenticationFailed,
    NotInitialized,
    OtpRequired,
    ServiceUnavailable,
    SessionExpired,
    UnexpectedResponse,
)
from _pyalarmdotcomajax.websocket.messages import (
    UNDEFINED,
    BaseWSMessage,
    EventWSMessage,
    PropertyChangeWSMessage,
    ResourceEventType,
    ResourcePropertyChangeType,
    WebSocketMessageTester,
)
from yarl import URL

if TYPE_CHECKING:
    from _pyalarmdotcomajax import AlarmBridge


ALL_TOKEN = "*"  # noqa: S105
ALL_TOKEN_T = Literal["*"]


KEEP_ALIVE_SIGNAL_INTERVAL_S = 60
# The reader never gives up (see _event_reader); this caps how long it waits between attempts, so service resumes
# within minutes of Alarm.com or the internet coming back.
MAX_RECONNECT_WAIT_S = 5 * 60
STABLE_CONNECTION_S = 5

# Alarm.com's websocket token is short-lived: the server closes the connection
# with code 1008 ("rejected token") about five minutes after it is issued.
# Measured on a live system, uptimes were 5m08s, 5m11s, 5m15s, 5m28s and 5m54s
# across forty minutes - a metronome, not network trouble. Recovering from the
# kick took up to 2m38s because the first attempts to reconnect hang and time
# out, leaving the integration blind for roughly a third of its life and losing
# every event that arrived meanwhile (a websocket has no replay, and the
# periodic API refresh only reports current state - a door opened and closed
# during the gap is gone for good).
#
# So replace the connection before the server expires it, on our own schedule
# and with a fresh token, rather than waiting to be kicked off.
WS_TOKEN_LIFETIME_S = 4 * 60 + 30
# The app's OkHttp socket client uses separate connect/read budgets, without
# an aggregate call deadline. The bridge applies these HTTP phase budgets.
WS_CONNECT_TIMEOUT_S = 10
WS_UPGRADE_READ_TIMEOUT_S = 10

# How long to wait for a websocket token. The request goes to www.alarm.com, whose aiohttp defaults would allow
# minutes per attempt, and during a planned replacement the old connection is already closed - every event in
# that time is lost while the client still reports CONNECTED. Timing out instead takes the reconnect path, which
# ends in RECONNECTED and a full refresh.
WS_TOKEN_FETCH_TIMEOUT_S = 15

# How many raw frames to keep for diagnostics. The old cap of 25 was useless on
# any real account: a household with three phones reporting geofence crossings
# (event type 555) produces a frame every few seconds, so the buffer covered
# barely a minute - measured at 64 seconds on the account this was raised for.
# The event being investigated had always aged out before anyone could download
# diagnostics. At ~200 bytes per frame this holds roughly 100 KB and, at that
# same chatty rate, something like twenty minutes of history.
EVENT_HISTORY_MAXLEN = 500
DEFAULT_SIGNALS_PER_SESSION_REFRESH = 1


log = logging.getLogger(__name__)


class WebSocketState(Enum):
    """Enum with possible Events."""

    CONNECTED = "connected"
    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    DEAD = "dead"
    WAITING = "waiting"

    # Only for emit
    RECONNECTED = "reconnected"


@dataclass(kw_only=True)
class RawResourceEventMessage(EventBrokerMessage):
    """Message class for updated resources."""

    topic: EventBrokerTopic = EventBrokerTopic.RAW_RESOURCE_EVENT
    ws_message: BaseWSMessage


@dataclass(kw_only=True)
class ConnectionEvent(EventBrokerMessage):
    """Message class for updated resources."""

    topic: EventBrokerTopic = EventBrokerTopic.CONNECTION_EVENT
    current_state: WebSocketState
    next_attempt_s: int | None = None


@dataclass
class SupportedResourceEvents:
    """Supported WebSocket Notifications."""

    state_change: bool = False
    geofence_crossing: bool = False
    events: list[ResourceEventType | ALL_TOKEN_T] = field(default_factory=list)
    property_changes: list[ResourcePropertyChangeType | ALL_TOKEN_T] = field(default_factory=list)


def _policy_category(reason: object) -> str:
    """Return only fixed labels. Never retain provider text in diagnostics."""
    if not isinstance(reason, str) or not reason.strip():
        return "empty"
    return {
        "rejected token": "token_rejected",
        "invalid token": "token_invalid",
        "token expired": "token_expired",
        "expired token": "token_expired",
        "unauthorized": "unauthorized",
        "forbidden": "forbidden",
        "policy violation": "generic_policy",
    }.get(reason.strip().casefold(), "other")


async def _frames_with_close(websocket: aiohttp.ClientWebSocketResponse | AsyncIterator[aiohttp.WSMessage]) -> AsyncIterator[aiohttp.WSMessage]:
    """Aiohttp's async iterator suppresses the CLOSE frame, including its reason."""
    if not isinstance(websocket, aiohttp.ClientWebSocketResponse):
        async for message in websocket:
            yield message
        return
    while True:
        message = await websocket.receive()
        yield message
        if message.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSING):
            return


class WebSocketClient:
    """Control WebSocket connection and distribute messages."""

    def __init__(self, bridge: "AlarmBridge") -> None:
        """Initialize authentication controller."""
        self._bridge = bridge

        self._token: str | None = None
        self._ws_endpoint: str | None = None
        self._token_request_serial = 0

        self._state = WebSocketState.DISCONNECTED
        self.last_handshake: datetime | None = None
        self.retry_handshakes = 0
        self.last_close_code: int | None = None
        self.policy_closures = 0
        self.last_1008_category: str | None = None
        self.last_1008_text_frames: int | None = None
        self._close_category = "unobserved"
        self._text_frames = 0
        self.last_1008_stream_s: float | None = None
        self.last_1008_token_request_age_s: float | None = None
        self.stale_context_discards = 0
        self.handshake_timeouts = 0
        self.last_failure_stage: str | None = None
        self.last_failure_type: str | None = None
        self.retry_delay_s: int | None = None
        self.last_device_event: datetime | None = None
        self.device_events = 0

        self._event_queue: asyncio.Queue = asyncio.Queue()
        self._background_tasks: list[asyncio.Task] = []
        self._stopping_tasks: set[asyncio.Task] = set()

        self._last_session_refresh: datetime | None = None
        self._session_refresh_interval_ms: int | None = None
        self._keep_alive_url: str | None = None
        self._event_history: deque = deque(maxlen=EVENT_HISTORY_MAXLEN)

        self._initialized = False
        self._run_generation = 0
        self._state_generation = 0
        self._reconnect_notification: asyncio.Task | None = None

    @property
    def connected(self) -> bool:
        """Whether client is connected to server."""

        return self.state in [WebSocketState.CONNECTED, WebSocketState.RECONNECTED]

    @property
    def state(self) -> WebSocketState:
        """Return connection state."""

        return self._state

    @property
    def last_events(self) -> list[dict]:
        """Return a list with the previous X messages."""

        return list(self._event_history)

    def _check_run(self, generation: int) -> None:
        """Fence late work from an old run without publishing stale state."""
        if generation != self._run_generation:
            raise asyncio.CancelledError

    async def initialize(self) -> None:
        """
        Start listening for events.

        Connection will be auto-reconnected if it gets lost.
        """

        if not self._bridge.initialized:
            raise NotInitialized

        if self._initialized:
            return

        self._run_generation += 1
        generation = self._run_generation

        def emergency_stop(task: asyncio.Task, *, role: str) -> None:
            """Consume failures and prevent old workers from stopping a new run."""
            error = None if task.cancelled() else task.exception()
            if generation != self._run_generation:
                return
            outcome = "cancelled" if task.cancelled() else type(error).__name__ if error else "completed"
            log.error("WebSocket %s task stopped (%s); stopping siblings.", role, outcome)
            self.stop(WebSocketState.DEAD)

        if self._background_tasks:
            raise RuntimeError("Already initialized")
        for role, coroutine in (
            ("Event Reader", self._event_reader()),
            ("Event Processor", self._event_processor()),
            ("Keep Alive", self._keep_alive()),
        ):
            task = asyncio.create_task(coroutine, name=role)
            self._background_tasks.append(task)
            task.add_done_callback(partial(emergency_stop, role=role))
        self._initialized = True

    def stop(self, state: WebSocketState = WebSocketState.DISCONNECTED) -> None:
        """Request cancellation; invalidate callbacks before cancelling workers."""
        self._run_generation += 1
        self._set_state(state)
        self._event_queue = asyncio.Queue()
        tasks, self._background_tasks = self._background_tasks, []
        self._initialized = False
        for task in tasks:
            self._stopping_tasks.add(task)
            task.add_done_callback(self._stopping_tasks.discard)
            task.cancel()

    async def async_stop(self, state: WebSocketState = WebSocketState.DISCONNECTED) -> None:
        """Drain socket/worker cleanup before the owning session is detached."""
        tasks = list(self._stopping_tasks | set(self._background_tasks))
        self.stop(state)
        pending = [task for task in tasks if task is not asyncio.current_task()]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    #############################
    # NOTIFICATION TRANSMISSION #
    #############################

    def _emit_ws_state(self, state: WebSocketState, next_attempt_s: int | None = None) -> None:
        """Emit connection event to all listeners."""

        self._bridge.events.publish(ConnectionEvent(current_state=state, next_attempt_s=next_attempt_s))

    def _emit_resource(self, data: BaseWSMessage) -> None:
        """Emit resource event to all listeners."""

        self._bridge.events.publish(RawResourceEventMessage(ws_message=data))

    #################################
    # LONG-RUNNING BACKGROUND TASKS #
    #################################

    @staticmethod
    def _retry_delay(attempts: int) -> int:
        """Back off repeated failures with jitter and a nonzero floor."""
        ceiling = min(10 * attempts, MAX_RECONNECT_WAIT_S)
        return round(ceiling * (0.5 + 0.5 * random.random()))  # noqa: S311

    async def _event_reader(self) -> NoReturn:
        """Maintain connection with server and read events from stream."""

        generation = self._run_generation
        self._set_state(WebSocketState.CONNECTING)
        connect_attempts = 0

        while True:
            self._check_run(generation)
            connect_attempts += 1
            self.retry_delay_s = None
            self._set_state(WebSocketState.CONNECTING)

            failure_type = "stream closed"
            handshake_timeout = False
            stage = "token fetch"
            stage_started = time.monotonic()
            token_requested_at = stage_started
            try:
                async with asyncio.timeout(WS_TOKEN_FETCH_TIMEOUT_S):
                    await self._authenticate()
                self._check_run(generation)
                token_serial = self._token_request_serial
                login_generation = getattr(self._bridge, "_login_generation", None)

                log.info("[EVENT READER] Connecting to Alarm.com WebSocket endpoint...")

                # The server can issue the token before its response arrives.
                # Count age conservatively from the request, not response end.
                socket_url = self._socket_url()
                stage = "handshake"
                stage_started = time.monotonic()
                planned_refresh = False
                async with contextlib.AsyncExitStack() as connection:
                    websocket = await connection.enter_async_context(
                        self._bridge.ws_connect(socket_url)
                    )
                    self._check_token_context(generation, token_serial, login_generation)
                    self._close_category = "unobserved"
                    self._text_frames = 0
                    stage = "event stream"
                    stage_started = time.monotonic()
                    self._set_state(
                        WebSocketState.CONNECTED if connect_attempts == 1 else WebSocketState.RECONNECTED,
                    )

                    if connect_attempts == 1:
                        # A first connection or a planned replacement. Neither emits RECONNECTED, so no
                        # controller refreshes, yet events were lost in both gaps: between the initial state
                        # fetch and this connection, and while the old connection closed and this one opened.
                        # (RECONNECTED already triggers a full refresh in every controller.)
                        self._bridge.request_reconcile("websocket connected")

                    log.info("[EVENT READER] Connected to WebSocket")
                    remaining = max(0, WS_TOKEN_LIFETIME_S - (time.monotonic() - token_requested_at))
                    try:
                        try:
                            async with asyncio.timeout(remaining) as deadline:
                                await self._read_messages(websocket)
                        except TimeoutError:
                            if not deadline.expired():
                                raise
                            planned_refresh = True
                            log.debug("[EVENT READER] Rotating WebSocket before token expiry.")
                        self._check_run(generation)
                    finally:
                        # Transport errors and cancellation also leave the stream.
                        # Clear availability before awaiting the close handshake.
                        if generation == self._run_generation:
                            # Count only time spent reading, never a slow close handshake.
                            stream_ended = time.monotonic()
                            if stream_ended - stage_started >= STABLE_CONNECTION_S:
                                connect_attempts = 1
                            self._set_state(WebSocketState.CONNECTING if planned_refresh else WebSocketState.DISCONNECTED)

                if planned_refresh:
                    connect_attempts = 0
                    continue

                code = getattr(websocket, "close_code", None)
                self.last_close_code = int(code) if isinstance(code, int) else None
                log.debug("[EVENT READER] WebSocket Connection Closed (%s)", self.last_close_code)
                if self.last_close_code == aiohttp.WSCloseCode.POLICY_VIOLATION:
                    # Ember discards the rejected token. Never log a reason or signed URL.
                    self._token = None
                    failure_type = "policy violation 1008"
                    if connect_attempts == 1:
                        log.warning("[EVENT READER] WebSocket closed with 1008. Retrying with a fresh token.")

            except OtpRequired:
                log.error(
                    "[EVENT READER] Server requested OTP when attempting to keep session alive. This was most likely caused by an issue extracting the MFA token during sign-in."
                )
                raise
            except (AuthenticationFailed, SessionExpired) as err:
                failure_type = type(err).__name__
                # Token request failed.
                log.debug(
                    "[EVENT READER] Failed to authenticate WebSocket connection. This is likely due to a session timeout."
                )
            except (TimeoutError, aiohttp.ClientError, ServiceUnavailable, UnexpectedResponse) as err:
                failure_type = type(err).__name__
                handshake_timeout = stage == "handshake" and isinstance(err, TimeoutError)
                # status = 401 (HTTP):                      WebSocket Authentication failure
                # errno = 104 (Socket errno.ECONNRESET):    Connection reset by peer
                log.debug(
                    "[EVENT READER] WebSocket %s failed after %.2fs (%s). Attempting to recover."
                    "\nHTTP STATUS: %s\nSOCKET ERRNO: %s",
                    stage,
                    time.monotonic() - stage_started,
                    type(err).__name__,
                    getattr(err, "status", None),
                    getattr(err, "errno", None),
                )
            except Exception as err:
                log.error("[EVENT READER] Fatal error (%s).", type(err).__name__)
                raise

            self._check_run(generation)
            # No attempt limit. Stopping here used to end the reader for good after 25 failures (about half an
            # hour of an Alarm.com or internet outage) while emitting DISCONNECTED rather than DEAD, so nothing
            # restarted it and Home Assistant kept reporting the integration available with no live updates.

            # The last close code can predate a later failed upgrade.
            # Record the most recent failure separately without endpoint details.
            self.last_failure_stage = stage
            self.last_failure_type = failure_type
            if failure_type == "policy violation 1008":
                self.policy_closures += 1
                self.last_1008_category = self._close_category
                self.last_1008_text_frames = self._text_frames
                # Exclude time spent closing the transport.
                closed_at = stream_ended
                self.last_1008_stream_s = round(closed_at - stage_started, 2)
                self.last_1008_token_request_age_s = round(closed_at - token_requested_at, 2)
                log.debug(
                    "WebSocket 1008 after %.1fs connected, %.1fs since token request",
                    closed_at - stage_started,
                    closed_at - token_requested_at,
                )
            if handshake_timeout:
                self.handshake_timeouts += 1
            reconnect_wait = self._retry_delay(connect_attempts)
            self.retry_delay_s = reconnect_wait

            log.debug(
                "[EVENT READER] WebSocket Disconnected - Reconnect attempt %s will be attempted in %s seconds.",
                connect_attempts,
                reconnect_wait,
            )

            self._set_state(WebSocketState.DISCONNECTED, reconnect_wait)

            # every 10 failed connect attempts log warning
            if connect_attempts % 10 == 0:
                log.warning(
                    "[EVENT READER] %s attempts to (re)connect Alarm.com WebSocket endpoint failed. "
                    "Last failure during %s (%s). Retrying in %s seconds.",
                    connect_attempts, stage, failure_type, reconnect_wait,
                )

            self._set_state(WebSocketState.WAITING)

            await asyncio.sleep(reconnect_wait)

    async def _read_messages(self, websocket: aiohttp.ClientWebSocketResponse) -> None:
        """Read and retain WebSocket events until disconnected or rotated."""
        generation = self._run_generation
        async for msg in _frames_with_close(websocket):
            self._check_run(generation)
            if msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSING):
                code = int(msg.data) if isinstance(msg.data, int) and not isinstance(msg.data, bool) else None
                if code == 1008:
                    self._close_category = _policy_category(getattr(msg, "extra", None))
                log.info("[EVENT READER] WebSocket closed (code=%s).", code)
                break
            if msg.type == aiohttp.WSMsgType.ERROR:
                log.info("[EVENT READER] WebSocket transport error.")
                break
            if msg.type != aiohttp.WSMsgType.TEXT:
                log.debug("[EVENT READER] Non-text WebSocket frame (type=%s).", int(msg.type))
                continue
            self._text_frames += 1
            self._event_queue.put_nowait(msg.data)
            self._event_history.append(msg.data)

    def _record_device_event(self) -> None:
        """Count only decoded events delivered to the broker, never HTTP refreshes."""
        self.last_device_event = datetime.now(UTC)
        self.device_events += 1

    def _emit_device_activity(self, payload: object) -> bool:
        """Decode confirmed scene and video events from either ADC field casing."""
        if not isinstance(payload, dict):
            return False
        fields = {str(key).replace("_", "").lower(): value for key, value in payload.items()}
        try:
            event_type = int(fields.get("eventtype", -1))
        except (TypeError, ValueError):
            return False
        # Doorbell press 136 is confirmed on ADC-VDB750. Do not publish unrelated events.
        if event_type not in (163, 71, 210, 136):
            return False
        unit = fields.get("unitid")
        device = fields.get("deviceid")
        if unit is None or device is None:
            return False
        resource_id = str(device) if "-" in str(device) else f"{unit}-{device}"
        try:
            value = float(fields["eventvalue"]) if fields.get("eventvalue") is not None else None
        except (TypeError, ValueError):
            value = None
        self._bridge.events.publish(
            DeviceActivityMessage(
                id=resource_id,
                event_type=event_type,
                value=value,
                extra=str(fields.get("qstringforextradata") or ""),
                event_date_utc=fields.get("eventdateutc", "") if isinstance(fields.get("eventdateutc", ""), str) else "",
            )
        )
        return True

    async def _event_processor(self) -> NoReturn:
        """Process incoming events."""
        generation = self._run_generation
        while True:
            try:
                raw_message = await self._event_queue.get()
                self._check_run(generation)
                msg_json = str(raw_message)

                if self._emit_device_activity(json.loads(msg_json)):
                    self._record_device_event()
                    continue
                msg_tester = WebSocketMessageTester.from_json(msg_json)

                # log.debug("Tester message: %s", msg_tester)

                converted_message: BaseWSMessage | None = None

                log.debug("[EVENT PROCESSOR] Received WebSocket message (length=%d).", len(msg_json))

                # Determine and set message type class.
                # Skipped message types seem to be unused by Alarm.com's webapp. The same actions
                # are instead handled via event messages.

                if UNDEFINED not in [
                    msg_tester.event_type,
                    msg_tester.event_value,
                    msg_tester.qstring_for_extra_data,
                    msg_tester.event_date_utc,
                ]:
                    converted_message = EventWSMessage.from_json(msg_json)
                elif UNDEFINED not in [
                    msg_tester.event_type,
                    msg_tester.correlated_id,
                ]:
                    # converted_message = MonitoringEventWSMessage.from_json(msg_json)
                    # These messages will be picked up as EventWSMessage, and that's fine.
                    # Device WS controllers will need to interpret them the same way.
                    continue
                elif UNDEFINED not in [msg_tester.property_, msg_tester.property_value]:
                    converted_message = PropertyChangeWSMessage.from_json(msg_json)
                elif UNDEFINED not in [msg_tester.fence_id, msg_tester.is_inside_now]:
                    # converted_message = GeofenceCrossingWSMessage.from_json(msg_json)
                    continue
                elif UNDEFINED not in [msg_tester.new_state, msg_tester.flag_mask]:
                    # converted_message = StatusUpdateWSMessage.from_json(msg_json)
                    continue

                log.debug(
                    "[EVENT PROCESSOR] WebSocket message type identified as %s",
                    converted_message.__class__.__name__,
                )

                if converted_message:
                    self._emit_resource(converted_message)
                    self._record_device_event()
                else:
                    log.warning("[EVENT PROCESSOR] Unprocessable message received; values omitted.")

            except Exception as err:
                log.error("[EVENT PROCESSOR] Failed to convert message (%s); values omitted.", type(err).__name__)

    async def _keep_alive(self) -> NoReturn:
        """
        Keep session alive.

        Alarm.com's webapp uses the keep alive to handle session timeouts. We'll use the event reader to do that, instead.
        """

        # Determine number of keep_alives to send between session refreshes.
        session_refresh_interval_ms = self._bridge.auth_controller.session_refresh_interval_ms
        session_refresh_interval = max(
            int(session_refresh_interval_ms / (KEEP_ALIVE_SIGNAL_INTERVAL_S * 1000)),
            DEFAULT_SIGNALS_PER_SESSION_REFRESH,
        )

        log.info(
            "[KEEP ALIVE] Session refresh interval: %s ms / %s pings",
            session_refresh_interval_ms,
            session_refresh_interval,
        )

        signals_sent = 0
        generation = self._run_generation

        while True:
            await asyncio.sleep(KEEP_ALIVE_SIGNAL_INTERVAL_S)
            self._check_run(generation)

            # Don't send requests if websocket client is disconnected.
            #
            # `connected`, not `state == CONNECTED`: the event reader reports
            # CONNECTED only for the very first connection and RECONNECTED for
            # every one after that, and never returns to CONNECTED (see
            # _event_reader). Comparing against CONNECTED alone therefore
            # silenced the keep-alive permanently from the first reconnect
            # onward, leaving the Alarm.com session to idle out and every later
            # request to depend on the bridge's login-repair path.
            if not self.connected:
                log.debug("[KEEP ALIVE] Skipping keep alive.")
                signals_sent = 0
                continue

            log.debug("[KEEP ALIVE] Sending keep alive.")

            try:
                if signals_sent >= session_refresh_interval - 1:
                    signals_sent = 0
                    await self._reload_session_context()
                if self._bridge.auth_controller.enable_keep_alive:
                    logged_in = await self._bridge.is_logged_in()
                    self._check_run(generation)
                    if not logged_in:
                        log.info("[Keep Alive] Detected expired user session.")
            except Exception as err:
                log.debug("[KEEP ALIVE] Error while sending keep alive (%s).", type(err).__name__)

            signals_sent += 1

    #####################
    # REQUEST FUNCTIONS #
    #####################

    def _socket_url(self) -> str:
        """Append the web token as a raw query fragment and keep the endpoint path."""
        try:
            endpoint = URL(self._ws_endpoint) if isinstance(self._ws_endpoint, str) else None
            token = self._token
            if (endpoint is None or endpoint.scheme not in {"wss", "ws", "https", "http"}
                    or not endpoint.host or endpoint.user is not None or endpoint.fragment
                    or endpoint.port is None or not 1 <= endpoint.port <= 65535
                    or not isinstance(token, str) or not token.strip()
                    or any(ch in token for ch in " \t\r\n#")):
                raise ValueError
        except (ValueError, TypeError):
            raise UnexpectedResponse("Invalid WebSocket connection metadata.") from None
        # Both APKs put auth and ver on the socket URL. The web token already
        # arrives percent-escaped and is itself a query fragment with extra
        # fields. Encoding it hides those fields and the server then closes
        # the upgraded socket. Keep the historical raw append.
        base = str(endpoint.with_query(None))
        if endpoint.path in {"", "/"}:
            base = f"{base.rstrip('/')}/"
        query = endpoint.raw_query_string
        auth = f"f=1&auth={token}"
        return f"{base}?{query}&{auth}" if query else f"{base}?{auth}"

    def _check_token_request(self, generation: int, request_serial: int) -> None:
        """Ignore results from stopped runs or superseded requests."""
        self._check_run(generation)
        if request_serial != self._token_request_serial:
            self.stale_context_discards += 1
            raise UnexpectedResponse("WebSocket token request was superseded.")

    def _check_token_context(self, generation: int, request_serial: int, login_generation: object) -> None:
        """Fence a successful token response or upgrade against account replacement."""
        self._check_token_request(generation, request_serial)
        login_lock = getattr(self._bridge, "_login_lock", None)
        if (login_generation != getattr(self._bridge, "_login_generation", None)
                or (login_lock is not None and login_lock.locked() is True)):
            self.stale_context_discards += 1
            # Only this request owns these fields; never erase a newer pair.
            self._token = None
            self._ws_endpoint = None
            raise SessionExpired("Account session changed during WebSocket token retrieval.")

    async def _authenticate(self) -> None:
        """Get authentication token for websocket endpoint."""

        log.info("Getting WebSocket token.")
        generation = self._run_generation
        self._token_request_serial += 1
        request_serial = self._token_request_serial
        login_generation = getattr(self._bridge, "_login_generation", None)

        self._token = None
        self._ws_endpoint = None

        try:
            response = await self._bridge.get(path="websockets/token", id=None, mini_response=True)
        except (AuthenticationException, ServiceUnavailable, UnexpectedResponse, SessionExpired,
                aiohttp.ClientError, TimeoutError) as err:
            # Failure belongs to its initiating request/context too. An old MFA
            # challenge must not override a newer authenticated token response.
            self._check_token_request(generation, request_serial)
            # This request may itself have attempted login repair. Its current
            # MFA/error must propagate even though that advanced the login epoch.
            if isinstance(err, AuthenticationFailed):
                log.debug("Primary session expired. Bailing on getting new token.")
            elif isinstance(err, (ServiceUnavailable, UnexpectedResponse)):
                log.debug("Failed to connect to Alarm.com when authenticating. Try again later.")
            raise

        self._check_token_context(generation, request_serial, login_generation)
        metadata = getattr(response, "metadata", None)
        endpoint = metadata.get("endpoint") if isinstance(metadata, dict) else None
        token = getattr(response, "value", None)
        if not isinstance(endpoint, str) or not endpoint.strip():
            raise UnexpectedResponse("Failed to get WebSocket endpoint.")
        if not isinstance(token, str) or not token.strip():
            raise UnexpectedResponse("Failed to get WebSocket token.")

        # Publish a complete pair only after both values have been validated.
        self._ws_endpoint = endpoint
        self._token = token

    async def _reload_session_context(self) -> None:
        """Check if we are still logged in."""

        log.info("Reloading session context.")
        generation = self._run_generation

        url = f"{self._bridge.api_url}identities/{self._bridge.auth_controller.profile_id}/reloadContext"
        payload = {"included": [], "meta": {"transformer_version": "1.1"}}

        async with self._bridge.create_request("post", url, json=payload, raise_for_status=True) as rsp:
            await rsp.read()

            if rsp.status >= 400:
                raise UnexpectedResponse(f"Failed to reload session context (HTTP {rsp.status}).")

        self._check_run(generation)
        log.debug("Reloaded context. Fetching new token...")

        await self._authenticate()

    def _set_state(self, state: WebSocketState, reconnect_wait: int | None = None) -> None:
        """Publish state and retain at most one current stability notification."""
        if self._state == state and reconnect_wait is None:
            return
        # Capture transport facts before the delayed, stable recovery notification.
        if state in (WebSocketState.CONNECTED, WebSocketState.RECONNECTED):
            self.last_handshake = datetime.now(UTC)
            if state == WebSocketState.RECONNECTED:
                self.retry_handshakes += 1
        self._state_generation += 1
        state_generation = self._state_generation
        run_generation = self._run_generation
        if self._reconnect_notification is not None:
            self._reconnect_notification.cancel()
            self._reconnect_notification = None
        self._state = WebSocketState.CONNECTED if state == WebSocketState.RECONNECTED else state
        if state != WebSocketState.RECONNECTED:
            self._emit_ws_state(state, reconnect_wait)
            return

        async def emit_state_after_delay() -> None:
            """Only the current connection can publish five-second stability."""
            await asyncio.sleep(STABLE_CONNECTION_S)
            if (run_generation == self._run_generation
                    and state_generation == self._state_generation and self.connected):
                self._emit_ws_state(WebSocketState.RECONNECTED, None)

        def release(task: asyncio.Task) -> None:
            """Release completed bookkeeping and consume notification failures."""
            if task in self._background_tasks:
                self._background_tasks.remove(task)
            if self._reconnect_notification is task:
                self._reconnect_notification = None
            error = None if task.cancelled() else task.exception()
            if error is not None:
                log.warning("[EVENT READER] State notification failed (%s).", type(error).__name__)

        task = asyncio.create_task(emit_state_after_delay(), name="WebSocket stability notification")
        self._reconnect_notification = task
        self._background_tasks.append(task)
        task.add_done_callback(release)
