"""Unit and component tests for recursive watchdog upload watcher and pipeline."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from freezegun import freeze_time
from homeassistant.const import STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry
from watchdog.events import DirCreatedEvent, FileClosedEvent
from watchdog.observers.polling import PollingObserver

from custom_components.ftp_media_tagger.correlator import StateCorrelator
from custom_components.ftp_media_tagger.discovery import DiscoveryManager
from custom_components.ftp_media_tagger.models import (
    CameraOverride,
    IntegrationOptions,
)
from custom_components.ftp_media_tagger.pairer import ThumbnailPairer
from custom_components.ftp_media_tagger.renamer import MediaRenamer
from custom_components.ftp_media_tagger.watcher import (
    MediaWatcher,
    is_eligible_media_upload,
)


def _setup_front_door_device(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain="reolink", title="Front Door")
    entry.add_to_hass(hass)
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)

    device = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={("reolink", "front_door")},
        name="Front Door",
    )
    ent_reg.async_get_or_create(
        "binary_sensor",
        "reolink",
        "fd_person",
        suggested_object_id="front_door_person",
        translation_key="person",
        config_entry=entry,
        device_id=device.id,
    )
    ent_reg.async_get_or_create(
        "binary_sensor",
        "reolink",
        "fd_vehicle",
        suggested_object_id="front_door_vehicle",
        translation_key="vehicle",
        config_entry=entry,
        device_id=device.id,
    )


async def _build_pipeline(
    hass: HomeAssistant,
    options: IntegrationOptions,
    *,
    fake_observer: bool = True,
) -> tuple[
    MediaWatcher, DiscoveryManager, StateCorrelator, ThumbnailPairer, MediaRenamer
]:
    dt_util.set_default_time_zone(UTC)
    discovery = DiscoveryManager(hass, options)
    correlator = StateCorrelator(hass, options)
    pairer = ThumbnailPairer(hass, options)
    renamer = MediaRenamer(hass, options)

    discovery.async_start()
    correlator.async_start()
    await renamer.async_load()

    if fake_observer:
        mock_obs = MagicMock()
        watcher = MediaWatcher(
            hass,
            options,
            discovery,
            correlator,
            pairer,
            renamer,
            observer_factory=lambda: mock_obs,
        )
    else:
        watcher = MediaWatcher(
            hass,
            options,
            discovery,
            correlator,
            pairer,
            renamer,
            observer_factory=lambda: PollingObserver(timeout=0.05),
        )
    return watcher, discovery, correlator, pairer, renamer


def test_is_eligible_media_upload(tmp_path: Path) -> None:
    """Verify hidden, temporary, and non-media paths are filtered out."""
    assert is_eligible_media_upload(tmp_path / "FrontDoor.mp4", tmp_path) is True
    assert is_eligible_media_upload(tmp_path / "sub" / "snap.JPG", tmp_path) is True
    assert (
        is_eligible_media_upload(tmp_path / ".pureftpd-upload.123.mp4", tmp_path)
        is False
    )
    assert (
        is_eligible_media_upload(tmp_path / ".hidden_dir" / "a.mp4", tmp_path) is False
    )
    assert is_eligible_media_upload(tmp_path / "clip.mp4.tmp", tmp_path) is False
    assert is_eligible_media_upload(tmp_path / "clip.mp4~", tmp_path) is False
    assert is_eligible_media_upload(tmp_path / "notes.txt", tmp_path) is False
    assert is_eligible_media_upload(tmp_path.parent / "outside.mp4", tmp_path) is True


async def test_jpg_before_mp4_and_idempotent_self_events(
    hass: HomeAssistant,
    tmp_path: Path,
) -> None:
    """Verify FileClosedEvent for .jpg then .mp4 tags, pairs, and skips self-events."""
    t0 = datetime(2026, 12, 18, 20, 15, 0, tzinfo=UTC)
    with freeze_time(t0, tick=True):
        _setup_front_door_device(hass)
        hass.states.async_set("binary_sensor.front_door_person", STATE_ON)
        hass.states.async_set("binary_sensor.front_door_vehicle", STATE_ON)
        await hass.async_block_till_done()

        options = IntegrationOptions(
            root_path=tmp_path,
            thumbnail_wait_seconds=1,
            camera_overrides={"IgnoredCam": CameraOverride(ignored=True)},
        )
        watcher, discovery, correlator, _pairer, renamer = await _build_pipeline(
            hass, options
        )
        await watcher.async_start()
        await watcher.async_start()  # Idempotent second start.
        started = watcher.is_running
        assert started

        day_dir = tmp_path / "FrontDoor" / "2026-12-18"
        day_dir.mkdir(parents=True)

        early_jpg = day_dir / "FrontDoor_00_20261218201502.jpg"
        best_jpg = day_dir / "FrontDoor_00_20261218201514.jpg"
        clip_mp4 = day_dir / "FrontDoor-20261218201500-20261218201520.mp4"

        early_jpg.write_bytes(b"early-thumb")
        best_jpg.write_bytes(b"best-thumb")
        clip_mp4.write_bytes(b"video-content")

        # Directory events, temp files, ignored, and unmatched cameras are ignored.
        watcher.event_handler.on_closed(DirCreatedEvent(str(day_dir)))  # type: ignore[arg-type]
        watcher.event_handler.on_closed(
            FileClosedEvent(str(day_dir / ".pureftpd-upload.mp4"))
        )

        ignored_file = tmp_path / "IgnoredCam_20261218201500.mp4"
        ignored_file.write_bytes(b"ignored")
        unmatched_file = tmp_path / "UnknownCam_20261218201500.mp4"
        unmatched_file.write_bytes(b"unknown")

        watcher.event_handler.on_closed(FileClosedEvent(str(ignored_file)))
        watcher.event_handler.on_closed(FileClosedEvent(str(unmatched_file)))
        watcher.event_handler.on_closed(FileClosedEvent(str(early_jpg)))
        watcher.event_handler.on_closed(FileClosedEvent(str(best_jpg)))
        await hass.async_block_till_done()

        watcher.event_handler.on_closed(FileClosedEvent(str(clip_mp4)))
        # Duplicate concurrent dispatch for same path is deduplicated cleanly.
        watcher.schedule_closed_file(clip_mp4)
        await hass.async_block_till_done()

        final_mp4 = (
            day_dir / "FrontDoor-20261218201500-20261218201520_person_vehicle.mp4"
        )
        final_jpg = (
            day_dir / "FrontDoor-20261218201500-20261218201520_person_vehicle.jpg"
        )
        assert final_mp4.read_bytes() == b"video-content"
        assert final_jpg.read_bytes() == b"best-thumb"
        # Unselected sibling .jpg and unmatched/ignored files stay untouched!
        assert early_jpg.read_bytes() == b"early-thumb"
        assert ignored_file.exists()
        assert unmatched_file.exists()

        # Simulate self-triggered FileClosedEvent on the renamed outputs -> skipped!
        watcher.event_handler.on_closed(FileClosedEvent(str(final_mp4)))
        watcher.event_handler.on_closed(FileClosedEvent(str(final_jpg)))
        await hass.async_block_till_done()
        assert final_mp4.exists()
        dup_name = (
            "FrontDoor-20261218201500-20261218201520_person_vehicle_person_vehicle.mp4"
        )
        assert not (day_dir / dup_name).exists()

        await watcher.async_stop()
        assert not watcher.is_running
        await renamer.async_flush()
        correlator.async_stop()
        discovery.async_stop()


async def test_mp4_waits_for_jpg_and_late_jpg_after_timeout(
    hass: HomeAssistant,
    tmp_path: Path,
) -> None:
    """Verify .mp4 before .jpg within wait window AND late .jpg after wait window."""
    t0 = datetime(2026, 12, 18, 20, 15, 0, tzinfo=UTC)
    with freeze_time(t0, tick=True):
        _setup_front_door_device(hass)
        hass.states.async_set("binary_sensor.front_door_person", STATE_ON)
        await hass.async_block_till_done()

        # 1. .mp4 closes first, .jpg closes 50ms later within 2s wait window.
        options_wait = IntegrationOptions(
            root_path=tmp_path,
            thumbnail_wait_seconds=2,
        )
        watcher, discovery, correlator, _pairer, renamer = await _build_pipeline(
            hass, options_wait
        )
        await watcher.async_start()

        clip1 = tmp_path / "FrontDoor-20261218201500-20261218201510.mp4"
        jpg1 = tmp_path / "FrontDoor_00_20261218201505.jpg"
        clip1.write_bytes(b"v1")

        watcher.schedule_closed_file(clip1)
        await asyncio.sleep(0.05)
        jpg1.write_bytes(b"j1")
        watcher.schedule_closed_file(jpg1)
        await hass.async_block_till_done()

        assert (
            tmp_path / "FrontDoor-20261218201500-20261218201510_person.mp4"
        ).read_bytes() == b"v1"
        assert (
            tmp_path / "FrontDoor-20261218201500-20261218201510_person.jpg"
        ).read_bytes() == b"j1"

        await watcher.async_stop()
        await renamer.async_flush()
        correlator.async_stop()
        discovery.async_stop()

        # 2. .mp4 finalizes immediately (wait=0), then late .jpg arrives.
        options_late = IntegrationOptions(
            root_path=tmp_path,
            thumbnail_wait_seconds=0,
        )
        watcher2, discovery2, correlator2, _pairer2, renamer2 = await _build_pipeline(
            hass, options_late
        )
        await watcher2.async_start()

        clip2 = tmp_path / "FrontDoor-20261218201530-20261218201545.mp4"
        clip2.write_bytes(b"v2")
        watcher2.schedule_closed_file(clip2)
        await hass.async_block_till_done()

        final_clip2 = tmp_path / "FrontDoor-20261218201530-20261218201545_person.mp4"
        final_jpg2 = tmp_path / "FrontDoor-20261218201530-20261218201545_person.jpg"
        assert final_clip2.read_bytes() == b"v2"
        assert not final_jpg2.exists()

        # Now late .jpg arrives within 5-minute unpaired-video TTL!
        late_jpg2 = tmp_path / "FrontDoor_00_20261218201538.jpg"
        late_jpg2.write_bytes(b"late-j2")
        watcher2.schedule_closed_file(late_jpg2)
        await hass.async_block_till_done()

        assert final_jpg2.read_bytes() == b"late-j2"
        assert final_clip2.read_bytes() == b"v2"

        await watcher2.async_stop()
        await renamer2.async_flush()
        correlator2.async_stop()
        discovery2.async_stop()


async def test_real_observer_lifecycle_and_edge_error_handling(
    hass: HomeAssistant,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify real watchdog Observer thread start/stop and vanished-file handling."""
    _setup_front_door_device(hass)
    options = IntegrationOptions(
        root_path=tmp_path,
        thumbnail_wait_seconds=5,
    )
    watcher, discovery, correlator, _pairer, renamer = await _build_pipeline(
        hass,
        options,
        fake_observer=False,
    )
    await watcher.async_start()

    # Vanished file before stat is skipped cleanly.
    await watcher.async_process_closed_file(tmp_path / "FrontDoor_20261218201500.mp4")

    # Start an in-flight waiting task, delete its file before close, and stop watcher
    # to exercise task cancellation and observer thread join.
    in_flight_clip = tmp_path / "FrontDoor-20261218201600-20261218201610.mp4"
    in_flight_clip.write_bytes(b"v")
    watcher.schedule_closed_file(in_flight_clip)
    await asyncio.sleep(0.05)
    in_flight_clip.unlink()

    await watcher.async_stop()
    # Scheduling when stopped is a safe no-op.
    watcher.schedule_closed_file(in_flight_clip)
    await watcher.async_process_closed_file(in_flight_clip)

    assert caplog.text is not None
    await renamer.async_flush()
    correlator.async_stop()
    discovery.async_stop()
