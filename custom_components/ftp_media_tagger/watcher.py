"""Recursive watchdog IN_CLOSE_WRITE upload watcher and pipeline coordinator."""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Callable
from datetime import tzinfo
from pathlib import Path

from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util
from watchdog.events import FileClosedEvent, FileSystemEventHandler
from watchdog.observers import Observer
from watchdog.observers.api import BaseObserver

from .const import SUPPORTED_MEDIA_EXTENSIONS
from .correlator import StateCorrelator
from .discovery import DiscoveryManager
from .models import IntegrationOptions, MediaKind, ParsedMedia
from .pairer import ThumbnailPairer
from .parser import parse_media_file
from .renamer import MediaRenamer

_LOGGER = logging.getLogger(__name__)

_TEMP_SUFFIXES: tuple[str, ...] = (".tmp", ".part", ".partial", ".temp")


def is_eligible_media_upload(path: Path, root_path: Path) -> bool:
    """Return True if path is a non-hidden, non-temporary .mp4/.jpg/.jpeg file."""
    name = path.name
    if not name or name.startswith(".") or name.endswith("~"):
        return False

    lower_name = name.lower()
    if any(lower_name.endswith(suffix) for suffix in _TEMP_SUFFIXES):
        return False

    if path.suffix.lower() not in SUPPORTED_MEDIA_EXTENSIONS:
        return False

    try:
        rel_parts = path.relative_to(root_path).parts
    except ValueError:
        rel_parts = (name,)

    return not any(part.startswith(".") for part in rel_parts)


def _stat_and_parse_sync(
    file_path: Path,
    root_path: Path,
    local_tz: tzinfo,
    custom_regex: str | None,
) -> ParsedMedia | None:
    """Verify file exists on disk and parse its metadata off the event loop."""
    if not file_path.is_file():
        return None
    return parse_media_file(
        file_path,
        root_path,
        local_tz=local_tz,
        custom_regex=custom_regex,
    )


def _start_observer_sync(
    observer_factory: Callable[[], BaseObserver],
    handler: FileSystemEventHandler,
    root_path: Path,
) -> BaseObserver:
    """Create, schedule, and start a watchdog observer on a worker thread."""
    observer = observer_factory()
    observer.schedule(handler, str(root_path), recursive=True)
    observer.start()
    return observer


def _stop_observer_sync(observer: BaseObserver) -> None:
    """Stop and join a watchdog observer on a worker thread."""
    observer.stop()
    observer.join(timeout=5.0)


class _UploadClosedEventHandler(FileSystemEventHandler):
    """Watchdog event handler forwarding IN_CLOSE_WRITE media events to HA."""

    def __init__(
        self,
        hass: HomeAssistant,
        root_path: Path,
        dispatch_callback: Callable[[Path], None],
    ) -> None:
        """Store event loop callback and root upload folder."""
        super().__init__()
        self._hass = hass
        self._root_path = root_path
        self._dispatch_callback = dispatch_callback

    def on_closed(self, event: FileClosedEvent) -> None:
        """React to finished file writes (Linux inotify IN_CLOSE_WRITE)."""
        if event.is_directory:
            return
        raw_path = os.fsdecode(event.src_path)
        file_path = Path(raw_path)
        if not is_eligible_media_upload(file_path, self._root_path):
            return
        self._hass.loop.call_soon_threadsafe(
            self._dispatch_callback,
            file_path,
        )


