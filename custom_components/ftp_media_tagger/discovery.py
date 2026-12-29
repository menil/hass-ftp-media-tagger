"""Two-hop Home Assistant Device and detection entity auto-discovery."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol, cast

from homeassistant.const import EntityCategory
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .const import (
    DEFAULT_EXCLUDED_SENSOR_TAGS,
    DETECTION_ENTITY_DOMAINS,
    MOTION_TAG,
)
from .models import (
    CameraOverride,
    CameraTarget,
    DetectionEntityInfo,
    IntegrationOptions,
    ParsedMedia,
)
from .parser import (
    extract_camera_prefix,
    extract_non_date_folder_segments,
    normalize_camera_identifier,
)

_LOGGER = logging.getLogger(__name__)

_TAG_STRIP_PREFIXES: tuple[str, ...] = (
    "smart_motion_",
    "ai_",
    "smart_",
)
_TAG_STRIP_SUFFIXES: tuple[str, ...] = (
    "_detection",
    "_detected",
    "_detector",
    "_occupancy",
    "_sensor",
    "_alarm",
    "_event",
)
_SLUG_SPLIT_RE = re.compile(r"[^a-z0-9]+")


class _DeviceLike(Protocol):
    """Structural protocol covering DeviceEntry and HA 2026.12+ ChildDeviceEntry."""

    @property
    def id(self) -> str: ...

    @property
    def name(self) -> str | None: ...

    @property
    def name_by_user(self) -> str | None: ...

    @property
    def disabled_by(self) -> Any: ...


def _iter_registered_devices(devices: Any) -> Iterable[_DeviceLike]:
    """Iterate active device entries across legacy Mapping and 2026.12+ Collection."""
    if isinstance(devices, Mapping):
        return cast(Iterable[_DeviceLike], devices.values())
    return cast(Iterable[_DeviceLike], devices)


def _clean_tag_slug(raw: str) -> str:
    """Normalize a raw translation key or entity suffix into a clean tag token."""
    slug = _SLUG_SPLIT_RE.sub("_", raw.lower()).strip("_")
    if not slug:
        return ""

    changed = True
    while changed and slug:
        changed = False
        for prefix in _TAG_STRIP_PREFIXES:
            if slug.startswith(prefix) and len(slug) > len(prefix):
                slug = slug[len(prefix) :].strip("_")
                changed = True
        for suffix in _TAG_STRIP_SUFFIXES:
            if slug.endswith(suffix) and len(slug) > len(suffix):
                slug = slug[: -len(suffix)].strip("_")
                changed = True

    return slug


def _strip_device_prefix_from_object_id(
    object_id: str,
    device_prefixes: Sequence[str],
) -> str:
    """Strip normalized device/camera slug prefixes from an entity object_id."""
    slug = _SLUG_SPLIT_RE.sub("_", object_id.lower()).strip("_")
    for raw_prefix in sorted(device_prefixes, key=len, reverse=True):
        prefix_slug = _SLUG_SPLIT_RE.sub("_", raw_prefix.lower()).strip("_")
        if not prefix_slug:
            continue
        if slug.startswith(f"{prefix_slug}_"):
            candidate = slug[len(prefix_slug) + 1 :].strip("_")
            if candidate.startswith("camera_"):
                candidate = candidate[len("camera_") :].strip("_")
            if candidate:
                return candidate
    return slug


class DiscoveryManager:
    """Resolves uploaded media paths to HA Devices and smart detection entities."""

    def __init__(
        self,
        hass: HomeAssistant,
        options: IntegrationOptions,
    ) -> None:
        """Initialize discovery state and normalized override table."""
        self._hass = hass
        self._options = options
        self._overrides_by_key: dict[str, CameraOverride] = {
            normalize_camera_identifier(key): override
            for key, override in options.camera_overrides.items()
            if normalize_camera_identifier(key)
        }
        self._cache: dict[tuple[str, tuple[str, ...], str], CameraTarget] = {}
        self._warned_unmatched: set[str] = set()
        self._unsub_listeners: list[CALLBACK_TYPE] = []

    @callback
    def async_start(self) -> None:
        """Subscribe to Device and Entity Registry update events."""
        if self._unsub_listeners:
            return

        @callback
        def _handle_registry_updated(_event: Event[Any]) -> None:
            self.invalidate_cache()

        self._unsub_listeners.append(
            self._hass.bus.async_listen(
                dr.EVENT_DEVICE_REGISTRY_UPDATED,
                _handle_registry_updated,
            )
        )
        self._unsub_listeners.append(
            self._hass.bus.async_listen(
                er.EVENT_ENTITY_REGISTRY_UPDATED,
                _handle_registry_updated,
            )
        )

    @callback
    def async_stop(self) -> None:
        """Unsubscribe registry listeners and clear discovery caches."""
        while self._unsub_listeners:
            unsub: Callable[[], None] = self._unsub_listeners.pop()
            unsub()
        self._cache.clear()
        self._warned_unmatched.clear()

    @callback
    def invalidate_cache(self) -> None:
        """Clear cached CameraTarget mappings after registry updates."""
        self._cache.clear()
        self._warned_unmatched.clear()

    def resolve_custom_regex(self, file_path: Path) -> str | None:
        """Return any per-camera custom_regex override matching file_path hints."""
        if not self._overrides_by_key:
            return None

        stem_boundary_prefixes: set[str] = set()
        prefix = extract_camera_prefix(file_path.stem)
        if prefix:
            norm_prefix = normalize_camera_identifier(prefix)
            if norm_prefix:
                stem_boundary_prefixes.add(norm_prefix)

        cumulative = ""
        for token in re.split(r"[-_\s.]+", file_path.stem):
            norm_tok = normalize_camera_identifier(token)
            if norm_tok:
                cumulative += norm_tok
                stem_boundary_prefixes.add(cumulative)

        for key in sorted(stem_boundary_prefixes, key=lambda item: (-len(item), item)):
            matched_override = self._overrides_by_key.get(key)
            if matched_override and matched_override.custom_regex:
                return matched_override.custom_regex

        folders = extract_non_date_folder_segments(file_path, self._options.root_path)
        for segment in reversed(folders):
            norm_seg = normalize_camera_identifier(segment)
            if norm_seg:
                matched_override = self._overrides_by_key.get(norm_seg)
                if matched_override and matched_override.custom_regex:
                    return matched_override.custom_regex

        return None

    def resolve_media(self, parsed: ParsedMedia) -> CameraTarget:
        """Resolve a ParsedMedia item to its cached CameraTarget."""
        norm_prefix = (
            normalize_camera_identifier(parsed.camera_prefix)
            if parsed.camera_prefix
            else ""
        )
        norm_folders = tuple(
            norm
            for segment in reversed(parsed.folder_segments)
            if (norm := normalize_camera_identifier(segment))
        )
        fallback_stem = (
            normalize_camera_identifier(parsed.original_stem) or "unknown"
            if not norm_prefix and not norm_folders
            else ""
        )
        cache_key = (norm_prefix, norm_folders, fallback_stem)

        cached = self._cache.get(cache_key)
        if cached is not None:
            return cached

        resolved = self._resolve_uncached(parsed, norm_prefix, norm_folders)
        self._cache[cache_key] = resolved
        return resolved

    def _build_device_lookup(
        self,
        dev_reg: dr.DeviceRegistry,
        ent_reg: er.EntityRegistry,
    ) -> dict[str, str]:
        """Build normalized camera identifier -> HA device_id index."""
        by_camera_entity: dict[str, str] = {}
        for entry in ent_reg.entities.values():
            if (
                entry.domain != "camera"
                or entry.disabled_by is not None
                or entry.device_id is None
            ):
                continue
            device = dev_reg.async_get(entry.device_id)
            if device is None or device.disabled_by is not None:
                continue

            object_id = entry.entity_id.split(".", 1)[1]
            for candidate in (object_id, entry.name, entry.original_name):
                if candidate:
                    norm = normalize_camera_identifier(candidate)
                    if norm:
                        by_camera_entity.setdefault(norm, entry.device_id)

        by_device_name: dict[str, str] = {}
        by_user_name: dict[str, str] = {}
        for reg_device in _iter_registered_devices(dev_reg.devices):
            if reg_device.disabled_by is not None:
                continue
            if reg_device.name:
                norm_name = normalize_camera_identifier(reg_device.name)
                if norm_name:
                    by_device_name.setdefault(norm_name, reg_device.id)
            if reg_device.name_by_user:
                norm_user = normalize_camera_identifier(reg_device.name_by_user)
                if norm_user:
                    by_user_name.setdefault(norm_user, reg_device.id)

        # Precedence: camera.* entity names < device.name < device.name_by_user.
        combined: dict[str, str] = {}
        combined.update(by_camera_entity)
        combined.update(by_device_name)
        combined.update(by_user_name)
        return combined

    def _resolve_uncached(
        self,
        parsed: ParsedMedia,
        norm_prefix: str,
        norm_folders: tuple[str, ...],
    ) -> CameraTarget:
        """Perform two-hop Device & Entity Registry resolution."""
        dev_reg = dr.async_get(self._hass)
        ent_reg = er.async_get(self._hass)

        candidates: list[str] = []
        if norm_prefix:
            candidates.append(norm_prefix)
        for folder_key in norm_folders:
            if folder_key not in candidates:
                candidates.append(folder_key)

        # 1. Check explicit camera_overrides (ignore flag or manual device_id).
        matched_override: CameraOverride | None = None
        matched_override_key: str | None = None
        for key in candidates:
            override = self._overrides_by_key.get(key)
            if override is not None:
                matched_override = override
                matched_override_key = key
                break

        if matched_override is not None and matched_override_key is not None:
            if matched_override.ignored:
                return CameraTarget(
                    camera_key=matched_override_key,
                    device_id=None,
                    entities=(),
                    ignored=True,
                    custom_regex=matched_override.custom_regex,
                )
            if matched_override.device_id is not None:
                device = dev_reg.async_get(matched_override.device_id)
                if device is not None and device.disabled_by is None:
                    entities = self._resolve_device_entities(
                        dev_reg,
                        ent_reg,
                        device,
                        matched_override,
                    )
                    return CameraTarget(
                        camera_key=matched_override_key,
                        device_id=device.id,
                        entities=entities,
                        ignored=False,
                        custom_regex=matched_override.custom_regex,
                    )
                self._warn_unmatched_once(
                    matched_override_key,
                    parsed,
                    reason=(
                        f"configured override device_id "
                        f"{matched_override.device_id!r} was not found or disabled"
                    ),
                )
                return CameraTarget(
                    camera_key=matched_override_key,
                    device_id=None,
                    entities=(),
                    ignored=False,
                    custom_regex=matched_override.custom_regex,
                )

        # 2. Auto-match candidates against normalized HA Devices and camera.* entities.
        device_lookup = self._build_device_lookup(dev_reg, ent_reg)
        for key in candidates:
            device_id = device_lookup.get(key)
            if device_id is None:
                continue
            device = dev_reg.async_get(device_id)
            if device is None:
                continue
            effective_override = self._overrides_by_key.get(key)
            entities = self._resolve_device_entities(
                dev_reg,
                ent_reg,
                device,
                effective_override,
            )
            return CameraTarget(
                camera_key=key,
                device_id=device.id,
                entities=entities,
                ignored=False,
                custom_regex=(
                    effective_override.custom_regex
                    if effective_override is not None
                    else None
                ),
            )

        fallback_key = (
            candidates[0]
            if candidates
            else normalize_camera_identifier(parsed.original_stem) or "unknown"
        )
        self._warn_unmatched_once(
            fallback_key,
            parsed,
            reason="no matching Home Assistant device was found",
        )
        return CameraTarget(
            camera_key=fallback_key,
            device_id=None,
            entities=(),
            ignored=False,
        )

    def _warn_unmatched_once(
        self,
        camera_key: str,
        parsed: ParsedMedia,
        *,
        reason: str,
    ) -> None:
        """Emit a single clear warning per unmatched camera key."""
        if camera_key in self._warned_unmatched:
            return
        self._warned_unmatched.add(camera_key)
        hint = (
            parsed.camera_prefix or "/".join(parsed.folder_segments) or parsed.path.name
        )
        _LOGGER.warning(
            "Unable to resolve camera %r (from %s): %s. "
            "Configure a manual camera override or ignore rule in "
            "FTP Media Tagger Options.",
            hint,
            parsed.path,
            reason,
        )

    def _resolve_device_entities(
        self,
        dev_reg: dr.DeviceRegistry,
        ent_reg: er.EntityRegistry,
        device: _DeviceLike,
        override: CameraOverride | None,
    ) -> tuple[DetectionEntityInfo, ...]:
        """Extract enabled detection binary_sensor and event entities for device."""
        del dev_reg
        excluded_entities = (
            override.excluded_entities if override is not None else frozenset()
        )
        entries = er.async_entries_for_device(
            ent_reg,
            device.id,
            include_disabled_entities=False,
        )

        device_prefixes: list[str] = []
        for candidate in (device.name_by_user, device.name):
            if candidate:
                device_prefixes.append(candidate)
        for entry in entries:
            if entry.domain == "camera":
                device_prefixes.append(entry.entity_id.split(".", 1)[1])

        discovered: list[DetectionEntityInfo] = []
        for entry in entries:
            if entry.domain not in DETECTION_ENTITY_DOMAINS:
                continue
            if entry.disabled_by is not None:
                continue
            if entry.entity_category in (
                EntityCategory.DIAGNOSTIC,
                EntityCategory.CONFIG,
            ):
                continue
            if entry.entity_id in excluded_entities:
                continue

            tag = self._derive_entity_tag(entry, device_prefixes)
            if tag is None:
                continue

            discovered.append(
                DetectionEntityInfo(
                    entity_id=entry.entity_id,
                    domain=entry.domain,
                    tag=tag,
                )
            )

        discovered.sort(key=lambda item: item.entity_id)
        return tuple(discovered)

    def _derive_entity_tag(
        self,
        entry: er.RegistryEntry,
        device_prefixes: Sequence[str],
    ) -> str | None:
        """Derive a clean detection tag from an entity registry entry or exclude it."""
        for dev_class in (entry.device_class, entry.original_device_class):
            if dev_class and dev_class.lower() in DEFAULT_EXCLUDED_SENSOR_TAGS:
                return None

        raw_candidates: list[str] = []
        if entry.translation_key:
            raw_candidates.append(entry.translation_key)

        object_id = entry.entity_id.split(".", 1)[1]
        stripped_suffix = _strip_device_prefix_from_object_id(
            object_id, device_prefixes
        )
        if (
            stripped_suffix and stripped_suffix != object_id.lower()
        ) or not entry.translation_key:
            raw_candidates.append(stripped_suffix)

        for dev_class in (entry.device_class, entry.original_device_class):
            if dev_class:
                raw_candidates.append(dev_class)

        tag = ""
        for raw in raw_candidates:
            cleaned = _clean_tag_slug(raw)
            if cleaned:
                tag = cleaned
                break

        if not tag:
            return None
        if tag in DEFAULT_EXCLUDED_SENSOR_TAGS:
            return None
        if tag == MOTION_TAG and not self._options.include_motion_tag:
            return None

        return tag
