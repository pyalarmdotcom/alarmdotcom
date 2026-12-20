"""Camera classifications must come from per-event evidence, not notification filters."""
import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.alarmdotcom import activity_history, camera_detection
from custom_components.alarmdotcom._pyalarmdotcomajax.models.jsonapi import Resource
from custom_components.alarmdotcom.activity_history import ActivityFeedTracker

EventBroker = activity_history.pyadc.EventBroker
HistoryEvent = activity_history.pyadc.HistoryEvent
HistoryEventAttributes = HistoryEvent.attributes_type


@pytest.mark.parametrize("classification", ["person", "animal", "vehicle"])
async def test_notification_filter_list_never_creates_detection(hass, classification):
    """The issue195 three-class list is not evidence for three detected objects."""
    sensor = camera_detection.CameraDetectionSensor(SimpleNamespace(available=True), "camera-a", classification)
    sensor.hass = hass
    sensor.async_write_ha_state = MagicMock()
    try:
        sensor._handle_activity(camera_detection.DeviceActivityMessage(
            id="camera-a", event_type=71, extra="cnff=Human,Animal,Vehicle",
        ))
        assert not sensor.is_on
    finally:
        sensor._stop_timer()


BASE = datetime(2026, 12, 12, 18, 0, tzinfo=UTC)


def _event(classification, *, camera="camera-a", event_id="event-1", seconds=10, event_type=71, name="VideoCameraTriggered"):
    """Build the observed web history resource, not an invented WebSocket frame."""
    return HistoryEvent(api_resource=Resource.from_dict({
        "id": event_id, "type": "activity/history-event",
        "attributes": {"globalDeviceId": camera, "eventType": event_type,
                       "eventTypeName": name, "eventDate": (BASE + timedelta(seconds=seconds)).isoformat(),
                       "ovClassification": classification},
    }))


async def _setup(hass, monkeypatch):
    clock = [BASE]
    monkeypatch.setattr(activity_history.dt_util, "utcnow", lambda: clock[0])
    api = SimpleNamespace(locks=[], sensors=[], garage_doors=[], events=EventBroker(),
                          get_activity_history=AsyncMock(return_value=[]), request_reconcile=MagicMock())
    hub = SimpleNamespace(api=api, hass=hass, available=True, config_entry=SimpleNamespace(options={}))
    tracker = ActivityFeedTracker(hub)
    sensors = {}
    for camera in ("camera-a", "camera-b"):
        for classification in ("person", "vehicle", "animal", "package"):
            sensor = camera_detection.CameraDetectionSensor(hub, camera, classification)
            sensor.hass = hass
            sensor.async_write_ha_state = MagicMock()
            await sensor.async_added_to_hass()
            sensors[camera, classification] = sensor
    return clock, api, tracker, sensors


def _stop(sensors):
    for sensor in sensors.values():
        sensor._stop_timer()


@pytest.mark.parametrize(("value", "expected"), [(0, 0), (1, 1), (101, 101), (None, None), (True, None), (False, None), ("1", None), (1.5, None), ([], None), ({}, None)])
def test_history_classification_preserves_only_explicit_integer_values(value, expected):
    """Do not coerce booleans, strings or malformed metadata into valid classes."""
    attrs = HistoryEventAttributes.from_dict({"ovClassification": value})
    assert attrs.ov_classification == expected


@pytest.mark.parametrize(("value", "expected"), [(0, "person"), (1, "vehicle"), (101, "animal"), (4, "package"), (104, "person"), (103, "vehicle"), (102, "vehicle"), (105, "person")])
async def test_explicit_history_classification_activates_only_its_camera_and_class(hass, monkeypatch, value, expected):
    """Deliver real model classifications through the broker to actual sensors."""
    clock, api, tracker, sensors = await _setup(hass, monkeypatch)
    try:
        clock[0] = BASE + timedelta(seconds=20)
        # The untrusted three-class notification must not produce any pulse.
        api.events.publish(camera_detection.DeviceActivityMessage(id="camera-a", event_type=71, extra="cnff=Human,Animal,Vehicle"))
        assert not any(s.is_on for s in sensors.values())
        api.get_activity_history.return_value = [_event(value)]
        await tracker.async_poll()
        assert {key for key, sensor in sensors.items() if sensor.is_on} == {("camera-a", expected)}
        await tracker.async_poll()
        assert sensors["camera-a", expected].async_write_ha_state.call_count == 1
    finally:
        _stop(sensors)


