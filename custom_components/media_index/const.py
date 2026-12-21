"""Constants for Media Index integration."""
import unicodedata
from typing import Final, Optional

DOMAIN: Final = "media_index"


def sanitize_unicode_to_ascii(text: Optional[str]) -> Optional[str]:
    """Convert Unicode text to ASCII-safe equivalent for Python 3.13+ compatibility.
    
    This prevents UnicodeEncodeError when HA tries to save entity states or config files.
    
    Strategy:
    - European characters: Decompose and remove accents (München → Munchen)
    - Non-decomposable (Japanese, Chinese, etc.): Return empty string (safe fallback)
      Caller should provide fallback text if needed
    
    Args:
        text: Input string that may contain Unicode characters
        
    Returns:
        ASCII-safe string, or empty string if decomposition would lose all data
    """
    if not text or not isinstance(text, str):
        return text
    
    # Normalize Unicode to decomposed form (separate base + accent marks)
    normalized = unicodedata.normalize('NFKD', text)
    # Encode to ASCII, dropping non-ASCII characters
    ascii_result = normalized.encode('ascii', 'ignore').decode('ascii')
    
    # If sanitization resulted in empty string or mostly lost data, return empty string
    # This ensures we never return text that could cause Python 3.13 encoding crashes
    # Callers should provide appropriate fallback text when empty string is returned
    if not ascii_result:
        return ""
    if len(ascii_result) < len(text) * 0.3:
        return ""  # Lost too much data, return empty for safety
    
    return ascii_result


# Configuration constants
CONF_BASE_FOLDER: Final = "base_folder"
CONF_MEDIA_SOURCE_URI: Final = "media_source_uri"
CONF_WATCHED_FOLDERS: Final = "watched_folders"
CONF_SCAN_ON_STARTUP: Final = "scan_on_startup"
CONF_SCAN_SCHEDULE: Final = "scan_schedule"
CONF_EXTRACT_EXIF: Final = "extract_exif"
CONF_GEOCODE_ENABLED: Final = "geocode_enabled"
CONF_GEOCODE_PRECISION: Final = "geocode_precision"
CONF_GEOCODE_NATIVE_LANGUAGE: Final = "geocode_native_language"
CONF_MAX_STARTUP_TIME: Final = "max_startup_time"
CONF_CONCURRENT_SCANS: Final = "concurrent_scans"
CONF_BATCH_SIZE: Final = "batch_size"
CONF_CACHE_MAX_AGE: Final = "cache_max_age_days"
CONF_ENABLE_WATCHER: Final = "enable_watcher"
CONF_AUTO_INSTALL_LIBMEDIAINFO: Final = "auto_install_libmediainfo"
CONF_SCAN_WITHOUT_LIBMEDIAINFO: Final = "scan_without_libmediainfo"
CONF_AUTO_BURST_INDEX: Final = "auto_burst_index"
CONF_BURST_TIME_WINDOW_SECONDS: Final = "burst_time_window_seconds"
CONF_BURST_LOCATION_TOLERANCE_METERS: Final = "burst_location_tolerance_meters"
CONF_BURST_AUTO_INDEX_INTERVAL_HOURS: Final = "burst_auto_index_interval_hours"
CONF_BURST_INDEX_AFTER_SCAN: Final = "burst_index_after_scan"
CONF_AUTO_CLEANUP: Final = "auto_cleanup"
CONF_CLEANUP_SCHEDULE: Final = "cleanup_schedule"
CONF_CLEANUP_TIME: Final = "cleanup_time"
CONF_MOVE_MODE: Final = "move_mode"
CONF_SPOOL_FOLDER: Final = "spool_folder"
CONF_SPOOL_POLL_INTERVAL: Final = "spool_poll_interval"
CONF_SPOOL_MAX_PENDING: Final = "spool_max_pending"
CONF_SPOOL_PENDING_TIMEOUT_HOURS: Final = "spool_pending_timeout_hours"

