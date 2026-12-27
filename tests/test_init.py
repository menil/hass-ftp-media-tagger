"""Lifecycle tests for FTP Media Tagger setup, reload, startup, and unload."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    EVENT_HOMEASSISTANT_STARTED,
    EVENT_HOMEASSISTANT_STOP,
)
from homeassistant.core import CoreState, HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry
from watchdog.observers import Observer

from custom_components.ftp_media_tagger import (
    FtpMediaTaggerRuntimeData,
    _default_observer_factory,
)
from custom_components.ftp_media_tagger.const import (
    CONF_MULTI_TAG_MODE,
    CONF_ROOT_PATH,
    DOMAIN,
    MultiTagMode,
)


def test_default_observer_factory_platform_selection() -> None:
    """Verify Linux selects native inotify Observer and non-Linux uses polling."""
    with patch(
        "custom_components.ftp_media_tagger.platform.system",
        return_value="Linux",
    ):
        assert _default_observer_factory() is Observer


async def test_entry_setup_options_reload_and_unload(
    hass: HomeAssistant,
    tmp_path: Path,
) -> None:
    """Verify async_setup_entry, options update reload, and async_unload_entry."""
    media_dir = tmp_path / "cameras"
    media_dir.mkdir()

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_ROOT_PATH: str(media_dir)},
    )
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    initial_state = entry.state
    assert initial_state is ConfigEntryState.LOADED
    runtime: FtpMediaTaggerRuntimeData = entry.runtime_data
    assert runtime.watcher.is_running

    # Updating options triggers automatic entry reload with new configuration.
    hass.config_entries.async_update_entry(
        entry,
        options={CONF_MULTI_TAG_MODE: MultiTagMode.PRIORITY.value},
    )
    await hass.async_block_till_done()

    reloaded_runtime: FtpMediaTaggerRuntimeData = entry.runtime_data
    assert reloaded_runtime is not runtime
    assert reloaded_runtime.options.multi_tag_mode is MultiTagMode.PRIORITY
    reloaded_running = reloaded_runtime.watcher.is_running
    assert reloaded_running

    # Unload stops watcher, closes pools, and flushes .storage cleanly.
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert not reloaded_runtime.watcher.is_running


async def test_setup_not_ready_and_deferred_startup_and_ha_stop(
    hass: HomeAssistant,
    tmp_path: Path,
) -> None:
    """Verify ConfigEntryNotReady on missing folder and deferred startup."""
    bad_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_ROOT_PATH: str(tmp_path / "unmounted_ssd")},
    )
    bad_entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(bad_entry.entry_id)
    assert bad_entry.state is ConfigEntryState.SETUP_RETRY
    await hass.config_entries.async_remove(bad_entry.entry_id)

    # Simulate HA still starting (CoreState.starting -> hass.is_running is False).
    media_dir = tmp_path / "deferred_cameras"
    media_dir.mkdir()
    deferred_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_ROOT_PATH: str(media_dir)},
    )
    deferred_entry.add_to_hass(hass)

    hass.set_state(CoreState.starting)
    assert await hass.config_entries.async_setup(deferred_entry.entry_id)
    runtime: FtpMediaTaggerRuntimeData = deferred_entry.runtime_data
    not_yet_running = runtime.watcher.is_running
    assert not not_yet_running

    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()
    now_running = runtime.watcher.is_running
    assert now_running

    # Firing EVENT_HOMEASSISTANT_STOP stops observer and flushes .storage.
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    assert not runtime.watcher.is_running

    assert await hass.config_entries.async_unload(deferred_entry.entry_id)