async def test_late_classification_updates_existing_record_without_repeating_activity_feed(hass, monkeypatch):
    """Allow classification to arrive after the first copy of a history record."""
    clock, api, tracker, sensors = await _setup(hass, monkeypatch)
    feed = []
    hass.bus.async_listen(activity_history.EVENT_ACTIVITY, lambda event: feed.append(event.data))
    try:
        clock[0] = BASE + timedelta(seconds=20)
        api.get_activity_history.return_value = [_event(None)]
        await tracker.async_poll()
        assert not any(s.is_on for s in sensors.values())
        clock[0] += timedelta(seconds=15)
        api.get_activity_history.return_value = [_event(1)]
        await tracker.async_poll()
        await hass.async_block_till_done()
        assert sensors["camera-a", "vehicle"].is_on
        assert len(feed) == 1
        assert api.get_activity_history.call_args.kwargs["start_time"] <= BASE + timedelta(seconds=10)
    finally:
        _stop(sensors)


async def test_late_history_is_found_after_an_earlier_successful_empty_poll(hass, monkeypatch):
    """The overlap must request the timestamp of a late-indexed history event."""
    clock, api, tracker, sensors = await _setup(hass, monkeypatch)
    try:
        clock[0] = BASE + timedelta(seconds=20)
        await tracker.async_poll()
        clock[0] += timedelta(seconds=15)
        api.get_activity_history.return_value = [_event(1)]
        await tracker.async_poll()
        assert api.get_activity_history.call_args.kwargs["start_time"] < BASE + timedelta(seconds=10)
        assert sensors["camera-a", "vehicle"].is_on
    finally:
        _stop(sensors)


async def test_precise_live_detection_and_older_history_do_not_double_pulse(hass, monkeypatch):
    """Preserve low-latency detections and reject duplicate or older history."""
    clock, api, tracker, sensors = await _setup(hass, monkeypatch)
    try:
        clock[0] = BASE + timedelta(seconds=12)
        api.events.publish(camera_detection.DeviceActivityMessage(
            id="camera-a", event_type=210, extra="category=1", event_date_utc=(BASE+timedelta(seconds=10)).isoformat(),
        ))
        clock[0] += timedelta(seconds=8)
        api.get_activity_history.return_value = [_event(1)]
        await tracker.async_poll()
        vehicle = sensors["camera-a", "vehicle"]
        assert vehicle.async_write_ha_state.call_count == 1
        # A genuinely later recorded event must still be delivered.
        api.get_activity_history.return_value = [_event(1, event_id="event-2", seconds=18)]
        await tracker.async_poll()
        assert vehicle.async_write_ha_state.call_count == 2
    finally:
        _stop(sensors)


@pytest.mark.parametrize(("value", "seconds", "event_type", "name"), [
    (None, 10, 71, "VideoCameraTriggered"), (True, 10, 71, "VideoCameraTriggered"),
    (2, 10, 71, "VideoCameraTriggered"), (99999, 10, 71, "VideoCameraTriggered"),
    (1, -10, 71, "VideoCameraTriggered"), (1, 60, 71, "VideoCameraTriggered"),
    (1, 10, 15, "DoorUnlocked"), (1, 10, 71, "DoorUnlocked"),
])
async def test_unknown_unclassified_stale_future_and_non_camera_records_never_pulse(hass, monkeypatch, *, value, seconds, event_type, name):
    """Only recent, camera-scoped and explicitly classified activity may pulse."""
    clock, api, tracker, sensors = await _setup(hass, monkeypatch)
    try:
        clock[0] = BASE + timedelta(seconds=20)
        api.get_activity_history.return_value = [_event(value, seconds=seconds, event_type=event_type, name=name)]
        await tracker.async_poll()
        assert not any(s.is_on for s in sensors.values())
    finally:
        _stop(sensors)


async def test_history_pagination_is_complete_before_delivery_and_retries_failed_page(hass, monkeypatch):
    """A failed later page must not commit partial history or advance its cursor."""
    clock, api, tracker, sensors = await _setup(hass, monkeypatch)
    monkeypatch.setattr(activity_history, "HISTORY_PAGE_SIZE", 1)
    try:
        clock[0] = BASE + timedelta(seconds=20)
        event = _event(1)
        api.get_activity_history.side_effect = [[event], TimeoutError("PRIVATE-SENTINEL")]
        checkpoint = tracker._last_poll_end
        await tracker.async_poll()
        assert tracker._last_poll_end == checkpoint
        assert not any(s.is_on for s in sensors.values())
        api.get_activity_history.side_effect = [[event], []]
        await tracker.async_poll()
        assert api.get_activity_history.call_args.kwargs["page"] == 2
        assert sensors["camera-a", "vehicle"].is_on
    finally:
        _stop(sensors)


