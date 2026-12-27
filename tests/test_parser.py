"""Unit tests for camera filename timestamp, interval, and folder parsing."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from custom_components.ftp_media_tagger.models import (
    MediaKind,
    TimestampSource,
)
from custom_components.ftp_media_tagger.parser import (
    classify_media_kind,
    extract_camera_prefix,
    extract_non_date_folder_segments,
    has_known_tag_suffix,
    is_date_folder_segment,
    normalize_camera_identifier,
    parse_media_file,
)


def test_normalize_camera_identifier() -> None:
    """Verify spaces, underscores, hyphens, and casing normalize identically."""
    assert normalize_camera_identifier("Front Door") == "frontdoor"
    assert normalize_camera_identifier("FrontDoor") == "frontdoor"
    assert normalize_camera_identifier("front_door") == "frontdoor"
    assert normalize_camera_identifier("Front-Door (Cam #1)") == "frontdoorcam1"


def test_classify_media_kind() -> None:
    """Verify case-insensitive classification for .mp4, .jpg, .jpeg."""
    assert classify_media_kind(Path("clip.MP4")) is MediaKind.VIDEO
    assert classify_media_kind(Path("snap.jpg")) is MediaKind.THUMBNAIL
    assert classify_media_kind(Path("snap.JPEG")) is MediaKind.THUMBNAIL

    with pytest.raises(ValueError, match="Unsupported media file extension"):
        classify_media_kind(Path("clip.avi"))


def test_parse_reolink_and_separated_intervals(tmp_path: Path) -> None:
    """Verify two-timestamp interval patterns convert local wall clock to UTC."""
    tz_minus_8 = timezone(timedelta(hours=-8))
    clip = (
        tmp_path
        / "Front Door"
        / "2026-12-18"
        / "FrontDoor-20261218201500-20261218201520.mp4"
    )
    clip.parent.mkdir(parents=True)
    clip.write_bytes(b"video")

    parsed = parse_media_file(clip, tmp_path, local_tz=tz_minus_8)

    assert parsed.kind is MediaKind.VIDEO
    assert parsed.original_stem == "FrontDoor-20261218201500-20261218201520"
    assert parsed.camera_prefix == "FrontDoor"
    assert parsed.folder_segments == ("Front Door",)
    assert parsed.timestamp_source is TimestampSource.INTERVAL
    assert parsed.start_time == datetime(2026, 12, 19, 4, 15, 0, tzinfo=UTC)
    assert parsed.end_time == datetime(2026, 12, 19, 4, 15, 20, tzinfo=UTC)

    # Separated interval format & inverted clock clamp (end < start -> clamped).
    sep_clip = tmp_path / "Patio_2026-12-18_20-15-20--2026-12-18_20-15-10.mp4"
    sep_clip.write_bytes(b"video")
    parsed_sep = parse_media_file(sep_clip, tmp_path, local_tz=UTC)
    assert parsed_sep.timestamp_source is TimestampSource.INTERVAL
    assert parsed_sep.camera_prefix == "Patio"
    assert parsed_sep.start_time == datetime(2026, 12, 18, 20, 15, 20, tzinfo=UTC)
    assert parsed_sep.end_time == parsed_sep.start_time


def test_parse_single_timestamp_formats(tmp_path: Path) -> None:
    """Verify compact 14-digit and separated Dahua/Hikvision/Amcrest formats."""
    cases = [
        (
            "Front Door_00_20261218201420.jpg",
            "Front Door",
            datetime(2026, 12, 18, 20, 14, 20, tzinfo=UTC),
        ),
        (
            "Backyard_ch1_2026-12-18_20-15-05.jpg",
            "Backyard",
            datetime(2026, 12, 18, 20, 15, 5, tzinfo=UTC),
        ),
        (
            "Driveway-2026-12-18-20-16-30.mp4",
            "Driveway",
            datetime(2026, 12, 18, 20, 16, 30, tzinfo=UTC),
        ),
        (
            "Cam01_20261218_201745.jpeg",
            "Cam01",
            datetime(2026, 12, 18, 20, 17, 45, tzinfo=UTC),
        ),
        (
            "ch01_20261218201800.jpg",
            None,
            datetime(2026, 12, 18, 20, 18, 0, tzinfo=UTC),
        ),
        (
            "20261218201900.mp4",
            None,
            datetime(2026, 12, 18, 20, 19, 0, tzinfo=UTC),
        ),
    ]

    for filename, expected_prefix, expected_dt in cases:
        file_path = tmp_path / filename
        file_path.write_bytes(b"data")
        parsed = parse_media_file(file_path, tmp_path, local_tz=UTC)
        assert parsed.camera_prefix == expected_prefix
        assert parsed.start_time == expected_dt
        assert parsed.end_time == expected_dt
        assert parsed.timestamp_source is TimestampSource.SINGLE


def test_custom_regex_override_and_invalid_fallbacks(tmp_path: Path) -> None:
    """Verify custom_regex overrides built-ins and invalid dates/regexes fall back."""
    custom_interval = tmp_path / "custom_cam_S20261218201500_E20261218201530.mp4"
    custom_interval.write_bytes(b"video")

    parsed_custom = parse_media_file(
        custom_interval,
        tmp_path,
        local_tz=UTC,
        custom_regex=(r"^(?P<camera>[a-z_]+)_S(?P<start>\d{14})_E(?P<end>\d{14})$"),
    )
    assert parsed_custom.camera_prefix == "custom_cam"
    assert parsed_custom.timestamp_source is TimestampSource.INTERVAL
    assert parsed_custom.end_time - parsed_custom.start_time == timedelta(seconds=30)

    custom_single = tmp_path / "gate_TS20261218201500.jpg"
    custom_single.write_bytes(b"jpg")
    parsed_single = parse_media_file(
        custom_single,
        tmp_path,
        local_tz=UTC,
        custom_regex=r"_TS(?P<start>\d{14})$",
    )
    assert parsed_single.camera_prefix == "gate"
    assert parsed_single.timestamp_source is TimestampSource.SINGLE

    # Invalid custom regex and invalid calendar date (month 13) fall back cleanly.
    bad_calendar = tmp_path / "Porch_20261399259999.jpg"
    bad_calendar.write_bytes(b"jpg")
    fixed_epoch = 1_766_088_900.0
    os.utime(bad_calendar, (fixed_epoch, fixed_epoch))

    parsed_fallback = parse_media_file(
        bad_calendar,
        tmp_path,
        local_tz=UTC,
        custom_regex=r"[unclosed(",
    )
    assert parsed_fallback.timestamp_source is TimestampSource.MTIME
    assert parsed_fallback.camera_prefix == "Porch"
    assert parsed_fallback.start_time == datetime.fromtimestamp(fixed_epoch, tz=UTC)
    assert parsed_fallback.end_time == parsed_fallback.start_time

    # Invalid 14-digit serial number before real timestamp skips bad hit.
    serial_then_real = tmp_path / "SideYard_20999999999999_20261218201500.jpg"
    serial_then_real.write_bytes(b"jpg")
    parsed_after_serial = parse_media_file(serial_then_real, tmp_path, local_tz=UTC)
    assert parsed_after_serial.timestamp_source is TimestampSource.SINGLE
    assert parsed_after_serial.start_time == datetime(
        2026, 12, 18, 20, 15, 0, tzinfo=UTC
    )

    # Custom regex with unparseable digits or missing named group falls back cleanly.
    short_custom = parse_media_file(
        bad_calendar,
        tmp_path,
        local_tz=UTC,
        custom_regex=r"(?P<start>\d{6})-(?P<end>\d{6})",
        mtime_override=fixed_epoch,
    )
    assert short_custom.timestamp_source is TimestampSource.MTIME

    unnamed_custom = parse_media_file(
        bad_calendar,
        tmp_path,
        local_tz=UTC,
        custom_regex=r"Porch_\d+",
        mtime_override=fixed_epoch,
    )
    assert unnamed_custom.timestamp_source is TimestampSource.MTIME

    optional_group_custom = parse_media_file(
        bad_calendar,
        tmp_path,
        local_tz=UTC,
        custom_regex=r"Porch_(?P<start>foo)?",
        mtime_override=fixed_epoch,
    )
    assert optional_group_custom.timestamp_source is TimestampSource.MTIME

    optional_interval_custom = parse_media_file(
        bad_calendar,
        tmp_path,
        local_tz=UTC,
        custom_regex=r"Porch_(?P<start>foo)?(?P<end>bar)?",
        mtime_override=fixed_epoch,
    )
    assert optional_interval_custom.timestamp_source is TimestampSource.MTIME

    oversized_custom = parse_media_file(
        bad_calendar,
        tmp_path,
        local_tz=UTC,
        custom_regex="a" * 600 + r"(?P<start>\d{14})",
        mtime_override=fixed_epoch,
    )
    assert oversized_custom.timestamp_source is TimestampSource.MTIME


def test_folder_segment_extraction(tmp_path: Path) -> None:
    """Verify date-only subfolders are skipped while camera folders are preserved."""
    assert is_date_folder_segment("2026-12-18") is True
    assert is_date_folder_segment("20261218") is True
    assert is_date_folder_segment("2026-12") is True
    assert is_date_folder_segment("2026") is True
    assert is_date_folder_segment("18") is True
    assert is_date_folder_segment("   ") is True
    assert is_date_folder_segment("Front Door") is False
    assert is_date_folder_segment("Cam01") is False

    nested = (
        tmp_path
        / "Outdoor"
        / "Backyard"
        / "2026"
        / "12"
        / "18"
        / "2026-12-18"
        / "20261218"
        / "clip.mp4"
    )
    nested.parent.mkdir(parents=True)
    nested.write_bytes(b"v")

    assert extract_non_date_folder_segments(nested, tmp_path) == (
        "Outdoor",
        "Backyard",
    )

    outside = tmp_path.parent / "outside_clip.mp4"
    assert extract_non_date_folder_segments(outside, tmp_path / "sub") == ()

    symlink_root = tmp_path / "root_link"
    real_root = tmp_path / "Outdoor"
    symlink_root.symlink_to(real_root)
    assert extract_non_date_folder_segments(nested, symlink_root) == ("Backyard",)

    assert extract_camera_prefix("12345") is None
    assert extract_camera_prefix("   ") is None
    assert has_known_tag_suffix("___1") is False
    assert has_known_tag_suffix("___person") is False


def test_has_known_tag_suffix() -> None:
    """Verify detection of existing tag suffixes including collision counters."""
    assert (
        has_known_tag_suffix("FrontDoor-20261218201500-20261218201520_person") is True
    )
    assert (
        has_known_tag_suffix("FrontDoor-20261218201500-20261218201520_person_vehicle")
        is True
    )
    assert (
        has_known_tag_suffix("FrontDoor-20261218201500-20261218201520_person_vehicle_2")
        is True
    )
    assert has_known_tag_suffix("FrontDoor-20261218201500-20261218201520") is False
    assert has_known_tag_suffix("FrontDoor_00_20261218201420") is False
    assert has_known_tag_suffix("FrontDoor_20261218201420_1") is False
    assert has_known_tag_suffix("_person") is False
    assert has_known_tag_suffix("person") is False
    assert has_known_tag_suffix("clip_person", known_tags=()) is False
