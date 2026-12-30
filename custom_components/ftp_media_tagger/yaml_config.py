"""Single-source-of-truth /config/ftp_media_tagger.yaml persistence and live reload."""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import yaml
from homeassistant.core import HomeAssistant, callback
from watchdog.events import (
    DirMovedEvent,
    FileMovedEvent,
    FileSystemEvent,
    FileSystemEventHandler,
)
from watchdog.observers import Observer
from watchdog.observers.api import BaseObserver

from .const import CONF_ROOT_PATH, YAML_CONFIG_FILENAME
from .models import IntegrationOptions

_LOGGER = logging.getLogger(__name__)

_YAML_HEADER = (
    "# FTP Media Tagger configuration (managed via Home Assistant UI; "
    "safe to commit via git-ha-ppens).\n"
)
_ENTRIES_KEY = "entries"

# Tracks the most recent SHA-256 digest written by this process per YAML path so
# UI-initiated writes do not trigger redundant watchdog reload loops.
_LAST_SELF_WRITTEN_DIGEST: dict[Path, str] = {}


def get_yaml_config_path(hass: HomeAssistant) -> Path:
    """Return `<config_dir>/ftp_media_tagger.yaml` inside HA's config directory."""
    return Path(hass.config.path(YAML_CONFIG_FILENAME))


def _sha256_bytes(payload: bytes) -> str:
    """Compute hex SHA-256 digest for content change detection."""
    return hashlib.sha256(payload).hexdigest()


def get_last_self_written_digest(config_path: Path) -> str | None:
    """Return the latest SHA-256 digest written in-process for config_path."""
    return _LAST_SELF_WRITTEN_DIGEST.get(config_path.resolve())


def load_all_yaml_entries_sync(
    config_path: Path,
) -> tuple[list[IntegrationOptions], str | None]:
    """Read and validate all IntegrationOptions entries from ftp_media_tagger.yaml."""
    if not config_path.is_file():
        return [], None

    raw_bytes = config_path.read_bytes()
    digest = _sha256_bytes(raw_bytes)
    parsed = yaml.safe_load(raw_bytes.decode("utf-8"))
    if parsed is None:
        return [], digest

    if not isinstance(parsed, Mapping):
        msg = f"{config_path.name} root must be a YAML mapping"
        raise ValueError(msg)

    if _ENTRIES_KEY in parsed:
        raw_entries = parsed[_ENTRIES_KEY]
        if not isinstance(raw_entries, list):
            msg = f"{config_path.name} '{_ENTRIES_KEY}' must be a list of mappings"
            raise ValueError(msg)
        entries: list[IntegrationOptions] = []
        for item in raw_entries:
            if not isinstance(item, Mapping):
                msg = (
                    f"Each entry in {config_path.name} "
                    f"'{_ENTRIES_KEY}' must be a mapping"
                )
                raise ValueError(msg)
            entries.append(IntegrationOptions.from_mapping(item))
        return entries, digest

    if CONF_ROOT_PATH in parsed:
        return [IntegrationOptions.from_mapping(parsed)], digest

    msg = f"{config_path.name} must define '{CONF_ROOT_PATH}' or '{_ENTRIES_KEY}'"
    raise ValueError(msg)


def resolve_yaml_entry_sync(
    config_path: Path,
    unique_id: str | None,
    *,
    total_configured_entries: int = 1,
) -> tuple[IntegrationOptions | None, str | None]:
    """Locate the IntegrationOptions in ftp_media_tagger.yaml matching a ConfigEntry."""
    entries, digest = load_all_yaml_entries_sync(config_path)
    if not entries:
        return None, digest

    if unique_id:
        for item in entries:
            if str(item.root_path) == unique_id:
                return item, digest
        try:
            normalized_uid = str(Path(unique_id).expanduser().resolve())
        except OSError:
            normalized_uid = unique_id
        for item in entries:
            try:
                item_resolved = str(item.root_path.expanduser().resolve())
            except OSError:
                item_resolved = str(item.root_path)
            if item_resolved == normalized_uid:
                return item, digest

    # Single-instance fallback: when there is 1 HA ConfigEntry and 1 YAML entry,
    # adopt it directly so git-ha-ppens rollbacks that change root_path still bind.
    if total_configured_entries <= 1 and len(entries) == 1:
        return entries[0], digest

    return None, digest