async def test_overlapping_polls_share_one_inflight_history_read(hass, monkeypatch):
    """Skip overlapping requests while preserving one delivery of the result."""
    clock, api, tracker, sensors = await _setup(hass, monkeypatch)
    entered, release = asyncio.Event(), asyncio.Event()
    async def fetch(**_kwargs):
        entered.set()
        await release.wait()
        return [_event(1)]
    api.get_activity_history.side_effect = fetch
    try:
        clock[0] = BASE + timedelta(seconds=20)
        task = asyncio.create_task(tracker.async_poll())
        await entered.wait()
        await tracker.async_poll()
        assert api.get_activity_history.await_count == 1
        release.set()
        await task
        assert sensors["camera-a", "vehicle"].async_write_ha_state.call_count == 1
    finally:
        release.set()
        _stop(sensors)


async def test_delayed_detection_reports_occurrence_time_and_source(hass, monkeypatch):
    """Expose the actual occurrence time rather than polling time."""
    clock, api, tracker, sensors = await _setup(hass, monkeypatch)
    try:
        clock[0] = BASE + timedelta(seconds=40)
        api.get_activity_history.return_value = [_event(1)]
        await tracker.async_poll()
        assert sensors["camera-a", "vehicle"].extra_state_attributes == {
            "last_detection_at": (BASE + timedelta(seconds=10)).isoformat(),
            "classification_source": "activity_history",
            "reported_classifications": "vehicle",
        }
    finally:
        _stop(sensors)


@pytest.mark.parametrize("timestamp", ["invalid", "2026-12-12T18:00:10", "2026-12-12T18:00:10+00:00"])
async def test_malformed_naive_or_expired_live_time_never_pulses(hass, monkeypatch, timestamp):
    """Reject malformed, ambiguous or expired explicit event timestamps."""
    clock, api, _tracker, sensors = await _setup(hass, monkeypatch)
    try:
        clock[0] = BASE + timedelta(minutes=6)
        api.events.publish(camera_detection.DeviceActivityMessage(
            id="camera-a", event_type=210, extra="category=1", event_date_utc=timestamp,
        ))
        assert not any(sensor.is_on for sensor in sensors.values())
    finally:
        _stop(sensors)


async def test_late_feed_backfill_keeps_occurrence_order(hass, monkeypatch):
    """Keep late backfill from replacing newer activity at the top of the feed."""
    clock, api, tracker, sensors = await _setup(hass, monkeypatch)
    try:
        clock[0] = BASE + timedelta(seconds=40)
        api.get_activity_history.return_value = [_event(None, event_id="new", seconds=30)]
        await tracker.async_poll()
        api.get_activity_history.return_value = [_event(None, event_id="old", seconds=10)]
        await tracker.async_poll()
        assert [item["event_date"] for item in tracker._recent_activity] == [
            (BASE + timedelta(seconds=10)).isoformat(),
            (BASE + timedelta(seconds=30)).isoformat(),
        ]
    finally:
        _stop(sensors)


async def test_repeated_history_page_does_not_commit_partial_history(hass, monkeypatch):
    """Reject a server repeating the same page without committing partial history."""
    clock, api, tracker, sensors = await _setup(hass, monkeypatch)
    monkeypatch.setattr(activity_history, "HISTORY_PAGE_SIZE", 1)
    try:
        clock[0] = BASE + timedelta(seconds=20)
        checkpoint = tracker._last_poll_end
        api.get_activity_history.return_value = [_event(1)]
        await tracker.async_poll()
        assert api.get_activity_history.await_count == 2
        assert tracker._last_poll_end == checkpoint
        assert not tracker._seen_events
        assert not any(sensor.is_on for sensor in sensors.values())
    finally:
        _stop(sensors)


async def test_large_history_window_reads_past_ten_pages(hass, monkeypatch):
    """A busy account must not get permanently stuck at an arbitrary page limit."""
    clock, api, tracker, sensors = await _setup(hass, monkeypatch)
    monkeypatch.setattr(activity_history, "HISTORY_PAGE_SIZE", 1)
    try:
        clock[0] = BASE + timedelta(seconds=40)
        api.get_activity_history.side_effect = [
            [_event(None, event_id=f"event-{index}")] for index in range(12)
        ] + [[_event(1, event_id="classified")], []]
        await tracker.async_poll()
        assert api.get_activity_history.await_count == 14
        assert tracker._last_poll_end == clock[0]
        assert sensors["camera-a", "vehicle"].is_on
    finally:
        _stop(sensors)


async def test_busy_overlap_does_not_evict_still_relevant_event_ids(hass, monkeypatch):
    """More than 4096 records in the overlap must not repeat activity delivery."""
    clock, api, tracker, sensors = await _setup(hass, monkeypatch)
    monkeypatch.setattr(activity_history, "HISTORY_PAGE_SIZE", 5000)
    tracker._fire_activity_event = MagicMock()
    try:
        clock[0] = BASE + timedelta(seconds=40)
        events = [_event(None, event_id=f"busy-{index}") for index in range(4097)]
        api.get_activity_history.return_value = events
        await tracker.async_poll()
        assert tracker._fire_activity_event.call_count == len(events)
        await tracker.async_poll()
        assert tracker._fire_activity_event.call_count == len(events)
    finally:
        _stop(sensors)


