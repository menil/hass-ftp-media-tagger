"""Unit tests for mounted-drive autodetection and subdirectory enumeration."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from custom_components.ftp_media_tagger.storage_browser import (
    discover_media_roots_sync,
    list_subdirectories_sync,
    parse_proc_mounts_text,
    read_proc_mounts_sync,
)


def test_parse_and_read_proc_mounts_unescaping_and_filtering(
    tmp_path: Path,
) -> None:
    """Verify /proc/mounts filters virtual FS types and unescapes octal spaces."""
    missing = tmp_path / "no_mounts"
    assert read_proc_mounts_sync(missing) == {}

    ssd_dir = tmp_path / "media" / "Camera SSD"
    ssd_dir.mkdir(parents=True)
    nas_dir = tmp_path / "mnt" / "nas_ftp"
    nas_dir.mkdir(parents=True)

    escaped_ssd = str(ssd_dir).replace(" ", r"\040")
    mounts_file = tmp_path / "proc_mounts"
    mounts_file.write_text(
        "\n".join(
            [
                "# synthetic /proc/mounts",
                "proc /proc proc rw 0 0",
                "/dev/root / ext4 rw 0 0",
                "tmpfs /run tmpfs rw 0 0",
                "malformed_line",
                f"/dev/nvme0n1p1 {escaped_ssd} ext4 rw,relatime 0 0",
                f"//192.168.1.10/ftp {nas_dir} cifs rw 0 0",
            ]
        ),
        encoding="utf-8",
    )

    parsed = read_proc_mounts_sync(mounts_file)
    assert Path("/") not in parsed
    assert Path("/proc") not in parsed
    assert Path("/run") not in parsed
    assert parsed[ssd_dir.resolve()] == "ext4"
    assert parsed[nas_dir.resolve()] == "cifs"
    assert parse_proc_mounts_text("") == {}


def test_discover_media_roots_deduplication_and_mount_priority(
    tmp_path: Path,
) -> None:
    """Verify discover_media_roots_sync merges HA media_dirs, mounts, and ismount."""
    media_root = tmp_path / "media"
    media_root.mkdir()
    mounted_usb = media_root / "usb_drive"
    mounted_usb.mkdir()
    ismount_only = media_root / "external_vol"
    ismount_only.mkdir()
    ha_share = tmp_path / "ha_network_share"
    ha_share.mkdir()
    symlink_to_share = tmp_path / "share_link"
    symlink_to_share.symlink_to(ha_share)
    hidden_child = media_root / ".hidden_mount"
    hidden_child.mkdir()
    housekeeping = media_root / "lost+found"
    housekeeping.mkdir()

    mounts_file = tmp_path / "mounts"
    mounts_file.write_text(
        f"/dev/sda1 {mounted_usb} exfat rw 0 0\n",
        encoding="utf-8",
    )

    def _fake_ismount(target: str | Path) -> bool:
        return Path(target).resolve() == ismount_only.resolve()

    with patch(
        "custom_components.ftp_media_tagger.storage_browser.os.path.ismount",
        side_effect=_fake_ismount,
    ):
        roots = discover_media_roots_sync(
            media_dirs={
                "local": str(media_root),
                "frigate_nas": str(ha_share),
                "duplicate_link": str(symlink_to_share),
            },
            search_parents=[media_root, tmp_path / "nonexistent_parent"],
            proc_mounts_path=mounts_file,
        )

    by_path = {item.path: item for item in roots}
    assert len(roots) == 4
    # Mounted drives sort ahead of plain directories.
    assert roots[0].is_mount is True
    assert roots[1].is_mount is True

    assert by_path[mounted_usb.resolve()].fs_type == "exfat"
    assert "mounted drive — exfat" in by_path[mounted_usb.resolve()].label

    assert by_path[ismount_only.resolve()].is_mount is True
    assert "(mounted drive)" in by_path[ismount_only.resolve()].label

    assert "HA media: frigate_nas" in by_path[ha_share.resolve()].label
    assert hidden_child.resolve() not in by_path
    assert housekeeping.resolve() not in by_path


def test_list_subdirectories_filters_hidden_and_badges_mounts(
    tmp_path: Path,
) -> None:
    """Verify list_subdirectories_sync skips hidden/junk folders and badges mounts."""
    assert list_subdirectories_sync(tmp_path / "missing") == []

    (tmp_path / "reolink").mkdir()
    (tmp_path / "amcrest").mkdir()
    mounted_sub = tmp_path / "ssd_clips"
    mounted_sub.mkdir()
    ismount_sub = tmp_path / "nfs_archive"
    ismount_sub.mkdir()
    (tmp_path / ".git").mkdir()
    (tmp_path / "lost+found").mkdir()
    (tmp_path / "@eaDir").mkdir()
    (tmp_path / "clip.mp4").write_bytes(b"video")

    mounts_file = tmp_path / "mounts"
    mounts_file.write_text(
        f"/dev/nvme1n1 {mounted_sub} xfs rw 0 0\n",
        encoding="utf-8",
    )

    def _fake_ismount(target: str | Path) -> bool:
        return Path(target).resolve() == ismount_sub.resolve()

    with patch(
        "custom_components.ftp_media_tagger.storage_browser.os.path.ismount",
        side_effect=_fake_ismount,
    ):
        subdirs = list_subdirectories_sync(
            tmp_path,
            proc_mounts_path=mounts_file,
        )

    names = [item.path.name for item in subdirs]
    # Mounted subdirectories come first, then alphabetical standard folders.
    assert names == ["nfs_archive", "ssd_clips", "amcrest", "reolink"]
    by_name = {item.path.name: item for item in subdirs}
    assert "mounted drive — xfs" in by_name["ssd_clips"].label
    assert "(mounted drive)" in by_name["nfs_archive"].label
    assert by_name["amcrest"].label == "📁 amcrest/"
