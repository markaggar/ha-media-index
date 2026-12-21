"""Config flow for Media Index integration."""
import logging
import os
import time
from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import selector

from .const import (
    DOMAIN,
    CONF_BASE_FOLDER,
    CONF_MEDIA_SOURCE_URI,
    CONF_WATCHED_FOLDERS,
    CONF_SCAN_ON_STARTUP,
    CONF_SCAN_SCHEDULE,
    CONF_EXTRACT_EXIF,
    CONF_GEOCODE_ENABLED,
    CONF_GEOCODE_PRECISION,
    CONF_GEOCODE_NATIVE_LANGUAGE,
    CONF_MAX_STARTUP_TIME,
    CONF_CONCURRENT_SCANS,
    CONF_BATCH_SIZE,
    CONF_CACHE_MAX_AGE,
    CONF_AUTO_INSTALL_LIBMEDIAINFO,
    CONF_SCAN_WITHOUT_LIBMEDIAINFO,
    CONF_AUTO_BURST_INDEX,
    CONF_BURST_TIME_WINDOW_SECONDS,
    CONF_BURST_LOCATION_TOLERANCE_METERS,
    CONF_BURST_AUTO_INDEX_INTERVAL_HOURS,
    CONF_BURST_INDEX_AFTER_SCAN,
    CONF_AUTO_CLEANUP,
    CONF_CLEANUP_SCHEDULE,
    CONF_CLEANUP_TIME,
    CONF_MOVE_MODE,
    CONF_SPOOL_FOLDER,
    CONF_SPOOL_POLL_INTERVAL,
    CONF_SPOOL_MAX_PENDING,
    CONF_SPOOL_PENDING_TIMEOUT_HOURS,
    DEFAULT_BASE_FOLDER,
    DEFAULT_SCAN_ON_STARTUP,
    DEFAULT_SCAN_SCHEDULE,
    DEFAULT_EXTRACT_EXIF,
    DEFAULT_GEOCODE_ENABLED,
    DEFAULT_GEOCODE_PRECISION,
    DEFAULT_GEOCODE_NATIVE_LANGUAGE,
    DEFAULT_MAX_STARTUP_TIME,
    DEFAULT_CONCURRENT_SCANS,
    DEFAULT_BATCH_SIZE,
    DEFAULT_CACHE_MAX_AGE,
    DEFAULT_AUTO_INSTALL_LIBMEDIAINFO,
    DEFAULT_SCAN_WITHOUT_LIBMEDIAINFO,
    DEFAULT_AUTO_BURST_INDEX,
    DEFAULT_BURST_TIME_WINDOW_SECONDS,
    DEFAULT_BURST_LOCATION_TOLERANCE_METERS,
    DEFAULT_BURST_AUTO_INDEX_INTERVAL_HOURS,
    DEFAULT_BURST_INDEX_AFTER_SCAN,
    DEFAULT_AUTO_CLEANUP,
    DEFAULT_CLEANUP_SCHEDULE,
    DEFAULT_CLEANUP_TIME,
    DEFAULT_MOVE_MODE,
    DEFAULT_SPOOL_POLL_INTERVAL,
    DEFAULT_SPOOL_MAX_PENDING,
    DEFAULT_SPOOL_PENDING_TIMEOUT_HOURS,
    MOVE_MODE_SPOOL,
    MOVE_MODES,
    SCAN_SCHEDULES,
    CLEANUP_SCHEDULES,
)
from .file_mover import prepare_spool_root, spool_instance_dir_name
from .cache_manager import CacheManager


_LOGGER = logging.getLogger(__name__)


def _sanitize_title(text: str) -> str:
    """Sanitize title to ASCII-safe characters to prevent encoding errors.
    
    Python 3.13+ can have issues with non-ASCII characters in config entries
    when HA's config panel tries to save data using ASCII codec.
    """
    from .const import sanitize_unicode_to_ascii
    result = sanitize_unicode_to_ascii(text)
    # Use default fallback if sanitization returned empty (non-decomposable Unicode)
    return result if result else "Media Index"


def _validate_spool_folder(spool_folder: str, base_folder: str, entry_id: str) -> None:
    """Validate and prepare a spool folder (raises ValueError/OSError on failure)."""
    base_real = os.path.realpath(base_folder)
    spool_real = os.path.realpath(spool_folder)
    base_prefix = base_real.rstrip(os.sep) + os.sep
    if spool_real == base_real or spool_real.startswith(base_prefix):
        raise ValueError("spool_folder must not be inside base_folder")
    prepare_spool_root(spool_folder, spool_instance_dir_name(entry_id, base_folder))


class MediaIndexConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Media Index."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle the initial step."""
        errors: dict[str, str] = {}

        if user_input is not None:
            # Validate base folder exists
            base_folder = user_input[CONF_BASE_FOLDER]

            if not await self.hass.async_add_executor_job(os.path.isdir, base_folder):
                errors["base"] = "folder_not_found"
            else:
                # Parse watched folders from comma-separated string
                watched_folders_str = user_input.get(CONF_WATCHED_FOLDERS, "")
                if isinstance(watched_folders_str, str):
                    watched_folders = [f.strip() for f in watched_folders_str.split(",") if f.strip()]
                else:
                    watched_folders = watched_folders_str
                
                user_input[CONF_WATCHED_FOLDERS] = watched_folders

                # Create entry
                await self.async_set_unique_id(f"media_index_{base_folder}")
                self._abort_if_unique_id_configured()

                # Sanitize title to prevent Unicode encoding errors in Python 3.13+
                safe_title = _sanitize_title(f"Media Index ({base_folder})")

                return self.async_create_entry(
                    title=safe_title,
                    data=user_input,
                )

        # Show form
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_BASE_FOLDER, default=DEFAULT_BASE_FOLDER
                    ): str,
                    vol.Optional(
                        CONF_MEDIA_SOURCE_URI, default=""
                    ): str,
                    vol.Optional(
                        CONF_WATCHED_FOLDERS, default=""
                    ): str,
                    vol.Optional(
                        CONF_SCAN_ON_STARTUP, default=DEFAULT_SCAN_ON_STARTUP
                    ): bool,
                    vol.Optional(
                        CONF_SCAN_SCHEDULE, default=DEFAULT_SCAN_SCHEDULE
                    ): selector.SelectSelector({"options": SCAN_SCHEDULES}),
                    vol.Optional(
                        CONF_EXTRACT_EXIF, default=DEFAULT_EXTRACT_EXIF
                    ): bool,
                    vol.Optional(
                        CONF_GEOCODE_ENABLED, default=DEFAULT_GEOCODE_ENABLED
                    ): bool,
                    vol.Optional(
                        CONF_GEOCODE_PRECISION, default=DEFAULT_GEOCODE_PRECISION
                    ): vol.All(vol.Coerce(int), vol.Range(min=2, max=6)),
                    vol.Optional(
                        CONF_GEOCODE_NATIVE_LANGUAGE, default=DEFAULT_GEOCODE_NATIVE_LANGUAGE
                    ): bool,
                    vol.Optional(
                        CONF_MAX_STARTUP_TIME, default=DEFAULT_MAX_STARTUP_TIME
                    ): vol.All(vol.Coerce(int), vol.Range(min=5, max=300)),
                    vol.Optional(
                        CONF_CONCURRENT_SCANS, default=DEFAULT_CONCURRENT_SCANS
                    ): vol.All(vol.Coerce(int), vol.Range(min=1, max=10)),
                    vol.Optional(
                        CONF_AUTO_INSTALL_LIBMEDIAINFO, default=DEFAULT_AUTO_INSTALL_LIBMEDIAINFO
                    ): bool,
                    vol.Optional(
                        CONF_SCAN_WITHOUT_LIBMEDIAINFO, default=DEFAULT_SCAN_WITHOUT_LIBMEDIAINFO
                    ): bool,
                    vol.Optional(
                        CONF_BATCH_SIZE, default=DEFAULT_BATCH_SIZE
                    ): vol.All(vol.Coerce(int), vol.Range(min=10, max=1000)),
                    vol.Optional(
                        CONF_CACHE_MAX_AGE, default=DEFAULT_CACHE_MAX_AGE
                    ): vol.All(vol.Coerce(int), vol.Range(min=1, max=365)),
                    vol.Optional(
                        CONF_AUTO_BURST_INDEX, default=DEFAULT_AUTO_BURST_INDEX
                    ): bool,
                    vol.Optional(
                        CONF_BURST_TIME_WINDOW_SECONDS, default=DEFAULT_BURST_TIME_WINDOW_SECONDS
                    ): vol.All(vol.Coerce(int), vol.Range(min=1, max=300)),
                    vol.Optional(
                        CONF_BURST_LOCATION_TOLERANCE_METERS, default=DEFAULT_BURST_LOCATION_TOLERANCE_METERS
                    ): vol.All(vol.Coerce(int), vol.Range(min=0, max=1000)),
                    vol.Optional(
                        CONF_BURST_AUTO_INDEX_INTERVAL_HOURS, default=DEFAULT_BURST_AUTO_INDEX_INTERVAL_HOURS
                    ): vol.All(vol.Coerce(int), vol.Range(min=1, max=168)),
                    vol.Optional(
                        CONF_BURST_INDEX_AFTER_SCAN, default=DEFAULT_BURST_INDEX_AFTER_SCAN
                    ): bool,
                    vol.Optional(
                        CONF_AUTO_CLEANUP, default=DEFAULT_AUTO_CLEANUP
                    ): bool,
                    vol.Optional(
                        CONF_CLEANUP_SCHEDULE, default=DEFAULT_CLEANUP_SCHEDULE
                    ): selector.SelectSelector({"options": CLEANUP_SCHEDULES}),
                    vol.Optional(
                        CONF_CLEANUP_TIME, default=DEFAULT_CLEANUP_TIME
                    ): str,
                }
            ),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Get the options flow for this handler."""
        return MediaIndexOptionsFlow()


class MediaIndexOptionsFlow(config_entries.OptionsFlow):
    """Handle options flow for Media Index."""

    async def _count_outstanding_moves(self) -> int | None:
        """Count request rows still awaiting a helper outcome.

        Uses the loaded instance's cache manager when available. When the
        integration failed to load (e.g. the spool share is unavailable, which
        is exactly when the user needs to fix these options) the per-entry
        database is opened directly, so the check cannot deadlock the repair.
        The pending-timeout policy is applied to the cutoff: with no running
        reconciler (failed setup) a request older than spool_pending_timeout_hours
        stops counting, otherwise a decommissioned helper would block the change
        for ever. Returns None only when the database itself cannot be read.
        """
        timeout_hours = self.config_entry.options.get(
            CONF_SPOOL_PENDING_TIMEOUT_HOURS,
            self.config_entry.data.get(
                CONF_SPOOL_PENDING_TIMEOUT_HOURS, DEFAULT_SPOOL_PENDING_TIMEOUT_HOURS
            ),
        )
        try:
            active_since = int(time.time() - float(timeout_hours) * 3600)
        except (TypeError, ValueError):
            active_since = int(
                time.time() - float(DEFAULT_SPOOL_PENDING_TIMEOUT_HOURS) * 3600
            )
        instance = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id) or {}
        cache_manager = instance.get("cache_manager")
        temporary = None
        if cache_manager is None:
            db_path = os.path.join(
                self.hass.config.path(".storage"),
                f"media_index_{self.config_entry.entry_id}.db",
            )
            if not os.path.exists(db_path):
                return 0  # never set up: no request can be outstanding
            temporary = CacheManager(db_path)
            try:
                await temporary.async_setup()
            except Exception as err:  # noqa: BLE001 - reported on the form
                _LOGGER.warning("Could not open move history database: %s", err)
                try:
                    await temporary.close()
                except Exception:  # noqa: BLE001
                    pass
                return None
            cache_manager = temporary
        try:
            return await cache_manager.count_outstanding_moves(active_since=active_since)
        except Exception as err:  # noqa: BLE001 - reported on the form
            _LOGGER.warning("Could not check outstanding moves: %s", err)
            return None
        finally:
            if temporary is not None:
                try:
                    await temporary.close()
                except Exception:  # noqa: BLE001
                    pass

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Manage the options."""
        errors: dict[str, str] = {}
        if user_input is not None:
            # Parse watched folders from comma-separated string
            watched_folders_str = user_input.get(CONF_WATCHED_FOLDERS, "")
            if isinstance(watched_folders_str, str):
                watched_folders = [f.strip() for f in watched_folders_str.split(",") if f.strip()]
            else:
                watched_folders = watched_folders_str
            
            user_input[CONF_WATCHED_FOLDERS] = watched_folders

            # Validate file move settings
            move_mode = user_input.get(CONF_MOVE_MODE, DEFAULT_MOVE_MODE)
            spool_folder = (user_input.get(CONF_SPOOL_FOLDER) or "").strip()
            user_input[CONF_SPOOL_FOLDER] = spool_folder

            saved_move_mode = self.config_entry.options.get(
                CONF_MOVE_MODE, self.config_entry.data.get(CONF_MOVE_MODE, DEFAULT_MOVE_MODE)
            )
            saved_spool_folder = self.config_entry.options.get(
                CONF_SPOOL_FOLDER, self.config_entry.data.get(CONF_SPOOL_FOLDER, "")
            )
            backend_changed = move_mode != saved_move_mode or (
                move_mode == MOVE_MODE_SPOOL and spool_folder != saved_spool_folder
            )
            if backend_changed:
                # Switching backends or relocating the spool while requests are in
                # flight would strand them (no reconciler / results left behind).
                field = CONF_SPOOL_FOLDER if move_mode == saved_move_mode else CONF_MOVE_MODE
                outstanding = await self._count_outstanding_moves()
                if outstanding is None:
                    errors[field] = "move_status_unavailable"
                elif outstanding:
                    errors[field] = "move_settings_busy"

            if move_mode == MOVE_MODE_SPOOL and CONF_SPOOL_FOLDER not in errors:
                if not spool_folder:
                    errors[CONF_SPOOL_FOLDER] = "spool_folder_required"
                else:
                    base_folder = self.config_entry.data.get(
                        CONF_BASE_FOLDER, DEFAULT_BASE_FOLDER
                    )
                    try:
                        await self.hass.async_add_executor_job(
                            _validate_spool_folder,
                            spool_folder,
                            base_folder,
                            self.config_entry.entry_id,
                        )
                    except Exception as err:  # noqa: BLE001 - reported on the form
                        _LOGGER.warning(
                            "Spool folder validation failed for %s: %s", spool_folder, err
                        )
                        errors[CONF_SPOOL_FOLDER] = "spool_folder_not_writable"

            if not errors and backend_changed:
                # Re-check under the instance's operation lock: a service that was
                # publishing to the old spool while the folder was validated would
                # otherwise leave its request stranded after the reload.
                instance = (
                    self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id) or {}
                )
                lock = getattr(instance.get("mover"), "operation_lock", None)
                if lock is not None:
                    async with lock:
                        outstanding = await self._count_outstanding_moves()
                    if outstanding is None:
                        errors[field] = "move_status_unavailable"
                    elif outstanding:
                        errors[field] = "move_settings_busy"

            if not errors:
                # Update config entry options
                return self.async_create_entry(title="", data=user_input)

        # Get current values (options take precedence over data)
        current_media_source_uri = self.config_entry.options.get(
            CONF_MEDIA_SOURCE_URI,
            self.config_entry.data.get(CONF_MEDIA_SOURCE_URI, ""),
        )
        current_watched = self.config_entry.options.get(
            CONF_WATCHED_FOLDERS,
            self.config_entry.data.get(CONF_WATCHED_FOLDERS, []),
        )
        # Convert list to comma-separated string for display
        if isinstance(current_watched, list):
            current_watched_str = ", ".join(current_watched)
        else:
            current_watched_str = current_watched

        current_schedule = self.config_entry.options.get(
            CONF_SCAN_SCHEDULE,
            self.config_entry.data.get(CONF_SCAN_SCHEDULE, DEFAULT_SCAN_SCHEDULE),
        )
        current_exif = self.config_entry.options.get(
            CONF_EXTRACT_EXIF,
            self.config_entry.data.get(CONF_EXTRACT_EXIF, DEFAULT_EXTRACT_EXIF),
        )
        current_geocode = self.config_entry.options.get(
            CONF_GEOCODE_ENABLED,
            self.config_entry.data.get(CONF_GEOCODE_ENABLED, DEFAULT_GEOCODE_ENABLED),
        )
        current_precision = self.config_entry.options.get(
            CONF_GEOCODE_PRECISION,
            self.config_entry.data.get(CONF_GEOCODE_PRECISION, DEFAULT_GEOCODE_PRECISION),
        )
        current_native_language = self.config_entry.options.get(
            CONF_GEOCODE_NATIVE_LANGUAGE,
            self.config_entry.data.get(CONF_GEOCODE_NATIVE_LANGUAGE, DEFAULT_GEOCODE_NATIVE_LANGUAGE),
        )
        current_max_startup = self.config_entry.options.get(
            CONF_MAX_STARTUP_TIME,
            self.config_entry.data.get(CONF_MAX_STARTUP_TIME, DEFAULT_MAX_STARTUP_TIME),
        )
        current_concurrent = self.config_entry.options.get(
            CONF_CONCURRENT_SCANS,
            self.config_entry.data.get(CONF_CONCURRENT_SCANS, DEFAULT_CONCURRENT_SCANS),
        )
        current_batch = self.config_entry.options.get(
            CONF_BATCH_SIZE,
            self.config_entry.data.get(CONF_BATCH_SIZE, DEFAULT_BATCH_SIZE),
        )
        current_cache_age = self.config_entry.options.get(
            CONF_CACHE_MAX_AGE,
            self.config_entry.data.get(CONF_CACHE_MAX_AGE, DEFAULT_CACHE_MAX_AGE),
        )
        current_auto_install = self.config_entry.options.get(
            CONF_AUTO_INSTALL_LIBMEDIAINFO,
            self.config_entry.data.get(CONF_AUTO_INSTALL_LIBMEDIAINFO, DEFAULT_AUTO_INSTALL_LIBMEDIAINFO),
        )
        current_scan_without_libmediainfo = self.config_entry.options.get(
            CONF_SCAN_WITHOUT_LIBMEDIAINFO,
            self.config_entry.data.get(CONF_SCAN_WITHOUT_LIBMEDIAINFO, DEFAULT_SCAN_WITHOUT_LIBMEDIAINFO),
        )
        current_scan_on_startup = self.config_entry.options.get(
            CONF_SCAN_ON_STARTUP,
            self.config_entry.data.get(CONF_SCAN_ON_STARTUP, DEFAULT_SCAN_ON_STARTUP),
        )
        current_auto_burst_index = self.config_entry.options.get(
            CONF_AUTO_BURST_INDEX,
            self.config_entry.data.get(CONF_AUTO_BURST_INDEX, DEFAULT_AUTO_BURST_INDEX),
        )
        current_burst_time_window = self.config_entry.options.get(
            CONF_BURST_TIME_WINDOW_SECONDS,
            self.config_entry.data.get(CONF_BURST_TIME_WINDOW_SECONDS, DEFAULT_BURST_TIME_WINDOW_SECONDS),
        )
        current_burst_location_tolerance = self.config_entry.options.get(
            CONF_BURST_LOCATION_TOLERANCE_METERS,
            self.config_entry.data.get(CONF_BURST_LOCATION_TOLERANCE_METERS, DEFAULT_BURST_LOCATION_TOLERANCE_METERS),
        )
        current_burst_interval_hours = self.config_entry.options.get(
            CONF_BURST_AUTO_INDEX_INTERVAL_HOURS,
            self.config_entry.data.get(CONF_BURST_AUTO_INDEX_INTERVAL_HOURS, DEFAULT_BURST_AUTO_INDEX_INTERVAL_HOURS),
        )
        current_burst_index_after_scan = self.config_entry.options.get(
            CONF_BURST_INDEX_AFTER_SCAN,
            self.config_entry.data.get(CONF_BURST_INDEX_AFTER_SCAN, DEFAULT_BURST_INDEX_AFTER_SCAN),
        )
        current_auto_cleanup = self.config_entry.options.get(
            CONF_AUTO_CLEANUP,
            self.config_entry.data.get(CONF_AUTO_CLEANUP, DEFAULT_AUTO_CLEANUP),
        )
        current_cleanup_schedule = self.config_entry.options.get(
            CONF_CLEANUP_SCHEDULE,
            self.config_entry.data.get(CONF_CLEANUP_SCHEDULE, DEFAULT_CLEANUP_SCHEDULE),
        )
        current_cleanup_time = self.config_entry.options.get(
            CONF_CLEANUP_TIME,
            self.config_entry.data.get(CONF_CLEANUP_TIME, DEFAULT_CLEANUP_TIME),
        )
        current_move_mode = self.config_entry.options.get(
            CONF_MOVE_MODE,
            self.config_entry.data.get(CONF_MOVE_MODE, DEFAULT_MOVE_MODE),
        )
        current_spool_folder = self.config_entry.options.get(
            CONF_SPOOL_FOLDER,
            self.config_entry.data.get(CONF_SPOOL_FOLDER, ""),
        )
        current_spool_poll_interval = self.config_entry.options.get(
            CONF_SPOOL_POLL_INTERVAL,
            self.config_entry.data.get(CONF_SPOOL_POLL_INTERVAL, DEFAULT_SPOOL_POLL_INTERVAL),
        )
        current_spool_max_pending = self.config_entry.options.get(
            CONF_SPOOL_MAX_PENDING,
            self.config_entry.data.get(CONF_SPOOL_MAX_PENDING, DEFAULT_SPOOL_MAX_PENDING),
        )
        current_spool_timeout_hours = self.config_entry.options.get(
            CONF_SPOOL_PENDING_TIMEOUT_HOURS,
            self.config_entry.data.get(
                CONF_SPOOL_PENDING_TIMEOUT_HOURS, DEFAULT_SPOOL_PENDING_TIMEOUT_HOURS
            ),
        )
        # Preserve every submitted field when re-showing the form after a validation
        # error, so edits to other options are not lost while correcting a field.
        if user_input is not None:
            current_media_source_uri = user_input.get(
                CONF_MEDIA_SOURCE_URI, current_media_source_uri
            )
            submitted_watched = user_input.get(CONF_WATCHED_FOLDERS, current_watched)
            if isinstance(submitted_watched, list):
                current_watched_str = ", ".join(submitted_watched)
            else:
                current_watched_str = submitted_watched
            current_schedule = user_input.get(CONF_SCAN_SCHEDULE, current_schedule)
            current_exif = user_input.get(CONF_EXTRACT_EXIF, current_exif)
            current_geocode = user_input.get(CONF_GEOCODE_ENABLED, current_geocode)
            current_precision = user_input.get(CONF_GEOCODE_PRECISION, current_precision)
            current_native_language = user_input.get(
                CONF_GEOCODE_NATIVE_LANGUAGE, current_native_language
            )
            current_max_startup = user_input.get(CONF_MAX_STARTUP_TIME, current_max_startup)
            current_concurrent = user_input.get(CONF_CONCURRENT_SCANS, current_concurrent)
            current_batch = user_input.get(CONF_BATCH_SIZE, current_batch)
            current_cache_age = user_input.get(CONF_CACHE_MAX_AGE, current_cache_age)
            current_auto_install = user_input.get(
                CONF_AUTO_INSTALL_LIBMEDIAINFO, current_auto_install
            )
            current_scan_without_libmediainfo = user_input.get(
                CONF_SCAN_WITHOUT_LIBMEDIAINFO, current_scan_without_libmediainfo
            )
            current_scan_on_startup = user_input.get(CONF_SCAN_ON_STARTUP, current_scan_on_startup)
            current_auto_burst_index = user_input.get(
                CONF_AUTO_BURST_INDEX, current_auto_burst_index
            )
            current_burst_time_window = user_input.get(
                CONF_BURST_TIME_WINDOW_SECONDS, current_burst_time_window
            )
            current_burst_location_tolerance = user_input.get(
                CONF_BURST_LOCATION_TOLERANCE_METERS, current_burst_location_tolerance
            )
            current_burst_interval_hours = user_input.get(
                CONF_BURST_AUTO_INDEX_INTERVAL_HOURS, current_burst_interval_hours
            )
            current_burst_index_after_scan = user_input.get(
                CONF_BURST_INDEX_AFTER_SCAN, current_burst_index_after_scan
            )
            current_auto_cleanup = user_input.get(CONF_AUTO_CLEANUP, current_auto_cleanup)
            current_cleanup_schedule = user_input.get(
                CONF_CLEANUP_SCHEDULE, current_cleanup_schedule
            )
            current_cleanup_time = user_input.get(CONF_CLEANUP_TIME, current_cleanup_time)
            current_move_mode = user_input.get(CONF_MOVE_MODE, current_move_mode)
            current_spool_folder = user_input.get(CONF_SPOOL_FOLDER, current_spool_folder)
            current_spool_poll_interval = user_input.get(
                CONF_SPOOL_POLL_INTERVAL, current_spool_poll_interval
            )
            current_spool_max_pending = user_input.get(
                CONF_SPOOL_MAX_PENDING, current_spool_max_pending
            )
            current_spool_timeout_hours = user_input.get(
                CONF_SPOOL_PENDING_TIMEOUT_HOURS, current_spool_timeout_hours
            )

        return self.async_show_form(
            step_id="init",
            errors=errors,
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_MEDIA_SOURCE_URI, default=current_media_source_uri
                    ): str,
                    vol.Optional(
                        CONF_WATCHED_FOLDERS, default=current_watched_str
                    ): str,
                    vol.Optional(
                        CONF_SCAN_SCHEDULE, default=current_schedule
                    ): selector.SelectSelector({"options": SCAN_SCHEDULES}),
                    vol.Optional(
                        CONF_EXTRACT_EXIF, default=current_exif
                    ): bool,
                    vol.Optional(
                        CONF_GEOCODE_ENABLED, default=current_geocode
                    ): bool,
                    vol.Optional(
                        CONF_GEOCODE_PRECISION, default=current_precision
                    ): vol.All(vol.Coerce(int), vol.Range(min=2, max=6)),
                    vol.Optional(
                        CONF_GEOCODE_NATIVE_LANGUAGE, default=current_native_language
                    ): bool,
                    vol.Optional(
                        CONF_MAX_STARTUP_TIME, default=current_max_startup
                    ): vol.All(vol.Coerce(int), vol.Range(min=5, max=300)),
                    vol.Optional(
                        CONF_CONCURRENT_SCANS, default=current_concurrent
                    ): vol.All(vol.Coerce(int), vol.Range(min=1, max=10)),
                    vol.Optional(
                        CONF_BATCH_SIZE, default=current_batch
                    ): vol.All(vol.Coerce(int), vol.Range(min=10, max=1000)),
                    vol.Optional(
                        CONF_CACHE_MAX_AGE, default=current_cache_age
                    ): vol.All(vol.Coerce(int), vol.Range(min=1, max=365)),
                    vol.Optional(
                        CONF_AUTO_INSTALL_LIBMEDIAINFO, default=current_auto_install
                    ): bool,
                    vol.Optional(
                        CONF_SCAN_WITHOUT_LIBMEDIAINFO, default=current_scan_without_libmediainfo
                    ): bool,
                    vol.Optional(
                        CONF_SCAN_ON_STARTUP, default=current_scan_on_startup
                    ): bool,
                    vol.Optional(
                        CONF_AUTO_BURST_INDEX, default=current_auto_burst_index
                    ): bool,
                    vol.Optional(
                        CONF_BURST_TIME_WINDOW_SECONDS, default=current_burst_time_window
                    ): vol.All(vol.Coerce(int), vol.Range(min=1, max=300)),
                    vol.Optional(
                        CONF_BURST_LOCATION_TOLERANCE_METERS,
                        default=max(0, current_burst_location_tolerance)
                    ): vol.All(vol.Coerce(int), vol.Range(min=0, max=1000)),
                    vol.Optional(
                        CONF_BURST_AUTO_INDEX_INTERVAL_HOURS, default=current_burst_interval_hours
                    ): vol.All(vol.Coerce(int), vol.Range(min=1, max=168)),
                    vol.Optional(
                        CONF_BURST_INDEX_AFTER_SCAN, default=current_burst_index_after_scan
                    ): bool,
                    vol.Optional(
                        CONF_AUTO_CLEANUP, default=current_auto_cleanup
                    ): bool,
                    vol.Optional(
                        CONF_CLEANUP_SCHEDULE, default=current_cleanup_schedule
                    ): selector.SelectSelector({"options": CLEANUP_SCHEDULES}),
                    vol.Optional(
                        CONF_CLEANUP_TIME, default=current_cleanup_time
                    ): str,
                    vol.Optional(
                        CONF_MOVE_MODE, default=current_move_mode
                    ): selector.SelectSelector({"options": MOVE_MODES}),
                    vol.Optional(
                        CONF_SPOOL_FOLDER, default=current_spool_folder
                    ): str,
                    vol.Optional(
                        CONF_SPOOL_POLL_INTERVAL, default=current_spool_poll_interval
                    ): vol.All(vol.Coerce(int), vol.Range(min=1, max=300)),
                    vol.Optional(
                        CONF_SPOOL_MAX_PENDING, default=current_spool_max_pending
                    ): vol.All(vol.Coerce(int), vol.Range(min=1, max=10000)),
                    vol.Optional(
                        CONF_SPOOL_PENDING_TIMEOUT_HOURS, default=current_spool_timeout_hours
                    ): vol.All(vol.Coerce(int), vol.Range(min=1, max=720)),
                }
            ),
        )