def path_match_keys(raw_path: Path | str) -> set[str]:
    """Return raw and resolved string forms of a path for resilient matching."""
    raw_str = str(raw_path)
    keys = {raw_str}
    with contextlib.suppress(OSError):
        keys.add(str(Path(raw_str).expanduser().resolve()))
    return keys


def find_unclaimed_yaml_entries_sync(
    config_path: Path,
    claimed_unique_ids: set[str],
) -> list[IntegrationOptions]:
    """Return valid YAML entries not yet bound to an active HA ConfigEntry."""
    try:
        entries, _ = load_all_yaml_entries_sync(config_path)
    except (OSError, ValueError, TypeError, yaml.YAMLError):
        return []

    normalized_claimed: set[str] = set()
    for uid in claimed_unique_ids:
        normalized_claimed |= path_match_keys(uid)

    return [
        item
        for item in entries
        if not (path_match_keys(item.root_path) & normalized_claimed)
    ]


def save_yaml_entry_sync(
    config_path: Path,
    options: IntegrationOptions,
    previous_unique_id: str | None = None,
    *,
    other_active_unique_ids: set[str] | None = None,
) -> str:
    """Atomically upsert IntegrationOptions into ftp_media_tagger.yaml."""
    existing: list[IntegrationOptions] = []
    if config_path.is_file():
        try:
            existing, _ = load_all_yaml_entries_sync(config_path)
        except (OSError, ValueError, TypeError, yaml.YAMLError):
            existing = []

    match_keys = path_match_keys(options.root_path)
    if previous_unique_id:
        match_keys |= path_match_keys(previous_unique_id)

    preserved_other_keys: set[str] | None = None
    if other_active_unique_ids is not None:
        preserved_other_keys = set()
        for uid in other_active_unique_ids:
            preserved_other_keys |= path_match_keys(uid)

    updated: list[IntegrationOptions] = []
    replaced = False
    for item in existing:
        item_keys = path_match_keys(item.root_path)
        if item_keys & match_keys:
            if not replaced:
                updated.append(options)
                replaced = True
        elif preserved_other_keys is None or (item_keys & preserved_other_keys):
            updated.append(item)

    if not replaced:
        updated.append(options)

    payload: dict[str, Any]
    if len(updated) == 1:
        payload = updated[0].to_dict()
    else:
        payload = {_ENTRIES_KEY: [item.to_dict() for item in updated]}

    rendered = _YAML_HEADER + yaml.safe_dump(
        payload,
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
    )
    raw_bytes = rendered.encode("utf-8")
    digest = _sha256_bytes(raw_bytes)

    config_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{config_path.name}.",
        suffix=".tmp",
        dir=str(config_path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw_bytes)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, config_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise

    _LAST_SELF_WRITTEN_DIGEST[config_path.resolve()] = digest
    return digest


def _start_config_observer_sync(
    observer_factory: Callable[[], BaseObserver],
    handler: FileSystemEventHandler,
    config_dir: Path,
) -> BaseObserver:
    """Schedule non-recursive watchdog observer on Home Assistant's config dir."""
    observer = observer_factory()
    observer.schedule(handler, str(config_dir), recursive=False)
    observer.start()
    return observer


def _stop_config_observer_sync(observer: BaseObserver) -> None:
    """Stop and join the config directory watchdog observer."""
    observer.stop()
    observer.join(timeout=5.0)


