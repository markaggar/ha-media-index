"""SQLite cache manager for media file indexing."""
import aiosqlite
import logging
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional, Dict, List, Any

_LOGGER = logging.getLogger(__name__)

# Sentinel for update_move_status(error=...) — distinguishes "leave error unchanged"
# from "set error to NULL".
_UNSET = object()

# move_history statuses
MOVE_STATUS_PENDING = "pending"
MOVE_STATUS_COMPLETED = "completed"
MOVE_STATUS_FAILED = "failed"
MOVE_STATUS_CANCELLED = "cancelled"
MOVE_STATUS_RESTORED = "restored"
MOVE_STATUS_RESTORE_PENDING = "restore_pending"

# Column whitelists for the move_history rollback snapshot (see get_file_snapshot)
_MEDIA_SNAPSHOT_COLUMNS = (
    "path", "filename", "folder", "file_type", "file_size", "modified_time",
    "created_time", "duration", "width", "height", "orientation", "last_scanned",
    "is_favorited", "rating", "rated_at",
)
_EXIF_SNAPSHOT_COLUMNS = (
    "camera_make", "camera_model", "date_taken", "latitude", "longitude", "altitude",
    "location_name", "location_city", "location_state", "location_country", "rating",
    "is_favorited", "iso", "aperture", "shutter_speed", "focal_length",
    "focal_length_35mm", "exposure_compensation", "metering_mode", "white_balance",
    "flash", "burst_id", "burst_favorites", "burst_count",
)

