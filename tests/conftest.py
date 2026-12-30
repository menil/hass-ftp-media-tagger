"""Shared pytest fixtures for FTP Media Tagger tests."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from pytest_homeassistant_custom_component.common import get_test_config_dir

from custom_components.ftp_media_tagger.const import YAML_CONFIG_FILENAME


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(
    enable_custom_integrations: None,
) -> Iterator[None]:
    """Enable custom_components/ loading and isolate ftp_media_tagger.yaml per test."""
    del enable_custom_integrations
    yaml_path = Path(get_test_config_dir()) / YAML_CONFIG_FILENAME
    yaml_path.unlink(missing_ok=True)
    yield
    yaml_path.unlink(missing_ok=True)
