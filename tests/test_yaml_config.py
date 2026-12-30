"""Unit tests for ftp_media_tagger.yaml persistence and live reload watcher."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from watchdog.events import (
    DirModifiedEvent,
    FileClosedEvent,
    FileCreatedEvent,
    FileModifiedEvent,
    FileMovedEvent,
)

from custom_components.ftp_media_tagger.const import MultiTagMode
from custom_components.ftp_media_tagger.models import CameraOverride, IntegrationOptions
from custom_components.ftp_media_tagger.yaml_config import (
    YamlConfigWatcher,
    _YamlConfigEventHandler,
    find_unclaimed_yaml_entries_sync,
    get_last_self_written_digest,
    get_yaml_config_path,
    load_all_yaml_entries_sync,
    resolve_yaml_entry_sync,
    save_yaml_entry_sync,
)


def test_flat_and_multi_entry_yaml_roundtrip_and_unclaimed_lookup(
    tmp_path: Path,
) -> None:
    """Verify flat single-entry YAML, multi-entry list upsert, and unclaimed lookup."""
    config_path = tmp_path / "ftp_media_tagger.yaml"
    assert load_all_yaml_entries_sync(config_path) == ([], None)

    media_a = tmp_path / "cameras_a"
    media_a.mkdir()
    media_b = tmp_path / "cameras_b"
    media_b.mkdir()
    media_c = tmp_path / "cameras_c"
    media_c.mkdir()

    opt_a = IntegrationOptions(
        root_path=media_a,
        multi_tag_mode=MultiTagMode.PRIORITY,
        include_motion_tag=True,
        correlation_window_before=8,
        correlation_window_after=6,
        thumbnail_edge_tolerance_seconds=3,
        thumbnail_wait_seconds=12,
        camera_overrides={
            "Cam01": CameraOverride(
                device_id="dev_1",
                excluded_entities=frozenset({"binary_sensor.cam01_motion"}),
                custom_regex=r"(?P<start>\d{14})",
            )
        },
    )
    digest_a = save_yaml_entry_sync(config_path, opt_a)
    assert get_last_self_written_digest(config_path) == digest_a

    raw_text = config_path.read_text(encoding="utf-8")
    assert "git-ha-ppens" in raw_text
    assert raw_text.index("root_path:") < raw_text.index("multi_tag_mode:")

    loaded, read_digest = load_all_yaml_entries_sync(config_path)
    assert read_digest == digest_a
    assert loaded == [opt_a]

    # Single-instance fallback resolves even if unique_id changed (e.g. git rollback).
    resolved_single, _ = resolve_yaml_entry_sync(
        config_path,
        "/old/path",
        total_configured_entries=1,
    )
    assert resolved_single == opt_a

    # Adding a second distinct root switches YAML layout to `entries:` list.
    opt_b = IntegrationOptions(root_path=media_b)
    save_yaml_entry_sync(config_path, opt_b)
    loaded_two, _ = load_all_yaml_entries_sync(config_path)
    assert len(loaded_two) == 2
    assert "entries:" in config_path.read_text(encoding="utf-8")

    # Updating media_a -> media_c via previous_unique_id replaces in place.
    opt_c = IntegrationOptions(
        root_path=media_c,
        multi_tag_mode=MultiTagMode.PRIORITY,
    )
    save_yaml_entry_sync(
        config_path,
        opt_c,
        previous_unique_id=str(media_a),
    )
    matched_c, _ = resolve_yaml_entry_sync(
        config_path,
        str(media_c.resolve()),
        total_configured_entries=2,
    )
    assert matched_c == opt_c
    unmatched, _ = resolve_yaml_entry_sync(
        config_path,
        "/nonexistent",
        total_configured_entries=2,
    )
    assert unmatched is None

    # Unclaimed lookup filters out already-claimed unique_ids.
    unclaimed = find_unclaimed_yaml_entries_sync(
        config_path,
        claimed_unique_ids={str(media_b.resolve())},
    )
    assert unclaimed == [opt_c]


def test_yaml_validation_error_branches(tmp_path: Path) -> None:
    """Verify clear ValueErrors on empty, scalar, or malformed YAML structures."""
    config_path = tmp_path / "ftp_media_tagger.yaml"

    # Empty / comment-only YAML returns empty list.
    config_path.write_text("# empty comment\n", encoding="utf-8")
    entries, digest = load_all_yaml_entries_sync(config_path)
    assert entries == [] and digest is not None
    assert resolve_yaml_entry_sync(config_path, None) == (None, digest)

    # Scalar root.
    config_path.write_text("just_a_string\n", encoding="utf-8")
    with pytest.raises(ValueError, match="must be a YAML mapping"):
        load_all_yaml_entries_sync(config_path)
    assert find_unclaimed_yaml_entries_sync(config_path, set()) == []

    # Invalid `entries` type.
    config_path.write_text("entries: not_a_list\n", encoding="utf-8")
    with pytest.raises(ValueError, match="must be a list"):
        load_all_yaml_entries_sync(config_path)

    # Non-mapping item inside `entries`.
    config_path.write_text("entries:\n  - 123\n", encoding="utf-8")
    with pytest.raises(ValueError, match="must be a mapping"):
        load_all_yaml_entries_sync(config_path)

    # Mapping missing both root_path and entries.
    config_path.write_text("multi_tag_mode: all\n", encoding="utf-8")
    with pytest.raises(ValueError, match="must define 'root_path'"):
        load_all_yaml_entries_sync(config_path)

    # save_yaml_entry_sync overwrites corrupt existing file cleanly.
    media_dir = tmp_path / "recovered"
    media_dir.mkdir()
    save_yaml_entry_sync(config_path, IntegrationOptions(root_path=media_dir))
    recovered, _ = load_all_yaml_entries_sync(config_path)
    assert len(recovered) == 1 and recovered[0].root_path == media_dir


async def test_yaml_config_watcher_digest_suppression_and_live_reload(
    hass: HomeAssistant,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify YamlConfigWatcher suppresses self-writes and reloads on external edits."""
    assert get_yaml_config_path(hass).name == "ftp_media_tagger.yaml"

    config_path = tmp_path / "ftp_media_tagger.yaml"
    media_dir = tmp_path / "cameras"
    media_dir.mkdir()

    initial_opt = IntegrationOptions(root_path=media_dir)
    initial_digest = save_yaml_entry_sync(config_path, initial_opt)

    # Verify event handler filters strictly by target filename and ignores directories.
    seen: list[Path] = []
    handler = _YamlConfigEventHandler(seen.append, config_path.name)
    handler.on_closed(FileClosedEvent(str(config_path)))
    handler.on_modified(FileModifiedEvent(str(tmp_path / "other.yaml")))
    handler.on_modified(DirModifiedEvent(str(config_path)))
    handler.on_created(FileCreatedEvent(str(config_path)))
    handler.on_moved(FileMovedEvent(str(tmp_path / ".tmp_git"), str(config_path)))
    assert len(seen) == 3

    watcher = YamlConfigWatcher(
        hass,
        "entry_123",
        config_path,
        initial_digest,
    )
    initially_running = watcher.is_running
    assert not initially_running
    assert watcher.handle_external_change_sync() is False

    await watcher.async_start()
    await watcher.async_start()  # idempotent
    active_running = watcher.is_running
    assert active_running

    with patch.object(
        hass.config_entries,
        "async_reload",
        new=AsyncMock(return_value=True),
    ) as mock_reload:
        # 1. Unchanged file digest -> ignored.
        assert watcher.handle_external_change_sync() is False
        assert mock_reload.call_count == 0

        # 2. In-process UI save updates _LAST_SELF_WRITTEN_DIGEST -> suppressed.
        ui_opt = IntegrationOptions(
            root_path=media_dir,
            multi_tag_mode=MultiTagMode.PRIORITY,
        )
        save_yaml_entry_sync(config_path, ui_opt)
        assert watcher.handle_external_change_sync() is False
        assert mock_reload.call_count == 0

        # 3. Malformed external YAML edit logs error without reloading.
        caplog.clear()
        config_path.write_text("root_path: [\ninvalid yaml", encoding="utf-8")
        assert watcher.handle_external_change_sync() is False
        assert "Ignoring invalid" in caplog.text
        assert mock_reload.call_count == 0

        # 4. Empty external YAML edit logs error without reloading.
        caplog.clear()
        config_path.write_text("# empty\n", encoding="utf-8")
        assert watcher.handle_external_change_sync() is False
        assert "Ignoring empty" in caplog.text
        assert mock_reload.call_count == 0

        # 5. Valid external git-ha-ppens rollback triggers exactly one async_reload.
        config_path.write_text(
            f"root_path: {media_dir}\nmulti_tag_mode: all\ninclude_motion_tag: true\n",
            encoding="utf-8",
        )
        assert watcher.handle_external_change_sync() is True
        await hass.async_block_till_done()
        assert mock_reload.call_count == 1
        mock_reload.assert_awaited_once_with("entry_123")

    await watcher.async_stop()
    await watcher.async_stop()  # idempotent
    stopped = watcher.is_running
    assert not stopped
