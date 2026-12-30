"""Constants and default configuration values for FTP Media Tagger."""

from __future__ import annotations

from enum import StrEnum
from typing import Final

DOMAIN: Final = "ftp_media_tagger"
YAML_CONFIG_FILENAME: Final = "ftp_media_tagger.yaml"

# Home Assistant .storage persistence settings (§5.3)
STORAGE_KEY: Final = "ftp_media_tagger"
STORAGE_VERSION: Final = 1
STORAGE_TTL_SECONDS: Final = 7 * 24 * 60 * 60  # 7 days
STORAGE_MAX_ENTRIES: Final = 10_000
STORAGE_SAVE_DELAY_SECONDS: Final = 5.0

# Bounded in-memory pool & live state cache TTLs (§5.2, §6)
PENDING_POOL_TTL_SECONDS: Final = 300  # 5 minutes
LIVE_STATE_CACHE_TTL_SECONDS: Final = 600  # 10 minutes

# Configuration & Options keys (§4.2)
CONF_ROOT_PATH: Final = "root_path"
CONF_MULTI_TAG_MODE: Final = "multi_tag_mode"
CONF_INCLUDE_MOTION_TAG: Final = "include_motion_tag"
CONF_CORRELATION_WINDOW_BEFORE: Final = "correlation_window_before"
CONF_CORRELATION_WINDOW_AFTER: Final = "correlation_window_after"
CONF_THUMBNAIL_EDGE_TOLERANCE_SECONDS: Final = "thumbnail_edge_tolerance_seconds"
CONF_THUMBNAIL_WAIT_SECONDS: Final = "thumbnail_wait_seconds"
CONF_CAMERA_OVERRIDES: Final = "camera_overrides"

# Per-camera override sub-keys (§4.1.1, §4.2)
CONF_OVERRIDE_DEVICE_ID: Final = "device_id"
CONF_OVERRIDE_IGNORED: Final = "ignored"
CONF_OVERRIDE_EXCLUDED_ENTITIES: Final = "excluded_entities"
CONF_OVERRIDE_CUSTOM_REGEX: Final = "custom_regex"


class MultiTagMode(StrEnum):
    """How multiple matched detection tags are appended to a video stem."""

    ALL = "all"
    PRIORITY = "priority"


# Default configuration values (§4.2)
DEFAULT_ROOT_PATH: Final = "/media/cameras"
DEFAULT_MULTI_TAG_MODE: Final = MultiTagMode.ALL
DEFAULT_INCLUDE_MOTION_TAG: Final = False
DEFAULT_CORRELATION_WINDOW_BEFORE: Final = 5
DEFAULT_CORRELATION_WINDOW_AFTER: Final = 5
DEFAULT_THUMBNAIL_EDGE_TOLERANCE_SECONDS: Final = 5
DEFAULT_THUMBNAIL_WAIT_SECONDS: Final = 10

# Supported Home Assistant entity domains for detection correlation (§4.1)
DETECTION_ENTITY_DOMAINS: Final[frozenset[str]] = frozenset({"binary_sensor", "event"})

# Canonical detection tags in priority order (§4.1.2, §4.2)
MOTION_TAG: Final = "motion"
CANONICAL_TAG_PRIORITY: Final[tuple[str, ...]] = (
    "person",
    "vehicle",
    "pet",
    "animal",
    "package",
    "visitor",
    "doorbell",
    MOTION_TAG,
)
KNOWN_DETECTION_TAGS: Final[frozenset[str]] = frozenset(CANONICAL_TAG_PRIORITY)

# Generic non-AI sensor tags excluded by default (§4.1.2)
DEFAULT_EXCLUDED_SENSOR_TAGS: Final[frozenset[str]] = frozenset(
    {
        "battery",
        "connectivity",
        "plug",
        "problem",
        "running",
        "sound",
        "tamper",
        "update",
    }
)

# Supported FTP media extensions
VIDEO_EXTENSIONS: Final[frozenset[str]] = frozenset({".mp4"})
THUMBNAIL_EXTENSIONS: Final[frozenset[str]] = frozenset({".jpg", ".jpeg"})
SUPPORTED_MEDIA_EXTENSIONS: Final[frozenset[str]] = (
    VIDEO_EXTENSIONS | THUMBNAIL_EXTENSIONS
)
