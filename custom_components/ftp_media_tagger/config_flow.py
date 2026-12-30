"""UI Config Flow and Options Flow with mounted-drive browser and YAML sync."""

from __future__ import annotations

import contextlib
import functools
import importlib
import logging
import os
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import yaml
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.selector import (
    BooleanSelector,
    DeviceSelector,
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
)

from .const import (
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
    DEFAULT_CORRELATION_WINDOW_AFTER,
    DEFAULT_CORRELATION_WINDOW_BEFORE,
    DEFAULT_INCLUDE_MOTION_TAG,
    DEFAULT_MULTI_TAG_MODE,
    DEFAULT_ROOT_PATH,
    DEFAULT_THUMBNAIL_EDGE_TOLERANCE_SECONDS,
    DEFAULT_THUMBNAIL_WAIT_SECONDS,
    DOMAIN,
    MultiTagMode,
)
from .models import CameraOverride, IntegrationOptions
from .parser import MAX_CUSTOM_REGEX_LENGTH
from .storage_browser import (
    DiscoveredDirectory,
    discover_media_roots_sync,
    list_subdirectories_sync,
)
from .yaml_config import (
    find_unclaimed_yaml_entries_sync,
    get_yaml_config_path,
    path_match_keys,
    resolve_yaml_entry_sync,
    save_yaml_entry_sync,
)

_LOGGER = logging.getLogger(__name__)

CONF_MANAGE_OVERRIDES = "manage_camera_overrides"
CONF_CHANGE_ROOT_PATH = "change_root_path"
CONF_CAMERA_KEY = "camera_key"
CONF_BROWSER_ACTION = "browser_action"
CONF_ADOPT_ACTION = "adopt_action"

_ACTION_MANUAL = "manual"
_ACTION_ROOTS = "roots"
_ACTION_OPEN_PREFIX = "open:"
_ACTION_SELECT_PREFIX = "select:"

_ADOPT_EXISTING = "adopt"
_ADOPT_BROWSE_NEW = "browse"

_PROTECTED_SYSTEM_DIRS: tuple[str, ...] = (
    "/bin",
    "/boot",
    "/dev",
    "/etc",
    "/lib",
    "/lib64",
    "/proc",
    "/root",
    "/sbin",
    "/sys",
    "/usr",
)
_PROTECTED_HA_CONFIG_SUBDIRS: tuple[str, ...] = (
    ".git",
    ".storage",
    "blueprints",
    "custom_components",
    "deps",
    "tts",
)


def _load_schema_module() -> Any:
    """Load probatio on HA 2026.12+ and fall back to voluptuous on older HA."""
    try:
        return importlib.import_module("probatio")
    except ImportError:
        return importlib.import_module("voluptuous")


vol: Any = _load_schema_module()


def _is_protected_system_or_config_path(
    resolved: Path,
    config_dir: Path | str | None = None,
) -> bool:
    """Return True if resolved targets root, OS system folders, or HA internals."""
    if resolved == Path("/"):
        return True

    for sys_raw in _PROTECTED_SYSTEM_DIRS:
        sys_path = Path(sys_raw)
        if resolved.is_relative_to(sys_path):
            return True
        with contextlib.suppress(OSError):
            sys_resolved = sys_path.resolve()
            if sys_resolved != Path("/") and resolved.is_relative_to(sys_resolved):
                return True

    if config_dir is not None:
        with contextlib.suppress(OSError):
            cfg_resolved = Path(config_dir).expanduser().resolve()
            if resolved == cfg_resolved:
                return True
            for sub in _PROTECTED_HA_CONFIG_SUBDIRS:
                if resolved.is_relative_to(cfg_resolved / sub):
                    return True

    return False


def validate_root_path_sync(
    raw_path: str,
    *,
    config_dir: Path | str | None = None,
) -> tuple[str | None, str | None]:
    """Validate root_path off the event loop; return (resolved_path, error_key)."""
    cleaned = raw_path.strip()
    if not cleaned:
        return None, "directory_not_found"

    expanded = Path(cleaned).expanduser()
    if not expanded.exists():
        return None, "directory_not_found"
    if not expanded.is_dir():
        return None, "not_a_directory"

    resolved = expanded.resolve()
    if _is_protected_system_or_config_path(resolved, config_dir=config_dir):
        return None, "protected_system_path"

    if not os.access(resolved, os.R_OK | os.W_OK | os.X_OK):
        return None, "permission_denied"

    return str(resolved), None


