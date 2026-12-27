"""Filename timestamp/interval, camera prefix, and folder parser."""

from __future__ import annotations

import re
from collections.abc import Collection
from datetime import UTC, datetime, tzinfo
from pathlib import Path

from .const import (
    KNOWN_DETECTION_TAGS,
    THUMBNAIL_EXTENSIONS,
    VIDEO_EXTENSIONS,
)
from .models import MediaKind, ParsedMedia, TimestampSource

# Interval patterns: two timestamps separated by a delimiter.
_COMPACT_INTERVAL_RE = re.compile(
    r"(?<!\d)(?P<start>(?:19|20)\d{12})[-_~](?P<end>(?:19|20)\d{12})(?!\d)"
)
_SEPARATED_INTERVAL_RE = re.compile(
    r"(?<!\d)"
    r"(?P<start>(?:19|20)\d{2}[-_.]\d{2}[-_.]\d{2}[T _-]\d{2}[-_.:]\d{2}[-_.:]\d{2})"
    r"(?:--|[-_~])"
    r"(?P<end>(?:19|20)\d{2}[-_.]\d{2}[-_.]\d{2}[T _-]\d{2}[-_.:]\d{2}[-_.:]\d{2})"
    r"(?!\d)"
)

# Single-timestamp patterns ordered from most explicit to compact 14-digit.
_SEPARATED_SINGLE_RE = re.compile(
    r"(?<!\d)"
    r"(?P<start>(?:19|20)\d{2}[-_.]\d{2}[-_.]\d{2}[T _-]\d{2}[-_.:]\d{2}[-_.:]\d{2})"
    r"(?!\d)"
)
_SPLIT_DATE_TIME_SINGLE_RE = re.compile(
    r"(?<!\d)(?P<start>(?:19|20)\d{6}[-_T ]\d{6})(?!\d)"
)
_COMPACT_SINGLE_RE = re.compile(r"(?<!\d)(?P<start>(?:19|20)\d{12})(?!\d)")

# Trailing channel designator before a timestamp (e.g. "_00", "_ch1", "-channel02").
_TRAILING_CHANNEL_RE = re.compile(
    r"[-_\s.]+(?:0\d|\d{1,2}|ch0*\d{1,2}|channel0*\d{1,2})$",
    re.IGNORECASE,
)
# Standalone channel-only prefix with no camera name (e.g. "00", "ch01", "channel1").
_PURE_CHANNEL_OR_DIGITS_RE = re.compile(
    r"^(?:\d+|(?:ch|channel)0*\d{1,2})$",
    re.IGNORECASE,
)

# Date-only folder segment patterns skipped during folder-based camera resolution.
_DATE_FOLDER_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^(?:19|20)\d{2}[-_.]\d{2}[-_.]\d{2}$"),  # YYYY-MM-DD
    re.compile(r"^(?:19|20)\d{2}[-_.]\d{2}$"),  # YYYY-MM
    re.compile(r"^(?:19|20)\d{6}$"),  # YYYYMMDD
    re.compile(r"^\d{1,4}$"),  # Pure numeric YYYY / MM / DD / HH / channel folders
)

_COLLISION_COUNTER_RE = re.compile(r"^[1-9]\d{0,3}$")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
MAX_CUSTOM_REGEX_LENGTH = 512


def normalize_camera_identifier(value: str) -> str:
    """Normalize a camera name, folder, or entity slug for fuzzy registry matching."""
    return _NON_ALNUM_RE.sub("", value.lower())


def classify_media_kind(file_path: Path) -> MediaKind:
    """Return MediaKind for supported video/thumbnail paths or raise ValueError."""
    suffix = file_path.suffix.lower()
    if suffix in VIDEO_EXTENSIONS:
        return MediaKind.VIDEO
    if suffix in THUMBNAIL_EXTENSIONS:
        return MediaKind.THUMBNAIL
    msg = f"Unsupported media file extension: {file_path.suffix!r}"
    raise ValueError(msg)


