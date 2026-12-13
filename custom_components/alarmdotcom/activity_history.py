"""
Activity feed and lock-unlock user attribution via Alarm.com's activity history endpoint.

Genuinely separate from every other piece of live state this integration
tracks: none of what this module covers (who unlocked a door, a general
account activity feed) is part of any device's ongoing state - it only
exists in Alarm.com's activity history (see _pyalarmdotcomajax's
AlarmBridge.get_activity_history), an entirely different, actively-polled
data source from the live websocket resource stream everything else in
this integration relies on.

Originally built for GitHub issue #79 (lock unlock attribution only);
extended to also fire a curated general activity feed on Home Assistant's
event bus and maintain a short rolling "recent activity" list, since the
poller already fetches every event Alarm.com logs - the lock-specific
tracking was just discarding everything else.

Lights and switches have no unlock-style attribution - Alarm.com's own
system does not attribute those to a specific user at all, only knowing
that a device was turned on/off, not by whom. This is confirmed
integration-owner domain knowledge, not a gap in what this poller checks
for.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, TypedDict

import _pyalarmdotcomajax as pyadc
from _pyalarmdotcomajax.events import CameraDetectionMessage
from homeassistant.core import callback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from .const import CONF_ACTIVITY_POLL_INTERVAL, CONF_OPTIONS_DEFAULT, DOMAIN

if TYPE_CHECKING:
    from .hub import AlarmHub

_LOGGER = logging.getLogger(__name__)

# How far back to look on the very first poll after startup - covers
# anything that happened while Home Assistant was offline or restarting,
# without re-processing the account's entire activity history.
INITIAL_LOOKBACK = timedelta(minutes=5)
HISTORY_PAGE_SIZE = 100

# Default poll interval, used until a user configures their own via the
# options flow (see config_flow.py's ADCOptionsFlowHandler.async_step_polling).
# Deliberately more frequent than the 5-minute periodic full-state refresh
# hub.py already runs, since "who unlocked the door" needs to feel prompt
# for a welcome-home automation (e.g. TTS on a speaker), not just
# eventually-consistent.
#
# This polls an entirely undocumented endpoint with zero confirmed rate
# limit information - 15 seconds is a real, deliberate tradeoff (4x the
# request volume of the 60-second interval this shipped with initially),
# made because a welcome-home automation genuinely benefits from a
# tighter response time, not chosen without weighing the risk. The web
# app's own request carries debounceTimeMs=1000, suggesting the endpoint
# is built to tolerate fairly frequent calls, but that's an inference
# from one observed request, not a confirmed rate limit. Being
# configurable (rather than just a hardcoded constant) exists specifically
# so this can be dialed back by anyone who hits an actual problem, without
# needing a code change.
DEFAULT_POLL_INTERVAL_SECONDS = CONF_OPTIONS_DEFAULT[CONF_ACTIVITY_POLL_INTERVAL]

# Home Assistant event bus event type fired for every curated activity event.
EVENT_ACTIVITY = f"{DOMAIN}_activity"

# How many recent events to keep for the "Recent Activity" sensor's
# attribute - a glanceable list, not a full history browser.
RECENT_ACTIVITY_MAX_LEN = 10

# Curated allow-list of event_type_name values considered "significant"
# enough to fire on the event bus and appear in the recent-activity list,
# regardless of which device they came from. A deliberate default, not a
# claim of completeness - real captured data showed roughly one event
# every 2-3 minutes during ordinary evening activity, much of it
# genuinely noisy for automation purposes (every light interaction fires
# twice - once for the "[Web] Command:" and once for the resulting state
# change; doorbell motion and button presses fire constantly). This list
# favors clearly-significant, low-frequency event types over completeness.
#
# Garage door open/close is deliberately NOT in this set - see
# GARAGE_DOOR_EVENT_TYPES below for why it needs a different check.
#
# Deliberately excluded, and why:
# - LightTurnedOn/LightTurnedOff, ButtonPressed: high-frequency, and
#   Alarm.com does not attribute these to a user at all (see module
#   docstring), so they carry less unique value than the events below.
# - The "[Web] Command: ..." pseudo-events (eventType == -1, "Unknown"):
#   redundant with the resulting state-change event these are always
#   paired with (e.g. "[Web] Command: Disarm" + "Disarmed by Web").
# - SuccessfulWebsiteLogin, SensorLeftOpenRule/Restoral: account/session
#   or rule-engine noise, not device activity.
ACTIVITY_FEED_EVENT_TYPES = frozenset(
    {
        "ArmedAway",
        "ArmedStay",
        "ArmedNight",  # inferred to exist alongside ArmedStay/ArmedAway - not directly confirmed from captured data.
        "Disarmed",
        "DoorLocked",
        "DoorUnlocked",
        "VideoCameraTriggered",
    }
)

# Event type names used for garage door open/close - handled separately
# from ACTIVITY_FEED_EVENT_TYPES above because these same names are also
# used by ordinary window/door sensors (both share identical
# event_type_name values in captured data). A garage door event only
# qualifies for the curated feed if its global_device_id also matches one
# of this account's known garage door resources - see
# hub.api.garage_doors, the same controller cover.py already uses to set
# up garage door entities, cross-referenced the same way
# known_lock_ids is used for lock unlock attribution.
GARAGE_DOOR_EVENT_TYPES = frozenset({"Opened", "Closed", "OpenedClosed"})

# Ordinary door/window contact sensors emit these same event_type_name values.
# They are deliberately kept OUT of the curated feed — a busy house would drown
# the Recent Activity display, which is why they were excluded to begin with.
# They ARE fired on the event bus, because this poll is an independent path to
# the same physical events: when the WebSocket route drops a contact-sensor
# state update, an automation triggering on that door has no other source for
# it (#94). Firing the bus event costs the display nothing and gives those
# automations something to hold on to.
CONTACT_SENSOR_EVENT_TYPES = GARAGE_DOOR_EVENT_TYPES


class RecentActivityEntry(TypedDict):
    """One entry in the recent-activity rolling list."""

    description: str
    event_type_name: str
    device_description: str
    event_date: str


class LockUnlockRecord(TypedDict):
    """The most recently tracked unlock for a single lock resource."""

    unlocked_by: str | None
    unlock_method: str | None
    unlocked_at: datetime


class ActivityFeedTracker:
    """Polls Alarm.com's activity history for lock-unlock attribution and a curated general activity feed."""

    def __init__(self, hub: AlarmHub) -> None:
        """Initialize the tracker for one hub."""

        self.hub = hub
        self._started_at = dt_util.utcnow()
        self._poll_lock = asyncio.Lock()
        self._seen_events: dict[tuple[str, ...], datetime] = {}
        self._camera_events: dict[tuple[tuple[str, ...], int], datetime] = {}
        self._mechanical_events: deque[tuple[str, str]] = deque(maxlen=128)
        self._reconciled_activity: deque[tuple[str, str, str]] = deque(maxlen=256)
        self._last_poll_end: datetime = dt_util.utcnow() - INITIAL_LOOKBACK
        # resource_id -> LockUnlockRecord. unlocked_by is None both when
        # the unlock wasn't a keypad-code unlock at all and when
        # Alarm.com didn't attribute it to a specific person - see
        # HistoryEventAttributes.unlocked_by_name for why those two cases
        # are deliberately not distinguished. unlock_method is a
        # separate, more reliable signal for "was this a keypad entry"
        # specifically, added in response to real feedback (#79) that
        # unlocked_by doesn't get cleared by every subsequent unlock,
        # since not every unlock method generates its own loggable event
        # for every lock model.
        self._last_unlock: dict[str, LockUnlockRecord] = {}
        self._recent_activity: deque[RecentActivityEntry] = deque(maxlen=RECENT_ACTIVITY_MAX_LEN)
        self._change_listeners: list[Callable[[], None]] = []
        self._unsub_timer: Callable[[], None] | None = None

    def get_last_unlock(self, resource_id: str) -> LockUnlockRecord | None:
        """Return the most recently tracked unlock record for resource_id, if any."""

        return self._last_unlock.get(resource_id)

    def get_recent_activity(self) -> list[RecentActivityEntry]:
        """Return the most recent curated activity events, newest first."""

        return list(reversed(self._recent_activity))

    @callback
    def add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Register a callback invoked whenever new attribution or activity is found. Returns an unsubscribe function."""

        self._change_listeners.append(listener)

        @callback
        def _unsubscribe() -> None:
            self._change_listeners.remove(listener)

        return _unsubscribe

    def async_start(self) -> None:
        """Begin periodic polling, at the user-configured interval if one is set."""

        interval_seconds = self.hub.config_entry.options.get(
            CONF_ACTIVITY_POLL_INTERVAL, DEFAULT_POLL_INTERVAL_SECONDS
        )
        self._unsub_timer = async_track_time_interval(
            self.hub.hass, self.async_poll, timedelta(seconds=interval_seconds)
        )

    def async_stop(self) -> None:
        """Stop periodic polling."""

        if self._unsub_timer is not None:
            self._unsub_timer()
            self._unsub_timer = None

    async def async_poll(self, _now: datetime | None = None) -> None:
        """Serialize history reads; the lookback covers a skipped overlapping tick."""
        if self._poll_lock.locked():
            return
        async with self._poll_lock:
            await self._async_poll()

    @staticmethod
    def _event_key(event: pyadc.HistoryEvent) -> tuple[str, ...]:
        """Prefer the stable history ID, with a timestamp-scoped legacy fallback."""
        if isinstance(event.id, str) and event.id:
            return ("id", event.id)
        attrs = event.attributes
        return ("event", attrs.global_device_id, attrs.event_type_name, attrs.event_date)

    def _publish_camera_detection(self, event: pyadc.HistoryEvent, now: datetime) -> None:
        """Deliver new, explicit camera classifications without replaying startup history."""
        attrs = event.attributes
        classification = attrs.ov_classification
        if type(classification) is not int or not isinstance(attrs.global_device_id, str) or not attrs.global_device_id:
            return
        if attrs.event_type not in (-1, 71) or attrs.event_type_name not in ("Unknown", "VideoCameraTriggered"):
            return
        if attrs.event_type == -1 and attrs.event_type_name == "Unknown":
            return
        occurred_at = dt_util.parse_datetime(attrs.event_date)
        if occurred_at is None or occurred_at.tzinfo is None:
            return
        if not self._started_at <= occurred_at <= now or now - occurred_at > INITIAL_LOOKBACK:
            return
        key = (self._event_key(event), classification)
        already_seen = key in self._camera_events
        self._camera_events[key] = now
        if already_seen:
            return
        self.hub.api.events.publish(CameraDetectionMessage(
            id=attrs.global_device_id, classification=classification, occurred_at=occurred_at,
        ))

    async def _async_poll(self) -> None:
        """
        Fetch activity history since the last poll, update lock attribution, and fire curated feed events.

        Deliberately never raises - a failed poll (including against this
        undocumented endpoint returning something unexpected) should be
        logged and retried next interval, not crash the periodic timer or
        take down anything else in the integration.
        """

        poll_end = dt_util.utcnow()
        poll_start = min(self._last_poll_end, poll_end - INITIAL_LOOKBACK)

        try:
            events = []
            page = 1
            page_keys: set[tuple[tuple[str, ...], ...]] = set()
            while True:
                batch = await self.hub.api.get_activity_history(
                    start_time=poll_start, end_time=poll_end, page=page, page_size=HISTORY_PAGE_SIZE,
                )
                keys = tuple(self._event_key(event) for event in batch)
                if keys and keys in page_keys:
                    _LOGGER.warning("Activity history pagination did not advance; retrying without partial delivery.")
                    return
                page_keys.add(keys)
                events.extend(batch)
                if len(batch) < HISTORY_PAGE_SIZE:
                    break
                page += 1
        except Exception as err:
            _LOGGER.debug("Activity poll failed (%s), will retry next interval.", type(err).__name__)
            return

        self._last_poll_end = poll_end
        # Keep every ID still relevant to this query window. A fixed-size FIFO
        # can evict IDs while a busy account is still returning them in overlap.
        # Use poll_start so an outage does not expire IDs before its retry reads.
        self._seen_events = {key: seen for key, seen in self._seen_events.items() if seen >= poll_start}
        self._camera_events = {key: seen for key, seen in self._camera_events.items() if seen >= poll_start}

        known_lock_ids = {lock.id for lock in self.hub.api.locks}
        known_garage_door_ids = {door.id for door in self.hub.api.garage_doors}
        known_sensor_ids = {sensor.id for sensor in self.hub.api.sensors}
        changed = False
        reconcile = False
        matched_unlock_count = 0
        feed_count = 0

        for event in events:
            # Classification can arrive after the initial history record. Retry it
            # before ordinary feed deduplication, and deduplicate only valid evidence.
            self._publish_camera_detection(event, poll_end)
            event_key = self._event_key(event)
            already_seen = event_key in self._seen_events
            self._seen_events[event_key] = poll_end
            if already_seen:
                continue
            event_type_name = event.attributes.event_type_name

            # History can arrive late. Never replay a historical unlock or contact
            # as current state. Request one fresh catalog for the entire poll.
            device_id = event.attributes.global_device_id
            if (
                (device_id in known_lock_ids and event_type_name in {"DoorLocked", "DoorUnlocked"})
                or (device_id in known_sensor_ids and event_type_name in CONTACT_SENSOR_EVENT_TYPES)
            ):
                key = (device_id, event_type_name, event.attributes.event_date)
                if key not in self._reconciled_activity:
                    self._reconciled_activity.append(key)
                    reconcile = True

            # An activity record cannot establish the current physical lock state.
            # Require a known lock and the specific observed provider message.
            if device_id in known_lock_ids and (
                event_type_name == "LockMechanicalIssue"
                or (event.attributes.description or "").strip().casefold() == "unable to lock/unlock (mechanical issue)"
            ):
                failure = (device_id, event.attributes.event_date)
                if failure not in self._mechanical_events:
                    self._mechanical_events.append(failure)
                    self._fire_activity_event(event, event_name="LockMechanicalIssue")
                    reconcile = True
                    feed_count += 1
                continue

            is_curated = event_type_name in ACTIVITY_FEED_EVENT_TYPES
            is_curated_garage_event = (
                event_type_name in GARAGE_DOOR_EVENT_TYPES
                and event.attributes.global_device_id in known_garage_door_ids
            )

            if is_curated or is_curated_garage_event:
                feed_count += 1
                self._fire_activity_event(event)
            elif (
                event_type_name in CONTACT_SENSOR_EVENT_TYPES
                and event.attributes.global_device_id in known_sensor_ids
            ):
                # Bus event only — the curated display stays as it was.
                self._fire_activity_event(event, feed=False)

            if event_type_name != "DoorUnlocked":
                continue

            resource_id = event.attributes.global_device_id
            if resource_id not in known_lock_ids:
                continue

            matched_unlock_count += 1
            unlocked_at = dt_util.parse_datetime(event.attributes.event_date) or poll_end
            existing = self._last_unlock.get(resource_id)
            if existing is not None and existing["unlocked_at"] >= unlocked_at:
                # Already have a same-or-newer record for this lock - a
                # real scenario given start_time/end_time windows can
                # overlap slightly between polls (a caught-up-but-not-yet-
                # advanced last_poll_end), not just a defensive check.
                continue

            self._last_unlock[resource_id] = {
                "unlocked_by": event.attributes.unlocked_by_name,
                "unlock_method": event.attributes.unlock_method,
                "unlocked_at": unlocked_at,
            }
            changed = True

            # Deliberately INFO, not debug: this only fires on a real,
            # new unlock event - not every poll - so it's a useful,
            # non-noisy confirmation the whole pipeline is actually
            # working, visible without needing debug logging turned on
            # or a live test to check.
            _LOGGER.info(
                "Lock activity: %s unlocked (attributed to: %s, method: %s)",
                resource_id,
                event.attributes.unlocked_by_name or "unknown/unattributed",
                event.attributes.unlock_method or "unknown",
            )

        # Debug-level per-poll summary - not useful at normal log levels
        # (would just be noise every poll), but confirms the poller is
        # alive and fetching successfully when debug logging is actually
        # turned on to investigate something.
        _LOGGER.debug(
            "Activity poll completed: %s event(s) fetched, %s matched a known lock, %s matched the "
            "curated feed, window %s to %s.",
            len(events),
            matched_unlock_count,
            feed_count,
            poll_start.isoformat(),
            poll_end.isoformat(),
        )

        if reconcile:
            self.hub.api.request_reconcile("contact or lock activity history")
        if changed or feed_count:
            self._notify_listeners()

    def _fire_activity_event(self, event: pyadc.HistoryEvent, *, feed: bool = True, event_name: str | None = None) -> None:
        """
        Fire an event on Home Assistant's event bus.

        ``feed=False`` fires the bus event without adding the entry to the
        recent-activity list — for event types that automations need but that
        would be noise in the curated display.
        """

        attrs = event.attributes
        entry: RecentActivityEntry = {
            "description": attrs.description,
            "event_type_name": event_name or attrs.event_type_name,
            "device_description": attrs.device_description,
            "event_date": attrs.event_date,
        }
        if feed:
            # Overlapping history can discover an older record late. Keep the
            # display ordered by occurrence time rather than delivery time.
            def occurred(item: RecentActivityEntry) -> float:
                when = dt_util.parse_datetime(item["event_date"])
                return when.timestamp() if when is not None and when.tzinfo is not None else float("-inf")

            entries = sorted([*self._recent_activity, entry], key=occurred)
            self._recent_activity.clear()
            self._recent_activity.extend(entries[-RECENT_ACTIVITY_MAX_LEN:])
        self.hub.hass.bus.async_fire(
            EVENT_ACTIVITY,
            {
                "description": attrs.description,
                "event_type_name": event_name or attrs.event_type_name,
                "device_id": attrs.global_device_id,
                "device_description": attrs.device_description,
                "event_date": attrs.event_date,
            },
        )

    def _notify_listeners(self) -> None:
        for listener in self._change_listeners:
            listener()