def _is_within_allowed_browser_roots_sync(
    target: Path,
    discovered_roots: Sequence[DiscoveredDirectory],
    extra_allowed_root: Path | None = None,
) -> bool:
    """Verify a browser open/select target stays inside discovered media roots."""
    try:
        resolved = target.expanduser().resolve()
    except OSError:
        return False

    allowed: list[Path] = []
    for root in discovered_roots:
        with contextlib.suppress(OSError):
            allowed.append(root.path.resolve())
    if extra_allowed_root is not None:
        with contextlib.suppress(OSError):
            allowed.append(extra_allowed_root.expanduser().resolve())

    return any(resolved.is_relative_to(root_path) for root_path in allowed)


def _build_browser_options_sync(
    current_dir: Path | None,
    discovered_roots: list[DiscoveredDirectory],
) -> tuple[list[SelectOptionDict], str]:
    """Construct SelectOptionDict items and default selection for folder browsing."""
    options: list[SelectOptionDict] = []

    if current_dir is None:
        for root in discovered_roots:
            options.append(
                SelectOptionDict(
                    value=f"{_ACTION_OPEN_PREFIX}{root.path}",
                    label=root.label,
                )
            )
        options.append(
            SelectOptionDict(
                value=_ACTION_MANUAL,
                label="⌨️ Enter a custom directory path manually…",
            )
        )
        default_val = options[0]["value"]
        return options, default_val

    select_value = f"{_ACTION_SELECT_PREFIX}{current_dir}"
    options.append(
        SelectOptionDict(
            value=select_value,
            label=f"✅ Use this directory: {current_dir}",
        )
    )

    for child in list_subdirectories_sync(current_dir):
        options.append(
            SelectOptionDict(
                value=f"{_ACTION_OPEN_PREFIX}{child.path}",
                label=child.label,
            )
        )

    root_paths = {item.path for item in discovered_roots}
    parent = current_dir.parent
    if (
        parent != current_dir
        and current_dir not in root_paths
        and os.access(parent, os.R_OK | os.X_OK)
    ):
        options.append(
            SelectOptionDict(
                value=f"{_ACTION_OPEN_PREFIX}{parent}",
                label=f"⬆️ .. (Parent directory: {parent})",
            )
        )
    elif len(discovered_roots) > 1:
        options.append(
            SelectOptionDict(
                value=_ACTION_ROOTS,
                label="⬆️ Back to detected media drives",
            )
        )

    options.append(
        SelectOptionDict(
            value=_ACTION_MANUAL,
            label="⌨️ Enter a custom directory path manually…",
        )
    )
    return options, select_value


def _active_claimed_unique_ids(
    hass: HomeAssistant,
    *,
    exclude_entry_id: str | None = None,
) -> set[str]:
    """Return unique_ids of currently configured FTP Media Tagger entries."""
    return {
        entry.unique_id
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.entry_id != exclude_entry_id and entry.unique_id
    }


class FtpMediaTaggerConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle UI setup with mounted-drive autodetection and YAML persistence."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize transient folder browser and YAML adoption state."""
        self._discovered_roots: list[DiscoveredDirectory] = []
        self._browse_dir: Path | None = None
        self._unclaimed_yaml: IntegrationOptions | None = None
        self._roots_loaded = False

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: ConfigEntry,
    ) -> FtpMediaTaggerOptionsFlow:
        """Create the Options Flow handler for this config entry."""
        del config_entry
        return FtpMediaTaggerOptionsFlow()

    async def _async_ensure_roots_loaded(self) -> None:
        """Autodetect mounted media drives and roots once per flow session."""
        if self._roots_loaded:
            return
        media_dirs = dict(getattr(self.hass.config, "media_dirs", None) or {})
        self._discovered_roots = await self.hass.async_add_executor_job(
            discover_media_roots_sync,
            media_dirs,
        )
        if len(self._discovered_roots) == 1:
            self._browse_dir = self._discovered_roots[0].path
        else:
            self._browse_dir = None
        self._roots_loaded = True

    async def _async_finalize_setup(
        self,
        raw_path: str,
        *,
        adopted_options: IntegrationOptions | None = None,
    ) -> tuple[ConfigFlowResult | None, str | None]:
        """Validate raw_path, persist ftp_media_tagger.yaml, and create stub entry."""
        resolved_path, error_key = await self.hass.async_add_executor_job(
            functools.partial(
                validate_root_path_sync,
                raw_path,
                config_dir=self.hass.config.config_dir,
            )
        )
        if error_key is not None or resolved_path is None:
            return None, error_key or "directory_not_found"

        await self.async_set_unique_id(resolved_path)
        self._abort_if_unique_id_configured()

        if adopted_options is not None:
            final_options = IntegrationOptions.from_mapping(
                {
                    **adopted_options.to_dict(),
                    CONF_ROOT_PATH: resolved_path,
                }
            )
        else:
            final_options = IntegrationOptions(root_path=Path(resolved_path))

        config_path = get_yaml_config_path(self.hass)
        other_uids = _active_claimed_unique_ids(self.hass)
        await self.hass.async_add_executor_job(
            functools.partial(
                save_yaml_entry_sync,
                config_path,
                final_options,
                other_active_unique_ids=other_uids,
            )
        )

        folder_label = Path(resolved_path).name or resolved_path
        return (
            self.async_create_entry(
                title=f"FTP Media Tagger ({folder_label})",
                data={},
            ),
            None,
        )

    async def async_step_user(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Entry point: direct path submission, YAML adoption, or folder browser."""
        # Support direct programmatic `{CONF_ROOT_PATH: ...}` submission cleanly.
        if user_input is not None and CONF_ROOT_PATH in user_input:
            return await self.async_step_manual_path(user_input)

        config_path = get_yaml_config_path(self.hass)
        claimed = _active_claimed_unique_ids(self.hass)
        unclaimed = await self.hass.async_add_executor_job(
            find_unclaimed_yaml_entries_sync,
            config_path,
            claimed,
        )
        if unclaimed:
            self._unclaimed_yaml = unclaimed[0]
            return await self.async_step_adopt_yaml()

        await self._async_ensure_roots_loaded()
        if not self._discovered_roots:
            return await self.async_step_manual_path()
        return await self.async_step_browse_folder()

    async def async_step_adopt_yaml(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Offer one-click adoption when ftp_media_tagger.yaml already exists."""
        errors: dict[str, str] = {}
        candidate = self._unclaimed_yaml
        if candidate is None:
            return await self.async_step_browse_folder()

        if user_input is not None:
            choice = str(user_input.get(CONF_ADOPT_ACTION, _ADOPT_EXISTING))
            if choice == _ADOPT_BROWSE_NEW:
                self._unclaimed_yaml = None
                await self._async_ensure_roots_loaded()
                if not self._discovered_roots:
                    return await self.async_step_manual_path()
                return await self.async_step_browse_folder()

            result, error_key = await self._async_finalize_setup(
                str(candidate.root_path),
                adopted_options=candidate,
            )
            if result is not None:
                return result
            errors[CONF_ADOPT_ACTION] = error_key or "directory_not_found"

        yaml_path_str = str(candidate.root_path)
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_ADOPT_ACTION, default=_ADOPT_EXISTING
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(
                                value=_ADOPT_EXISTING,
                                label=(
                                    f"✅ Adopt existing ftp_media_tagger.yaml "
                                    f"({yaml_path_str})"
                                ),
                            ),
                            SelectOptionDict(
                                value=_ADOPT_BROWSE_NEW,
                                label="📁 Choose a different upload directory…",
                            ),
                        ],
                        mode=SelectSelectorMode.LIST,
                    )
                ),
            }
        )
        return self.async_show_form(
            step_id="adopt_yaml",
            data_schema=schema,
            errors=errors,
            description_placeholders={"yaml_root_path": yaml_path_str},
        )

    async def async_step_browse_folder(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Interactive server-side directory & mounted-drive browser."""
        await self._async_ensure_roots_loaded()
        errors: dict[str, str] = {}

        if user_input is not None:
            if CONF_ROOT_PATH in user_input:
                return await self.async_step_manual_path(user_input)

            action = str(user_input.get(CONF_BROWSER_ACTION, ""))
            if action == _ACTION_MANUAL:
                return await self.async_step_manual_path()
            if action == _ACTION_ROOTS:
                self._browse_dir = None
            elif action.startswith(_ACTION_OPEN_PREFIX):
                target = Path(action.removeprefix(_ACTION_OPEN_PREFIX))
                allowed = await self.hass.async_add_executor_job(
                    _is_within_allowed_browser_roots_sync,
                    target,
                    self._discovered_roots,
                    None,
                )
                if allowed:
                    self._browse_dir = target
                else:
                    errors[CONF_BROWSER_ACTION] = "protected_system_path"
            elif action.startswith(_ACTION_SELECT_PREFIX):
                selected = action.removeprefix(_ACTION_SELECT_PREFIX)
                allowed = await self.hass.async_add_executor_job(
                    _is_within_allowed_browser_roots_sync,
                    Path(selected),
                    self._discovered_roots,
                    None,
                )
                if not allowed:
                    errors[CONF_BROWSER_ACTION] = "protected_system_path"
                else:
                    result, error_key = await self._async_finalize_setup(selected)
                    if result is not None:
                        return result
                    errors[CONF_BROWSER_ACTION] = error_key or "directory_not_found"

        select_options, default_val = await self.hass.async_add_executor_job(
            _build_browser_options_sync,
            self._browse_dir,
            self._discovered_roots,
        )
        current_label = (
            str(self._browse_dir)
            if self._browse_dir is not None
            else "Detected media drives"
        )
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_BROWSER_ACTION,
                    default=default_val,
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=select_options,
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
            }
        )
        return self.async_show_form(
            step_id="browse_folder",
            data_schema=schema,
            errors=errors,
            description_placeholders={"current_path": current_label},
        )

    async def async_step_manual_path(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Manual custom directory path entry fallback."""
        errors: dict[str, str] = {}
        suggested_path = (
            str(self._browse_dir) if self._browse_dir is not None else DEFAULT_ROOT_PATH
        )

        if user_input is not None:
            raw_path = str(user_input.get(CONF_ROOT_PATH, ""))
            suggested_path = raw_path
            result, error_key = await self._async_finalize_setup(raw_path)
            if result is not None:
                return result
            errors[CONF_ROOT_PATH] = error_key or "directory_not_found"

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_ROOT_PATH,
                    default=suggested_path,
                ): TextSelector(),
            }
        )
        return self.async_show_form(
            step_id="manual_path",
            data_schema=schema,
            errors=errors,
        )


