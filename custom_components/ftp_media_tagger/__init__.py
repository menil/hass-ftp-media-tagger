"""FTP Media Tagger custom integration for Home Assistant."""

from __future__ import annotations

import functools
import logging
import platform
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    EVENT_HOMEASSISTANT_STARTED,
    EVENT_HOMEASSISTANT_STOP,
)
from homeassistant.core import CoreState, Event, HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from watchdog.observers import Observer
from watchdog.observers.api import BaseObserver
from watchdog.observers.polling import PollingObserver

from .config_flow import validate_root_path_sync
from .const import CONF_ROOT_PATH, DOMAIN
from .correlator import StateCorrelator
from .discovery import DiscoveryManager
from .models import IntegrationOptions
from .pairer import ThumbnailPairer
from .renamer import MediaRenamer
from .watcher import MediaWatcher
from .yaml_config import (
    YamlConfigWatcher,
    get_yaml_config_path,
    resolve_yaml_entry_sync,
    save_yaml_entry_sync,
)

_LOGGER = logging.getLogger(__name__)

__all__ = [
    "DOMAIN",
    "FtpMediaTaggerConfigEntry",
    "FtpMediaTaggerRuntimeData",
    "async_setup_entry",
    "async_unload_entry",
]


@dataclass(slots=True)
class FtpMediaTaggerRuntimeData:
    """Runtime components bound to a loaded FTP Media Tagger config entry."""

    options: IntegrationOptions
    discovery: DiscoveryManager
    correlator: StateCorrelator
    pairer: ThumbnailPairer
    renamer: MediaRenamer
    watcher: MediaWatcher
    yaml_watcher: YamlConfigWatcher


type FtpMediaTaggerConfigEntry = ConfigEntry[FtpMediaTaggerRuntimeData]


def _default_observer_factory() -> Callable[[], BaseObserver]:
    """Use native Linux inotify Observer on Linux and PollingObserver elsewhere."""
    if platform.system() == "Linux":
        return Observer
    # Non-Linux platforms (e.g. macOS FSEvents) do not emit IN_CLOSE_WRITE events.
    return PollingObserver


async def _async_reload_entry(
    hass: HomeAssistant,
    entry: FtpMediaTaggerConfigEntry,
) -> None:
    """Reload config entry when user updates settings."""
    await hass.config_entries.async_reload(entry.entry_id)


async def _async_migrate_inline_to_yaml(
    hass: HomeAssistant,
    entry: FtpMediaTaggerConfigEntry,
    config_path: Path,
    *,
    total_entries: int,
    other_uids: set[str],
) -> tuple[IntegrationOptions, str]:
    """Migrate legacy v0.1.x ConfigEntry data/options into ftp_media_tagger.yaml."""
    base_dict: dict[str, Any] = {}
    try:
        existing_opt, _ = await hass.async_add_executor_job(
            functools.partial(
                resolve_yaml_entry_sync,
                config_path,
                entry.unique_id,
                total_configured_entries=total_entries,
            )
        )
        if existing_opt is not None:
            base_dict = existing_opt.to_dict()
    except (OSError, ValueError, TypeError, yaml.YAMLError) as err:
        _LOGGER.warning(
            "Preexisting %s could not be loaded during migration; "
            "overwriting with ConfigEntry settings: %s",
            config_path,
            err,
        )

    merged: dict[str, Any] = {
        **base_dict,
        **dict(entry.data),
        **dict(entry.options),
    }
    raw_root = str(merged.get(CONF_ROOT_PATH, entry.unique_id or ""))
    resolved_path, error_key = await hass.async_add_executor_job(
        validate_root_path_sync,
        raw_root,
    )
    if error_key is not None or resolved_path is None:
        msg = f"Root upload folder {raw_root!r} is not accessible ({error_key})"
        raise ConfigEntryNotReady(msg)

    options = IntegrationOptions.from_mapping({**merged, CONF_ROOT_PATH: resolved_path})
    digest = await hass.async_add_executor_job(
        functools.partial(
            save_yaml_entry_sync,
            config_path,
            options,
            entry.unique_id,
            other_active_unique_ids=other_uids,
        )
    )
    folder_label = Path(resolved_path).name or resolved_path
    hass.config_entries.async_update_entry(
        entry,
        title=entry.title or f"FTP Media Tagger ({folder_label})",
        unique_id=resolved_path,
        data={},
        options={},
    )
    return options, digest