class CacheManager:
    """Manage SQLite cache for media files."""
    
    def __init__(self, db_path: str):
        """Initialize cache manager.
        
        Args:
            db_path: Path to SQLite database file
        """
        self.db_path = db_path
        self._db: Optional[aiosqlite.Connection] = None
        
        # Geocoding stats batching
        self._geocode_stats_cache_hits = 0
        self._geocode_stats_cache_misses = 0
        self._geocode_stats_counter = 0
        
        _LOGGER.info("CacheManager initialized with database: %s", db_path)
    
    async def async_setup(self) -> bool:
        """Set up database connection and schema.
        
        Returns:
            True if setup successful
        """
        try:
            # Ensure directory exists
            os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
            
            # Connect to database
            self._db = await aiosqlite.connect(self.db_path)
            self._db.row_factory = aiosqlite.Row
            
            # CRITICAL: Enable foreign key constraints
            # Without this, ON DELETE CASCADE doesn't work and orphaned exif_data accumulates!
            await self._db.execute("PRAGMA foreign_keys = ON")
            
            # Create schema
            await self._create_schema()
            
            # Run one-time migration to sanitize Unicode location names
            # DISABLED - sanitization may not be needed, see CHANGELOG
            # await self._sanitize_location_names()
            
            _LOGGER.info("Cache database initialized successfully")
            return True
            
        except Exception as e:
            _LOGGER.error("Failed to initialize cache database: %s", e)
            return False
    
    async def _create_schema(self) -> None:
        """Create database schema if it doesn't exist."""
        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS media_files (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                path TEXT UNIQUE NOT NULL,
                filename TEXT NOT NULL,
                folder TEXT NOT NULL,
                file_type TEXT NOT NULL,
                file_size INTEGER,
                modified_time INTEGER NOT NULL,
                created_time INTEGER,
                duration REAL,
                width INTEGER,
                height INTEGER,
                orientation TEXT,
                last_scanned INTEGER NOT NULL,
                is_favorited INTEGER DEFAULT 0,
                rating INTEGER DEFAULT 0,
                rated_at INTEGER
            )
        """)
        
        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_folder ON media_files(folder)
        """)
        
        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_modified ON media_files(modified_time)
        """)
        
        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_type ON media_files(file_type)
        """)
        
        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS exif_data (
                file_id INTEGER PRIMARY KEY,
                camera_make TEXT,
                camera_model TEXT,
                date_taken INTEGER,
                latitude REAL,
                longitude REAL,
                altitude REAL,
                location_name TEXT,
                location_city TEXT,
                location_state TEXT,
                location_country TEXT,
                rating INTEGER,
                is_favorited INTEGER DEFAULT 0,
                iso INTEGER,
                aperture REAL,
                shutter_speed TEXT,
                focal_length REAL,
                focal_length_35mm INTEGER,
                exposure_compensation TEXT,
                metering_mode TEXT,
                white_balance TEXT,
                flash TEXT,
                burst_id TEXT,
                FOREIGN KEY (file_id) REFERENCES media_files(id) ON DELETE CASCADE
            )
        """)
        
        # Create indexes for commonly queried EXIF fields
        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_exif_date_taken ON exif_data(date_taken)
        """)
        
        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_exif_location_city ON exif_data(location_city)
        """)
        
        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_exif_location_country ON exif_data(location_country)
        """)
        
        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_exif_location_name ON exif_data(location_name)
        """)
        
        # Composite index for location + date queries (e.g., "photos from Paris in 2023")
        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_exif_location_date 
            ON exif_data(location_city, date_taken)
        """)
        
        # Index for GPS coordinate queries (nearby photos)
        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_exif_gps_coords 
            ON exif_data(latitude, longitude)
        """)
        
        # Index for favorites filtering
        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_exif_favorited ON exif_data(is_favorited)
        """)

        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS geocode_cache (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                latitude REAL NOT NULL,
                longitude REAL NOT NULL,
                precision_level INTEGER NOT NULL,
                location_name TEXT,
                location_city TEXT,
                location_state TEXT,
                location_country TEXT,
                cached_at INTEGER NOT NULL,
                UNIQUE(latitude, longitude, precision_level)
            )
        """)
        
        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_geocode_coords 
            ON geocode_cache(latitude, longitude, precision_level)
        """)
        
        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS scan_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                folder_path TEXT NOT NULL,
                scan_type TEXT NOT NULL,
                start_time INTEGER NOT NULL,
                end_time INTEGER,
                files_added INTEGER DEFAULT 0,
                files_updated INTEGER DEFAULT 0,
                files_removed INTEGER DEFAULT 0,
                status TEXT
            )
        """)
        
        # Move history table for tracking file moves (e.g., to _Edit folder)
        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS move_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                original_path TEXT NOT NULL,
                new_path TEXT NOT NULL,
                moved_at INTEGER NOT NULL,
                move_reason TEXT,
                restored INTEGER DEFAULT 0,
                restored_at INTEGER,
                request_id TEXT,
                status TEXT,
                error TEXT,
                updated_at INTEGER,
                source_move_id INTEGER,
                snapshot_json TEXT,
                settled INTEGER DEFAULT 0
            )
        """)
        
        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_move_history_new_path 
            ON move_history(new_path)
        """)
        
        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_move_history_restored 
            ON move_history(restored)
        """)
        
        # Geocode stats table for tracking cache hit rate
        # Uses singleton pattern: CHECK (id = 1) ensures only one row exists for global statistics
        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS geocode_stats (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                cache_hits INTEGER DEFAULT 0,
                cache_misses INTEGER DEFAULT 0
            )
        """)
        
        # Initialize stats row if it doesn't exist
        await self._db.execute("""
            INSERT OR IGNORE INTO geocode_stats (id, cache_hits, cache_misses)
            VALUES (1, 0, 0)
        """)

        # Sync state table for cross-device queue sharing (media_card shared_queue_id feature)
        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS sync_state (
                sync_group TEXT PRIMARY KEY NOT NULL,
                queue_json TEXT NOT NULL,
                current_index INTEGER NOT NULL DEFAULT 0,
                updated_at INTEGER NOT NULL
            )
        """)

        await self._db.commit()
        _LOGGER.debug("Database schema created/verified")
        
        # Run migrations for existing databases
        await self._run_migrations()
    
    async def _run_migrations(self) -> None:
        """Run database migrations for schema updates."""
        # Check if new columns exist in exif_data table
        async with self._db.execute("PRAGMA table_info(exif_data)") as cursor:
            columns = await cursor.fetchall()
            column_names = [col[1] for col in columns]
        
        # Add new EXIF columns if they don't exist
        new_columns = {
            'altitude': 'REAL',
            'focal_length_35mm': 'INTEGER',
            'exposure_compensation': 'TEXT',
            'metering_mode': 'TEXT',
            'white_balance': 'TEXT',
            'burst_favorites': 'TEXT',
            'burst_count': 'INTEGER',
            'burst_id': 'TEXT',
        }
        
        # Validate against whitelist to prevent SQL injection
        allowed_col_names = set(new_columns.keys())
        allowed_col_types = {"REAL", "INTEGER", "TEXT"}
        
        for col_name, col_type in new_columns.items():
            if col_name not in column_names:
                # Additional safety check
                if col_name not in allowed_col_names or col_type not in allowed_col_types:
                    _LOGGER.error("Attempted to add invalid column or type: %s %s", col_name, col_type)
                    continue
                _LOGGER.info("Adding column '%s' to exif_data table", col_name)
                await self._db.execute(f"ALTER TABLE exif_data ADD COLUMN {col_name} {col_type}")
        
        # Add index for burst_id fast-path lookups (after column is guaranteed to exist)
        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_exif_burst_id ON exif_data(burst_id)
        """)

        await self._db.commit()

        # Add session_override_json and config_fields_json to sync_state
        async with self._db.execute("PRAGMA table_info(sync_state)") as cursor:
            sync_columns = [col[1] for col in await cursor.fetchall()]
        sync_new_columns = {
            "session_override_json": "TEXT",
            "config_fields_json": "TEXT",
        }
        sync_allowed_col_names = set(sync_new_columns.keys())
        sync_allowed_col_types = {"TEXT"}
        for col_name, col_type in sync_new_columns.items():
            if col_name not in sync_columns:
                if col_name not in sync_allowed_col_names or col_type not in sync_allowed_col_types:
                    _LOGGER.error("Attempted to add invalid sync_state column: %s %s", col_name, col_type)
                    continue
                _LOGGER.info("Adding column '%s' to sync_state table", col_name)
                await self._db.execute(f"ALTER TABLE sync_state ADD COLUMN {col_name} {col_type}")

        await self._db.commit()

        # Add spool-move tracking columns to move_history
        async with self._db.execute("PRAGMA table_info(move_history)") as cursor:
            move_columns = [col[1] for col in await cursor.fetchall()]
        move_new_columns = {
            "request_id": "TEXT",
            "status": "TEXT",
            "error": "TEXT",
            "updated_at": "INTEGER",
            "source_move_id": "INTEGER",
            "snapshot_json": "TEXT",
            "settled": "INTEGER",
            "rating": "INTEGER",
        }
        move_allowed_col_names = set(move_new_columns.keys())
        move_allowed_col_types = {"TEXT", "INTEGER"}
        for col_name, col_type in move_new_columns.items():
            if col_name not in move_columns:
                if col_name not in move_allowed_col_names or col_type not in move_allowed_col_types:
                    _LOGGER.error("Attempted to add invalid move_history column: %s %s", col_name, col_type)
                    continue
                _LOGGER.info("Adding column '%s' to move_history table", col_name)
                await self._db.execute(f"ALTER TABLE move_history ADD COLUMN {col_name} {col_type}")
        # Existing rows predate status tracking and were performed synchronously
        await self._db.execute(
            "UPDATE move_history SET status = 'completed' WHERE status IS NULL"
        )
        # 'settled' means no helper outcome is outstanding for the request row.
        # Only legacy rows (settled still NULL after the column was added) are
        # backfilled: rows written later keep their own settled flag, so a
        # locally cancelled or timed-out request is not marked acknowledged
        # before the helper actually answers.
        await self._db.execute(
            "UPDATE move_history SET settled = CASE "
            "WHEN request_id IS NULL "
            "  OR status IN ('completed', 'restored', 'cancelled', 'failed') THEN 1 "
            "ELSE 0 END "
            "WHERE settled IS NULL"
        )
        await self._db.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_move_history_request_id
            ON move_history(request_id)
        """)
        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_move_history_original_status
            ON move_history(original_path, status)
        """)

        await self._db.commit()
        _LOGGER.debug("Database migrations completed")
    
    async def _sanitize_location_names(self) -> None:
        """One-time migration to sanitize Unicode location names to ASCII.
        
        DISABLED - May not be needed. Real issue was pymediainfo exception logging.
        Keeping code for reference in case future testing reveals it's necessary.
        
        Converts existing geocoded location names to ASCII-safe equivalents
        to prevent UnicodeEncodeError in Python 3.13+.
        """
        return  # Migration disabled
        
        # try:
        #     from .const import sanitize_unicode_to_ascii
        #     
        #     # Get all rows with location data
        #     cursor = await self._db.execute("""
        #         SELECT file_id, location_city, location_state, location_country
        #         FROM exif_data
        #         WHERE location_city IS NOT NULL 
        #            OR location_state IS NOT NULL 
        #            OR location_country IS NOT NULL
        #     """)
        #     rows = await cursor.fetchall()
        #     
        #     if not rows:
        #         return
        #     
        #     # Update each row
        #     updated_count = 0
        #     for row in rows:
        #         file_id = row[0]
        #         city = sanitize_unicode_to_ascii(row[1])
        #         state = sanitize_unicode_to_ascii(row[2])
        #         country = sanitize_unicode_to_ascii(row[3])
        #         
        #         # Only update if something changed
        #         if city != row[1] or state != row[2] or country != row[3]:
        #             await self._db.execute("""
        #                 UPDATE exif_data
        #                 SET location_city = ?,
        #                     location_state = ?,
        #                     location_country = ?
        #                 WHERE file_id = ?
        #             """, (city, state, country, file_id))
        #             updated_count += 1
        #     
        #     if updated_count > 0:
        #         await self._db.commit()
        #         _LOGGER.info(f"Sanitized {updated_count} location name(s) to ASCII (Unicode → ASCII conversion)")
        #     
        # except Exception as e:
        #     _LOGGER.warning(f"Failed to sanitize location names: {e}")
    
    async def get_total_files(self) -> int:
        """Get total number of indexed files.
        
        Returns:
            Total file count
        """
        async with self._db.execute("SELECT COUNT(*) FROM media_files") as cursor:
            row = await cursor.fetchone()
            return row[0] if row else 0
    
    async def get_total_by_type(self, file_type: str) -> int:
        """Get total files of specific type.
        
        Args:
            file_type: File type (image, video)
            
        Returns:
            Count of files
        """
        async with self._db.execute(
            "SELECT COUNT(*) FROM media_files WHERE file_type = ?",
            (file_type,)
        ) as cursor:
            row = await cursor.fetchone()
            return row[0] if row else 0
    
    async def get_total_folders(self) -> int:
        """Get number of unique folders.
        
        Returns:
            Folder count
        """
        async with self._db.execute(
            "SELECT COUNT(DISTINCT folder) FROM media_files"
        ) as cursor:
            row = await cursor.fetchone()
            return row[0] if row else 0
    
    async def get_cache_stats(self) -> Dict[str, Any]:
        """Get cache statistics.
        
        Returns:
            Dictionary with cache stats
        """
        total_files = await self.get_total_files()
        total_images = await self.get_total_by_type('image')
        total_videos = await self.get_total_by_type('video')
        total_folders = await self.get_total_folders()
        
        # Get database file size
        cache_size_mb = 0.0
        if os.path.exists(self.db_path):
            cache_size_mb = os.path.getsize(self.db_path) / (1024 * 1024)
        
        # Get files with geocoded location data (location_city indicates geocoding completed)
        async with self._db.execute(
            "SELECT COUNT(*) FROM exif_data WHERE location_city IS NOT NULL AND location_city != ''"
        ) as cursor:
            row = await cursor.fetchone()
            files_with_location = row[0] if row else 0
        
        # Get geocode cache stats
        async with self._db.execute("SELECT COUNT(*) FROM geocode_cache") as cursor:
            row = await cursor.fetchone()
            geocode_cache_entries = row[0] if row else 0
        
        # Get geocode hit rate
        geocode_hit_rate = 0.0
        async with self._db.execute(
            "SELECT cache_hits, cache_misses FROM geocode_stats WHERE id = 1"
        ) as cursor:
            row = await cursor.fetchone()
            if row:
                cache_hits = row[0] or 0
                cache_misses = row[1] or 0
                total_lookups = cache_hits + cache_misses
                if total_lookups > 0:
                    geocode_hit_rate = (cache_hits / total_lookups) * 100
        
        # Get last scan time
        last_scan_time = None
        async with self._db.execute(
            "SELECT MAX(end_time) FROM scan_history WHERE status = 'completed'"
        ) as cursor:
            row = await cursor.fetchone()
            if row and row[0]:
                last_scan_time = datetime.fromtimestamp(row[0]).isoformat()
        
        return {
            "total_files": total_files,
            "total_images": total_images,
            "total_videos": total_videos,
            "total_folders": total_folders,
            "cache_size_mb": round(cache_size_mb, 2),
            "files_with_location": files_with_location,
            "geocode_cache_entries": geocode_cache_entries,
            "geocode_hit_rate": round(geocode_hit_rate, 1),
            "last_scan_time": last_scan_time,
        }
    
    async def add_file(self, file_data: Dict[str, Any]) -> int:
        """Add file to cache.
        
        Args:
            file_data: File metadata dictionary
            
        Returns:
            File ID
        """
        # Check if file exists and if modified_time has changed
        # Only update last_scanned if file is new OR modified_time changed
        current_time = int(datetime.now().timestamp())
        
        async with self._db.execute(
            "SELECT modified_time, last_scanned FROM media_files WHERE path = ?",
            (file_data['path'],)
        ) as cursor:
            existing_row = await cursor.fetchone()
        
        # Determine last_scanned value:
        # - If file doesn't exist: use current_time (new file)
        # - If modified_time changed: use current_time (file was modified)
        # - If modified_time unchanged: preserve existing last_scanned (file hasn't changed)
        if existing_row is None:
            # New file - use current timestamp
            last_scanned_value = current_time
        elif existing_row[0] != file_data['modified_time']:
            # File modified - use current timestamp
            last_scanned_value = current_time
        else:
            # File unchanged - preserve existing last_scanned
            last_scanned_value = existing_row[1]
        
        # Use INSERT ... ON CONFLICT DO UPDATE to preserve file_id and foreign key relationships
        # This prevents orphaning exif_data when re-scanning existing files.
        # The WHERE NOT EXISTS guard is atomic with the insert: a queued move
        # request (status 'pending') reserves the path, so a scan that checked for
        # pending moves before the request was recorded cannot re-insert the row.
        cursor = await self._db.execute("""
            INSERT INTO media_files 
            (path, filename, folder, file_type, file_size, modified_time, 
             created_time, duration, last_scanned, width, height, orientation,
             is_favorited, rating, rated_at)
            SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
            WHERE NOT EXISTS (
                SELECT 1 FROM move_history
                WHERE original_path = ? AND restored = 0
                  AND ((status = 'pending' AND (move_reason IS NULL OR move_reason != 'rate'))
                       OR (status = 'restore_pending' AND move_reason = 'restore'))
            )
            ON CONFLICT(path) DO UPDATE SET
                filename = excluded.filename,
                folder = excluded.folder,
                file_type = excluded.file_type,
                file_size = excluded.file_size,
                modified_time = excluded.modified_time,
                created_time = excluded.created_time,
                duration = excluded.duration,
                last_scanned = excluded.last_scanned,
                width = excluded.width,
                height = excluded.height,
                orientation = excluded.orientation,
                is_favorited = COALESCE(NULLIF(excluded.is_favorited, 0), media_files.is_favorited),
                rating = COALESCE(NULLIF(excluded.rating, 0), media_files.rating),
                rated_at = COALESCE(excluded.rated_at, media_files.rated_at)
        """, (
            file_data['path'],
            file_data['filename'],
            file_data['folder'],
            file_data['file_type'],
            file_data.get('file_size'),
            file_data['modified_time'],
            file_data.get('created_time'),
            file_data.get('duration'),
            last_scanned_value,
            file_data.get('width'),
            file_data.get('height'),
            file_data.get('orientation'),
            file_data.get('is_favorited', 0),
            file_data.get('rating', 0),
            file_data.get('rated_at'),
            file_data['path'],
        ))
        
        await self._db.commit()

        if cursor.rowcount == 0:
            _LOGGER.debug(
                "Not indexing %s: a move request for it is pending", file_data['path']
            )
            return 0
        
        # Get the file ID
        async with self._db.execute(
            "SELECT id FROM media_files WHERE path = ?",
            (file_data['path'],)
        ) as cursor:
            row = await cursor.fetchone()
            return row[0] if row else 0
    
    async def add_exif_data(self, file_id: int, exif_data: Dict[str, Any]) -> None:
        """Add or update EXIF data for a file.
        
        Preserves existing geocoded location data to avoid re-geocoding on every scan.
        
        Args:
            file_id: ID of the file in media_files table
            exif_data: Dictionary with EXIF metadata
        """
        # Skip if no EXIF data provided
        if not exif_data:
            return
        
        # Check if EXIF data already exists - preserve geocoded location, favorite, and burst data
        existing_data = None
        async with self._db.execute("""
            SELECT location_name, location_city, location_state, location_country,
                   rating, is_favorited, burst_count, burst_favorites, burst_id
            FROM exif_data
            WHERE file_id = ?
        """, (file_id,)) as cursor:
            row = await cursor.fetchone()
            if row:
                existing_data = {
                    'location_name': row[0],
                    'location_city': row[1],
                    'location_state': row[2],
                    'location_country': row[3],
                    'rating': row[4],
                    'is_favorited': row[5],
                    'burst_count': row[6],
                    'burst_favorites': row[7],
                    'burst_id': row[8],
                }
        
        await self._db.execute("""
            INSERT OR REPLACE INTO exif_data 
            (file_id, camera_make, camera_model, date_taken, latitude, longitude, altitude,
             location_name, location_city, location_state, location_country,
             rating, is_favorited,
             iso, aperture, shutter_speed, focal_length, focal_length_35mm,
             exposure_compensation, metering_mode, white_balance, flash,
             burst_count, burst_favorites, burst_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            file_id,
            exif_data.get('camera_make'),
            exif_data.get('camera_model'),
            exif_data.get('date_taken'),
            exif_data.get('latitude'),
            exif_data.get('longitude'),
            exif_data.get('altitude'),
            # Preserve existing geocoded location if available, otherwise use None
            existing_data['location_name'] if existing_data and existing_data.get('location_city') else None,
            existing_data['location_city'] if existing_data and existing_data.get('location_city') else None,
            existing_data['location_state'] if existing_data and existing_data.get('location_city') else None,
            existing_data['location_country'] if existing_data and existing_data.get('location_city') else None,
            # Use rating from EXIF if present, otherwise preserve existing
            exif_data.get('rating') if exif_data.get('rating') is not None else (existing_data.get('rating') if existing_data else None),
            # Use is_favorited from EXIF if present, otherwise preserve existing
            exif_data.get('is_favorited') if exif_data.get('is_favorited') is not None else (existing_data.get('is_favorited') if existing_data else 0),
            exif_data.get('iso'),
            exif_data.get('aperture'),
            exif_data.get('shutter_speed'),
            exif_data.get('focal_length'),
            exif_data.get('focal_length_35mm'),
            exif_data.get('exposure_compensation'),
            exif_data.get('metering_mode'),
            exif_data.get('white_balance'),
            exif_data.get('flash'),
            # Preserve existing burst data - never cleared by a rescan
            existing_data['burst_count'] if existing_data else None,
            existing_data['burst_favorites'] if existing_data else None,
            existing_data['burst_id'] if existing_data else None,
        ))
        
        await self._db.commit()
    
    async def has_geocoded_location(self, file_id: int) -> bool:
        """Check if a file already has geocoded location data.
        
        Args:
            file_id: ID of the file in media_files table
            
        Returns:
            True if location_city is populated, False otherwise
        """
        async with self._db.execute("""
            SELECT location_city FROM exif_data WHERE file_id = ?
        """, (file_id,)) as cursor:
            row = await cursor.fetchone()
            return row is not None and row[0] is not None
    
    async def get_geocode_cache(self, latitude: float, longitude: float) -> Optional[Dict[str, str]]:
        """Get cached geocoding data for coordinates.
        
        Args:
            latitude: Latitude rounded to 3 decimals
            longitude: Longitude rounded to 3 decimals
            
        Returns:
            Dictionary with location data or None if not cached
        """
        from .const import GEOCODE_STATS_BATCH_SIZE
        
        async with self._db.execute("""
            SELECT location_name, location_city, location_state, location_country
            FROM geocode_cache
            WHERE latitude = ? AND longitude = ? AND precision_level = ?
        """, (round(latitude, 3), round(longitude, 3), 3)) as cursor:
            row = await cursor.fetchone()
            if row:
                # Increment in-memory cache hit counter
                self._geocode_stats_cache_hits += 1
                self._geocode_stats_counter += 1
                
                # Flush to database every GEOCODE_STATS_BATCH_SIZE lookups
                if self._geocode_stats_counter >= GEOCODE_STATS_BATCH_SIZE:
                    await self._flush_geocode_stats()
                
                return {
                    'location_name': row[0],
                    'location_city': row[1],
                    'location_state': row[2],
                    'location_country': row[3]
                }
            else:
                # Increment in-memory cache miss counter
                self._geocode_stats_cache_misses += 1
                self._geocode_stats_counter += 1
                
                # Flush to database every GEOCODE_STATS_BATCH_SIZE lookups
                if self._geocode_stats_counter >= GEOCODE_STATS_BATCH_SIZE:
                    await self._flush_geocode_stats()
                    
            return None
    
    async def add_geocode_cache(
        self, 
        latitude: float, 
        longitude: float,
        location_data: Dict[str, str]
    ) -> None:
        """Cache geocoding data for coordinates.
        
        Args:
            latitude: Latitude in decimal degrees
            longitude: Longitude in decimal degrees
            location_data: Dictionary with location_name, location_city, location_state, location_country
        """
        await self._db.execute("""
            INSERT OR REPLACE INTO geocode_cache
            (latitude, longitude, precision_level, location_name, location_city, location_state, location_country, cached_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            round(latitude, 3),
            round(longitude, 3),
            3,  # precision level (3 decimal places)
            location_data.get('location_name', ''),
            location_data.get('location_city', ''),
            location_data.get('location_state', ''),
            location_data.get('location_country', ''),
            int(datetime.now().timestamp())
        ))
        
        await self._db.commit()
    
    async def _flush_geocode_stats(self) -> None:
        """Flush in-memory geocoding stats counters to database.
        
        Called automatically every GEOCODE_STATS_BATCH_SIZE lookups
        or manually when scan completes.
        """
        if self._geocode_stats_cache_hits > 0 or self._geocode_stats_cache_misses > 0:
            await self._db.execute("""
                UPDATE geocode_stats 
                SET cache_hits = cache_hits + ?,
                    cache_misses = cache_misses + ?
                WHERE id = 1
            """, (self._geocode_stats_cache_hits, self._geocode_stats_cache_misses))
            await self._db.commit()
            
            _LOGGER.debug(
                "Flushed geocoding stats: +%d hits, +%d misses",
                self._geocode_stats_cache_hits,
                self._geocode_stats_cache_misses
            )
            
            # Reset counters
            self._geocode_stats_cache_hits = 0
            self._geocode_stats_cache_misses = 0
            self._geocode_stats_counter = 0
    
    async def update_exif_location(
        self,
        file_id: int,
        location_data: Dict[str, str]
    ) -> None:
        """Update location fields in EXIF data.
        
        Args:
            file_id: ID of the file
            location_data: Dictionary with location_name, location_city, location_state, location_country
        """
        await self._db.execute("""
            UPDATE exif_data
            SET location_name = ?, location_city = ?, location_state = ?, location_country = ?
            WHERE file_id = ?
        """, (
            location_data.get('location_name', ''),
            location_data.get('location_city', ''),
            location_data.get('location_state', ''),
            location_data.get('location_country', ''),
            file_id
        ))
        
        await self._db.commit()
    
    async def remove_file(self, file_path: str) -> bool:
        """Remove a file from the cache.
        
        Args:
            file_path: Full path to file
            
        Returns:
            True if file was removed, False otherwise
        """
        try:
            # Remove from media_files table
            await self._db.execute(
                "DELETE FROM media_files WHERE path = ?",
                (file_path,)
            )
            
            await self._db.commit()
            return True
        except Exception as err:
            _LOGGER.error("Failed to remove file %s from cache: %s", file_path, err)
            return False
    
    async def record_scan(self, folder_path: str, scan_type: str) -> int:
        """Record start of scan.
        
        Args:
            folder_path: Path being scanned
            scan_type: Type of scan (full, incremental)
            
        Returns:
            Scan history ID
        """
        await self._db.execute("""
            INSERT INTO scan_history 
            (folder_path, scan_type, start_time, status)
            VALUES (?, ?, ?, 'running')
        """, (folder_path, scan_type, int(datetime.now().timestamp())))
        
        await self._db.commit()
        
        async with self._db.execute(
            "SELECT last_insert_rowid()"
        ) as cursor:
            row = await cursor.fetchone()
            return row[0] if row else 0
    
    async def update_scan(self, scan_id: int, files_added: int = 0, 
                         files_updated: int = 0, status: str = 'completed') -> None:
        """Update scan record.
        
        Args:
            scan_id: Scan history ID
            files_added: Number of files added
            files_updated: Number of files updated
            status: Final status
        """
        await self._db.execute("""
            UPDATE scan_history 
            SET end_time = ?, files_added = ?, files_updated = ?, status = ?
            WHERE id = ?
        """, (
            int(datetime.now().timestamp()),
            files_added,
            files_updated,
            status,
            scan_id
        ))
        
        await self._db.commit()

    async def check_and_mark_interrupted_scans(self) -> bool:
        """Check for scans interrupted by a previous HA restart or crash.

        Any scan_history row still in 'running' state at startup was never completed.
        Marks them as 'interrupted' so they won't re-trigger on subsequent restarts.

        Returns:
            True if at least one interrupted scan was found and marked.
        """
        async with self._db.execute(
            "SELECT COUNT(*) FROM scan_history WHERE status = 'running'"
        ) as cursor:
            row = await cursor.fetchone()
            count = row[0] if row else 0

        if count > 0:
            await self._db.execute(
                "UPDATE scan_history SET status = 'interrupted' WHERE status = 'running'"
            )
            await self._db.commit()
            _LOGGER.warning(
                "Found %d interrupted scan(s) from previous run — will resume on startup", count
            )
            return True
        return False

    async def get_random_files(
        self,
        count: int = 10,
        folder: str | None = None,
        recursive: bool = True,
        file_type: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        timestamp_from: int | None = None,
        timestamp_to: int | None = None,
        anniversary_month: str | None = None,
        anniversary_day: str | None = None,
        anniversary_window_days: int = 0,
        favorites_only: bool = False,
        priority_new_files: bool = False,
        new_files_threshold_seconds: int = 3600,
        auto_select_burst_favorite: bool = False
    ) -> list[dict]:
        """Get random media files with optional filters and EXIF data.
        
        Includes geocoding status to enable progressive on-demand geocoding.
        If priority_new_files=True, prioritizes recently scanned files.
        
        Args:
            count: Number of random files to return
            folder: Filter by folder path (supports wildcards with %)
            recursive: If False, only match exact folder (no subfolders)
            file_type: Filter by file type ('image' or 'video')
            date_from: Filter by date >= this value (YYYY-MM-DD). Uses EXIF date_taken if available, falls back to created_time.
            date_to: Filter by date <= this value (YYYY-MM-DD). Uses EXIF date_taken if available, falls back to created_time.
            timestamp_from: Filter by timestamp >= this value (Unix timestamp in seconds). Takes precedence over date_from.
            timestamp_to: Filter by timestamp <= this value (Unix timestamp in seconds). Takes precedence over date_to.
            anniversary_month: Filter by month (1-12) or "*" for any month across years
            anniversary_day: Filter by day (1-31) or "*" for any day across years
            anniversary_window_days: Expand anniversary match by ±N days (default 0)
            favorites_only: If True, only return files marked as favorites
            priority_new_files: If True, prioritize recently scanned files
            new_files_threshold_seconds: Threshold in seconds for "new" files (default 1 hour)
            
        Returns:
            List of file records with metadata and EXIF data including:
            - has_coordinates: bool (GPS data exists)
            - is_geocoded: bool (location_city populated)
            - latitude, longitude: float (if has_coordinates)
            - location_name, location_city, location_country: str (if is_geocoded)
            - date_taken: timestamp (if available)
        """
        import time
        
        if priority_new_files:
            # Priority queue mode: Get new files first, then fill with random
            current_time = int(time.time())
            threshold_time = current_time - new_files_threshold_seconds
            
            # Query 1: Get newly scanned files (last_scanned > threshold)
            new_files_query = """
                SELECT 
                    m.*,
                    e.date_taken,
                    e.latitude,
                    e.longitude,
                    e.location_name,
                    e.location_city,
                    e.location_state,
                    e.location_country,
                    e.is_favorited,
                    e.burst_count,
                    e.burst_favorites,
                    e.camera_make,
                    e.camera_model
                FROM media_files m
                LEFT JOIN exif_data e ON m.id = e.file_id
                WHERE m.last_scanned > ?
                  AND m.folder NOT LIKE '%/_Junk%'
                  AND m.folder NOT LIKE '%/_Edit%'
            """
            params = [threshold_time]
            
            if folder:
                if recursive:
                    # Recursive: match folder and all subfolders (exact OR subpath)
                    new_files_query += " AND (LOWER(m.folder) = LOWER(?) OR LOWER(m.folder) LIKE LOWER(?))"
                    params.extend([folder.rstrip('/'), folder.rstrip('/') + '/%'])
                else:
                    # Non-recursive: exact folder match only
                    new_files_query += " AND LOWER(m.folder) = LOWER(?)"
                    params.append(folder)
            
            if file_type:
                new_files_query += " AND m.file_type = ?"
                params.append(file_type.lower())
            
            if favorites_only:
                new_files_query += " AND e.is_favorited = 1"

            if auto_select_burst_favorite:
                # Exclude non-favorite members of burst groups that have a known favorite.
                # Items with burst_count IS NULL are not part of any burst — returned as normal.
                # Items in a burst group with no favorites (burst_favorites IS NULL) are also
                # returned normally (nothing better to show).
                new_files_query += (
                    " AND NOT (COALESCE(e.burst_count, 0) > 0"
                    " AND COALESCE(e.is_favorited, 0) = 0"
                    " AND e.burst_favorites IS NOT NULL)"
                )
            
            # Timestamp filtering (takes precedence over date filtering)
            if timestamp_from is not None:
                new_files_query += " AND COALESCE(e.date_taken, MIN(unixepoch(m.created_time), unixepoch(m.modified_time))) >= ?"
                params.append(timestamp_from)
            elif date_from is not None:
                # Validate date_from is a valid date string using datetime.strptime
                try:
                    date_from_str = str(date_from) if not isinstance(date_from, str) else date_from
                    # Proper validation with datetime.strptime - prevents invalid dates like 2024-13-45
                    dt = datetime.strptime(date_from_str, "%Y-%m-%d")
                    # Convert to Unix timestamp using server local time (matches how EXIF timestamps are stored)
                    timestamp = int(dt.timestamp())
                    new_files_query += " AND COALESCE(e.date_taken, MIN(unixepoch(m.created_time), unixepoch(m.modified_time))) >= ?"
                    params.append(timestamp)
                except (ValueError, TypeError) as e:
                    _LOGGER.warning("Invalid date_from parameter: %s - %s", date_from, e)
            
            if timestamp_to is not None:
                new_files_query += " AND COALESCE(e.date_taken, MIN(unixepoch(m.created_time), unixepoch(m.modified_time))) <= ?"
                params.append(timestamp_to)
            elif date_to is not None:
                # Validate date_to is a valid date string using datetime.strptime
                try:
                    date_to_str = str(date_to) if not isinstance(date_to, str) else date_to
                    # Proper validation with datetime.strptime - prevents invalid dates like 2024-13-45
                    dt = datetime.strptime(date_to_str, "%Y-%m-%d")
                    # Convert to Unix timestamp using server local time (end of local day = start of next day minus 1)
                    timestamp = int((dt + timedelta(days=1)).timestamp()) - 1
                    new_files_query += " AND COALESCE(e.date_taken, MIN(unixepoch(m.created_time), unixepoch(m.modified_time))) <= ?"
                    params.append(timestamp)
                except (ValueError, TypeError) as e:
                    _LOGGER.warning("Invalid date_to parameter: %s - %s", date_to, e)
            
            # Anniversary filtering: Match month/day across years (supports wildcards)
            if anniversary_month is not None or anniversary_day is not None:
                ann_conditions = []
                
                # Apply window to day if specified (e.g., day 7 ±3 = days 4-10)
                if anniversary_day and anniversary_day != "*":
                    try:
                        day_int = int(anniversary_day)
                        if anniversary_window_days > 0:
                            # Generate day range with window
                            day_min = max(1, day_int - anniversary_window_days)
                            day_max = min(31, day_int + anniversary_window_days)
                            ann_conditions.append("CAST(strftime('%d', COALESCE(e.date_taken, MIN(unixepoch(m.created_time), unixepoch(m.modified_time))), 'unixepoch', 'localtime') AS INTEGER) BETWEEN ? AND ?")
                            params.extend([day_min, day_max])
                        else:
                            # Exact day match
                            ann_conditions.append("CAST(strftime('%d', COALESCE(e.date_taken, MIN(unixepoch(m.created_time), unixepoch(m.modified_time))), 'unixepoch', 'localtime') AS INTEGER) = ?")
                            params.append(day_int)
                    except ValueError:
                        _LOGGER.warning("Invalid anniversary_day parameter: %s", anniversary_day)
                # else: wildcard "*" means any day - no condition added
                
                # Month matching (no window for month)
                if anniversary_month and anniversary_month != "*":
                    try:
                        month_int = int(anniversary_month)
                        ann_conditions.append("CAST(strftime('%m', COALESCE(e.date_taken, MIN(unixepoch(m.created_time), unixepoch(m.modified_time))), 'unixepoch', 'localtime') AS INTEGER) = ?")
                        params.append(month_int)
                    except ValueError:
                        _LOGGER.warning("Invalid anniversary_month parameter: %s", anniversary_month)
                # else: wildcard "*" means any month - no condition added
                
                if ann_conditions:
                    new_files_query += " AND (" + " AND ".join(ann_conditions) + ")"
            
            # V5 IMPROVEMENT: Get ALL recent files, then randomly sample
            # This ensures even distribution - all recent files have equal chance
            # Fixes "last 20" problem where only first 20 recent files were returned
            new_files_query += " ORDER BY m.last_scanned DESC"
            # Note: No LIMIT here - we get all recent files, then sample below
            
            # Debug logging removed to prevent excessive logs during slideshow
            
            async with self._db.execute(new_files_query, tuple(params)) as cursor:
                new_files_rows = await cursor.fetchall()
            
            all_new_files = [dict(row) for row in new_files_rows]
            # Debug: Found X total recent files (logging removed)
            
            # Randomly sample from recent files (up to count requested)
            import random
            if len(all_new_files) > count:
                new_files = random.sample(all_new_files, count)
                # Debug: Randomly sampled X from Y recent files (logging removed)
            else:
                new_files = all_new_files
            
            # Query 2: Fill remaining slots with random non-recent files
            remaining = count - len(new_files)
            if remaining > 0:
                exclude_ids = [f['id'] for f in new_files]
                random_files = await self._get_random_excluding(
                    count=remaining,
                    exclude_ids=exclude_ids,
                    folder=folder,
                    recursive=recursive,
                    file_type=file_type,
                    date_from=date_from,
                    date_to=date_to,
                    timestamp_from=timestamp_from,
                    timestamp_to=timestamp_to,
                    anniversary_month=anniversary_month,
                    anniversary_day=anniversary_day,
                    anniversary_window_days=anniversary_window_days,
                    favorites_only=favorites_only,
                    auto_select_burst_favorite=auto_select_burst_favorite
                )
                result = new_files + random_files
            else:
                result = new_files[:count]
            
            # Add geocoding status flags
            for item in result:
                item['has_coordinates'] = item.get('latitude') is not None and item.get('longitude') is not None
                item['is_geocoded'] = item.get('location_city') is not None
            
            # Debug: Priority queue returned X new files + Y random files (logging removed)
            return result
        
        else:
            # Standard random mode (backward compatible)
            query = """
                SELECT 
                    m.*,
                    e.date_taken,
                    e.latitude,
                    e.longitude,
                    e.location_name,
                    e.location_city,
                    e.location_state,
                    e.location_country,
                    e.is_favorited,
                    e.burst_count,
                    e.burst_favorites,
                    e.camera_make,
                    e.camera_model
                FROM media_files m
                LEFT JOIN exif_data e ON m.id = e.file_id
                WHERE 1=1
                    AND m.folder NOT LIKE '%/_Junk%'
                    AND m.folder NOT LIKE '%/_Edit%'
            """
            params = []
            
            if folder:
                # Use case-insensitive matching for folder paths (handles /media/Photo vs /media/photo)
                if recursive:
                    # Recursive: match folder and all subfolders (exact OR subpath)
                    query += " AND (LOWER(m.folder) = LOWER(?) OR LOWER(m.folder) LIKE LOWER(?))"
                    params.extend([folder.rstrip('/'), folder.rstrip('/') + '/%'])
                else:
                    # Non-recursive: exact folder match only
                    query += " AND LOWER(m.folder) = LOWER(?)"
                    params.append(folder)
            
            if file_type:
                query += " AND m.file_type = ?"
                params.append(file_type.lower())
            
            if favorites_only:
                query += " AND e.is_favorited = 1"

            if auto_select_burst_favorite:
                # Exclude non-favorite members of burst groups that have a known favorite.
                # Items with burst_count IS NULL are not part of any burst — returned as normal.
                # Items in a burst group with no favorites (burst_favorites IS NULL) are also
                # returned normally (nothing better to show).
                query += (
                    " AND NOT (COALESCE(e.burst_count, 0) > 0"
                    " AND COALESCE(e.is_favorited, 0) = 0"
                    " AND e.burst_favorites IS NOT NULL)"
                )
            
            # Timestamp filtering (takes precedence over date filtering)
            if timestamp_from is not None:
                query += " AND COALESCE(e.date_taken, MIN(unixepoch(m.created_time), unixepoch(m.modified_time))) >= ?"
                params.append(timestamp_from)
            elif date_from is not None:
                # Validate date_from is a valid date string using datetime.strptime
                try:
                    date_from_str = str(date_from) if not isinstance(date_from, str) else date_from
                    # Proper validation with datetime.strptime - prevents invalid dates like 2024-13-45
                    dt = datetime.strptime(date_from_str, "%Y-%m-%d")
                    # Convert to Unix timestamp using server local time (matches how EXIF timestamps are stored)
                    timestamp = int(dt.timestamp())
                    query += " AND COALESCE(e.date_taken, MIN(unixepoch(m.created_time), unixepoch(m.modified_time))) >= ?"
                    params.append(timestamp)
                except (ValueError, TypeError) as e:
                    _LOGGER.warning("Invalid date_from parameter: %s - %s", date_from, e)
            
            if timestamp_to is not None:
                query += " AND COALESCE(e.date_taken, MIN(unixepoch(m.created_time), unixepoch(m.modified_time))) <= ?"
                params.append(timestamp_to)
            elif date_to is not None:
                # Validate date_to is a valid date string using datetime.strptime
                try:
                    date_to_str = str(date_to) if not isinstance(date_to, str) else date_to
                    # Proper validation with datetime.strptime - prevents invalid dates like 2024-13-45
                    dt = datetime.strptime(date_to_str, "%Y-%m-%d")
                    # Convert to Unix timestamp using server local time (end of local day = start of next day minus 1)
                    timestamp = int((dt + timedelta(days=1)).timestamp()) - 1
                    query += " AND COALESCE(e.date_taken, MIN(unixepoch(m.created_time), unixepoch(m.modified_time))) <= ?"
                    params.append(timestamp)
                except (ValueError, TypeError) as e:
                    _LOGGER.warning("Invalid date_to parameter: %s - %s", date_to, e)
            
            # Anniversary filtering: Match month/day across years (supports wildcards)
            if anniversary_month is not None or anniversary_day is not None:
                ann_conditions = []
                
                # Apply window to day if specified (e.g., day 7 ±3 = days 4-10)
                if anniversary_day and anniversary_day != "*":
                    try:
                        day_int = int(anniversary_day)
                        if anniversary_window_days > 0:
                            # Generate day range with window
                            day_min = max(1, day_int - anniversary_window_days)
                            day_max = min(31, day_int + anniversary_window_days)
                            ann_conditions.append("CAST(strftime('%d', COALESCE(e.date_taken, MIN(unixepoch(m.created_time), unixepoch(m.modified_time))), 'unixepoch', 'localtime') AS INTEGER) BETWEEN ? AND ?")
                            params.extend([day_min, day_max])
                        else:
                            # Exact day match
                            ann_conditions.append("CAST(strftime('%d', COALESCE(e.date_taken, MIN(unixepoch(m.created_time), unixepoch(m.modified_time))), 'unixepoch', 'localtime') AS INTEGER) = ?")
                            params.append(day_int)
                    except ValueError:
                        _LOGGER.warning("Invalid anniversary_day parameter: %s", anniversary_day)
                # else: wildcard "*" means any day - no condition added
                
                # Month matching (no window for month)
                if anniversary_month and anniversary_month != "*":
                    try:
                        month_int = int(anniversary_month)
                        ann_conditions.append("CAST(strftime('%m', COALESCE(e.date_taken, MIN(unixepoch(m.created_time), unixepoch(m.modified_time))), 'unixepoch', 'localtime') AS INTEGER) = ?")
                        params.append(month_int)
                    except ValueError:
                        _LOGGER.warning("Invalid anniversary_month parameter: %s", anniversary_month)
                # else: wildcard "*" means any month - no condition added
                
                if ann_conditions:
                    query += " AND (" + " AND ".join(ann_conditions) + ")"
            
            query += " ORDER BY RANDOM() LIMIT ?"
            params.append(int(count))
            
            # Debug logging removed to prevent excessive logs during slideshow
            
            async with self._db.execute(query, tuple(params)) as cursor:
                rows = await cursor.fetchall()
            
            # Convert rows to dicts and add geocoding status
            result = []
            for row in rows:
                item = dict(row)
                # Add progressive geocoding flags
                item['has_coordinates'] = item.get('latitude') is not None and item.get('longitude') is not None
                item['is_geocoded'] = item.get('location_city') is not None
                result.append(item)
            
            return result
    
    async def _get_random_excluding(
        self,
        count: int,
        exclude_ids: list[int],
        folder: str | None = None,
        recursive: bool = True,
        file_type: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        timestamp_from: int | None = None,
        timestamp_to: int | None = None,
        anniversary_month: str | None = None,
        anniversary_day: str | None = None,
        anniversary_window_days: int = 0,
        favorites_only: bool = False,
        auto_select_burst_favorite: bool = False
    ) -> list[dict]:
        """Get random files excluding specified IDs (helper for priority queue).
        
        Args:
            count: Number of files to return
            exclude_ids: List of file IDs to exclude
            folder: Optional folder filter
            recursive: If False, only match exact folder (no subfolders)
            file_type: Optional file type filter
            date_from: Optional date from filter
            date_to: Optional date to filter
            timestamp_from: Optional timestamp from filter (takes precedence)
            timestamp_to: Optional timestamp to filter (takes precedence)
            anniversary_month: Filter by month (1-12) or "*" for any
            anniversary_day: Filter by day (1-31) or "*" for any
            anniversary_window_days: Expand anniversary match by ±N days
            
        Returns:
            List of random file records excluding specified IDs
        """
        query = """
            SELECT 
                m.*,
                e.date_taken,
                e.latitude,
                e.longitude,
                e.location_name,
                e.location_city,
                e.location_state,
                e.location_country,
                e.is_favorited,
                e.camera_make,
                e.camera_model
            FROM media_files m
            LEFT JOIN exif_data e ON m.id = e.file_id
            WHERE 1=1
              AND m.folder NOT LIKE '%/_Junk%'
              AND m.folder NOT LIKE '%/_Edit%'
        """
        params = []
        
        # Exclude new files already selected
        if exclude_ids:
            # Ensure only integers are used in exclude_ids
            safe_exclude_ids = [int(x) for x in exclude_ids if isinstance(x, int) or (isinstance(x, str) and x.isdigit())]
            if len(safe_exclude_ids) != len(exclude_ids):
                _LOGGER.warning("Some exclude_ids were not integers and have been ignored: %s", set(exclude_ids) - set(safe_exclude_ids))
            if safe_exclude_ids:
                placeholders = ','.join('?' * len(safe_exclude_ids))
                query += f" AND m.id NOT IN ({placeholders})"
                params.extend(safe_exclude_ids)
        
        if folder:
            if recursive:
                # Recursive: match folder and all subfolders (exact OR subpath)
                query += " AND (LOWER(m.folder) = LOWER(?) OR LOWER(m.folder) LIKE LOWER(?))"
                params.extend([folder.rstrip('/'), folder.rstrip('/') + '/%'])
            else:
                # Non-recursive: exact folder match only
                query += " AND LOWER(m.folder) = LOWER(?)"
                params.append(folder)
        
        if file_type:
            query += " AND m.file_type = ?"
            params.append(file_type.lower())
        
        if favorites_only:
            query += " AND e.is_favorited = 1"

        if auto_select_burst_favorite:
            query += (
                " AND NOT (COALESCE(e.burst_count, 0) > 0"
                " AND COALESCE(e.is_favorited, 0) = 0"
                " AND e.burst_favorites IS NOT NULL)"
            )
        
        # Timestamp filtering (takes precedence over date filtering)
        if timestamp_from is not None:
            query += " AND COALESCE(e.date_taken, MIN(unixepoch(m.created_time), unixepoch(m.modified_time))) >= ?"
            params.append(timestamp_from)
        elif date_from is not None:
            # Validate date_from is a valid date string
            try:
                date_from_str = str(date_from) if not isinstance(date_from, str) else date_from
                dt = datetime.strptime(date_from_str, "%Y-%m-%d")
                # Convert to Unix timestamp using server local time (matches how EXIF timestamps are stored)
                timestamp = int(dt.timestamp())
                query += " AND COALESCE(e.date_taken, MIN(unixepoch(m.created_time), unixepoch(m.modified_time))) >= ?"
                params.append(timestamp)
            except (ValueError, TypeError) as e:
                _LOGGER.warning("Invalid date_from parameter: %s - %s", date_from, e)
        
        if timestamp_to is not None:
            query += " AND COALESCE(e.date_taken, MIN(unixepoch(m.created_time), unixepoch(m.modified_time))) <= ?"
            params.append(timestamp_to)
        elif date_to is not None:
            # Validate date_to is a valid date string
            try:
                date_to_str = str(date_to) if not isinstance(date_to, str) else date_to
                dt = datetime.strptime(date_to_str, "%Y-%m-%d")
                # Convert to Unix timestamp using server local time (end of local day = start of next day minus 1)
                timestamp = int((dt + timedelta(days=1)).timestamp()) - 1
                query += " AND COALESCE(e.date_taken, MIN(unixepoch(m.created_time), unixepoch(m.modified_time))) <= ?"
                params.append(timestamp)
            except (ValueError, TypeError) as e:
                _LOGGER.warning("Invalid date_to parameter: %s - %s", date_to, e)
        
        # Anniversary filtering: Match month/day across years (supports wildcards)
        if anniversary_month is not None or anniversary_day is not None:
            ann_conditions = []
            
            # Apply window to day if specified
            if anniversary_day and anniversary_day != "*":
                try:
                    day_int = int(anniversary_day)
                    if anniversary_window_days > 0:
                        day_min = max(1, day_int - anniversary_window_days)
                        day_max = min(31, day_int + anniversary_window_days)
                        ann_conditions.append("CAST(strftime('%d', COALESCE(e.date_taken, MIN(unixepoch(m.created_time), unixepoch(m.modified_time))), 'unixepoch', 'localtime') AS INTEGER) BETWEEN ? AND ?")
                        params.extend([day_min, day_max])
                    else:
                        ann_conditions.append("CAST(strftime('%d', COALESCE(e.date_taken, MIN(unixepoch(m.created_time), unixepoch(m.modified_time))), 'unixepoch', 'localtime') AS INTEGER) = ?")
                        params.append(day_int)
                except ValueError:
                    _LOGGER.warning("Invalid anniversary_day parameter: %s", anniversary_day)
            
            # Month matching (no window for month)
            if anniversary_month and anniversary_month != "*":
                try:
                    month_int = int(anniversary_month)
                    ann_conditions.append("CAST(strftime('%m', COALESCE(e.date_taken, MIN(unixepoch(m.created_time), unixepoch(m.modified_time))), 'unixepoch', 'localtime') AS INTEGER) = ?")
                    params.append(month_int)
                except ValueError:
                    _LOGGER.warning("Invalid anniversary_month parameter: %s", anniversary_month)
            
            if ann_conditions:
                query += " AND (" + " AND ".join(ann_conditions) + ")"
        
        query += " ORDER BY RANDOM() LIMIT ?"
        params.append(int(count))
        
        async with self._db.execute(query, tuple(params)) as cursor:
            rows = await cursor.fetchall()
        
        result = []
        for row in rows:
            item = dict(row)
            item['has_coordinates'] = item.get('latitude') is not None and item.get('longitude') is not None
            item['is_geocoded'] = item.get('location_city') is not None
            result.append(item)
        
        return result
    
    async def get_ordered_files(
        self,
        count: int = 50,
        folder: str | None = None,
        recursive: bool = True,
        file_type: str | None = None,
        order_by: str = "date_taken",
        order_direction: str = "desc",
        after_value: str | int | float | None = None,
        after_id: int | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        timestamp_from: int | None = None,
        timestamp_to: int | None = None,
    ) -> list[dict]:
        """Get ordered media files with configurable sort field and direction.
        
        Recursive mode sorts across ALL files regardless of folder boundaries.
        
        Args:
            count: Maximum number of files to return
            folder: Filter by folder path
            recursive: Include subfolders (sorts across all files when true)
            file_type: Filter by file type ('image' or 'video')
            order_by: Sort field - 'date_taken', 'filename', 'path', 'modified_time'
            order_direction: Sort direction - 'asc' or 'desc'
            after_value: Cursor for pagination - return items AFTER this value
            after_id: Secondary cursor (file ID) for tie-breaking when values are equal
            date_from: Filter by date >= this value (YYYY-MM-DD). Uses EXIF date_taken if available, falls back to created_time.
            date_to: Filter by date <= this value (YYYY-MM-DD). Uses EXIF date_taken if available, falls back to created_time.
            timestamp_from: Filter by timestamp >= this value (Unix timestamp in seconds). Takes precedence over date_from.
            timestamp_to: Filter by timestamp <= this value (Unix timestamp in seconds). Takes precedence over date_to.
            
        Returns:
            List of ordered file records with metadata
        """
        query = """
            SELECT 
                m.*,
                e.date_taken,
                e.latitude,
                e.longitude,
                e.location_name,
                e.location_city,
                e.location_state,
                e.location_country,
                e.is_favorited,
                e.camera_make,
                e.camera_model
            FROM media_files m
            LEFT JOIN exif_data e ON m.id = e.file_id
            WHERE 1=1
              AND m.folder NOT LIKE '%/_Junk%'
              AND m.folder NOT LIKE '%/_Edit%'
        """
        params = []
        
        if folder:
            if recursive:
                # Include subfolders (exact OR subpath)
                query += " AND (LOWER(m.folder) = LOWER(?) OR LOWER(m.folder) LIKE LOWER(?))"
                params.extend([folder.rstrip('/'), folder.rstrip('/') + '/%'])
            else:
                # Exact folder match only
                query += " AND LOWER(m.folder) = LOWER(?)"
                params.append(folder)
        
        if file_type:
            query += " AND m.file_type = ?"
            params.append(file_type.lower())
        
        # Date range filtering
        if timestamp_from is not None:
            query += " AND COALESCE(e.date_taken, MIN(unixepoch(m.created_time), unixepoch(m.modified_time))) >= ?"
            params.append(timestamp_from)
        elif date_from is not None:
            try:
                date_from_str = str(date_from) if not isinstance(date_from, str) else date_from
                dt = datetime.strptime(date_from_str, "%Y-%m-%d")
                timestamp = int(dt.timestamp())
                query += " AND COALESCE(e.date_taken, MIN(unixepoch(m.created_time), unixepoch(m.modified_time))) >= ?"
                params.append(timestamp)
            except (ValueError, TypeError) as e:
                _LOGGER.warning("Invalid date_from parameter: %s - %s", date_from, e)
        
        if timestamp_to is not None:
            query += " AND COALESCE(e.date_taken, MIN(unixepoch(m.created_time), unixepoch(m.modified_time))) <= ?"
            params.append(timestamp_to)
        elif date_to is not None:
            try:
                date_to_str = str(date_to) if not isinstance(date_to, str) else date_to
                dt = datetime.strptime(date_to_str, "%Y-%m-%d")
                timestamp = int((dt + timedelta(days=1)).timestamp()) - 1
                query += " AND COALESCE(e.date_taken, MIN(unixepoch(m.created_time), unixepoch(m.modified_time))) <= ?"
                params.append(timestamp)
            except (ValueError, TypeError) as e:
                _LOGGER.warning("Invalid date_to parameter: %s - %s", date_to, e)
        
        # Use explicit whitelist mapping for sort fields and directions
        allowed_sort_fields = {
            "date_taken": "COALESCE(e.date_taken, MIN(unixepoch(m.created_time), unixepoch(m.modified_time)))",
            "filename": "m.filename",
            "path": "m.folder || '/' || m.filename",
            "modified_time": "unixepoch(m.modified_time)",
        }
        allowed_directions = {
            "asc": "ASC",
            "desc": "DESC",
        }
        sort_field = allowed_sort_fields.get(order_by, "COALESCE(e.date_taken, MIN(unixepoch(m.created_time), unixepoch(m.modified_time)))")
        direction = allowed_directions.get(order_direction.lower(), "DESC")
        
        # v1.5.10: Compound cursor pagination using (sort_field, id)
        # This handles cases where multiple files have the same date_taken
        if after_value is not None:
            if after_id is not None:
                # Compound cursor: items where (sort_field < after_value) OR (sort_field = after_value AND id < after_id)
                # This ensures we skip items we've already seen even with duplicate sort values
                if direction == "DESC":
                    query += f" AND (({sort_field} < ?) OR ({sort_field} = ? AND m.id < ?))"
                    params.extend([after_value, after_value, after_id])
                else:
                    query += f" AND (({sort_field} > ?) OR ({sort_field} = ? AND m.id > ?))"
                    params.extend([after_value, after_value, after_id])
            else:
                # Fallback to simple cursor if no after_id provided
                if direction == "DESC":
                    query += f" AND {sort_field} < ?"
                else:
                    query += f" AND {sort_field} > ?"
                params.append(after_value)
        
        # Order by sort_field, then by id for stable ordering
        query += f" ORDER BY {sort_field} {direction}, m.id {direction} LIMIT ?"
        params.append(int(count))
        
        # Debug logging removed to prevent excessive logs during slideshow
        
        async with self._db.execute(query, tuple(params)) as cursor:
            rows = await cursor.fetchall()
        
        # Convert rows to dicts and add geocoding status
        result = []
        for row in rows:
            item = dict(row)
            item['has_coordinates'] = item.get('latitude') is not None and item.get('longitude') is not None
            item['is_geocoded'] = item.get('location_city') is not None
            result.append(item)
        
        return result
    
    async def get_file_by_path(self, file_path: str) -> dict | None:
        """Get file metadata by full path.
        
        Args:
            file_path: Full path to the file
            
        Returns:
            File record with metadata, or None if not found
        """
        async with self._db.execute(
            "SELECT * FROM media_files WHERE path = ?",
            (file_path,)
        ) as cursor:
            row = await cursor.fetchone()
        
        if not row:
            return None
        
        # Get base file data
        file_data = dict(row)
        
        # Get EXIF data if available (join via file_id)
        async with self._db.execute(
            """SELECT e.* FROM exif_data e 
               JOIN media_files m ON e.file_id = m.id 
               WHERE m.path = ?""",
            (file_path,)
        ) as cursor:
            exif_row = await cursor.fetchone()
        
        if exif_row:
            file_data['exif'] = dict(exif_row)
        
        return file_data

    async def get_burst_photos_by_burst_id(
        self,
        burst_id: str,
        reference_date_taken: int,
        sort_order: str = "time_asc",
    ) -> list[dict]:
        """Fast path: get burst photos by pre-indexed burst_id.

        Used when index_burst_groups has already computed burst groups and stored
        burst_id on each member. Returns the same column set as get_burst_photos
        including seconds_offset anchored to reference_date_taken.

        Args:
            burst_id:             The burst_id value from the reference file's exif row.
            reference_date_taken: Unix timestamp of the reference file (for seconds_offset).
            sort_order:           'time_asc' or 'time_desc'.

        Returns:
            List of dicts matching the shape returned by get_burst_photos.
        """
        order = "DESC" if sort_order == "time_desc" else "ASC"
        query = f"""
            SELECT
                m.id,
                m.path,
                m.filename,
                m.folder,
                m.file_type,
                m.file_size,
                m.modified_time,
                e.date_taken,
                e.camera_make,
                e.camera_model,
                e.latitude,
                e.longitude,
                e.location_city,
                e.location_state,
                e.location_country,
                e.is_favorited,
                e.rating,
                (e.date_taken - ?) AS seconds_offset
            FROM media_files m
            JOIN exif_data e ON m.id = e.file_id
            WHERE e.burst_id = ?
            ORDER BY e.date_taken {order}
        """
        async with self._db.execute(query, [reference_date_taken, burst_id]) as cursor:
            rows = await cursor.fetchall()
        result = [dict(row) for row in rows]
        _LOGGER.debug(
            "get_burst_photos_by_burst_id: burst_id=%s, found %d photos", burst_id, len(result)
        )
        return result

    async def get_burst_photos(
        self,
        reference_path: str,
        time_window_seconds: int = 10,
        prefer_same_location: bool = True,
        location_tolerance_meters: int = 50,
        sort_order: str = "time_asc"
    ) -> list[dict]:
        """Get burst photos taken near the same time as a reference photo.

        Uses iterative range expansion to find the complete burst group regardless
        of which photo in the burst is used as the reference. After each query the
        search range is widened to [min_found - window, max_found + window] and the
        query is repeated until no new paths appear. This guarantees that a photo
        near either edge of the burst still returns the full group.

        The seconds_offset column and GPS filter are always anchored to the original
        reference photo so results remain comparable across different reference choices.

        Args:
            reference_path: Path to the reference photo
            time_window_seconds: Maximum gap in seconds between consecutive burst photos (default: 10)
            prefer_same_location: Only include photos at the same GPS location (default: True)
            location_tolerance_meters: GPS tolerance in meters (default: 50)
            sort_order: Sort order - 'time_asc' or 'time_desc' (default: time_asc)

        Returns:
            List of burst photos with metadata
        """
        # Get reference photo metadata
        reference_file = await self.get_file_by_path(reference_path)
        if not reference_file:
            _LOGGER.error("Reference file not found: %s", reference_path)
            return []

        # Extract EXIF data from nested object
        exif_data = reference_file.get('exif', {})
        if not exif_data:
            _LOGGER.error("Reference file has no EXIF data: %s", reference_path)
            return []

        reference_date_taken = exif_data.get('date_taken')
        if not reference_date_taken:
            _LOGGER.error("Reference file has no date_taken in EXIF: %s", reference_path)
            return []

        reference_latitude = exif_data.get('latitude')
        reference_longitude = exif_data.get('longitude')
        use_location = bool(reference_latitude is not None and reference_longitude is not None and prefer_same_location)

        _LOGGER.info(
            "Burst detection: ref_date=%s, location_present=%s, window=%ds",
            reference_date_taken, use_location, time_window_seconds
        )

        # Build base SELECT. seconds_offset is always relative to the original reference
        # so the caller gets consistent timing deltas regardless of which iteration found
        # a given photo.
        base_query = """
            SELECT
                m.id,
                m.path,
                m.filename,
                m.folder,
                m.file_type,
                m.file_size,
                m.modified_time,
                e.date_taken,
                e.camera_make,
                e.camera_model,
                e.latitude,
                e.longitude,
                e.location_city,
                e.location_state,
                e.location_country,
                e.is_favorited,
                e.rating,
                (e.date_taken - ?) AS seconds_offset
        """

        if use_location:
            base_query += """,
                (6371000 * acos(
                    cos(radians(?)) * cos(radians(e.latitude)) *
                    cos(radians(e.longitude) - radians(?)) +
                    sin(radians(?)) * sin(radians(e.latitude))
                )) AS distance_meters
            """

        base_query += """
            FROM media_files m
            JOIN exif_data e ON m.id = e.file_id
            WHERE e.date_taken IS NOT NULL
              AND e.date_taken BETWEEN ? AND ?
        """

        if use_location:
            base_query += """
              AND (6371000 * acos(
                  cos(radians(?)) * cos(radians(e.latitude)) *
                  cos(radians(e.longitude) - radians(?)) +
                  sin(radians(?)) * sin(radians(e.latitude))
              )) <= ?
            """

        if sort_order == "time_desc":
            base_query += " ORDER BY e.date_taken DESC"
        else:
            base_query += " ORDER BY e.date_taken ASC"

        # Iterative expansion: start with ±window around the reference timestamp,
        # then widen to cover the earliest/latest found photo each time new photos appear.
        range_min = reference_date_taken - time_window_seconds
        range_max = reference_date_taken + time_window_seconds
        found_paths: set = set()
        result_rows: list = []
        max_iterations = 20

        for iteration in range(max_iterations):
            # seconds_offset anchor is always the original reference
            params = [reference_date_taken]
            if use_location:
                params.extend([reference_latitude, reference_longitude, reference_latitude])
            params.extend([range_min, range_max])
            if use_location:
                params.extend([
                    reference_latitude,
                    reference_longitude,
                    reference_latitude,
                    location_tolerance_meters
                ])

            _LOGGER.debug(
                "Burst query iteration %d: range=[%s, %s]",
                iteration + 1, range_min, range_max
            )
            async with self._db.execute(base_query, params) as cursor:
                rows = await cursor.fetchall()

            row_dicts = [dict(row) for row in rows]
            new_paths = {r['path'] for r in row_dicts} - found_paths

            if not new_paths:
                _LOGGER.debug(
                    "Burst detection converged after %d iteration(s), %d photos",
                    iteration + 1, len(result_rows)
                )
                break

            # Absorb the newly found photos and widen the search range
            found_paths |= new_paths
            result_rows = row_dicts

            all_times = [r['date_taken'] for r in row_dicts if r.get('date_taken')]
            if all_times:
                range_min = min(all_times) - time_window_seconds
                range_max = max(all_times) + time_window_seconds
        else:
            _LOGGER.warning(
                "Burst detection hit max iterations (%d) for %s",
                max_iterations, reference_path
            )

        _LOGGER.debug("Burst query returned %d rows (stable)", len(result_rows))
        return result_rows
    
    async def get_file_by_id(self, file_id: int) -> dict | None:
        """Get file metadata by database ID.
        
        Args:
            file_id: Database ID of the file
            
        Returns:
            File record with metadata, or None if not found
        """
        async with self._db.execute(
            "SELECT * FROM media_files WHERE id = ?",
            (file_id,)
        ) as cursor:
            row = await cursor.fetchone()
        
        return dict(row) if row else None

    async def search_files_by_path(self, path_fragment: str, limit: int = 5) -> list:
        """Find files whose path contains *path_fragment* (case-insensitive LIKE).

        Args:
            path_fragment: Substring to search for in the path column.
            limit: Maximum number of results to return.

        Returns:
            List of file records (dicts) matching the fragment.
        """
        pattern = f"%{path_fragment}%"
        async with self._db.execute(
            "SELECT * FROM media_files WHERE path LIKE ? COLLATE NOCASE LIMIT ?",
            (pattern, limit),
        ) as cursor:
            rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def get_exif_by_file_id(self, file_id: int) -> dict | None:
        """Get EXIF data for a file by ID.
        
        Args:
            file_id: Database ID of the file
            
        Returns:
            EXIF data dictionary, or None if not found
        """
        async with self._db.execute(
            "SELECT * FROM exif_data WHERE file_id = ?",
            (file_id,)
        ) as cursor:
            row = await cursor.fetchone()
        
        return dict(row) if row else None
    
    async def update_favorite(self, file_path: str, is_favorite: bool) -> bool:
        """Update favorite status for a file.
        
        Args:
            file_path: Full path to the file
            is_favorite: True to mark as favorite, False to unmark
            
        Returns:
            True if successful, False if file not found
        """
        favorite_value = 1 if is_favorite else 0
        rating_value = 5 if is_favorite else 0
        
        # Update media_files table - set both is_favorited and rating
        async with self._db.execute(
            "UPDATE media_files SET is_favorited = ?, rating = ? WHERE path = ?",
            (favorite_value, rating_value, file_path)
        ) as cursor:
            rows_affected = cursor.rowcount
        
        # CRITICAL: Also update exif_data table - this is what get_random_files queries!
        # exif_data uses file_id (FK to media_files.id), so we need a subquery
        async with self._db.execute(
            """UPDATE exif_data 
               SET is_favorited = ?, rating = ?
               WHERE file_id = (SELECT id FROM media_files WHERE path = ?)""",
            (favorite_value, rating_value, file_path)
        ) as cursor:
            pass  # Context manager ensures proper cleanup
        
        await self._db.commit()
        
        if rows_affected > 0:
            return True
        else:
            _LOGGER.warning("File not found in database: %s", file_path)
            return False
    
    async def update_burst_metadata(self, burst_paths: list, favorited_paths: list) -> int:
        """Update burst_favorites and burst_count metadata for all files in a burst group.
        
        Args:
            burst_paths: List of all file paths in the burst
            favorited_paths: List of file paths that were marked as favorites
            
        Returns:
            Number of files successfully updated
        """
        import json
        
        # Store favorited filenames (not full paths) for portability
        favorited_filenames = [Path(p).name for p in favorited_paths]
        favorites_json = json.dumps(favorited_filenames) if favorited_filenames else None
        burst_count = len(burst_paths)
        
        updated_count = 0
        
        for file_path in burst_paths:
            try:
                # Update exif_data table with burst_favorites JSON and burst_count
                async with self._db.execute(
                    """UPDATE exif_data 
                       SET burst_favorites = ?, burst_count = ?
                       WHERE file_id = (SELECT id FROM media_files WHERE path = ?)""",
                    (favorites_json, burst_count, file_path)
                ) as cursor:
                    if cursor.rowcount > 0:
                        updated_count += 1
                        
            except Exception as e:
                _LOGGER.warning("Failed to update burst metadata for %s: %s", file_path, e)
        
        await self._db.commit()
        
        _LOGGER.debug(
            "Updated burst metadata for %d/%d files (burst_count=%d, %d favorited)", 
            updated_count, 
            len(burst_paths),
            burst_count,
            len(favorited_filenames)
        )
        
        return updated_count
    
    async def index_burst_groups(
        self,
        folder: str | None = None,
        time_window_seconds: int = 10,
        location_tolerance_meters: int = 50,
        min_group_size: int = 2,
        overwrite_existing: bool = True,
        progress_callback=None,
    ) -> dict:
        """Scan the library and write burst_count / burst_favorites to every file in every
        detected burst group.

        Algorithm (O(n log n)):
          1. Stream rows with date_taken (+ optional GPS), ordered by date_taken ASC,
             fetching FETCH_SIZE rows at a time — never loading the full library into memory.
          2. Walk the stream: consecutive photos within time_window_seconds form a group.
             When the gap exceeds the window, the current group is finalised immediately.
          3. GPS sub-clustering: when GPS is present for any member of a group, split the
             group into GPS clusters (using the same location_tolerance_meters radius).
             Photos without GPS are placed in their own temporal-only sub-group.
          4. Groups with fewer than min_group_size photos are ignored.
          5. burst_count = total members; burst_favorites = JSON list of filenames of
             members where is_favorited = 1.
          6. Write results in batches of WRITE_BATCH_SIZE to keep transactions short.

        Scale notes:
          - Designed for 200 K+ item libraries.
          - Uses a single sorted SELECT with no per-file round-trips.
          - Memory footprint: O(burst_size) — at most one temporal group in memory at a time.
          - Commit frequency: every WRITE_BATCH_SIZE rows updated to avoid large transactions.

        Args:
            folder:                   Only process files under this folder prefix (None = all).
            time_window_seconds:      Maximum gap between consecutive burst photos (default 10 s).
            location_tolerance_meters: GPS cluster radius in metres (default 50 m).
            min_group_size:           Minimum photos to constitute a burst group (default 2).
            overwrite_existing:       If False, skip files that already have burst_count set.
            progress_callback:        Optional async callable(groups_found, files_updated)
                                      called when a write batch is flushed.

        Returns:
            Dict with keys: groups_found, files_updated, files_skipped, errors
        """
        import json
        import math

        _LOGGER.info(
            "index_burst_groups: starting (folder=%s, window=%ds, location=%dm, min=%d)",
            folder or "all", time_window_seconds, location_tolerance_meters, min_group_size
        )

        # ------------------------------------------------------------------
        # 1. Clear stale burst data for all in-scope files (overwrite mode only)
        #
        # Without this, files previously in a large group (e.g. 15 s window) keep
        # their old burst_count when re-indexed with a narrower window — causing the
        # metadata header to show the old count while the live panel query finds fewer.
        # ------------------------------------------------------------------
        if overwrite_existing:
            clear_where = (
                "WHERE file_id IN ("
                "  SELECT e.file_id FROM exif_data e"
                "  JOIN media_files m ON m.id = e.file_id"
                "  WHERE e.date_taken IS NOT NULL"
            )
            clear_params: list = []
            if folder:
                clear_where += "  AND (m.folder = ? OR m.folder LIKE ?)"
                clear_params.extend([folder.rstrip('/'), folder.rstrip('/') + '/%'])
            clear_where += ")"
            await self._db.execute(
                f"UPDATE exif_data SET burst_count = NULL, burst_favorites = NULL, burst_id = NULL {clear_where}",
                clear_params,
            )
            await self._db.commit()
            _LOGGER.debug("index_burst_groups: cleared stale burst data for scope (folder=%s)", folder or "all")

        # ------------------------------------------------------------------
        # 2. Load all candidate rows (one query, sorted)
        # ------------------------------------------------------------------
        where_clause = "WHERE e.date_taken IS NOT NULL"
        params: list = []
        if folder:
            where_clause += " AND (m.folder = ? OR m.folder LIKE ?)"
            params.extend([folder.rstrip('/'), folder.rstrip('/') + '/%'])
        if not overwrite_existing:
            where_clause += " AND (e.burst_count IS NULL OR e.burst_count = 0)"

        query = f"""
            SELECT
                m.path,
                m.filename,
                e.date_taken,
                e.latitude,
                e.longitude,
                e.is_favorited,
                e.file_id
            FROM media_files m
            JOIN exif_data e ON m.id = e.file_id
            {where_clause}
            ORDER BY e.date_taken ASC
        """

        total_rows_seen = 0

        # ------------------------------------------------------------------
        # 2. Helper: GPS sub-clustering
        # ------------------------------------------------------------------
        def _gps_distance_m(lat1, lon1, lat2, lon2):
            """Haversine distance in metres between two GPS points."""
            R = 6_371_000
            φ1, φ2 = math.radians(lat1), math.radians(lat2)
            dφ = math.radians(lat2 - lat1)
            dλ = math.radians(lon2 - lon1)
            a = math.sin(dφ / 2) ** 2 + math.cos(φ1) * math.cos(φ2) * math.sin(dλ / 2) ** 2
            return R * 2 * math.asin(math.sqrt(a))

        def _gps_cluster(members):
            """Split a temporal group into GPS sub-clusters.

            Members without GPS are put in a single no-GPS cluster.
            Members with GPS are greedily assigned to the first existing cluster whose
            centroid is within location_tolerance_meters, otherwise start a new cluster.
            Returns a list of member-lists.
            """
            gps_clusters: list[list] = []
            centroids: list[tuple] = []
            no_gps: list = []

            for row in members:
                lat, lon = row["latitude"], row["longitude"]
                if lat is None or lon is None:
                    no_gps.append(row)
                    continue

                assigned = False
                for idx, (clat, clon) in enumerate(centroids):
                    if _gps_distance_m(lat, lon, clat, clon) <= location_tolerance_meters:
                        gps_clusters[idx].append(row)
                        n = len(gps_clusters[idx])
                        centroids[idx] = (
                            clat + (lat - clat) / n,
                            clon + (lon - clon) / n,
                        )
                        assigned = True
                        break
                if not assigned:
                    gps_clusters.append([row])
                    centroids.append((lat, lon))

            result = [c for c in gps_clusters if c]
            if no_gps:
                result.append(no_gps)
            return result

        # ------------------------------------------------------------------
        # 3. Streaming walk + incremental writes
        # ------------------------------------------------------------------
        FETCH_SIZE = 1000      # rows fetched from DB per round-trip
        WRITE_BATCH_SIZE = 500 # rows per commit

        groups_found = 0
        files_updated = 0
        errors = 0
        pending_writes: list[tuple] = []  # (favorites_json, burst_count, burst_id, file_id)
        current_group: list = []

        async def _flush_writes():
            nonlocal files_updated, errors
            if not pending_writes:
                return
            try:
                await self._db.executemany(
                    "UPDATE exif_data SET burst_favorites = ?, burst_count = ?, burst_id = ? WHERE file_id = ?",
                    pending_writes,
                )
                files_updated += len(pending_writes)
            except Exception as exc:
                _LOGGER.warning("index_burst_groups: batch update error: %s", exc)
                errors += len(pending_writes)
            await self._db.commit()
            pending_writes.clear()

        async def _commit_group(members):
            nonlocal groups_found
            clusters = _gps_cluster(members) if any(
                r.get("latitude") is not None for r in members
            ) else [members]

            for cluster in clusters:
                if len(cluster) < min_group_size:
                    continue
                groups_found += 1
                burst_count = len(cluster)
                favorited_filenames = [r["filename"] for r in cluster if r.get("is_favorited")]
                favorites_json = json.dumps(favorited_filenames) if favorited_filenames else None
                burst_id = str(min(row["file_id"] for row in cluster))
                for row in cluster:
                    pending_writes.append((favorites_json, burst_count, burst_id, row["file_id"]))

            if len(pending_writes) >= WRITE_BATCH_SIZE:
                await _flush_writes()
                _LOGGER.debug(
                    "index_burst_groups: wrote batch — groups=%d, updated=%d",
                    groups_found, files_updated,
                )
                if progress_callback:
                    try:
                        await progress_callback(groups_found, files_updated)
                    except Exception:
                        pass

        async with self._db.execute(query, params) as cursor:
            while True:
                raw_batch = await cursor.fetchmany(FETCH_SIZE)
                if not raw_batch:
                    break
                total_rows_seen += len(raw_batch)
                for raw_row in raw_batch:
                    row = dict(raw_row)
                    if current_group:
                        prev_time = current_group[-1]["date_taken"]
                        curr_time = row["date_taken"]
                        if (
                            curr_time is not None
                            and prev_time is not None
                            and (curr_time - prev_time) <= time_window_seconds
                        ):
                            current_group.append(row)
                        else:
                            await _commit_group(current_group)
                            current_group = [row]
                    else:
                        current_group = [row]

        # Finalise the last group and flush any remaining writes
        if current_group:
            await _commit_group(current_group)
        if pending_writes:
            await _flush_writes()

        _LOGGER.info("index_burst_groups: processed %d rows", total_rows_seen)

        _LOGGER.info(
            "index_burst_groups: done — groups=%d, updated=%d, skipped=%d, errors=%d",
            groups_found, files_updated, total_rows_seen - files_updated, errors,
        )
        return {
            "groups_found": groups_found,
            "files_updated": files_updated,
            "files_skipped": total_rows_seen - files_updated,
            "errors": errors,
        }

    async def find_duplicate_files(
        self,
        folder: str | None = None,
        prefer_folders: list[str] | None = None,
    ) -> dict:
        """Find duplicate files within burst groups using file_size + date_taken + dimensions.

        Searches only within files that have a burst_id assigned (by index_burst_groups),
        grouping by (burst_id, file_size, date_taken, width, height).  Any combination
        with more than one member is a duplicate set.

        Keeper selection works at the folder-pair level to avoid scattering keepers
        randomly across two folders:

          1. All duplicate sets are collected.
          2. For each set whose members span exactly two folders, the folder pair is
             tallied.  The folder appearing as the majority contributor (more member
             files across all sets in that pair) becomes the keeper folder for the
             whole pair.  Tie-breaks: more favorited files → most-recently modified → alphabetically first path.
          3. If ``prefer_folders`` is supplied, any folder that matches one of those
             entries wins any pair it belongs to.  Matching is by full path or by
             path suffix (so ``/Camera Roll`` matches
             ``/media/homes/.../Camera Roll``).
             When both folders in a pair are preferred, the one matching the earliest
             entry in the list wins.
          4. Within each set the keeper is the member in the keeper folder that is
             most favorited / latest modified_time / first alphabetically.  All
             members in the other folder become duplicates.
          5. For sets where all members share the same folder (or span three or more
             folders) the classic per-file priority is used:
             favorited → latest modified_time → alphabetical path.

        Args:
            folder:         Optional folder prefix to restrict the search.
            prefer_folders: Ordered list of folder path entries.  Each entry can be a
                            full absolute path or a partial/suffix path.  Entries
                            earlier in the list take precedence over later entries.

        Returns:
            {
                "folder_pairs": [
                    {
                        "keeper_folder":    str,
                        "duplicate_folder": str,
                        "duplicate_sets":   int,
                        "total_duplicates": int,
                    }
                ],
                "sets": [
                    {
                        "burst_id":        str,
                        "file_size":       int,
                        "date_taken":      int,
                        "width":           int | None,
                        "height":          int | None,
                        "duplicate_count": int,
                        "keeper":   {"path": str, "folder": str, "file_id": int,
                                     "is_favorited": int, "modified_time": int},
                        "duplicates": [{"path": str, "folder": str, "file_id": int,
                                        "is_favorited": int, "modified_time": int}],
                    }
                ],
            }
        """
        from collections import defaultdict

        # Normalise prefer_folders — strip trailing slashes for consistent matching;
        # filter out entries that reduce to empty (e.g. "/" or whitespace) to avoid
        # matching every folder as preferred.
        _prefer_folders: list[str] = [p.rstrip('/').strip() for p in (prefer_folders or []) if p.rstrip('/').strip()]

        def _prefer_rank(folder_path: str) -> int:
            """Return the priority rank of folder_path (lower = higher priority).

            Each entry in _prefer_folders is matched as:
              - a full absolute path  (exact or ancestor prefix), OR
              - a path suffix         (entry can omit the leading base dirs)
            """
            for i, pf in enumerate(_prefer_folders):
                # Full-path match: exact or pf is an ancestor of folder_path
                if folder_path == pf or folder_path.startswith(pf + '/'):
                    return i
                # Suffix match: pf (with normalised leading slash) ends the folder path
                # or appears as an intermediate segment
                pf_as_suffix = '/' + pf.lstrip('/')
                if folder_path.endswith(pf_as_suffix) or (pf_as_suffix + '/') in folder_path:
                    return i
            return len(_prefer_folders)  # not preferred

        def _is_preferred(folder_path: str) -> bool:
            """Return True if folder_path matches any prefer entry."""
            return _prefer_rank(folder_path) < len(_prefer_folders)

        where = "WHERE e.burst_id IS NOT NULL AND m.file_size IS NOT NULL AND e.date_taken IS NOT NULL"
        params: list = []
        if folder:
            where += " AND (m.folder = ? OR m.folder LIKE ?)"
            params.extend([folder.rstrip('/'), folder.rstrip('/') + '/%'])

        query = f"""
            SELECT
                e.burst_id,
                m.file_size,
                e.date_taken,
                m.width,
                m.height,
                m.path,
                m.folder,
                m.filename,
                m.id          AS file_id,
                e.is_favorited,
                m.modified_time
            FROM media_files m
            JOIN exif_data e ON m.id = e.file_id
            {where}
            ORDER BY e.burst_id, m.file_size, e.date_taken, m.width, m.height, m.modified_time, m.path
        """

        async with self._db.execute(query, params) as cursor:
            rows = await cursor.fetchall()

        # ------------------------------------------------------------------
        # 1. Group rows into raw duplicate sets
        # ------------------------------------------------------------------
        # Primary pass: exact match on (burst_id, file_size, date_taken, width, height)
        raw_groups: dict[tuple, list[dict]] = defaultdict(list)
        for raw in rows:
            row = dict(raw)
            key = (row["burst_id"], row["file_size"], row["date_taken"], row["width"], row["height"])
            raw_groups[key].append(row)

        exact_sets = [members for members in raw_groups.values() if len(members) >= 2]

        # Secondary pass: filename-based match for singletons whose file sizes differ
        # by at most 1% (e.g. same photo uploaded twice with minor EXIF padding differences).
        # Only considers files not already matched by the primary pass.
        _FILE_SIZE_TOLERANCE = 0.01
        already_matched: set[int] = {m["file_id"] for members in exact_sets for m in members}
        fname_groups: dict[tuple, list[dict]] = defaultdict(list)
        for raw in rows:
            row = dict(raw)
            if row["file_id"] in already_matched:
                continue
            fname_key = (row["burst_id"], row["filename"], row["date_taken"], row["width"], row["height"])
            fname_groups[fname_key].append(row)

        filename_sets = []
        for members in fname_groups.values():
            if len(members) < 2:
                continue
            sizes = [m["file_size"] for m in members if m["file_size"] is not None]
            if len(sizes) == len(members):
                max_sz, min_sz = max(sizes), min(sizes)
                if max_sz > 0 and (max_sz - min_sz) / max_sz > _FILE_SIZE_TOLERANCE:
                    continue  # Size difference too large — not a duplicate
            filename_sets.append(members)

        if filename_sets:
            _LOGGER.debug(
                "find_duplicate_files: %d additional sets found via filename match",
                len(filename_sets),
            )

        raw_sets = exact_sets + filename_sets

        def _safe_mtime(v) -> int:
            """Coerce modified_time to int; returns 0 for NULL or non-numeric text."""
            if v is None:
                return 0
            try:
                return int(v)
            except (ValueError, TypeError):
                return 0

        # ------------------------------------------------------------------
        # 2. Tally folder-pair votes and per-folder stats
        # ------------------------------------------------------------------
        # pair_stats[pair][folder] = {"count": int, "fav": int, "max_mtime": int}
        pair_stats: dict[tuple, dict[str, dict]] = {}
        for members in raw_sets:
            unique_folders = sorted(set(m["folder"] for m in members))
            if len(unique_folders) != 2:
                continue
            pair = tuple(unique_folders)
            if pair not in pair_stats:
                pair_stats[pair] = {
                    unique_folders[0]: {"count": 0, "fav": 0, "max_mtime": 0},
                    unique_folders[1]: {"count": 0, "fav": 0, "max_mtime": 0},
                }
            for m in members:
                f = m["folder"]
                if f in pair_stats[pair]:
                    pair_stats[pair][f]["count"] += 1
                    if m["is_favorited"]:
                        pair_stats[pair][f]["fav"] += 1
                    mtime = _safe_mtime(m["modified_time"])
                    if mtime > pair_stats[pair][f]["max_mtime"]:
                        pair_stats[pair][f]["max_mtime"] = mtime

        # ------------------------------------------------------------------
        # 3. Decide keeper folder per pair
        # ------------------------------------------------------------------
        keeper_for_pair: dict[tuple, str] = {}
        for pair, stats in pair_stats.items():
            f0, f1 = pair
            s0, s1 = stats[f0], stats[f1]
            if _prefer_folders and any(_is_preferred(f) for f in pair):
                # When one or both folders are preferred, pick the one matching the
                # earliest (highest-priority) entry in _prefer_folders.  Rank uses
                # the same full-path / suffix matching as _is_preferred.
                preferred_in_pair = sorted(
                    [f for f in pair if _is_preferred(f)],
                    key=_prefer_rank,
                )
                keeper_for_pair[pair] = preferred_in_pair[0]
            elif s0["count"] > s1["count"]:
                keeper_for_pair[pair] = f0
            elif s1["count"] > s0["count"]:
                keeper_for_pair[pair] = f1
            elif s0["fav"] > s1["fav"]:
                keeper_for_pair[pair] = f0
            elif s1["fav"] > s0["fav"]:
                keeper_for_pair[pair] = f1
            elif s0["max_mtime"] >= s1["max_mtime"]:
                # Prefer the folder with the most recently modified file —
                # files may have been renamed/reorganised after original capture.
                keeper_for_pair[pair] = f0
            else:
                keeper_for_pair[pair] = f1

        # ------------------------------------------------------------------
        # 4. Build result sets with folder-pair-aware keeper assignment
        # ------------------------------------------------------------------
        def _per_file_sort(m):
            # Prefer: favorited first, then latest modified_time (negated for ascending sort),
            # then alphabetical path as final tiebreaker.
            # Latest modified_time is preferred because files may have been renamed or
            # reorganised after the original capture (e.g. "recycling schedule.jpg").
            mtime = _safe_mtime(m["modified_time"])
            return (
                0 if m["is_favorited"] else 1,
                -mtime,
                m["path"],
            )

        result_sets = []
        for members in raw_sets:
            unique_folders = sorted(set(m["folder"] for m in members))
            pair = tuple(unique_folders)

            if len(unique_folders) == 2 and pair in keeper_for_pair:
                kfolder = keeper_for_pair[pair]
                keeper_candidates = sorted(
                    [m for m in members if m["folder"] == kfolder], key=_per_file_sort
                )
                dup_candidates = [m for m in members if m["folder"] != kfolder]
                keeper = keeper_candidates[0]
                dups = keeper_candidates[1:] + dup_candidates
            else:
                # Same folder or 3+ folders — per-file priority
                sorted_m = sorted(members, key=_per_file_sort)
                keeper = sorted_m[0]
                dups = sorted_m[1:]

            result_sets.append({
                "burst_id": members[0]["burst_id"],
                "file_size": members[0]["file_size"],
                "date_taken": members[0]["date_taken"],
                "width": members[0]["width"],
                "height": members[0]["height"],
                "duplicate_count": len(members),
                "keeper": {
                    "path": keeper["path"],
                    "folder": keeper["folder"],
                    "file_id": keeper["file_id"],
                    "is_favorited": keeper["is_favorited"],
                    "modified_time": keeper["modified_time"],
                },
                "duplicates": [
                    {
                        "path": d["path"],
                        "folder": d["folder"],
                        "file_id": d["file_id"],
                        "is_favorited": d["is_favorited"],
                        "modified_time": d["modified_time"],
                    }
                    for d in dups
                ],
            })

        result_sets.sort(key=lambda g: g["duplicate_count"], reverse=True)

        # ------------------------------------------------------------------
        # 5. Build folder-pair summary
        # ------------------------------------------------------------------
        pair_summary = []
        for pair, kfolder in keeper_for_pair.items():
            dup_folder = pair[0] if pair[1] == kfolder else pair[1]
            sets_in_pair = [
                s for s in result_sets
                if s["keeper"]["folder"] == kfolder
                and any(d["folder"] == dup_folder for d in s["duplicates"])
            ]
            pair_summary.append({
                "keeper_folder": kfolder,
                "duplicate_folder": dup_folder,
                "duplicate_sets": len(sets_in_pair),
                "total_duplicates": sum(
                    sum(1 for d in s["duplicates"] if d["folder"] == dup_folder)
                    for s in sets_in_pair
                ),
            })
        pair_summary.sort(key=lambda p: p["total_duplicates"], reverse=True)

        total_dup_files = sum(len(s["duplicates"]) for s in result_sets)
        _LOGGER.info(
            "find_duplicate_files: %d sets, %d files to remove, %d folder pairs (scope=%s)",
            len(result_sets),
            total_dup_files,
            len(pair_summary),
            folder or "all",
        )
        return {
            "folder_pairs": pair_summary,
            "sets": result_sets,
        }

    async def delete_file(self, file_path: str) -> bool:
        """Delete file record from database.
        
        Args:
            file_path: Full path to the file
            
        Returns:
            True if successful, False if file not found
        """
        # First get file_id for deleting related records
        async with self._db.execute(
            "SELECT id FROM media_files WHERE path = ?",
            (file_path,)
        ) as cursor:
            row = await cursor.fetchone()
        
        if not row:
            _LOGGER.warning("File not found in database: %s", file_path)
            return False
        
        file_id = row[0]
        
        # Delete EXIF data first (foreign key)
        await self._db.execute(
            "DELETE FROM exif_data WHERE file_id = ?",
            (file_id,)
        )
        
        # Delete file record
        await self._db.execute(
            "DELETE FROM media_files WHERE id = ?",
            (file_id,)
        )
        
        await self._db.commit()
        return True
    
    async def record_file_move(
        self, 
        original_path: str, 
        new_path: str, 
        reason: str = None,
        request_id: str = None,
        status: str = MOVE_STATUS_COMPLETED,
        error: str = None,
        source_move_id: int = None,
        snapshot_json: str = None,
        settled: int = None,
        rating: int = None,
    ) -> None:
        """Record a file move (or queued move request) to move_history table.

        Args:
            original_path: Original file path
            new_path: New file path (for queued moves: expected destination)
            reason: Reason for move (e.g., "edit", "junk", "restore", "rate")
            request_id: Spool request id (spool mode only; None in direct mode)
            status: Move status (see MOVE_STATUS_* constants)
            error: Error message when status is failed
            source_move_id: For restore requests, the id of the junk/edit row being restored
            snapshot_json: JSON snapshot of the indexed DB rows for rollback on failure
            settled: 1 when no helper outcome is outstanding (default: request_id is None)
            rating: Requested star rating for 'rate' requests (0 or 5)
        """
        import time

        if settled is None:
            settled = 1 if request_id is None else 0
        now = int(time.time())
        await self._db.execute(
            """INSERT INTO move_history 
               (original_path, new_path, moved_at, move_reason, restored,
                request_id, status, error, updated_at, source_move_id,
                snapshot_json, settled, rating)
               VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                original_path, new_path, now, reason, request_id, status, error, now,
                source_move_id, snapshot_json, settled, rating,
            )
        )
        await self._db.commit()
        _LOGGER.debug(
            "Recorded move: %s -> %s (reason: %s, status: %s, request_id: %s)",
            original_path, new_path, reason, status, request_id
        )

    async def record_reserved_move(
        self,
        original_path: str,
        new_path: str,
        reason: str,
        request_id: str,
        snapshot_json: str = None,
    ) -> bool:
        """Record a pending move request only if no move for the path is queued.

        A spool move leaves the source on disk until the helper runs, so a second
        delete/edit of the same path could be queued before the first completes.
        The check and the insert are one statement, so only the first request
        reserves the path (and captures the DB snapshot used for rollback).
        """
        import time

        now = int(time.time())
        cursor = await self._db.execute(
            """INSERT INTO move_history
               (original_path, new_path, moved_at, move_reason, restored,
                request_id, status, error, updated_at, snapshot_json, settled)
               SELECT ?, ?, ?, ?, 0, ?, 'pending', NULL, ?, ?, 0
               WHERE NOT EXISTS (
                   SELECT 1 FROM move_history
                   WHERE original_path = ? AND restored = 0
                     AND status = 'pending'
                     AND move_reason IN ('junk', 'edit')
               )""",
            (
                original_path, new_path, now, reason, request_id, now, snapshot_json,
                original_path,
            ),
        )
        await self._db.commit()
        return cursor.rowcount > 0
    
    async def get_pending_restores(self, folder_path: str = None) -> list:
        """Get list of files that can be restored.
        
        Args:
            folder_path: Optional filter by destination folder (e.g., "_Edit")
            
        Returns:
            List of move history records that haven't been restored
        """
        # Exclude in-flight restore rows, cancelled/failed moves, and restore/rate
        # rows themselves (restore rows point at the original location, not a folder).
        base_where = (
            "restored = 0 "
            "AND (status IS NULL OR status NOT IN ('restore_pending', 'cancelled', 'failed')) "
            "AND (move_reason IS NULL OR move_reason NOT IN ('restore', 'rate'))"
        )
        if folder_path:
            query = f"""SELECT id, original_path, new_path, moved_at, move_reason, request_id, status,
                               snapshot_json
                      FROM move_history 
                      WHERE {base_where} AND new_path LIKE ?
                      ORDER BY moved_at DESC"""
            params = (f"%{folder_path}%",)
        else:
            query = f"""SELECT id, original_path, new_path, moved_at, move_reason, request_id, status,
                               snapshot_json
                      FROM move_history 
                      WHERE {base_where}
                      ORDER BY moved_at DESC"""
            params = ()
        
        async with self._db.execute(query, params) as cursor:
            rows = await cursor.fetchall()
        
        return [
            {
                "id": row[0],
                "original_path": row[1],
                "new_path": row[2],
                "moved_at": row[3],
                "move_reason": row[4],
                "request_id": row[5],
                "status": row[6],
                "snapshot_json": row[7],
            }
            for row in rows
        ]

    async def update_move_status(
        self,
        status: str,
        *,
        move_id: int = None,
        request_id: str = None,
        new_path: str = None,
        error: Any = _UNSET,
        settled: bool = None,
    ) -> bool:
        """Update the status (and optionally path/error/settled) of a move_history row.

        Args:
            status: New status value
            move_id: Target row id (alternative to request_id)
            request_id: Target row request id (alternative to move_id)
            new_path: Optional replacement for new_path (helper-reported destination)
            error: New error text; pass None to clear; omit to leave unchanged
            settled: True marks the row as having no outstanding helper outcome

        Returns:
            True if a row was updated
        """
        import time

        if move_id is None and request_id is None:
            raise ValueError("update_move_status requires move_id or request_id")

        set_clauses = ["status = ?", "updated_at = ?"]
        params: list = [status, int(time.time())]
        if new_path is not None:
            set_clauses.append("new_path = ?")
            params.append(new_path)
        if error is not _UNSET:
            set_clauses.append("error = ?")
            params.append(error)
        if settled is not None:
            set_clauses.append("settled = ?")
            params.append(1 if settled else 0)

        where = "id = ?" if move_id is not None else "request_id = ?"
        params.append(move_id if move_id is not None else request_id)

        cursor = await self._db.execute(
            f"UPDATE move_history SET {', '.join(set_clauses)} WHERE {where}",
            params,
        )
        await self._db.commit()
        updated = cursor.rowcount > 0
        _LOGGER.debug(
            "Updated move status (%s=%s) -> %s (updated=%s)",
            where, params[-1], status, updated
        )
        return updated

    async def mark_move_settled(
        self, *, move_id: int = None, request_id: str = None, new_path: str = None
    ) -> bool:
        """Mark a row as having no outstanding helper outcome (status unchanged)."""
        import time

        if move_id is None and request_id is None:
            raise ValueError("mark_move_settled requires move_id or request_id")
        set_clauses = ["settled = 1", "updated_at = ?"]
        params: list = [int(time.time())]
        if new_path is not None:
            set_clauses.append("new_path = ?")
            params.append(new_path)
        where = "id = ?" if move_id is not None else "request_id = ?"
        params.append(move_id if move_id is not None else request_id)
        cursor = await self._db.execute(
            f"UPDATE move_history SET {', '.join(set_clauses)} WHERE {where}", params
        )
        await self._db.commit()
        return cursor.rowcount > 0

    async def claim_move_for_restore(self, move_id: int) -> bool:
        """Atomically claim a completed junk/edit row for a restore request."""
        import time

        cursor = await self._db.execute(
            """UPDATE move_history
               SET status = 'restore_pending', updated_at = ?
               WHERE id = ?
                 AND restored = 0
                 AND (status = 'completed' OR status IS NULL)""",
            (int(time.time()), move_id),
        )
        await self._db.commit()
        return cursor.rowcount > 0

    async def claim_move_and_record_restore(
        self, move_id: int, original_path: str, request_id: str
    ) -> bool:
        """Claim a completed move and record its restore request row atomically.

        The claim (status restore_pending) and the request row are committed in
        one transaction, so an interruption cannot leave a source row waiting on
        a restore that was never recorded. It runs on its own connection so no
        other coroutine sharing the main connection can commit or roll back
        between the two statements.
        """
        import time

        now = int(time.time())
        conn = await aiosqlite.connect(self.db_path, timeout=30)
        try:
            await conn.execute("PRAGMA foreign_keys = ON")
            await conn.execute("BEGIN IMMEDIATE")
            cursor = await conn.execute(
                """UPDATE move_history
                   SET status = 'restore_pending', updated_at = ?
                   WHERE id = ?
                     AND restored = 0
                     AND (status = 'completed' OR status IS NULL)""",
                (now, move_id),
            )
            if cursor.rowcount == 0:
                await conn.rollback()
                return False
            await conn.execute(
                """INSERT INTO move_history
                   (original_path, new_path, moved_at, move_reason, restored,
                    request_id, status, error, updated_at, source_move_id, settled)
                   VALUES (?, ?, ?, 'restore', 0, ?, 'restore_pending', NULL, ?, ?, 0)""",
                (original_path, original_path, now, request_id, now, move_id),
            )
            await conn.commit()
        except Exception:
            try:
                await conn.rollback()
            except Exception:  # noqa: BLE001 - keep the original error
                pass
            raise
        finally:
            await conn.close()
        return True

    async def mark_move_unrestored(self, move_id: int) -> bool:
        """Clear the restored/acknowledged flag (a late move really happened)."""
        cursor = await self._db.execute(
            "UPDATE move_history SET restored = 0, restored_at = NULL WHERE id = ?",
            (move_id,),
        )
        await self._db.commit()
        return cursor.rowcount > 0

    async def release_restore_claim(self, move_id: int, status: str) -> bool:
        """Return a claimed row to its previous status if it is still claimed."""
        import time

        cursor = await self._db.execute(
            """UPDATE move_history
               SET status = ?, updated_at = ?
               WHERE id = ? AND status = 'restore_pending' AND restored = 0""",
            (status, int(time.time()), move_id),
        )
        await self._db.commit()
        return cursor.rowcount > 0

    async def clear_failed_restore(self, move_id: int) -> bool:
        """Mark a settled (not in-flight) row restored for clear_failed callers."""
        import time

        cursor = await self._db.execute(
            """UPDATE move_history
               SET restored = 1, restored_at = ?
               WHERE id = ?
                 AND (status IS NULL OR status NOT IN ('pending', 'restore_pending'))""",
            (int(time.time()), move_id),
        )
        await self._db.commit()
        return cursor.rowcount > 0

    async def get_pending_move_paths(self) -> set:
        """Return paths reserved by queued moves and in-flight restore requests."""
        async with self._db.execute(
            "SELECT original_path FROM move_history "
            "WHERE restored = 0 "
            "AND ((status = 'pending' AND (move_reason IS NULL OR move_reason != 'rate')) "
            "  OR (status = 'restore_pending' AND move_reason = 'restore'))"
        ) as cursor:
            rows = await cursor.fetchall()
        return {row[0] for row in rows}

    async def has_pending_move(self, file_path: str) -> bool:
        """True when a move for this path is queued or its restore is in flight."""
        async with self._db.execute(
            "SELECT 1 FROM move_history "
            "WHERE original_path = ? AND restored = 0 "
            "AND ((status = 'pending' AND (move_reason IS NULL OR move_reason != 'rate')) "
            "  OR (status = 'restore_pending' AND move_reason = 'restore')) LIMIT 1",
            (file_path,),
        ) as cursor:
            return await cursor.fetchone() is not None

    async def get_pending_requests(self) -> list[dict]:
        """Return unsettled spool requests (junk/edit/rate pending, restore in flight).

        Source rows waiting on a restore (junk/edit with status restore_pending)
        are not requests and are excluded.
        """
        async with self._db.execute(
            """SELECT id, original_path, new_path, move_reason, request_id, status,
                      source_move_id, rating
               FROM move_history
               WHERE request_id IS NOT NULL AND COALESCE(settled, 0) = 0
                 AND ((move_reason IN ('junk', 'edit', 'rate') AND status = 'pending')
                   OR (move_reason = 'restore' AND status = 'restore_pending'))
               ORDER BY id"""
        ) as cursor:
            rows = await cursor.fetchall()
        return [
            {
                "id": row[0],
                "original_path": row[1],
                "new_path": row[2],
                "move_reason": row[3],
                "request_id": row[4],
                "status": row[5],
                "source_move_id": row[6],
                "rating": row[7],
            }
            for row in rows
        ]

    async def get_failed_unreinstated_moves(self, older_than_ts: int) -> list[dict]:
        """Return failed junk/edit rows whose file has not been reinstated yet.

        A timeout or failure whose reinstatement could not complete (e.g. the
        media share was unavailable) stays failed, unsettled and un-restored so
        it can be retried independently of any helper result.
        """
        async with self._db.execute(
            """SELECT id, original_path, move_reason, snapshot_json, request_id
               FROM move_history
               WHERE status = 'failed' AND restored = 0
                 AND COALESCE(settled, 0) = 0
                 AND move_reason IN ('junk', 'edit')
                 AND COALESCE(updated_at, moved_at) < ?
               ORDER BY id""",
            (older_than_ts,),
        ) as cursor:
            rows = await cursor.fetchall()
        return [
            {
                "id": row[0],
                "original_path": row[1],
                "move_reason": row[2],
                "snapshot_json": row[3],
                "request_id": row[4],
            }
            for row in rows
        ]

    async def count_pending_moves(self, exclude_request_id: str = None) -> int:
        """Return the number of queued move requests without a result yet.

        Counts junk/edit requests (status 'pending') and restore requests
        (status 'restore_pending', move_reason 'restore'). Source rows waiting on
        a restore are excluded so nothing is double-counted; rate (rating write)
        requests are not moves and do not count against the move queue.
        """
        query = (
            "SELECT COUNT(*) FROM move_history "
            "WHERE ((status = 'pending' "
            "        AND (move_reason IS NULL OR move_reason != 'rate')) "
            "    OR (status = 'restore_pending' AND move_reason = 'restore'))"
        )
        params: tuple = ()
        if exclude_request_id is not None:
            query += " AND COALESCE(request_id, '') != ?"
            params = (exclude_request_id,)
        async with self._db.execute(query, params) as cursor:
            row = await cursor.fetchone()
        return row[0] if row else 0

    async def count_outstanding_moves(self, active_since: int = None) -> int:
        """Return active request rows still awaiting a helper outcome.

        Counts requests that are still queued or in flight (pending moves and
        restore requests). Locally cancelled requests and requests that timed
        out (status failed) are excluded so a decommissioned helper cannot block
        changing the spool folder or backend for ever; their late results still
        reconcile and settle them (``settled`` stays 0). ``active_since`` lets a
        caller that has no running reconciler (entry failed to load) apply the
        pending-timeout policy itself: rows older than the cutoff no longer count.
        """
        query = (
            "SELECT COUNT(*) FROM move_history "
            "WHERE request_id IS NOT NULL AND COALESCE(settled, 0) = 0 "
            "AND status IN ('pending', 'restore_pending')"
        )
        params: tuple = ()
        if active_since is not None:
            query += " AND COALESCE(updated_at, moved_at) >= ?"
            params = (active_since,)
        async with self._db.execute(query, params) as cursor:
            row = await cursor.fetchone()
        return row[0] if row else 0

    async def count_failed_moves(self) -> int:
        """Return the number of failed move requests (restore/rate rows excluded)."""
        async with self._db.execute(
            "SELECT COUNT(*) FROM move_history "
            "WHERE status = 'failed' AND restored = 0 "
            "AND (move_reason IS NULL OR move_reason NOT IN ('restore', 'rate'))"
        ) as cursor:
            row = await cursor.fetchone()
        return row[0] if row else 0

    @staticmethod
    def _move_row_to_dict(row) -> dict | None:
        if row is None:
            return None
        return {
            "id": row[0],
            "original_path": row[1],
            "new_path": row[2],
            "moved_at": row[3],
            "move_reason": row[4],
            "restored": row[5],
            "request_id": row[6],
            "status": row[7],
            "error": row[8],
            "updated_at": row[9],
            "source_move_id": row[10],
            "snapshot_json": row[11],
            "settled": row[12],
        }

    async def get_move_by_request_id(self, request_id: str) -> dict | None:
        """Return the move_history row for a spool request id, or None."""
        async with self._db.execute(
            """SELECT id, original_path, new_path, moved_at, move_reason, restored,
                      request_id, status, error, updated_at, source_move_id,
                      snapshot_json, settled
               FROM move_history WHERE request_id = ?""",
            (request_id,),
        ) as cursor:
            return self._move_row_to_dict(await cursor.fetchone())

    async def get_move_by_id(self, move_id: int) -> dict | None:
        """Return the move_history row with the given id, or None."""
        async with self._db.execute(
            """SELECT id, original_path, new_path, moved_at, move_reason, restored,
                      request_id, status, error, updated_at, source_move_id,
                      snapshot_json, settled
               FROM move_history WHERE id = ?""",
            (move_id,),
        ) as cursor:
            return self._move_row_to_dict(await cursor.fetchone())

    async def reopen_move_for_restore(self, move_id: int, new_path: str = None) -> bool:
        """Reopen a junk/edit row for a new restore request.

        Clears the restored flag (the file is quarantined again after a late
        completion) and marks the row as waiting on a restore request. When the
        helper reported the real quarantine path, ``new_path`` records it.
        """
        import time

        if new_path is None:
            cursor = await self._db.execute(
                """UPDATE move_history
                   SET restored = 0, restored_at = NULL, status = 'restore_pending',
                       updated_at = ?
                   WHERE id = ?""",
                (int(time.time()), move_id),
            )
        else:
            cursor = await self._db.execute(
                """UPDATE move_history
                   SET restored = 0, restored_at = NULL, status = 'restore_pending',
                       new_path = ?, updated_at = ?
                   WHERE id = ?""",
                (new_path, int(time.time()), move_id),
            )
        await self._db.commit()
        return cursor.rowcount > 0

    async def find_restore_request_for_source(self, source_move_id: int) -> dict | None:
        """Return the latest restore request row recorded for a source move id."""
        async with self._db.execute(
            """SELECT id, original_path, new_path, moved_at, move_reason, restored,
                      request_id, status, error, updated_at, source_move_id,
                      snapshot_json, settled
               FROM move_history
               WHERE source_move_id = ? AND move_reason = 'restore'
               ORDER BY id DESC LIMIT 1""",
            (source_move_id,),
        ) as cursor:
            return self._move_row_to_dict(await cursor.fetchone())

    async def find_active_move_for_original(self, original_path: str) -> dict | None:
        """Return the latest un-restored junk/edit move row for an original path."""
        async with self._db.execute(
            """SELECT id, original_path, new_path, move_reason, restored, request_id, status
               FROM move_history
               WHERE original_path = ?
                 AND (move_reason IS NULL OR move_reason NOT IN ('restore', 'rate'))
                 AND restored = 0
               ORDER BY id DESC LIMIT 1""",
            (original_path,),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        return {
            "id": row[0],
            "original_path": row[1],
            "new_path": row[2],
            "move_reason": row[3],
            "restored": row[4],
            "request_id": row[5],
            "status": row[6],
        }

    async def find_pending_rate_requests(self, original_path: str) -> list[dict]:
        """Return unsettled 'rate' requests for a path (to supersede with a new rating).

        Includes timed-out ones (status failed, settled 0): their request may
        still sit in the spool and execute after a newer rating.
        """
        async with self._db.execute(
            """SELECT id, original_path, request_id, status
               FROM move_history
               WHERE original_path = ? AND move_reason = 'rate'
                 AND request_id IS NOT NULL
                 AND status IN ('pending', 'failed')
                 AND COALESCE(settled, 0) = 0
               ORDER BY id""",
            (original_path,),
        ) as cursor:
            rows = await cursor.fetchall()
        return [
            {
                "id": row[0],
                "original_path": row[1],
                "request_id": row[2],
                "status": row[3],
            }
            for row in rows
        ]

    async def get_stale_pending_moves(self, cutoff_ts: int) -> list:
        """Return stale rows that are still awaiting a helper result.

        Only actual requests qualify: junk/edit/rate rows with status 'pending'
        and restore requests with status 'restore_pending'. Source rows waiting
        on a restore request are driven by that request's outcome and never swept.
        """
        async with self._db.execute(
            """SELECT id, original_path, new_path, move_reason, request_id, status,
                      moved_at, updated_at, source_move_id, snapshot_json
               FROM move_history
               WHERE (status = 'pending'
                      OR (status = 'restore_pending' AND move_reason = 'restore'))
                 AND COALESCE(updated_at, moved_at) < ?
               ORDER BY id""",
            (cutoff_ts,),
        ) as cursor:
            rows = await cursor.fetchall()
        return [
            {
                "id": row[0],
                "original_path": row[1],
                "new_path": row[2],
                "move_reason": row[3],
                "request_id": row[4],
                "status": row[5],
                "moved_at": row[6],
                "updated_at": row[7],
                "source_move_id": row[8],
                "snapshot_json": row[9],
            }
            for row in rows
        ]

    # ─── DB snapshot for rollback of failed/cancelled moves ──────────────────

    async def get_file_snapshot(self, file_path: str) -> dict | None:
        """Snapshot the media_files + exif_data rows for a path.

        Rescanning can rebuild EXIF-derived fields but cannot recover DB-only
        metadata (favorites, ratings, burst metadata), so a move records this
        snapshot and restores it when the move fails, is cancelled or times out.
        """
        async with self._db.execute(
            "SELECT * FROM media_files WHERE path = ?", (file_path,)
        ) as cursor:
            row = await cursor.fetchone()
            if row is None:
                return None
            cols = [d[0] for d in cursor.description]
        row_dict = dict(zip(cols, row))
        file_id = row_dict.get("id")
        media = {
            c: row_dict[c] for c in _MEDIA_SNAPSHOT_COLUMNS if c in row_dict
        }
        exif = None
        if file_id is not None:
            async with self._db.execute(
                "SELECT * FROM exif_data WHERE file_id = ?", (file_id,)
            ) as cursor:
                erow = await cursor.fetchone()
                if erow is not None:
                    ecols = [d[0] for d in cursor.description]
                    erow_dict = dict(zip(ecols, erow))
                    exif = {c: erow_dict[c] for c in _EXIF_SNAPSHOT_COLUMNS if c in erow_dict}
        return {"media": media, "exif": exif}

    async def restore_file_snapshot(self, snapshot: dict) -> bool:
        """Restore a previously captured DB snapshot (idempotent upsert)."""
        if not isinstance(snapshot, dict):
            return False
        media = snapshot.get("media")
        if not isinstance(media, dict) or not media.get("path"):
            return False
        cols = [c for c in _MEDIA_SNAPSHOT_COLUMNS if c in media]
        placeholders = ", ".join("?" for _ in cols)
        updates = ", ".join(f"{c} = excluded.{c}" for c in cols if c != "path")
        await self._db.execute(
            f"INSERT INTO media_files ({', '.join(cols)}) VALUES ({placeholders}) "
            f"ON CONFLICT(path) DO UPDATE SET {updates}",
            [media[c] for c in cols],
        )
        async with self._db.execute(
            "SELECT id FROM media_files WHERE path = ?", (media["path"],)
        ) as cursor:
            row = await cursor.fetchone()
        file_id = row[0] if row else 0
        exif = snapshot.get("exif")
        if file_id and isinstance(exif, dict):
            ecols = [c for c in _EXIF_SNAPSHOT_COLUMNS if c in exif]
            if ecols:
                all_cols = ["file_id"] + ecols
                placeholders = ", ".join("?" for _ in all_cols)
                updates = ", ".join(f"{c} = excluded.{c}" for c in ecols)
                await self._db.execute(
                    f"INSERT INTO exif_data ({', '.join(all_cols)}) VALUES ({placeholders}) "
                    f"ON CONFLICT(file_id) DO UPDATE SET {updates}",
                    [file_id] + [exif[c] for c in ecols],
                )
        await self._db.commit()
        return file_id > 0
    
    async def mark_move_restored(self, move_id: int) -> None:
        """Mark a move as restored.
        
        Args:
            move_id: ID of the move_history record
        """
        import time
        
        await self._db.execute(
            """UPDATE move_history 
               SET restored = 1, restored_at = ?
               WHERE id = ?""",
            (int(time.time()), move_id)
        )
        await self._db.commit()
        _LOGGER.debug("Marked move %d as restored", move_id)
    
    async def cleanup_orphaned_exif(self) -> int:
        """Remove orphaned EXIF data rows that don't have corresponding media_files entries.
        
        Returns:
            Number of orphaned rows removed
        """
        # Count orphaned rows
        async with self._db.execute(
            "SELECT COUNT(*) FROM exif_data WHERE file_id NOT IN (SELECT id FROM media_files)"
        ) as cursor:
            row = await cursor.fetchone()
            orphaned_count = row[0] if row else 0
        
        if orphaned_count > 0:
            # Delete orphaned rows
            await self._db.execute(
                "DELETE FROM exif_data WHERE file_id NOT IN (SELECT id FROM media_files)"
            )
            await self._db.commit()
            _LOGGER.info("Removed %d orphaned exif_data rows", orphaned_count)
        
        return orphaned_count
    
    async def vacuum_database(self) -> None:
        """Run VACUUM to reclaim space and compact the database."""
        await self._db.execute("VACUUM")
        await self._db.commit()
        _LOGGER.debug("Database VACUUM completed")
    
    async def close(self) -> None:
        """Close database connection."""
        if self._db:
            await self._db.close()
            _LOGGER.info("Cache database connection closed")

    # ---------------------------------------------------------------------------
    # Sync state methods (cross-device queue sharing)
    # ---------------------------------------------------------------------------

    async def upsert_sync_state(
        self,
        sync_group: str,
        queue: list,
        current_index: int,
        session_override: dict | None = None,
        config_fields: dict | None = None,
    ) -> None:
        """Write (or replace) sync state for a named sync group.

        Stores the full queue so current_index always lines up with the correct item.
        A previous 20-item tail-trim (queue[-20:]) caused current_index to point to
        a completely different item after queue extension via lookahead navigation,
        making same-device view-switching restore the wrong image.
        """
        import json
        import time
        await self._db.execute(
            """
            INSERT INTO sync_state (sync_group, queue_json, current_index, updated_at, session_override_json, config_fields_json)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(sync_group) DO UPDATE SET
                queue_json = excluded.queue_json,
                current_index = excluded.current_index,
                updated_at = excluded.updated_at,
                session_override_json = excluded.session_override_json,
                config_fields_json = excluded.config_fields_json
            """,
            (
                sync_group,
                json.dumps(queue),
                current_index,
                int(time.time()),
                json.dumps(session_override) if session_override is not None else None,
                json.dumps(config_fields) if config_fields is not None else None,
            ),
        )
        await self._db.commit()

    async def get_sync_state(self, sync_group: str) -> dict | None:
        """Return sync state for a named sync group, or None if not found."""
        import json
        async with self._db.execute(
            "SELECT queue_json, current_index, updated_at, session_override_json, config_fields_json FROM sync_state WHERE sync_group = ?",
            (sync_group,),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        return {
            "sync_group": sync_group,
            "queue": json.loads(row[0]),
            "current_index": row[1],
            "updated_at": row[2],
            "session_override": json.loads(row[3]) if row[3] else None,
            "config_fields": json.loads(row[4]) if row[4] else None,
        }