def _parse_timestamp_token(raw: str, local_tz: tzinfo) -> datetime | None:
    """Parse any supported camera timestamp string into a UTC datetime."""
    digits = re.sub(r"\D", "", raw)
    if len(digits) != 14:
        return None
    try:
        naive = datetime.strptime(digits, "%Y%m%d%H%M%S")
    except ValueError:
        return None
    return naive.replace(tzinfo=local_tz).astimezone(UTC)


def _clean_camera_prefix(raw_prefix: str) -> str | None:
    """Clean delimiters and trailing channel markers from a raw prefix substring."""
    cleaned = raw_prefix.strip(" -_.")
    if not cleaned:
        return None

    without_channel = _TRAILING_CHANNEL_RE.sub("", cleaned).strip(" -_.")
    if without_channel:
        cleaned = without_channel

    if not cleaned or _PURE_CHANNEL_OR_DIGITS_RE.fullmatch(cleaned):
        return None
    return cleaned


def extract_camera_prefix(
    stem: str,
    *,
    timestamp_start_index: int | None = None,
) -> str | None:
    """Extract the leading camera name prefix from a filename stem."""
    if timestamp_start_index is not None:
        return _clean_camera_prefix(stem[:timestamp_start_index])

    # Fallback when no timestamp matched in the stem: take leading token before
    # delimiter (or full stem) if it looks like a camera identifier rather than digits.
    head = re.split(r"[-_]", stem, maxsplit=1)[0]
    return _clean_camera_prefix(head)


def is_date_folder_segment(segment: str) -> bool:
    """Return True if a directory name is a date/time/numeric organization folder."""
    stripped = segment.strip()
    if not stripped:
        return True
    return any(pattern.fullmatch(stripped) for pattern in _DATE_FOLDER_PATTERNS)


def extract_non_date_folder_segments(
    file_path: Path,
    root_path: Path,
) -> tuple[str, ...]:
    """Return non-date relative directory names between root_path and file_path."""
    try:
        rel_parent = file_path.parent.relative_to(root_path)
    except ValueError:
        try:
            rel_parent = file_path.resolve().parent.relative_to(root_path.resolve())
        except ValueError:
            return ()

    return tuple(
        part
        for part in rel_parent.parts
        if part not in ("", ".") and not is_date_folder_segment(part)
    )


def has_known_tag_suffix(
    stem: str,
    known_tags: Collection[str] = KNOWN_DETECTION_TAGS,
) -> bool:
    """Return True if stem ends with a detection tag (and optional _N counter)."""
    normalized_tags = {tag.lower() for tag in known_tags if tag}
    if not normalized_tags or "_" not in stem:
        return False

    parts = stem.split("_")
    check_index = len(parts) - 1
    if _COLLISION_COUNTER_RE.fullmatch(parts[check_index]):
        check_index -= 1

    if check_index < 1:
        return False
    if not any(part.strip() for part in parts[:check_index]):
        return False

    return parts[check_index].lower() in normalized_tags


def _try_match_interval(
    pattern: re.Pattern[str],
    stem: str,
    local_tz: tzinfo,
) -> tuple[datetime, datetime, int, str | None] | None:
    """Find the first calendar-valid [start, end] interval match in stem."""
    for match in pattern.finditer(stem):
        groups = match.groupdict()
        raw_start = groups.get("start")
        raw_end = groups.get("end")
        if raw_start is None or raw_end is None:
            continue
        start_dt = _parse_timestamp_token(raw_start, local_tz)
        end_dt = _parse_timestamp_token(raw_end, local_tz)
        if start_dt is None or end_dt is None:
            continue
        if end_dt < start_dt:
            end_dt = start_dt
        explicit_camera = (
            _clean_camera_prefix(groups["camera"]) if groups.get("camera") else None
        )
        return start_dt, end_dt, match.start(), explicit_camera
    return None


def _try_match_single(
    pattern: re.Pattern[str],
    stem: str,
    local_tz: tzinfo,
) -> tuple[datetime, int, str | None] | None:
    """Find the first calendar-valid single timestamp match in stem."""
    for match in pattern.finditer(stem):
        groups = match.groupdict()
        raw_start = groups.get("start")
        if raw_start is None:
            continue
        start_dt = _parse_timestamp_token(raw_start, local_tz)
        if start_dt is None:
            continue
        explicit_camera = (
            _clean_camera_prefix(groups["camera"]) if groups.get("camera") else None
        )
        return start_dt, match.start(), explicit_camera
    return None


