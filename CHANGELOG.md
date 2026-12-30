# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.10.0] - 2026-12-20

### Added

- **Spool mode for read-only media shares**: New per-instance **File move mode** option (`move_mode`: `direct` default, or `spool`) and **Spool folder** option (`spool_folder`) let Media Index work while Home Assistant has read-only access to the media share. Instead of calling `shutil.move` inside Home Assistant, `delete_media`, `mark_for_edit`, `restore_edited_files` and `restore_deleted_files` write declarative JSON requests to a spool folder and reconcile result files written by a NAS-side helper. Direct mode is unchanged. Also new options: `spool_poll_interval` (default 5 s), `spool_max_pending` (default 200) and `spool_pending_timeout_hours` (default 24). One spool share per NAS can serve multiple Media Index instances: each entry automatically uses its own subfolder (e.g. `PhotoLibrary_01KRSCB3J8A7ZP5GNEPRF3JJJK`) for inbox, cancel markers and results.

- **NAS move agent (`NAS_utils/media_index_move_agent.py`)**: Standalone Python 3.8+ helper (standard library only) for spool mode. Scans every instance subfolder under the shared spool root, validates requests strictly (per-instance `instances` map: each spool instance folder is bound to its HA `media_root` and NAS path — `unknown_instance` / `media_root_mismatch` otherwise; relative paths, realpath containment, symlink/extension/quarantine checks), honours cancel markers, performs `_Junk` / `_Edit` / restore moves atomically (collision suffixes for `_Junk`, overwrite semantics for `_Edit`), writes result files, maintains `_state/heartbeat.json`, and prunes old results. Run from Synology Task Scheduler with `--once` on a schedule or `--loop --sleep N` at boot. See `NAS_utils/MEDIA_INDEX_MOVE_AGENT.md`.

- **Spool-mode service responses**: In spool mode `delete_media` and `mark_for_edit` return `status: "queued"` with a `request_id`; restore services return `queued` and `cancelled` counts and per-item `"queued"` / `"cancelled"` statuses. Restore requests made while a move is still pending cancel the pending request instead; if the helper already processed it, an inverse restore is queued automatically. Only one move request per file is queued at a time (a second delete/edit while the first is pending returns an error), the helper only restores a quarantined file to the path it was quarantined from, and a failed move whose file was put back into the index stops counting in `failed_moves` automatically.

- **Spool sensor attributes**: The index sensor now reports `move_mode` and, in spool mode, `spool_folder`, `spool_instance`, `pending_moves`, `failed_moves`, `helper_last_seen` and `helper_stale`.

- **Spool folder must belong to a running helper**: the spool folder must already contain the helper's heartbeat (`_state/heartbeat.json`) before Media Index prepares its subfolders, publishes a request or accepts the spool folder in the options flow. This proves the NAS share is mounted (an unmounted share leaves an empty mountpoint directory behind, into which requests would silently disappear); start the helper at least once before configuring spool mode. Changing the move mode or spool folder is refused only while moves or restore requests are still active — locally cancelled and timed-out requests no longer block the change (wait for `spool_pending_timeout_hours` if the helper has been decommissioned), and the options check keeps working when the integration could not load.

- **`find_duplicate_files` in spool mode** reports duplicates whose junk move was queued for the NAS helper separately as `queued` (with `queued_request_ids`), instead of counting them in `deleted`.

