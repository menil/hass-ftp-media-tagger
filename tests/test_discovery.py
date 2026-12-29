"""Unit tests for two-hop Home Assistant Device and entity auto-discovery."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ftp_media_tagger.discovery import (
    DiscoveryManager,
    _clean_tag_slug,
    _iter_registered_devices,
)
from custom_components.ftp_media_tagger.models import (
    CameraOverride,
    IntegrationOptions,
    MediaKind,
    ParsedMedia,
    TimestampSource,
)


def _make_parsed(
    path: Path,
    *,
    prefix: str | None,
    folders: tuple[str, ...] = (),
) -> ParsedMedia:
    now = datetime(2026, 12, 18, 20, 15, 0, tzinfo=UTC)
    return ParsedMedia(
        path=path,
        kind=MediaKind.VIDEO,
        original_stem=path.stem,
        camera_prefix=prefix,
        folder_segments=folders,
        start_time=now,
        end_time=now,
        timestamp_source=TimestampSource.SINGLE,
    )


def _seed_camera_device(
    hass: HomeAssistant,
    *,
    name: str = "Front Door",
    name_by_user: str | None = None,
    camera_object_id: str = "front_door",
    ident: str = "cam_front",
) -> tuple[MockConfigEntry, dr.DeviceEntry, er.EntityRegistry]:
    config_entry = MockConfigEntry(domain="reolink", title=name)
    config_entry.add_to_hass(hass)

    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)

    device = dev_reg.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={("reolink", ident)},
        name=name,
    )
    if name_by_user is not None:
        device = (
            dev_reg.async_update_device(device.id, name_by_user=name_by_user) or device
        )

    ent_reg.async_get_or_create(
        "camera",
        "reolink",
        f"{ident}_cam",
        suggested_object_id=camera_object_id,
        config_entry=config_entry,
        device_id=device.id,
    )
    return config_entry, device, ent_reg


async def test_two_hop_discovery_normalized_matching_and_tags(
    hass: HomeAssistant,
    tmp_path: Path,
) -> None:
    """Verify normalized prefix/folder matching and tag derivation rules."""
    config_entry, device, ent_reg = _seed_camera_device(hass)

    # Smart detection binary_sensors (translation_key and entity_id suffix).
    ent_reg.async_get_or_create(
        "binary_sensor",
        "reolink",
        "front_person",
        suggested_object_id="front_door_person",
        translation_key="person",
        original_device_class="motion",
        config_entry=config_entry,
        device_id=device.id,
    )
    ent_reg.async_get_or_create(
        "binary_sensor",
        "reolink",
        "front_vehicle",
        suggested_object_id="front_door_vehicle_detection",
        config_entry=config_entry,
        device_id=device.id,
    )
    # Event entity (e.g. visitor/doorbell).
    ent_reg.async_get_or_create(
        "event",
        "reolink",
        "front_visitor",
        suggested_object_id="front_door_visitor",
        translation_key="smart_motion_visitor",
        config_entry=config_entry,
        device_id=device.id,
    )
    # Generic motion, connectivity, problem, diagnostic, and disabled entities.
    ent_reg.async_get_or_create(
        "binary_sensor",
        "reolink",
        "front_motion",
        suggested_object_id="front_door_motion",
        translation_key="motion",
        original_device_class="motion",
        config_entry=config_entry,
        device_id=device.id,
    )
    ent_reg.async_get_or_create(
        "binary_sensor",
        "reolink",
        "front_conn",
        suggested_object_id="front_door_wan_link",
        original_device_class="connectivity",
        config_entry=config_entry,
        device_id=device.id,
    )
    ent_reg.async_get_or_create(
        "binary_sensor",
        "reolink",
        "front_problem",
        suggested_object_id="front_door_problem",
        translation_key="problem",
        config_entry=config_entry,
        device_id=device.id,
    )
    ent_reg.async_get_or_create(
        "binary_sensor",
        "reolink",
        "front_diag",
        suggested_object_id="front_door_ir_lights",
        entity_category=EntityCategory.DIAGNOSTIC,
        config_entry=config_entry,
        device_id=device.id,
    )
    ent_reg.async_get_or_create(
        "binary_sensor",
        "reolink",
        "front_disabled",
        suggested_object_id="front_door_pet",
        translation_key="pet",
        disabled_by=er.RegistryEntryDisabler.USER,
        config_entry=config_entry,
        device_id=device.id,
    )
    # Non-detection sensor domain should be ignored.
    ent_reg.async_get_or_create(
        "sensor",
        "reolink",
        "front_fps",
        suggested_object_id="front_door_fps",
        config_entry=config_entry,
        device_id=device.id,
    )

    options = IntegrationOptions(root_path=tmp_path, include_motion_tag=False)
    manager = DiscoveryManager(hass, options)
    manager.async_start()
    # Calling async_start twice is idempotent.
    manager.async_start()

    # Match across "FrontDoor", "Front Door", "front_door" and folder fallback.
    for prefix, folders in (
        ("FrontDoor", ()),
        ("Front Door", ()),
        ("front_door", ()),
        (None, ("Front_Door",)),
        ("UnrecognizedPrefix", ("Cameras", "Front Door")),
    ):
        target = manager.resolve_media(
            _make_parsed(tmp_path / "clip.mp4", prefix=prefix, folders=folders)
        )
        assert target.device_id == device.id
        assert target.ignored is False
        assert [(e.entity_id, e.domain, e.tag) for e in target.entities] == [
            ("binary_sensor.front_door_person", "binary_sensor", "person"),
            (
                "binary_sensor.front_door_vehicle_detection",
                "binary_sensor",
                "vehicle",
            ),
            ("event.front_door_visitor", "event", "visitor"),
        ]

    # Opt-in include_motion_tag=True includes motion binary_sensor.
    motion_manager = DiscoveryManager(
        hass, IntegrationOptions(root_path=tmp_path, include_motion_tag=True)
    )
    motion_target = motion_manager.resolve_media(
        _make_parsed(tmp_path / "clip.mp4", prefix="FrontDoor")
    )
    assert "motion" in {e.tag for e in motion_target.entities}

    manager.async_stop()


async def test_camera_entity_slug_and_user_name_matching(
    hass: HomeAssistant,
    tmp_path: Path,
) -> None:
    """Verify matching via camera.* entity object_id and device.name_by_user."""
    config_entry, device, ent_reg = _seed_camera_device(
        hass,
        name="IPC-9921",
        name_by_user="Backyard Patio",
        camera_object_id="patio_stream",
        ident="cam_patio",
    )
    ent_reg.async_get_or_create(
        "binary_sensor",
        "reolink",
        "patio_animal",
        suggested_object_id="custom_animal_detector",
        config_entry=config_entry,
        device_id=device.id,
    )

    manager = DiscoveryManager(hass, IntegrationOptions(root_path=tmp_path))

    # Match via name_by_user and via camera.patio_stream ("patiostream").
    target_user = manager.resolve_media(
        _make_parsed(tmp_path / "a.mp4", prefix="BackyardPatio")
    )
    target_cam = manager.resolve_media(
        _make_parsed(tmp_path / "b.mp4", prefix="patio_stream")
    )
    assert target_user.device_id == device.id
    assert target_cam.device_id == device.id
    assert target_user.entities[0].tag == "custom_animal"


async def test_camera_overrides_and_custom_regex_lookup(
    hass: HomeAssistant,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify manual device mapping, ignore flag, exclusions, and custom_regex."""
    config_entry, device, ent_reg = _seed_camera_device(
        hass,
        name="Backyard",
        camera_object_id="backyard",
        ident="cam_back",
    )
    ent_reg.async_get_or_create(
        "binary_sensor",
        "reolink",
        "back_person",
        suggested_object_id="backyard_person",
        translation_key="person",
        config_entry=config_entry,
        device_id=device.id,
    )
    ent_reg.async_get_or_create(
        "binary_sensor",
        "reolink",
        "back_pet",
        suggested_object_id="backyard_pet",
        translation_key="pet",
        config_entry=config_entry,
        device_id=device.id,
    )

    options = IntegrationOptions(
        root_path=tmp_path,
        camera_overrides={
            "Cam01": CameraOverride(
                device_id=device.id,
                excluded_entities=frozenset({"binary_sensor.backyard_pet"}),
                custom_regex=r"^(?P<camera>Cam01)_(?P<start>\d{14})$",
            ),
            "Backyard": CameraOverride(
                excluded_entities=frozenset({"binary_sensor.backyard_pet"}),
                custom_regex=r"_TS(?P<start>\d{14})$",
            ),
            "IgnoredCam": CameraOverride(ignored=True),
            "MissingDevCam": CameraOverride(device_id="nonexistent_device_id"),
        },
    )
    manager = DiscoveryManager(hass, options)

    # Manual device_id mapping + excluded_entities.
    mapped = manager.resolve_media(
        _make_parsed(tmp_path / "Cam01_clip.mp4", prefix="Cam01")
    )
    assert mapped.device_id == device.id
    assert [e.tag for e in mapped.entities] == ["person"]
    assert mapped.custom_regex == r"^(?P<camera>Cam01)_(?P<start>\d{14})$"

    # Auto-matched device with partial override (excluded_entities + custom_regex).
    auto_with_override = manager.resolve_media(
        _make_parsed(tmp_path / "Backyard_clip.mp4", prefix="Backyard")
    )
    assert auto_with_override.device_id == device.id
    assert [e.tag for e in auto_with_override.entities] == ["person"]

    # Ignored camera.
    ignored = manager.resolve_media(
        _make_parsed(tmp_path / "IgnoredCam.mp4", prefix="IgnoredCam")
    )
    assert ignored.ignored is True
    assert ignored.device_id is None
    assert ignored.entities == ()

    # Missing override device_id logs warning once and returns device_id=None.
    caplog.clear()
    missing = manager.resolve_media(
        _make_parsed(tmp_path / "MissingDevCam.mp4", prefix="MissingDevCam")
    )
    assert missing.device_id is None
    assert "nonexistent_device_id" in caplog.text

    # resolve_custom_regex checks stem prefix and folder segments.
    assert (
        manager.resolve_custom_regex(tmp_path / "Cam01_20261218201500.mp4")
        == r"^(?P<camera>Cam01)_(?P<start>\d{14})$"
    )
    assert (
        manager.resolve_custom_regex(
            tmp_path / "Backyard" / "2026-12-18" / "00_TS20261218201500.mp4"
        )
        == r"_TS(?P<start>\d{14})$"
    )
    assert manager.resolve_custom_regex(tmp_path / "Other" / "clip.mp4") is None

    no_override_mgr = DiscoveryManager(hass, IntegrationOptions(root_path=tmp_path))
    assert no_override_mgr.resolve_custom_regex(tmp_path / "Cam01.mp4") is None


