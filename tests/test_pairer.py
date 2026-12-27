"""Unit tests for interval-based multi-thumbnail pairer and async pools."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

from homeassistant.core import HomeAssistant

from custom_components.ftp_media_tagger.const import PENDING_POOL_TTL_SECONDS
from custom_components.ftp_media_tagger.models import IntegrationOptions
from custom_components.ftp_media_tagger.pairer import ThumbnailPairer


def _touch_jpg(directory: Path, name: str) -> Path:
    path = directory / name
    path.write_bytes(b"jpeg")
    return path


async def test_two_tier_selection_prefers_inner_interval_and_latest_timestamp(
    hass: HomeAssistant,
    tmp_path: Path,
) -> None:
    """Verify Tier 1 (inside interval) beats outer margin even with older ts."""
    t_start = datetime(2026, 12, 18, 20, 15, 0, tzinfo=UTC)
    t_end = t_start + timedelta(seconds=20)

    options = IntegrationOptions(
        root_path=tmp_path,
        thumbnail_edge_tolerance_seconds=5,
        thumbnail_wait_seconds=0,
    )
    pairer = ThumbnailPairer(hass, options)

    jpg_before_edge = _touch_jpg(tmp_path, "01_before_edge.jpg")
    jpg_inner_early = _touch_jpg(tmp_path, "02_inner_early.jpg")
    jpg_inner_late = _touch_jpg(tmp_path, "03_inner_late.jpg")
    jpg_outer_after = _touch_jpg(tmp_path, "04_outer_after.jpg")
    jpg_way_outside = _touch_jpg(tmp_path, "05_outside.jpg")

    await pairer.async_offer_thumbnail(
        "frontdoor", jpg_before_edge, t_start - timedelta(seconds=3)
    )
    await pairer.async_offer_thumbnail(
        "frontdoor", jpg_inner_early, t_start + timedelta(seconds=4)
    )
    await pairer.async_offer_thumbnail(
        "frontdoor", jpg_inner_late, t_start + timedelta(seconds=15)
    )
    # Outer tolerance (+3s after video_end) has a LATER timestamp than jpg_inner_late,
    # yet Tier 1 MUST win over Tier 2!
    await pairer.async_offer_thumbnail(
        "frontdoor", jpg_outer_after, t_end + timedelta(seconds=3)
    )
    await pairer.async_offer_thumbnail(
        "frontdoor", jpg_way_outside, t_end + timedelta(seconds=30)
    )

    claimed = await pairer.async_acquire_thumbnail("frontdoor", t_start, t_end)
    assert claimed is not None
    assert claimed.path == jpg_inner_late

    # Only jpg_inner_late was removed; the remaining 4 snapshots stay in pool & on disk!
    remaining_paths = {item.path for item in pairer.pending_thumbnails_for("frontdoor")}
    assert remaining_paths == {
        jpg_before_edge,
        jpg_inner_early,
        jpg_outer_after,
        jpg_way_outside,
    }

    # If remaining inner thumbnail is deleted from disk and another inner one is absent,
    # Tier 2 falls back to the latest outer-tolerance thumbnail (jpg_outer_after).
    jpg_inner_early.unlink()
    claimed_second = await pairer.async_acquire_thumbnail("frontdoor", t_start, t_end)
    assert claimed_second is not None
    assert claimed_second.path == jpg_outer_after


async def test_mp4_waits_for_jpg_within_wait_window_and_times_out_cleanly(
    hass: HomeAssistant,
    tmp_path: Path,
) -> None:
    """Verify .mp4 arriving before .jpg wakes immediately when .jpg arrives."""
    t0 = datetime(2026, 12, 18, 20, 15, 0, tzinfo=UTC)
    options = IntegrationOptions(
        root_path=tmp_path,
        thumbnail_edge_tolerance_seconds=5,
        thumbnail_wait_seconds=2,
    )
    pairer = ThumbnailPairer(hass, options)

    wait_task = asyncio.create_task(
        pairer.async_acquire_thumbnail("backyard", t0, t0 + timedelta(seconds=10))
    )
    await asyncio.sleep(0.05)

    arriving_jpg = _touch_jpg(tmp_path, "arriving.jpg")
    unpaired_hit = await pairer.async_offer_thumbnail(
        "backyard", arriving_jpg, t0 + timedelta(seconds=2)
    )
    assert unpaired_hit is None

    claimed = await wait_task
    assert claimed is not None
    assert claimed.path == arriving_jpg
    assert pairer.pending_thumbnails_for("backyard") == ()

    # Test timeout when no .jpg arrives within thumbnail_wait_seconds.
    fast_timeout_pairer = ThumbnailPairer(
        hass,
        IntegrationOptions(
            root_path=tmp_path,
            thumbnail_edge_tolerance_seconds=5,
            thumbnail_wait_seconds=1,
        ),
    )
    # Offer an out-of-window .jpg while waiting (wakes nothing, times out cleanly).
    timeout_task = asyncio.create_task(
        fast_timeout_pairer.async_acquire_thumbnail("garage", t0, t0)
    )
    await asyncio.sleep(0.05)
    far_jpg = _touch_jpg(tmp_path, "far.jpg")
    await fast_timeout_pairer.async_offer_thumbnail(
        "garage", far_jpg, t0 + timedelta(minutes=2)
    )
    assert await timeout_task is None


async def test_late_jpg_matches_unpaired_video_pool_once(
    hass: HomeAssistant,
    tmp_path: Path,
) -> None:
    """Verify late .jpg after wait timeout matches unpaired video pool once."""
    t_start = datetime(2026, 12, 18, 20, 15, 0, tzinfo=UTC)
    t_end = t_start + timedelta(seconds=20)
    pairer = ThumbnailPairer(
        hass,
        IntegrationOptions(
            root_path=tmp_path,
            thumbnail_edge_tolerance_seconds=5,
            thumbnail_wait_seconds=0,
        ),
    )

    registered = pairer.register_unpaired_video(
        camera_key="frontdoor",
        directory=tmp_path,
        video_start=t_start,
        video_end=t_end,
        final_video_stem="FrontDoor-clip_person",
    )
    assert pairer.unpaired_videos_for("frontdoor") == (registered,)

    late_jpg = _touch_jpg(tmp_path, "late_1.jpg")
    matched_video = await pairer.async_offer_thumbnail(
        "frontdoor", late_jpg, t_start + timedelta(seconds=8)
    )
    assert matched_video == registered
    # Unpaired video entry is consumed and late_jpg is not left in pending pool.
    assert pairer.unpaired_videos_for("frontdoor") == ()
    assert pairer.pending_thumbnails_for("frontdoor") == ()

    # Second late .jpg goes into normal pending pool since video was already consumed.
    late_jpg_2 = _touch_jpg(tmp_path, "late_2.jpg")
    second_match = await pairer.async_offer_thumbnail(
        "frontdoor", late_jpg_2, t_start + timedelta(seconds=12)
    )
    assert second_match is None
    assert len(pairer.pending_thumbnails_for("frontdoor")) == 1

    # If <final_video_stem>.jpg already exists on disk, unpaired entry is evicted.
    pairer.register_unpaired_video(
        camera_key="driveway",
        directory=tmp_path,
        video_start=t_start,
        video_end=t_end,
        final_video_stem="Driveway-clip_vehicle",
    )
    _touch_jpg(tmp_path, "Driveway-clip_vehicle.jpg")
    existing_target_jpg = _touch_jpg(tmp_path, "driveway_late.jpg")
    skipped_match = await pairer.async_offer_thumbnail(
        "driveway", existing_target_jpg, t_start + timedelta(seconds=5)
    )
    assert skipped_match is None
    assert pairer.unpaired_videos_for("driveway") == ()

    # If late source file vanished before check, returns None gracefully.
    pairer.register_unpaired_video(
        camera_key="porch",
        directory=tmp_path,
        video_start=t_start,
        video_end=t_end,
        final_video_stem="Porch-clip",
    )
    vanished_match = await pairer.async_offer_thumbnail(
        "porch", tmp_path / "vanished.jpg", t_start + timedelta(seconds=5)
    )
    assert vanished_match is None


async def test_ttl_eviction_and_async_close_cancels_waiters(
    hass: HomeAssistant,
    tmp_path: Path,
) -> None:
    """Verify 5-minute TTL eviction and clean shutdown release of active waiters."""
    mono_now = 1000.0
    t0 = datetime(2026, 12, 18, 20, 15, 0, tzinfo=UTC)

    pairer = ThumbnailPairer(
        hass,
        IntegrationOptions(root_path=tmp_path, thumbnail_wait_seconds=30),
        monotonic_clock=lambda: mono_now,
    )

    jpg = _touch_jpg(tmp_path, "old.jpg")
    # Upserting same path replaces previous entry.
    await pairer.async_offer_thumbnail("cam1", jpg, t0)
    await pairer.async_offer_thumbnail("cam1", jpg, t0 + timedelta(seconds=1))
    pairer.register_unpaired_video("cam1", tmp_path, t0, t0, "old_clip")
    assert len(pairer.pending_thumbnails_for("cam1")) == 1
    assert len(pairer.unpaired_videos_for("cam1")) == 1

    # Advance monotonic clock beyond 5-minute TTL.
    mono_now += PENDING_POOL_TTL_SECONDS + 1.0
    assert pairer.pending_thumbnails_for("cam1") == ()
    assert pairer.unpaired_videos_for("cam1") == ()

    # Start an active 30s waiter, then call async_close() to verify immediate release.
    waiter_task = asyncio.create_task(pairer.async_acquire_thumbnail("cam1", t0, t0))
    await asyncio.sleep(0.05)
    await pairer.async_close()
    assert await waiter_task is None

    # Operations after close no-op safely.
    assert await pairer.async_offer_thumbnail("cam1", jpg, t0) is None
    assert await pairer.async_acquire_thumbnail("cam1", t0, t0) is None
