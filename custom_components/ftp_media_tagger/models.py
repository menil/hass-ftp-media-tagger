"""Shared immutable domain data models for FTP Media Tagger."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any

from .const import (
    CONF_CAMERA_OVERRIDES,
    CONF_CORRELATION_WINDOW_AFTER,
    CONF_CORRELATION_WINDOW_BEFORE,
    CONF_INCLUDE_MOTION_TAG,
    CONF_MULTI_TAG_MODE,
    CONF_OVERRIDE_CUSTOM_REGEX,
    CONF_OVERRIDE_DEVICE_ID,
    CONF_OVERRIDE_EXCLUDED_ENTITIES,
    CONF_OVERRIDE_IGNORED,
    CONF_ROOT_PATH,
    CONF_THUMBNAIL_EDGE_TOLERANCE_SECONDS,
    CONF_THUMBNAIL_WAIT_SECONDS,
    DEFAULT_CORRELATION_WINDOW_AFTER,
    DEFAULT_CORRELATION_WINDOW_BEFORE,
    DEFAULT_INCLUDE_MOTION_TAG,
    DEFAULT_MULTI_TAG_MODE,
    DEFAULT_THUMBNAIL_EDGE_TOLERANCE_SECONDS,
    DEFAULT_THUMBNAIL_WAIT_SECONDS,
    DETECTION_ENTITY_DOMAINS,
    MultiTagMode,
)


class MediaKind(StrEnum):
    """Supported media file classifications."""

    VIDEO = "video"
    THUMBNAIL = "thumbnail"


class TimestampSource(StrEnum):
    """Origin of the timestamp/interval parsed for an uploaded media file."""

    INTERVAL = "interval"
    SINGLE = "single"
    MTIME = "mtime"


@dataclass(frozen=True, slots=True)
class CameraOverride:
    """User-configured per-camera or per-folder override rules."""

    device_id: str | None = None
    ignored: bool = False
    excluded_entities: frozenset[str] = frozenset()
    custom_regex: str | None = None

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> CameraOverride:
        """Build a typed CameraOverride from persisted config entry options."""
        raw_device_id = raw.get(CONF_OVERRIDE_DEVICE_ID)
        device_id = (
            str(raw_device_id).strip()
            if isinstance(raw_device_id, str) and raw_device_id.strip()
            else None
        )

        raw_regex = raw.get(CONF_OVERRIDE_CUSTOM_REGEX)
        custom_regex = (
            str(raw_regex).strip()
            if isinstance(raw_regex, str) and raw_regex.strip()
            else None
        )

        raw_excluded = raw.get(CONF_OVERRIDE_EXCLUDED_ENTITIES, ())
        excluded_entities = frozenset(
            str(entity_id).strip()
            for entity_id in raw_excluded
            if str(entity_id).strip()
        )

        return cls(
            device_id=device_id,
            ignored=bool(raw.get(CONF_OVERRIDE_IGNORED, False)),
            excluded_entities=excluded_entities,
            custom_regex=custom_regex,
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize CameraOverride back into JSON-compatible dict form."""
        return {
            CONF_OVERRIDE_DEVICE_ID: self.device_id,
            CONF_OVERRIDE_IGNORED: self.ignored,
            CONF_OVERRIDE_EXCLUDED_ENTITIES: sorted(self.excluded_entities),
            CONF_OVERRIDE_CUSTOM_REGEX: self.custom_regex,
        }


