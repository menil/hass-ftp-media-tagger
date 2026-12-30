"""End-to-end integration tests across multi-camera FTP upload scenarios."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from freezegun import freeze_time
from homeassistant.components import recorder
from homeassistant.components.recorder.const import DOMAIN as RECORDER_DOMAIN
from homeassistant.config_entries import SOURCE_USER
from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import recorder as recorder_helper
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)
from watchdog.events import FileClosedEvent

from custom_components.ftp_media_tagger import FtpMediaTaggerRuntimeData
from custom_components.ftp_media_tagger.config_flow import CONF_BROWSER_ACTION
from custom_components.ftp_media_tagger.const import (
    CONF_CAMERA_OVERRIDES,
    CONF_MULTI_TAG_MODE,
    CONF_OVERRIDE_DEVICE_ID,
    CONF_ROOT_PATH,
    CONF_THUMBNAIL_WAIT_SECONDS,
    DOMAIN,
    MultiTagMode,
)
from custom_components.ftp_media_tagger.storage_browser import DiscoveredDirectory
from custom_components.ftp_media_tagger.yaml_config import get_yaml_config_path


def _register_camera_device(
    hass: HomeAssistant,
    *,
    name: str,
    ident: str,
    binary_tags: tuple[str, ...] = (),
    event_tags: tuple[str, ...] = (),
) -> dr.DeviceEntry:
    """Register a camera device and its detection entities in HA registries."""
    provider_entry = MockConfigEntry(domain="reolink", title=name)
    provider_entry.add_to_hass(hass)

    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    device = dev_reg.async_get_or_create(
        config_entry_id=provider_entry.entry_id,
        identifiers={("reolink", ident)},
        name=name,
    )
    ent_reg.async_get_or_create(
        "camera",
        "reolink",
        f"{ident}_camera",
        suggested_object_id=ident,
        config_entry=provider_entry,
        device_id=device.id,
    )
    for tag in binary_tags:
        ent_reg.async_get_or_create(
            "binary_sensor",
            "reolink",
            f"{ident}_{tag}",
            suggested_object_id=f"{ident}_{tag}",
            translation_key=tag,
            config_entry=provider_entry,
            device_id=device.id,
        )
    for tag in event_tags:
        ent_reg.async_get_or_create(
            "event",
            "reolink",
            f"{ident}_{tag}",
            suggested_object_id=f"{ident}_{tag}",
            translation_key=tag,
            config_entry=provider_entry,
            device_id=device.id,
        )
    return device


def _upload_and_close(
    runtime: FtpMediaTaggerRuntimeData,
    file_path: Path,
    content: bytes,
) -> Path:
    """Simulate an FTP server writing bytes and closing the file handle."""
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_bytes(content)
    runtime.watcher.event_handler.on_closed(FileClosedEvent(str(file_path)))
    return file_path


async def test_e2e_multitag_burst_thumbnails_and_untagged_passthrough(
    hass: HomeAssistant,
    tmp_path: Path,
) -> None:
    """Verify all/priority tagging, untagged clips, and 4-snapshot burst pairing."""
    dt_util.set_default_time_zone(UTC)
    t0 = datetime(2026, 12, 18, 20, 15, 0, tzinfo=UTC)

    with freeze_time(t0, tick=True):
        _register_camera_device(
            hass,
            name="Front Door",
            ident="front_door",
            binary_tags=("person", "vehicle"),
            event_tags=("doorbell",),
        )

        entry = MockConfigEntry(
            domain=DOMAIN,
            data={CONF_ROOT_PATH: str(tmp_path)},
            options={
                CONF_MULTI_TAG_MODE: MultiTagMode.ALL.value,
                CONF_THUMBNAIL_WAIT_SECONDS: 0,
            },
        )
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        runtime: FtpMediaTaggerRuntimeData = entry.runtime_data
        day_dir = tmp_path / "Front Door" / "2026-12-18"

        # Activate person + vehicle + doorbell during [20:15:00, 20:15:20].
        hass.states.async_set("binary_sensor.front_door_person", STATE_ON)
        hass.states.async_set("binary_sensor.front_door_vehicle", STATE_ON)
        hass.states.async_set(
            "event.front_door_doorbell",
            (t0 + timedelta(seconds=2)).isoformat(),
        )
        await hass.async_block_till_done()

        # Upload 4 burst .jpg snapshots: before edge (-3s), inner early (+4s),
        # inner latest (+16s), and outer after (+23s).
        snap_before = _upload_and_close(
            runtime,
            day_dir / "Front Door_00_20261218201457.jpg",
            b"snap-before",
        )
        snap_inner_early = _upload_and_close(
            runtime,
            day_dir / "Front Door_00_20261218201504.jpg",
            b"snap-inner-early",
        )
        snap_inner_latest = _upload_and_close(
            runtime,
            day_dir / "Front Door_00_20261218201516.jpg",
            b"snap-inner-latest",
        )
        snap_outer_after = _upload_and_close(
            runtime,
            day_dir / "Front Door_00_20261218201523.jpg",
            b"snap-outer-after",
        )
        await hass.async_block_till_done()

        _upload_and_close(
            runtime,
            day_dir / "FrontDoor-20261218201500-20261218201520.mp4",
            b"clip-1",
        )
        await hass.async_block_till_done()

        expected_stem = (
            "FrontDoor-20261218201500-20261218201520_person_vehicle_doorbell"
        )
        assert (day_dir / f"{expected_stem}.mp4").read_bytes() == b"clip-1"
        assert (day_dir / f"{expected_stem}.jpg").read_bytes() == b"snap-inner-latest"
        # All 3 unselected snapshots remain intact on disk!
        assert snap_before.read_bytes() == b"snap-before"
        assert snap_inner_early.read_bytes() == b"snap-inner-early"
        assert snap_outer_after.read_bytes() == b"snap-outer-after"
        assert not snap_inner_latest.exists()

        # Switch to MultiTagMode.PRIORITY via Options update -> entry reloads.
        hass.config_entries.async_update_entry(
            entry,
            options={
                CONF_MULTI_TAG_MODE: MultiTagMode.PRIORITY.value,
                CONF_THUMBNAIL_WAIT_SECONDS: 0,
            },
        )
        await hass.async_block_till_done()
        runtime = entry.runtime_data

        hass.states.async_set("binary_sensor.front_door_person", STATE_ON)
        hass.states.async_set("binary_sensor.front_door_vehicle", STATE_ON)
        await hass.async_block_till_done()

        _upload_and_close(
            runtime,
            day_dir / "FrontDoor-20261218201530-20261218201540.mp4",
            b"clip-priority",
        )
        await hass.async_block_till_done()
        assert (
            day_dir / "FrontDoor-20261218201530-20261218201540_person.mp4"
        ).read_bytes() == b"clip-priority"

        # Turn sensors OFF and upload a quiet clip at 20:20:00 -> untagged pass-through.
        hass.states.async_set("binary_sensor.front_door_person", STATE_OFF)
        hass.states.async_set("binary_sensor.front_door_vehicle", STATE_OFF)
        await hass.async_block_till_done()

        quiet_jpg = _upload_and_close(
            runtime,
            day_dir / "Front Door_00_20261218202005.jpg",
            b"quiet-thumb",
        )
        quiet_mp4 = _upload_and_close(
            runtime,
            day_dir / "FrontDoor-20261218202000-20261218202010.mp4",
            b"quiet-video",
        )
        await hass.async_block_till_done()

        assert quiet_mp4.read_bytes() == b"quiet-video"
        assert (
            day_dir / "FrontDoor-20261218202000-20261218202010.jpg"
        ).read_bytes() == b"quiet-thumb"
        assert not quiet_jpg.exists()

        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_e2e_reversed_upload_order_and_late_unpaired_pool(
    hass: HomeAssistant,
    tmp_path: Path,
) -> None:
    """Verify .mp4 closing before .jpg (within wait window and after timeout)."""
    dt_util.set_default_time_zone(UTC)
    t0 = datetime(2026, 12, 18, 21, 0, 0, tzinfo=UTC)

    with freeze_time(t0, tick=True):
        _register_camera_device(
            hass,
            name="Driveway",
            ident="driveway",
            binary_tags=("vehicle",),
        )
        hass.states.async_set("binary_sensor.driveway_vehicle", STATE_ON)
        await hass.async_block_till_done()

        # Case A: .mp4 closes first, .jpg closes within thumbnail_wait_seconds=2.
        entry = MockConfigEntry(
            domain=DOMAIN,
            data={CONF_ROOT_PATH: str(tmp_path)},
            options={CONF_THUMBNAIL_WAIT_SECONDS: 2},
        )
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        runtime: FtpMediaTaggerRuntimeData = entry.runtime_data

        day_dir = tmp_path / "Driveway" / "2026-12-18"
        _upload_and_close(
            runtime,
            day_dir / "Driveway-20261218210000-20261218210015.mp4",
            b"mp4-first",
        )
        await asyncio.sleep(0.05)
        _upload_and_close(
            runtime,
            day_dir / "Driveway_00_20261218210008.jpg",
            b"jpg-second",
        )
        await hass.async_block_till_done()

        assert (
            day_dir / "Driveway-20261218210000-20261218210015_vehicle.mp4"
        ).read_bytes() == b"mp4-first"
        assert (
            day_dir / "Driveway-20261218210000-20261218210015_vehicle.jpg"
        ).read_bytes() == b"jpg-second"

        # Case B: thumbnail_wait_seconds=0 -> .mp4 finalizes immediately without .jpg,
        # then late .jpg arrives and pairs via the 5-minute unpaired-video pool!
        hass.config_entries.async_update_entry(
            entry,
            options={CONF_THUMBNAIL_WAIT_SECONDS: 0},
        )
        await hass.async_block_till_done()
        runtime = entry.runtime_data

        hass.states.async_set("binary_sensor.driveway_vehicle", STATE_ON)
        await hass.async_block_till_done()

        _upload_and_close(
            runtime,
            day_dir / "Driveway-20261218210100-20261218210115.mp4",
            b"mp4-no-thumb-yet",
        )
        await hass.async_block_till_done()

        target_mp4 = day_dir / "Driveway-20261218210100-20261218210115_vehicle.mp4"
        target_jpg = day_dir / "Driveway-20261218210100-20261218210115_vehicle.jpg"
        assert target_mp4.read_bytes() == b"mp4-no-thumb-yet"
        assert not target_jpg.exists()

        _upload_and_close(
            runtime,
            day_dir / "Driveway_00_20261218210110.jpg",
            b"very-late-jpg",
        )
        await hass.async_block_till_done()
        assert target_jpg.read_bytes() == b"very-late-jpg"

        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_e2e_real_recorder_sqlite_and_live_fallback(
    hass: HomeAssistant,
    tmp_path: Path,
) -> None:
    """Verify real Home Assistant SQLite Recorder query and live cache fallback."""
    dt_util.set_default_time_zone(UTC)
    db_file = tmp_path / "ha_recorder.db"
    media_root = tmp_path / "media"
    media_root.mkdir()

    recorder_helper.async_initialize_recorder(hass)
    assert await async_setup_component(
        hass,
        RECORDER_DOMAIN,
        {
            RECORDER_DOMAIN: {
                recorder.CONF_DB_URL: f"sqlite:///{db_file}",
                recorder.CONF_COMMIT_INTERVAL: 0,
            }
        },
    )
    await hass.async_block_till_done()
    now_utc = dt_util.utcnow().replace(microsecond=0)

    _register_camera_device(
        hass,
        name="Patio",
        ident="patio",
        binary_tags=("pet",),
    )

    # Record a real state transition into HA's SQLite recorder database!
    hass.states.async_set("binary_sensor.patio_pet", STATE_ON)
    await hass.async_block_till_done()
    await async_wait_recording_done(hass)

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_ROOT_PATH: str(media_root)},
        options={CONF_THUMBNAIL_WAIT_SECONDS: 0},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    runtime: FtpMediaTaggerRuntimeData = entry.runtime_data

    # Clear live cache to prove the tag comes directly from SQLite Recorder history!
    runtime.correlator.clear_live_cache()
    hass.states.async_set("binary_sensor.patio_pet", STATE_OFF)
    await hass.async_block_till_done()
    await async_wait_recording_done(hass)
    runtime.correlator.clear_live_cache()

    ts_start = now_utc.strftime("%Y%m%d%H%M%S")
    ts_end = (now_utc + timedelta(seconds=5)).strftime("%Y%m%d%H%M%S")
    stem = f"Patio-{ts_start}-{ts_end}"

    _upload_and_close(runtime, media_root / f"{stem}.mp4", b"rec-video")
    await hass.async_block_till_done()
    assert (media_root / f"{stem}_pet.mp4").read_bytes() == b"rec-video"

    # Simulate Recorder outage -> live EVENT_STATE_CHANGED cache tags the clip.
    hass.states.async_set("binary_sensor.patio_pet", STATE_ON)
    await hass.async_block_till_done()

    ts2 = (now_utc + timedelta(seconds=1)).strftime("%Y%m%d%H%M%S")
    stem2 = f"Patio_{ts2}"
    with patch(
        "homeassistant.helpers.recorder.get_instance",
        side_effect=RuntimeError("recorder unavailable"),
    ):
        _upload_and_close(runtime, media_root / f"{stem2}.mp4", b"live-video")
        await hass.async_block_till_done()

    assert (media_root / f"{stem2}_pet.mp4").read_bytes() == b"live-video"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_e2e_camera_overrides_collisions_and_reload_idempotency(
    hass: HomeAssistant,
    tmp_path: Path,
) -> None:
    """Verify Cam01 -> Backyard override, _1 pair collision, and reload idempotency."""
    dt_util.set_default_time_zone(UTC)
    t0 = datetime(2026, 12, 18, 22, 0, 0, tzinfo=UTC)

    with freeze_time(t0, tick=True):
        backyard_device = _register_camera_device(
            hass,
            name="Backyard",
            ident="backyard",
            binary_tags=("person",),
        )
        hass.states.async_set("binary_sensor.backyard_person", STATE_ON)
        await hass.async_block_till_done()

        entry = MockConfigEntry(
            domain=DOMAIN,
            data={CONF_ROOT_PATH: str(tmp_path)},
            options={
                CONF_THUMBNAIL_WAIT_SECONDS: 0,
                CONF_CAMERA_OVERRIDES: {
                    "Cam01": {
                        CONF_OVERRIDE_DEVICE_ID: backyard_device.id,
                    }
                },
            },
        )
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        runtime: FtpMediaTaggerRuntimeData = entry.runtime_data

        cam_dir = tmp_path / "Cam01" / "2026-12-18"
        cam_dir.mkdir(parents=True)

        # Pre-seed an existing target file to trigger _1 collision across the pair.
        preexisting = cam_dir / "20261218220000_person.mp4"
        preexisting.write_bytes(b"original-existing")

        _upload_and_close(
            runtime,
            cam_dir / "20261218220002.jpg",
            b"cam01-jpg",
        )
        await hass.async_block_till_done()
        _upload_and_close(
            runtime,
            cam_dir / "20261218220000.mp4",
            b"cam01-mp4",
        )
        await hass.async_block_till_done()

        collided_mp4 = cam_dir / "20261218220000_person_1.mp4"
        collided_jpg = cam_dir / "20261218220000_person_1.jpg"
        assert preexisting.read_bytes() == b"original-existing"
        assert collided_mp4.read_bytes() == b"cam01-mp4"
        assert collided_jpg.read_bytes() == b"cam01-jpg"

        # Reload the config entry (flushing and reloading .storage/ftp_media_tagger)
        # and fire FileClosedEvent on the already-tagged files -> must NOT re-tag!
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        reloaded_runtime: FtpMediaTaggerRuntimeData = entry.runtime_data

        reloaded_runtime.watcher.event_handler.on_closed(
            FileClosedEvent(str(collided_mp4))
        )
        reloaded_runtime.watcher.event_handler.on_closed(
            FileClosedEvent(str(collided_jpg))
        )
        await hass.async_block_till_done()

        assert collided_mp4.read_bytes() == b"cam01-mp4"
        assert not (cam_dir / "20261218220000_person_1_person.mp4").exists()

        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_e2e_ui_folder_browser_yaml_sync_and_live_git_rollback(
    hass: HomeAssistant,
    tmp_path: Path,
) -> None:
    """Verify full UI folder browser -> YAML file -> live git-ha-ppens rollback E2E."""
    dt_util.set_default_time_zone(UTC)
    t0 = datetime(2026, 12, 29, 18, 0, 0, tzinfo=UTC)

    ssd_mount = tmp_path / "mounted_ssd"
    upload_root = ssd_mount / "cameras"
    upload_root.mkdir(parents=True)
    resolved_mount = await hass.async_add_executor_job(ssd_mount.resolve)
    resolved_upload = await hass.async_add_executor_job(upload_root.resolve)

    with freeze_time(t0, tick=True):
        _register_camera_device(
            hass,
            name="Front Door",
            ident="front_door",
            binary_tags=("person", "vehicle"),
        )
        hass.states.async_set("binary_sensor.front_door_person", STATE_ON)
        hass.states.async_set("binary_sensor.front_door_vehicle", STATE_ON)
        await hass.async_block_till_done()

        # 1. Configure integration end-to-end via the UI mounted-drive folder browser!
        with patch(
            "custom_components.ftp_media_tagger.config_flow.discover_media_roots_sync",
            return_value=[
                DiscoveredDirectory(
                    path=resolved_mount,
                    label=f"📀 {resolved_mount} (mounted drive — ext4)",
                    is_mount=True,
                    fs_type="ext4",
                )
            ],
        ):
            step0 = await hass.config_entries.flow.async_init(
                DOMAIN,
                context={"source": SOURCE_USER},
            )
            assert step0["step_id"] == "browse_folder"
            step1 = await hass.config_entries.flow.async_configure(
                step0["flow_id"],
                {CONF_BROWSER_ACTION: f"open:{resolved_upload}"},
            )
            created = await hass.config_entries.flow.async_configure(
                step1["flow_id"],
                {CONF_BROWSER_ACTION: f"select:{resolved_upload}"},
            )
            await hass.async_block_till_done()

        assert created["type"] is FlowResultType.CREATE_ENTRY
        entries = hass.config_entries.async_entries(DOMAIN)
        assert len(entries) == 1
        entry = entries[0]
        assert entry.data == {}
        assert entry.options == {}

        yaml_path = get_yaml_config_path(hass)
        assert yaml_path.is_file()

        runtime_all: FtpMediaTaggerRuntimeData = entry.runtime_data
        # 2. First upload tags with BOTH person and vehicle (`multi_tag_mode: all`).
        _upload_and_close(
            runtime_all,
            upload_root / "FrontDoor-20261229175955.jpg",
            b"snap-1",
        )
        await hass.async_block_till_done()
        _upload_and_close(
            runtime_all,
            upload_root / "FrontDoor-20261229175950-20261229180000.mp4",
            b"clip-1",
        )
        await hass.async_block_till_done()

        assert (
            upload_root / "FrontDoor-20261229175950-20261229180000_person_vehicle.mp4"
        ).is_file()
        assert (
            upload_root / "FrontDoor-20261229175950-20261229180000_person_vehicle.jpg"
        ).is_file()

        # 3. Simulate git-ha-ppens rolling back ftp_media_tagger.yaml to `priority`.
        yaml_text = yaml_path.read_text(encoding="utf-8").replace(
            "multi_tag_mode: all",
            "multi_tag_mode: priority",
        )
        yaml_path.write_text(yaml_text, encoding="utf-8")
        assert runtime_all.yaml_watcher.handle_external_change_sync() is True
        await hass.async_block_till_done()

        runtime_prio: FtpMediaTaggerRuntimeData = entry.runtime_data
        assert runtime_prio.options.multi_tag_mode is MultiTagMode.PRIORITY

        # 4. Second upload uses the live-reloaded `priority` mode (`_person`).
        _upload_and_close(
            runtime_prio,
            upload_root / "FrontDoor-20261229175956.jpg",
            b"snap-2",
        )
        await hass.async_block_till_done()
        _upload_and_close(
            runtime_prio,
            upload_root / "FrontDoor-20261229175952-20261229175959.mp4",
            b"clip-2",
        )
        await hass.async_block_till_done()

        assert (
            upload_root / "FrontDoor-20261229175952-20261229175959_person.mp4"
        ).is_file()
        assert (
            upload_root / "FrontDoor-20261229175952-20261229175959_person.jpg"
        ).is_file()

        assert await hass.config_entries.async_unload(entry.entry_id)