- **Favourites persisted to the file in spool mode (`rate` op)**: `mark_favorite` previously recorded the favourite in the database only when Home Assistant had read-only access to the media share. The NAS helper now supports an in-place `rate` operation that writes `EXIF:Rating` and `XMP:Rating` on JPEG files with ExifTool (mirroring direct mode's JPEG-only, in-place `write_rating`), verifies the values by reading them back, and advertises `ops` / `exiftool_version` in its heartbeat. Home Assistant queues a `rate` request only when the helper advertises it, so a helper without ExifTool (or an older helper) keeps favourites database-only instead of producing failed requests; a new rating supersedes one still pending for the same file, and rating writes in a pass are applied before any move of that file. `mark_favorite` returns `exif_update` (`queued`, `unsupported`, `unavailable` or `failed`) with `request_id` when queued. Config additions on the helper: `exiftool`, `rating_extensions` (default `.jpg`, `.jpeg`) and `exiftool_timeout`.

### Changed

- **File operations go through a `FileMover` abstraction**: Direct moves are handled by `DirectMover` (existing behaviour), spooled moves by `SpoolMover` and result reconciliation by `SpoolReconciler`. `move_history` gains `request_id`, `status`, `error` and `updated_at`; the scanner and watcher skip files with a pending move so they cannot reappear before the helper runs.

- **Direct-mode read-only media shares**: A `PermissionError` in direct mode now returns an error mentioning the read-only share and pointing to `move_mode: spool`; it does not silently fall back.

### Fixed

- **Manifest validation (hassfest)**: Removed `mutagen>=1.47.0` from `manifest.json` requirements. `mutagen` ships as a dependency of Home Assistant itself and must not be listed by a custom integration; the optional `mutagen` import in `video_parser.py` continues to work because Home Assistant provides it.

## [1.9.2] - 2026-07-28

### Added

- **`check_video_extraction` diagnostic service**: Runs three independent checks — pymediainfo Python package importable, libmediainfo C library loads and parses a test file, and the module-level extraction flag is active — and returns a clear `is_working` result plus per-step details. Also refreshes `video_parser.PYMEDIAINFO_AVAILABLE` so calling this service after `install_libmediainfo` re-enables extraction immediately, without needing a separate reload.

### Fixed

- **Video metadata extraction stayed disabled after `install_libmediainfo`, even when logs reported success**: `video_parser.py` computes its own module-level `PYMEDIAINFO_AVAILABLE` flag once, the first time the module is imported into the running Home Assistant process. Installing/repairing the `libmediainfo` system library at runtime (via the `install_libmediainfo` service, or auto-install-on-setup) only ever refreshed the per-entry `pymediainfo_available` flag in `hass.data` (used for the scheduled-scan gate and the diagnostic sensor attribute) — it never re-evaluated the flag `VideoMetadataParser.extract_metadata()` actually checks. Result: install/reload logs showed success and the sensor attribute flipped to available, but pymediainfo extraction silently kept being skipped (falling back to mutagen-only metadata) until Home Assistant Core itself was restarted. Added `video_parser.refresh_pymediainfo_availability()`, now called every time entry setup determines library availability and after auto-install completes, so both flags stay in sync without requiring a full HA restart. This refresh now also reloads the `pymediainfo` Python module and performs a real `MediaInfo.parse()` against a temp file (rather than just `MediaInfo.can_parse()`), so a stale cached ctypes library handle is caught and cleared too.

- **Video GPS metadata extraction silently failing after HA Core 2026.7.x upgrades**: A newer `libmediainfo` package (reinstalled as part of the HA Core upgrade) now reports the Apple QuickTime GPS/location field in a human-readable `"47.591095°N 122.230698°W"` format instead of raw ISO 6709 (`+47.5910-122.2307/`). `_parse_iso6709()` only understood the raw ISO 6709 format, so `float()` conversion failed and coordinates were dropped (visible only as a DEBUG-level `Failed to parse ISO 6709 location` message), even though `date_taken`, width/height, and duration all extracted successfully from the same file. `_parse_iso6709()` now also recognizes the degrees+cardinal-direction format and converts it to signed latitude/longitude, while still supporting the older raw ISO 6709 format used on HA 2026.6.x and earlier.

- **Diagnostic logging for video GPS extraction misses**: Video GPS extraction only recognized three hardcoded MediaInfo field names (`comapplequicktimelocationiso6709`, `recorded_location`, `xyz`). If a `libmediainfo` package update renames/changes how this field is exposed, extraction silently returns no coordinates with no indication why (`date_taken`/dimensions can still succeed from unrelated fields, masking the issue). When none of the known fields match, the parser now scans the full MediaInfo track field dump for any GPS/location-like key and logs it at WARNING so the actual field name in use can be identified and added to the known list.

## [1.9.1] - 2026-06-10

### Changed

- **`scan_on_startup` default changed to `false` and scoped to watched folders**: Rescanning on every HA restart was wasteful and slowed startup. The default is now `false`. When enabled and watched folders are configured, the restart scan is restricted to those folders only (the paths most likely to have changed while HA was offline); it falls back to a full scan when no watched folders are specified. The config label is updated to reflect this behaviour.

- **`find_duplicate_files` reports estimated reclaimable disk space**: The response now includes `total_duplicate_size_gb` — the sum of `file_size × duplicate_count` across all sets, rounded to two decimal places. Gives an upfront estimate of how much space would be freed before committing to `auto_delete`.

- **`find_duplicate_files` `prefer_folders` now supports partial/suffix paths and respects list order**: Two bugs fixed. (1) `prefer_folders` entries were matched only as path prefixes, so a partial path like `/Camera Roll` would not match `/media/homes/.../Camera Roll`. Matching now also checks whether the entry appears as a suffix of the folder path, so either form works. (2) When both folders in a pair matched the `prefer_folders` list, the winner was chosen alphabetically from the folder pair instead of by the user's preference order (first entry = highest priority). Both are now resolved. Also removed the deprecated `prefer_folder` (singular) parameter.

- **`find_duplicate_files` propagates favorite status to keeper on auto-delete**: When `dry_run=false` and `auto_delete=true`, if any duplicate being moved to `_Junk` was favorited but its keeper was not, the keeper is now marked as favorited before the duplicate is removed, so the favorite status is not silently lost.

### Fixed

- **New instance now scans after creation**: When an integration entry is added at runtime (via the UI while HA is already running), `EVENT_HOMEASSISTANT_STARTED` has already fired and the startup scan listener was never called, so no scan occurred. Additionally, the scan was gated behind the `scan_on_startup` setting — which users reasonably disable to avoid rescanning on every HA restart. The integration now always triggers an immediate full scan when `hass.state is CoreState.running` (entry added at runtime), regardless of the `scan_on_startup` setting. `scan_on_startup` continues to control behaviour only on HA restarts.

- **Startup scan now runs burst indexing**: The startup scan (`_trigger_startup_scan`) fired off `scan_folder` as a fire-and-forget task and returned immediately, so burst indexing never ran after it completed — even when "Re-index After Scan" was enabled. Changed to `await` the scan directly inside the function, then run `index_burst_groups` when `auto_burst_index` and `burst_index_after_scan` are both enabled. Behaviour now matches the scheduled scan callback.

- **Interrupted scans now resumed after HA restart**: If HA was restarted mid-scan, the scan_history row was left in `status = 'running'` indefinitely and no new scan was triggered on startup (especially with `scan_on_startup = false`). Added `check_and_mark_interrupted_scans()` to `CacheManager` which detects any `running` rows on startup, marks them as `interrupted`, and returns `True` so `async_setup_entry` can trigger a full resume scan. The resume uses `_trigger_startup_scan` so burst indexing also runs afterward if configured.

## [1.9.0] - 2026-06-04

### Added

- **Periodic automatic cleanup scheduling**: The integration can now periodically remove stale database entries for files that have been deleted from disk, without any manual service call. Runs at a configurable time of day (default 02:00) on a daily, weekly (default), or monthly schedule. Enabled by default.
  - Scans every DB entry, removes those whose file no longer exists on disk, cleans orphaned EXIF rows, and runs VACUUM — identical to the manual `cleanup_database` service
  - Three new options flow settings: **Auto Cleanup** (on/off toggle), **Cleanup Schedule** (daily / weekly / monthly dropdown), **Cleanup Time** (HH:MM string, default `02:00`)
  - Logs a summary: entries checked, stale entries removed, and MB reclaimed by VACUUM
 
- **HEIC files indexed**: Added `pillow-heif>=0.13.0` as a dependency and registered its Pillow opener at import time so all HEIC file metadata is decoded transparently.

### Changed

- **Filename timezone hint for `date_taken`**: Android MP4s (and some cameras) encode the Create Date as UTC in the container while the filename encodes local capture time (e.g. `20190926_194800.mp4` = local, embedded `2019:09:27 02:48:40` = UTC). The scanner now detects when the embedded timestamp differs from the filename time by a UTC-standard offset (≤14h, within 6-minute tolerance), and replaces `date_taken` with the filename-derived local time. Supports whole-hour, half-hour, and quarter-hour offsets (e.g. IST UTC+5:30, NST UTC+5:45, ACST UTC+9:30). Applies to both images and videos. Uses the same `YYYYMMDD_HHMMSS` / `YYYYMMDD-HHMMSS` filename pattern as the media card's `extractDateFromFilename()`.

- **`SensorStateClass.MEASUREMENT` on total-files sensor**: The `sensor.media_index_*_total_files` entity now declares `state_class: measurement`, so Home Assistant renders its history as a line graph instead of a stepped activity chart.

### Fixed

- **Initial config flow missing options**: Burst indexing settings (Auto Burst Indexing, Burst Time Window, GPS Tolerance, Minimum Hours Between Watcher Re-indexes, Re-index After Scan) and cleanup settings (Auto Cleanup, Cleanup Schedule, Cleanup Time) were only configurable via reconfigure, not during initial setup. All these options are now present in the initial setup form with the same defaults used by the options flow.

- **Duplicate detection misses near-identical files**: `find_duplicate_files` grouped by exact `file_size`, so two copies of the same photo with trivially different file sizes (e.g. 79-byte EXIF padding difference) were not detected as duplicates. Added a secondary filename-based pass: unmatched singletons with the same `(burst_id, filename, date_taken, width, height)` and file sizes within 1% of each other are now also flagged as duplicates.

- **Both-favorited duplicate sets: neither file moved to junk**: When both files in a duplicate set were favorited, `_per_file_sort` correctly assigned one as keeper and one as duplicate, but the keeper-selection logic in the same-folder path could surface the wrong file as keeper when both had equal `is_favorited` scores. The sort order (favorited → latest mtime → alphabetical path) already handles this correctly; the real cause was the detection miss (see above) that prevented these pairs from appearing in results at all.

## [1.8.0] - 2026-05-22

### Added

- **`roku_ecp_cast` Service**: Cast images and videos directly to a Roku TV via the [xcast](https://channelstore.roku.com/details/687485) ECP app, bypassing browser CORS restrictions by making the ECP call server-side
  - Generates a short HMAC-signed stream URL that the Roku fetches directly from HA — works around the 255-character URL limit imposed by HA's standard JWT auth tokens
  - Images are re-encoded through Pillow before being served: standard Huffman/quantization tables fix grey-screen failures on cameras with non-standard JPEG encoding (e.g. Nikon D5100), and images are downscaled to 3840×2160 max for Roku decoder compatibility
  - `ImageOps.exif_transpose()` physically applies EXIF orientation before serving, so the image dimensions always match what the Roku is told (`w`/`h`) — prevents horizontal stretch on rotated phone photos
  - Rotation parameters (`r`, `ri`) are never sent to Roku; orientation is already baked into the served JPEG
  - For 90°/270° EXIF rotations, `w` and `h` are swapped in the ECP call to match the post-transpose pixel dimensions
  - Parameters: `roku_entity_id` (required), one of `file_id` / `file_path` / `media_source_uri` / `path_contains`, optional `ttl` (URL expiry in seconds, default 3600)
  - **Requires**: Roku HA integration configured for the target device; [xcast](https://channelstore.roku.com/details/687485) channel installed on the Roku

- **`stop_cast` Service**: Send an ECP `keypress/Home` to a Roku device, clearing the cast image and returning to the Roku home screen
  - Resolves the Roku host from the HA device/config registry — no IP address configuration needed
  - Use when stopping a cast session to prevent the last image remaining frozen on the TV
  - Parameter: `roku_entity_id` (required)

- **Cast State Sensor Attributes**: The `sensor.media_index_*_total_files` entity now exposes `cast_active` (boolean) and `cast_targets` (list of entity IDs) attributes, updated immediately when a cast session starts or stops — no polling delay. Enables automations that trigger on cast state changes (e.g. dim lights when slideshow starts). See `DEVELOPER_API.md` §14 for automation examples.

- **Cast Session Services** (`mirror_to_cast`, `start_cast_slideshow`, `stop_cast_slideshow`): Three services that power continuous cast sessions
  - `mirror_to_cast` — listens to `media_index.sync_updated` events for a `sync_group` and pushes each new item to a `media_player` entity via `media_player.play_media`. The TV follows the card's navigation in real time. Optional `pre_end_pause` (default `true`) pauses the TV a few seconds before a video ends to prevent black-screen flash. Stop with `stop_cast_slideshow`
  - `start_cast_slideshow` — autonomous random-batch slideshow on a `media_player` entity, no card required. Accepts all `get_random_items` filters (`folder`, `file_type`, `date_from`/`date_to`, `favorites_only`, anniversary options). Runs forever until stopped with `stop_cast_slideshow`
  - `stop_cast_slideshow` — stops either a specific cast session (by `entity_id`) or all active sessions if `entity_id` is omitted
  - All three services are registered via `cast_manager.py` containing `CastSessionManager` (asyncio Task registry), `HaMediaPlayerTransport`, `run_cast_slideshow`, and `run_mirror_cast`. Sessions are in-memory only and do not persist across HA restarts

- **Blueprint: Auto-start Cast Slideshow on TV** (`blueprints/automation/auto_cast_slideshow.yaml`): Ready-to-use HA automation blueprint that starts a cast slideshow when a Roku TV returns to the Home screen, and stops it when another app launches or the TV turns off
  - All `start_cast_slideshow` parameters exposed as blueprint inputs (interval, file type, favorites, date filters, anniversary mode, sync group, etc.)
  - Sync group auto-generated from the media player entity ID with optional override — tells you the value to enter in a paired Media Card
  - One blueprint instance per TV; create multiple automations for multiple TVs

- **`fix_videos.sh` NAS Utility** (`NAS_utils/fix_videos.sh`): Bash script that normalises video files in a single Docker QSV hardware-encode pass — fixes misoriented portrait videos (EXIF rotation 90°/270°), converts legacy formats (WMV/AVI/MTS/MOV) to MP4, and re-encodes browser-incompatible codecs to HEVC or H.264. Supersedes the earlier `fix_video_rotation.sh`. See `NAS_utils/FIX_VIDEOS.md` for full documentation.

- **Date Filters for `get_ordered_files`**: Added `date_from`, `date_to`, `timestamp_from`, and `timestamp_to` parameters to the `get_ordered_files` service, matching the filter capability already present in `get_random_items`
  - `date_from` / `date_to`: accept `YYYY-MM-DD` strings; `date_to` is inclusive (end of day)
  - `timestamp_from` / `timestamp_to`: accept Unix integer timestamps for precise range queries
  - Applied to `COALESCE(e.date_taken, MIN(unixepoch(m.created_time), unixepoch(m.modified_time)))` so files without EXIF are filtered by filesystem date

### Fixed

- **`get_ordered_files` DESC Sort Returning Oldest Files First**: Ordered files in `desc` mode were returning 2018 photos before 2026 photos. Root cause: `date_taken` is stored as a Unix integer timestamp, but wrapping it in SQLite's `unixepoch()` treats the integer as a Julian Day Number and produces large negative values (e.g. −78 billion for a 2018 timestamp). Fixed by using `date_taken` directly in the `COALESCE` expression without the redundant `unixepoch()` wrapper.

- **Cross-device sync followers show wrong images after a filter change**: `update_sync_state` was broadcasting only the last 20 items of the queue (`queue[-20:]`) while keeping `current_index` relative to the original full queue. For a 146-item result, index 1 pointed to the 2nd-to-last photo (a 2025 image) instead of the 2nd item (Iceland 006.JPG), causing every subsequent sync event to navigate the follower to a completely different image. The trim has been removed; the full queue is now stored and broadcast so `current_index` always lines up with the correct item.

---

## [1.7.0] - 2026-04-30

### Added

- **Cross-Device Slideshow Sync Services**: Two new services allow multiple Media Cards (e.g. wall display + phone) to share a navigation queue and stay in sync
  - `update_sync_state` — writes the current queue and playback position for a named `sync_group` to the database, then fires a `media_index.sync_updated` HA bus event so all subscribed cards receive it immediately. Callable by any authenticated user (no admin required)
  - `get_sync_state` — returns the stored queue and position for a `sync_group`; used by cards on reconnect to resume where the other device left off
  - A `sync_state` table is created in the database automatically on first load
  - The `media_index/subscribe_sync` WebSocket command lets non-admin users subscribe to sync events filtered by `sync_group`

  - **`find_duplicate_files` Service**: Detects filesystem-level duplicates (e.g. uploaded twice) within burst groups using `file_size + date_taken + width + height` matching
  - Requires `index_burst_groups` to have been run first so that `burst_id` values are populated
  - Keeper selection is **folder-pair aware**: the folder contributing more duplicate files across all pairs becomes the keeper folder globally, preventing keepers from being scattered randomly between two folders
  - Optional `prefer_folder` parameter overrides the automatic majority-vote logic for a specific folder
  - `dry_run: true` (default) returns duplicate groups and a folder-pair summary without touching any files
  - `dry_run: false` + `auto_delete: true` moves all non-keeper duplicates to the `_Junk` folder
  - Returns `{folder_pairs, groups}` — `folder_pairs` gives a high-level per-pair summary (`keeper_folder`, `duplicate_folder`, `duplicate_sets`, `total_duplicates`) for sanity-checking before deletion
  - Keeper preference order: favorited → latest `modified_time` (files renamed/reorganised after capture are more likely keepers) → alphabetical path

- **`restore_deleted_files` Service**: Restores files previously deleted via `delete_media` back to their original filesystem locations, then re-indexes them
  - `delete_media` now records every move to the `move_history` table (reason `"junk"`) so the original path is always known
  - Optional `file_path` parameter restores a single specific file; omit to restore all pending deletions
  - Returns `{total_pending, restored, failed, results}` with per-file status (`restored`, `not_found`, `destination_exists`, `error`)
  - Note: only files deleted after this release are restorable via the service; pre-existing `_Junk` files without history must be restored manually

- **`clear_failed` Parameter on Restore Services**: Both `restore_deleted_files` and `restore_edited_files` now accept `clear_failed: true` — any restore attempt that fails (file not found in `_Junk`/`_Edit`, or destination already occupied) is marked as resolved and removed from the pending queue, preventing permanently-stuck entries from blocking future restore runs

- **`NAS_utils/gps_tag.sh` — GPS Backfill Utility**: A standalone Bash script that automatically backfills GPS coordinates into photos and videos that lack them (e.g. DSLR shots), by correlating timestamps against nearby GPS-enabled "donor" files (phone photos taken at the same time)
  - **Designed to run on a Linux-based NAS server** where the photo library lives — this keeps all file I/O local to the storage device and avoids network transfer overhead. It can optionally run directly on the HA server if the library is small or the files are local, but performance will be poor for large remote libraries
  - **Supported file types:** JPG/JPEG (EXIF GPS with `GPSLatitudeRef`/`GPSLongitudeRef` for Synology/Windows/Apple compatibility), MP4/MOV (ISO 6709 string in QuickTime `©xyz` user-data atom)
  - **Requires:** `exiftool` v12+, bash 4+, standard coreutils (`awk`, `sort`, `comm`, `find`). On Synology NAS install via Entware: `opkg install perl-image-exiftool`
  - **Modes of operation:**
    - **Auto mode** (`gps_tag.sh FOLDER`) — incremental per-folder runs suited for cron or Synology scheduled tasks; only new files are processed on re-runs via a hidden `.gps_cache` TSV
    - **Donor mode** (`--donor DONOR_FOLDER TARGET_FOLDER`) — one-shot backfill using a specific phone-camera folder as the GPS source
    - **Merge caches** (`--merge-caches OUTPUT.tsv --scan DIR ...`) — combines `.gps_cache` files from multiple phone libraries into a single sorted donor TSV with epoch-range header
    - **DSLR recursive** (`--dslr-recurse MERGED.tsv DSLR_ROOT`) — walks an entire DSLR archive; uses `exiftool -fast2` pre-scan to skip out-of-range folders cheaply before doing full metadata reads
    - **Fix refs** (`--fix-refs FOLDER`) — adds missing `GPSLatitudeRef`/`GPSLongitudeRef` to files previously tagged with signed-decimal GPS only
    - **Fix tagged** (`--fix-tagged FOLDER [--ref FILE] [--recurse]`) — applies GPS to files you have keyword-tagged `fixgps` or `fixgps:LAT:LON` in Synology Photos, then removes the keyword
  - Handles corrupt files automatically (Samsung truncated trailers, Samsung SM-Gxxx corrupt IFDs, panoramas with appended data) using a clean-copy fallback
  - Synology `@eaDir` thumbnail directories excluded automatically from all folder walks
  - See `NAS_utils/GPS_TAG.md` for full documentation and workflow examples

### Fixed

- **XMP:Rating Now Read During Scan**: `exiftool -Rating=5` writes to XMP namespace by default, not the EXIF IFD0 tag 0x4746. PIL's `getexif()` only reads EXIF IFDs, so XMP-only ratings were silently ignored and files appeared unrated in the database
  - Added XMP fallback: after the EXIF 0x4746 check, `img.info['xmp']` is inspected for both attribute form (`xmp:Rating="5"`) and element form (`<xmp:Rating>5</xmp:Rating>`) using a regex — no extra dependencies
  - EXIF tag 0x4746 still takes priority when present; XMP is only used when the EXIF tag is absent
  - Covers ratings written by exiftool, Windows Explorer, Lightroom, and other XMP-first tools

- **GPS Coordinates Not Saved After GPS Tagging**: Files whose GPS was added by an external tool (e.g. a donor-based GPS tagger using piexif) were sometimes rescanned but returned `latitude: null` and `longitude: null` in the database
  - Root cause: piexif writes DMS GPS values as `(numerator, denominator)` rational tuples — e.g. `((35, 1), (42, 1), (4104, 100))` for 35° 42′ 41.04″. Modern desktop Pillow pre-converts these to floats, but the ARM64 Linux build used by Home Assistant may return the raw rational tuples. `_convert_to_degrees()` called `float()` directly on the tuple element, which raised `TypeError` — silently caught, GPS returned `None`
  - Fixed `_convert_to_degrees()` to handle both forms: if a DMS element is a `(num, denom)` tuple it divides before converting; floats/ints pass through unchanged
  - Also added a piexif fallback: if Pillow's `get_ifd(0x8825)` returns an empty GPS IFD (another ARM64 quirk), the code re-reads GPS via `piexif.load()` which parses the raw EXIF bytes and always returns rational tuples

- **EXIF Rating Tag Type Coercion**: PIL may return the EXIF 0x4746 SHORT tag as `bytes`, `float`, `tuple`, or `int` depending on how the file was encoded. The previous `isinstance(rating, int)` guard silently dropped non-int values, leaving `rating=None` and actively marking files as not-favorited on every forced rescan
  - Now explicitly coerces `bytes` (little-endian SHORT), `tuple` (RATIONAL numerator/denominator), `float`, and `int` before range-checking

- **`scan_file()` Now Accepts `force` Parameter**: The internal `scan_file()` method previously always skipped files whose modification time had not changed, with no way to override. Added `force=False` parameter — when `force=True` the mtime equality check is bypassed, which is necessary when exiftool edits metadata without updating mtime (e.g. with `-preserve`)

- **`scan_without_libmediainfo` Option**: New configuration option (default: `false`) that allows scanning to proceed even when the `libmediainfo` system library is not installed
  - Enable this if you only index images and do not need video metadata extraction
  - When enabled, scans run normally but video files will be indexed without duration/video-specific metadata
  - Prevents the misleading "scan SKIPPED" and error messages for image-only installations
  - Available in both initial setup and options flow

- **Misleading log messages when libmediainfo absent**: Downgraded the log level from ERROR to WARNING when `libmediainfo` is not installed. The previous ERROR message incorrectly implied a critical failure even for users with no video files
- **Startup/scheduled scan blocked for image-only installs**: When `scan_without_libmediainfo` is enabled, scans are no longer blocked by the absence of `libmediainfo`

- **Service calls on disabled instances now return a clean error**: When a dashboard card calls any `media_index` service (e.g. `get_random_items`, `get_sync_state`, `check_file_exists`) targeting an integration instance that is disabled or still starting up, HA previously logged an unhandled `KeyError` traceback under "Unexpected exception". All service handlers now raise `HomeAssistantError` with a descriptive message instead, producing a single clean log line and a proper error response to the calling card


## [1.6.0] - 2026-04-12

### Added

- **`index_burst_groups` Service**: One-shot service that scans the entire library (O(n log n)) and writes `burst_favorites` and `burst_count` to every file in every burst group
  - Groups photos by time proximity (10s window, configurable) and optional GPS sub-clustering (50m tolerance, configurable)
  - Streams rows from the database in 1000-row batches — memory footprint is O(burst_size), not O(library_size); safe for 200K+ libraries
  - Writes results in 500-row commit batches
  - Returns `{groups_found, files_updated, files_skipped, errors}` for progress feedback
  - Run this once (or after bulk imports) to enable backend-level burst filtering in `get_random_items`
  - See `media_index.index_burst_groups` in the services documentation

- **`burst_id` Column on `exif_data`**: Every photo assigned to a burst group by `index_burst_groups` now receives a stable `burst_id` (the lowest `file_id` in the group). This enables O(1) lookups when the burst panel opens \u2014 no proximity math required. Pre-1.6.0 databases are migrated automatically on first load.

- **`get_related_files` Fast Path via `burst_id`**: When the reference photo has a `burst_id`, the service returns all group members using a single indexed join. If the photo has not been indexed yet, the service falls back to at-query-time proximity detection using the integration\u2019s configured `burst_time_window_seconds` and `burst_location_tolerance_meters` (or safe hardcoded defaults). Callers (including Media Card) no longer pass time/location parameters \u2014 grouping thresholds are owned by the integration, not the client.

- **Per-Folder Burst Grouping**: `index_burst_groups` can be called multiple times with different `time_window_seconds` / `location_tolerance_meters` per `folder`. Each folder\u2019s groups are stored independently via `burst_id`. `get_related_files` always honors the pre-computed grouping for each file, so folders can have different burst sensitivities without affecting one another.

- **`auto_select_burst_favorite` Parameter for `get_random_items`**: When `true`, the SQL query excludes non-favorite burst members whose group has at least one indexed favorite
  - Filtering is done in the database before results are sent to the card — no client-side splicing or timers
  - Only applies to files where `burst_count` is set (i.e., `index_burst_groups` has run); non-indexed files are returned normally
  - Used automatically by Media Card v5.9.0+ when `auto_select_burst_favorite: true` is configured

- **Automatic Burst Group Indexing**: Five new options flow settings that keep burst group data current without manual service calls
  - `auto_burst_index` (bool, default `false`): Master enable. When `false`, all automatic burst indexing is disabled
  - `burst_time_window_seconds` (int, default `10`): Max consecutive-shot gap to consider files part of the same burst
  - `burst_location_tolerance_meters` (int, default `50`): Max GPS distance between shots in the same burst group
  - `burst_auto_index_interval_hours` (int, default `24`): Per-folder cooldown for watcher-triggered indexing — prevents re-indexing the same folder more than once per interval even if many files arrive
  - `burst_index_after_scan` (bool, default `false`): Re-index the full library after each scheduled scan completes (useful for libraries managed via scheduled import scripts)
  - Watcher trigger: after each batch of file events is processed, affected parent folders are enqueued for burst indexing subject to the cooldown interval
  - Post-scan trigger: if both `auto_burst_index` and `burst_index_after_scan` are enabled, a full-library `index_burst_groups` call runs at the end of every scheduled scan

### Fixed

- **`index_burst_groups` Now Clears Stale Burst Data Before Re-indexing**: Re-running with a narrower time window now correctly removes burst groups from files that no longer qualify
  - Previously, files previously in a group (e.g. with a 15s window) kept their old `burst_count` when re-indexed with a narrower window (e.g. 3s) — causing the metadata header to show the old count while the live burst panel query found fewer photos
  - Fix: all in-scope `burst_count` and `burst_favorites` values are reset before new groups are written (only when `overwrite_existing=True`)

- **`index_burst_groups` Write Loop Now Uses `executemany` + Direct `file_id`**: Eliminated N subqueries per write batch
  - Previously each write did `WHERE file_id = (SELECT id FROM media_files WHERE path = ?)` — one extra SELECT per file
  - Fix: `file_id` (already fetched by the initial query) is stored in the pending-writes list; writes use `executemany` for a single batch statement per 500-row chunk
  - `files_skipped` in the return value now reflects files not placed in any qualifying group (rather than rows with zero rowcount)

- **Date Filtering Now Works for Files Without EXIF (`get_random_items`, `get_ordered_files`)**: Fixed silent type mismatch that caused date filters to be ignored when `date_taken` is NULL
  - Root cause (PR #25 by kamiyo): `m.created_time` and `m.modified_time` are stored as ISO strings, but `e.date_taken` is a Unix integer. When `e.date_taken` is NULL, `COALESCE` fell back to the ISO string which SQLite silently coerced to 0 — so comparisons against Unix timestamps always failed
  - Fix: wrap fallback columns with `unixepoch()` to convert ISO strings to integers before comparison
  - Also fixes `strftime()` anniversary filters for the same reason (month/day matching was broken for files without EXIF)

- **Date Fallback Now Uses Earliest of Created/Modified Time**: When `date_taken` EXIF is absent, filtering and sorting now use `MIN(unixepoch(m.created_time), unixepoch(m.modified_time))` instead of only `m.created_time`
  - Fixes issue #24 (reported by kamiyo): copying files resets `created_time` to "now" on most OS/filesystems, causing old photos to appear as new — `modified_time` typically survives file copies and better reflects the original capture date
  - Using the earlier of the two timestamps is the most conservative heuristic: whichever one was not reset by the copy is more likely the original date
  - Applies to all date range filters, anniversary filters, and `date_taken` sort order in `get_ordered_files`

- **`get_burst_photos` Iterative Flood-Fill**: Replaced naive single-pass grouping with an iterative convergence algorithm so all members of a burst group get the same result regardless of which photo is used as the reference
  - Previously, a 3-photo burst could return 2 members when queried from photo A and 3 members when queried from photo B (depending on which pair was within the time window of the reference)
  - Now iterates until the full connected set stabilises (typically 1–2 passes on real bursts)

- **`modified_time` Sort Order Now Numeric in `get_ordered_files`**: `order_by: modified_time` now maps to `unixepoch(m.modified_time)` instead of raw `m.modified_time`
  - `m.modified_time` is stored as an ISO 8601 string; sorting it lexicographically can produce incorrect order compared to the numeric `date_taken` fallback introduced in v1.6.0
  - Fix: wrapping with `unixepoch()` ensures consistent numeric comparison for all sort fields

- **`auto_select_burst_favorite` Added to `services.yaml`**: The parameter was functional but missing from the service definition, so it did not appear in the Home Assistant service UI
  - Added boolean field to `get_random_items` service definition with description and default value


## [1.5.10] - 2026-01-12

### Added

- **Compound Cursor Pagination for `get_ordered_files`**: Fixes duplicate results when files share the same date_taken
  - Added `after_id` parameter (secondary cursor) for tie-breaking when sort values are equal
  - Uses `(after_value, after_id)` compound ordering: `(sort_field < value) OR (sort_field = value AND id < after_id)`
  - Ensures stable pagination with no duplicates even when many files have identical timestamps
  - Backward compatible: `after_value` still works alone, `after_id` is optional

### Fixed

- **File Watcher Log Spam**: Reduced per-file logging to DEBUG level to prevent "logging too frequently" warnings
  - Changed individual file add/update/remove logs from INFO to DEBUG level
  - Batch summary logs remain at INFO level (e.g., "Processing 50 new files")
  - Prevents hundreds of log messages when moving large numbers of files into watched folders

- **Pagination with Duplicate Sort Values**: Files with identical `date_taken` would sometimes be returned multiple times
  - Root cause: Simple cursor `after_value` couldn't distinguish between files with same date
  - Fix: Added `m.id` to ORDER BY clause for deterministic ordering: `ORDER BY sort_field DESC, m.id DESC`
  - Compound cursor allows advancing past all items with same date value


## [1.5.9] - 2026-01-07

### Fixed

- **Same Date / Through the Years Date Accuracy**: Fixed timezone bug causing photos from wrong dates
  - Added `timestamp_from` and `timestamp_to` parameters to `get_random_items` service
  - Unix timestamps enable exact calendar day matching without timezone conversion
  - Requires Media Card v5.6.7 or later to use this fix
  - Backward compatible: existing `date_from`/`date_to` parameters still work

## [1.5.8]

### Fixed

- **Force Rescan Parameter Now Works**
  - Fixed `force_rescan` service parameter being ignored during scans
  - When `force_rescan: true`, scanner now bypasses optimization and re-extracts all metadata
  - When `force_rescan: false` (default), scanner uses optimization to skip unchanged files
  - Removed obsolete TODO comment

- **Code Quality Improvements (Round 2)**
  - Fixed scan statistics calculation: "Processed X files (Y updated, Z skipped)" now shows correct totals
  - Standardized Unicode sanitization: video_parser now uses centralized `sanitize_unicode_to_ascii()` function
  - Improved whitespace consistency: Empty string returned for whitespace-only input
  - COALESCE/NULLIF SQL logic confirmed correct: Preserves user-set favorites during file scans (values only set via dedicated `update_favorite()` method)

- **CRITICAL: Fixed Unicode Sanitization to Prevent Crashes**
  - Changed `sanitize_unicode_to_ascii()` to return empty string instead of original text when decomposition fails
  - **Root Cause**: Returning original non-decomposable Unicode (Japanese, Chinese, etc.) can still cause Python 3.13 encoding crashes
  - **Impact**: Config entry titles with non-decomposable Unicode would crash when HA tries to save config
  - **Fix**: Return empty string for safety, let caller provide fallback (e.g., "Media Index")
  - Simplified `_sanitize_title()` to check for empty result instead of empty-or-whitespace

### Removed

- **Removed Dead Code: `get_anniversary_photos()` Method**
  - Removed unused `get_anniversary_photos()` method with incomplete TODO
  - Anniversary filtering is already fully implemented via `anniversary_month`, `anniversary_day`, and `anniversary_window_days` parameters in `get_random_files()`
  - This was remnant code from an earlier design iteration about force_rescan support

- **CRITICAL FIX: File ID Preservation Across Scans**
  - Changed `INSERT OR REPLACE` to `INSERT ... ON CONFLICT DO UPDATE` in `add_file()` to preserve file_id
  - **Root Cause**: `INSERT OR REPLACE` deletes old row and creates new one with new file_id, orphaning EXIF data
  - **Impact**: Foreign key constraint on exif_data.file_id meant EXIF data pointed to old IDs after each scan
  - **Result**: All files appeared as "new" with missing metadata on every scan, triggering unnecessary re-extraction
  - **Fix**: UPDATE preserves file_id, maintaining foreign key relationships and enabling optimization to work
  - This fixes the "0 skipped with existing metadata" issue where scans re-extracted everything hourly

- **CRITICAL FIX: Wrong Column Name in Optimization Check**
  - Fixed `existing_file.get('file_id')` → `existing_file.get('id')` in scanner.py (4 locations)
  - **Root Cause**: Database column is named `id`, not `file_id` 
  - **Impact**: Optimization always returned None for file_id, causing all files to be marked as "missing metadata"
  - **Result**: Even with file_id preservation, optimization never skipped any files
  - **Fix**: Use correct column name, optimization now works: "2994 skipped with existing metadata"

- **Scan Optimization Implementation**
  - Skip unchanged files that already have metadata (checks file_id, exif existence, modification time)
  - Prevents repeated metadata extraction for unchanged files
  - Particularly important for video files where libmediainfo can fail on Unicode paths

- **Unicode Encoding Protection (Python 3.13+ Compatibility)**: Fix for `UnicodeEncodeError` crashes
  - **Root Cause Identified**: pymediainfo exception logging, NOT geocoded location names
    - pymediainfo track objects contain Unicode file paths (complete_name, file_name, folder_name)
    - Exception tracebacks with Unicode crash HA's ASCII-encoded error logging (Python 3.13+)
    - All pymediainfo exceptions now sanitized before logging to prevent crashes

- Added preservation of existing metadata when video extraction fails (prevents data loss)
- Fixed repeated video metadata extraction failures for same files

### Added
- Enhanced logging with instance identification to track which of multiple instances triggers scans
- Diagnostic logging showing scan duration, processed count, and skip count
- Reconfiguration option for scan_on_startup in Config UI (no longer requires editing YAML)
- Debug-level detailed logging for optimization decisions (file checks, EXIF saves, etc.)

### Changed
- Multiple media_index instances each run independent hourly scans (by design, not a bug)
- Removed verbose routing log messages that were triggering rate limiting warnings
- Moved detailed diagnostic logs (🔍 🔄 📝 ✨ 💾 ✅) from INFO to DEBUG level to reduce log noise

### Code Quality Improvements (Addressing Copilot Suggestions)
- Fixed double-counting in scan statistics: removed `files_added` increment when files are skipped
- Fixed duplicate `files_added` increment when video extraction fails and existing metadata is preserved
- Deduplicated Unicode sanitization: `_sanitize_title()` now uses centralized `sanitize_unicode_to_ascii()`
- Improved whitespace handling in `sanitize_unicode_to_ascii()` to avoid returning whitespace-only strings
- Standardized Unicode sanitization in video_parser.py to use centralized function instead of inline encoding
- Fixed COALESCE logic in cache_manager.py: use `NULLIF` to properly preserve existing is_favorited/rating values

### Technical Notes
- **CRITICAL**: Foreign key constraint requires stable file_ids - never use `INSERT OR REPLACE` on parent tables
- Multiple instances will each trigger hourly scans independently (expected behavior)
- Optimization relies on: get_file_by_path() → get_exif_by_file_id() → check modification time
    - Sanitization code preserved (commented out) in case future testing reveals it's needed
    - Utility function `sanitize_unicode_to_ascii()` remains in const.py for potential future use

- **Video Metadata Protection**: Prevent good data from being overwritten when extraction fails
  - **Root Cause**: Scheduled scans were re-extracting metadata for ALL files EVERY scan (hourly/daily/weekly)
  - **Mystery**: 80 scans occurred in 18 hours with hourly schedule (expected ~18) - cause under investigation
  - **Issue**: libmediainfo C library enters error state after repeated Unicode path failures
  - **Problem**: When extraction fails, mutagen fallback was overwriting existing good metadata
  - **Problem**: Repeated extraction attempts (80+) for same files caused libmediainfo to crash/corrupt
  - **Fix**: Check if file already has metadata before attempting extraction (both scan_folder and scan_file)
  - **Fix**: Preserve existing metadata if re-extraction fails (don't overwrite with fallback/empty data)
  - **Fix**: Only re-extract if file modification time actually changed
  - **Impact**: Prevents metadata loss AND stops unnecessary repeated extractions
  - **Known Issue**: `scan_folder` and `scan_file` have duplicate extraction logic (needs refactoring)

- **Reduced Log Verbosity**: Removed excessive service routing messages
  - Removed "Routing to integration instance from entity..." log (was logging multiple times per second)
  - Routing failures still logged as WARNING when they occur

- **Enhanced Diagnostic Logging**: Added detailed scan and error tracking
  - Scan triggers clearly marked: "🔄 TRIGGER: Scheduled/Startup/Manual scan"
  - **Instance identification**: Log messages now show which instance is scanning (by title/folder)
  - Scan completion shows duration, files processed, and skip count
  - Skip count helps identify if optimization is working (files already have metadata)
  - pymediainfo failures now log full sanitized file path to identify problematic files
  - Scheduled scan blocks now logged as WARNING to detect stuck scans
  - **IMPORTANT**: Multiple instances will each trigger hourly scans independently!
    - Example: 4 instances x hourly = 96 scans/day (not a bug, working as designed)
  - Helps diagnose scan patterns and libmediainfo crash causes
  - **Central Utility**: Added `sanitize_unicode_to_ascii()` in const.py for consistent handling
  - **Impact**: Fixes intermittent crashes for most users (European locations are most common source)
  - **Note**: File paths/names with Unicode characters (e.g., "Berlin_Straße.jpg") remain unchanged as they represent actual filesystem paths

## [1.5.6] - 2025-12-25

## Added

- **File Existence Check Service**: New `check_file_exists` service for lightweight filesystem validation
  - Accepts `file_path` or `media_source_uri` parameter
  - Returns `{"exists": bool, "path": string}` without loading metadata
  - Designed for Media Card v5.6.5+ to validate files before display
  - Eliminates 404 broken image icons by checking filesystem first
  - ~1ms response time vs ~100ms+ for image preload
  - No network request, no image decode - just `os.path.exists()` check
  - **Security**: Path traversal protection - validates all paths are within configured `base_folder`
  - Rejects attempts to probe filesystem outside media collection scope

- **File Watcher Event Throttling**: Prevents resource exhaustion during large sync operations
  - Events now queued and processed in batches instead of immediately
  - Batch delay: 2 seconds to collect events before processing
  - Max batch size: 50 files processed at once
  - Rate limiting: 0.5 second delay between batches to yield control to HA event loop
  - Processes deletions first (fast), then new files, then modifications
  - Background processor auto-stops when no pending events
  - Prevents frontend freezing when database/filesystem are out of sync
  - Reduces log spam (one log line per batch instead of per file)

### Changed

- **File Watcher Behavior**: Disabled when no watched_folders specified
  - Watcher only starts if `watched_folders` list is non-empty
  - Prevents monitoring entire base folder (resource-intensive for large collections)
  - Clear log message explains watcher disabled and recommends scheduled scans
  - For large collections (100K+ files), use watched_folders for specific subfolders or rely on scheduled scans
  - Improves startup performance and reduces resource usage for users without watched folders configured

### Fixed

- **File Watcher Thread Safety**: Fixed race conditions in event queue access (GitHub review feedback)
  - All queue modifications now use `call_soon_threadsafe` from watchdog thread
  - Prevents data corruption when watchdog and asyncio threads access queues concurrently
  - Event deduplication: removes path from other queues when adding to new queue
  - Ensures same file path doesn't get processed multiple times from different queues

- **File Watcher Robustness**: Improved batch processor error handling
  - Added `finally` block to ensure `_is_processing` flag is always reset
  - Consistent rate limiting: always yields to event loop after each iteration
  - Prevents flag stuck at True if exception occurs outside inner try-except

### Technical

- Added event queues: `_pending_new`, `_pending_modified`, `_pending_deleted`
- Implemented `_process_event_batches()` background task with configurable throttling
- Enhanced `stop_watching()` to cancel processor task and clear pending events
- Thread-safe queue access via `call_soon_threadsafe` with lambda functions
- Cross-queue deduplication prevents redundant processing of same file
- See `dev-docs/WATCHER_THROTTLING.md` for implementation details and performance benchmarks

## [1.5.5] - 2025-12-22

### Fixed

- **Video Parser Logging Optimization**: Reduced excessive logging to prevent log spam
  - Removed warning for non-ASCII characters in file paths (normal operation with UTF-8/Unicode)
  - Removed redundant debug logs for GPS field detection and coordinate extraction
  - Removed verbose debug logs for datetime field detection and parsing
  - Removed dimension/duration logging on every video parse
  - Keeps UTF-8/Unicode-safe path handling while removing noisy warnings
  - Resolves "Module is logging too frequently" warnings in Home Assistant logs
  - Prevents hundreds of debug messages during bulk video scanning

## [1.5.4] - 2025-12-21

### Fixed

- **iPhone Video Metadata Extraction**: Fixed date extraction from iPhone .mov files
  - Added support for Apple QuickTime `comapplequicktimecreationdate` field (highest priority for iPhone videos)
  - Parser now handles multiple datetime values separated by " / " (takes first occurrence)
  - Fixed ISO 8601 timezone parsing for formats like "2021-07-10T12:37:11+0200"
  - GPS extraction already working via `comapplequicktimelocationiso6709` field
  - Resolves issue where iPhone videos showed file modification date instead of actual capture date

## [1.5.3] - 2025-12-20

### Changed

- **Streamlined libmediainfo Auto-Install**: Even better - no reload needed!
  - Now installs libmediainfo **during** integration setup if missing and auto-install enabled
  - Integration loads normally with video metadata extraction immediately available
  - No integration reload, no delay, no complexity - it just works
  - Manual `install_libmediainfo` service still auto-reloads for existing installations
  - Quick network check (5s) fails fast when internet is down
  - Reduced timeouts: APK 30s, APT 60s (was 60s/120s)

### Fixed

- **Graceful Scan Abort on Database Closure**: Prevents log spam when integration reloads during scan
  - Detects "no active connection" errors and aborts scan immediately
  - Prevents 1000+ error log entries when database is closed during active scan
  - Rate limits other scan errors to max 10 log entries per scan
  - Clear warning message when scan is aborted due to database closure
  - Resolves "Module is logging too frequently" warnings

- **Blocking I/O Warning**: Fixed blocking call to `Image.open()` in file watcher/manual scan context
  - EXIF extraction now runs in executor thread when scanning individual files
  - Prevents "Detected blocking call to open" warnings in Home Assistant logs
  - Both image (EXIF) and video (pymediainfo) metadata extraction now properly async

- **Timestamp Handling on Linux**: Fixed `created_time` and `modified_time` swap on Linux/Unix systems
  - Now uses `st_birthtime` when available (macOS, BSD)
  - Falls back to `st_ctime` on Linux (which is inode change time, not creation time)
  - `modified_time` always uses `st_mtime` (modification time)
  - Note: On Linux, true file creation time is not available from filesystem
  - Service responses now show correct modification timestamps

### Documentation

- **Geocoding Language Persistence**: Clarified that location names are cached permanently
  - Existing geocoded files retain their original language
  - Only newly scanned files or manual `geocode_file` service calls get new language setting
  - To update all files: Use `geocode_file` service individually or clear database and re-scan
  - This is by design for performance (avoids re-geocoding 1000s of files on every scan)

## [1.5.1] - 2025-12-18

### Added

- **Automatic libmediainfo Installation**: New `auto_install_libmediainfo` configuration option (default: false)
  - Automatically installs libmediainfo system library when enabled via configuration options (no restart required to trigger)
  - Simplifies video metadata extraction setup for Home Assistant OS/Supervised users
  - ~~Creates persistent notification prompting for manual Home Assistant restart after successful installation~~ (Changed in next release: Now automatically reloads integration)
  - ⚠️ **Note**: After each Home Assistant core upgrade, the system library will be automatically reinstalled on next restart (option stays enabled). ~~A new persistent notification will prompt for the additional restart to complete setup.~~ (Changed in next release: Reloads automatically)
  - Manual installation also available via `media_index.install_libmediainfo` service

- **Sensor Attribute**: New `libmediainfo_available` boolean attribute on scan status sensor
  - Shows True/False to indicate if libmediainfo system library is installed and working
  - Useful for monitoring, troubleshooting, and automations
  - Updates with every sensor state change
  - Easy way to verify video metadata extraction capability without checking logs

- **Geocoding Language Support**: Geocoding now respects Home Assistant's configured language
  - When `use_native_language` is disabled, location names are returned in your HA instance's language setting
  - Falls back to English if language not configured
  - Benefits international users who want location names in their preferred language (e.g., German HA → German location names)

### Fixed

- **Performance Optimization**: Geocoding cache statistics now use batched updates
  - Cache hit/miss counters accumulated in-memory and flushed every 100 lookups
  - Additional flush on scan completion to ensure accurate final statistics
  - Reduces database I/O overhead during bulk scanning operations
  - New constant: `GEOCODE_STATS_BATCH_SIZE = 100`

### Technical Details

- Persistent notification ID: `media_index_libmediainfo_restart` (automatically dismisses on restart)
- Installation helper now returns structured status dictionary for service responses
- Geocoding stats batching implemented with in-memory counters: `_geocode_stats_cache_hits`, `_geocode_stats_cache_misses`, `_geocode_stats_counter`

## [1.5.0] - 2025-12-14

### Added

- **Burst Detection Mode**: New `mode: burst` parameter for `get_related_files` service
  - Time-based filtering: ±N seconds around reference photo's timestamp (default ±2 minutes)
  - GPS-based filtering: Haversine distance calculation for location matching (default 50 meters)
  - Automatic fallback to time-only matching when GPS data unavailable
  - Configurable sort order: chronological (`time_asc`) or reverse (`time_desc`)
  - Returns `seconds_offset` and `distance_meters` for each matching photo
  - Same-year restriction prevents cross-year matches for burst detection
  - Designed for Media Card v5.5+ "Burst Review" feature
  - Example use case: Compare rapid-fire shots to select the best photo for keeping

- **Burst Metadata Persistence**: New `update_burst_metadata` service for tracking burst review sessions
  - Writes `burst_favorites` (JSON array of favorited filenames) to all files in a burst group
  - Writes `burst_count` (integer) to record total files in burst at review time
  - Enables historical tracking even if files are later deleted or parameters change
  - New database columns: `exif_data.burst_favorites` (TEXT), `exif_data.burst_count` (INTEGER)
  - Database migration automatically adds columns to existing installations

- **Anniversary Mode Support**: Enhanced `get_random_items` service for "On This Day" features
  - New parameters: `anniversary_month`, `anniversary_day`, `anniversary_window_days`
  - Wildcards supported: Use `"*"` for any month/day to find all photos matching pattern
  - Window expansion: `anniversary_window_days` adds ±N days tolerance around target date
  - SQL date component matching: `strftime('%m', ...)` and `strftime('%d', ...)` for cross-year queries
  - Designed for Media Card v5.5+ "Through the Years" feature showing photos from same date across all years

- **Database Cleanup Service**: New `cleanup_database` service for maintenance
  - Validates all database entries against filesystem
  - Removes entries for files that no longer exist
  - Dry-run mode by default for safe testing (`dry_run: true`)
  - Returns list of stale files found/removed with counts
  - Solves 404 errors from moved/deleted files
  - Useful after bulk file operations outside Home Assistant

- **Favorites Index**: Added database index on `is_favorited` column
  - Improves query performance when using `favorites_only` filter
  - Optimizes Media Card v5.5+ filtering features

### Fixed

- **Foreign Key Constraints** 🚨 **CRITICAL DATA INTEGRITY FIX**
  - SQLite foreign key constraints were disabled by default, causing `ON DELETE CASCADE` to never work
  - Added `PRAGMA foreign_keys = ON` during database initialization
  - **Impact**: Prevents orphaned EXIF data accumulation on all new and existing installations
  - **User Action Required**: Existing installations should run `cleanup_database` service to remove accumulated orphans
  - This was a silent data integrity issue affecting all installations since v1.0

- **Orphaned EXIF Data Cleanup**
  - Enhanced `cleanup_database` service to detect and remove orphaned exif_data rows
  - Orphan detection now runs in both dry_run and live modes for visibility
  - Added `orphaned_exif_removed` count in service response
  - Uses optimized single-query deletion instead of separate count + delete
  - **Result**: Test cleanup removed 1,432,402 orphaned rows, reclaimed 232.68 MB from one database
  - Provides public `cleanup_orphaned_exif()` method for proper encapsulation

- **Database Bloat Prevention**: Added automatic SQLite VACUUM operations
  - VACUUM now runs automatically after `cleanup_database` service completes (when `dry_run=false`)
  - Weekly automatic VACUUM scheduled to reclaim space from deleted/updated rows
  - Fixes database file growing indefinitely due to SQLite's copy-on-write behavior
  - Returns `db_size_before_mb`, `db_size_after_mb`, and `space_reclaimed_mb` in cleanup response
  - Added error handling for file size checks (FileNotFoundError on fresh installs)
  - Provides public `vacuum_database()` method for proper encapsulation
  - Resolves issue where 22MB database held only 172 files due to accumulated ghost data

- **Geocode Cache Statistics Tracking**
  - Fixed cache miss tracking to occur at lookup time, not after API call
  - Cache misses now counted even when API calls fail (network errors, rate limits)
  - Provides accurate cache effectiveness statistics regardless of API availability
  - Added singleton pattern comment explaining `CHECK (id = 1)` constraint

- **Cleanup Database Service Schema**: Fixed schema to allow `entity_id` parameter
  - Added `extra=vol.ALLOW_EXTRA` to service schema
  - Resolves "extra keys not allowed @ data['entity_id']" error when using target selector
  - Service now works correctly with both target selector and direct service calls

- **Video Metadata Extraction**
  - **NEW**: Integrated `pymediainfo` library for comprehensive video metadata extraction
  - **Extracts from pymediainfo**:
    - DateTime: `encoded_date`, `tagged_date`, `recorded_date`, `mastered_date` fields
    - GPS: `recorded_location` field (Android/Samsung) or `xyz` field (other formats)
    - Dimensions: `width` and `height` from Video track (now properly saved to database)
    - Duration: Converted from milliseconds to seconds (now properly saved to database)
    - Rating: 0-5 star rating from General track
  - **Fallback methods**: 
    - Rating: mutagen MP4 tags (iTunes-style rating)
    - DateTime: Filename patterns → filesystem timestamps
  - **System Requirements**: Requires `libmediainfo` system library (see README Prerequisites)
  - **Fixed**: Video dimensions and duration now saved to `media_files` table (previously only in exif_data)
  - Successfully tested on Android, Samsung, and iPhone videos
  - Tested datetime formats: "2020-05-16 03:37:57 UTC", "2025-07-06 01:28:44"
  - All logging changed from info/warning to debug level to reduce system log noise
  - Prevents null `date_taken` values that caused incorrect sort order in sequential mode
  - Fixes infinite video replay loop when videos with null dates appeared at position 1

### Service Parameters

**get_related_files** (burst mode):
- `mode` (required): Set to `"burst"` for burst detection
- `reference_path` or `media_source_uri` (required): Reference photo path or URI
- `time_window_seconds` (optional, default 120): Time window in seconds (±)
- `prefer_same_location` (optional, default true): Enable GPS proximity filtering
- `location_tolerance_meters` (optional, default 50): Maximum GPS distance for matching
- `sort_order` (optional, default "time_asc"): Result ordering

**update_burst_metadata**:
- `burst_files` (required): List of all file URIs in the burst group
- `favorited_files` (required): List of file URIs marked as favorites
- Returns: `files_updated`, `burst_count`, `favorites_count`

### Changed

- **get_related_files Service**: Now includes `is_favorited` and `rating` fields in burst results
- **get_related_files Service**: Now includes `media_source_uri` for all returned items
- **Service Schema**: Added `extra=vol.ALLOW_EXTRA` to allow `entity_id` from target parameter

### Technical Details

- URI to path conversion uses configured `base_folder` and `media_source_uri` settings
- Favorited filenames stored (not full paths) for portability
- Empty favorites stored as `NULL` rather than empty JSON array
- All files in burst receive same metadata regardless of individual favorite status

## [1.4.0] - 2025-11-25

### Added

- **Complete Media-Source URI Support**: All services now support `media-source://` URIs throughout
  - `get_random_items` and `get_ordered_files` accept URIs for `folder` parameter
  - All file operation services (`get_file_metadata`, `geocode_file`, `mark_favorite`, `delete_media`, `mark_for_edit`) accept `media_source_uri` parameter as alternative to `file_path`
  - Services return both `path` and `media_source_uri` for each item
  - Full backward compatibility maintained - all services still work with `file_path` only

- **Automatic URI Construction**: Integration automatically constructs `media_source_uri` from `base_folder` if not explicitly configured
  - Format: `media-source://media_source` + `base_folder`
  - Example: `/media/Photo/PhotoLibrary` → `media-source://media_source/media/Photo/PhotoLibrary`
  - Simplifies configuration for standard paths under `/media`

- **Sensor Attribute Exposure**: `media_source_uri` configuration exposed as sensor state attribute for verification and debugging

- **Enhanced Filter Support**: Advanced filtering capabilities for Media Card v5.3.0+ integration
  - `favorites_only` filter parameter in `get_random_items` service
  - Date range filtering using EXIF `date_taken` with `created_time` fallback
  - Proper null handling for date range filters

### Fixed

- **Startup Scan Configuration**: Startup scan now properly respects `scan_on_startup` configuration setting
  - Previously defaulted to `True` even when explicitly set to `False`
  - Added logging when startup scan is disabled by configuration

- **Config Flow**: Fixed deprecated `config_entry` assignment in OptionsFlow
  - Removed explicit `__init__` method - parent class provides `self.config_entry` automatically
  - Eliminates Home Assistant 2025.12+ deprecation warning

- **Home Assistant Startup Blocking**: Scan no longer blocks HA startup process
  - Initial scan triggered after `EVENT_HOMEASSISTANT_STARTED` instead of during setup phase
  - Eliminates "Setup timed out for stage 2" errors
  - HA starts immediately, scan runs in background after startup complete

- **Logging Optimization**: Dramatically reduced log noise in production
  - Removed INFO-level logging from service handlers (called on every slideshow advance)
  - Removed debug logs from cache manager hot paths
  - Removed duplicate log messages
  - Cleaner logs focused on important events only

### Changed

- **URI-Based Workflow**: Backend now handles all URI ↔ filesystem path conversions
  - Frontend (Media Card) uses URIs exclusively
  - Cleaner separation of concerns aligned with Home Assistant's media-source system

### Documentation

- Added comprehensive `media_source_uri` parameter documentation for all services
- Documented when explicit URI configuration is required (custom `media_dirs` mappings)
- Added configuration examples for standard and custom media directory setups

### Migration Notes

**Automatic Migration**: No configuration changes required for existing users. The integration automatically constructs URIs from your existing `base_folder` paths.

**When to Configure `media_source_uri` Explicitly**: Only required when using custom `media_dirs` mappings where filesystem path differs from media-source URI path.

Example custom mapping requiring explicit configuration:
```yaml
# configuration.yaml
homeassistant:
  media_dirs:
    local: /config/www/local  # Maps media-source://media_source/local to /config/www/local

# Media Index configuration
sensor:
  - platform: media_index
    name: "LocalPhotos"
    base_folder: "/config/www/local/photos"  # Filesystem path
    media_source_uri: "media-source://media_source/local/photos"  # Must specify - URI differs!
```

For standard paths under `/media`, automatic construction works perfectly:
```yaml
sensor:
  - platform: media_index
    name: "PhotoLibrary"
    base_folder: "/media/Photo/PhotoLibrary"
    # media_source_uri auto-constructed: media-source://media_source/media/Photo/PhotoLibrary
```

## [1.3.1] - 2025-11-XX

### Initial Release

- Database-backed media indexing with EXIF metadata extraction
- GPS location geocoding with native language support
- File system watching with automatic cache updates
- Scheduled scanning (startup, hourly, daily, weekly)
- Services for random/ordered file selection, metadata retrieval, and file management
- SQLite cache with efficient querying
- Home Assistant sensor integration
