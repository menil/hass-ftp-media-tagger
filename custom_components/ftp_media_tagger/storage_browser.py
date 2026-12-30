"""Autodetection of mounted media drives and server-side folder browsing helpers."""

from __future__ import annotations

import contextlib
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

_VIRTUAL_FS_TYPES: Final[frozenset[str]] = frozenset(
    {
        "autofs",
        "bpf",
        "cgroup",
        "cgroup2",
        "configfs",
        "debugfs",
        "devpts",
        "devtmpfs",
        "efivarfs",
        "fusectl",
        "hugetlbfs",
        "mqueue",
        "nsfs",
        "overlay",
        "proc",
        "pstore",
        "ramfs",
        "securityfs",
        "squashfs",
        "sysfs",
        "tmpfs",
        "tracefs",
    }
)

_IGNORED_DIR_NAMES: Final[frozenset[str]] = frozenset(
    {
        "#recycle",
        "$RECYCLE.BIN",
        ".Spotlight-V100",
        ".Trashes",
        ".fseventsd",
        "@eaDir",
        "System Volume Information",
        "lost+found",
    }
)

_DEFAULT_SEARCH_PARENTS: Final[tuple[str, ...]] = (
    "/media",
    "/mnt",
    "/share",
    "/run/media",
    "/Volumes",
)

_MAX_SUBDIRS: Final[int] = 100


@dataclass(frozen=True, slots=True)
class DiscoveredDirectory:
    """A candidate media root or child directory surfaced in the folder browser."""

    path: Path
    label: str
    is_mount: bool = False
    fs_type: str | None = None


def _unescape_proc_mount_token(token: str) -> str:
    """Decode octal escape sequences (such as \\040 for space) in /proc/mounts."""
    return (
        token.replace(r"\040", " ")
        .replace(r"\011", "\t")
        .replace(r"\012", "\n")
        .replace(r"\134", "\\")
    )


def parse_proc_mounts_text(raw_text: str) -> dict[Path, str]:
    """Parse Linux /proc/mounts content into {mount_path: fs_type} for real drives."""
    mounts: dict[Path, str] = {}
    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split()
        if len(parts) < 3:
            continue
        mount_point_str = _unescape_proc_mount_token(parts[1])
        fs_type = parts[2].lower()
        if fs_type in _VIRTUAL_FS_TYPES:
            continue
        mount_path = Path(mount_point_str)
        if mount_path == Path("/"):
            continue
        mounts[mount_path] = fs_type
        with contextlib.suppress(OSError):
            mounts[mount_path.resolve()] = fs_type
    return mounts


def read_proc_mounts_sync(
    proc_mounts_path: Path = Path("/proc/mounts"),
) -> dict[Path, str]:
    """Read /proc/mounts when available on Linux hosts; return empty dict otherwise."""
    if not proc_mounts_path.is_file():
        return {}
    try:
        return parse_proc_mounts_text(
            proc_mounts_path.read_text(encoding="utf-8", errors="replace")
        )
    except OSError:
        return {}


def _is_accessible_dir(path: Path) -> bool:
    """Return True if path is an existing directory with read + traverse permissions."""
    try:
        return path.is_dir() and os.access(path, os.R_OK | os.X_OK)
    except OSError:
        return False


def _is_under_any_parent(candidate: Path, parents: Sequence[Path]) -> bool:
    """Return True if candidate equals or resides inside any directory in parents."""
    for parent in parents:
        try:
            candidate.relative_to(parent)
            return True
        except ValueError:
            continue
    return False


def _detect_mount_status(
    raw_path: Path,
    resolved_path: Path,
    mounts: Mapping[Path, str],
) -> tuple[bool, str | None]:
    """Determine whether a directory is a mount point and its filesystem type."""
    fs_type = mounts.get(resolved_path) or mounts.get(raw_path)
    if fs_type is not None:
        return True, fs_type
    try:
        if resolved_path != Path("/") and (
            os.path.ismount(raw_path) or os.path.ismount(resolved_path)
        ):
            return True, None
    except OSError:
        return False, None
    return False, None


def _format_root_label(
    display_path: Path,
    *,
    is_mount: bool,
    fs_type: str | None,
    media_key: str | None,
) -> str:
    """Build a human-friendly label for a top-level media root or mounted drive."""
    if is_mount and fs_type:
        return f"📀 {display_path} (mounted drive — {fs_type})"
    if is_mount:
        return f"📀 {display_path} (mounted drive)"
    if media_key and media_key != "local":
        return f"📁 {display_path} (HA media: {media_key})"
    return f"📁 {display_path}"


