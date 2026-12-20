#!/usr/bin/env python3
"""Media Index move agent (NAS-side helper).

Executes queued file moves requested by Home Assistant's Media Index
integration (move_mode = "spool"). Home Assistant only needs read access to the
media shares and write access to one shared spool share; this helper runs under
a NAS account with write access to the media and performs the actual moves.

Spool layout (one root per NAS, one subfolder per Media Index instance):

    <spool_root>/_state/heartbeat.json
    <spool_root>/<instance>/inbox/<request_id>.json
    <spool_root>/<instance>/processing/
    <spool_root>/<instance>/done/<request_id>.json
    <spool_root>/<instance>/failed/<request_id>.json
    <spool_root>/<instance>/cancelled/<request_id>.cancel

Python 3.8+ standard library only. See MEDIA_INDEX_MOVE_AGENT.md for setup.
"""
import argparse
import errno
import fcntl
import json
import logging
import os
import re
import shutil
import socket
import stat
import sys
import time
from datetime import datetime, timezone

HELPER_VERSION = "1.0.0"
REQUEST_VERSION = 2

INBOX = "inbox"
PROCESSING = "processing"
DONE = "done"
FAILED = "failed"
CANCELLED = "cancelled"
STATE_DIR = "_state"
HEARTBEAT_FILE = "heartbeat.json"
LOCK_FILE = "agent.lock"

HEX_ID_RE = re.compile(r"^[0-9a-f]{32}$")

DEFAULT_MEDIA_EXTENSIONS = [
    ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".tiff", ".tif", ".heic", ".heif",
    ".mp4", ".mov", ".avi", ".mkv", ".webm", ".m4v", ".mpg", ".mpeg",
]

LOG = logging.getLogger("media_index_move_agent")


def utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class RequestError(Exception):
    """A request was rejected; error_code is reported back to Home Assistant."""

    def __init__(self, code, message=None):
        self.code = code
        self.message = message or code
        super().__init__("%s: %s" % (code, self.message))


def load_config(path):
    """Load and validate the helper configuration file."""
    with open(path, "r", encoding="utf-8") as fh:
        raw = json.load(fh)
    if not isinstance(raw, dict):
        raise ValueError("config must be a JSON object")

    spool_root = raw.get("spool_root")
    if not isinstance(spool_root, str) or not spool_root.strip():
        raise ValueError("config requires 'spool_root'")

    media_roots = raw.get("media_roots")
    if not isinstance(media_roots, dict) or not media_roots:
        raise ValueError("config requires a non-empty 'media_roots' object")
    for key, value in media_roots.items():
        if not isinstance(key, str) or not key or not isinstance(value, str) or not value:
            raise ValueError("media_roots must map media_root strings to NAS paths")

    allowed = raw.get("allowed_extensions", DEFAULT_MEDIA_EXTENSIONS)
    if allowed is None:
        allowed = DEFAULT_MEDIA_EXTENSIONS
    if not isinstance(allowed, list) or not all(isinstance(e, str) for e in allowed):
        raise ValueError("allowed_extensions must be a list of strings")
    allowed = [e.lower() if e.startswith(".") else "." + e.lower() for e in allowed]

    retention_days = raw.get("retention_days", 30)
    if not isinstance(retention_days, (int, float)) or retention_days < 0:
        raise ValueError("retention_days must be a non-negative number")

    log_file = raw.get("log_file")
    if log_file is not None and not isinstance(log_file, str):
        raise ValueError("log_file must be a string")

    return {
        "spool_root": spool_root,
        "media_roots": dict(media_roots),
        "allowed_extensions": allowed,
        "retention_days": float(retention_days),
        "log_file": log_file or None,
        "poll_interval": float(raw.get("poll_interval", 5)),
    }


def _is_within(path, root):
    """True if path equals root or is inside root (both normalised/real paths)."""
    path = os.path.normpath(path)
    root = os.path.normpath(root)
    if path == root:
        return True
    if not root.endswith(os.sep):
        root = root + os.sep
    return path.startswith(root)


