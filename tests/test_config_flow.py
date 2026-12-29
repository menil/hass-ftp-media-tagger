"""Unit tests for FTP Media Tagger Config Flow and Options Flow."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ftp_media_tagger.config_flow import (
    CONF_CAMERA_KEY,
    CONF_MANAGE_OVERRIDES,
    FtpMediaTaggerOptionsFlow,
    _load_schema_module,
    validate_root_path_sync,
)
from custom_components.ftp_media_tagger.const import (
    CONF_CAMERA_OVERRIDES,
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


async def test_config_flow_validation_errors_success_and_duplicate_abort(
    hass: HomeAssistant,
    tmp_path: Path,
) -> None:
    """Verify user config flow errors, valid entry creation, and duplicate abort."""
    assert validate_root_path_sync("   ") == (None, "directory_not_found")

    init_res = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert init_res["type"] is FlowResultType.FORM
    assert init_res["step_id"] == "user"

    # 1. Non-existent directory.
    missing_res = await hass.config_entries.flow.async_configure(
        init_res["flow_id"],
        {CONF_ROOT_PATH: str(tmp_path / "does_not_exist")},
    )
    assert missing_res["type"] is FlowResultType.FORM
    assert missing_res["errors"] == {CONF_ROOT_PATH: "directory_not_found"}

    # 2. Regular file instead of directory.
    regular_file = tmp_path / "file.txt"
    regular_file.write_text("hi", encoding="utf-8")
    file_res = await hass.config_entries.flow.async_configure(
        missing_res["flow_id"],
        {CONF_ROOT_PATH: str(regular_file)},
    )
    assert file_res["type"] is FlowResultType.FORM
    assert file_res["errors"] == {CONF_ROOT_PATH: "not_a_directory"}

    # 3. Unwritable directory (simulated via os.access returning False).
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
    assert perm_res["type"] is FlowResultType.FORM
    assert perm_res["errors"] == {CONF_ROOT_PATH: "permission_denied"}

    # 4. Valid directory succeeds and sets normalized unique_id.
    with patch(
        "custom_components.ftp_media_tagger.async_setup_entry",
        return_value=True,
    ) as mock_setup:
        ok_res = await hass.config_entries.flow.async_configure(
            perm_res["flow_id"],
            {CONF_ROOT_PATH: str(media_dir)},
        )
        await hass.async_block_till_done()

    assert ok_res["type"] is FlowResultType.CREATE_ENTRY
    assert ok_res["title"] == "FTP Media Tagger (cameras)"
    assert ok_res["data"] == {CONF_ROOT_PATH: str(media_dir.resolve())}
    assert mock_setup.call_count == 1

    # 5. Configuring the same root_path (even via symlink) aborts as duplicate.
    symlink_dir = tmp_path / "cameras_link"
    symlink_dir.symlink_to(media_dir)
    dup_init = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    dup_res = await hass.config_entries.flow.async_configure(
        dup_init["flow_id"],
        {CONF_ROOT_PATH: str(symlink_dir)},
    )
    assert dup_res["type"] is FlowResultType.ABORT
    assert dup_res["reason"] == "already_configured"


async def test_options_flow_direct_save_and_camera_overrides_crud(
    hass: HomeAssistant,
    tmp_path: Path,
) -> None:
    """Verify Options Flow direct save and adding/editing/removing camera_overrides."""
    media_dir = tmp_path / "cameras"
    media_dir.mkdir()

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_ROOT_PATH: str(media_dir)},
        unique_id=str(media_dir.resolve()),
    )
    entry.add_to_hass(hass)

    with patch(
        "custom_components.ftp_media_tagger.async_setup_entry",
        return_value=True,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        # 1. Direct global options update without override management.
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
                CONF_MANAGE_OVERRIDES: False,
            },
        )
        assert direct_res["type"] is FlowResultType.CREATE_ENTRY
        assert entry.options[CONF_MULTI_TAG_MODE] == "priority"
        assert entry.options[CONF_INCLUDE_MOTION_TAG] is True
        assert entry.options[CONF_CORRELATION_WINDOW_BEFORE] == 7

        # 2. Enter camera_overrides menu, validate errors, add 2, remove 1, save.
        opt2 = await hass.config_entries.options.async_init(entry.entry_id)
        menu_res = await hass.config_entries.options.async_configure(
            opt2["flow_id"],
            {
                CONF_MULTI_TAG_MODE: MultiTagMode.ALL.value,
                CONF_INCLUDE_MOTION_TAG: False,
                CONF_CORRELATION_WINDOW_BEFORE: 5,
                CONF_CORRELATION_WINDOW_AFTER: 5,
                CONF_THUMBNAIL_EDGE_TOLERANCE_SECONDS: 5,
                CONF_THUMBNAIL_WAIT_SECONDS: 10,
                CONF_MANAGE_OVERRIDES: True,
            },
        )
        assert menu_res["type"] is FlowResultType.MENU
        assert menu_res["step_id"] == "camera_overrides"
        # No overrides yet -> remove_override is omitted from menu_options.
        assert "remove_override" not in menu_res["menu_options"]

        upsert_form = await hass.config_entries.options.async_configure(
            menu_res["flow_id"],
            {"next_step_id": "upsert_override"},
        )
        assert upsert_form["type"] is FlowResultType.FORM

        # Empty camera_key and invalid custom_regex report field errors.
        bad_upsert = await hass.config_entries.options.async_configure(
            upsert_form["flow_id"],
            {
                CONF_CAMERA_KEY: "   ",
                CONF_OVERRIDE_CUSTOM_REGEX: "[unclosed(",
            },
        )
        assert bad_upsert["type"] is FlowResultType.FORM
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

        # Add Cam01 and Cam02 overrides.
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
        assert after_cam1["type"] is FlowResultType.MENU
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

        # Remove TempFolder override, leaving Cam01.
        rm_form = await hass.config_entries.options.async_configure(
            after_cam2["flow_id"],
            {"next_step_id": "remove_override"},
        )
        assert rm_form["type"] is FlowResultType.FORM
        after_rm = await hass.config_entries.options.async_configure(
            rm_form["flow_id"],
            {CONF_CAMERA_KEY: "TempFolder"},
        )
        assert after_rm["type"] is FlowResultType.MENU

        # Save from menu.
        saved = await hass.config_entries.options.async_configure(
            after_rm["flow_id"],
            {"next_step_id": "save_overrides"},
        )
        assert saved["type"] is FlowResultType.CREATE_ENTRY
        assert list(entry.options[CONF_CAMERA_OVERRIDES].keys()) == ["Cam01"]
        assert (
            entry.options[CONF_CAMERA_OVERRIDES]["Cam01"][CONF_OVERRIDE_DEVICE_ID]
            == "device_backyard"
        )

    # Direct step check when remove_override called with empty draft_overrides.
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
