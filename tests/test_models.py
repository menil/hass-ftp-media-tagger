"""Unit tests for configuration constants and shared domain models."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from custom_components.ftp_media_tagger.const import (
    CANONICAL_TAG_PRIORITY,
    CONF_CAMERA_OVERRIDES,
    CONF_CORRELATION_WINDOW_AFTER,
    CONF_CORRELATION_WINDOW_BEFORE,
    CONF_INCLUDE_MOTION_TAG,
    CONF_MULTI_TAG_MODE,
    CONF_ROOT_PATH,
    CONF_THUMBNAIL_EDGE_TOLERANCE_SECONDS,
    CONF_THUMBNAIL_WAIT_SECONDS,
    DEFAULT_CORRELATION_WINDOW_AFTER,
    DEFAULT_CORRELATION_WINDOW_BEFORE,
    DEFAULT_EXCLUDED_SENSOR_TAGS,
    DEFAULT_INCLUDE_MOTION_TAG,
    DEFAULT_MULTI_TAG_MODE,
    DEFAULT_THUMBNAIL_EDGE_TOLERANCE_SECONDS,
    DEFAULT_THUMBNAIL_WAIT_SECONDS,
    DETECTION_ENTITY_DOMAINS,
    DOMAIN,
    KNOWN_DETECTION_TAGS,
    LIVE_STATE_CACHE_TTL_SECONDS,
    PENDING_POOL_TTL_SECONDS,
    STORAGE_KEY,
    STORAGE_VERSION,
    SUPPORTED_MEDIA_EXTENSIONS,
    MultiTagMode,
)
from custom_components.ftp_media_tagger.models import (
    CameraOverride,
    CameraTarget,
    DetectionEntityInfo,
    IntegrationOptions,
    MediaKind,
    ParsedMedia,
    PendingThumbnail,
    RenameResult,
    TimestampSource,
    UnpairedVideo,
)


def test_constants_match_specification() -> None:
    """Verify domain constants, defaults, and TTLs match specs/spec.md."""
    assert DOMAIN == "ftp_media_tagger"
    assert STORAGE_KEY == "ftp_media_tagger"
    assert STORAGE_VERSION == 1
    assert PENDING_POOL_TTL_SECONDS == 300
    assert LIVE_STATE_CACHE_TTL_SECONDS == 600
    assert frozenset({"binary_sensor", "event"}) == DETECTION_ENTITY_DOMAINS
    assert CANONICAL_TAG_PRIORITY[0] == "person"
    assert "vehicle" in KNOWN_DETECTION_TAGS
    assert {"connectivity", "problem"}.issubset(DEFAULT_EXCLUDED_SENSOR_TAGS)
    assert frozenset({".mp4", ".jpg", ".jpeg"}) == SUPPORTED_MEDIA_EXTENSIONS


def test_camera_override_round_trip() -> None:
    """Verify CameraOverride deserializes, normalizes, and serializes cleanly."""
    override = CameraOverride.from_dict(
        {
            "device_id": "  dev_123  ",
            "ignored": True,
            "excluded_entities": [
                "binary_sensor.cam_motion",
                "  ",
                "event.cam_doorbell",
            ],
            "custom_regex": "  (?P<start>\\d{14})  ",
        }
    )

    assert override.device_id == "dev_123"
    assert override.ignored is True
    assert override.excluded_entities == frozenset(
        {"binary_sensor.cam_motion", "event.cam_doorbell"}
    )
    assert override.custom_regex == r"(?P<start>\d{14})"

    serialized = override.to_dict()
    assert serialized == {
        "device_id": "dev_123",
        "ignored": True,
        "excluded_entities": [
            "binary_sensor.cam_motion",
            "event.cam_doorbell",
        ],
        "custom_regex": r"(?P<start>\d{14})",
    }

    empty_override = CameraOverride.from_dict({"device_id": "   ", "custom_regex": ""})
    assert empty_override.device_id is None
    assert empty_override.custom_regex is None
    assert empty_override.ignored is False
    assert empty_override.excluded_entities == frozenset()


def test_integration_options_defaults_and_merging() -> None:
    """Verify IntegrationOptions applies defaults and merges options overrides."""
    defaults = IntegrationOptions.from_mapping({CONF_ROOT_PATH: "/media/cameras"})
    assert defaults.root_path == Path("/media/cameras")
    assert defaults.multi_tag_mode is DEFAULT_MULTI_TAG_MODE
    assert defaults.include_motion_tag is DEFAULT_INCLUDE_MOTION_TAG
    assert defaults.correlation_window_before == DEFAULT_CORRELATION_WINDOW_BEFORE
    assert defaults.correlation_window_after == DEFAULT_CORRELATION_WINDOW_AFTER
    assert (
        defaults.thumbnail_edge_tolerance_seconds
        == DEFAULT_THUMBNAIL_EDGE_TOLERANCE_SECONDS
    )
    assert defaults.thumbnail_wait_seconds == DEFAULT_THUMBNAIL_WAIT_SECONDS
    assert dict(defaults.camera_overrides) == {}

    prebuilt_override = CameraOverride(device_id="dev_backyard")
    custom = IntegrationOptions.from_mapping(
        {CONF_ROOT_PATH: "/media/cameras"},
        {
            CONF_MULTI_TAG_MODE: "priority",
            CONF_INCLUDE_MOTION_TAG: True,
            CONF_CORRELATION_WINDOW_BEFORE: 8,
            CONF_CORRELATION_WINDOW_AFTER: 12,
            CONF_THUMBNAIL_EDGE_TOLERANCE_SECONDS: 3,
            CONF_THUMBNAIL_WAIT_SECONDS: 0,
            CONF_CAMERA_OVERRIDES: {
                "Cam01": {"device_id": "dev_front"},
                "Cam02": prebuilt_override,
                "   ": {"ignored": True},
                "Invalid": "ignored-non-mapping",
            },
        },
    )
    assert custom.multi_tag_mode is MultiTagMode.PRIORITY
    assert custom.include_motion_tag is True
    assert custom.correlation_window_before == 8
    assert custom.correlation_window_after == 12
    assert custom.thumbnail_edge_tolerance_seconds == 3
    assert custom.thumbnail_wait_seconds == 0
    assert custom.camera_overrides["Cam01"].device_id == "dev_front"
    assert custom.camera_overrides["Cam02"] == prebuilt_override
    assert "   " not in custom.camera_overrides
    assert "Invalid" not in custom.camera_overrides

    with pytest.raises(TypeError):
        custom.camera_overrides["Cam03"] = prebuilt_override  # type: ignore[index]


def test_integration_options_validation_errors() -> None:
    """Verify invalid root_path, enum, or negative windows raise ValueError."""
    with pytest.raises(ValueError, match="root_path"):
        IntegrationOptions.from_mapping({})

    with pytest.raises(ValueError, match="root_path"):
        IntegrationOptions.from_mapping({CONF_ROOT_PATH: "   "})

    with pytest.raises(ValueError, match="priority"):
        IntegrationOptions.from_mapping(
            {CONF_ROOT_PATH: "/media", CONF_MULTI_TAG_MODE: "invalid_priority"}
        )

    with pytest.raises(ValueError, match="correlation_window_before"):
        IntegrationOptions(
            root_path=Path("/media"),
            correlation_window_before=-1,
        )


def test_parsed_media_invariants() -> None:
    """Verify ParsedMedia enforces timezone awareness and non-inverted ranges."""
    start = datetime(2026, 12, 18, 20, 15, 0, tzinfo=UTC)
    end = start + timedelta(seconds=20)

    parsed = ParsedMedia(
        path=Path("/media/cameras/FrontDoor/2026-12-18/clip.mp4"),
        kind=MediaKind.VIDEO,
        original_stem="clip",
        camera_prefix="FrontDoor",
        folder_segments=("FrontDoor",),
        start_time=start,
        end_time=end,
        timestamp_source=TimestampSource.INTERVAL,
    )
    assert parsed.kind is MediaKind.VIDEO
    assert parsed.timestamp_source is TimestampSource.INTERVAL

    naive = datetime(2026, 12, 18, 20, 15, 0)
    with pytest.raises(ValueError, match="timezone-aware"):
        ParsedMedia(
            path=Path("/media/clip.mp4"),
            kind=MediaKind.VIDEO,
            original_stem="clip",
            camera_prefix=None,
            folder_segments=(),
            start_time=naive,
            end_time=end,
            timestamp_source=TimestampSource.MTIME,
        )

    with pytest.raises(ValueError, match="end_time"):
        ParsedMedia(
            path=Path("/media/clip.mp4"),
            kind=MediaKind.VIDEO,
            original_stem="clip",
            camera_prefix=None,
            folder_segments=(),
            start_time=end,
            end_time=start,
            timestamp_source=TimestampSource.INTERVAL,
        )


def test_detection_entity_and_pool_models() -> None:
    """Verify DetectionEntityInfo, CameraTarget, pool entries, and RenameResult."""
    entity = DetectionEntityInfo(
        entity_id="binary_sensor.front_door_person",
        domain="binary_sensor",
        tag="person",
    )
    target = CameraTarget(
        camera_key="frontdoor",
        device_id="device_1",
        entities=(entity,),
    )
    assert target.entities == (entity,)
    assert target.ignored is False

    with pytest.raises(ValueError, match="Unsupported detection domain"):
        DetectionEntityInfo(
            entity_id="sensor.front_door_temp",
            domain="sensor",
            tag="person",
        )

    with pytest.raises(ValueError, match="non-empty"):
        DetectionEntityInfo(
            entity_id="",
            domain="binary_sensor",
            tag="person",
        )

    now = datetime(2026, 12, 18, 20, 15, 0, tzinfo=UTC)
    thumb = PendingThumbnail(
        camera_key="frontdoor",
        path=Path("/media/thumb.jpg"),
        timestamp=now,
        added_at=10.0,
        expires_at=310.0,
    )
    unpaired = UnpairedVideo(
        camera_key="frontdoor",
        directory=Path("/media"),
        video_start=now,
        video_end=now,
        final_video_stem="clip_person",
        added_at=10.0,
        expires_at=310.0,
    )
    rename_res = RenameResult(
        video_path=Path("/media/clip_person.mp4"),
        final_video_stem="clip_person",
        thumbnail_path=Path("/media/clip_person.jpg"),
        tags=("person",),
    )

    assert thumb.camera_key == "frontdoor"
    assert unpaired.final_video_stem == "clip_person"
    assert rename_res.tags == ("person",)
