"""UI Config Flow and Options Flow for FTP Media Tagger."""

from __future__ import annotations

import importlib
import os
import re
from pathlib import Path
from typing import Any

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    BooleanSelector,
    DeviceSelector,
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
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
    DEFAULT_ROOT_PATH,
    DOMAIN,
    MultiTagMode,
)
from .models import CameraOverride, IntegrationOptions
from .parser import MAX_CUSTOM_REGEX_LENGTH

CONF_MANAGE_OVERRIDES = "manage_camera_overrides"
CONF_CAMERA_KEY = "camera_key"


def _load_schema_module() -> Any:
    """Load probatio on HA 2026.12+ and fall back to voluptuous on older HA."""
    try:
        return importlib.import_module("probatio")
    except ImportError:
        return importlib.import_module("voluptuous")


vol: Any = _load_schema_module()


def validate_root_path_sync(raw_path: str) -> tuple[str | None, str | None]:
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
    if not os.access(resolved, os.R_OK | os.W_OK | os.X_OK):
        return None, "permission_denied"

    return str(resolved), None


class FtpMediaTaggerConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a zero-boilerplate UI config flow for FTP Media Tagger."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: ConfigEntry,
    ) -> FtpMediaTaggerOptionsFlow:
        """Create the Options Flow handler for this config entry."""
        del config_entry
        return FtpMediaTaggerOptionsFlow()

    async def async_step_user(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Handle the single-step root_path setup."""
        errors: dict[str, str] = {}
        suggested_path = DEFAULT_ROOT_PATH

        if user_input is not None:
            raw_path = str(user_input.get(CONF_ROOT_PATH, ""))
            suggested_path = raw_path
            resolved_path, error_key = await self.hass.async_add_executor_job(
                validate_root_path_sync,
                raw_path,
            )
            if error_key is not None or resolved_path is None:
                errors[CONF_ROOT_PATH] = error_key or "directory_not_found"
            else:
                await self.async_set_unique_id(resolved_path)
                self._abort_if_unique_id_configured()
                folder_label = Path(resolved_path).name or resolved_path
                return self.async_create_entry(
                    title=f"FTP Media Tagger ({folder_label})",
                    data={CONF_ROOT_PATH: resolved_path},
                )

        schema = vol.Schema(
            {
                vol.Required(CONF_ROOT_PATH, default=suggested_path): TextSelector(),
            }
        )
        return self.async_show_form(
            step_id="user",
            data_schema=schema,
            errors=errors,
        )


class FtpMediaTaggerOptionsFlow(OptionsFlow):
    """Configure tagging, correlation windows, and per-camera overrides."""

    def __init__(self) -> None:
        """Initialize draft session state for multi-step override editing."""
        self._draft_options: dict[str, Any] = {}
        self._draft_overrides: dict[str, dict[str, Any]] = {}
        self._initialized = False

    def _ensure_draft_loaded(self) -> None:
        """Populate draft options centrally via IntegrationOptions.from_mapping."""
        if self._initialized:
            return
        current = IntegrationOptions.from_mapping(
            self.config_entry.data,
            self.config_entry.options,
        )
        self._draft_options = {
            CONF_MULTI_TAG_MODE: current.multi_tag_mode.value,
            CONF_INCLUDE_MOTION_TAG: current.include_motion_tag,
            CONF_CORRELATION_WINDOW_BEFORE: current.correlation_window_before,
            CONF_CORRELATION_WINDOW_AFTER: current.correlation_window_after,
            CONF_THUMBNAIL_EDGE_TOLERANCE_SECONDS: (
                current.thumbnail_edge_tolerance_seconds
            ),
            CONF_THUMBNAIL_WAIT_SECONDS: current.thumbnail_wait_seconds,
        }
        self._draft_overrides = {
            key: override.to_dict()
            for key, override in current.camera_overrides.items()
        }
        self._initialized = True

    def _build_final_options_payload(self) -> dict[str, Any]:
        """Combine global settings and camera_overrides for persistence."""
        return {
            **self._draft_options,
            CONF_CAMERA_OVERRIDES: dict(self._draft_overrides),
        }

    async def async_step_init(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Edit global tagging and timing windows or enter override manager."""
        self._ensure_draft_loaded()

        if user_input is not None:
            manage_overrides = bool(user_input.get(CONF_MANAGE_OVERRIDES, False))
            self._draft_options = {
                CONF_MULTI_TAG_MODE: str(
                    MultiTagMode(user_input[CONF_MULTI_TAG_MODE]).value
                ),
                CONF_INCLUDE_MOTION_TAG: bool(user_input[CONF_INCLUDE_MOTION_TAG]),
                CONF_CORRELATION_WINDOW_BEFORE: int(
                    user_input[CONF_CORRELATION_WINDOW_BEFORE]
                ),
                CONF_CORRELATION_WINDOW_AFTER: int(
                    user_input[CONF_CORRELATION_WINDOW_AFTER]
                ),
                CONF_THUMBNAIL_EDGE_TOLERANCE_SECONDS: int(
                    user_input[CONF_THUMBNAIL_EDGE_TOLERANCE_SECONDS]
                ),
                CONF_THUMBNAIL_WAIT_SECONDS: int(
                    user_input[CONF_THUMBNAIL_WAIT_SECONDS]
                ),
            }
            if manage_overrides:
                return await self.async_step_camera_overrides()
            return self.async_create_entry(
                title="",
                data=self._build_final_options_payload(),
            )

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
                    CONF_MANAGE_OVERRIDES,
                    default=False,
                ): BooleanSelector(),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)

    async def async_step_camera_overrides(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Show menu for adding/editing, removing, or saving camera overrides."""
        del user_input
        self._ensure_draft_loaded()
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
        self._ensure_draft_loaded()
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
        self._ensure_draft_loaded()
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
        """Persist draft global options and updated camera_overrides."""
        del user_input
        self._ensure_draft_loaded()
        return self.async_create_entry(
            title="",
            data=self._build_final_options_payload(),
        )