async def test_dedup_retention_survives_outage_then_expires(hass, monkeypatch):
    """Preserve IDs while retrying an old window and reclaim them once it passes."""
    clock, api, tracker, sensors = await _setup(hass, monkeypatch)
    tracker._fire_activity_event = MagicMock()
    try:
        clock[0] = BASE + timedelta(seconds=20)
        api.get_activity_history.return_value = [_event(1)]
        await tracker.async_poll()
        clock[0] += timedelta(minutes=6)
        api.get_activity_history.side_effect = TimeoutError()
        await tracker.async_poll()
        api.get_activity_history.side_effect = None
        await tracker.async_poll()
        assert tracker._fire_activity_event.call_count == 1
        assert tracker._seen_events
        api.get_activity_history.return_value = []
        clock[0] += timedelta(minutes=6)
        await tracker.async_poll()
        # One completed catch-up read advances the query window; the next read
        # can reclaim IDs outside that window without replay during recovery.
        await tracker.async_poll()
        assert not tracker._seen_events
        assert not tracker._camera_events
    finally:
        _stop(sensors)


async def test_cancelled_poll_releases_lock_without_advancing_cursor(hass, monkeypatch):
    """Cancellation cannot block the next poll or commit a partial result."""
    clock, api, tracker, sensors = await _setup(hass, monkeypatch)
    entered = asyncio.Event()
    async def fetch(**_kwargs):
        entered.set()
        await asyncio.Event().wait()
    api.get_activity_history.side_effect = fetch
    try:
        clock[0] = BASE + timedelta(seconds=20)
        checkpoint = tracker._last_poll_end
        task = asyncio.create_task(tracker.async_poll())
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not tracker._poll_lock.locked()
        assert tracker._last_poll_end == checkpoint
        api.get_activity_history.side_effect = None
        api.get_activity_history.return_value = [_event(1)]
        await tracker.async_poll()
        assert sensors["camera-a", "vehicle"].is_on
    finally:
        _stop(sensors)


async def test_removed_sensor_unsubscribes_both_delivery_paths(hass, monkeypatch):
    """Removal cancels the pulse and detaches live and history subscriptions."""
    clock, api, _tracker, sensors = await _setup(hass, monkeypatch)
    try:
        clock[0] = BASE + timedelta(seconds=20)
        sensor = sensors["camera-a", "vehicle"]
        api.events.publish(camera_detection.DeviceActivityMessage(id="camera-a", event_type=210, extra="category=1"))
        assert sensor._cancel_clear is not None
        sensor.entity_id = "binary_sensor.review_vehicle"
        await sensor.async_remove(force_remove=True)
        assert sensor._cancel_clear is None
        sensor.async_write_ha_state.reset_mock()
        clock[0] += timedelta(seconds=1)
        api.events.publish(camera_detection.DeviceActivityMessage(id="camera-a", event_type=210, extra="category=1"))
        api.events.publish(camera_detection.CameraDetectionMessage(id="camera-a", classification=1, occurred_at=clock[0]))
        sensor.async_write_ha_state.assert_not_called()
    finally:
        _stop(sensors)


def test_missing_history_classification_is_not_person():
    """Person is zero, so omission must remain explicitly unclassified."""
    assert HistoryEventAttributes.from_dict({}).ov_classification is None


@pytest.mark.parametrize("timestamp", ["invalid", "2026-12-12T18:00:10"])
async def test_malformed_or_naive_history_time_never_pulses(hass, monkeypatch, timestamp):
    """Reject ambiguous history timestamps before dispatching camera detections."""
    clock, api, tracker, sensors = await _setup(hass, monkeypatch)
    try:
        clock[0] = BASE + timedelta(seconds=20)
        event = _event(1)
        event.attributes.event_date = timestamp
        api.get_activity_history.return_value = [event]
        await tracker.async_poll()
        assert not any(sensor.is_on for sensor in sensors.values())
    finally:
        _stop(sensors)


async def test_named_camera_history_without_numeric_event_type_is_supported(hass, monkeypatch):
    """Use the observed event name when the optional numeric event type is absent."""
    clock, api, tracker, sensors = await _setup(hass, monkeypatch)
    try:
        clock[0] = BASE + timedelta(seconds=20)
        event = HistoryEvent(api_resource=Resource.from_dict({
            "id": "named-only", "type": "activity/history-event",
            "attributes": {"globalDeviceId": "camera-a", "eventTypeName": "VideoCameraTriggered",
                           "eventDate": (BASE + timedelta(seconds=10)).isoformat(), "ovClassification": 1},
        }))
        api.get_activity_history.return_value = [event]
        await tracker.async_poll()
        assert sensors["camera-a", "vehicle"].is_on
    finally:
        _stop(sensors)