def parse_media_file(
    file_path: Path,
    root_path: Path,
    *,
    local_tz: tzinfo = UTC,
    custom_regex: str | None = None,
    mtime_override: float | None = None,
) -> ParsedMedia:
    """Parse timestamps, camera prefix, and non-date folder hints for a media file.

    Admin-configured custom_regex patterns are length-bounded to mitigate
    accidental catastrophic backtracking (ReDoS) on local filenames.
    """
    kind = classify_media_kind(file_path)
    stem = file_path.stem
    folder_segments = extract_non_date_folder_segments(file_path, root_path)

    if custom_regex and len(custom_regex) <= MAX_CUSTOM_REGEX_LENGTH:
        try:
            compiled_custom = re.compile(custom_regex)
        except re.error:
            compiled_custom = None

        if compiled_custom is not None:
            if "end" in compiled_custom.groupindex:
                interval_hit = _try_match_interval(compiled_custom, stem, local_tz)
                if interval_hit is not None:
                    start_dt, end_dt, ts_index, explicit_cam = interval_hit
                    prefix = explicit_cam or extract_camera_prefix(
                        stem, timestamp_start_index=ts_index
                    )
                    return ParsedMedia(
                        path=file_path,
                        kind=kind,
                        original_stem=stem,
                        camera_prefix=prefix,
                        folder_segments=folder_segments,
                        start_time=start_dt,
                        end_time=end_dt,
                        timestamp_source=TimestampSource.INTERVAL,
                    )
            if "start" in compiled_custom.groupindex:
                single_hit = _try_match_single(compiled_custom, stem, local_tz)
                if single_hit is not None:
                    start_dt, ts_index, explicit_cam = single_hit
                    prefix = explicit_cam or extract_camera_prefix(
                        stem, timestamp_start_index=ts_index
                    )
                    return ParsedMedia(
                        path=file_path,
                        kind=kind,
                        original_stem=stem,
                        camera_prefix=prefix,
                        folder_segments=folder_segments,
                        start_time=start_dt,
                        end_time=start_dt,
                        timestamp_source=TimestampSource.SINGLE,
                    )

    for interval_pattern in (_COMPACT_INTERVAL_RE, _SEPARATED_INTERVAL_RE):
        interval_hit = _try_match_interval(interval_pattern, stem, local_tz)
        if interval_hit is not None:
            start_dt, end_dt, ts_index, _ = interval_hit
            return ParsedMedia(
                path=file_path,
                kind=kind,
                original_stem=stem,
                camera_prefix=extract_camera_prefix(
                    stem, timestamp_start_index=ts_index
                ),
                folder_segments=folder_segments,
                start_time=start_dt,
                end_time=end_dt,
                timestamp_source=TimestampSource.INTERVAL,
            )

    for single_pattern in (
        _SEPARATED_SINGLE_RE,
        _SPLIT_DATE_TIME_SINGLE_RE,
        _COMPACT_SINGLE_RE,
    ):
        single_hit = _try_match_single(single_pattern, stem, local_tz)
        if single_hit is not None:
            start_dt, ts_index, _ = single_hit
            return ParsedMedia(
                path=file_path,
                kind=kind,
                original_stem=stem,
                camera_prefix=extract_camera_prefix(
                    stem, timestamp_start_index=ts_index
                ),
                folder_segments=folder_segments,
                start_time=start_dt,
                end_time=start_dt,
                timestamp_source=TimestampSource.SINGLE,
            )

    mtime_epoch = (
        mtime_override if mtime_override is not None else file_path.stat().st_mtime
    )
    mtime_dt = datetime.fromtimestamp(mtime_epoch, tz=UTC)
    return ParsedMedia(
        path=file_path,
        kind=kind,
        original_stem=stem,
        camera_prefix=extract_camera_prefix(stem),
        folder_segments=folder_segments,
        start_time=mtime_dt,
        end_time=mtime_dt,
        timestamp_source=TimestampSource.MTIME,
    )