@dataclass(frozen=True, slots=True)
class IntegrationOptions:
    """Validated runtime configuration for an FTP Media Tagger config entry."""

    root_path: Path
    multi_tag_mode: MultiTagMode = DEFAULT_MULTI_TAG_MODE
    include_motion_tag: bool = DEFAULT_INCLUDE_MOTION_TAG
    correlation_window_before: int = DEFAULT_CORRELATION_WINDOW_BEFORE
    correlation_window_after: int = DEFAULT_CORRELATION_WINDOW_AFTER
    thumbnail_edge_tolerance_seconds: int = DEFAULT_THUMBNAIL_EDGE_TOLERANCE_SECONDS
    thumbnail_wait_seconds: int = DEFAULT_THUMBNAIL_WAIT_SECONDS
    camera_overrides: Mapping[str, CameraOverride] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Validate numeric bounds and freeze camera_overrides mapping."""
        for attr_name in (
            "correlation_window_before",
            "correlation_window_after",
            "thumbnail_edge_tolerance_seconds",
            "thumbnail_wait_seconds",
        ):
            value = getattr(self, attr_name)
            if value < 0:
                msg = f"{attr_name} must be >= 0, got {value}"
                raise ValueError(msg)

        # Wrap mutable dict copies in MappingProxyType to guarantee immutability.
        object.__setattr__(
            self,
            "camera_overrides",
            MappingProxyType(dict(self.camera_overrides)),
        )

    @classmethod
    def from_mapping(
        cls,
        data: Mapping[str, Any],
        options: Mapping[str, Any] | None = None,
    ) -> IntegrationOptions:
        """Merge ConfigEntry.data and ConfigEntry.options into typed settings."""
        merged: dict[str, Any] = dict(data)
        if options:
            merged.update(options)

        raw_root = merged.get(CONF_ROOT_PATH)
        if not isinstance(raw_root, (str, Path)) or not str(raw_root).strip():
            msg = "root_path must be a non-empty path"
            raise ValueError(msg)

        raw_overrides = merged.get(CONF_CAMERA_OVERRIDES) or {}
        overrides: dict[str, CameraOverride] = {}
        if isinstance(raw_overrides, Mapping):
            for key, value in raw_overrides.items():
                key_str = str(key).strip()
                if not key_str:
                    continue
                if isinstance(value, CameraOverride):
                    overrides[key_str] = value
                elif isinstance(value, Mapping):
                    overrides[key_str] = CameraOverride.from_dict(value)

        return cls(
            root_path=Path(raw_root),
            multi_tag_mode=MultiTagMode(
                merged.get(CONF_MULTI_TAG_MODE, DEFAULT_MULTI_TAG_MODE)
            ),
            include_motion_tag=bool(
                merged.get(CONF_INCLUDE_MOTION_TAG, DEFAULT_INCLUDE_MOTION_TAG)
            ),
            correlation_window_before=int(
                merged.get(
                    CONF_CORRELATION_WINDOW_BEFORE,
                    DEFAULT_CORRELATION_WINDOW_BEFORE,
                )
            ),
            correlation_window_after=int(
                merged.get(
                    CONF_CORRELATION_WINDOW_AFTER,
                    DEFAULT_CORRELATION_WINDOW_AFTER,
                )
            ),
            thumbnail_edge_tolerance_seconds=int(
                merged.get(
                    CONF_THUMBNAIL_EDGE_TOLERANCE_SECONDS,
                    DEFAULT_THUMBNAIL_EDGE_TOLERANCE_SECONDS,
                )
            ),
            thumbnail_wait_seconds=int(
                merged.get(
                    CONF_THUMBNAIL_WAIT_SECONDS,
                    DEFAULT_THUMBNAIL_WAIT_SECONDS,
                )
            ),
            camera_overrides=overrides,
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize IntegrationOptions into a deterministic YAML/JSON dict."""
        return {
            CONF_ROOT_PATH: str(self.root_path),
            CONF_MULTI_TAG_MODE: self.multi_tag_mode.value,
            CONF_INCLUDE_MOTION_TAG: self.include_motion_tag,
            CONF_CORRELATION_WINDOW_BEFORE: self.correlation_window_before,
            CONF_CORRELATION_WINDOW_AFTER: self.correlation_window_after,
            CONF_THUMBNAIL_EDGE_TOLERANCE_SECONDS: (
                self.thumbnail_edge_tolerance_seconds
            ),
            CONF_THUMBNAIL_WAIT_SECONDS: self.thumbnail_wait_seconds,
            CONF_CAMERA_OVERRIDES: {
                key: self.camera_overrides[key].to_dict()
                for key in sorted(self.camera_overrides)
            },
        }


@dataclass(frozen=True, slots=True)
class ParsedMedia:
    """Extracted metadata, camera hints, and event interval from a media path."""

    path: Path
    kind: MediaKind
    original_stem: str
    camera_prefix: str | None
    folder_segments: tuple[str, ...]
    start_time: datetime
    end_time: datetime
    timestamp_source: TimestampSource

    def __post_init__(self) -> None:
        """Enforce timezone-aware timestamps and valid [start_time, end_time]."""
        if self.start_time.tzinfo is None or self.end_time.tzinfo is None:
            msg = "ParsedMedia timestamps must be timezone-aware"
            raise ValueError(msg)
        if self.end_time < self.start_time:
            msg = "ParsedMedia end_time must be >= start_time"
            raise ValueError(msg)


@dataclass(frozen=True, slots=True)
class DetectionEntityInfo:
    """Auto-discovered Home Assistant entity that contributes a detection tag."""

    entity_id: str
    domain: str
    tag: str

    def __post_init__(self) -> None:
        """Validate supported detection entity domain and non-empty fields."""
        if self.domain not in DETECTION_ENTITY_DOMAINS:
            msg = f"Unsupported detection domain: {self.domain}"
            raise ValueError(msg)
        if not self.entity_id or not self.tag:
            msg = "entity_id and tag must be non-empty"
            raise ValueError(msg)


@dataclass(frozen=True, slots=True)
class CameraTarget:
    """Resolved Home Assistant Device and detection entities for a camera."""

    camera_key: str
    device_id: str | None
    entities: tuple[DetectionEntityInfo, ...] = ()
    ignored: bool = False
    custom_regex: str | None = None


@dataclass(frozen=True, slots=True)
class PendingThumbnail:
    """Settled .jpg snapshot awaiting pairing with an incoming .mp4 clip."""

    camera_key: str
    path: Path
    timestamp: datetime
    added_at: float
    expires_at: float


@dataclass(frozen=True, slots=True)
class UnpairedVideo:
    """Finalized .mp4 clip retained for late-arriving .jpg pairing (§5.2.3)."""

    camera_key: str
    directory: Path
    video_start: datetime
    video_end: datetime
    final_video_stem: str
    added_at: float
    expires_at: float


@dataclass(frozen=True, slots=True)
class RenameResult:
    """Result of an atomic media rename operation."""

    video_path: Path
    final_video_stem: str
    thumbnail_path: Path | None
    tags: tuple[str, ...]
