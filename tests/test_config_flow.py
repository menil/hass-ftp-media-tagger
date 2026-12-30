"""Unit tests for FTP Media Tagger Config Flow, folder browser, and YAML sync."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ftp_media_tagger.config_flow import (
    CONF_ADOPT_ACTION,
    CONF_BROWSER_ACTION,
    CONF_CAMERA_KEY,
    CONF_CHANGE_ROOT_PATH,
    CONF_MANAGE_OVERRIDES,
    FtpMediaTaggerOptionsFlow,
    _is_within_allowed_browser_roots_sync,
    _load_schema_module,
    validate_root_path_sync,
)
from custom_components.ftp_media_tagger.const import (
    CONF_CORRELATION_WINDOW_AFTER,
    CONF_CORRELATION_WINDOW_BEFORE,
    CONF_INCLUDE_MOTION_TAG,
    CONF_MULTI_TAG_MODE,
    CONF_OVERRIDE_CUSTOM_REGEX,
    CONF_OVERRIDE_DEVICE_ID,
    CONF_OVERRIDE_EXCLUDED_ENTITIES,
    CONF_OVERRIDE_IGNORED,
    CONF_ROOT_PATH,
    CONF_THUMBNAIL_EDGE_TOLERANCE_SECONDS,
    CONF_THUMBNAIL_WAIT_SECONDS,
    DOMAIN,
    MultiTagMode,
)
from custom_components.ftp_media_tagger.models import CameraOverride, IntegrationOptions
from custom_components.ftp_media_tagger.storage_browser import DiscoveredDirectory
from custom_components.ftp_media_tagger.yaml_config import (
    get_yaml_config_path,
    load_all_yaml_entries_sync,
    save_yaml_entry_sync,
)


async def test_interactive_folder_browser_navigation_and_stub_yaml_creation(
    hass: HomeAssistant,
    tmp_path: Path,
) -> None:
    """Verify multi-drive discovery, subfolder drill-down, .., and YAML save."""
    drive_a = tmp_path / "media_ssd"
    cameras_sub = drive_a / "cameras"
    cameras_sub.mkdir(parents=True)
    drive_b = tmp_path / "nas_share"
    drive_b.mkdir()

    fake_roots = [
        DiscoveredDirectory(
            path=drive_a.resolve(),
            label=f"📀 {drive_a.resolve()} (mounted drive — ext4)",
            is_mount=True,
            fs_type="ext4",
        ),
        DiscoveredDirectory(
            path=drive_b.resolve(),
            label=f"📁 {drive_b.resolve()} (HA media: nas)",
            is_mount=False,
        ),
    ]

    with (
        patch(
            "custom_components.ftp_media_tagger.config_flow.discover_media_roots_sync",
            return_value=fake_roots,
        ),
        patch(
            "custom_components.ftp_media_tagger.async_setup_entry",
            return_value=True,
        ) as mock_setup,
    ):
        # 1. Multiple roots start at the detected drives overview.
        step0 = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        assert step0["type"] is FlowResultType.FORM
        assert step0["step_id"] == "browse_folder"

        # 2. Open drive_a -> drill into cameras_sub -> go up (..) -> back to roots.
        step1 = await hass.config_entries.flow.async_configure(
            step0["flow_id"],
            {CONF_BROWSER_ACTION: f"open:{drive_a.resolve()}"},
        )
        assert step1["step_id"] == "browse_folder"
        assert step1["description_placeholders"] == {
            "current_path": str(drive_a.resolve())
        }

        step2 = await hass.config_entries.flow.async_configure(
            step1["flow_id"],
            {CONF_BROWSER_ACTION: f"open:{cameras_sub.resolve()}"},
        )
        assert step2["description_placeholders"] == {
            "current_path": str(cameras_sub.resolve())
        }

        # Navigate up via `..` to drive_a, then `roots` back to top-level drive list.
        step3 = await hass.config_entries.flow.async_configure(
            step2["flow_id"],
            {CONF_BROWSER_ACTION: f"open:{drive_a.resolve()}"},
        )
        step4 = await hass.config_entries.flow.async_configure(
            step3["flow_id"],
            {CONF_BROWSER_ACTION: "roots"},
        )
        assert step4["description_placeholders"] == {
            "current_path": "Detected media drives"
        }

        # Re-open drive_a -> cameras_sub; simulate unwritable error, then succeed.
        await hass.config_entries.flow.async_configure(
            step4["flow_id"],
            {CONF_BROWSER_ACTION: f"open:{drive_a.resolve()}"},
        )
        await hass.config_entries.flow.async_configure(
            step4["flow_id"],
            {CONF_BROWSER_ACTION: f"open:{cameras_sub.resolve()}"},
        )
        with patch(
            "custom_components.ftp_media_tagger.config_flow.os.access",
            return_value=False,
        ):
            perm_err = await hass.config_entries.flow.async_configure(
                step4["flow_id"],
                {CONF_BROWSER_ACTION: f"select:{cameras_sub.resolve()}"},
            )
        assert perm_err["type"] is FlowResultType.FORM
        assert perm_err["errors"] == {CONF_BROWSER_ACTION: "permission_denied"}

        created = await hass.config_entries.flow.async_configure(
            perm_err["flow_id"],
            {CONF_BROWSER_ACTION: f"select:{cameras_sub.resolve()}"},
        )
        await hass.async_block_till_done()

    assert created["type"] is FlowResultType.CREATE_ENTRY
    assert created["title"] == "FTP Media Tagger (cameras)"
    # Stub ConfigEntry has zero redundant settings in `.storage`!
    assert created["data"] == {}
    assert mock_setup.call_count == 1

    yaml_entries, _ = load_all_yaml_entries_sync(get_yaml_config_path(hass))
    assert len(yaml_entries) == 1
    assert yaml_entries[0].root_path == cameras_sub.resolve()


async def test_manual_path_errors_fallback_and_duplicate_abort(
    hass: HomeAssistant,
    tmp_path: Path,
) -> None:
    """Verify 0-roots manual fallback, validation errors, and duplicate abort."""
    assert validate_root_path_sync("   ") == (None, "directory_not_found")

    single_root = tmp_path / "media"
    single_root.mkdir()

    # Single discovered root starts inside it; choosing `manual` opens TextSelector.
    with patch(
        "custom_components.ftp_media_tagger.config_flow.discover_media_roots_sync",
        return_value=[
            DiscoveredDirectory(path=single_root.resolve(), label="📁 /media")
        ],
    ):
        init_res = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        assert init_res["step_id"] == "browse_folder"
        manual_form = await hass.config_entries.flow.async_configure(
            init_res["flow_id"],
            {CONF_BROWSER_ACTION: "manual"},
        )
        assert manual_form["step_id"] == "manual_path"

    # 1. Non-existent directory.
    missing_res = await hass.config_entries.flow.async_configure(
        manual_form["flow_id"],
        {CONF_ROOT_PATH: str(tmp_path / "does_not_exist")},
    )
    assert missing_res["errors"] == {CONF_ROOT_PATH: "directory_not_found"}

    # 2. Regular file instead of directory.
    regular_file = tmp_path / "file.txt"
    regular_file.write_text("hi", encoding="utf-8")
    file_res = await hass.config_entries.flow.async_configure(
        missing_res["flow_id"],
        {CONF_ROOT_PATH: str(regular_file)},
    )
    assert file_res["errors"] == {CONF_ROOT_PATH: "not_a_directory"}

    # 3. Unwritable directory.
    media_dir = tmp_path / "cameras"
    media_dir.mkdir()
    with patch(
        "custom_components.ftp_media_tagger.config_flow.os.access",
        return_value=False,
    ):
        perm_res = await hass.config_entries.flow.async_configure(
            file_res["flow_id"],
            {CONF_ROOT_PATH: str(media_dir)},
        )
    assert perm_res["errors"] == {CONF_ROOT_PATH: "permission_denied"}

    # 4. Valid directory succeeds.
    with patch(
        "custom_components.ftp_media_tagger.async_setup_entry",
        return_value=True,
    ):
        ok_res = await hass.config_entries.flow.async_configure(
            perm_res["flow_id"],
            {CONF_ROOT_PATH: str(media_dir)},
        )
        await hass.async_block_till_done()

    assert ok_res["type"] is FlowResultType.CREATE_ENTRY
    assert ok_res["data"] == {}

    # 5. Zero discovered roots opens `manual_path`; duplicate symlink aborts.
    symlink_dir = tmp_path / "cameras_link"
    symlink_dir.symlink_to(media_dir)
    with patch(
        "custom_components.ftp_media_tagger.config_flow.discover_media_roots_sync",
        return_value=[],
    ):
        zero_roots = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        assert zero_roots["step_id"] == "manual_path"
        dup_res = await hass.config_entries.flow.async_configure(
            zero_roots["flow_id"],
            {CONF_ROOT_PATH: str(symlink_dir)},
        )
    assert dup_res["type"] is FlowResultType.ABORT
    assert dup_res["reason"] == "already_configured"


async def test_adopt_existing_git_restored_yaml_in_one_click(
    hass: HomeAssistant,
    tmp_path: Path,
) -> None:
    """Verify fresh HA restore detects unclaimed ftp_media_tagger.yaml and adopts it."""
    restored_dir = tmp_path / "restored_ftp"
    restored_dir.mkdir()
    alt_dir = tmp_path / "alt_ftp"
    alt_dir.mkdir()

    yaml_path = get_yaml_config_path(hass)
    preexisting = IntegrationOptions(
        root_path=restored_dir,
        multi_tag_mode=MultiTagMode.PRIORITY,
        include_motion_tag=True,
        camera_overrides={
            "CamDoor": CameraOverride(device_id="dev_door"),
        },
    )
    save_yaml_entry_sync(yaml_path, preexisting)

    # First verify choosing `browse` skips adoption and enters manual/browser flow.
    with patch(
        "custom_components.ftp_media_tagger.config_flow.discover_media_roots_sync",
        return_value=[],
    ):
        adopt_step = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        assert adopt_step["step_id"] == "adopt_yaml"
        browse_instead = await hass.config_entries.flow.async_configure(
            adopt_step["flow_id"],
            {CONF_ADOPT_ACTION: "browse"},
        )
        assert browse_instead["step_id"] == "manual_path"
        hass.config_entries.flow.async_abort(browse_instead["flow_id"])

    # Now verify one-click `adopt` preserves all YAML overrides and settings!
    with patch(
        "custom_components.ftp_media_tagger.async_setup_entry",
        return_value=True,
    ):
        adopt_step2 = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        assert adopt_step2["step_id"] == "adopt_yaml"
        adopted_res = await hass.config_entries.flow.async_configure(
            adopt_step2["flow_id"],
            {CONF_ADOPT_ACTION: "adopt"},
        )
        await hass.async_block_till_done()

    assert adopted_res["type"] is FlowResultType.CREATE_ENTRY
    assert adopted_res["data"] == {}
    loaded, _ = load_all_yaml_entries_sync(yaml_path)
    assert len(loaded) == 1
    assert loaded[0].multi_tag_mode is MultiTagMode.PRIORITY
    assert loaded[0].include_motion_tag is True
    assert loaded[0].camera_overrides["CamDoor"].device_id == "dev_door"


async def test_options_flow_yaml_persistence_root_change_and_overrides_crud(
    hass: HomeAssistant,
    tmp_path: Path,
) -> None:
    """Verify Options Flow writes to YAML, changes root_path, and edits overrides."""
    media_dir = tmp_path / "cameras"
    media_dir.mkdir()
    relocated_dir = tmp_path / "cameras_ssd_new"
    relocated_dir.mkdir()
    other_claimed_dir = tmp_path / "other_claimed"
    other_claimed_dir.mkdir()

    yaml_path = get_yaml_config_path(hass)
    save_yaml_entry_sync(yaml_path, IntegrationOptions(root_path=media_dir.resolve()))

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={},
        options={},
        unique_id=str(media_dir.resolve()),
    )
    entry.add_to_hass(hass)

    other_entry = MockConfigEntry(
        domain=DOMAIN,
        data={},
        options={},
        unique_id=str(other_claimed_dir.resolve()),
    )
    other_entry.add_to_hass(hass)
    save_yaml_entry_sync(
        yaml_path,
        IntegrationOptions(root_path=other_claimed_dir.resolve()),
        other_active_unique_ids={str(media_dir.resolve())},
    )

    with patch(
        "custom_components.ftp_media_tagger.async_setup_entry",
        return_value=True,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        # 1. Direct global options update saves to YAML and keeps entry.options == {}.
        opt_init = await hass.config_entries.options.async_init(entry.entry_id)
        assert opt_init["type"] is FlowResultType.FORM
        assert opt_init["step_id"] == "init"

        direct_res = await hass.config_entries.options.async_configure(
            opt_init["flow_id"],
            {
                CONF_MULTI_TAG_MODE: MultiTagMode.PRIORITY.value,
                CONF_INCLUDE_MOTION_TAG: True,
                CONF_CORRELATION_WINDOW_BEFORE: 7,
                CONF_CORRELATION_WINDOW_AFTER: 9,
                CONF_THUMBNAIL_EDGE_TOLERANCE_SECONDS: 4,
                CONF_THUMBNAIL_WAIT_SECONDS: 12,
                CONF_CHANGE_ROOT_PATH: False,
                CONF_MANAGE_OVERRIDES: False,
            },
        )
        await hass.async_block_till_done()
        assert direct_res["type"] is FlowResultType.CREATE_ENTRY
        assert entry.data == {}
        assert entry.options == {}

        entries_after_direct, _ = load_all_yaml_entries_sync(yaml_path)
        by_root = {item.root_path: item for item in entries_after_direct}
        saved_opt = by_root[media_dir.resolve()]
        assert saved_opt.multi_tag_mode is MultiTagMode.PRIORITY
        assert saved_opt.include_motion_tag is True
        assert saved_opt.correlation_window_before == 7

        # 2. Change root_path via Options Flow folder browser + manage camera_overrides!
        resolved_tmp = await hass.async_add_executor_job(tmp_path.resolve)
        with patch(
            "custom_components.ftp_media_tagger.config_flow.discover_media_roots_sync",
            return_value=[
                DiscoveredDirectory(
                    path=resolved_tmp,
                    label=f"📁 {resolved_tmp}",
                )
            ],
        ):
            opt2 = await hass.config_entries.options.async_init(entry.entry_id)
            browse_opt = await hass.config_entries.options.async_configure(
                opt2["flow_id"],
                {
                    CONF_MULTI_TAG_MODE: MultiTagMode.ALL.value,
                    CONF_INCLUDE_MOTION_TAG: False,
                    CONF_CORRELATION_WINDOW_BEFORE: 5,
                    CONF_CORRELATION_WINDOW_AFTER: 5,
                    CONF_THUMBNAIL_EDGE_TOLERANCE_SECONDS: 5,
                    CONF_THUMBNAIL_WAIT_SECONDS: 10,
                    CONF_CHANGE_ROOT_PATH: True,
                    CONF_MANAGE_OVERRIDES: True,
                },
            )
            assert browse_opt["step_id"] == "browse_folder"

            # Go up `..` to tmp_path, open other_claimed_dir, and verify conflict.
            await hass.config_entries.options.async_configure(
                browse_opt["flow_id"],
                {CONF_BROWSER_ACTION: f"open:{resolved_tmp}"},
            )
            await hass.config_entries.options.async_configure(
                browse_opt["flow_id"],
                {CONF_BROWSER_ACTION: f"open:{other_claimed_dir.resolve()}"},
            )
            conflict_res = await hass.config_entries.options.async_configure(
                browse_opt["flow_id"],
                {CONF_BROWSER_ACTION: f"select:{other_claimed_dir.resolve()}"},
            )
            assert conflict_res["errors"] == {CONF_BROWSER_ACTION: "already_configured"}

            # Switch to manual_path in Options Flow, test bad path, then relocated_dir.
            manual_opt = await hass.config_entries.options.async_configure(
                conflict_res["flow_id"],
                {CONF_BROWSER_ACTION: "manual"},
            )
            assert manual_opt["step_id"] == "manual_path"
            bad_manual_opt = await hass.config_entries.options.async_configure(
                manual_opt["flow_id"],
                {CONF_ROOT_PATH: str(tmp_path / "missing_opt_dir")},
            )
            assert bad_manual_opt["errors"] == {CONF_ROOT_PATH: "directory_not_found"}
            menu_res = await hass.config_entries.options.async_configure(
                bad_manual_opt["flow_id"],
                {CONF_ROOT_PATH: str(relocated_dir)},
            )

        assert menu_res["type"] is FlowResultType.MENU
        assert menu_res["step_id"] == "camera_overrides"
        assert "remove_override" not in menu_res["menu_options"]

        upsert_form = await hass.config_entries.options.async_configure(
            menu_res["flow_id"],
            {"next_step_id": "upsert_override"},
        )
        bad_upsert = await hass.config_entries.options.async_configure(
            upsert_form["flow_id"],
            {
                CONF_CAMERA_KEY: "   ",
                CONF_OVERRIDE_CUSTOM_REGEX: "[unclosed(",
            },
        )
        assert bad_upsert["errors"] == {
            CONF_CAMERA_KEY: "camera_key_required",
            CONF_OVERRIDE_CUSTOM_REGEX: "invalid_regex",
        }

        too_long_upsert = await hass.config_entries.options.async_configure(
            bad_upsert["flow_id"],
            {
                CONF_CAMERA_KEY: "Cam01",
                CONF_OVERRIDE_CUSTOM_REGEX: "a" * 600,
            },
        )
        assert too_long_upsert["errors"] == {
            CONF_OVERRIDE_CUSTOM_REGEX: "invalid_regex",
        }

        after_cam1 = await hass.config_entries.options.async_configure(
            too_long_upsert["flow_id"],
            {
                CONF_CAMERA_KEY: "Cam01",
                CONF_OVERRIDE_DEVICE_ID: "device_backyard",
                CONF_OVERRIDE_IGNORED: False,
                CONF_OVERRIDE_EXCLUDED_ENTITIES: ["binary_sensor.backyard_motion"],
                CONF_OVERRIDE_CUSTOM_REGEX: r"(?P<start>\d{14})",
            },
        )
        assert "remove_override" in after_cam1["menu_options"]

        upsert2 = await hass.config_entries.options.async_configure(
            after_cam1["flow_id"],
            {"next_step_id": "upsert_override"},
        )
        after_cam2 = await hass.config_entries.options.async_configure(
            upsert2["flow_id"],
            {
                CONF_CAMERA_KEY: "TempFolder",
                CONF_OVERRIDE_IGNORED: True,
                CONF_OVERRIDE_EXCLUDED_ENTITIES: [],
                CONF_OVERRIDE_CUSTOM_REGEX: "",
            },
        )

        rm_form = await hass.config_entries.options.async_configure(
            after_cam2["flow_id"],
            {"next_step_id": "remove_override"},
        )
        after_rm = await hass.config_entries.options.async_configure(
            rm_form["flow_id"],
            {CONF_CAMERA_KEY: "TempFolder"},
        )

        saved = await hass.config_entries.options.async_configure(
            after_rm["flow_id"],
            {"next_step_id": "save_overrides"},
        )
        await hass.async_block_till_done()
        assert saved["type"] is FlowResultType.CREATE_ENTRY
        assert entry.unique_id == str(relocated_dir.resolve())
        assert entry.data == {}
        assert entry.options == {}

        final_yaml, _ = load_all_yaml_entries_sync(yaml_path)
        by_final_root = {item.root_path: item for item in final_yaml}
        relocated_opt = by_final_root[relocated_dir.resolve()]
        assert list(relocated_opt.camera_overrides.keys()) == ["Cam01"]
        assert relocated_opt.camera_overrides["Cam01"].device_id == "device_backyard"

    flow_handler = FtpMediaTaggerOptionsFlow()
    flow_handler.hass = hass
    flow_handler._initialized = True
    empty_rm = await flow_handler.async_step_remove_override()
    assert empty_rm["type"] is FlowResultType.MENU


def test_load_schema_module_probatio_and_voluptuous_fallback() -> None:
    """Verify _load_schema_module prefers probatio and falls back to voluptuous."""
    fake_probatio = SimpleNamespace(Schema=object)
    fake_voluptuous = SimpleNamespace(Schema=object)

    with patch(
        "custom_components.ftp_media_tagger.config_flow.importlib.import_module",
        return_value=fake_probatio,
    ):
        assert _load_schema_module() is fake_probatio

    def _missing_probatio(name: str) -> object:
        if name == "probatio":
            raise ImportError(name)
        return fake_voluptuous

    with patch(
        "custom_components.ftp_media_tagger.config_flow.importlib.import_module",
        side_effect=_missing_probatio,
    ):
        assert _load_schema_module() is fake_voluptuous


def test_protected_system_paths_and_browser_root_boundaries(
    tmp_path: Path,
) -> None:
    """Verify protected OS/HA paths and out-of-root browser targets are rejected."""
    ha_cfg = tmp_path / "ha_config"
    (ha_cfg / ".storage").mkdir(parents=True)
    (ha_cfg / "custom_components").mkdir()
    ha_media = ha_cfg / "media"
    ha_media.mkdir()

    assert validate_root_path_sync("/") == (None, "protected_system_path")
    assert validate_root_path_sync("/etc") == (None, "protected_system_path")
    assert validate_root_path_sync(str(ha_cfg), config_dir=ha_cfg) == (
        None,
        "protected_system_path",
    )
    assert validate_root_path_sync(
        str(ha_cfg / ".storage"),
        config_dir=ha_cfg,
    ) == (None, "protected_system_path")
    assert validate_root_path_sync(
        str(ha_cfg / "custom_components"),
        config_dir=ha_cfg,
    ) == (None, "protected_system_path")

    # Dedicated `<config_dir>/media` subdirectory remains allowed.
    ok_path, ok_err = validate_root_path_sync(str(ha_media), config_dir=ha_cfg)
    assert ok_err is None and ok_path == str(ha_media.resolve())

    # Browser root boundary checks allow children of discovered roots and block escapes.
    allowed_root = DiscoveredDirectory(path=ha_media.resolve(), label="📁 media")
    sub = ha_media / "cameras"
    sub.mkdir()
    assert _is_within_allowed_browser_roots_sync(sub, [allowed_root]) is True
    assert _is_within_allowed_browser_roots_sync(Path("/etc"), [allowed_root]) is False


async def test_options_flow_logs_warning_on_corrupt_yaml(
    hass: HomeAssistant,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify Options Flow logs a warning when ftp_media_tagger.yaml is corrupted."""
    media_dir = tmp_path / "cameras"
    media_dir.mkdir()
    resolved_media = await hass.async_add_executor_job(media_dir.resolve)

    yaml_path = get_yaml_config_path(hass)
    await hass.async_add_executor_job(
        yaml_path.write_text,
        "root_path: [\ncorrupt",
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_ROOT_PATH: str(resolved_media)},
        unique_id=str(resolved_media),
    )
    entry.add_to_hass(hass)

    caplog.clear()
    opt_form = await hass.config_entries.options.async_init(entry.entry_id)
    assert opt_form["step_id"] == "init"
    assert "Failed to load" in caplog.text
