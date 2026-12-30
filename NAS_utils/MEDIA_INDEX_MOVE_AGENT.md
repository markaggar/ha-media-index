# Media Index Move Agent (NAS helper)

`media_index_move_agent.py` executes queued file operations requested by Home Assistant's
Media Index integration when `move_mode` is set to **spool**: moves to `_Junk` / `_Edit`,
restores back, and in-place rating writes (favourites) when ExifTool is available. Home
Assistant is given **read-only** access to the media share plus write access to a small
spool share; this helper runs on the NAS under an account that can write the media share,
validates each request, performs the operation (never a permanent delete — only into
`_Junk` / `_Edit` and back), and writes a result file that Home Assistant reconciles.

- Python 3.8+ standard library only (Synology DSM ships `python3`)
- One helper serves every Media Index instance sharing the same spool root
- No network access, no shell, no arbitrary destinations; ExifTool is optional and is the
  only external program the helper ever runs (for the `rate` op)

See `dev-docs/SPOOLED_FILE_OPERATIONS.md` in the integration repository for the full
protocol and security model.

## Permissions model

| Account | Media share(s) | Spool share | Script/config |
|---|---|---|---|
| Home Assistant (e.g. SMB user `hassio`) | **read-only** | read/write | none |
| Helper user (e.g. `aggarmedia`) | read/write (also write on JPEG files and their folders for rating writes) | read/write | read (config not writable by HA) |

Keep the helper script and its config **outside** the spool share so Home Assistant
cannot alter them (in this deployment: `/volume1/photo/scripts/`).

## Spool layout

```
<spool_root>/
  _state/
    heartbeat.json               # written by the helper every pass (HA reports helper_stale
                                 # and requires it before queueing: proves the share is mounted)
  <instance>/                    # auto-named by Media Index: <folder>_<full entry id>,
                                 # e.g. PhotoLibrary_01KRSCB3J8A7ZP5GNEPRF3JJJK
    inbox/<id>.json              # HA writes requests here
    cancelled/<id>.cancel        # HA cancel markers
    processing/                  # helper claims requests here
    done/<id>.json               # helper results (completed / cancelled), mode 0644
    failed/<id>.json             # helper results (failed), mode 0644

<state_dir>/                     # private helper state (see state_dir below), NOT on the spool share
  agent.lock                     # single-instance lock (kept out of the HA-writable share)
  <instance>/<id>.journal        # destination/state journal written before the move, mode 0600
  <instance>/origins.json        # quarantine ledger: quarantined path -> original path, mode 0600
```

Helper-created spool folders get mode `0775` and results `0644` explicitly (not filtered by umask)
so a separate Home Assistant account can write inbox requests and delete processed results.