def _validate_rel(rel_path):
    """Validate a media-root-relative POSIX path."""
    if not isinstance(rel_path, str) or not rel_path:
        raise RequestError("invalid_path", "missing path")
    if rel_path.startswith("/") or "\\" in rel_path or "\x00" in rel_path:
        raise RequestError("invalid_path", "path must be relative POSIX")
    parts = rel_path.split("/")
    for part in parts:
        if part in ("", ".", ".."):
            raise RequestError("invalid_path", "illegal path component")
    return parts


def _atomic_write_json(path, payload):
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    tmp = os.path.join(directory, "." + os.path.basename(path) + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, separators=(",", ":"))
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


class MoveAgent:
    """Processes spool requests for all Media Index instances under one spool root."""

    def __init__(self, config):
        self.spool_root = os.path.abspath(config["spool_root"])
        self.media_roots = dict(
            (key, os.path.abspath(value)) for key, value in config["media_roots"].items()
        )
        self.allowed_extensions = set(config.get("allowed_extensions", DEFAULT_MEDIA_EXTENSIONS))
        self.retention_days = float(config.get("retention_days", 30))
        self._started_at = utc_now()

    # ─── pass orchestration ──────────────────────────────────────────────────

    def run_once(self):
        stats = {
            "processed": 0,
            "completed": 0,
            "failed": 0,
            "cancelled": 0,
            "pruned": 0,
        }
        self._write_heartbeat("running", stats)
        try:
            for instance_dir in self._list_instance_dirs():
                self._process_instance(instance_dir, stats)
            stats["pruned"] = self._prune()
        finally:
            self._write_heartbeat("idle", stats)
        LOG.info(
            "Pass finished: processed=%d completed=%d failed=%d cancelled=%d pruned=%d",
            stats["processed"], stats["completed"], stats["failed"],
            stats["cancelled"], stats["pruned"],
        )
        return stats

    def _list_instance_dirs(self):
        try:
            names = sorted(os.listdir(self.spool_root))
        except OSError:
            return []
        dirs = []
        for name in names:
            if name.startswith(("@", ".", "_")):
                continue
            path = os.path.join(self.spool_root, name)
            if not os.path.isdir(path):
                continue
            if os.path.isdir(os.path.join(path, INBOX)) or os.path.isdir(
                os.path.join(path, PROCESSING)
            ):
                dirs.append(path)
        return dirs

    def _process_instance(self, instance_dir, stats):
        instance = os.path.basename(instance_dir)
        for sub in (PROCESSING, DONE, FAILED):
            try:
                os.makedirs(os.path.join(instance_dir, sub), exist_ok=True)
            except OSError as err:
                LOG.error("Cannot create %s/%s: %s", instance, sub, err)
                return

        # Recover any request left in processing by an interrupted run, then inbox.
        for subdir in (PROCESSING, INBOX):
            src_dir = os.path.join(instance_dir, subdir)
            try:
                names = sorted(os.listdir(src_dir))
            except OSError:
                continue
            for name in names:
                if name.startswith(".") or not name.endswith(".json"):
                    continue
                req_path = os.path.join(src_dir, name)
                if subdir == INBOX:
                    claimed = os.path.join(instance_dir, PROCESSING, name)
                    try:
                        os.rename(req_path, claimed)
                    except OSError as err:
                        LOG.debug("Could not claim %s/%s: %s", subdir, name, err)
                        continue
                    req_path = claimed
                stats["processed"] += 1
                try:
                    self._handle_request(instance_dir, instance, name, req_path, stats)
                except Exception as err:  # noqa: BLE001 - never let one request kill the pass
                    LOG.exception("Unexpected error processing %s/%s: %s", instance, name, err)
                    stem = name[:-5]
                    if HEX_ID_RE.match(stem):
                        try:
                            self._write_result(
                                instance_dir, FAILED, stem, instance, None, "failed",
                                error="helper_error",
                            )
                        except OSError:
                            pass
                finally:
                    try:
                        os.remove(req_path)
                    except OSError:
                        pass

    # ─── request handling ────────────────────────────────────────────────────

    def _handle_request(self, instance_dir, instance, filename, req_path, stats):
        stem = filename[:-5]
        request_id = stem if HEX_ID_RE.match(stem) else None
        op = None
        try:
            if request_id is None:
                raise RequestError("invalid_request_id", "request filename is not an id")
            try:
                with open(req_path, "r", encoding="utf-8") as fh:
                    request = json.load(fh)
            except (OSError, ValueError) as err:
                raise RequestError("invalid_json", str(err))
            if not isinstance(request, dict):
                raise RequestError("invalid_request", "request must be a JSON object")

            if request.get("request_id") != request_id:
                raise RequestError("invalid_request_id", "request_id does not match filename")
            version = request.get("version")
            if version != REQUEST_VERSION:
                raise RequestError("unsupported_version", "unsupported version: %r" % (version,))
            req_instance = request.get("instance")
            if req_instance is not None and req_instance != instance:
                raise RequestError("instance_mismatch", "instance field does not match spool folder")
            op = request.get("op")
            if op not in ("junk", "edit", "restore"):
                raise RequestError("unsupported_op", "unsupported op: %r" % (op,))

            media_root = request.get("media_root")
            if not isinstance(media_root, str) or media_root not in self.media_roots:
                raise RequestError(
                    "unsupported_media_root",
                    "media_root not in helper config: %r" % (media_root,),
                )
            nas_root = self.media_roots[media_root]
            if not os.path.isdir(nas_root):
                raise RequestError("media_root_unavailable", nas_root)

            # Cancel marker (HA asks to abort before processing)
            cancel_marker = os.path.join(instance_dir, CANCELLED, request_id + ".cancel")
            if os.path.exists(cancel_marker):
                self._write_result(
                    instance_dir, DONE, request_id, instance, op, "cancelled", error=None
                )
                stats["cancelled"] += 1
                LOG.info("Cancelled %s (%s) for %s", request_id, op, media_root)
                return

            dest_rel = self._execute(op, nas_root, media_root, request)
            self._write_result(
                instance_dir, DONE, request_id, instance, op, "completed", dest_path=dest_rel
            )
            stats["completed"] += 1
            LOG.info("Completed %s (%s): %s -> %s", request_id, op, request.get("path"), dest_rel)

        except RequestError as err:
            LOG.warning(
                "Rejected request %s (%s): %s %s",
                filename, op or "?", err.code, err.message,
            )
            if request_id is not None:
                try:
                    self._write_result(
                        instance_dir, FAILED, request_id, instance, op, "failed", error=err.code
                    )
                except OSError as werr:
                    LOG.error("Could not write failure result %s: %s", request_id, werr)
            stats["failed"] += 1

    def _execute(self, op, nas_root, media_root, request):
        root_real = os.path.realpath(nas_root)
        if not os.path.isdir(root_real):
            raise RequestError("media_root_unavailable", media_root)

        parts = _validate_rel(request.get("path"))
        src = self._resolve(root_real, parts)
        if not os.path.lexists(src):
            raise RequestError("not_found", request.get("path"))
        if os.path.islink(src):
            raise RequestError("symlink_rejected", request.get("path"))
        st = os.lstat(src)
        if not stat.S_ISREG(st.st_mode):
            raise RequestError("not_regular_file", request.get("path"))
        self._check_extension(src)

        src_real = os.path.realpath(src)
        if not _is_within(src_real, root_real):
            raise RequestError("path_outside_root", "source resolves outside media root")

        junk_dir = os.path.join(root_real, "_Junk")
        edit_dir = os.path.join(root_real, "_Edit")
        junk_real = os.path.realpath(junk_dir)
        edit_real = os.path.realpath(edit_dir)
        in_quarantine = _is_within(src_real, junk_real) or _is_within(src_real, edit_real)

        if op == "junk":
            if in_quarantine:
                raise RequestError("already_quarantined", request.get("path"))
            os.makedirs(junk_dir, exist_ok=True)
            if not _is_within(os.path.realpath(junk_dir), root_real):
                raise RequestError("path_outside_root", "_Junk resolves outside media root")
            dest = self._unique_destination(junk_dir, os.path.basename(src))
            self._move(src, dest)
            return "_Junk/" + os.path.basename(dest)

        if op == "edit":
            if in_quarantine:
                raise RequestError("already_quarantined", request.get("path"))
            os.makedirs(edit_dir, exist_ok=True)
            if not _is_within(os.path.realpath(edit_dir), root_real):
                raise RequestError("path_outside_root", "_Edit resolves outside media root")
            dest = os.path.join(edit_dir, os.path.basename(src))
            if os.path.lexists(dest):
                if os.path.islink(dest):
                    raise RequestError("dest_symlink_rejected", "_Edit destination is a symlink")
                if os.path.isdir(dest):
                    raise RequestError("dest_exists", "_Edit destination is a directory")
                LOG.info("Overwriting existing _Edit file: %s", os.path.basename(dest))
            self._move(src, dest)
            return "_Edit/" + os.path.basename(dest)

        # restore
        if not in_quarantine:
            raise RequestError("not_quarantined", "restore source is not in _Junk/_Edit")
        target_parts = _validate_rel(request.get("restore_target"))
        target = self._resolve(root_real, target_parts)
        if _is_within(target, junk_dir) or _is_within(target, edit_dir):
            raise RequestError("invalid_restore_target", "restore target inside quarantine")
        if os.path.lexists(target):
            raise RequestError("dest_exists", request.get("restore_target"))
        self._ensure_parent(target, root_real)
        self._check_extension(target)
        self._move(src, target)
        return request.get("restore_target")

    def _resolve(self, root_real, parts):
        candidate = os.path.abspath(os.path.join(root_real, *parts))
        if not _is_within(candidate, root_real):
            raise RequestError("path_outside_root", "/".join(parts))
        return candidate

    def _ensure_parent(self, target, root_real):
        parent = os.path.dirname(target)
        existing = parent
        while existing and not os.path.exists(existing):
            upper = os.path.dirname(existing)
            if upper == existing:
                break
            existing = upper
        if existing and not _is_within(os.path.realpath(existing), root_real):
            raise RequestError("path_outside_root", "destination parent escapes media root")
        try:
            os.makedirs(parent, exist_ok=True)
        except OSError as err:
            raise RequestError("move_failed", "cannot create parent directory: %s" % err)
        if not _is_within(os.path.realpath(parent), root_real):
            raise RequestError("path_outside_root", "destination parent escapes media root")

    def _check_extension(self, path):
        if not self.allowed_extensions:
            return
        ext = os.path.splitext(path)[1].lower()
        if ext not in self.allowed_extensions:
            raise RequestError("unsupported_extension", "extension not allowed: %r" % ext)

    def _unique_destination(self, directory, name):
        stem, ext = os.path.splitext(name)
        candidate = os.path.join(directory, name)
        counter = 1
        while os.path.lexists(candidate):
            candidate = os.path.join(directory, "%s_%d%s" % (stem, counter, ext))
            counter += 1
        return candidate

    def _move(self, src, dest):
        try:
            # os.replace overwrites atomically (used by 'edit'); callers ensure no
            # existing destination for junk/restore moves.
            os.replace(src, dest)
            return
        except OSError as err:
            if err.errno != errno.EXDEV:
                raise RequestError("move_failed", str(err))
        # Cross-volume fallback: copy + fsync + unlink
        try:
            shutil.copy2(src, dest)
            with open(dest, "rb") as fh:
                os.fsync(fh.fileno())
            os.unlink(src)
        except OSError as err:
            try:
                if os.path.lexists(dest):
                    os.unlink(dest)
            except OSError:
                pass
            raise RequestError("move_failed", str(err))

    # ─── results / heartbeat / retention ─────────────────────────────────────

    def _write_result(self, instance_dir, subdir, request_id, instance, op, status,
                      dest_path=None, error=None):
        payload = {
            "version": REQUEST_VERSION,
            "request_id": request_id,
            "instance": instance,
            "op": op,
            "status": status,
            "dest_path": dest_path,
            "error": error,
            "completed_at": utc_now(),
            "helper_version": HELPER_VERSION,
        }
        target = os.path.join(instance_dir, subdir, request_id + ".json")
        _atomic_write_json(target, payload)

    def _write_heartbeat(self, phase, stats):
        state_dir = os.path.join(self.spool_root, STATE_DIR)
        try:
            os.makedirs(state_dir, exist_ok=True)
            payload = {
                "version": 1,
                "helper_version": HELPER_VERSION,
                "pid": os.getpid(),
                "host": socket.gethostname(),
                "phase": phase,
                "started_at": self._started_at,
                "last_run_at": utc_now(),
                "stats": stats,
            }
            _atomic_write_json(os.path.join(state_dir, HEARTBEAT_FILE), payload)
        except OSError as err:
            LOG.warning("Could not write heartbeat: %s", err)

    def _prune(self):
        if self.retention_days <= 0:
            return 0
        cutoff = time.time() - self.retention_days * 86400
        pruned = 0
        for instance_dir in self._list_instance_dirs():
            for sub in (DONE, FAILED, CANCELLED):
                directory = os.path.join(instance_dir, sub)
                try:
                    names = os.listdir(directory)
                except OSError:
                    continue
                for name in names:
                    path = os.path.join(directory, name)
                    try:
                        if os.path.isfile(path) and os.path.getmtime(path) < cutoff:
                            os.remove(path)
                            pruned += 1
                    except OSError as err:
                        LOG.warning("Could not prune %s: %s", path, err)
        return pruned


