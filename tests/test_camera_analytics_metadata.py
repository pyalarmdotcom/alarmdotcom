"""Privacy-safe evidence for ambiguous camera classification metadata."""
from unittest.mock import patch

import pytest

from custom_components.alarmdotcom import camera_detection


@pytest.mark.parametrize(("extra", "status", "numeric"), [
    ("", "missing", "none"),
    ("category=", "empty", "none"),
    ("category=1", "recognized", "vehicle"),
    ("category=101", "recognized", "animal"),
    ("category=4", "recognized", "package"),
    ("category=99999", "unsupported", "none"),
    ("category=PRIVATE-SENTINEL", "invalid", "none"),
    ("category=1.0", "invalid", "none"),
    ("category=1&category=PRIVATE-SENTINEL", "invalid+recognized", "vehicle"),
])
def test_numeric_metadata_reason_and_class_are_logged_without_raw_values(caplog, extra, status, numeric):
    """Differentiate missing, invalid and unsupported input without a raw frame."""
    with caplog.at_level("DEBUG", logger=camera_detection.__name__):
        camera_detection.log_camera_detection(camera_detection.DeviceActivityMessage(
            id="PRIVATE-DEVICE", event_type=210, extra=extra + "&secret=PRIVATE-TOKEN",
        ), sources={"PRIVATE-DEVICE": 3})
    assert len(caplog.messages) == 1
    assert f"category_status={status} " in caplog.messages[0]
    assert caplog.messages[0].endswith(f"category_classes={numeric}")
    assert "source=3" in caplog.messages[0]
    assert all(value not in caplog.text for value in ("PRIVATE-SENTINEL", "PRIVATE-DEVICE", "PRIVATE-TOKEN", "99999", "1.0"))


@pytest.mark.parametrize(("extra", "status", "classes"), [
    ("", "missing", "none"), ("cnff=", "empty", "none"),
    ("cnff=Human,Vehicle", "recognized", "person, vehicle"),
    ("cnff=Human,PRIVATE-SENTINEL", "mixed", "person"),
    ("cnff=PRIVATE-SENTINEL", "unsupported", "none"),
])
def test_named_metadata_is_allowlisted(caplog, extra, status, classes):
    """Unknown names must never be included in shareable debug evidence."""
    with caplog.at_level("DEBUG", logger=camera_detection.__name__):
        camera_detection.log_camera_detection(camera_detection.DeviceActivityMessage(id="PRIVATE-DEVICE", event_type=71, extra=extra))
    assert f"cnff_status={status} " in caplog.messages[0]
    assert f"cnff_classes={classes} category_classes=none" in caplog.messages[0]
    assert "PRIVATE" not in caplog.text


def test_notification_filters_remain_visible_without_creating_detections(caplog):
    """Retain useful metadata evidence after rejecting notification filters."""
    extra = "cnff=Human,Animal,Vehicle&category=1"
    with caplog.at_level("DEBUG", logger=camera_detection.__name__):
        camera_detection.log_camera_detection(camera_detection.DeviceActivityMessage(id="PRIVATE-DEVICE", event_type=71, extra=extra))
    assert camera_detection.detected_objects(71, extra) == set()
    assert "cnff_classes=animal, person, vehicle category_classes=vehicle" in caplog.messages[0]


def test_debug_disabled_avoids_parsing_analytics_metadata(caplog):
    """Normal operation does not pay the cost of optional evidence parsing."""
    with caplog.at_level("WARNING", logger=camera_detection.__name__), patch.object(
        camera_detection, "parse_qs", side_effect=AssertionError("debug disabled"),
    ):
        camera_detection.log_camera_detection(camera_detection.DeviceActivityMessage(id="synthetic", event_type=210, extra="category=1"))
    assert not caplog.messages
