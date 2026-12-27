"""Structural HACS and hassfest validation checks for metadata and translations."""

from __future__ import annotations

import json
import re
from pathlib import Path

from custom_components.ftp_media_tagger.const import (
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
    DOMAIN,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
COMPONENT_DIR = REPO_ROOT / "custom_components" / DOMAIN
MANIFEST_PATH = COMPONENT_DIR / "manifest.json"
STRINGS_PATH = COMPONENT_DIR / "strings.json"
EN_TRANSLATIONS_PATH = COMPONENT_DIR / "translations" / "en.json"
HACS_PATH = REPO_ROOT / "hacs.json"

_VALID_IOT_CLASSES = frozenset(
    {
        "assumed_state",
        "calculated",
        "cloud_polling",
        "cloud_push",
        "local_polling",
        "local_push",
    }
)
_ALLOWED_HACS_KEYS = frozenset(
    {
        "content_in_root",
        "country",
        "filename",
        "hide_default_branch",
        "homeassistant",
        "hacs",
        "name",
        "persistent_directory",
        "render_readme",
        "zip_release",
    }
)
_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")


def test_hassfest_manifest_and_namespace_structure() -> None:
    """Verify manifest.json satisfies hassfest rules and namespace layout."""
    # custom_components/ must remain an implicit namespace package without __init__.py.
    assert not (REPO_ROOT / "custom_components" / "__init__.py").exists()

    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert manifest["domain"] == DOMAIN == COMPONENT_DIR.name
    assert manifest["iot_class"] in _VALID_IOT_CLASSES
    assert _SEMVER_RE.fullmatch(manifest["version"]) is not None
    assert manifest["config_flow"] is True
    assert manifest["after_dependencies"] == ["recorder"]
    assert all(
        owner.startswith("@") and len(owner) > 1 for owner in manifest["codeowners"]
    )

    # Hassfest requires domain first, name second, and remaining keys sorted.
    keys = list(manifest.keys())
    assert keys[:2] == ["domain", "name"]
    assert keys[2:] == sorted(keys[2:])


def test_hacs_manifest_compliance() -> None:
    """Verify hacs.json contains only valid HACS schema keys."""
    hacs_data = json.loads(HACS_PATH.read_text(encoding="utf-8"))
    unknown_keys = set(hacs_data.keys()) - _ALLOWED_HACS_KEYS
    assert unknown_keys == set()
    assert hacs_data["name"] == "FTP Media Tagger"
    assert hacs_data["render_readme"] is True
    assert _SEMVER_RE.fullmatch(hacs_data["homeassistant"]) is not None


def test_strings_and_english_translations_synchronized_and_complete() -> None:
    """Verify strings.json and translations/en.json match and cover all flow keys."""
    strings = json.loads(STRINGS_PATH.read_text(encoding="utf-8"))
    en_translations = json.loads(EN_TRANSLATIONS_PATH.read_text(encoding="utf-8"))

    assert strings == en_translations

    # Config flow coverage
    user_step = strings["config"]["step"]["user"]
    assert CONF_ROOT_PATH in user_step["data"]
    assert set(strings["config"]["error"].keys()) >= {
        "directory_not_found",
        "not_a_directory",
        "permission_denied",
    }
    assert "already_configured" in strings["config"]["abort"]

    # Options flow coverage
    init_data = strings["options"]["step"]["init"]["data"]
    for option_key in (
        CONF_MULTI_TAG_MODE,
        CONF_INCLUDE_MOTION_TAG,
        CONF_CORRELATION_WINDOW_BEFORE,
        CONF_CORRELATION_WINDOW_AFTER,
        CONF_THUMBNAIL_EDGE_TOLERANCE_SECONDS,
        CONF_THUMBNAIL_WAIT_SECONDS,
        "manage_camera_overrides",
    ):
        assert option_key in init_data

    override_menu = strings["options"]["step"]["camera_overrides"]["menu_options"]
    assert set(override_menu.keys()) == {
        "upsert_override",
        "remove_override",
        "save_overrides",
    }

    upsert_data = strings["options"]["step"]["upsert_override"]["data"]
    for field_key in (
        "camera_key",
        CONF_OVERRIDE_DEVICE_ID,
        CONF_OVERRIDE_IGNORED,
        CONF_OVERRIDE_EXCLUDED_ENTITIES,
        CONF_OVERRIDE_CUSTOM_REGEX,
    ):
        assert field_key in upsert_data

    assert set(strings["options"]["error"].keys()) >= {
        "camera_key_required",
        "invalid_regex",
    }
    assert set(strings["selector"][CONF_MULTI_TAG_MODE]["options"].keys()) == {
        "all",
        "priority",
    }