class InstanceLock:
    """Single-instance lock so overlapping scheduled runs cannot race."""

    def __init__(self, spool_root):
        self.path = os.path.join(spool_root, STATE_DIR, LOCK_FILE)
        self._handle = None

    def acquire(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self._handle = open(self.path, "a+")
        try:
            fcntl.flock(self._handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self._handle.close()
            self._handle = None
            return False
        return True

    def release(self):
        if self._handle is not None:
            try:
                fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
            finally:
                self._handle.close()
                self._handle = None


def setup_logging(level, log_file=None):
    LOG.setLevel(level)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    stream = logging.StreamHandler()
    stream.setFormatter(fmt)
    LOG.addHandler(stream)
    if log_file:
        try:
            os.makedirs(os.path.dirname(os.path.abspath(log_file)), exist_ok=True)
            handler = logging.FileHandler(log_file, encoding="utf-8")
            handler.setFormatter(fmt)
            LOG.addHandler(handler)
        except OSError as err:
            LOG.warning("Could not open log file %s: %s", log_file, err)
    LOG.propagate = False


def main(argv=None):
    default_config = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "media_index_move_agent.json"
    )
    parser = argparse.ArgumentParser(description="Media Index NAS move agent")
    parser.add_argument("--config", default=default_config, help="path to config JSON")
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--once", action="store_true", help="process requests once and exit")
    mode_group.add_argument("--loop", action="store_true", help="keep running and poll")
    parser.add_argument("--sleep", type=float, default=None, help="poll interval seconds (loop mode)")
    parser.add_argument("--log-file", default=None, help="override log_file from config")
    parser.add_argument("--debug", action="store_true", help="enable debug logging")
    parser.add_argument("--version", action="store_true", help="print helper version")
    args = parser.parse_args(argv)

    if args.version:
        print(HELPER_VERSION)
        return 0

    level = logging.DEBUG if args.debug else logging.INFO
    try:
        config = load_config(args.config)
    except (OSError, ValueError) as err:
        logging.basicConfig(level=level)
        LOG.error("Invalid configuration %s: %s", args.config, err)
        return 2

    setup_logging(level, args.log_file or config.get("log_file"))

    agent = MoveAgent(config)
    lock = InstanceLock(agent.spool_root)
    if not lock.acquire():
        LOG.warning("Another media_index_move_agent run holds the lock; exiting")
        return 0

    loop_mode = args.loop or not args.once
    sleep_s = args.sleep if args.sleep is not None else config.get("poll_interval", 5)
    try:
        if not loop_mode:
            agent.run_once()
            return 0
        LOG.info("Media Index move agent %s started (loop, sleep=%ss)", HELPER_VERSION, sleep_s)
        while True:
            try:
                agent.run_once()
            except Exception as err:  # noqa: BLE001 - keep the loop alive
                LOG.exception("Error during pass: %s", err)
            time.sleep(max(1.0, float(sleep_s)))
    except KeyboardInterrupt:
        LOG.info("Interrupted; exiting")
        return 0
    finally:
        lock.release()


if __name__ == "__main__":
    sys.exit(main())
