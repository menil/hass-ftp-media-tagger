"""Smoke tests for integration package scaffolding and HACS/hassfest metadata."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import custom_components.ftp_media_tagger as integration

REPO_ROOT = Path(__file__).resolve().parents[1]
MANIFEST_PATH = REPO_ROOT / "custom_components" / "ftp_media_tagger" / "manifest.json"
HACS_PATH = REPO_ROOT / "hacs.json"


def test_manifest_json_valid_and_complete() -> None:
    """Verify manifest.json parses cleanly and includes required HA/HACS keys."""
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))

    assert manifest["domain"] == "ftp_media_tagger"
    assert manifest["name"] == "FTP Media Tagger"
    assert manifest["config_flow"] is False
    assert manifest["iot_class"] == "local_push"
    assert manifest["after_dependencies"] == ["recorder"]
    assert "dependencies" not in manifest
    assert manifest["requirements"] == ["watchdog>=4.0.0"]
    assert manifest["version"] == "0.1.0"
    assert manifest["codeowners"] == ["@menil"]
    assert manifest["documentation"].startswith("https://github.com/")
    assert manifest["issue_tracker"].endswith("/issues")


def test_hacs_json_valid() -> None:
    """Verify hacs.json parses cleanly with HACS metadata fields."""
    hacs_meta = json.loads(HACS_PATH.read_text(encoding="utf-8"))

    assert hacs_meta["name"] == "FTP Media Tagger"
    assert hacs_meta["render_readme"] is True
    assert hacs_meta["homeassistant"] == "2025.1.0"


async def test_integration_placeholder_lifecycle() -> None:
    """Verify custom_components.ftp_media_tagger imports and exposes entry hooks."""
    assert integration.DOMAIN == "ftp_media_tagger"
    hass = MagicMock()
    entry = MagicMock()

    assert await integration.async_setup_entry(hass, entry) is True
    assert await integration.async_unload_entry(hass, entry) is True