# Defaults
DEFAULT_BASE_FOLDER: Final = "/media"
DEFAULT_SCAN_ON_STARTUP: Final = False
DEFAULT_SCAN_SCHEDULE: Final = "hourly"
DEFAULT_EXTRACT_EXIF: Final = True
DEFAULT_GEOCODE_ENABLED: Final = True
DEFAULT_GEOCODE_PRECISION: Final = 4
DEFAULT_GEOCODE_NATIVE_LANGUAGE: Final = False
DEFAULT_MAX_STARTUP_TIME: Final = 30
DEFAULT_CONCURRENT_SCANS: Final = 3
DEFAULT_BATCH_SIZE: Final = 100
DEFAULT_CACHE_MAX_AGE: Final = 90
DEFAULT_ENABLE_WATCHER: Final = True
DEFAULT_AUTO_INSTALL_LIBMEDIAINFO: Final = False
DEFAULT_SCAN_WITHOUT_LIBMEDIAINFO: Final = False
DEFAULT_AUTO_BURST_INDEX: Final = False
DEFAULT_BURST_TIME_WINDOW_SECONDS: Final = 10
DEFAULT_BURST_LOCATION_TOLERANCE_METERS: Final = 50
DEFAULT_BURST_AUTO_INDEX_INTERVAL_HOURS: Final = 24
DEFAULT_BURST_INDEX_AFTER_SCAN: Final = False
DEFAULT_AUTO_CLEANUP: Final = True
DEFAULT_CLEANUP_SCHEDULE: Final = "weekly"
DEFAULT_CLEANUP_TIME: Final = "02:00"

# File move / spool settings
MOVE_MODE_DIRECT: Final = "direct"
MOVE_MODE_SPOOL: Final = "spool"
MOVE_MODES: Final = [MOVE_MODE_DIRECT, MOVE_MODE_SPOOL]
DEFAULT_MOVE_MODE: Final = MOVE_MODE_DIRECT
DEFAULT_SPOOL_POLL_INTERVAL: Final = 5
DEFAULT_SPOOL_MAX_PENDING: Final = 200
DEFAULT_SPOOL_PENDING_TIMEOUT_HOURS: Final = 24

# Installation timeouts and delays
INSTALL_TIMEOUT_APK: Final = 30  # Reduced from 60 to fail faster when internet is down
INSTALL_TIMEOUT_APT: Final = 60  # Reduced from 120 to fail faster when internet is down
INSTALL_STARTUP_DELAY: Final = 5
GEOCODE_STATS_BATCH_SIZE: Final = 100

# Scan schedule options
SCAN_SCHEDULE_STARTUP_ONLY: Final = "startup_only"
SCAN_SCHEDULE_HOURLY: Final = "hourly"
SCAN_SCHEDULE_DAILY: Final = "daily"
SCAN_SCHEDULE_WEEKLY: Final = "weekly"

SCAN_SCHEDULES: Final = [
    SCAN_SCHEDULE_STARTUP_ONLY,
    SCAN_SCHEDULE_HOURLY,
    SCAN_SCHEDULE_DAILY,
    SCAN_SCHEDULE_WEEKLY,
]

# Cleanup schedule options
CLEANUP_SCHEDULE_DAILY: Final = "daily"
CLEANUP_SCHEDULE_WEEKLY: Final = "weekly"
CLEANUP_SCHEDULE_MONTHLY: Final = "monthly"

CLEANUP_SCHEDULES: Final = [
    CLEANUP_SCHEDULE_DAILY,
    CLEANUP_SCHEDULE_WEEKLY,
    CLEANUP_SCHEDULE_MONTHLY,
]

# Scan status
SCAN_STATUS_IDLE: Final = "idle"
SCAN_STATUS_SCANNING: Final = "scanning"
SCAN_STATUS_WATCHING: Final = "watching"

