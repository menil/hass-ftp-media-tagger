"""Unit tests for atomic in-place media renamer and .storage idempotency store."""

from __future__ import annotations

from pathlib import Path

import pytest
from homeassistant.core import HomeAssistant

from custom_components.ftp_media_tagger.models import IntegrationOptions
from custom_components.ftp_media_tagger.renamer import MediaRenamer


def _write_file(path: Path, payload: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return path


async def test_tagged_and_untagged_renames_preserve_other_thumbnails(
    hass: HomeAssistant,
    tmp_path: Path,
) -> None:
    """Verify tagged and untagged renames in YYYY-MM-DD/ subfolders."""
    options = IntegrationOptions(root_path=tmp_path)
    renamer = MediaRenamer(hass, options)
    await renamer.async_load()

    day_dir = tmp_path / "FrontDoor" / "2026-12-18"
    video = _write_file(
        day_dir / "FrontDoor-20261218201500-20261218201520.mp4",
        b"video-bytes",
    )
    best_jpg = _write_file(
        day_dir / "FrontDoor_00_20261218201512.jpg",
        b"best-thumb",
    )
    extra_jpg = _write_file(
        day_dir / "FrontDoor_00_20261218201502.jpg",
        b"extra-thumb",
    )

    result = await renamer.async_rename_media(
        video,
        tags=("person", "vehicle"),
        thumbnail_source=best_jpg,
    )

    expected_stem = "FrontDoor-20261218201500-20261218201520_person_vehicle"
    assert result.final_video_stem == expected_stem
    assert result.video_path == day_dir / f"{expected_stem}.mp4"
    assert result.thumbnail_path == day_dir / f"{expected_stem}.jpg"
    assert result.video_path.read_bytes() == b"video-bytes"
    assert result.thumbnail_path.read_bytes() == b"best-thumb"
    assert not video.exists()
    assert not best_jpg.exists()
    # Unselected sibling .jpg remains completely intact!
    assert extra_jpg.read_bytes() == b"extra-thumb"
    assert renamer.is_processed(result.video_path) is True
    assert renamer.is_processed(result.thumbnail_path) is True
    assert renamer.is_processed(extra_jpg) is False

    # Untagged video stays unchanged on disk while .jpg becomes <original_stem>.jpg.
    untagged_video = _write_file(
        day_dir / "FrontDoor-20261218210000-20261218210015.mp4",
        b"untagged-video",
    )
    untagged_jpg = _write_file(
        day_dir / "FrontDoor_00_20261218210005.jpeg",
        b"untagged-thumb",
    )
    untagged_res = await renamer.async_rename_media(
        untagged_video,
        tags=(),
        thumbnail_source=untagged_jpg,
    )
    assert untagged_res.video_path == untagged_video
    assert untagged_res.video_path.read_bytes() == b"untagged-video"
    assert (
        untagged_res.thumbnail_path
        == day_dir / "FrontDoor-20261218210000-20261218210015.jpg"
    )
    assert untagged_res.thumbnail_path.read_bytes() == b"untagged-thumb"
    assert renamer.is_processed(untagged_video) is True
    assert renamer.is_processed(untagged_res.thumbnail_path) is True


async def test_collision_counters_and_late_thumbnail_safety(
    hass: HomeAssistant,
    tmp_path: Path,
) -> None:
    """Verify _1, _2 collision handling across .mp4/.jpg pairs and late .jpg safety."""
    renamer = MediaRenamer(hass, IntegrationOptions(root_path=tmp_path))
    await renamer.async_load()

    # Pre-create conflicting _person.mp4 and _person_1.jpg so counter advances to _2!
    _write_file(tmp_path / "Clip_person.mp4", b"existing-mp4")
    _write_file(tmp_path / "Clip_person_1.jpg", b"existing-jpg-1")

    new_video = _write_file(tmp_path / "Clip.mp4", b"new-mp4")
    new_jpg = _write_file(tmp_path / "Snap.jpg", b"new-jpg")

    res = await renamer.async_rename_media(
        new_video,
        tags=("person",),
        thumbnail_source=new_jpg,
    )
    assert res.final_video_stem == "Clip_person_2"
    assert res.video_path == tmp_path / "Clip_person_2.mp4"
    assert res.thumbnail_path == tmp_path / "Clip_person_2.jpg"
    assert (tmp_path / "Clip_person.mp4").read_bytes() == b"existing-mp4"
    assert (tmp_path / "Clip_person_1.jpg").read_bytes() == b"existing-jpg-1"

    # Late thumbnail rename succeeds when <final_video_stem>.jpg is absent.
    late_src = _write_file(tmp_path / "late_snap.jpg", b"late-bytes")
    late_dst = await renamer.async_rename_late_thumbnail(
        late_src, tmp_path, "FinalizedClip_vehicle"
    )
    assert late_dst == tmp_path / "FinalizedClip_vehicle.jpg"
    assert late_dst.read_bytes() == b"late-bytes"
    assert renamer.is_processed(late_dst) is True

    # Second late thumbnail skips safely without overwriting existing .jpg target!
    second_late = _write_file(tmp_path / "late_snap_2.jpg", b"other-bytes")
    assert (
        await renamer.async_rename_late_thumbnail(
            second_late, tmp_path, "FinalizedClip_vehicle"
        )
        is None
    )
    assert late_dst.read_bytes() == b"late-bytes"
    assert second_late.read_bytes() == b"other-bytes"

    # Missing source files handled gracefully.
    assert (
        await renamer.async_rename_late_thumbnail(
            tmp_path / "missing.jpg", tmp_path, "AnyStem"
        )
        is None
    )
    with pytest.raises(FileNotFoundError):
        await renamer.async_rename_media(tmp_path / "missing.mp4", tags=())


async def test_storage_persistence_pruning_and_tag_suffix_idempotency(
    hass: HomeAssistant,
    tmp_path: Path,
) -> None:
    """Verify .storage persistence, TTL & max-cap pruning, and tag suffix check."""
    now_epoch = 1_000_000.0
    renamer = MediaRenamer(
        hass,
        IntegrationOptions(root_path=tmp_path),
        epoch_clock=lambda: now_epoch,
        storage_ttl_seconds=100,
        storage_max_entries=3,
    )
    await renamer.async_load()

    for idx in range(5):
        now_epoch += 10.0
        clip = _write_file(tmp_path / f"clip_{idx}.mp4", b"v")
        await renamer.async_rename_media(clip, tags=())

    # Max entries cap (3) keeps only the 3 newest entries (clip_2, clip_3, clip_4).
    assert renamer.processed_count == 3
    assert renamer.is_processed(tmp_path / "clip_0.mp4") is False
    assert renamer.is_processed(tmp_path / "clip_4.mp4") is True

    await renamer.async_flush()

    # Reload in a fresh MediaRenamer instance: verifies .storage persistence!
    reloaded = MediaRenamer(
        hass,
        IntegrationOptions(root_path=tmp_path),
        epoch_clock=lambda: now_epoch,
        storage_ttl_seconds=100,
        storage_max_entries=3,
    )
    await reloaded.async_load()
    assert reloaded.processed_count == 3
    assert reloaded.is_processed(tmp_path / "clip_4.mp4") is True

    # Advance clock past TTL (100s) -> entries prune automatically on reload/check!
    now_epoch += 500.0
    expired_reloaded = MediaRenamer(
        hass,
        IntegrationOptions(root_path=tmp_path),
        epoch_clock=lambda: now_epoch,
        storage_ttl_seconds=100,
        storage_max_entries=3,
    )
    await expired_reloaded.async_load()
    assert expired_reloaded.processed_count == 0
    assert expired_reloaded.is_processed(tmp_path / "clip_4.mp4") is False

    # Tag suffix check catches pre-tagged files even after .storage pruning,
    # including extra_known_tags and symlinked/outside paths!
    assert expired_reloaded.is_processed(tmp_path / "FrontDoor_person.mp4") is True
    assert (
        expired_reloaded.is_processed(
            tmp_path / "FrontDoor_customfox.mp4",
            extra_known_tags=("customfox",),
        )
        is True
    )

    outside_file = tmp_path.parent / "outside_untagged.mp4"
    assert expired_reloaded.is_processed(outside_file) is False

    link_dir = tmp_path.parent / f"{tmp_path.name}_symlink"
    link_dir.symlink_to(tmp_path)
    try:
        inside_clip = _write_file(tmp_path / "via_real.mp4", b"v")
        await expired_reloaded.async_rename_media(inside_clip, tags=())
        assert expired_reloaded.is_processed(link_dir / "via_real.mp4") is True
    finally:
        link_dir.unlink(missing_ok=True)