def discover_media_roots_sync(
    media_dirs: Mapping[str, str] | None = None,
    *,
    search_parents: Sequence[Path] | None = None,
    proc_mounts_path: Path = Path("/proc/mounts"),
) -> list[DiscoveredDirectory]:
    """Autodetect accessible Home Assistant media roots and mounted storage drives."""
    mounts = read_proc_mounts_sync(proc_mounts_path)
    parents: tuple[Path, ...] = (
        tuple(search_parents)
        if search_parents is not None
        else tuple(Path(p) for p in _DEFAULT_SEARCH_PARENTS)
    )
    resolved_parents: list[Path] = []
    for parent in parents:
        resolved_parents.append(parent)
        with contextlib.suppress(OSError):
            resolved_parent = parent.resolve()
            if resolved_parent not in resolved_parents:
                resolved_parents.append(resolved_parent)

    seen_resolved: set[Path] = set()
    discovered: list[DiscoveredDirectory] = []

    def _try_register(raw_candidate: Path, media_key: str | None = None) -> None:
        if not _is_accessible_dir(raw_candidate):
            return
        try:
            resolved = raw_candidate.resolve()
        except OSError:
            return
        if resolved in seen_resolved:
            return
        seen_resolved.add(resolved)
        is_mount, fs_type = _detect_mount_status(raw_candidate, resolved, mounts)
        discovered.append(
            DiscoveredDirectory(
                path=resolved,
                label=_format_root_label(
                    resolved,
                    is_mount=is_mount,
                    fs_type=fs_type,
                    media_key=media_key,
                ),
                is_mount=is_mount,
                fs_type=fs_type,
            )
        )

    # 1. Home Assistant configured media_dirs (local /media + Network Storage mounts).
    if media_dirs:
        for key, raw_dir in media_dirs.items():
            if raw_dir:
                _try_register(Path(raw_dir).expanduser(), media_key=str(key))

    # 2. Mounted filesystems in /proc/mounts under media/mnt/share/Volumes.
    for mount_path in sorted(mounts):
        if _is_under_any_parent(mount_path, resolved_parents):
            _try_register(mount_path)

    # 3. Standard parent directories and any immediate child mountpoints.
    for parent in parents:
        if not _is_accessible_dir(parent):
            continue
        _try_register(parent)
        try:
            children = sorted(parent.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for child in children:
            if child.name.startswith(".") or child.name in _IGNORED_DIR_NAMES:
                continue
            if not _is_accessible_dir(child):
                continue
            try:
                child_resolved = child.resolve()
            except OSError:
                continue
            is_mount, _ = _detect_mount_status(child, child_resolved, mounts)
            if is_mount:
                _try_register(child)

    discovered.sort(key=lambda item: (not item.is_mount, str(item.path).lower()))
    return discovered


def list_subdirectories_sync(
    directory: Path,
    *,
    proc_mounts_path: Path = Path("/proc/mounts"),
) -> list[DiscoveredDirectory]:
    """List accessible non-hidden child subdirectories of directory for browsing."""
    if not _is_accessible_dir(directory):
        return []

    mounts = read_proc_mounts_sync(proc_mounts_path)
    items: list[DiscoveredDirectory] = []

    try:
        entries = list(os.scandir(directory))
    except OSError:
        return []

    for entry in entries:
        name = entry.name
        if not name or name.startswith(".") or name in _IGNORED_DIR_NAMES:
            continue
        child_path = Path(entry.path)
        if not _is_accessible_dir(child_path):
            continue
        try:
            resolved_child = child_path.resolve()
        except OSError:
            continue
        is_mount, fs_type = _detect_mount_status(child_path, resolved_child, mounts)
        if is_mount and fs_type:
            label = f"📀 {name}/ (mounted drive — {fs_type})"
        elif is_mount:
            label = f"📀 {name}/ (mounted drive)"
        else:
            label = f"📁 {name}/"
        items.append(
            DiscoveredDirectory(
                path=resolved_child,
                label=label,
                is_mount=is_mount,
                fs_type=fs_type,
            )
        )

    items.sort(key=lambda item: (not item.is_mount, item.path.name.lower()))
    return items[:_MAX_SUBDIRS]
