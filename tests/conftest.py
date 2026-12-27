"""Shared pytest fixtures for FTP Media Tagger tests."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(
    enable_custom_integrations: None,
) -> None:
    """Enable loading custom integrations under custom_components/ in all tests."""
    del enable_custom_integrations