# File types
SUPPORTED_IMAGE_EXTENSIONS: Final = {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp"}
SUPPORTED_VIDEO_EXTENSIONS: Final = {".mp4", ".mov", ".avi", ".mkv", ".webm"}
SUPPORTED_EXTENSIONS: Final = SUPPORTED_IMAGE_EXTENSIONS | SUPPORTED_VIDEO_EXTENSIONS

# Database
DB_NAME: Final = "media_index.db"

# Services
SERVICE_SCAN_FOLDER: Final = "scan_folder"
SERVICE_GET_RANDOM_ITEMS: Final = "get_random_items"
SERVICE_GET_ORDERED_FILES: Final = "get_ordered_files"
SERVICE_GET_FILE_METADATA: Final = "get_file_metadata"
SERVICE_GET_RELATED_FILES: Final = "get_related_files"
SERVICE_GEOCODE_FILE: Final = "geocode_file"
SERVICE_FAVORITE_FILE: Final = "favorite_file"
SERVICE_RATE_FILE: Final = "rate_file"
SERVICE_DELETE_FILE: Final = "delete_file"
SERVICE_MOVE_FILE: Final = "move_file"
SERVICE_MARK_FOR_EDIT: Final = "mark_for_edit"
SERVICE_RESTORE_EDITED_FILES: Final = "restore_edited_files"
SERVICE_RESTORE_DELETED_FILES: Final = "restore_deleted_files"
SERVICE_CLEANUP_DATABASE: Final = "cleanup_database"
SERVICE_UPDATE_BURST_METADATA: Final = "update_burst_metadata"
SERVICE_INDEX_BURST_GROUPS: Final = "index_burst_groups"
SERVICE_FIND_DUPLICATE_FILES: Final = "find_duplicate_files"
SERVICE_INSTALL_LIBMEDIAINFO: Final = "install_libmediainfo"
SERVICE_CHECK_VIDEO_EXTRACTION: Final = "check_video_extraction"
SERVICE_CHECK_FILE_EXISTS: Final = "check_file_exists"
SERVICE_UPDATE_SYNC_STATE: Final = "update_sync_state"
SERVICE_GET_SYNC_STATE: Final = "get_sync_state"
SERVICE_GET_STREAM_URL: Final = "get_stream_url"
SERVICE_ROKU_ECP_CAST: Final = "roku_ecp_cast"
SERVICE_ROKU_ECP_QUERY: Final = "roku_ecp_query"
SERVICE_ROKU_ECP_KEYPRESS: Final = "roku_ecp_keypress"
SERVICE_START_CAST_SLIDESHOW: Final = "start_cast_slideshow"
SERVICE_STOP_CAST_SLIDESHOW: Final = "stop_cast_slideshow"
SERVICE_MIRROR_TO_CAST: Final = "mirror_to_cast"
SERVICE_STOP_CAST: Final = "stop_cast"
EVENT_SYNC_UPDATED: Final = "media_index.sync_updated"

# Attributes
ATTR_SCAN_STATUS: Final = "scan_status"
ATTR_LAST_SCAN_TIME: Final = "last_scan_time"
ATTR_TOTAL_FOLDERS: Final = "total_folders"
ATTR_TOTAL_IMAGES: Final = "total_images"
ATTR_TOTAL_VIDEOS: Final = "total_videos"
ATTR_WATCHED_FOLDERS: Final = "watched_folders"
ATTR_MEDIA_PATH: Final = "media_path"
ATTR_CACHE_SIZE_MB: Final = "cache_size_mb"
ATTR_GEOCODE_ENABLED: Final = "geocode_enabled"
ATTR_GEOCODE_CACHE_ENTRIES: Final = "geocode_cache_entries"
ATTR_GEOCODE_HIT_RATE: Final = "geocode_cache_hit_rate"
ATTR_FILES_WITH_LOCATION: Final = "files_with_location"
ATTR_GEOCODE_ATTRIBUTION: Final = "geocode_attribution"

# Geocoding attribution (required by Nominatim usage policy)
# See: https://operations.osmfoundation.org/policies/nominatim/
GEOCODE_ATTRIBUTION: Final = "Location data © OpenStreetMap contributors, ODbL 1.0. https://osm.org/copyright"