async def _async_load_stub_from_yaml(
    hass: HomeAssistant,
    entry: FtpMediaTaggerConfigEntry,
    config_path: Path,
    *,
    total_entries: int,
) -> tuple[IntegrationOptions, str | None]:
    """Load and validate IntegrationOptions for a stub ConfigEntry from YAML."""
    try:
        yaml_opt, digest = await hass.async_add_executor_job(
            functools.partial(
                resolve_yaml_entry_sync,
                config_path,
                entry.unique_id,
                total_configured_entries=total_entries,
            )
        )
    except (OSError, ValueError, TypeError, yaml.YAMLError) as exc:
        msg = f"Unable to load {config_path}: {exc}"
        raise ConfigEntryNotReady(msg) from exc

    if yaml_opt is None:
        msg = f"No matching configuration entry found in {config_path}"
        raise ConfigEntryNotReady(msg)

    raw_root = str(yaml_opt.root_path)
    resolved_path, error_key = await hass.async_add_executor_job(
        validate_root_path_sync,
        raw_root,
    )
    if error_key is not None or resolved_path is None:
        msg = f"Root upload folder {raw_root!r} is not accessible ({error_key})"
        raise ConfigEntryNotReady(msg)

    options = IntegrationOptions.from_mapping(
        {**yaml_opt.to_dict(), CONF_ROOT_PATH: resolved_path}
    )
    if entry.unique_id != resolved_path:
        folder_label = Path(resolved_path).name or resolved_path
        hass.config_entries.async_update_entry(
            entry,
            title=f"FTP Media Tagger ({folder_label})",
            unique_id=resolved_path,
        )
    return options, digest


async def _async_resolve_and_migrate_options(
    hass: HomeAssistant,
    entry: FtpMediaTaggerConfigEntry,
    config_path: Path,
) -> tuple[IntegrationOptions, str | None]:
    """Resolve runtime IntegrationOptions from YAML or migrate inline v0.1.x data."""
    all_entries = hass.config_entries.async_entries(DOMAIN)
    total_entries = len(all_entries)
    if entry.data or entry.options:
        other_uids = {
            e.unique_id
            for e in all_entries
            if e.entry_id != entry.entry_id and e.unique_id
        }
        return await _async_migrate_inline_to_yaml(
            hass,
            entry,
            config_path,
            total_entries=total_entries,
            other_uids=other_uids,
        )
    return await _async_load_stub_from_yaml(
        hass,
        entry,
        config_path,
        total_entries=total_entries,
    )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: FtpMediaTaggerConfigEntry,
) -> bool:
    """Set up FTP Media Tagger from `<config_dir>/ftp_media_tagger.yaml`."""
    config_path = get_yaml_config_path(hass)
    options, config_digest = await _async_resolve_and_migrate_options(
        hass,
        entry,
        config_path,
    )

    observer_factory = _default_observer_factory()
    discovery = DiscoveryManager(hass, options)
    correlator = StateCorrelator(hass, options)
    pairer = ThumbnailPairer(hass, options)
    renamer = MediaRenamer(hass, options)
    watcher = MediaWatcher(
        hass,
        options,
        discovery,
        correlator,
        pairer,
        renamer,
        observer_factory=observer_factory,
    )
    yaml_watcher = YamlConfigWatcher(
        hass,
        entry.entry_id,
        config_path,
        config_digest,
        observer_factory=observer_factory,
    )

    await renamer.async_load()
    discovery.async_start()
    correlator.async_start()

    if hass.state is CoreState.running:
        await watcher.async_start()
        await yaml_watcher.async_start()
    else:

        async def _async_start_on_ha_started(_event: Event) -> None:
            await watcher.async_start()
            await yaml_watcher.async_start()

        entry.async_on_unload(
            hass.bus.async_listen_once(
                EVENT_HOMEASSISTANT_STARTED,
                _async_start_on_ha_started,
            )
        )

    async def _async_stop_on_ha_stop(_event: Event) -> None:
        await yaml_watcher.async_stop()
        await watcher.async_stop()
        await renamer.async_flush()

    entry.async_on_unload(
        hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STOP,
            _async_stop_on_ha_stop,
        )
    )
    entry.async_on_unload(entry.add_update_listener(_async_reload_entry))

    entry.runtime_data = FtpMediaTaggerRuntimeData(
        options=options,
        discovery=discovery,
        correlator=correlator,
        pairer=pairer,
        renamer=renamer,
        watcher=watcher,
        yaml_watcher=yaml_watcher,
    )
    return True


async def async_unload_entry(
    hass: HomeAssistant,
    entry: FtpMediaTaggerConfigEntry,
) -> bool:
    """Unload an FTP Media Tagger config entry cleanly."""
    del hass
    runtime: FtpMediaTaggerRuntimeData | None = getattr(entry, "runtime_data", None)
    if runtime is not None:
        await runtime.yaml_watcher.async_stop()
        await runtime.watcher.async_stop()
        await runtime.pairer.async_close()
        runtime.correlator.async_stop()
        runtime.discovery.async_stop()
        await runtime.renamer.async_flush()
    return True