class FtpMediaTaggerOptionsFlow(OptionsFlow):
    """Configure tagging, windows, root_path, and overrides in ftp_media_tagger.yaml."""

    def __init__(self) -> None:
        """Initialize draft session state backed by ftp_media_tagger.yaml."""
        self._draft_root_path: Path = Path(DEFAULT_ROOT_PATH)
        self._draft_options: dict[str, Any] = {}
        self._draft_overrides: dict[str, dict[str, Any]] = {}
        self._discovered_roots: list[DiscoveredDirectory] = []
        self._browse_dir: Path | None = None
        self._manage_overrides_after_browse = False
        self._initialized = False

    async def _async_ensure_draft_loaded(self) -> None:
        """Seed draft state from active runtime_data or ftp_media_tagger.yaml."""
        if self._initialized:
            return

        current_opt: IntegrationOptions | None = None
        runtime = getattr(self.config_entry, "runtime_data", None)
        if runtime is not None and isinstance(
            getattr(runtime, "options", None), IntegrationOptions
        ):
            current_opt = runtime.options

        if current_opt is None:
            config_path = get_yaml_config_path(self.hass)
            total_entries = len(self.hass.config_entries.async_entries(DOMAIN))
            try:
                current_opt, _ = await self.hass.async_add_executor_job(
                    functools.partial(
                        resolve_yaml_entry_sync,
                        config_path,
                        self.config_entry.unique_id,
                        total_configured_entries=total_entries,
                    )
                )
            except (OSError, ValueError, TypeError, yaml.YAMLError) as err:
                _LOGGER.warning(
                    "Failed to load %s while initializing Options Flow: %s",
                    config_path,
                    err,
                )
                current_opt = None

        if current_opt is None and (
            self.config_entry.data or self.config_entry.options
        ):
            merged_legacy = {
                CONF_ROOT_PATH: self.config_entry.unique_id or DEFAULT_ROOT_PATH,
                **dict(self.config_entry.data),
                **dict(self.config_entry.options),
            }
            current_opt = IntegrationOptions.from_mapping(merged_legacy)

        if current_opt is not None:
            self._draft_root_path = current_opt.root_path
            self._draft_options = {
                CONF_MULTI_TAG_MODE: current_opt.multi_tag_mode.value,
                CONF_INCLUDE_MOTION_TAG: current_opt.include_motion_tag,
                CONF_CORRELATION_WINDOW_BEFORE: current_opt.correlation_window_before,
                CONF_CORRELATION_WINDOW_AFTER: current_opt.correlation_window_after,
                CONF_THUMBNAIL_EDGE_TOLERANCE_SECONDS: (
                    current_opt.thumbnail_edge_tolerance_seconds
                ),
                CONF_THUMBNAIL_WAIT_SECONDS: current_opt.thumbnail_wait_seconds,
            }
            self._draft_overrides = {
                key: override.to_dict()
                for key, override in current_opt.camera_overrides.items()
            }
        else:
            fallback_root = self.config_entry.unique_id or DEFAULT_ROOT_PATH
            self._draft_root_path = Path(fallback_root)
            self._draft_options = {
                CONF_MULTI_TAG_MODE: DEFAULT_MULTI_TAG_MODE.value,
                CONF_INCLUDE_MOTION_TAG: DEFAULT_INCLUDE_MOTION_TAG,
                CONF_CORRELATION_WINDOW_BEFORE: DEFAULT_CORRELATION_WINDOW_BEFORE,
                CONF_CORRELATION_WINDOW_AFTER: DEFAULT_CORRELATION_WINDOW_AFTER,
                CONF_THUMBNAIL_EDGE_TOLERANCE_SECONDS: (
                    DEFAULT_THUMBNAIL_EDGE_TOLERANCE_SECONDS
                ),
                CONF_THUMBNAIL_WAIT_SECONDS: DEFAULT_THUMBNAIL_WAIT_SECONDS,
            }
            self._draft_overrides = {}

        self._initialized = True

    async def _async_persist_and_finish(self) -> ConfigFlowResult:
        """Write updated settings to ftp_media_tagger.yaml and keep stub entry empty."""
        final_options = IntegrationOptions.from_mapping(
            {
                CONF_ROOT_PATH: str(self._draft_root_path),
                **self._draft_options,
                CONF_CAMERA_OVERRIDES: dict(self._draft_overrides),
            }
        )
        config_path = get_yaml_config_path(self.hass)
        other_uids = _active_claimed_unique_ids(
            self.hass,
            exclude_entry_id=self.config_entry.entry_id,
        )
        previous_uid = self.config_entry.unique_id
        await self.hass.async_add_executor_job(
            functools.partial(
                save_yaml_entry_sync,
                config_path,
                final_options,
                previous_uid,
                other_active_unique_ids=other_uids,
            )
        )

        new_uid = str(final_options.root_path)
        folder_label = final_options.root_path.name or new_uid
        if (
            self.config_entry.unique_id != new_uid
            or self.config_entry.data
            or self.config_entry.options
        ):
            self.hass.config_entries.async_update_entry(
                self.config_entry,
                title=f"FTP Media Tagger ({folder_label})",
                unique_id=new_uid,
                data={},
                options={},
            )

        if self.config_entry.state is ConfigEntryState.LOADED:
            self.hass.async_create_task(
                self.hass.config_entries.async_reload(self.config_entry.entry_id)
            )

        return self.async_create_entry(title="", data={})

    async def async_step_init(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Edit global options and optionally browse folders or edit overrides."""
        await self._async_ensure_draft_loaded()

        if user_input is not None:
            change_root = bool(user_input.get(CONF_CHANGE_ROOT_PATH, False))
            manage_overrides = bool(user_input.get(CONF_MANAGE_OVERRIDES, False))
            self._draft_options = {
                CONF_MULTI_TAG_MODE: str(
                    user_input.get(CONF_MULTI_TAG_MODE, DEFAULT_MULTI_TAG_MODE.value)
                ),
                CONF_INCLUDE_MOTION_TAG: bool(
                    user_input.get(
                        CONF_INCLUDE_MOTION_TAG,
                        DEFAULT_INCLUDE_MOTION_TAG,
                    )
                ),
                CONF_CORRELATION_WINDOW_BEFORE: int(
                    user_input.get(
                        CONF_CORRELATION_WINDOW_BEFORE,
                        DEFAULT_CORRELATION_WINDOW_BEFORE,
                    )
                ),
                CONF_CORRELATION_WINDOW_AFTER: int(
                    user_input.get(
                        CONF_CORRELATION_WINDOW_AFTER,
                        DEFAULT_CORRELATION_WINDOW_AFTER,
                    )
                ),
                CONF_THUMBNAIL_EDGE_TOLERANCE_SECONDS: int(
                    user_input.get(
                        CONF_THUMBNAIL_EDGE_TOLERANCE_SECONDS,
                        DEFAULT_THUMBNAIL_EDGE_TOLERANCE_SECONDS,
                    )
                ),
                CONF_THUMBNAIL_WAIT_SECONDS: int(
                    user_input.get(
                        CONF_THUMBNAIL_WAIT_SECONDS,
                        DEFAULT_THUMBNAIL_WAIT_SECONDS,
                    )
                ),
            }
            if change_root:
                self._manage_overrides_after_browse = manage_overrides
                media_dirs = dict(getattr(self.hass.config, "media_dirs", None) or {})
                self._discovered_roots = await self.hass.async_add_executor_job(
                    discover_media_roots_sync,
                    media_dirs,
                )
                draft_exists = await self.hass.async_add_executor_job(
                    self._draft_root_path.is_dir
                )
                self._browse_dir = (
                    self._draft_root_path
                    if draft_exists
                    else (
                        self._discovered_roots[0].path
                        if len(self._discovered_roots) == 1
                        else None
                    )
                )
                if not self._discovered_roots and self._browse_dir is None:
                    return await self.async_step_manual_path()
                return await self.async_step_browse_folder()

            if manage_overrides:
                return await self.async_step_camera_overrides()
            return await self._async_persist_and_finish()

        int_selector = NumberSelector(
            NumberSelectorConfig(
                min=0,
                max=300,
                step=1,
                mode=NumberSelectorMode.BOX,
            )
        )
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_MULTI_TAG_MODE,
                    default=self._draft_options[CONF_MULTI_TAG_MODE],
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            MultiTagMode.ALL.value,
                            MultiTagMode.PRIORITY.value,
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                        translation_key=CONF_MULTI_TAG_MODE,
                    )
                ),
                vol.Required(
                    CONF_INCLUDE_MOTION_TAG,
                    default=self._draft_options[CONF_INCLUDE_MOTION_TAG],
                ): BooleanSelector(),
                vol.Required(
                    CONF_CORRELATION_WINDOW_BEFORE,
                    default=self._draft_options[CONF_CORRELATION_WINDOW_BEFORE],
                ): int_selector,
                vol.Required(
                    CONF_CORRELATION_WINDOW_AFTER,
                    default=self._draft_options[CONF_CORRELATION_WINDOW_AFTER],
                ): int_selector,
                vol.Required(
                    CONF_THUMBNAIL_EDGE_TOLERANCE_SECONDS,
                    default=self._draft_options[CONF_THUMBNAIL_EDGE_TOLERANCE_SECONDS],
                ): int_selector,
                vol.Required(
                    CONF_THUMBNAIL_WAIT_SECONDS,
                    default=self._draft_options[CONF_THUMBNAIL_WAIT_SECONDS],
                ): int_selector,
                vol.Optional(
                    CONF_CHANGE_ROOT_PATH,
                    default=False,
                ): BooleanSelector(),
                vol.Optional(
                    CONF_MANAGE_OVERRIDES,
                    default=False,
                ): BooleanSelector(),
            }
        )
        return self.async_show_form(
            step_id="init",
            data_schema=schema,
            description_placeholders={
                "current_root_path": str(self._draft_root_path),
            },
        )

    async def _async_apply_new_root_path(
        self,
        raw_path: str,
    ) -> tuple[ConfigFlowResult | None, str | None]:
        """Validate new root_path in Options Flow and advance or save."""
        resolved_path, error_key = await self.hass.async_add_executor_job(
            functools.partial(
                validate_root_path_sync,
                raw_path,
                config_dir=self.hass.config.config_dir,
            )
        )
        if error_key is not None or resolved_path is None:
            return None, error_key or "directory_not_found"

        other_uids = _active_claimed_unique_ids(
            self.hass,
            exclude_entry_id=self.config_entry.entry_id,
        )
        candidate_keys = await self.hass.async_add_executor_job(
            path_match_keys,
            resolved_path,
        )
        other_claimed_keys: set[str] = set()
        for uid in other_uids:
            other_claimed_keys |= await self.hass.async_add_executor_job(
                path_match_keys,
                uid,
            )
        if candidate_keys & other_claimed_keys:
            return None, "already_configured"

        self._draft_root_path = Path(resolved_path)
        if self._manage_overrides_after_browse:
            return await self.async_step_camera_overrides(), None
        return await self._async_persist_and_finish(), None

    async def async_step_browse_folder(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Interactive folder browser inside Options Flow."""
        await self._async_ensure_draft_loaded()
        errors: dict[str, str] = {}

        if user_input is not None:
            action = str(user_input.get(CONF_BROWSER_ACTION, ""))
            if action == _ACTION_MANUAL:
                return await self.async_step_manual_path()
            if action == _ACTION_ROOTS:
                self._browse_dir = None
            elif action.startswith(_ACTION_OPEN_PREFIX):
                target = Path(action.removeprefix(_ACTION_OPEN_PREFIX))
                allowed = await self.hass.async_add_executor_job(
                    _is_within_allowed_browser_roots_sync,
                    target,
                    self._discovered_roots,
                    self._draft_root_path,
                )
                if allowed:
                    self._browse_dir = target
                else:
                    errors[CONF_BROWSER_ACTION] = "protected_system_path"
            elif action.startswith(_ACTION_SELECT_PREFIX):
                selected = action.removeprefix(_ACTION_SELECT_PREFIX)
                allowed = await self.hass.async_add_executor_job(
                    _is_within_allowed_browser_roots_sync,
                    Path(selected),
                    self._discovered_roots,
                    self._draft_root_path,
                )
                if not allowed:
                    errors[CONF_BROWSER_ACTION] = "protected_system_path"
                else:
                    result, error_key = await self._async_apply_new_root_path(selected)
                    if result is not None:
                        return result
                    errors[CONF_BROWSER_ACTION] = error_key or "directory_not_found"

        select_options, default_val = await self.hass.async_add_executor_job(
            _build_browser_options_sync,
            self._browse_dir,
            self._discovered_roots,
        )
        current_label = (
            str(self._browse_dir)
            if self._browse_dir is not None
            else "Detected media drives"
        )
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_BROWSER_ACTION,
                    default=default_val,
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=select_options,
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
            }
        )
        return self.async_show_form(
            step_id="browse_folder",
            data_schema=schema,
            errors=errors,
            description_placeholders={"current_path": current_label},
        )

    async def async_step_manual_path(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Manual custom root_path entry inside Options Flow."""
        await self._async_ensure_draft_loaded()
        errors: dict[str, str] = {}
        suggested_path = str(self._browse_dir or self._draft_root_path)

        if user_input is not None:
            raw_path = str(user_input.get(CONF_ROOT_PATH, ""))
            suggested_path = raw_path
            result, error_key = await self._async_apply_new_root_path(raw_path)
            if result is not None:
                return result
            errors[CONF_ROOT_PATH] = error_key or "directory_not_found"

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_ROOT_PATH,
                    default=suggested_path,
                ): TextSelector(),
            }
        )
        return self.async_show_form(
            step_id="manual_path",
            data_schema=schema,
            errors=errors,
        )

    async def async_step_camera_overrides(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Show menu for adding/editing, removing, or saving camera overrides."""
        del user_input
        await self._async_ensure_draft_loaded()
        menu_options = ["upsert_override"]
        if self._draft_overrides:
            menu_options.append("remove_override")
        menu_options.append("save_overrides")
        return self.async_show_menu(
            step_id="camera_overrides",
            menu_options=menu_options,
        )

    async def async_step_upsert_override(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Add or update a per-camera or per-folder override rule."""
        await self._async_ensure_draft_loaded()
        errors: dict[str, str] = {}

        if user_input is not None:
            camera_key = str(user_input.get(CONF_CAMERA_KEY, "")).strip()
            raw_regex = str(user_input.get(CONF_OVERRIDE_CUSTOM_REGEX, "")).strip()

            if not camera_key:
                errors[CONF_CAMERA_KEY] = "camera_key_required"
            if raw_regex:
                if len(raw_regex) > MAX_CUSTOM_REGEX_LENGTH:
                    errors[CONF_OVERRIDE_CUSTOM_REGEX] = "invalid_regex"
                else:
                    try:
                        re.compile(raw_regex)
                    except re.error:
                        errors[CONF_OVERRIDE_CUSTOM_REGEX] = "invalid_regex"

            if not errors:
                override = CameraOverride.from_dict(
                    {
                        CONF_OVERRIDE_DEVICE_ID: user_input.get(
                            CONF_OVERRIDE_DEVICE_ID
                        ),
                        CONF_OVERRIDE_IGNORED: user_input.get(
                            CONF_OVERRIDE_IGNORED, False
                        ),
                        CONF_OVERRIDE_EXCLUDED_ENTITIES: user_input.get(
                            CONF_OVERRIDE_EXCLUDED_ENTITIES, []
                        ),
                        CONF_OVERRIDE_CUSTOM_REGEX: raw_regex or None,
                    }
                )
                self._draft_overrides[camera_key] = override.to_dict()
                return await self.async_step_camera_overrides()

        schema = vol.Schema(
            {
                vol.Required(CONF_CAMERA_KEY, default=""): TextSelector(),
                vol.Optional(CONF_OVERRIDE_DEVICE_ID): DeviceSelector(),
                vol.Optional(CONF_OVERRIDE_IGNORED, default=False): BooleanSelector(),
                vol.Optional(
                    CONF_OVERRIDE_EXCLUDED_ENTITIES, default=[]
                ): EntitySelector(
                    EntitySelectorConfig(
                        domain=["binary_sensor", "event"],
                        multiple=True,
                    )
                ),
                vol.Optional(CONF_OVERRIDE_CUSTOM_REGEX, default=""): TextSelector(),
            }
        )
        return self.async_show_form(
            step_id="upsert_override",
            data_schema=schema,
            errors=errors,
        )

    async def async_step_remove_override(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Remove an existing per-camera override key."""
        await self._async_ensure_draft_loaded()
        if not self._draft_overrides:
            return await self.async_step_camera_overrides()

        if user_input is not None:
            key_to_remove = str(user_input.get(CONF_CAMERA_KEY, ""))
            self._draft_overrides.pop(key_to_remove, None)
            return await self.async_step_camera_overrides()

        keys = sorted(self._draft_overrides.keys())
        schema = vol.Schema(
            {
                vol.Required(CONF_CAMERA_KEY, default=keys[0]): SelectSelector(
                    SelectSelectorConfig(
                        options=keys,
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
            }
        )
        return self.async_show_form(
            step_id="remove_override",
            data_schema=schema,
        )

    async def async_step_save_overrides(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Persist draft options and camera_overrides into ftp_media_tagger.yaml."""
        del user_input
        await self._async_ensure_draft_loaded()
        return await self._async_persist_and_finish()
