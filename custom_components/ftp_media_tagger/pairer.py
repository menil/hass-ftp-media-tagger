"""Interval-based multi-thumbnail pairer and bounded 5-minute async pools."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from homeassistant.core import HomeAssistant

from .const import PENDING_POOL_TTL_SECONDS
from .models import IntegrationOptions, PendingThumbnail, UnpairedVideo


@dataclass(slots=True)
class _VideoWaiter:
    """In-flight .mp4 task waiting up to thumbnail_wait_seconds for a .jpg."""

    video_start: datetime
    video_end: datetime
    event: asyncio.Event


def _check_existing_paths_sync(paths: Sequence[Path]) -> set[Path]:
    """Return the subset of paths that currently exist as regular files."""
    return {path for path in paths if path.is_file()}


def _target_thumb_missing_and_source_exists_sync(
    source_path: Path,
    target_thumb_path: Path,
) -> tuple[bool, bool]:
    """Check source thumbnail existence and target <final_stem>.jpg absence."""
    return source_path.is_file(), not target_thumb_path.exists()


class ThumbnailPairer:
    """Coordinates per-camera pending .jpg and unpaired .mp4 pools (5m TTL)."""

    def __init__(
        self,
        hass: HomeAssistant,
        options: IntegrationOptions,
        *,
        monotonic_clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Initialize per-camera pending thumbnail and unpaired video pools."""
        self._hass = hass
        self._options = options
        self._clock = monotonic_clock
        self._pending_thumbnails: dict[str, list[PendingThumbnail]] = {}
        self._unpaired_videos: dict[str, list[UnpairedVideo]] = {}
        self._active_waiters: dict[str, list[_VideoWaiter]] = {}
        self._next_expiry: float | None = None
        self._shutdown_event = asyncio.Event()

    @property
    def edge_tolerance(self) -> timedelta:
        """Return configured outer thumbnail edge tolerance as a timedelta."""
        return timedelta(seconds=self._options.thumbnail_edge_tolerance_seconds)

    def _track_expiry(self, expires_at: float) -> None:
        """Record earliest upcoming expiration timestamp for O(1) prune checks."""
        if self._next_expiry is None or expires_at < self._next_expiry:
            self._next_expiry = expires_at

    def _prune_expired(self, now: float) -> None:
        """Evict entries older than PENDING_POOL_TTL_SECONDS when due."""
        if self._next_expiry is None or now < self._next_expiry:
            return

        earliest: float | None = None
        for key in list(self._pending_thumbnails):
            active_thumbs = [
                item for item in self._pending_thumbnails[key] if item.expires_at > now
            ]
            if active_thumbs:
                self._pending_thumbnails[key] = active_thumbs
                bucket_min = min(item.expires_at for item in active_thumbs)
                earliest = bucket_min if earliest is None else min(earliest, bucket_min)
            else:
                del self._pending_thumbnails[key]

        for key in list(self._unpaired_videos):
            active_videos = [
                item for item in self._unpaired_videos[key] if item.expires_at > now
            ]
            if active_videos:
                self._unpaired_videos[key] = active_videos
                bucket_min = min(item.expires_at for item in active_videos)
                earliest = bucket_min if earliest is None else min(earliest, bucket_min)
            else:
                del self._unpaired_videos[key]

        self._next_expiry = earliest

    def pending_thumbnails_for(
        self,
        camera_key: str,
    ) -> tuple[PendingThumbnail, ...]:
        """Return non-expired pending thumbnails currently tracked for camera_key."""
        self._prune_expired(self._clock())
        return tuple(self._pending_thumbnails.get(camera_key, ()))

    def unpaired_videos_for(
        self,
        camera_key: str,
    ) -> tuple[UnpairedVideo, ...]:
        """Return non-expired unpaired videos currently tracked for camera_key."""
        self._prune_expired(self._clock())
        return tuple(self._unpaired_videos.get(camera_key, ()))

    def register_unpaired_video(
        self,
        camera_key: str,
        directory: Path,
        video_start: datetime,
        video_end: datetime,
        final_video_stem: str,
    ) -> UnpairedVideo:
        """Record a finalized .mp4 without a thumbnail for late .jpg matching."""
        now = self._clock()
        self._prune_expired(now)
        entry = UnpairedVideo(
            camera_key=camera_key,
            directory=directory,
            video_start=video_start,
            video_end=video_end,
            final_video_stem=final_video_stem,
            added_at=now,
            expires_at=now + PENDING_POOL_TTL_SECONDS,
        )
        bucket = self._unpaired_videos.setdefault(camera_key, [])
        bucket.append(entry)
        self._track_expiry(entry.expires_at)
        return entry

    async def async_offer_thumbnail(
        self,
        camera_key: str,
        path: Path,
        timestamp: datetime,
    ) -> UnpairedVideo | None:
        """Add a settled .jpg to the pool, wake waiters, or match an unpaired video."""
        if self._shutdown_event.is_set():
            return None

        now = self._clock()
        self._prune_expired(now)
        edge = self.edge_tolerance

        # 1. If an active .mp4 waiter covers this timestamp, enqueue and wake it.
        matching_waiters = [
            waiter
            for waiter in self._active_waiters.get(camera_key, ())
            if (waiter.video_start - edge) <= timestamp <= (waiter.video_end + edge)
        ]
        if matching_waiters:
            self._insert_pending_thumbnail(camera_key, path, timestamp, now)
            for waiter in matching_waiters:
                waiter.event.set()
            return None

        # 2. Check if this late .jpg matches a finalized unpaired video (§5.2.3).
        unpaired_bucket = self._unpaired_videos.get(camera_key)
        if unpaired_bucket:
            candidates = [
                uv
                for uv in unpaired_bucket
                if (uv.video_start - edge) <= timestamp <= (uv.video_end + edge)
            ]
            # Prefer videos whose [video_start, video_end] directly contains timestamp.
            candidates.sort(
                key=lambda uv: (
                    0 if uv.video_start <= timestamp <= uv.video_end else 1,
                    uv.added_at,
                )
            )
            for candidate in candidates:
                target_jpg = candidate.directory / f"{candidate.final_video_stem}.jpg"
                source_ok, target_missing = await self._hass.async_add_executor_job(
                    _target_thumb_missing_and_source_exists_sync,
                    path,
                    target_jpg,
                )
                if not source_ok:
                    return None
                # Remove candidate either way: if target_jpg already exists on disk,
                # this video no longer needs a late thumbnail.
                unpaired_bucket.remove(candidate)
                if not unpaired_bucket:
                    self._unpaired_videos.pop(camera_key, None)
                if target_missing:
                    return candidate

        # 3. Otherwise retain in the 5-minute pending thumbnail pool.
        self._insert_pending_thumbnail(camera_key, path, timestamp, now)
        return None

    def _insert_pending_thumbnail(
        self,
        camera_key: str,
        path: Path,
        timestamp: datetime,
        now: float,
    ) -> PendingThumbnail:
        """Upsert a PendingThumbnail entry in camera_key's pending pool."""
        entry = PendingThumbnail(
            camera_key=camera_key,
            path=path,
            timestamp=timestamp,
            added_at=now,
            expires_at=now + PENDING_POOL_TTL_SECONDS,
        )
        bucket = self._pending_thumbnails.setdefault(camera_key, [])
        bucket[:] = [item for item in bucket if item.path != path]
        bucket.append(entry)
        self._track_expiry(entry.expires_at)
        return entry

    async def _async_claim_best_thumbnail(
        self,
        camera_key: str,
        video_start: datetime,
        video_end: datetime,
    ) -> PendingThumbnail | None:
        """Select and remove only the winning .jpg using two-tier interval priority."""
        now = self._clock()
        self._prune_expired(now)

        bucket = self._pending_thumbnails.get(camera_key)
        if not bucket:
            return None

        edge = self.edge_tolerance
        window_start = video_start - edge
        window_end = video_end + edge

        in_window = [
            item for item in bucket if window_start <= item.timestamp <= window_end
        ]
        if not in_window:
            return None

        existing_paths = await self._hass.async_add_executor_job(
            _check_existing_paths_sync,
            [item.path for item in in_window],
        )

        # Evict any candidate whose underlying file disappeared from disk.
        missing_paths = {item.path for item in in_window} - existing_paths
        if missing_paths:
            bucket[:] = [item for item in bucket if item.path not in missing_paths]
            if not bucket:
                self._pending_thumbnails.pop(camera_key, None)

        valid_candidates = [item for item in in_window if item.path in existing_paths]
        if not valid_candidates:
            return None

        tier_1 = [
            item
            for item in valid_candidates
            if video_start <= item.timestamp <= video_end
        ]
        tier_2 = [
            item
            for item in valid_candidates
            if not (video_start <= item.timestamp <= video_end)
        ]
        preferred_tier = tier_1 if tier_1 else tier_2

        winner = max(
            preferred_tier,
            key=lambda item: (item.timestamp, item.added_at, item.path.name),
        )
        bucket.remove(winner)
        if not bucket:
            self._pending_thumbnails.pop(camera_key, None)
        return winner

    async def async_acquire_thumbnail(
        self,
        camera_key: str,
        video_start: datetime,
        video_end: datetime,
    ) -> PendingThumbnail | None:
        """Claim best pending .jpg immediately, or wait up to thumbnail_wait_seconds."""
        if self._shutdown_event.is_set():
            return None

        immediate = await self._async_claim_best_thumbnail(
            camera_key, video_start, video_end
        )
        if immediate is not None:
            return immediate

        wait_seconds = self._options.thumbnail_wait_seconds
        if wait_seconds <= 0 or self._shutdown_event.is_set():
            return None

        waiter = _VideoWaiter(
            video_start=video_start,
            video_end=video_end,
            event=asyncio.Event(),
        )
        waiter_bucket = self._active_waiters.setdefault(camera_key, [])
        waiter_bucket.append(waiter)

        deadline = self._clock() + wait_seconds
        try:
            while not self._shutdown_event.is_set():
                # Re-check pool after registering waiter to prevent missed wakeups.
                claimed = await self._async_claim_best_thumbnail(
                    camera_key, video_start, video_end
                )
                if claimed is not None:
                    return claimed

                remaining = deadline - self._clock()
                if remaining <= 0:
                    return None

                waiter.event.clear()
                try:
                    await asyncio.wait_for(waiter.event.wait(), timeout=remaining)
                except TimeoutError:
                    return await self._async_claim_best_thumbnail(
                        camera_key, video_start, video_end
                    )
        finally:
            current_bucket = self._active_waiters.get(camera_key)
            if current_bucket and waiter in current_bucket:
                current_bucket.remove(waiter)
                if not current_bucket:
                    self._active_waiters.pop(camera_key, None)

        return None

    async def async_close(self) -> None:
        """Release all in-flight thumbnail waiters and clear pools on unload."""
        self._shutdown_event.set()
        for waiters in self._active_waiters.values():
            for waiter in waiters:
                waiter.event.set()
        self._active_waiters.clear()
        self._pending_thumbnails.clear()
        self._unpaired_videos.clear()
