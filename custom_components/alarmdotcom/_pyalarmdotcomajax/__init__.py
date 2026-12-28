"""pyalarmdotcomajax - A Python library for interacting with Alarm.com's API."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import logging
import time
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from types import TracebackType
from typing import TYPE_CHECKING, Any, Literal, TypeVar, overload
from urllib.parse import urlencode

import aiohttp
import humps
from _pyalarmdotcomajax._version import __version__
from _pyalarmdotcomajax.access import DeviceAccessManager
from _pyalarmdotcomajax.const import (
    LOGIN_READ_TIMEOUT_S,
    REQUEST_RETRY_LIMIT,
    SUBMIT_RETRY_LIMIT,
    TELUS_URL_BASE,
    URL_BASE,
    ResponseTypes,
)
from _pyalarmdotcomajax.controllers import (
    AdcControllerT,
    AdcSuccessDocumentMulti,
    AdcSuccessDocumentSingle,
)
from _pyalarmdotcomajax.controllers.auth import AuthenticationController
from _pyalarmdotcomajax.controllers.base import BaseController
from _pyalarmdotcomajax.controllers.cameras import CameraController
from _pyalarmdotcomajax.controllers.device_catalogs import DeviceCatalogController
from _pyalarmdotcomajax.controllers.garage_doors import GarageDoorController
from _pyalarmdotcomajax.controllers.gates import GateController
from _pyalarmdotcomajax.controllers.image_sensors import (
    ImageSensorController,
    ImageSensorImageController,
)
from _pyalarmdotcomajax.controllers.lights import LightController
from _pyalarmdotcomajax.controllers.locks import LockController
from _pyalarmdotcomajax.controllers.partitions import PartitionController
from _pyalarmdotcomajax.controllers.sensors import SensorController
from _pyalarmdotcomajax.controllers.systems import SystemController
from _pyalarmdotcomajax.controllers.temperature_sensors import RemoteTemperatureSensorController
from _pyalarmdotcomajax.controllers.thermostats import ThermostatController
from _pyalarmdotcomajax.controllers.trouble_conditions import TroubleConditionController
from _pyalarmdotcomajax.controllers.users import (
    AvailableSystemsController,
)
from _pyalarmdotcomajax.controllers.water_meter import WaterMeterController
from _pyalarmdotcomajax.controllers.water_sensors import WaterSensorController
from _pyalarmdotcomajax.controllers.water_valve import WaterValveController
from _pyalarmdotcomajax.events import (
    EventBroker,
    EventBrokerCallbackT,
    EventBrokerMessage,
    EventBrokerTopic,
    ResourceEventMessage,
)
from _pyalarmdotcomajax.exceptions import (
    AlarmdotcomException,
    AuthenticationException,
    AuthenticationFailed,
    CommandRejected,
    MustConfigureMfa,
    NotAuthorized,
    NotInitialized,
    OtpRequired,
    ServiceUnavailable,
    SessionExpired,
    UnexpectedResponse,
    UnknownDevice,
    UnsupportedOperation,
)
from _pyalarmdotcomajax.light_discovery import summarize_light_discovery
from _pyalarmdotcomajax.models import (
    AdcManagedDeviceT,
    AdcMiniSuccessResponse,
    AdcResourceT,
    base,
    camera,
    garage_door,
    gate,
    image_sensor,
    light,
    lock,
    partition,
    remote_temperature_sensor,
    sensor,
    system,
    thermostat,
    trouble_condition,
    user,
    water_meter,
    water_sensor,
    water_valve,
)
from _pyalarmdotcomajax.models.auth import OtpType
from _pyalarmdotcomajax.models.base import (
    AdcDeviceResource,
    AdcResource,
    BaseManagedDeviceAttributes,
    ResourceType,
)
from _pyalarmdotcomajax.models.history_event import HistoryEvent
from _pyalarmdotcomajax.models.jsonapi import (
    FailureDocument,
    JsonApiBaseElement,
    MetaDocument,
    SuccessDocument,
)
from _pyalarmdotcomajax.websocket.client import (
    WS_CONNECT_TIMEOUT_S,
    WS_UPGRADE_READ_TIMEOUT_S,
    ConnectionEvent,
    WebSocketClient,
    WebSocketState,
)
from mashumaro.exceptions import MissingField
from rich.console import Group

if TYPE_CHECKING:
    from _pyalarmdotcomajax.models.system import System

__all__: tuple[str, ...] = (  # noqa: RUF022
    # exceptions
    "AlarmdotcomException",
    "CommandRejected",
    "UnsupportedOperation",
    "UnknownDevice",
    "AuthenticationFailed",
    "AuthenticationException",
    "OtpRequired",
    "MustConfigureMfa",
    "SessionExpired",
    "ServiceUnavailable",
    "NotAuthorized",
    "NotInitialized",
    "UnexpectedResponse",
    # models.auth
    "OtpType",
    # websocket
    "WebSocketState",
    "ConnectionEvent",
    # events
    "EventBrokerTopic",
    "EventBrokerMessage",
    "EventBrokerCallbackT",
    "ResourceEventMessage",
    # models
    "AdcResourceT",
    "AdcManagedDeviceT",
    "base",
    "camera",
    "garage_door",
    "gate",
    "image_sensor",
    "light",
    "lock",
    "partition",
    "sensor",
    "system",
    "thermostat",
    "trouble_condition",
    "user",
    "water_meter",
    "water_sensor",
    "remote_temperature_sensor",
    "water_valve",
    # controllers
    "RemoteTemperatureSensorController",    "AdcControllerT",
)
T = TypeVar("T", bound=JsonApiBaseElement)

log = logging.getLogger(__name__)

# Identity lookup gets one overall budget across its attempts (issue #157): Alarm.com sometimes answers it after
# tens of seconds, and the original library waits with no limit. The first attempt keeps some budget for a retry.
IDENTITY_LOOKUP_BUDGET_S = 90
IDENTITY_FIRST_ATTEMPT_S = 60
# A retry with less time left than this cannot realistically get an answer.
IDENTITY_MIN_RETRY_S = 5



def _command_rejection_reason(errors: list[Any]) -> str | None:
    """Classify a command rejection from its error text without keeping the text."""

    text = " ".join(f"{getattr(e, 'title', '') or ''} {getattr(e, 'detail', '') or ''}" for e in errors).lower()
    if any(phrase in text for phrase in ("uncleared issues", "acknowledge", "clear the issues", "clear system issues")):
        return "uncleared_issues"
    if any(phrase in text for phrase in ("open zone", "zone is open", "door is open", "window is open", "sensor is open")):
        return "open_zone"
    return None


# pyalarmdotcomajax 0.5.13 (pinned by upstream v3.0.15) joins a base URL that
# already ends in a slash with a path that starts with one.
_UPSTREAM_IDENTITY_URL = f"{URL_BASE}/web/api/identities/"

# Set while a login is running. Requests made by the login itself must not try to repair the session: the repair
# would log in again from inside the login, and under _login_lock it waits on the lock it already holds.
_LOGIN_IN_PROGRESS: contextvars.ContextVar[bool] = contextvars.ContextVar("adc_login_in_progress", default=False)

# A login that has not finished in this long is abandoned, so a stalled Alarm.com cannot hold _login_lock forever.
# Must outlast a full sign-in, including the identity lookup budget (issue #157).
LOGIN_REPAIR_TIMEOUT_S = 240

# After a failed session repair, no further login is attempted until this backoff passes; it doubles on each failure.
# A wrong password, a changed password or a locked account would otherwise be retried by every waiting request and
# every poll (several times a minute), which keeps the account locked.
LOGIN_BACKOFF_INITIAL_S = 60
LOGIN_BACKOFF_MAX_S = 30 * 60

# How long a reconcile waits before fetching. Coalesces bursts (several zones changing at once, a reconnect that
# lands with events) into one request, and lets an OpenedClosed pulse play out first.
RECONCILE_DELAY_S = 3.0


FORK_NAME = "ibasebcast"
FORK_REPO = "https://github.com/ibasebcast/pyalarmdotcomajax"

MFA_COOKIE_KEY = "twoFactorAuthenticationId"


class AlarmBridge:
    """Alarm.com bridge."""

    def __init__(
        self,
        username: str | None = None,
        password: str | None = None,
        mfa_token: str | None = None,
        *,
        session_factory: Callable[[], aiohttp.ClientSession] | None = None,
        telus: bool = False,
    ) -> None:
        """Initialize alarm bridge."""

        # We allow username and password to be set after initialization so that we can use an instantiated
        # (but not initialized) AlarmBridge to populate the adc cli command list.

        self.telus = telus
        self.base_url = TELUS_URL_BASE if telus else URL_BASE
        self.api_url = self.base_url + "web/api/"
        self._initialized = False
        self.device_access = DeviceAccessManager(self)

        # Event Broker
        self.events = EventBroker()

        # Debounced device re-fetch; see request_reconcile().
        self._reconcile_task: asyncio.Task | None = None
        self._reconcile_requested = False

        # Session
        self._session_factory = session_factory
        self._websession: aiohttp.ClientSession | None = None
        self.ajax_key: str | None = None

        # Guards concurrent session repair. Without this, each of several concurrent pollers
        # that hit a 403 independently calls login(), and each login() invalidates the ajax_key
        # the previous one just obtained, producing a self-sustaining storm of real logins against
        # Alarm.com (which can trip their account-lockout / notification systems). The generation
        # counter lets a task that queued on the lock discover the session was already repaired by
        # someone else while it waited, and skip its own login.
        self._login_lock = asyncio.Lock()
        self._login_generation = 0
        # Outcome of the latest session repair, and when the next one may be attempted.
        self._last_login_error: BaseException | None = None
        self._login_retry_at = 0.0
        self._login_backoff_s: float = LOGIN_BACKOFF_INITIAL_S

        # Session Controllers
        self._auth_controller = AuthenticationController(
            self, username, password, mfa_token
        )
        self.last_successful_refresh: datetime | None = None
        self.session_repair_attempts = 0
        self.last_session_repair: datetime | None = None
        self.last_refresh_errors = 0
        self.has_completed_refresh = False
        self.reconcile_failures = 0
        self.last_successful_reconcile: datetime | None = None
        self._ws_controller = WebSocketClient(self)

        # Meta Resource Controllers
        self._available_device_catalogs = AvailableSystemsController(self)
        self._systems = SystemController(self)
        self._trouble_conditions = TroubleConditionController(self)

        # Device Resource Controllers
        self._device_catalogs = DeviceCatalogController(self)
        self._cameras = CameraController(self, self._device_catalogs)
        self._garage_doors = GarageDoorController(self, self._device_catalogs)
        self._lights = LightController(self, self._device_catalogs)
        self._gates = GateController(self, self._device_catalogs)
        self._locks = LockController(self, self._device_catalogs)
        self._partitions = PartitionController(self, self._device_catalogs)
        self._sensors = SensorController(self, self._device_catalogs)
        self._thermostats = ThermostatController(self, self._device_catalogs)
        self._remote_temperature_sensors = RemoteTemperatureSensorController(self, self._device_catalogs)
        self._water_sensors = WaterSensorController(self, self._device_catalogs)
        # Some catalogs omit valve resources even though system relationships advertise them.
        # Fetch only the discovered valve IDs directly, as for image sensors (#178).
        self._water_valves = WaterValveController(self)
        self._water_meters = WaterMeterController(self)

        self._image_sensors = ImageSensorController(self)
        self._image_sensor_images = ImageSensorImageController(self)
        log.debug(
            "IBASEBCAST pyalarmdotcomajax fork loaded, version=%s, repo=%s",
            __version__,
            FORK_REPO,
        )

    async def initialize(self) -> None:
        """Initialize bridge connection, or finish initialization after OTP has been submitted."""

        # TODO: REFRESH IMAGE SENSORS / PROFILE / ETC ON SCHEDULE (DO IN INTEGRATION)
        # TODO: SKYBELL HD

        if self._initialized:
            return

        if not await self.is_logged_in():
            await self.login()

        await self.fetch_full_state()

        self._initialized = True

    async def is_logged_in(self, *, throw: bool = False) -> bool:
        """Check if we are still logged in. Also functions as keep alive signal."""

        try:
            url = f"{self.base_url[:-1]}{self.auth_controller.keep_alive_url}?"
            f"timestamp={round(datetime.now().timestamp())}"
        except IndexError as err:
            # User has yet to log in.
            if throw:
                raise NotInitialized from err

            return False

        text_rsp = ""

        try:
            async with self.create_request(
                "post",
                url,
                accept_types=ResponseTypes.JSON,
                use_ajax_key=True,
                raise_for_status=True,
                json={},
            ) as rsp:
                text_rsp = await rsp.text()

        except aiohttp.ClientResponseError as err:
            if err.status == 403:
                log.debug("Session expired.")

                if throw:
                    raise SessionExpired from err

                return False

            raise UnexpectedResponse(
                f"Failed to send keep alive signal. Response: {text_rsp}"
            ) from err

        return True

    async def login(self) -> None:
        """Login to alarm.com."""

        token = _LOGIN_IN_PROGRESS.set(True)
        try:
            return await self._auth_controller.login()
        finally:
            _LOGIN_IN_PROGRESS.reset(token)

    async def _repair_session(self, login_generation: int) -> None:
        """
        Log in again after the session expired, once for all concurrent callers.

        login_generation is the generation the caller saw before its request went out. If any login attempt has
        happened since, its outcome stands for this caller too: a success means retry the request, a failure means
        fail without another attempt. A failed attempt also starts a backoff that later callers respect.

        Raises:
            OtpRequired / MustConfigureMfa: Alarm.com wants a one-time code; only reauthentication can fix it.
            AuthenticationFailed: The credentials were rejected (or were, within the backoff).
            ServiceUnavailable: Alarm.com could not be reached or answered unexpectedly.

        """

        async with self._login_lock:
            if login_generation != self._login_generation:
                if self._last_login_error is None:
                    log.debug("Session already repaired by another task; retrying.")
                    return
                raise self._repeat_login_failure()

            if time.monotonic() < self._login_retry_at:
                raise self._repeat_login_failure()

            self.session_repair_attempts += 1
            self.last_session_repair = datetime.now(UTC)
            log.info("Attempting to repair session.")
            token = _LOGIN_IN_PROGRESS.set(True)
            try:
                async with asyncio.timeout(LOGIN_REPAIR_TIMEOUT_S):
                    await self._auth_controller.login()
            except (OtpRequired, MustConfigureMfa) as err:
                self._record_login_failure(err)
                raise
            except AuthenticationException as err:
                self._record_login_failure(err)
                raise AuthenticationFailed("Session repair failed: the login was rejected.") from err
            except (TimeoutError, aiohttp.ClientError, AlarmdotcomException) as err:
                self._record_login_failure(err)
                raise ServiceUnavailable("Session repair failed: Alarm.com could not complete the login.") from err
            finally:
                _LOGIN_IN_PROGRESS.reset(token)
                self._login_generation += 1

            self._last_login_error = None
            self._login_retry_at = 0.0
            self._login_backoff_s = LOGIN_BACKOFF_INITIAL_S

    def _record_login_failure(self, err: BaseException) -> None:
        """Remember a failed repair and start (or lengthen) the backoff before the next one."""

        self._last_login_error = err
        self._login_retry_at = time.monotonic() + self._login_backoff_s
        log.warning(
            "Alarm.com session repair failed (%s). Not logging in again for %s seconds.",
            type(err).__name__,
            round(self._login_backoff_s),
        )
        self._login_backoff_s = min(self._login_backoff_s * 2, LOGIN_BACKOFF_MAX_S)

    def _repeat_login_failure(self) -> AlarmdotcomException:
        """Build the error for a caller that arrives while the latest repair's failure still stands."""

        err = self._last_login_error

        if isinstance(err, (OtpRequired, MustConfigureMfa)):
            return err
        if isinstance(err, AuthenticationException):
            return AuthenticationFailed("A recent session repair was rejected; waiting before trying again.")
        return ServiceUnavailable("A recent session repair failed; waiting before trying again.")

    async def get_activity_history(
        self,
        start_time: datetime,
        end_time: datetime | None = None,
        page: int = 1,
        page_size: int = 100,
    ) -> list[HistoryEvent]:
        """
        Fetch activity history events in the given time range.

        Uses an entirely undocumented endpoint (`activity/activityDays`),
        reverse-engineered from the Alarm.com web app's own Activity page
        rather than found in any prior version of this library. Confirmed
        directly from real captured requests, not guessed from other
        endpoints' conventions - see the comments on individual parameters
        below for what's actually been observed.

        Unlike every other resource this library models, history events
        have no persistent state and never arrive over the websocket -
        they have to be actively polled, which is why this lives as a
        plain bridge-level method rather than a BaseController subclass
        (there is no ongoing "controller" of history events to maintain,
        no subscribe-to-live-updates behavior that would apply here).

        Args:
            start_time: earliest event to include (inclusive), aware datetime.
            end_time: latest event to include - omit (None) for "now",
                matching the real web app's own behavior of leaving this
                blank for its default view.
            page: 1-indexed page number - confirmed real parameter, the
                web app increments this to load older activity.
            page_size: confirmed real parameter; the web app itself uses
                100, kept as this method's own default to match.

        Returns:
            Every activity/history-event resource found in the response's
            `included` array - the response's own `data` array (grouped by
            day) is intentionally not modeled here, since nothing about
            the day-grouping itself is needed for any current use case.

        """

        params: dict[str, str] = {
            "debounceTimeMs": "1000",
            "startTime": start_time.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "endTime": end_time.strftime("%Y-%m-%dT%H:%M:%S.000Z") if end_time else "",
            "page": str(page),
            "pageSize": str(page_size),
            "searchString": "",
            "showOnlyOpenEyeEvents": "false",
        }

        response = await self.get("activity/activityDays", None, params=params)

        return [
            HistoryEvent(api_resource=resource)
            for resource in response.included
            if resource.type == ResourceType.HISTORY_EVENT.value
        ]

    @staticmethod
    def _build_light_discovery_path(light_ids: set[str]) -> str:
        """Build an ID-scoped light request, including for a single device."""
        if not light_ids:
            raise ValueError("At least one light ID is required.")
        return "devices/lights?" + urlencode(
            [("ids[]", device_id) for device_id in sorted(light_ids)]
        )

    async def fetch_active_system(self) -> System:
        """Identify the selected system without loading its devices."""
        await self._available_device_catalogs.initialize()
        if not self._available_device_catalogs.active_system_id:
            raise AuthenticationFailed("No active system found.")
        await self._systems.initialize()
        return self.active_system

    async def fetch_full_state(self) -> None:
        """Fetch full state from alarm.com."""
        await self.fetch_active_system()

        # Initialize the device catalog and partition controllers using the selected catalog ID.
        await self._device_catalogs.initialize(
            [self._available_device_catalogs.active_system_id]
        )
        await self._partitions.initialize()
        if self._auth_controller.has_trouble_conditions_service:
            await self._trouble_conditions.initialize()

        # 2. Gather device IDs for each device controller type
        device_ids_by_type: dict[type, list[str]] = {}
        for controller in self.resource_controllers:
            if controller.is_device_controller:
                resource_type = controller.resource_type
                # Use the system controller's items for device discovery
                # Within each relationship entry in relationships, we're looking at type in each ResourceIdentifier in data.
                if resource_type and (
                    relationships := self._systems.items[0].api_resource.relationships
                ):
                    for relationship in relationships.values():
                        for resource_identifier in relationship.data_list:
                            if resource_identifier.type == resource_type:
                                device_ids_by_type.setdefault(
                                    type(controller), []
                                ).append(resource_identifier.id)

        # Water detectors may be advertised by either inventory source.
        # Preserve catalog-only devices while allowing a direct read when the
        # system advertises one omitted from the catalog's included data.
        water_ids = set(device_ids_by_type.get(type(self._water_sensors), []))
        for catalog in self._device_catalogs.items:
            for relationship in (catalog.api_resource.relationships or {}).values():
                water_ids.update(item.id for item in relationship.data_list if item.type == ResourceType.WATER_SENSOR)
        water_ids.update(
            item.id for item in self._device_catalogs._included_resources  # noqa: SLF001
            if item.type == ResourceType.WATER_SENSOR
        )
        device_ids_by_type[type(self._water_sensors)] = sorted(water_ids)

        log.debug("Discovered device counts by type: %s", {kind: len(ids) for kind, ids in device_ids_by_type.items()})

        # 3. Initialize device controllers with discovered device IDs (or empty list)
        init_tasks = []
        for controller in self.resource_controllers:
            if controller.is_device_controller:
                ids = device_ids_by_type.get(type(controller), [])
                # Most controllers have already been initialized as dependents of the device catalog controller.
                # We're counting on the initialize() method to check if the controller is already initialized.
                # This entire process is to ensure that we don't hit the image sensor endpoint if we don't have
                # any image sensors. Doing so causes a 423 error.
                init_tasks.append(controller.initialize(target_device_ids=ids))
        if init_tasks:
            await asyncio.gather(*init_tasks)

        # Some providers reject an unscoped lights request with HTTP 423.
        # The Alarm.com web portal instead requests lights with explicit ids[].
        # Only use IDs actually advertised by the system/catalog; never guess IDs.
        if not self._lights.items:
            light_ids = set(device_ids_by_type.get(type(self._lights), []))
            light_ids.update(self._lights._target_device_ids)  # noqa: SLF001
            # Some accounts advertise light IDs in catalog relationships.
            for catalog in self._device_catalogs.items:
                for relationship in (catalog.api_resource.relationships or {}).values():
                    light_ids.update(
                        item.id for item in relationship.data_list
                        if item.type == ResourceType.LIGHT
                    )
            light_ids.update(
                item.id for item in self._device_catalogs._included_resources  # noqa: SLF001
                if item.type == ResourceType.LIGHT
            )
            if not light_ids:
                # Some system collection responses omit the lights relationship.
                # Request the active system's detail endpoint explicitly, matching
                # the Alarm.com web portal's light discovery sequence.
                try:
                    system_id = self._available_device_catalogs.active_system_id
                    log.debug(
                        "Light discovery: requesting active system detail for light IDs."
                    )
                    log.debug(
                        "Light discovery probe: requested system is present in loaded systems: %s.",
                        any(system.id == system_id for system in self._systems.items),
                    )
                    system_detail = await self.get(
                        "systems/systems", system_id,
                        light_discovery_system_id=system_id,
                    )
                    system_resources = (
                        system_detail.data
                        if isinstance(system_detail.data, list)
                        else [system_detail.data]
                    )
                    relationship_keys: set[str] = set()
                    light_entry_count = 0
                    for system_resource in system_resources:
                        relationships = system_resource.relationships or {}
                        relationship_keys.update(relationships)
                        lights_relationship = relationships.get("lights")
                        if lights_relationship:
                            entries = lights_relationship.data_list
                            light_entry_count += len(entries)
                            # The named lights relationship defines the device
                            # category. Do not discard its advertised IDs just
                            # because a provider uses a different type label.
                            light_ids.update(
                                item.id for item in entries
                                if isinstance(item.id, str) and item.id.strip()
                            )
                    log.debug(
                        "Light discovery: system detail returned %d light IDs; "
                        "lights relationship present: %s; relationship count: %d; "
                        "lights relationship entries: %d.",
                        len(light_ids),
                        "lights" in relationship_keys,
                        len(relationship_keys),
                        light_entry_count,
                    )
                except Exception as err:
                    log.warning(
                        "Light discovery: active system detail lookup failed (%s).",
                        type(err).__name__,
                    )
            if light_ids:
                try:
                    # Use ids[] even for one light (not /lights/{id}).
                    scoped_path = self._build_light_discovery_path(light_ids)
                    light_response = await self.get(scoped_path, None)
                    light_resources = (
                        light_response.data
                        if isinstance(light_response.data, list)
                        else [light_response.data]
                    )
                    await self._lights._refresh(pre_fetched=light_resources)  # noqa: SLF001
                    log.info("ID-scoped light discovery registered %d lights.", len(self._lights.items))
                except Exception as error:
                    log.warning("ID-scoped light discovery failed (%s).", type(error).__name__)
            else:
                # Preserve unscoped discovery for accounts where it works.
                # Some providers return HTTP 423, which is nonfatal.
                try:
                    response = await self.get(ResourceType.LIGHT, None)
                    resources = response.data if isinstance(response.data, list) else [response.data]
                    await self._lights._refresh(pre_fetched=resources)  # noqa: SLF001
                    log.info("Unscoped light discovery registered %d lights.", len(self._lights.items))
                except Exception:
                    log.debug("Unscoped light discovery unavailable; no known light IDs for scoped retry.")

    async def refresh_all_resources(self) -> None:
        """
        Force a re-fetch and re-publish of state for every already-initialized resource controller.

        fetch_full_state() (and the controller.initialize() calls it makes) is a one-time
        setup path: each controller's initialize() returns immediately if it has already run
        once, so calling fetch_full_state() again - e.g. from a periodic safety-net poll meant
        to catch state missed by a dropped WebSocket event - is a silent no-op. It does not
        raise, log a warning, or refresh anything.

        This method instead calls each controller's _refresh() directly, the same mechanism
        already used to catch up state when the WebSocket reconnects (see
        BaseController._base_handle_event). Unlike initialize(), _refresh() has no one-time
        guard and safely re-fetches and re-publishes RESOURCE_UPDATED events every time it's
        called.
        """

        refresh_tasks = [
            controller._refresh()  # noqa: SLF001
            for controller in self.resource_controllers
            if controller.initialized
        ]

        if not refresh_tasks:
            return

        results = await asyncio.gather(*refresh_tasks, return_exceptions=True)
        self.last_refresh_errors = sum(isinstance(result, Exception) for result in results)
        self.has_completed_refresh = True
        if not self.last_refresh_errors:
            self.last_successful_refresh = datetime.now(UTC)

        # One controller failing must not stop the others, but an authentication failure has to reach the
        # caller: it is how the hub learns that the session cannot be repaired and reauthentication is needed.
        # NotAuthorized is not one. It is Alarm.com's 406/423 for an endpoint this account cannot use (a feature
        # missing from the plan, a device type disabled), and the session is fine. Passing it up made the hub log in
        # again every few minutes for as long as that endpoint kept refusing.
        for result in results:
            if isinstance(result, AuthenticationException) and not isinstance(result, NotAuthorized):
                raise result
            if isinstance(result, NotAuthorized):
                log.debug("A controller refresh was refused by Alarm.com (not a login problem).")
            elif isinstance(result, Exception):
                log.warning("An Alarm.com controller refresh failed (%s); device data may be stale.", type(result).__name__)


    def request_reconcile(self, reason: str, delay_s: float = RECONCILE_DELAY_S) -> None:
        """
        Re-fetch device state shortly, coalescing a burst of requests into one fetch.

        WebSocket events are deltas with no replay, so any event that arrives while the socket is between
        connections is lost, and an OpenedClosed event only implies that the sensor ended closed. Each of those
        moments asks for a reconcile: one device-catalog request that carries every sensor, partition, lock,
        etc., applied under BaseController's guard so it cannot undo an event that arrived after it was sent.
        """

        self._reconcile_requested = True

        if self._reconcile_task is not None and not self._reconcile_task.done():
            # The running task re-checks the flag after its fetch, so a request made while that fetch is in
            # flight still gets a fetch that starts after it.
            return

        self._reconcile_task = asyncio.create_task(self._reconcile(reason, delay_s), name="Alarm.com reconcile")

    async def _reconcile(self, reason: str, delay_s: float) -> None:
        """Run requested reconciles until no new request arrived during the last fetch."""

        while self._reconcile_requested:
            await asyncio.sleep(delay_s)
            self._reconcile_requested = False

            if not self._initialized or not self._device_catalogs.initialized:
                return

            log.debug("Reconciling device state (%s).", reason)

            try:
                await self._device_catalogs._refresh()  # noqa: SLF001
                self.last_successful_reconcile = datetime.now(UTC)
            except Exception as err:
                # Do not log response bodies or account identifiers.
                self.reconcile_failures += 1
                log.warning("Alarm.com device reconciliation failed (%s); device data may be stale.", type(err).__name__)
                # Preserve any new request queued during this failed fetch.
                if not self._reconcile_requested:
                    return

    async def start_event_monitoring(
        self, ws_status_callback: EventBrokerCallbackT | None = None
    ) -> Callable | None:
        """Start real-time event monitoring."""

        await self._ws_controller.initialize()

        if ws_status_callback:
            return self.events.subscribe(
                EventBrokerTopic.CONNECTION_EVENT, ws_status_callback
            )

        return None

    def subscribe(
        self,
        callback: EventBrokerCallbackT,
        ids: list[str] | str | None = None,
    ) -> Callable[[], None]:
        """
        Subscribe to status changes for all resource controllers.

        Returns:
            function to unsubscribe.

        """
        return self.events.subscribe(
            [
                EventBrokerTopic.RESOURCE_ADDED,
                EventBrokerTopic.RESOURCE_DELETED,
                EventBrokerTopic.RESOURCE_UPDATED,
                EventBrokerTopic.CONNECTION_EVENT,
            ],
            callback,
            ids,
        )

    ###################
    # GET CONTROLLERS #
    ###################

    @property
    def lights(self) -> LightController:
        """Get the lights controller."""

        return self._lights

    @property
    def cameras(self) -> CameraController:
        """Get the cameras controller."""
        return self._cameras

    @property
    def garage_doors(self) -> GarageDoorController:
        """Get the garage doors controller."""
        return self._garage_doors

    @property
    def gates(self) -> GateController:
        """Get the gates controller."""
        return self._gates

    @property
    def image_sensors(self) -> ImageSensorController:
        """Get the image sensors controller."""
        return self._image_sensors

    @property
    def image_sensor_images(self) -> ImageSensorImageController:
        """Get the image sensor images controller."""
        return self._image_sensor_images

    @property
    def locks(self) -> LockController:
        """Get the locks controller."""
        return self._locks

    @property
    def partitions(self) -> PartitionController:
        """Get the partitions controller."""
        return self._partitions

    @property
    def sensors(self) -> SensorController:
        """Get the sensors controller."""
        return self._sensors

    @property
    def systems(self) -> SystemController:
        """Get the system controller."""
        return self._systems

    @property
    def remote_temperature_sensors(self) -> RemoteTemperatureSensorController:
        """Get the read-only remote temperature sensor controller."""
        return self._remote_temperature_sensors

    @property
    def thermostats(self) -> ThermostatController:
        """Get the thermostats controller."""
        return self._thermostats

    @property
    def trouble_conditions(self) -> TroubleConditionController:
        """Get the trouble conditions controller."""
        return self._trouble_conditions

    @property
    def water_sensors(self) -> WaterSensorController:
        """Get the water sensors controller."""
        return self._water_sensors

    @property
    def water_valves(self) -> WaterValveController:
        """Get the water valves controller."""
        return self._water_valves

    @property
    def water_meters(self) -> WaterMeterController:
        """Get the water meters controller."""
        return self._water_meters

    @property
    def auth_controller(self) -> AuthenticationController:
        """Get the authentication controller."""
        return self._auth_controller

    @property
    def ws_controller(self) -> WebSocketClient:
        """Get the websocket controller."""
        return self._ws_controller

    @property
    def device_catalogs(self) -> DeviceCatalogController:
        """Get the device catalogs controller."""
        return self._device_catalogs

    @property
    def resource_controllers(self) -> list[BaseController]:
        """Get all resource controllers."""

        # Build and return list of resource controllers by searching self for all attributes that inherit from
        # BaseController
        return [
            controller
            for controller in self.__dict__.values()
            if isinstance(controller, BaseController)
        ]

    def get_controller(self, resource_id: str) -> BaseController:
        """Get the resource controller for a given resource."""

        # Prefer the managed device if a water meter shares its raw ID.
        for controller in self.resource_controllers:
            if controller is not self._water_meters and resource_id in controller:
                return controller
        if resource_id in self._water_meters:
            return self._water_meters

        raise UnknownDevice(f"Couldn't find controller for: {resource_id}")

    ###################################
    ## PROPERTIES & RESOURCE FINDERS ##
    ###################################

    @property
    def initialized(self) -> bool:
        """Return whether bridge is initialized."""

        return self._initialized

    @property
    def active_system(self) -> System:
        """Get the active system."""

        if not self._available_device_catalogs.active_system_id:
            raise AuthenticationFailed("No active system found.")

        return self._systems[self._available_device_catalogs.active_system_id]

    @property
    def resources(self) -> dict[str, AdcResource]:
        """Get ADC resources across all controllers."""

        # Preserve legacy raw-ID lookup for valves and other managed devices.
        # Water meters remain individually accessible through water_meters.
        resources = {meter.id: meter for meter in self._water_meters}
        resources.update({
            resource.id: resource
            for controller in self.resource_controllers
            if controller is not self._water_meters
            for resource in controller.items
            if isinstance(resource, AdcResource)
        })
        return resources

    @property
    def managed_devices(
        self,
    ) -> dict[str, AdcDeviceResource[BaseManagedDeviceAttributes]]:
        """Get ADC resources across all controllers."""

        return {
            resource.id: resource
            for controller in self.resource_controllers
            for resource in controller.items
            if isinstance(resource, AdcDeviceResource)
            and isinstance(resource.attributes, BaseManagedDeviceAttributes)
        }

    ##########################################
    # REQUEST MANAGEMENT / CONTEXT FUNCTIONS #
    ##########################################

    async def __aenter__(self) -> AlarmBridge:
        """Return Context manager."""

        await self.initialize()

        await self.start_event_monitoring()

        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Exit context manager."""

        await self.close()

    async def close(self) -> None:
        """Close connection and cleanup."""

        await self._ws_controller.async_stop()
        self._partitions.cancel_state_rechecks()

        if self._reconcile_task is not None and self._reconcile_task is not asyncio.current_task():
            self._reconcile_task.cancel()
            await asyncio.gather(self._reconcile_task, return_exceptions=True)
        self._reconcile_task = None
        await self.events.async_stop()

        if self._websession:
            if self._session_factory is None:
                await self._websession.close()
            else:
                # Factory sessions borrow the host connector.
                self._websession.detach()
        self._websession = None
        self._initialized = False
        log.info("Connection to alarm.com closed.")

    #
    # REQUEST FUNCTIONS
    #

    def build_request_headers(
        self,
        accept_types: ResponseTypes | None = ResponseTypes.JSONAPI,
        *,
        use_ajax_key: bool = True,
        **kwargs: Any,
    ) -> Any:
        """Get session and build headers for request."""

        if "headers" not in kwargs:
            kwargs["headers"] = {}

        kwargs["headers"].update(
            {
                "User-Agent": f"ha-alarmdotcom/{__version__}" if not self.telus else (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36"
                ),
                "Referer": kwargs["headers"].get("Referer", f"{self.base_url}web/system/home"),
                "Connection": "keep-alive",
            }
        )

        if accept_types is not None:
            kwargs["headers"].update(accept_types.value)

        if use_ajax_key and self.ajax_key:
            kwargs["headers"].update({"Ajaxrequestuniquekey": self.ajax_key})

        return kwargs

    @contextlib.asynccontextmanager
    async def create_request(
        self,
        method: str,
        url: str,
        accept_types: ResponseTypes = ResponseTypes.JSONAPI,
        *,
        use_ajax_key: bool = True,
        use_default_headers: bool = True,
        use_mfa_cookie: bool = True,
        **kwargs: Any,
    ) -> AsyncIterator[aiohttp.ClientResponse]:
        """
        Make a request to the Alarm.com API.

        Returns a generator with aiohttp ClientResponse.
        """

        if self._websession is None:
            log.debug("Creating new websession.")
            self._websession = (self._session_factory or aiohttp.ClientSession)()

        if use_mfa_cookie and self._auth_controller.mfa_cookie and str(url).startswith(self.base_url):
            kwargs.setdefault("cookies", {}).update(
                {MFA_COOKIE_KEY: self._auth_controller.mfa_cookie}
            )

        if use_default_headers:
            kwargs = self.build_request_headers(
                accept_types=accept_types, use_ajax_key=use_ajax_key, **kwargs
            )

        async with self._websession.request(method, url, **kwargs) as resp:
            # Update anti-forgery cookie.

            # AFG cookie is not always used. This seems to depend on the specific Alarm.com vendor, so a missing
            # AFG key should not cause a failure.
            # Ref: https://www.alarm.com/web/system/assets/addon-tree-output/@adc/ajax/services/adc-ajax.js
            # When used, AFG is not always present in the response. Prior value should carry over until a new value
            # appears.
            #
            # As with the MFA cookie above, aiohttp follows redirects by default and resp.cookies only
            # exposes the Set-Cookie headers of the *last* response in the chain. Fall back to the session
            # cookie jar when afg is not on this response, otherwise a stale ajax_key can be carried over
            # and rejected by the server as "Invalid Anti Forgery" (403).

            new_afg: str | None = None
            if afg := resp.cookies.get("afg"):
                new_afg = afg.value
            elif self._websession is not None:
                for jar_cookie in self._websession.cookie_jar:
                    if jar_cookie.key == "afg" and jar_cookie.value:
                        new_afg = jar_cookie.value
                        break

            if new_afg and new_afg != self.ajax_key:
                self.ajax_key = new_afg

            # Update MFA cookie.
            # We need to store the MFA cookie locally in order to reauthenticate after a session timeout without
            # having to reprompt for an OTP.
            #
            # Alarm.com sets the twoFactorAuthenticationId cookie on the verifyTwoFactorCode /
            # trustTwoFactorDevice responses, but it is not always present on the final
            # ClientResponse: aiohttp follows redirects by default, and resp.cookies only exposes
            # the Set-Cookie headers of the *last* response in the chain. The session cookie jar,
            # however, accumulates cookies from every hop, so fall back to it when the cookie is
            # not on this response. Without this, OTP verification silently fails to produce a
            # token and login is rejected with "Could not find MFA cookie".

            new_mfa_cookie: str | None = None
            if resp_mfa_cookie := resp.cookies.get(MFA_COOKIE_KEY):
                new_mfa_cookie = resp_mfa_cookie.value
            elif self._websession is not None:
                for jar_cookie in self._websession.cookie_jar:
                    if jar_cookie.key == MFA_COOKIE_KEY and jar_cookie.value:
                        new_mfa_cookie = jar_cookie.value
                        break

            if new_mfa_cookie and new_mfa_cookie != self._auth_controller.mfa_cookie:
                log.debug("Got new token from MFA cookie.")
                self._auth_controller.mfa_cookie = new_mfa_cookie

            # Never log HTTP headers, bodies, cookies, OTPs, or response tokens.
            # Even DEBUG logs are routinely attached to public issue reports.
            log.debug("Alarm.com HTTP %s completed with status %s",
                      resp.request_info.method, resp.status)

            yield resp

    @contextlib.asynccontextmanager
    async def ws_connect(
        self,
        url: str,
        **kwargs: Any,
    ) -> AsyncIterator[aiohttp.ClientWebSocketResponse]:
        """
        Establish a WebSocket connection with Alarm.com.

        Returns a generator with aiohttp ClientWebSocketResponse.
        """
        if self._websession is None:
            raise NotInitialized(
                "Cannot initiate WebSocket connection without an existing session."
            )

        # Don't generate/use GET/POST request headers. WebSocket connection uses token in place of cookies, etc.

        if self._websession.closed or self._websession.connector is None:
            raise NotInitialized("Cannot initiate WebSocket connection with a closed session.")
        # Isolate HTTP phase budgets without changing concurrent REST requests.
        socket_session = aiohttp.ClientSession(
            connector=self._websession.connector, connector_owner=False,
            cookie_jar=self._websession.cookie_jar, headers=self._websession.headers,
            auth=self._websession.auth, trust_env=self._websession.trust_env,
            timeout=aiohttp.ClientTimeout(
                total=None, connect=WS_CONNECT_TIMEOUT_S,
                sock_connect=WS_CONNECT_TIMEOUT_S, sock_read=WS_UPGRADE_READ_TIMEOUT_S,
            ),
        )
        try:
            async with socket_session.ws_connect(url, **kwargs) as res:
                yield res
        finally:
            socket_session.detach()

    @overload
    async def request(
        self,
        method: str,
        url: str,
        accept_types: ResponseTypes,
        success_response_class: type[T],
        **kwargs: Any,
    ) -> T: ...

    @overload
    async def request(
        self,
        method: str,
        url: str,
        accept_types: ResponseTypes,
        success_response_class: type[SuccessDocument] = SuccessDocument,
        **kwargs: Any,
    ) -> SuccessDocument: ...

    async def request(
        self,
        method: str,
        url: str,
        accept_types: ResponseTypes = ResponseTypes.JSONAPI,
        success_response_class: type[T] | type[SuccessDocument] = SuccessDocument,
        *,
        allow_login_repair: bool = True,
        light_discovery_system_id: str | None = None,
        **kwargs: Any,
    ) -> T | SuccessDocument:
        """Make request to the api and return response data."""

        # Alarm.com's implementation violates the JSON:API spec by sometimes returning a modified error response
        # body with a non-200 response code.
        # This response still contains an "errors" object and should validate as a FailureDocument.

        # Snapshot the login generation before the request goes out. If this request later hits an
        # AuthenticationFailed, we compare against the current generation to detect whether another
        # concurrent task has already repaired the session for us.
        login_generation = self._login_generation

        log.info(
            "Requesting %s expecting %s as %s",
            method.upper(),
            accept_types,
            success_response_class.__name__,
        )

        try:
            async with self.create_request(
                method, url, accept_types, use_ajax_key=True, **kwargs
            ) as raw_resp:
                # Login reads can receive HTML errors instead of an API document.
                # Surface temporary HTTP errors so the bounded GET can retry.
                if _LOGIN_IN_PROGRESS.get() and method.lower() == "get" and (
                    raw_resp.status >= 500
                    or raw_resp.status == 408
                    or (raw_resp.status == 404 and url == _UPSTREAM_IDENTITY_URL)
                ):
                    raw_resp.raise_for_status()

                # Color PUTs can confirm with 204 and no document. Errors still
                # follow the normal status/schema checks and session-repair path.
                if method.lower() == "put" and raw_resp.status == 204:
                    return success_response_class.from_dict({"data": None})

                device_command = method.lower() == "post" and "/devices/" in url
                declined = device_command and raw_resp.status == 422

                # Load the response as JSON:API object.

                response: FailureDocument | JsonApiBaseElement | MetaDocument | None = (
                    None
                )

                try:
                    response_text = await raw_resp.text()
                    response = success_response_class.from_json(response_text)
                except json.JSONDecodeError:
                    # Triggered when the response is not valid JSON.
                    if declined:
                        raise CommandRejected([422]) from None
                    raise UnexpectedResponse("Response was not valid JSON.") from None
                except (ValueError, MissingField):
                    # Triggered when discriminator resolution fails or if field is missing in response.
                    pass

                if isinstance(response, success_response_class) and not declined:
                    if light_discovery_system_id is not None and log.isEnabledFor(logging.DEBUG):
                        try:
                            summary = summarize_light_discovery(
                                json.loads(response_text), response.data, light_discovery_system_id,
                            )
                            log.debug("Light discovery probe: %s", summary)
                        except Exception as probe_error:
                            # A diagnostic must never break discovery or log a payload-bearing exception.
                            log.debug("Light discovery probe unavailable (%s).", type(probe_error).__name__)
                    return response

                # JsonAPI and AdcMini failure responses evaluate to the standard JSON:API FailureDocument.
                try:
                    response = FailureDocument.from_json(await raw_resp.text())
                except (ValueError, MissingField):
                    if declined:
                        raise CommandRejected([422]) from None
                    log.warning("Failed to parse response as FailureDocument.")
                    raise UnexpectedResponse(
                        "Response did not match requested schema definition."
                    ) from None

                # "Successful" FailureDocument requests always return a 200 response code. Non-200 responses
                # indicate server failure.
                # "Successful" AdcMiniResponses requests return non-200 responses for "successful" failures like an
                # incorrect OTP code.

                if hasattr(response, "errors") and isinstance(
                    response, FailureDocument
                ):
                    # Retrieve errors from errors dict object.
                    error_codes = [
                        int(code)
                        for error in response.errors
                        if (code := str(error.code)).isascii() and code.isdecimal() and len(code) == 3
                    ]
                    if 422 not in error_codes and (
                        declined or (device_command and any(error.status == "422" for error in response.errors))
                    ):
                        error_codes.append(422)

                    # 406: Not Authorized For Ember, 423: Processing Error
                    if any(x in error_codes for x in [406, 423]):
                        log.info(
                            "Got a processing error. This may be caused by missing permissions, being on an "
                            "Alarm.com plan without support for a particular device type, or having a "
                            "device type disabled for this system."
                        )
                        raise NotAuthorized(
                            f"Method: {method}\nStatus Codes: "
                            f"{error_codes}"
                        )

                    # 401: Logged Out, 403: Invalid Anti Forgery
                    if any(x in [401, 403] for x in error_codes):
                        raise AuthenticationFailed(
                            f"Method: {method}\nStatus Codes: "
                            f"{error_codes}",
                            can_autocorrect=True,
                        )

                    # 409: Two Factor Authentication Required
                    if 409 in error_codes:
                        raise AuthenticationFailed(
                            f"Two factor authentication required.\nMethod: {method}\nStatus Codes: "
                            f"{error_codes}"
                        )

                    # 422 on a device command: Alarm.com declined it (e.g. not ready to arm). Keep only a coarse,
                    # safe category of the reason; titles and details can name zones, devices or the account.
                    if 422 in error_codes and device_command:
                        raise CommandRejected(error_codes, _command_rejection_reason(response.errors))

                    # 422: Wrong Two Factor Authentication Code
                    if 422 in error_codes:
                        raise AuthenticationFailed(
                            f"Method: {method}\nStatus Codes: "
                            f"{error_codes}"
                        )

                    raise UnexpectedResponse(
                        f"Method: {method}\nStatus Codes: "
                        f"{error_codes}"
                    )

                raw_resp.raise_for_status()

                # Bad things have happened if we reach this point.
                raise UnexpectedResponse

        except AuthenticationFailed as err:
            if not (err.can_autocorrect and allow_login_repair) or _LOGIN_IN_PROGRESS.get():
                raise

            await self._repair_session(login_generation)

        # Outside the except block, so an error on the retry keeps its own type instead of being reported as an
        # authentication failure, and the retry asks for the same response type as the original request.
        return await self.request(
            method,
            url,
            accept_types,
            success_response_class=success_response_class,
            allow_login_repair=False,
            light_discovery_system_id=light_discovery_system_id,
            **kwargs,
        )

    def _generate_request_url(
        self, path: ResourceType | str, id: str | set[str] | None
    ) -> str:
        """
        Generate endpoint URL for request.

        When path is a ResourceType, the URL is generated based on the resource type.
        When path is str, the path is appended to the end of the API base URL.
        """

        # Format path for appropriate resource type & pluralize.
        if isinstance(path, ResourceType):
            path = humps.camelize(path.value) + "s"
        # String paths are passed verbatim, including the identity endpoint slash.

        if isinstance(id, set) and len(id) == 1:
            id = id.pop()

        # Format path for single/multi/all.
        if isinstance(id, str):
            # Set path for single resource.
            path += f"/{id}"

        elif isinstance(id, set):
            # Explode IDs if id is a list.
            path += "?" + "&".join([f"ids[]={n}" for n in id])

        return f"{self.api_url}{path}"

    @overload
    async def get(
        self,
        path: ResourceType | str,
        id: str,
        *,
        mini_response: Literal[False] = ...,
        **kwargs: Any,
    ) -> AdcSuccessDocumentSingle: ...

    @overload
    async def get(
        self,
        path: ResourceType | str,
        id: set[str] | None,
        *,
        mini_response: Literal[False] = ...,
        **kwargs: Any,
    ) -> AdcSuccessDocumentMulti: ...

    @overload
    async def get(
        self,
        path: str,
        id: str | None,
        *,
        mini_response: Literal[True],
        **kwargs: Any,
    ) -> AdcMiniSuccessResponse: ...

    async def get(
        self,
        path: ResourceType | str,
        id: str | set[str] | None,
        *,
        mini_response: bool = False,
        **kwargs: Any,
    ) -> AdcSuccessDocumentSingle | AdcSuccessDocumentMulti | AdcMiniSuccessResponse:
        """
            Get resources from the server.

        Args:
            id:             the id(s) of the resource(s) to get.
                            If str, get one resource.
                            If set, get specified.
                            If None, get all.
                            requests for single devices must use the single device format
                            (/devices/locks/12345-098), not the multi-device format
                            (/devices/locks?id[]=12345-098).
            path:           the path of the resource to get.
                            If ResourceType, build path based on resource type.
                            If str, use as is in place of ResourceType-generated path.
            mini_response:  whether the endpoint returns a JSON:API compliant response
                            or an Alarm.com "mini" response.
            kwargs:         additional arguments to pass to the request.

        Returns:
            AdcSuccessDocumentMulti: the response from the server.

        """

        url = self._generate_request_url(path, id)
        login_read = _LOGIN_IN_PROGRESS.get()
        identity_lookup = login_read and path == "identities/" and id is None
        # The legacy identity URL and header workaround belongs to Alarm.com.
        # TELUS has its own authenticated session and must retain its provider
        # URL and normal headers, including during session-repair logins.
        upstream_identity_lookup = identity_lookup and not self.telus
        if upstream_identity_lookup:
            url = _UPSTREAM_IDENTITY_URL
        retry_limit = 1 if login_read else REQUEST_RETRY_LIMIT

        retries = 0
        while True:
            request_options = kwargs
            if upstream_identity_lookup and retries == 0:
                headers = {
                    "Accept": "application/vnd.api+json",
                    "User-Agent": "pyalarmdotcomajax/0.5.13",
                    "Referrer": "https://www.alarm.com/web/system/home",
                }
                if self.ajax_key:
                    headers["ajaxrequestuniquekey"] = self.ajax_key
                request_options = {
                    **kwargs,
                    "headers": headers,
                    "use_default_headers": False,
                    "use_mfa_cookie": False,
                }
            started = time.monotonic() if identity_lookup else 0.0
            if identity_lookup:
                if retries == 0:
                    identity_deadline = started + IDENTITY_LOOKUP_BUDGET_S
                    attempt_timeout: float | None = IDENTITY_FIRST_ATTEMPT_S
                else:
                    attempt_timeout = identity_deadline - started
            else:
                attempt_timeout = LOGIN_READ_TIMEOUT_S if login_read else None
            try:
                async with asyncio.timeout(attempt_timeout):
                    return await self.request(
                        method="get",
                        url=url,
                        accept_types=ResponseTypes.JSON
                        if mini_response
                        else ResponseTypes.JSONAPI,
                        success_response_class=AdcMiniSuccessResponse
                        if mini_response
                        else (
                            AdcSuccessDocumentSingle
                            if isinstance(id, str)
                            else AdcSuccessDocumentMulti
                        ),
                        **request_options,
                    )

            except (TimeoutError, aiohttp.ClientResponseError, aiohttp.ClientConnectionError) as e:
                if identity_lookup:
                    log.debug(
                        "Alarm.com identity lookup attempt %s failed after %.2fs (%s, HTTP status %s).",
                        retries + 1,
                        time.monotonic() - started,
                        type(e).__name__,
                        getattr(e, "status", None),
                    )
                if login_read and isinstance(e, aiohttp.ClientResponseError):
                    can_retry = (
                        e.status >= 500 or e.status == 408 or (e.status == 404 and identity_lookup)
                    )
                    if not can_retry:
                        raise
                if retries == retry_limit or (
                    identity_lookup and identity_deadline - time.monotonic() < IDENTITY_MIN_RETRY_S
                ):
                    raise ServiceUnavailable from e
                retries += 1
                if identity_lookup:
                    url = self._generate_request_url(path, id)
                if login_read:
                    log.debug("Retrying Alarm.com sign-in read (%s).", type(e).__name__)

    async def post(
        self,
        path: ResourceType | str,
        id: str | set[str] | None,
        action: str | None,
        *,
        mini_response: bool = False,
        **kwargs: Any,
    ) -> AdcSuccessDocumentSingle | AdcMiniSuccessResponse:
        """
        POST to server and return mashumaro deserialized AdcSuccessDocumentSingle or AdcMiniResponse.

        Convenience function that builds URLs based on resource type, ID, action, etc.
        """

        path = self._generate_request_url(path, id) + (f"/{action}" if action else "/")

        retries = 0
        while True:
            try:
                return await self.request(
                    method="post",
                    url=path,
                    accept_types=ResponseTypes.JSON
                    if mini_response
                    else ResponseTypes.JSONAPI,
                    success_response_class=AdcMiniSuccessResponse
                    if mini_response
                    else AdcSuccessDocumentSingle,
                    **kwargs,
                )

            except (TimeoutError, aiohttp.ClientResponseError) as e:
                if retries == SUBMIT_RETRY_LIMIT:
                    raise ServiceUnavailable from e
                retries += 1
                continue

    ############################
    ## RESOURCE PRETTY OUTPUT ##
    ############################

    @property
    def resources_pretty(self) -> Group:
        """Return pretty representation of resources in AlarmBridge."""

        return Group(
            *[
                x.resources_pretty
                for x in sorted(
                    self.resource_controllers, key=lambda x: x.__class__.__name__
                )
            ]
        )

    @property
    def resources_raw(self) -> Group:
        """Return raw JSON for all bridge resources."""

        return Group(
            *[
                x.resources_raw
                for x in sorted(
                    self.resource_controllers, key=lambda x: x.__class__.__name__
                )
            ]
        )