class _YamlConfigEventHandler(FileSystemEventHandler):
    """Watchdog event handler reacting to external edits/rollbacks of YAML config."""

    def __init__(self, callback_fn: Callable[[Path], None], target_name: str) -> None:
        super().__init__()
        self._callback_fn = callback_fn
        self._target_name = target_name

    def _maybe_dispatch(self, raw_path: bytes | str) -> None:
        decoded = os.fsdecode(raw_path)
        candidate = Path(decoded)
        if candidate.name == self._target_name:
            self._callback_fn(candidate)

    def on_closed(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._maybe_dispatch(event.src_path)

    def on_modified(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._maybe_dispatch(event.src_path)

    def on_created(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._maybe_dispatch(event.src_path)

    def on_moved(self, event: DirMovedEvent | FileMovedEvent) -> None:
        if not event.is_directory:
            self._maybe_dispatch(event.dest_path)


class YamlConfigWatcher:
    """Watch `<config_dir>/ftp_media_tagger.yaml` for external Git rollbacks."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        config_path: Path,
        initial_digest: str | None,
        *,
        observer_factory: Callable[[], BaseObserver] = Observer,
    ) -> None:
        self._hass = hass
        self._entry_id = entry_id
        self._config_path = config_path
        self._applied_digest = initial_digest
        self._observer_factory = observer_factory
        self._observer: BaseObserver | None = None
        self._running = False
        self._reload_pending = False

    @property
    def is_running(self) -> bool:
        """Return True while the YAML config watcher is active."""
        return self._running

    async def async_start(self) -> None:
        """Start watching `<config_dir>` non-recursively for YAML config changes."""
        if self._running:
            return
        self._config_path.parent.mkdir(parents=True, exist_ok=True)
        handler = _YamlConfigEventHandler(
            self._handle_fs_event_threadsafe,
            self._config_path.name,
        )
        self._observer = await self._hass.async_add_executor_job(
            _start_config_observer_sync,
            self._observer_factory,
            handler,
            self._config_path.parent,
        )
        self._running = True

    async def async_stop(self) -> None:
        """Stop watching `<config_dir>` and release observer threads."""
        if not self._running:
            return
        self._running = False
        observer = self._observer
        self._observer = None
        if observer is not None:
            await self._hass.async_add_executor_job(
                _stop_config_observer_sync,
                observer,
            )

    def handle_external_change_sync(self) -> bool:
        """Check on-disk YAML digest and schedule entry reload if externally changed."""
        if not self._running or not self._config_path.is_file():
            return False

        try:
            raw_bytes = self._config_path.read_bytes()
        except OSError:
            return False

        digest = _sha256_bytes(raw_bytes)
        if digest == self._applied_digest:
            return False
        if digest == get_last_self_written_digest(self._config_path):
            self._applied_digest = digest
            return False

        try:
            entries, _ = load_all_yaml_entries_sync(self._config_path)
        except (OSError, ValueError, TypeError, yaml.YAMLError) as exc:
            _LOGGER.error(
                "Ignoring invalid %s modification (keeping current configuration): %s",
                self._config_path,
                exc,
            )
            return False

        if not entries:
            _LOGGER.error(
                "Ignoring empty %s modification (keeping current configuration)",
                self._config_path,
            )
            return False

        self._applied_digest = digest
        self._hass.loop.call_soon_threadsafe(self._schedule_reload_on_loop)
        return True

    def _handle_fs_event_threadsafe(self, _path: Path) -> None:
        """Watchdog thread callback when ftp_media_tagger.yaml changes on disk."""
        self.handle_external_change_sync()

    @callback
    def _schedule_reload_on_loop(self) -> None:
        """Trigger ConfigEntry reload on Home Assistant's event loop."""
        if not self._running or self._reload_pending:
            return
        self._reload_pending = True
        _LOGGER.info(
            "Detected external update to %s; reloading FTP Media Tagger",
            self._config_path.name,
        )
        self._hass.async_create_task(
            self._hass.config_entries.async_reload(self._entry_id)
        )
