"""Atomic in-place media renamer and bounded .storage idempotency store."""

from __future__ import annotations

import asyncio
import heapq
import os
import time
from collections.abc import Callable, Collection, Sequence
from pathlib import Path
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store

from .const import (
    KNOWN_DETECTION_TAGS,
    STORAGE_KEY,
    STORAGE_MAX_ENTRIES,
    STORAGE_SAVE_DELAY_SECONDS,
    STORAGE_TTL_SECONDS,
    STORAGE_VERSION,
)
from .models import IntegrationOptions, RenameResult
from .parser import has_known_tag_suffix


def _plan_and_execute_rename_sync(
    video_path: Path,
    tagged_stem: str,
    thumbnail_source: Path | None,
) -> tuple[Path, str, Path | None]:
    """Resolve collisions and atomically rename video and optional thumbnail."""
    if not video_path.is_file():
        msg = f"Source video no longer exists: {video_path}"
        raise FileNotFoundError(msg)

    effective_thumb = (
        thumbnail_source
        if thumbnail_source is not None and thumbnail_source.is_file()
        else None
    )

    directory = video_path.parent
    video_ext = video_path.suffix

    counter = 0
    while True:
        candidate_stem = tagged_stem if counter == 0 else f"{tagged_stem}_{counter}"
        target_video = directory / f"{candidate_stem}{video_ext}"
        target_thumb = (
            directory / f"{candidate_stem}.jpg" if effective_thumb is not None else None
        )

        video_collides = target_video != video_path and target_video.exists()
        thumb_collides = (
            target_thumb is not None
            and target_thumb != effective_thumb
            and target_thumb.exists()
        )
        if not video_collides and not thumb_collides:
            break
        counter += 1

    if target_video != video_path:
        os.replace(video_path, target_video)

    if (
        effective_thumb is not None
        and target_thumb is not None
        and target_thumb != effective_thumb
    ):
        os.replace(effective_thumb, target_thumb)

    return target_video, candidate_stem, target_thumb


def _execute_late_thumbnail_rename_sync(
    thumbnail_source: Path,
    target_thumb: Path,
) -> bool:
    """Atomically rename a late .jpg if source exists and target does not."""
    if not thumbnail_source.is_file():
        return False
    if target_thumb != thumbnail_source and target_thumb.exists():
        return False
    if target_thumb != thumbnail_source:
        os.replace(thumbnail_source, target_thumb)
    return True