async def test_cache_invalidation_and_rate_limited_warnings(
    hass: HomeAssistant,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify unmatched warning logs once and registry updates invalidate cache."""
    manager = DiscoveryManager(hass, IntegrationOptions(root_path=tmp_path))
    manager.async_start()

    parsed = _make_parsed(
        tmp_path / "Driveway" / "2026-12-18" / "20261218201500.mp4",
        prefix=None,
        folders=("Driveway",),
    )

    caplog.clear()
    first = manager.resolve_media(parsed)
    second = manager.resolve_media(parsed)
    assert first.device_id is None
    assert second is first
    warning_records = [
        rec for rec in caplog.records if "Unable to resolve camera" in rec.message
    ]
    assert len(warning_records) == 1

    # Now create the Driveway device + entity in HA; cache invalidates automatically!
    config_entry, device, ent_reg = _seed_camera_device(
        hass,
        name="Driveway",
        camera_object_id="driveway",
        ident="cam_driveway",
    )
    ent_reg.async_get_or_create(
        "binary_sensor",
        "reolink",
        "driveway_package",
        suggested_object_id="driveway_camera_package",
        original_device_class="occupancy",
        config_entry=config_entry,
        device_id=device.id,
    )
    await hass.async_block_till_done()

    third = manager.resolve_media(parsed)
    assert third.device_id == device.id
    assert [e.tag for e in third.entities] == ["package"]

    # Entity update (e.g. adding person sensor) also invalidates cache automatically.
    ent_reg.async_get_or_create(
        "binary_sensor",
        "reolink",
        "driveway_person",
        suggested_object_id="driveway_person",
        translation_key="person",
        config_entry=config_entry,
        device_id=device.id,
    )
    await hass.async_block_till_done()

    fourth = manager.resolve_media(parsed)
    assert {e.tag for e in fourth.entities} == {"package", "person"}

    assert _clean_tag_slug("...") == ""
    manager.async_stop()


async def test_empty_prefix_folder_cache_isolation_and_regex_boundaries(
    hass: HomeAssistant,
    tmp_path: Path,
) -> None:
    """Verify fallback stem cache isolation and token-bounded longest regex match."""
    options = IntegrationOptions(
        root_path=tmp_path,
        camera_overrides={
            "cam": CameraOverride(custom_regex=r"short_(?P<start>\d{14})"),
            "cam_north": CameraOverride(custom_regex=r"long_(?P<start>\d{14})"),
        },
    )
    manager = DiscoveryManager(hass, options)

    # 1. "cam" must NOT match mid-word "camera_front_..." (token boundary required).
    assert (
        manager.resolve_custom_regex(tmp_path / "camera_front_20261218201500.mp4")
        is None
    )
    # 2. When both "cam" and "cam_north" match token prefixes, longest wins.
    assert (
        manager.resolve_custom_regex(tmp_path / "cam_north_20261218201500.mp4")
        == r"long_(?P<start>\d{14})"
    )
    assert (
        manager.resolve_custom_regex(tmp_path / "cam_20261218201500.mp4")
        == r"short_(?P<start>\d{14})"
    )

    # 3. Files with empty prefix and empty folder segments do not collide in cache.
    first_unmatched = manager.resolve_media(
        _make_parsed(tmp_path / "20261218201500.mp4", prefix=None, folders=())
    )
    second_unmatched = manager.resolve_media(
        _make_parsed(tmp_path / "20261218201600.mp4", prefix=None, folders=())
    )
    assert first_unmatched.camera_key == "20261218201500"
    assert second_unmatched.camera_key == "20261218201600"


async def test_iter_registered_devices_mapping_and_collection_compat(
    hass: HomeAssistant,
) -> None:
    """Verify _iter_registered_devices supports both legacy Mapping and Collection."""
    _, device, _ = _seed_camera_device(hass)
    assert list(_iter_registered_devices({device.id: device})) == [device]
    assert list(_iter_registered_devices([device])) == [device]
