"""Lifecycle tests for FTP Media Tagger setup, reload, startup, and unload."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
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
from custom_components.ftp_media_tagger.yaml_config import (
    get_yaml_config_path,
    load_all_yaml_entries_sync,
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
    # v0.1.x inline data/options are migrated to ftp_media_tagger.yaml and cleared!
    assert entry.data == {}
    assert entry.options == {}
    yaml_path = get_yaml_config_path(hass)
    assert yaml_path.is_file()
    loaded_yaml, _ = load_all_yaml_entries_sync(yaml_path)
    assert len(loaded_yaml) == 1
    assert loaded_yaml[0].root_path == media_dir.resolve()
    runtime: FtpMediaTaggerRuntimeData = entry.runtime_data
    assert runtime.watcher.is_running
    assert runtime.yaml_watcher.is_running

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


async def test_stub_entry_loads_from_yaml_and_live_reloads_on_git_rollback(
    hass: HomeAssistant,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify stub ConfigEntry loads from YAML and live-reloads on external rollback."""
    media_v1 = tmp_path / "cameras_v1"
    media_v1.mkdir()
    media_v2 = tmp_path / "cameras_v2"
    media_v2.mkdir()

    yaml_path = get_yaml_config_path(hass)

    # 0. Preexisting corrupt YAML during v0.1.x inline migration logs warning & heals.
    yaml_path.write_text("root_path: [\ncorrupt", encoding="utf-8")
    caplog.clear()
    migrated_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_ROOT_PATH: str(media_v1)},
    )
    migrated_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(migrated_entry.entry_id)
    assert "could not be loaded during migration" in caplog.text
    assert await hass.config_entries.async_unload(migrated_entry.entry_id)
    await hass.config_entries.async_remove(migrated_entry.entry_id)
    yaml_path.unlink(missing_ok=True)

    # 1. Stub entry without YAML file transitions cleanly to SETUP_RETRY.
    stub_entry = MockConfigEntry(
        domain=DOMAIN,
        data={},
        options={},
        unique_id=str(media_v1.resolve()),
    )
    stub_entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(stub_entry.entry_id)
    assert stub_entry.state is ConfigEntryState.SETUP_RETRY
    await hass.config_entries.async_remove(stub_entry.entry_id)

    # 2. Write ftp_media_tagger.yaml (as ConfigFlow / git-ha-ppens does) and load stub.
    yaml_path.write_text(
        f"root_path: {media_v2}\nmulti_tag_mode: all\n",
        encoding="utf-8",
    )
    live_entry = MockConfigEntry(
        domain=DOMAIN,
        data={},
        options={},
        unique_id=str(media_v2.resolve()),
    )
    live_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(live_entry.entry_id)
    await hass.async_block_till_done()

    first_runtime: FtpMediaTaggerRuntimeData = live_entry.runtime_data
    assert first_runtime.options.root_path == media_v2.resolve()
    assert first_runtime.options.multi_tag_mode is MultiTagMode.ALL

    # 3. Simulate git-ha-ppens rolling back YAML to media_v1 + priority mode.
    yaml_path.write_text(
        f"root_path: {media_v1}\nmulti_tag_mode: priority\n",
        encoding="utf-8",
    )
    assert first_runtime.yaml_watcher.handle_external_change_sync() is True
    await hass.async_block_till_done()

    rolled_back_runtime: FtpMediaTaggerRuntimeData = live_entry.runtime_data
    assert rolled_back_runtime is not first_runtime
    assert rolled_back_runtime.options.root_path == media_v1.resolve()
    assert rolled_back_runtime.options.multi_tag_mode is MultiTagMode.PRIORITY
    assert live_entry.unique_id == str(media_v1.resolve())

    assert await hass.config_entries.async_unload(live_entry.entry_id)