class MediaRenamer:
    """Performs atomic os.replace renames and persists idempotency history."""

    def __init__(
        self,
        hass: HomeAssistant,
        options: IntegrationOptions,
        *,
        epoch_clock: Callable[[], float] = time.time,
        storage_ttl_seconds: int = STORAGE_TTL_SECONDS,
        storage_max_entries: int = STORAGE_MAX_ENTRIES,
    ) -> None:
        """Initialize Home Assistant Store wrapper and serialization lock."""
        self._hass = hass
        self._options = options
        self._clock = epoch_clock
        self._ttl_seconds = storage_ttl_seconds
        self._max_entries = storage_max_entries
        self._store: Store[dict[str, Any]] = Store(
            hass,
            STORAGE_VERSION,
            STORAGE_KEY,
        )
        self._processed: dict[str, float] = {}
        self._known_tags: set[str] = set(KNOWN_DETECTION_TAGS)
        self._lock = asyncio.Lock()

    @property
    def processed_count(self) -> int:
        """Return current number of tracked relative paths in memory."""
        return len(self._processed)

    def register_known_tags(self, tags: Collection[str]) -> None:
        """Register additional auto-discovered tags for stem suffix checks."""
        for tag in tags:
            if tag:
                self._known_tags.add(tag.lower())

    def _to_relative_key(self, path: Path) -> str:
        """Convert a filesystem path into a stable POSIX key under root_path."""
        try:
            return path.relative_to(self._options.root_path).as_posix()
        except ValueError:
            try:
                return (
                    path.resolve()
                    .relative_to(self._options.root_path.resolve())
                    .as_posix()
                )
            except ValueError:
                return path.as_posix()

    def _prune_entries(self, now: float) -> bool:
        """Evict TTL-expired and max-cap overflow entries (oldest first)."""
        changed = False
        cutoff = now - self._ttl_seconds

        expired_keys = [key for key, ts in self._processed.items() if ts < cutoff]
        if expired_keys:
            changed = True
            for key in expired_keys:
                del self._processed[key]

        overflow = len(self._processed) - self._max_entries
        if overflow > 0:
            changed = True
            oldest = heapq.nsmallest(
                overflow,
                self._processed.items(),
                key=lambda item: (item[1], item[0]),
            )
            for key, _ in oldest:
                del self._processed[key]

        return changed

    @callback
    def _serialize_for_store(self) -> dict[str, Any]:
        """Build JSON-serializable dictionary for Home Assistant Store."""
        return {"processed": dict(self._processed)}

    async def async_load(self) -> None:
        """Load persisted processed file index from .storage/ftp_media_tagger."""
        loaded = await self._store.async_load()
        self._processed.clear()
        if isinstance(loaded, dict):
            raw_processed = loaded.get("processed")
            if isinstance(raw_processed, dict):
                for key, raw_ts in raw_processed.items():
                    if isinstance(key, str) and isinstance(raw_ts, (int, float)):
                        self._processed[key] = float(raw_ts)

        if self._prune_entries(self._clock()):
            self._schedule_save()

    async def async_flush(self) -> None:
        """Flush any pending idempotency updates immediately on unload."""
        self._prune_entries(self._clock())
        await self._store.async_save(self._serialize_for_store())

    @callback
    def _schedule_save(self) -> None:
        """Schedule a debounced .storage write via async_delay_save."""
        self._store.async_delay_save(
            self._serialize_for_store,
            STORAGE_SAVE_DELAY_SECONDS,
        )

    def _record_processed_paths(self, paths: Sequence[Path]) -> None:
        """Record finalized media paths and schedule bounded .storage persistence."""
        now = self._clock()
        for path in paths:
            self._processed[self._to_relative_key(path)] = now
        self._prune_entries(now)
        self._schedule_save()

    def is_processed(
        self,
        path: Path,
        *,
        extra_known_tags: Collection[str] = (),
    ) -> bool:
        """Return True if path is in .storage or already carries a known tag suffix."""
        self._prune_entries(self._clock())
        rel_key = self._to_relative_key(path)
        if rel_key in self._processed:
            return True

        effective_tags = (
            self._known_tags | {t.lower() for t in extra_known_tags}
            if extra_known_tags
            else self._known_tags
        )
        return has_known_tag_suffix(path.stem, effective_tags)

    async def async_rename_media(
        self,
        video_path: Path,
        tags: Sequence[str],
        thumbnail_source: Path | None = None,
    ) -> RenameResult:
        """Atomically rename video (if tagged/colliding) and paired thumbnail."""
        clean_tags = tuple(tag for tag in tags if tag)
        self.register_known_tags(clean_tags)

        base_stem = video_path.stem
        tagged_stem = f"{base_stem}_{'_'.join(clean_tags)}" if clean_tags else base_stem

        async with self._lock:
            (
                final_video,
                final_stem,
                final_thumb,
            ) = await self._hass.async_add_executor_job(
                _plan_and_execute_rename_sync,
                video_path,
                tagged_stem,
                thumbnail_source,
            )
            recorded: list[Path] = [final_video]
            if final_thumb is not None:
                recorded.append(final_thumb)
            self._record_processed_paths(recorded)

        return RenameResult(
            video_path=final_video,
            final_video_stem=final_stem,
            thumbnail_path=final_thumb,
            tags=clean_tags,
        )

    async def async_rename_late_thumbnail(
        self,
        thumbnail_source: Path,
        directory: Path,
        final_video_stem: str,
    ) -> Path | None:
        """Atomically rename late .jpg to <final_video_stem>.jpg if absent (§5.2.3)."""
        target_thumb = directory / f"{final_video_stem}.jpg"
        async with self._lock:
            renamed = await self._hass.async_add_executor_job(
                _execute_late_thumbnail_rename_sync,
                thumbnail_source,
                target_thumb,
            )
            if not renamed:
                return None
            self._record_processed_paths([target_thumb])
        return target_thumb
