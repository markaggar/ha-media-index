# Media Index Move Agent (NAS helper)

`media_index_move_agent.py` executes queued file moves requested by Home Assistant's
Media Index integration when `move_mode` is set to **spool**. Home Assistant is given
**read-only** access to the media share plus write access to a small spool share; this
helper runs on the NAS under an account that can write the media share, validates each
request, performs the move (never a permanent delete — only into `_Junk` / `_Edit` and
back), and writes a result file that Home Assistant reconciles.

- Python 3.8+ standard library only (Synology DSM ships `python3`)
- One helper serves every Media Index instance sharing the same spool root
- No network access, no shell commands, no arbitrary destinations

See `dev-docs/SPOOLED_FILE_OPERATIONS.md` in the integration repository for the full
protocol and security model.

## Permissions model

| Account | Media share(s) | Spool share | Script/config |
|---|---|---|---|
| Home Assistant (e.g. SMB user `hassio`) | **read-only** | read/write | none |
| Helper user (e.g. `aggarmedia`) | read/write | read/write | read (config not writable by HA) |

Keep the helper script and its config **outside** the spool share so Home Assistant
cannot alter them (in this deployment: `/volume1/photo/scripts/`).

## Spool layout

```
<spool_root>/
  _state/
    heartbeat.json               # written by the helper every pass (HA reports helper_stale)
    agent.lock                   # single-instance lock
  <instance>/                    # auto-named by Media Index: <folder>_<full entry id>,
                                 # e.g. PhotoLibrary_01KRSCB3J8A7ZP5GNEPRF3JJJK
    inbox/<id>.json              # HA writes requests here
    cancelled/<id>.cancel        # HA cancel markers
    processing/                  # helper claims requests here
    done/<id>.json               # helper results (completed / cancelled), mode 0644
    failed/<id>.json             # helper results (failed), mode 0644

<state_dir>/                     # private helper state (see state_dir below), NOT on the spool share
  <instance>/<id>.journal        # destination/state journal written before the move, mode 0600
```

Several Media Index instances on the same NAS share one `<spool_root>`; each gets its
own `<instance>` subfolder by configuring the **same** `spool_folder` in every Media
Index entry. The instance folder name is shown on the Media Index sensor as
`spool_instance` (and `spool_folder` is the shared root).

## Configuration

`media_index_move_agent.py` looks for `media_index_move_agent.json` next to the script
by default; pass `--config PATH` to use another file.

```json
{
  "spool_root": "/volume1/MediaIndexSpooler",
  "media_roots": {
    "/media/shareddata/TestPictures/PhotoLibrary": "/volume1/SharedData/TestPictures/PhotoLibrary",
    "/media/photo/OneDrive": "/volume1/photo/OneDrive"
  },
  "retention_days": 30,
  "log_file": "/volume1/photo/scripts/media_index_move_agent.log"
}
```

| Field | Required | Description |
|---|---|---|
| `spool_root` | yes | NAS path of the spool share (what Home Assistant sees as `spool_folder`). |
| `media_roots` | yes | Maps each instance's Home Assistant `base_folder` (the `media_root` field in requests, also the sensor's `media_path` attribute) to the same folder as the NAS sees it. Requests for an unmapped `media_root` are rejected with `unsupported_media_root`. |
| `allowed_extensions` | no | List of allowed media extensions. Defaults to the Media Index media types (`.jpg`, `.jpeg`, `.png`, …, `.mp4`, `.mov`, …). An empty list disables the extension filter. |
| `retention_days` | no | Prune processed result files, cancel markers and stale journals older than this many days (default 30, `0` disables). |
| `log_file` | no | Log file path (also logs to stderr). |
| `poll_interval` | no | Default sleep for `--loop` (default 5 seconds). |
| `state_dir` | no | Private helper state directory for recovery journals (default: `media_index_move_agent_state` next to the config file). It must be **outside** the spool share so Home Assistant cannot write to it; in this deployment `/volume1/photo/scripts/media_index_move_agent_state`. |

To find the NAS path of a media share, open a shell on the NAS and look under
`/volume1`; the HA `base_folder` of each Media Index entry is shown on its sensor as
`media_path`.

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
`_state/agent.lock`. In `--loop` mode an unavailable spool (e.g. the volume has not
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

## How a move is performed

1. Scans every `<spool_root>/<instance>/{processing,inbox}` for `<32-hex>.json` requests (ignores dotfiles, journals and foreign names).
2. Validates the request: `version` must be `2`, `request_id` must be 32 hex chars and match the filename, `instance` must match the folder, `op` ∈ `junk|edit|restore`, `media_root` must be in `media_roots`, `path` (and `restore_target`) must be safe relative POSIX paths.
3. Resolves the source inside the mapped NAS media root, rejects symlinks, non-regular files, paths escaping the root, disallowed extensions, and sources already inside `_Junk`/`_Edit` (for junk/edit).
4. Honours `cancelled/<id>.cancel` (returns `status: "cancelled"` without touching the file).
5. Writes a journal (`<state_dir>/<instance>/<id>.journal`, state `executing`, chosen destination — file and directory fsynced) before moving, then moves with `os.replace` (atomic same-volume; cross-volume fallback copies to an exclusive temp file, fsync, `os.replace` onto the destination, then unlink — an existing `_Edit` destination is only ever replaced atomically, never deleted by a failed copy). The source and destination directories are fsynced before completion is recorded:
   - `junk`: to `<root>/_Junk/<name>` (collision → `_1`, `_2`, …; never overwrites)
   - `edit`: to `<root>/_Edit/<name>` (overwrites existing regular file; symlink/dir rejected)
   - `restore`: from `_Junk`/`_Edit` back to `restore_target` (parent dirs created; destination must not exist)
6. Marks the journal `moved`, writes the result atomically into `<instance>/done/` (`completed`/`cancelled`) or `<instance>/failed/` with an error code (`not_found`, `dest_exists`, `path_outside_root`, `symlink_rejected`, `unsupported_media_root`, `unsupported_version`, `instance_mismatch`, `invalid_path`, `already_quarantined`, `unsupported_extension`, `move_failed`, …), and only then removes the request and journal. Results are published world-readable (`0644`) so a separate Home Assistant account can read them; journals stay `0600`.
7. If a run is interrupted after the move but before the result is published, the next pass replays the outcome from the journal (state `moved` → `completed`; state `executing` → re-validate the paths, check source/destination, and only unlink the source when the destination is verifiably this source's published copy — same inode, or same size+mtime). A request whose result could not be written is kept for retry.
8. Updates `_state/heartbeat.json`; requests left in `processing/` by an interrupted run are recovered on the next pass.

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
- Integration logs show reconciliation results (`Spool move completed`, `Spool restore completed`, failures).

## Troubleshooting

| Symptom | Check |
|---|---|
| `helper_stale` stays true | Is the task running? Does `spool_root` in the helper config match the HA `spool_folder` mount? Is `_state/heartbeat.json` being updated? |
| `unsupported_media_root` in `failed/` | `media_roots` in the helper config must contain the exact `media_root` string from the request — the instance's `media_path` sensor attribute. |
| `Permission denied` in the helper log | Helper user needs write access to the media share (and the `_Junk`/`_Edit` folders) and to `<spool_root>/<instance>`. |
| `Another ... run holds the lock` | A previous pass is still running (slow NAS or long retention prune); overlapping scheduled runs are skipped safely. |
| Request rejected with `invalid_request_id` / `unsupported_version` | Helper version out of date with the integration — redeploy `media_index_move_agent.py`. |
| `dest_exists` on restore | The original file was recreated (or a new file took its place) before the restore ran; resolve manually. |