class MediaWatcher:
    """Monitors root_path and coordinates discovery, correlation, pairing, rename."""

    def __init__(
        self,
        hass: HomeAssistant,
        options: IntegrationOptions,
        discovery: DiscoveryManager,
        correlator: StateCorrelator,
        pairer: ThumbnailPairer,
        renamer: MediaRenamer,
        *,
        observer_factory: Callable[[], BaseObserver] = Observer,
    ) -> None:
        """Initialize pipeline dependencies and task tracking sets."""
        self._hass = hass
        self._options = options
        self._discovery = discovery
        self._correlator = correlator
        self._pairer = pairer
        self._renamer = renamer
        self._observer_factory = observer_factory

        self._observer: BaseObserver | None = None
        self._handler = _UploadClosedEventHandler(
            hass,
            options.root_path,
            self.schedule_closed_file,
        )
        self._running = False
        self._active_paths: set[Path] = set()
        self._tasks: set[asyncio.Task[None]] = set()

    @property
    def is_running(self) -> bool:
        """Return True while the watcher is actively accepting upload events."""
        return self._running

    @property
    def event_handler(self) -> FileSystemEventHandler:
        """Return the underlying watchdog FileSystemEventHandler."""
        return self._handler

    async def async_start(self) -> None:
        """Start recursive watchdog observer on root_path off the event loop."""
        if self._running:
            return
        self._running = True
        self._observer = await self._hass.async_add_executor_job(
            _start_observer_sync,
            self._observer_factory,
            self._handler,
            self._options.root_path,
        )

    async def async_stop(self) -> None:
        """Stop observer thread cleanly and cancel/await in-flight upload tasks."""
        self._running = False

        observer = self._observer
        self._observer = None
        if observer is not None:
            await self._hass.async_add_executor_job(
                _stop_observer_sync,
                observer,
            )

        await self._pairer.async_close()

        pending = list(self._tasks)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._tasks.clear()
        self._active_paths.clear()

    @callback
    def schedule_closed_file(self, file_path: Path) -> None:
        """Schedule async pipeline processing for an eligible closed file."""
        if not self._running or file_path in self._active_paths:
            return

        self._active_paths.add(file_path)
        task = self._hass.async_create_task(
            self._async_run_for_path(file_path),
            f"ftp_media_tagger:{file_path.name}",
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _async_run_for_path(self, file_path: Path) -> None:
        """Wrapper ensuring active path tracking and unexpected errors are contained."""
        try:
            await self.async_process_closed_file(file_path)
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception(
                "Unexpected error processing uploaded media file %s",
                file_path,
            )
        finally:
            self._active_paths.discard(file_path)

    async def async_process_closed_file(self, file_path: Path) -> None:
        """Execute end-to-end discovery, correlation, pairing, and atomic rename."""
        if not self._running:
            return
        if self._renamer.is_processed(file_path):
            return

        local_tz = dt_util.get_default_time_zone()
        custom_regex = self._discovery.resolve_custom_regex(file_path)

        parsed = await self._hass.async_add_executor_job(
            _stat_and_parse_sync,
            file_path,
            self._options.root_path,
            local_tz,
            custom_regex,
        )
        if parsed is None:
            return

        target = self._discovery.resolve_media(parsed)
        entity_tags = tuple(entity.tag for entity in target.entities)
        self._renamer.register_known_tags(entity_tags)
        if self._renamer.is_processed(file_path, extra_known_tags=entity_tags):
            return

        if target.ignored or target.device_id is None:
            return

        if parsed.kind is MediaKind.THUMBNAIL:
            matched_unpaired = await self._pairer.async_offer_thumbnail(
                target.camera_key,
                parsed.path,
                parsed.start_time,
            )
            if matched_unpaired is not None:
                await self._renamer.async_rename_late_thumbnail(
                    parsed.path,
                    matched_unpaired.directory,
                    matched_unpaired.final_video_stem,
                )
            return

        # parsed.kind is MediaKind.VIDEO (.mp4)
        matched_tags = await self._correlator.async_correlate(
            target.entities,
            parsed.start_time,
            parsed.end_time,
        )
        paired_thumb = await self._pairer.async_acquire_thumbnail(
            target.camera_key,
            parsed.start_time,
            parsed.end_time,
        )

        try:
            rename_res = await self._renamer.async_rename_media(
                parsed.path,
                matched_tags,
                thumbnail_source=(
                    paired_thumb.path if paired_thumb is not None else None
                ),
            )
        except FileNotFoundError:
            _LOGGER.debug(
                "Uploaded video disappeared before rename could finish: %s",
                parsed.path,
            )
            return

        if rename_res.thumbnail_path is None:
            self._pairer.register_unpaired_video(
                target.camera_key,
                rename_res.video_path.parent,
                parsed.start_time,
                parsed.end_time,
                rename_res.final_video_stem,
            )