Several Media Index instances on the same NAS share one `<spool_root>`; each gets its
own `<instance>` subfolder by configuring the **same** `spool_folder` in every Media
Index entry. The instance folder name is shown on the Media Index sensor as
`spool_instance` (and `spool_folder` is the shared root). Each instance must be listed
in the helper's `instances` map, which binds it to its media root — see
[Trust boundary of the spool share](#trust-boundary-of-the-spool-share).

### Trust boundary of the spool share

`instances` is keyed by the spool instance folder name (`<slug>_<entry id>`, shown on the
Media Index sensor as `spool_instance`), so every request is resolved through the mapping
of the instance folder it was found in. A request may only use the `media_root` bound to
its own instance (`unknown_instance` when the instance is not listed, `media_root_mismatch`
when the request names a different root). That removes the ambiguity of a map keyed by the
HA-side path: two Home Assistant installs — or two entries — that use the same
`base_folder` string can be mapped to different NAS trees, and a misconfigured entry
cannot reach another instance's files.

That binding is **not** a boundary between Home Assistants that share one spool share:
the instance folder is not authenticated, so any principal that can write to
`<spool_root>` can put a request into any instance's `inbox/` and the helper will process
it as that instance — every Home Assistant configured with the same `spool_folder`, and
anything else with write access to the share. What any writer can do is still confined to
the four fixed operations inside a mapped root (nothing is ever unlinked, `junk` and
`restore` never replace an existing file, restores are pinned to the origin ledger,
`rate` only rewrites JPEG rating tags), but the helper does not attribute or cap requests
per writer: the queue cap (`spool_max_pending`) and the pending-path reservation live in
Home Assistant, not in the helper.

Do **not** share a spool root between Home Assistant instances you trust differently
(e.g. production and a dev/test copy): every writer of that spool share can request moves
in every root any of the instances in `instances` is mapped to. Give each trust level its
own spool root and helper config (each helper's `instances` then lists only that group's
instances).

## Configuration

`media_index_move_agent.py` looks for `media_index_move_agent.json` next to the script
by default; pass `--config PATH` to use another file.

```json
{
  "spool_root": "/volume1/MediaIndexSpooler",
  "instances": {
    "PhotoLibrary_01KRSCB3J8A7ZP5GNEPRF3JJJK": {
      "media_root": "/media/shareddata/TestPictures/PhotoLibrary",
      "nas_path": "/volume1/SharedData/TestPictures/PhotoLibrary"
    },
    "OneDrive_01KDCNKVPJHYE2SVAPTJP1CKQ0": {
      "media_root": "/media/photo/OneDrive",
      "nas_path": "/volume1/photo/OneDrive"
    }
  },
  "retention_days": 30,
  "log_file": "/volume1/photo/scripts/media_index_move_agent.log",
  "exiftool": "/volume1/photo/scripts/exiftool/exiftool"
}
```

| Field | Required | Description |
|---|---|---|
| `spool_root` | yes | NAS path of the spool share (what Home Assistant sees as `spool_folder`). |
| `instances` | yes | Maps each spool instance folder name (the sensor's `spool_instance` attribute) to `{"media_root": ..., "nas_path": ...}`: the HA `base_folder` that instance sends in requests (also the sensor's `media_path` attribute) and the same folder as the NAS sees it. An instance that is not listed is rejected with `unknown_instance`; a request whose `media_root` differs from its instance's entry is rejected with `media_root_mismatch`. The instance name embeds the config entry id, so a deleted and re-added Media Index entry gets a new name. A key starting with `@`, `.` or `_` is rejected by config validation: such spool folders are skipped by discovery and would never be scanned. See [Trust boundary of the spool share](#trust-boundary-of-the-spool-share). |
| `allowed_extensions` | no | List of allowed media extensions. Defaults to the Media Index media types (`.jpg`, `.jpeg`, `.png`, …, `.mp4`, `.mov`, …). An empty list disables the extension filter. |
| `retention_days` | no | Prune processed result files, cancel markers and stale journals older than this many days (default 30, `0` disables). |
| `log_file` | no | Log file path (also logs to stderr). |
| `poll_interval` | no | Default sleep for `--loop` (default 5 seconds). |
| `state_dir` | no | Private helper state directory for recovery journals and the single-instance lock (default: `media_index_move_agent_state` next to the config file). It must be **outside** the spool share so Home Assistant cannot write to it (a `state_dir` equal to or inside `spool_root` is rejected); in this deployment `/volume1/photo/scripts/media_index_move_agent_state`. |
| `exiftool` | no | Path to the ExifTool executable used for rating writes (favourites). Optional: when omitted, `exiftool` is looked up on `PATH`. Without a working ExifTool the helper still does moves and restores, advertises `ops` without `rate`, and rejects `rate` requests with `rating_tool_unavailable`. |
| `rating_extensions` | no | Extensions that may receive a rating write (default `[".jpg", ".jpeg"]`, mirroring direct mode's JPEG-only `write_rating`). |
| `exiftool_timeout` | no | Seconds before an ExifTool invocation is abandoned (default 300; a slow, busy NAS can take a while for a large JPEG). |

To find the NAS path of a media share, open a shell on the NAS and look under
`/volume1`; the HA `base_folder` of each Media Index entry is shown on its sensor as
`media_path`, and the spool instance folder name (the key in `instances`) as
`spool_instance`. With spool mode enabled the spool subfolder
`<spool_root>/<spool_instance>` already exists (or is listed under the spool share).

## Usage

```sh
python3 /volume1/photo/scripts/media_index_move_agent.py --version
python3 /volume1/photo/scripts/media_index_move_agent.py --config /volume1/photo/scripts/media_index_move_agent.json --once
python3 /volume1/photo/scripts/media_index_move_agent.py --config /volume1/photo/scripts/media_index_move_agent.json --loop --sleep 5
```

| Flag | Description |
|---|---|
| `--once` | Process all queued requests once, prune old results, exit. Use this for a Scheduled Task (recurring schedule). |
| `--loop` | Keep running; run a pass every `--sleep` seconds (default from config). Use this for a boot-up Triggered Task. `--once` and `--loop` are mutually exclusive. |
| `--sleep SECONDS` | Poll interval for `--loop`. |
| `--config PATH` | Config file (default: `media_index_move_agent.json` next to the script). |
| `--log-file PATH` | Override `log_file` from config. |
| `--debug` | Verbose logging. |
| `--version` | Print helper version. |

Exit codes: `0` success (including per-request rejections, which are reported in
`failed/`), `1` spool storage unavailable (`--once` only), `2` invalid configuration.
An overlapping run exits `0` without doing anything when another pass holds
`<state_dir>/agent.lock`. In `--loop` mode an unavailable spool (e.g. the volume has not
mounted yet at boot) is logged and retried every `--sleep` seconds rather than exiting.

### Synology Task Scheduler

Recommended: run continuously at boot so moves happen within seconds.

- Control Panel → Task Scheduler → Create → **Triggered Task** → User-defined script.
- General: Task name e.g. `Media Index Move Agent`; User: the helper user (e.g. `aggarmedia`); Event: **Boot-up**.
- Task Settings → Run command:
  ```sh
  python3 /volume1/photo/scripts/media_index_move_agent.py --config /volume1/photo/scripts/media_index_move_agent.json --loop --sleep 5
  ```
- Enable "Send run details by email" only if wanted; logs are in `log_file`.

Alternative: a **Scheduled Task** every 1–5 minutes with `--once` (works with a hard
crash-restart cadence; latency equals the schedule interval).

After installing, start it once manually (`--once`) to confirm there are no
permission/config errors, then enable the task.

## How requests are processed

1. Scans every `<spool_root>/<instance>/{processing,inbox}` for `<32-hex>.json` requests (ignores dotfiles, journals and foreign names). Inbox `rate` requests are handled first in a pass, before inbox moves, so a rating queued just before a delete/edit lands in the file before it moves.
2. Validates the request: `version` must be `2`, `request_id` must be 32 hex chars and match the filename, `instance` must match the folder, `op` ∈ `junk|edit|restore|rate`, the instance must be listed in `instances` and `media_root` must equal its configured `media_root`, `path` (and `restore_target`) must be safe relative POSIX paths.
3. Resolves the source inside the mapped NAS media root, rejects symlinks, non-regular files, paths escaping the root, disallowed extensions, and sources already inside `_Junk`/`_Edit` (for junk/edit/rate).
4. Honours `cancelled/<id>.cancel` (returns `status: "cancelled"` without touching the file).
5. Writes a journal (`<state_dir>/<instance>/<id>.journal`, state `executing`, chosen destination — file and directory fsynced) before moving. Destinations are published **without ever replacing an existing file**: `junk` and `restore` use a hard link (atomic, fails if the destination exists) followed by unlinking the source, with a cross-volume fallback that copies to an exclusive temp file and links that into place (or creates the destination with `O_EXCL` on filesystems without hard links). A file another writer creates between planning and publishing is therefore never destroyed: `junk` steps over a taken name with the next `_1`, `_2`, … suffix, `restore` fails with `dest_exists`. Only `edit` replaces an existing destination (`os.replace`, cross-volume via temp + `os.replace`), which is the documented `_Edit` overwrite. The source and destination directories are fsynced before completion is recorded:
   - `junk`: to `<root>/_Junk/<name>` (collision → `_1`, `_2`, …; never overwrites)
   - `edit`: to `<root>/_Edit/<name>` (overwrites existing regular file; symlink/dir rejected)
   - `restore`: from `_Junk`/`_Edit` back to `restore_target` (parent dirs created; destination must not exist)

   A collision-stepped destination is written to the journal *before* it is published, so an interruption can never make recovery credit an unrelated file at the old name. Restores are pinned: every junk/edit move records `quarantined path → original path` in the private origin ledger (`<state_dir>/<instance>/origins.json`, outside the HA-writable share), and a restore whose `restore_target` differs from the recorded origin fails with `restore_target_mismatch` — a compromised Home Assistant cannot rename a photo by queueing a junk move and a restore to an arbitrary path. Files quarantined before the ledger existed have no entry and are restored with a warning; a ledger that exists but cannot be read or parsed rejects the restore with `restore_origin_unreadable` (it never fails open), while a move still completes and logs a warning instead of overwriting the unreadable ledger.
6. Marks the journal `moved`, writes the result atomically into `<instance>/done/` (`completed`/`cancelled`) or `<instance>/failed/` with an error code (`not_found`, `dest_exists`, `path_outside_root`, `symlink_rejected`, `unknown_instance`, `media_root_mismatch`, `unsupported_version`, `instance_mismatch`, `invalid_path`, `already_quarantined`, `unsupported_extension`, `restore_target_mismatch`, `restore_origin_unreadable`, `move_failed`, …), and only then removes the request and journal. Results are published world-readable (`0644`) so a separate Home Assistant account can read them; journals stay `0600`.
7. If a run is interrupted after the move but before the result is published, the next pass replays the outcome from the journal (state `moved` → `completed`, including for `edit` so a newer file that reappeared at the source cannot overwrite the published `_Edit` copy; state `executing` → re-validate the paths, check source/destination, and only unlink the source when the destination is verifiably this source's published copy — the same inode, or identical contents compared byte for byte). If the destination was published but the source could not be removed, the request and journal are kept so the next pass finishes it instead of reporting a failure. A media root that is not a populated directory — missing, or present but empty because the volume is not mounted — counts as unavailable: a request is deferred (not failed) while it still has a journal, so a recorded move is replayed once the volume returns, and the deferral is logged as one warning per request with later passes at debug level. A request whose result could not be written is kept for retry. Retention pruning never deletes a journal whose request is still in `processing/`; journals are otherwise removed as soon as their request finishes or is gone.
8. Updates `_state/heartbeat.json` (including `ops` and `exiftool_version`); requests left in `processing/` by an interrupted run are recovered on the next pass.

### Rating writes (`rate`)

Favourites are stored in the database immediately by Home Assistant; the file's rating tag is written by the helper so the favourite survives a re-index.

- Request fields: `op: "rate"`, `path` (media-relative JPEG), `rating` (`0` = not favourite, `5` = favourite); integer 0–5 accepted.
- Implemented with ExifTool: `exiftool -overwrite_original -charset filename=UTF8 -EXIF:Rating=<n> -XMP:Rating=<n> -- <file>`. `-overwrite_original` publishes the rewritten copy with an atomic rename (the photo's EXIF/XMP blocks change, ownership, permissions and timestamps are kept), so a write that is killed at the timeout can never leave a half-rewritten photo.
- A stale `<file>_exiftool_tmp` left by an interrupted write is removed before the next attempt (otherwise ExifTool refuses with "Temporary file already exists"); a failed or timed-out attempt also removes its own temp file. The file and its folder must be writable by the helper user.
- Both EXIF and XMP ratings are written: the integration reads `EXIF:Rating` first and falls back to `XMP:Rating`, so leaving a stale XMP rating would make an unfavourite read back as a favourite.
- After writing, the helper reads the tags back (`exiftool -j -G0 -EXIF:Rating -XMP:Rating`) and only reports `completed` when both equal the requested value.
- No journal is written: a rating write moves nothing and repeating it is idempotent.
- Failure codes: `invalid_rating`, `unsupported_rating_type` (extension not in `rating_extensions`), `not_found`, `already_quarantined`, `rating_tool_unavailable` (no ExifTool), `rating_tool_timeout`, `rating_write_failed`, `rating_verify_failed`.
- Restore failure codes include `restore_target_mismatch` (the target is not the recorded origin of the quarantined file) and `restore_origin_unreadable` (the origin ledger exists but cannot be read or parsed, so the origin cannot be verified).
- The heartbeat advertises `"ops": ["junk", "edit", "restore", "rate"]` (and `exiftool_version`) only when ExifTool is usable; Media Index queues no `rate` requests against a helper that does not list it.

### Installing ExifTool on Synology

ExifTool is a single Perl script plus a `lib/Image/ExifTool` tree; DSM already ships Perl (`/usr/bin/perl`), and no root install is needed if it lives next to the helper scripts:

```sh
cd /volume1/photo/scripts
ver=$(curl -fsSL https://exiftool.org/ver.txt)
curl -fsSL -o exiftool.tar.gz \
  "https://sourceforge.net/projects/exiftool/files/Image-ExifTool-$ver.tar.gz/download"
tar xzf exiftool.tar.gz
mv "Image-ExifTool-$ver" exiftool && rm exiftool.tar.gz
chmod +x exiftool/exiftool
./exiftool/exiftool -ver
```

`exiftool.org` links every release through SourceForge, so the tarball comes from the SourceForge mirror; install it on a volume that is **not** mounted `noexec` (`/volume1`, not `/tmp`).

Then point the helper config at it: `"exiftool": "/volume1/photo/scripts/exiftool/exiftool"` (or leave `exiftool` out and add the folder to the task's `PATH`). The next helper pass logs the version and lists `rate` in the heartbeat; Home Assistant then starts queuing favourite writes.

### Spool confinement

Everything the helper reads, writes or deletes under `<spool_root>` is anchored to
directory descriptors opened with `O_DIRECTORY | O_NOFOLLOW` (Linux). A symlinked
`<instance>` (or a symlinked `inbox`/`processing`/`done`/`failed`/`cancelled`/`_state`)
is skipped with an error instead of followed, request/result/cancel files are opened
`O_NONBLOCK | O_NOFOLLOW` and rejected unless they are regular files (a FIFO cannot stall
the pass), each temporary file is created with `O_CREAT | O_EXCL | O_NOFOLLOW`, and
retention pruning only removes regular files named `<32-hex>.json`/`<32-hex>.cancel` (or
`<32-hex>.journal` in the private state directory). Recovery journals live outside the
HA-writable spool share in `state_dir`; a journal planted in `processing/` is ignored.

## Monitoring

- On the Media Index sensor (spool mode): `move_mode`, `spool_folder`, `spool_instance`, `pending_moves`, `failed_moves`, `helper_last_seen`, `helper_stale`.
- `helper_stale` becomes `true` when `_state/heartbeat.json` has not been updated for 5 minutes (helper not running / crashed / wrong `spool_root`).
- `_state/heartbeat.json` also lists `ops` (e.g. `["junk","edit","restore","rate"]`) and `exiftool_version`; `rate` only appears when ExifTool was found.
- Integration logs show reconciliation results (`Spool move completed`, `Spool restore completed`, `Spool rating write completed`, failures).

## Troubleshooting

| Symptom | Check |
|---|---|
| `helper_stale` stays true | Is the task running? Does `spool_root` in the helper config match the HA `spool_folder` mount? Is `_state/heartbeat.json` being updated? |
| `unknown_instance` in `failed/` | The spool instance folder is not in the helper's `instances` config. Copy the sensor's `spool_instance` value as the key and map it to the instance's `media_path` and NAS path. A deleted and re-added Media Index entry gets a new entry id, hence a new spool folder name. |
| `media_root_mismatch` in `failed/` | The instance is listed in `instances` but the request names a different `media_root` — the mapping is stale (e.g. the instance's base folder changed); update `media_root` in that instance's entry. |
| `Permission denied` in the helper log | Helper user needs write access to the media share (and the `_Junk`/`_Edit` folders) and to `<spool_root>/<instance>`. |
| `Another ... run holds the lock` | A previous pass is still running (slow NAS or long retention prune); overlapping scheduled runs are skipped safely. |
| Request rejected with `invalid_request_id` / `unsupported_version` | Helper version out of date with the integration — redeploy `media_index_move_agent.py`. |
| `dest_exists` on restore | The original file was recreated (or a new file took its place) before the restore ran; resolve manually. |
| Favourite not persisted to the file — `mark_favorite` returns `exif_update: "unavailable"` | The helper's heartbeat has no `rate` in `ops`: ExifTool is missing or `exiftool` in the config does not point at an executable file. Run `<exiftool> -ver` as the helper user, fix the config and wait for the next pass. |
| `rating_write_failed` in `failed/` | The helper user cannot write the JPEG file or its folder (ExifTool creates a sibling temp file), or the file's EXIF block is corrupt enough that ExifTool refuses to rewrite it (ExifTool exits 1, e.g. `Error reading OtherImageStart data in IFD0`). The favourite is still recorded in the database; nothing else is affected. |
| `unsupported_rating_type` in `failed/` | Only `rating_extensions` (default `.jpg`, `.jpeg`) can be rated, matching direct mode. |
| `restore_target_mismatch` in `failed/` | The restore asked for a different location than the one the file was quarantined from. Restore to the original path (from the Media Index move history) or move the file manually. |
| `restore_origin_unreadable` in `failed/` | The origin ledger `<state_dir>/<instance>/origins.json` exists but is unreadable or corrupt, so restores fail closed until it is repaired (inspect/fix the JSON by hand). Moves are unaffected; a junk/edit completion logs a warning and leaves the ledger untouched. |
| `media_root_unavailable` | The instance's `nas_path` is missing or is an empty directory (an unmounted volume can leave its mountpoint behind). A request that still has a journal is deferred instead of failed — check the volume/mount, fix `nas_path`, and the deferred request completes on a later pass. |
