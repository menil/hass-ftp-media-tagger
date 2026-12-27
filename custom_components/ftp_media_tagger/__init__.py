"""FTP Media Tagger custom integration for Home Assistant."""

from __future__ import annotations

import platform
from collections.abc import Callable
from dataclasses import dataclass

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
    """Reload config entry when user updates Options Flow settings."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: FtpMediaTaggerConfigEntry,
) -> bool:
    """Set up FTP Media Tagger from a config entry."""
    raw_root = str(entry.data.get(CONF_ROOT_PATH, ""))
    resolved_path, error_key = await hass.async_add_executor_job(
        validate_root_path_sync,
        raw_root,
    )
    if error_key is not None or resolved_path is None:
        msg = f"Root upload folder {raw_root!r} is not accessible ({error_key})"
        raise ConfigEntryNotReady(msg)

    options = IntegrationOptions.from_mapping(
        {**entry.data, CONF_ROOT_PATH: resolved_path},
        entry.options,
    )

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
        observer_factory=_default_observer_factory(),
    )

    await renamer.async_load()
    discovery.async_start()
    correlator.async_start()

    if hass.state is CoreState.running:
        await watcher.async_start()
    else:

        async def _async_start_on_ha_started(_event: Event) -> None:
            await watcher.async_start()

        entry.async_on_unload(
            hass.bus.async_listen_once(
                EVENT_HOMEASSISTANT_STARTED,
                _async_start_on_ha_started,
            )
        )

    async def _async_stop_on_ha_stop(_event: Event) -> None:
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
        await runtime.watcher.async_stop()
        await runtime.pairer.async_close()
        runtime.correlator.async_stop()
        runtime.discovery.async_stop()
        await runtime.renamer.async_flush()
    return True
