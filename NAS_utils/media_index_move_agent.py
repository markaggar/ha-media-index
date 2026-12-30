#!/usr/bin/env python3
"""Media Index move agent (NAS-side helper).

Executes queued file operations requested by Home Assistant's Media Index
integration (move_mode = "spool"): moves to _Junk/_Edit, restores, and in-place
rating writes (favourites) when ExifTool is available. Home Assistant only needs
read access to the media shares and write access to one shared spool share; this
helper runs under a NAS account with write access to the media and performs the
actual operations.

Spool layout (one root per NAS, one subfolder per Media Index instance):

    <spool_root>/_state/heartbeat.json
    <spool_root>/<instance>/inbox/<request_id>.json
    <spool_root>/<instance>/processing/<request_id>.json
    <spool_root>/<instance>/done/<request_id>.json
    <spool_root>/<instance>/failed/<request_id>.json
    <spool_root>/<instance>/cancelled/<request_id>.cancel
    <state_dir>/<instance>/<request_id>.journal     # private helper state
    <state_dir>/agent.lock                          # single-instance lock

All spool I/O is anchored to no-follow directory descriptors, the request is only
removed after its result is durably published, and the journal written before a
move lets an interrupted run replay the real outcome. Journals and the instance
lock live in ``state_dir`` (outside the Home Assistant-writable spool share).
Moves other than ``edit`` publish the destination without ever replacing an
existing file (hard link / exclusive create), so a file that appears between
planning and publishing is never destroyed.

Rating writes ("rate" op) are done with ExifTool (``exiftool`` config entry, or
on PATH) and advertised in the heartbeat's ``ops`` list; without ExifTool those
requests fail with ``rating_tool_unavailable``.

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
import subprocess
import sys
import time
from datetime import datetime, timezone

HELPER_VERSION = "1.0.0"
REQUEST_VERSION = 2

MOVE_OPS = ("junk", "edit", "restore")
RATE_OP = "rate"
DEFAULT_RATING_EXTENSIONS = [".jpg", ".jpeg"]
DEFAULT_EXIFTOOL_TIMEOUT = 300.0

INBOX = "inbox"
PROCESSING = "processing"
DONE = "done"
FAILED = "failed"
CANCELLED = "cancelled"
STATE_DIR = "_state"
HEARTBEAT_FILE = "heartbeat.json"
LOCK_FILE = "agent.lock"

HEX_ID_RE = re.compile(r"^[0-9a-f]{32}$")
INSTANCE_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")
RESULT_NAME_RE = re.compile(r"^[0-9a-f]{32}\.(?:json|cancel)$")
JOURNAL_SUFFIX = ".journal"
ORIGINS_FILE = "origins.json"
DEFAULT_STATE_DIR_NAME = "media_index_move_agent_state"

_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_O_BINARY = getattr(os, "O_BINARY", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_ENOTSUP = getattr(errno, "ENOTSUP", errno.EOPNOTSUPP)

# All helper I/O below the spool root is anchored to directory descriptors
# opened with O_DIRECTORY | O_NOFOLLOW, so a spool writer (Home Assistant) cannot
# redirect helper reads, writes or deletes outside the spool by planting
# symlinks or swapping directories. Platforms without dir_fd support (Windows
# test hosts) fall back to path operations with explicit symlink checks.
_DIR_FD_OK = (
    hasattr(os, "O_DIRECTORY")
    and hasattr(os, "O_NOFOLLOW")
    and all(
        fn in os.supports_dir_fd
        for fn in (os.open, os.stat, os.unlink, os.rename, os.mkdir)
    )
    and os.stat in os.supports_follow_symlinks
)

DEFAULT_MEDIA_EXTENSIONS = [
    ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".tiff", ".tif", ".heic", ".heif",
    ".mp4", ".mov", ".avi", ".mkv", ".webm", ".m4v", ".mpg", ".mpeg",
]

LOG = logging.getLogger("media_index_move_agent")


def utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class SpoolUnavailable(OSError):
    """The spool share is not reachable (missing mount, permissions, ...)."""


class RequestError(Exception):
    """A request was rejected; error_code is reported back to Home Assistant."""

    def __init__(self, code, message=None, retry=False):
        self.code = code
        self.message = message or code
        # retry=True means the filesystem state is half-done (destination already
        # published): keep the request and journal so the next pass recovers it
        # instead of reporting the request failed.
        self.retry = retry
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

    raw_instances = raw.get("instances")
    if not isinstance(raw_instances, dict) or not raw_instances:
        if "media_roots" in raw:
            raise ValueError(
                "'media_roots' has been replaced by a per-instance 'instances' map; see "
                "MEDIA_INDEX_MOVE_AGENT.md"
            )
        raise ValueError(
            "config requires a non-empty 'instances' object mapping each spool instance name "
            "(the spool subfolder / sensor 'spool_instance') to "
            '{"media_root": ..., "nas_path": ...}'
        )
    instances = {}
    for name, entry in raw_instances.items():
        # A leading @ . or _ makes the spool folder undiscoverable (see
        # _list_instances), so such a name would never be scanned.
        if (
            not isinstance(name, str)
            or not INSTANCE_NAME_RE.match(name)
            or name.startswith(("@", ".", "_"))
        ):
            raise ValueError("invalid spool instance name in 'instances': %r" % (name,))
        if not isinstance(entry, dict):
            raise ValueError(
                "instances[%r] must be an object with 'media_root' and 'nas_path'" % (name,)
            )
        unknown = sorted(str(key) for key in set(entry) - {"media_root", "nas_path"})
        if unknown:
            raise ValueError(
                "instances[%r] has unknown keys: %s" % (name, ", ".join(unknown))
            )
        media_root = entry.get("media_root")
        nas_path = entry.get("nas_path")
        if (
            not isinstance(media_root, str)
            or not media_root.strip()
            or not isinstance(nas_path, str)
            or not nas_path.strip()
        ):
            raise ValueError(
                "instances[%r] must have non-empty 'media_root' and 'nas_path' strings" % (name,)
            )
        instances[name] = {"media_root": media_root, "nas_path": nas_path}

    allowed = raw.get("allowed_extensions", DEFAULT_MEDIA_EXTENSIONS)
    if allowed is None:
        allowed = DEFAULT_MEDIA_EXTENSIONS
    if not isinstance(allowed, list) or not all(isinstance(e, str) for e in allowed):
        raise ValueError("allowed_extensions must be a list of strings")
    allowed = [e.lower() if e.startswith(".") else "." + e.lower() for e in allowed]

    exiftool = raw.get("exiftool")
    if exiftool is not None and (not isinstance(exiftool, str) or not exiftool.strip()):
        raise ValueError("exiftool must be a non-empty string path")

    rating_extensions = raw.get("rating_extensions", DEFAULT_RATING_EXTENSIONS)
    if rating_extensions is None:
        rating_extensions = DEFAULT_RATING_EXTENSIONS
    if not isinstance(rating_extensions, list) or not all(
        isinstance(e, str) for e in rating_extensions
    ):
        raise ValueError("rating_extensions must be a list of strings")
    rating_extensions = [
        e.lower() if e.startswith(".") else "." + e.lower() for e in rating_extensions
    ]

    exiftool_timeout = raw.get("exiftool_timeout", DEFAULT_EXIFTOOL_TIMEOUT)
    if not isinstance(exiftool_timeout, (int, float)) or exiftool_timeout <= 0:
        raise ValueError("exiftool_timeout must be a positive number")

    retention_days = raw.get("retention_days", 30)
    if not isinstance(retention_days, (int, float)) or retention_days < 0:
        raise ValueError("retention_days must be a non-negative number")

    log_file = raw.get("log_file")
    if log_file is not None and not isinstance(log_file, str):
        raise ValueError("log_file must be a string")

    state_dir = raw.get("state_dir")
    if state_dir is not None and (not isinstance(state_dir, str) or not state_dir.strip()):
        raise ValueError("state_dir must be a non-empty string")
    if not state_dir:
        # Private helper state (recovery journals) must live outside the spool
        # share, which Home Assistant can write to.
        state_dir = os.path.join(
            os.path.dirname(os.path.abspath(path)), DEFAULT_STATE_DIR_NAME
        )
    if _is_within(os.path.realpath(state_dir), os.path.realpath(spool_root)):
        raise ValueError(
            "state_dir must be outside spool_root: the spool share is writable by "
            "Home Assistant and cannot hold private helper state"
        )

    return {
        "spool_root": spool_root,
        "instances": instances,
        "allowed_extensions": allowed,
        "retention_days": float(retention_days),
        "log_file": log_file or None,
        "poll_interval": float(raw.get("poll_interval", 5)),
        "state_dir": state_dir,
        "exiftool": exiftool or None,
        "rating_extensions": rating_extensions,
        "exiftool_timeout": float(exiftool_timeout),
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


def _dir_available(path):
    """True when path is a directory that is not an empty mountpoint.

    An unmounted volume can leave its mountpoint directory present but empty.
    Treating that as an available media root would let recovery conclude that a
    recorded move never happened (and discard its journal).
    """
    try:
        with os.scandir(path) as entries:
            return any(True for _ in entries)
    except OSError:
        return False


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


def _fchmod(fd, mode):
    """Set an explicit mode on an fd (creation modes are filtered by umask)."""
    try:
        os.fchmod(fd, mode)
    except (AttributeError, OSError, NotImplementedError):
        pass


def _chmod_path(path, mode):
    try:
        os.chmod(path, mode)
    except (AttributeError, OSError, NotImplementedError):
        pass


class SafeDir:
    """Directory handle confined to the spool tree (no symlink traversal)."""

    def __init__(self, path=None, fd=None):
        self._path = path
        self._fd = fd

    @classmethod
    def open(cls, path):
        """Open the configured spool root (the root itself may be a symlink)."""
        if _DIR_FD_OK:
            fd = os.open(path, os.O_RDONLY | _O_DIRECTORY | _O_CLOEXEC)
            return cls(path=path, fd=fd)
        if not os.path.isdir(path):
            raise NotADirectoryError(errno.ENOTDIR, "not a directory", path)
        return cls(path=path)

    def open_child(self, name, create=False, mode=0o775):
        """Open a direct subdirectory without following a symlink.

        Directories the helper creates get an explicit ``mode`` (not the umask
        filtered one) so a separate Home Assistant account sharing the spool
        share keeps access; private journal folders pass 0o700.
        """
        if self._fd is not None:
            flags = os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC
            created = False
            try:
                fd = os.open(name, flags, dir_fd=self._fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(name, mode, dir_fd=self._fd)
                    created = True
                except FileExistsError:
                    pass
                fd = os.open(name, flags, dir_fd=self._fd)
            if created:
                _fchmod(fd, mode)
            child_path = os.path.join(self._path, name) if self._path else None
            return SafeDir(path=child_path, fd=fd)
        path = os.path.join(self._path, name)
        if os.path.islink(path):
            raise OSError(errno.ELOOP, "refusing to follow symlinked spool directory", path)
        if not os.path.exists(path):
            if not create:
                raise FileNotFoundError(errno.ENOENT, "no such directory", path)
            os.mkdir(path)
            _chmod_path(path, mode)
        if not os.path.isdir(path):
            raise NotADirectoryError(errno.ENOTDIR, "not a directory", path)
        return SafeDir(path=path)

    def close(self):
        if self._fd is not None:
            fd, self._fd = self._fd, None
            os.close(fd)

    def fsync(self):
        """Flush directory entry changes to disk (POSIX only; best effort)."""
        if self._fd is not None:
            try:
                os.fsync(self._fd)
            except OSError:
                pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def listdir(self):
        if self._fd is not None:
            return os.listdir(self._fd)
        return os.listdir(self._path)

    def lstat(self, name):
        if self._fd is not None:
            return os.stat(name, dir_fd=self._fd, follow_symlinks=False)
        return os.lstat(os.path.join(self._path, name))

    def unlink(self, name):
        if self._fd is not None:
            os.unlink(name, dir_fd=self._fd)
            self.fsync()
            return
        os.unlink(os.path.join(self._path, name))

    def rename(self, name, dest_dir, dest_name=None):
        dest_name = dest_name or name
        if self._fd is not None and dest_dir._fd is not None:
            os.rename(name, dest_name, src_dir_fd=self._fd, dst_dir_fd=dest_dir._fd)
            self.fsync()
            dest_dir.fsync()
            return
        os.rename(os.path.join(self._path, name), os.path.join(dest_dir._path, dest_name))

    def open_regular(self, name):
        """Open a regular file for reading without following symlinks."""
        # O_NONBLOCK so a FIFO planted at the name cannot stall the helper before
        # fstat() rejects it as non-regular.
        flags = os.O_RDONLY | _O_NOFOLLOW | _O_CLOEXEC | _O_NONBLOCK
        if self._fd is not None:
            fd = os.open(name, flags, dir_fd=self._fd)
        else:
            path = os.path.join(self._path, name)
            if os.path.islink(path):
                raise OSError(errno.ELOOP, "refusing to follow symlink", path)
            fd = os.open(path, flags | _O_BINARY)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError(errno.EINVAL, "not a regular file", name)
        except BaseException:
            os.close(fd)
            raise
        return os.fdopen(fd, "rb")

    def open_lock_file(self, name):
        """Open (creating if needed) a regular lock file without following symlinks."""
        flags = os.O_RDWR | os.O_CREAT | _O_NOFOLLOW | _O_CLOEXEC | _O_NONBLOCK | _O_BINARY
        if self._fd is not None:
            fd = os.open(name, flags, 0o600, dir_fd=self._fd)
        else:
            path = os.path.join(self._path, name)
            if os.path.islink(path):
                raise OSError(errno.ELOOP, "refusing to follow symlink", path)
            fd = os.open(path, flags, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError(errno.EINVAL, "not a regular file", name)
        except BaseException:
            os.close(fd)
            raise
        return os.fdopen(fd, "r+b")

    def write_json(self, name, payload, mode=0o644):
        """Atomically and durably publish JSON.

        The temp file is created exclusively (never follows or reuses a planted
        symlink); its mode is set to ``mode`` so separate HA/helper accounts can
        read spool results while private state stays restricted. The file and
        then the directory are fsynced so a successful return means the record
        survives a power loss.
        """
        data = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC | _O_BINARY
        if self._fd is not None:
            tmp = None
            for _ in range(32):
                candidate = ".%s.%s.tmp" % (name, os.urandom(8).hex())
                try:
                    fd = os.open(candidate, flags, mode, dir_fd=self._fd)
                except FileExistsError:
                    continue
                tmp = candidate
                break
            if tmp is None:
                raise OSError(errno.EEXIST, "could not create temporary file", name)
            try:
                _fchmod(fd, mode)
                with os.fdopen(fd, "wb") as fh:
                    fh.write(data)
                    fh.flush()
                    os.fsync(fh.fileno())
                # rename(2) overwrites an existing destination atomically on POSIX
                os.rename(tmp, name, src_dir_fd=self._fd, dst_dir_fd=self._fd)
                self.fsync()
            except BaseException:
                try:
                    os.unlink(tmp, dir_fd=self._fd)
                except OSError:
                    pass
                raise
            return
        tmp = None
        for _ in range(32):
            candidate = os.path.join(self._path, ".%s.%s.tmp" % (name, os.urandom(8).hex()))
            try:
                fd = os.open(candidate, flags, mode)
            except FileExistsError:
                continue
            tmp = candidate
            break
        if tmp is None:
            raise OSError(errno.EEXIST, "could not create temporary file", name)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, os.path.join(self._path, name))
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


def _fsync_dir(path):
    """Flush a media directory entry change to disk (POSIX only; best effort)."""
    if not _DIR_FD_OK:
        return
    try:
        fd = os.open(path, os.O_RDONLY | _O_DIRECTORY | _O_CLOEXEC)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _create_temp_file(directory, base):
    """Create an exclusive temp file next to a copy destination; returns (path, fd)."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC | _O_BINARY
    for _ in range(32):
        name = ".%s.%s.mipart" % (base, os.urandom(6).hex())
        path = os.path.join(directory, name)
        try:
            return path, os.open(path, flags, 0o600)
        except FileExistsError:
            continue
    raise OSError(errno.EEXIST, "could not create temporary file in %s" % directory)


class MoveAgent:
    """Processes spool requests for all Media Index instances under one spool root."""

    def __init__(self, config):
        self.spool_root = os.path.abspath(config["spool_root"])
        self.instances = {
            name: {
                "media_root": entry["media_root"],
                "nas_path": os.path.abspath(entry["nas_path"]),
            }
            for name, entry in config["instances"].items()
        }
        self.allowed_extensions = set(config.get("allowed_extensions", DEFAULT_MEDIA_EXTENSIONS))
        self.retention_days = float(config.get("retention_days", 30))
        self.state_dir = os.path.abspath(
            config.get("state_dir")
            or os.path.join(
                os.path.dirname(os.path.abspath(__file__)), DEFAULT_STATE_DIR_NAME
            )
        )
        if _is_within(os.path.realpath(self.state_dir), os.path.realpath(self.spool_root)):
            raise ValueError(
                "state_dir must be outside spool_root: the spool share is writable by "
                "Home Assistant and cannot hold private helper state"
            )
        self.exiftool = config.get("exiftool") or None
        self.rating_extensions = set(
            config.get("rating_extensions", DEFAULT_RATING_EXTENSIONS)
        )
        self.exiftool_timeout = float(
            config.get("exiftool_timeout", DEFAULT_EXIFTOOL_TIMEOUT)
        )
        self.exiftool_version = None
        self._started_at = utc_now()
        # Request ids already reported as deferred (warning once, then debug)
        self._deferred_warned = set()

    # ─── capabilities ────────────────────────────────────────────────────────

    def _exiftool_path(self):
        path = self.exiftool or shutil.which("exiftool")
        if not path:
            raise RequestError(
                "rating_tool_unavailable", "exiftool not configured and not on PATH"
            )
        if not os.path.isfile(path) or not os.access(path, os.X_OK):
            raise RequestError(
                "rating_tool_unavailable", "exiftool is not an executable file: %s" % path
            )
        return path

    def _run_exiftool(self, args, timeout=None):
        """Run ExifTool and return (returncode, stdout, stderr)."""
        limit = self.exiftool_timeout if timeout is None else timeout
        try:
            proc = subprocess.run(
                [self._exiftool_path()] + list(args),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=limit,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise RequestError("rating_tool_timeout", "exiftool timed out after %ss" % limit)
        except OSError as err:
            raise RequestError("rating_tool_unavailable", str(err))
        return (
            proc.returncode,
            proc.stdout.decode("utf-8", "replace"),
            proc.stderr.decode("utf-8", "replace"),
        )

    def _detect_exiftool_version(self):
        try:
            rc, out, err = self._run_exiftool(["-ver"], timeout=30)
        except RequestError as err:
            LOG.info("Rating writes disabled: %s", err.message)
            return None
        if rc != 0:
            LOG.warning("exiftool -ver failed (exit %s): %s", rc, (err or out).strip()[:200])
            return None
        lines = out.strip().splitlines()
        return lines[0].strip() if lines and lines[0].strip() else None

    def _refresh_capabilities(self):
        """Re-detect ExifTool once per pass so a later install is picked up."""
        self.exiftool_version = self._detect_exiftool_version()

    def supported_ops(self):
        ops = list(MOVE_OPS)
        if self.exiftool_version:
            ops.append(RATE_OP)
        return ops

    # ─── pass orchestration ──────────────────────────────────────────────────

    def run_once(self):
        stats = {
            "processed": 0,
            "completed": 0,
            "failed": 0,
            "cancelled": 0,
            "pruned": 0,
        }
        self._refresh_capabilities()
        try:
            root = SafeDir.open(self.spool_root)
        except OSError as err:
            LOG.error("Cannot open spool root %s: %s", self.spool_root, err)
            raise SpoolUnavailable(err)
        with root:
            self._write_heartbeat(root, "running", stats)
            try:
                for name in self._list_instances(root):
                    self._process_instance(root, name, stats)
                stats["pruned"] = self._prune(root)
            finally:
                self._write_heartbeat(root, "idle", stats)
        LOG.info(
            "Pass finished: processed=%d completed=%d failed=%d cancelled=%d pruned=%d",
            stats["processed"], stats["completed"], stats["failed"],
            stats["cancelled"], stats["pruned"],
        )
        return stats

    def _list_instances(self, root):
        try:
            names = sorted(root.listdir())
        except OSError:
            return []
        instances = []
        for name in names:
            if name.startswith(("@", ".", "_")) or not INSTANCE_NAME_RE.match(name):
                continue
            try:
                if not stat.S_ISDIR(root.lstat(name).st_mode):
                    continue
                with root.open_child(name) as instance_dir:
                    for sub in (INBOX, PROCESSING):
                        try:
                            with instance_dir.open_child(sub):
                                instances.append(name)
                                break
                        except OSError:
                            continue
            except OSError as err:
                LOG.debug("Skipping spool entry %s: %s", name, err)
        return instances

    def _process_instance(self, root, name, stats):
        try:
            instance_dir = root.open_child(name)
        except OSError as err:
            LOG.warning("Skipping instance %s: %s", name, err)
            return
        try:
            self._process_instance_dirs(name, instance_dir, stats)
        finally:
            instance_dir.close()

    def _process_instance_dirs(self, instance, instance_dir, stats):
        dirs = {}
        journal_dir = None
        try:
            for sub in (INBOX, PROCESSING, DONE, FAILED):
                dirs[sub] = instance_dir.open_child(sub, create=sub in (PROCESSING, DONE, FAILED))
            try:
                dirs[CANCELLED] = instance_dir.open_child(CANCELLED)
            except FileNotFoundError:
                dirs[CANCELLED] = None
        except OSError as err:
            LOG.error("Cannot open spool folders for %s: %s", instance, err)
            self._close_dirs(dirs)
            return
        try:
            try:
                journal_dir = self._open_journal_dir(instance)
            except OSError as err:
                LOG.error(
                    "Cannot open journal directory %s for %s: %s", self.state_dir, instance, err
                )
                return
            # Recover any request left in processing by an interrupted run, then inbox.
            queue = []
            for subdir in (PROCESSING, INBOX):
                src_dir = dirs[subdir]
                try:
                    entries = sorted(src_dir.listdir())
                except OSError:
                    continue
                for entry in entries:
                    if entry.startswith(".") or not entry.endswith(".json"):
                        continue
                    request_id = entry[:-5]
                    if not HEX_ID_RE.match(request_id):
                        LOG.debug("Ignoring %s/%s: not a request id", instance, entry)
                        continue
                    queue.append((subdir, entry, request_id))
            # Inbox rating writes run before inbox moves: a rating queued just before
            # a junk/edit of the same file must land in the file before it moves.
            processing_queue = [item for item in queue if item[0] == PROCESSING]
            inbox_queue = [item for item in queue if item[0] == INBOX]
            rate_queue = [
                item
                for item in inbox_queue
                if self._peek_op(dirs[INBOX], item[1]) == RATE_OP
            ]
            rate_entries = {item[1] for item in rate_queue}
            queued = processing_queue + rate_queue + [
                item for item in inbox_queue if item[1] not in rate_entries
            ]
            for subdir, entry, request_id in queued:
                src_dir = dirs[subdir]
                if subdir == INBOX:
                    try:
                        src_dir.rename(entry, dirs[PROCESSING])
                    except OSError as err:
                        LOG.debug("Could not claim %s/%s: %s", subdir, entry, err)
                        continue
                stats["processed"] += 1
                try:
                    published = self._handle_request(
                        instance, dirs, journal_dir, request_id, stats
                    )
                except Exception as err:  # noqa: BLE001 - never let one request kill the pass
                    LOG.exception(
                        "Unexpected error processing %s/%s: %s", instance, entry, err
                    )
                    if self._has_journal(journal_dir, request_id):
                        # The move may already have happened; keep the request and
                        # journal so the next pass can recover the real outcome.
                        published = False
                    else:
                        published = self._publish(
                            dirs, request_id, FAILED, instance, None, "failed",
                            error="helper_error",
                        )
                if published:
                    self._discard_request(dirs[PROCESSING], journal_dir, request_id)
            self._prune_orphan_journals(dirs[PROCESSING], journal_dir)
        finally:
            if journal_dir is not None:
                journal_dir.close()
            self._close_dirs(dirs)

    def _open_journal_dir(self, instance):
        """Open (creating if needed) this instance's private journal directory.

        Journals live under ``state_dir``, which is outside the HA-writable spool
        share, so Home Assistant cannot forge recovery state.
        """
        if not os.path.isdir(self.state_dir):
            os.makedirs(self.state_dir, mode=0o700, exist_ok=True)
            _chmod_path(self.state_dir, 0o700)
        with SafeDir.open(self.state_dir) as state_root:
            return state_root.open_child(instance, create=True, mode=0o700)

    def _prune_orphan_journals(self, processing_dir, journal_dir):
        """Remove journals whose request is gone (outcome was already published)."""
        try:
            entries = processing_dir.listdir()
        except OSError:
            return
        stems = {e[:-5] for e in entries if e.endswith(".json") and HEX_ID_RE.match(e[:-5])}
        try:
            journals = journal_dir.listdir()
        except OSError:
            return
        for entry in journals:
            if not entry.endswith(JOURNAL_SUFFIX):
                continue
            stem = entry[: -len(JOURNAL_SUFFIX)]
            if not HEX_ID_RE.match(stem) or stem in stems:
                continue
            try:
                journal_dir.unlink(entry)
            except OSError as err:
                LOG.debug("Could not remove orphan journal %s: %s", entry, err)

    @staticmethod
    def _close_dirs(dirs):
        for directory in dirs.values():
            if directory is not None:
                directory.close()

    @staticmethod
    def _has_journal(journal_dir, request_id):
        try:
            return stat.S_ISREG(journal_dir.lstat(request_id + JOURNAL_SUFFIX).st_mode)
        except OSError:
            return False

    @staticmethod
    def _discard_request(processing_dir, journal_dir, request_id):
        # Remove the request first and keep the journal if that fails: a crash
        # between the two unlinks leaves only an orphaned journal (cleaned up
        # later), never a request whose outcome journal has been lost.
        try:
            processing_dir.unlink(request_id + ".json")
        except FileNotFoundError:
            pass
        except OSError as err:
            LOG.debug("Could not remove request %s.json: %s", request_id, err)
            return
        try:
            journal_dir.unlink(request_id + JOURNAL_SUFFIX)
        except FileNotFoundError:
            pass
        except OSError as err:
            LOG.debug("Could not remove journal %s%s: %s", request_id, JOURNAL_SUFFIX, err)

    # ─── request handling ────────────────────────────────────────────────────

    def _read_request(self, processing_dir, request_id):
        try:
            handle = processing_dir.open_regular(request_id + ".json")
        except OSError as err:
            raise RequestError("invalid_request", "cannot read request: %s" % err)
        with handle:
            raw = handle.read()
        try:
            request = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as err:
            raise RequestError("invalid_json", str(err))
        if not isinstance(request, dict):
            raise RequestError("invalid_request", "request must be a JSON object")
        return request

    def _peek_op(self, directory, entry):
        """Read a request's op without claiming it (None when unreadable)."""
        try:
            with directory.open_regular(entry) as handle:
                data = json.loads(handle.read().decode("utf-8"))
        except (OSError, ValueError):
            return None
        return data.get("op") if isinstance(data, dict) else None

    def _read_journal(self, journal_dir, request_id):
        try:
            with journal_dir.open_regular(request_id + JOURNAL_SUFFIX) as handle:
                data = json.loads(handle.read().decode("utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def _cancel_requested(self, dirs, request_id):
        cancelled = dirs.get(CANCELLED)
        if cancelled is None:
            return False
        try:
            return stat.S_ISREG(cancelled.lstat(request_id + ".cancel").st_mode)
        except OSError:
            return False

    def _resolve_instance_root(self, instance, request):
        """Resolve (media_root, NAS root) for a request from its instance mapping.

        Each spool instance folder is bound to one media root in the helper
        config, so two Home Assistant installs that use the same HA-side path
        (or a request in the wrong instance folder) can never be resolved to
        the wrong NAS tree.
        """
        entry = self.instances.get(instance)
        if entry is None:
            raise RequestError(
                "unknown_instance",
                "spool instance %r is not in the helper's 'instances' config; map it to "
                "the instance's media_root and NAS path" % (instance,),
            )
        media_root = request.get("media_root")
        if media_root != entry["media_root"]:
            raise RequestError(
                "media_root_mismatch",
                "instance %s is mapped to media_root %r but the request has %r"
                % (instance, entry["media_root"], media_root),
            )
        return entry["media_root"], entry["nas_path"]

    def _defer(self, request_id, message, *args):
        """Report a deferred request once at warning level; later passes debug.

        A media root outage can last hours, and loop mode polls every few
        seconds: warning on every pass would bury real errors in the log.
        """
        if request_id in self._deferred_warned:
            LOG.debug(message, *args)
        else:
            self._deferred_warned.add(request_id)
            LOG.warning(message, *args)

    def _handle_request(self, instance, dirs, journal_dir, request_id, stats):
        """Process a claimed request. Returns True once a durable result is published."""
        processing = dirs[PROCESSING]
        op = None
        try:
            request = self._read_request(processing, request_id)
            if request.get("request_id") != request_id:
                raise RequestError("invalid_request_id", "request_id does not match filename")
            version = request.get("version")
            if version != REQUEST_VERSION:
                raise RequestError("unsupported_version", "unsupported version: %r" % (version,))
            req_instance = request.get("instance")
            if req_instance is not None and req_instance != instance:
                raise RequestError("instance_mismatch", "instance field does not match spool folder")
            op = request.get("op")
            if op not in MOVE_OPS and op != RATE_OP:
                raise RequestError("unsupported_op", "unsupported op: %r" % (op,))

            media_root, nas_root = self._resolve_instance_root(instance, request)
            if not _dir_available(nas_root):
                if self._has_journal(journal_dir, request_id):
                    # A journal may record a move that already happened: keep the
                    # request so the next pass can replay it once the volume is back.
                    self._defer(
                        request_id,
                        "Media root %s unavailable; deferring %s for journal recovery",
                        nas_root, request_id,
                    )
                    return False
                raise RequestError("media_root_unavailable", nas_root)

            if op == RATE_OP:
                return self._handle_rate_request(
                    instance, dirs, request_id, request, nas_root, stats
                )

            if op == "restore":
                self._authorize_restore(journal_dir, request)

            # The journal written before a move lets an interrupted run replay the
            # real outcome instead of losing it.
            journal_data = self._read_journal(journal_dir, request_id)
            recovery = self._recover_from_journal(journal_data, request, nas_root)
            if recovery is not None:
                status, detail = recovery
                if status == "completed":
                    if op in ("junk", "edit"):
                        self._record_origin(journal_dir, request.get("path"), detail)
                    else:
                        self._forget_origin(
                            journal_dir,
                            (journal_data or {}).get("path") or request.get("path"),
                        )
                    published = self._publish(
                        dirs, request_id, DONE, instance, op, "completed", dest_path=detail
                    )
                    if published:
                        stats["completed"] += 1
                        LOG.info(
                            "Completed %s (%s) from journal: %s -> %s",
                            request_id, op, request.get("path"), detail,
                        )
                    return published
                published = self._publish(
                    dirs, request_id, FAILED, instance, op, "failed", error=detail
                )
                if published:
                    stats["failed"] += 1
                return published

            # Cancel marker (HA asks to abort before processing)
            if self._cancel_requested(dirs, request_id):
                published = self._publish(
                    dirs, request_id, DONE, instance, op, "cancelled", error=None
                )
                if published:
                    stats["cancelled"] += 1
                    LOG.info("Cancelled %s (%s) for %s", request_id, op, media_root)
                return published

            src, dest, dest_rel = self._plan(op, nas_root, media_root, request)
            root_real = os.path.realpath(nas_root)
            journal = {
                "version": 1,
                "request_id": request_id,
                "state": "executing",
                "op": op,
                "media_root": media_root,
                "path": request.get("path"),
                "dest": dest_rel,
                "updated_at": utc_now(),
            }
            # Journal is durable (file + directory fsynced) before the move starts.
            journal_dir.write_json(request_id + JOURNAL_SUFFIX, journal, mode=0o600)

            def _journal_dest(chosen):
                # A collision can step the destination to a new suffix; record it
                # before publishing so recovery can never credit an unrelated file
                # at the old destination.
                rel = os.path.relpath(chosen, root_real).replace(os.sep, "/")
                if rel != journal["dest"]:
                    journal["dest"] = rel
                    journal["updated_at"] = utc_now()
                    journal_dir.write_json(request_id + JOURNAL_SUFFIX, journal, mode=0o600)

            self._perform(op, src, dest, journal_dest=_journal_dest)
            dest_rel = journal["dest"]
            if op in ("junk", "edit"):
                self._record_origin(journal_dir, request.get("path"), dest_rel)
            else:
                self._forget_origin(journal_dir, request.get("path"))
            journal["state"] = "moved"
            journal["updated_at"] = utc_now()
            journal_dir.write_json(request_id + JOURNAL_SUFFIX, journal, mode=0o600)
            published = self._publish(
                dirs, request_id, DONE, instance, op, "completed", dest_path=dest_rel
            )
            if published:
                stats["completed"] += 1
                LOG.info(
                    "Completed %s (%s): %s -> %s", request_id, op, request.get("path"), dest_rel
                )
            return published

        except RequestError as err:
            if err.retry and self._has_journal(journal_dir, request_id):
                # Destination is published but the move is not finished; keep the
                # request and journal so the next pass completes it.
                self._defer(
                    request_id,
                    "Deferring request %s (%s) for recovery: %s %s",
                    request_id, op or "?", err.code, err.message,
                )
                return False
            LOG.warning(
                "Rejected request %s (%s): %s %s", request_id, op or "?", err.code, err.message,
            )
            published = self._publish(
                dirs, request_id, FAILED, instance, op, "failed", error=err.code
            )
            if published:
                stats["failed"] += 1
            return published

    def _handle_rate_request(self, instance, dirs, request_id, request, nas_root, stats):
        """Apply an in-place EXIF/XMP rating and publish the outcome.

        Rate requests never move files and are idempotent, so no journal is
        written: an interrupted run simply repeats the same write.
        """
        media_root = request.get("media_root")
        if self._cancel_requested(dirs, request_id):
            published = self._publish(
                dirs, request_id, DONE, instance, RATE_OP, "cancelled", error=None
            )
            if published:
                stats["cancelled"] += 1
                LOG.info("Cancelled %s (rate) for %s", request_id, media_root)
            return published
        src, rating = self._plan_rate(nas_root, media_root, request)
        self._perform_rate(src, rating)
        published = self._publish(dirs, request_id, DONE, instance, RATE_OP, "completed")
        if published:
            stats["completed"] += 1
            LOG.info("Completed %s (rate): %s rating=%d", request_id, request.get("path"), rating)
        return published

    def _plan_rate(self, nas_root, media_root, request):
        """Validate a rate request and resolve (src, rating) without writing."""
        root_real = os.path.realpath(nas_root)
        if not _dir_available(root_real):
            raise RequestError("media_root_unavailable", media_root)
        rating = request.get("rating")
        if isinstance(rating, bool) or not isinstance(rating, int) or rating < 0 or rating > 5:
            raise RequestError("invalid_rating", "rating must be an integer 0-5")
        parts = _validate_rel(request.get("path"))
        src = self._resolve(root_real, parts)
        if not os.path.lexists(src):
            raise RequestError("not_found", request.get("path"))
        if os.path.islink(src):
            raise RequestError("symlink_rejected", request.get("path"))
        if not stat.S_ISREG(os.lstat(src).st_mode):
            raise RequestError("not_regular_file", request.get("path"))
        ext = os.path.splitext(src)[1].lower()
        if ext not in self.rating_extensions:
            raise RequestError("unsupported_rating_type", "rating not supported for %r" % ext)
        src_real = os.path.realpath(src)
        if not _is_within(src_real, root_real):
            raise RequestError("path_outside_root", "source resolves outside media root")
        if self._in_quarantine(root_real, src_real):
            raise RequestError("already_quarantined", request.get("path"))
        return src, rating

    @staticmethod
    def _in_quarantine(root_real, real_path):
        for name in ("_Junk", "_Edit"):
            if _is_within(real_path, os.path.realpath(os.path.join(root_real, name))):
                return True
        return False

    # ─── origin ledger (private state, authorises restores) ──────────────────

    def _load_origins(self, journal_dir):
        """Map quarantined relative path -> original relative path.

        An absent ledger (files quarantined before it existed) is an empty map.
        An unreadable, malformed or non-file ledger raises: a restore must not
        silently fall back to the unpinned legacy path when the ledger cannot be
        trusted.
        """
        try:
            with journal_dir.open_regular(ORIGINS_FILE) as handle:
                raw = handle.read()
        except FileNotFoundError:
            return {}
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("origin ledger is not a JSON object")
        return data

    def _save_origins(self, journal_dir, origins):
        journal_dir.write_json(ORIGINS_FILE, origins, mode=0o600)

    def _record_origin(self, journal_dir, src_rel, dest_rel):
        if not isinstance(src_rel, str) or not isinstance(dest_rel, str):
            return
        try:
            origins = self._load_origins(journal_dir)
        except (OSError, ValueError) as err:
            # Never overwrite a ledger that could not be read: it still pins the
            # origins of other quarantined files (and restores fail closed).
            LOG.warning("Could not read origin ledger to record %s: %s", dest_rel, err)
            return
        if origins.get(dest_rel) == src_rel:
            return
        origins[dest_rel] = src_rel
        try:
            self._save_origins(journal_dir, origins)
        except OSError as err:
            LOG.warning("Could not record origin of %s: %s", dest_rel, err)

    def _forget_origin(self, journal_dir, quarantined_rel):
        if not isinstance(quarantined_rel, str):
            return
        try:
            origins = self._load_origins(journal_dir)
        except (OSError, ValueError) as err:
            LOG.warning("Could not read origin ledger to clear %s: %s", quarantined_rel, err)
            return
        if origins.pop(quarantined_rel, None) is None:
            return
        try:
            self._save_origins(journal_dir, origins)
        except OSError as err:
            LOG.warning("Could not clear origin of %s: %s", quarantined_rel, err)

    def _authorize_restore(self, journal_dir, request):
        """Pin a restore to the location the helper quarantined the file from.

        The origin ledger lives in private helper state (outside the HA-writable
        spool share), so a compromised Home Assistant cannot rename a photo by
        queueing a junk move followed by a restore to an arbitrary unused path.
        Files quarantined before the ledger existed have no entry and are allowed
        with a warning; a ledger that cannot be read rejects the restore instead
        of silently disabling the pinning.
        """
        src_rel = request.get("path")
        target = request.get("restore_target")
        try:
            origins = self._load_origins(journal_dir)
        except (OSError, ValueError) as err:
            raise RequestError(
                "restore_origin_unreadable",
                "origin ledger could not be read: %s" % err,
            )
        recorded = origins.get(src_rel)
        if recorded is None:
            LOG.warning("Restore of %s has no recorded origin; allowing legacy restore", src_rel)
            return
        if target != recorded:
            raise RequestError(
                "restore_target_mismatch",
                "restore target %r is not the recorded origin %r of %s"
                % (target, recorded, src_rel),
            )

    def _perform_rate(self, src, rating):
        """Write EXIF and XMP Rating and verify the read-back.

        Both groups are written explicitly: the integration's extractor reads
        EXIF:Rating but falls back to XMP:Rating, so a stale XMP rating would make
        an unfavourite (0) read back as a favourite. ``-overwrite_original``
        publishes exiftool's rewritten copy with an atomic rename, so a write that
        is interrupted (e.g. killed at the timeout) leaves the original photo
        intact; exiftool keeps ownership, permissions and timestamps.
        """
        tmp_name = src + "_exiftool_tmp"
        # A write killed mid-flight leaves exiftool's temp file behind, which makes
        # every later attempt fail with "Temporary file already exists". The
        # helper holds the single-instance lock, so the stale temp is ours to drop.
        if os.path.lexists(tmp_name):
            try:
                os.unlink(tmp_name)
                LOG.info("Removed stale exiftool temp file %s", tmp_name)
            except OSError as err:
                raise RequestError(
                    "rating_write_failed", "cannot remove stale exiftool temp file: %s" % err
                )
        args = [
            "-overwrite_original",
            "-charset", "filename=UTF8",
            "-EXIF:Rating=%d" % rating,
            "-XMP:Rating=%d" % rating,
            "--", src,
        ]
        try:
            rc, out, err = self._run_exiftool(args)
        except RequestError:
            self._remove_exiftool_tmp(tmp_name)
            raise
        if rc != 0:
            self._remove_exiftool_tmp(tmp_name)
            raise RequestError(
                "rating_write_failed",
                "exiftool exit %s: %s" % (rc, (err or out).strip()[:200]),
            )
        rc, out, err = self._run_exiftool(
            ["-j", "-G0", "-EXIF:Rating", "-XMP:Rating", "--", src]
        )
        if rc != 0:
            raise RequestError(
                "rating_verify_failed",
                "exiftool verify exit %s: %s" % (rc, (err or out).strip()[:200]),
            )
        tags = None
        try:
            parsed = json.loads(out)
            if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
                tags = parsed[0]
        except ValueError:
            tags = None
        if not self._rating_matches(tags, rating):
            raise RequestError(
                "rating_verify_failed",
                "read back %r (expected EXIF and XMP rating %d)" % (tags, rating),
            )
        _fsync_dir(os.path.dirname(src))

    @staticmethod
    def _rating_matches(tags, rating):
        if not isinstance(tags, dict):
            return False
        try:
            return (
                int(tags.get("EXIF:Rating")) == rating
                and int(tags.get("XMP:Rating")) == rating
            )
        except (TypeError, ValueError):
            return False

    @staticmethod
    def _remove_exiftool_tmp(tmp_name):
        if not os.path.lexists(tmp_name):
            return
        try:
            os.unlink(tmp_name)
        except OSError as err:
            LOG.warning("Could not remove exiftool temp file %s: %s", tmp_name, err)

    def _recover_from_journal(self, journal, request, nas_root):
        """Return ("completed", dest_rel) / ("failed", code) for an interrupted
        previous attempt, or None when the move should be planned and executed.

        The journal is private helper state (outside the HA-writable spool) and
        every path it mentions is re-validated against the NAS root resolved
        from the instance mapping before any file is touched; the source is
        only unlinked when the destination is verified to be this source's
        published copy.
        """
        if not isinstance(journal, dict):
            return None
        state = journal.get("state")
        if state not in ("executing", "moved"):
            return None
        op = journal.get("op")
        dest_rel = journal.get("dest")
        src_rel = journal.get("path")
        if (
            op not in ("junk", "edit", "restore")
            or not isinstance(dest_rel, str)
            or not isinstance(src_rel, str)
        ):
            return None
        if request.get("op") != op or request.get("path") != src_rel:
            return None
        if journal.get("media_root") != request.get("media_root"):
            return None
        try:
            root_real = os.path.realpath(nas_root)
            src = self._resolve(root_real, _validate_rel(src_rel))
            dest = self._resolve(root_real, _validate_rel(dest_rel))
        except (RequestError, OSError):
            return None
        if not _dir_available(root_real):
            # The media root vanished (or is an empty mountpoint) while the request
            # is in processing: the journal may record a finished move, so defer
            # instead of reporting not_found and discarding that record.
            raise RequestError("media_root_unavailable", nas_root, retry=True)
        if not self._recovery_paths_ok(op, request, root_real, src, dest):
            return None
        src_exists = os.path.lexists(src)
        dest_exists = os.path.lexists(dest)
        if op == "edit":
            # A journal already marked moved means this source was published: a
            # source that exists again is a different file and must not overwrite
            # the _Edit copy. Otherwise overwriting _Edit is idempotent.
            if dest_exists and (state == "moved" or not src_exists):
                return ("completed", dest_rel)
            return None
        if not dest_exists:
            return ("failed", "not_found") if not src_exists else None
        if state == "moved" or not src_exists:
            return ("completed", dest_rel)
        # Source and destination both exist: finish the move only when the
        # destination is verifiably this source's published copy (same inode or
        # identical content); never unlink a source on metadata alone.
        if not self._same_file(src, dest):
            LOG.warning(
                "Journal destination %s does not match source %s; re-planning",
                dest_rel, src_rel,
            )
            return None
        try:
            os.unlink(src)
            _fsync_dir(os.path.dirname(src))
            LOG.info("Finished interrupted move: %s -> %s", src_rel, dest_rel)
        except OSError as err:
            # The destination is published; keep the request and journal so a
            # later pass finishes removing the source instead of re-planning
            # (which would fail a restore with dest_exists or duplicate a junk).
            raise RequestError(
                "move_failed",
                "published %s but could not remove %s: %s" % (dest_rel, src_rel, err),
                retry=True,
            )
        return ("completed", dest_rel)

    def _recovery_paths_ok(self, op, request, root_real, src, dest):
        """Re-validate journal paths exactly like a fresh request would be."""
        src_abs = os.path.abspath(src)
        dest_abs = os.path.abspath(dest)
        # No symlink anywhere in either path, and both inside the media root
        if os.path.realpath(src_abs) != src_abs or os.path.realpath(dest_abs) != dest_abs:
            return False
        if not _is_within(src_abs, root_real) or not _is_within(dest_abs, root_real):
            return False
        name = os.path.basename(src_abs)
        if op == "edit":
            edit_dir = os.path.realpath(os.path.join(root_real, "_Edit"))
            return os.path.dirname(dest_abs) == edit_dir and os.path.basename(dest_abs) == name
        if op == "junk":
            junk_dir = os.path.realpath(os.path.join(root_real, "_Junk"))
            if os.path.dirname(dest_abs) != junk_dir:
                return False
            stem, ext = os.path.splitext(name)
            dest_stem, dest_ext = os.path.splitext(os.path.basename(dest_abs))
            if dest_ext.lower() != ext.lower():
                return False
            return dest_stem == stem or re.fullmatch(
                re.escape(stem) + r"_[0-9]+", dest_stem
            ) is not None
        target = request.get("restore_target")
        if not isinstance(target, str):
            return False
        try:
            expected = self._resolve(root_real, _validate_rel(target))
        except RequestError:
            return False
        return dest_abs == os.path.abspath(expected)

    @staticmethod
    def _same_file(a, b):
        """True when b is a published copy of a (same inode, or identical bytes).

        Size and mtime are not evidence of identity: an unrelated file can share
        them, and unlinking the source on that basis would lose its contents.
        """
        try:
            sa = os.stat(a)
            sb = os.stat(b)
        except OSError:
            return False
        if (sa.st_dev, sa.st_ino) == (sb.st_dev, sb.st_ino):
            return True
        if sa.st_size != sb.st_size:
            return False
        try:
            with open(a, "rb") as fa, open(b, "rb") as fb:
                while True:
                    chunk_a = fa.read(1024 * 1024)
                    chunk_b = fb.read(1024 * 1024)
                    if chunk_a != chunk_b:
                        return False
                    if not chunk_a:
                        return True
        except OSError:
            return False

    def _plan(self, op, nas_root, media_root, request):
        """Validate the request and resolve (src, dest, dest_rel) without moving."""
        root_real = os.path.realpath(nas_root)
        if not _dir_available(root_real):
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
            return src, dest, "_Junk/" + os.path.basename(dest)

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
            return src, dest, "_Edit/" + os.path.basename(dest)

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
        return src, target, request.get("restore_target")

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

    def _fsync_dirs(self, src, dest):
        """Media directory changes must be durable before completion is reported."""
        _fsync_dir(os.path.dirname(dest))
        _fsync_dir(os.path.dirname(src))

    def _perform(self, op, src, dest, journal_dest=None):
        """Move src to dest; only 'edit' may replace an existing destination.

        Returns the final destination (a _Junk name taken by another writer
        between planning and publishing is stepped over with a fresh suffix).
        ``journal_dest`` is called with each destination before it is published
        so a collision-stepped name is journaled before anything is moved.
        """
        if op == "edit":
            if journal_dest is not None:
                journal_dest(dest)
            self._replace(src, dest)
            return dest
        for attempt in range(8):
            if journal_dest is not None:
                journal_dest(dest)
            try:
                self._publish_exclusive(src, dest)
                return dest
            except FileExistsError:
                if op != "junk":
                    raise RequestError("dest_exists", "destination exists: %s" % dest)
                dest = self._unique_destination(os.path.dirname(dest), os.path.basename(src))
                LOG.info("Destination taken during publish; trying %s", os.path.basename(dest))
        raise RequestError("move_failed", "no free destination name for %s" % os.path.basename(src))

    def _replace(self, src, dest):
        """Move src over dest, replacing an existing destination atomically."""
        try:
            os.replace(src, dest)
        except OSError as err:
            if err.errno != errno.EXDEV:
                raise RequestError("move_failed", str(err))
            self._copy_replace_then_unlink(src, dest)
            return
        self._fsync_dirs(src, dest)

    def _publish_exclusive(self, src, dest):
        """Publish src at dest without ever replacing an existing file.

        os.link fails with FileExistsError when dest exists, so a file another
        writer creates between planning and publishing is never destroyed.
        """
        try:
            os.link(src, dest)
        except FileExistsError:
            raise
        except OSError as err:
            if err.errno == errno.EXDEV:
                self._copy_publish_exclusive(src, dest)
                return
            if err.errno in (errno.EPERM, errno.EOPNOTSUPP, _ENOTSUP):
                # Filesystem without hard links: copy into a destination created
                # with O_EXCL, so an existing file is still never replaced.
                LOG.warning(
                    "Hard links unsupported for %s; copying instead", os.path.basename(dest)
                )
                self._copy_to_exclusive_dest(src, dest)
                _fsync_dir(os.path.dirname(dest))
                self._unlink_source(src)
                return
            raise RequestError("move_failed", str(err))
        try:
            os.unlink(src)
        except OSError as err:
            # Take the published link back so the move can be retried cleanly
            try:
                os.unlink(dest)
            except OSError:
                pass
            raise RequestError(
                "move_failed", "linked destination but could not remove source: %s" % err,
                retry=True,
            )
        self._fsync_dirs(src, dest)

    def _copy_publish_exclusive(self, src, dest):
        """Cross-volume publish without replacing an existing destination.

        The copy is written to an exclusive temp file in the destination folder,
        fsynced, then hard-linked into place (link is atomic and fails on EEXIST);
        only then is the source removed.
        """
        directory = os.path.dirname(dest)
        tmp = None
        try:
            with open(src, "rb") as in_fh:
                tmp, out_fd = _create_temp_file(directory, os.path.basename(dest))
                with os.fdopen(out_fd, "wb") as out_fh:
                    shutil.copyfileobj(in_fh, out_fh, 1024 * 1024)
                    out_fh.flush()
                    os.fsync(out_fh.fileno())
            try:
                shutil.copystat(src, tmp)
            except OSError:
                pass
            try:
                os.link(tmp, dest)
            except FileExistsError:
                raise
            except OSError as err:
                if err.errno not in (errno.EPERM, errno.EOPNOTSUPP, _ENOTSUP):
                    raise RequestError("move_failed", str(err))
                # No hard links here either: copy straight into an exclusive dest
                self._copy_to_exclusive_dest(src, dest)
                tmp_done = tmp
                tmp = None
                try:
                    os.unlink(tmp_done)
                except OSError:
                    pass
                _fsync_dir(directory)
                self._unlink_source(src)
                return
            _fsync_dir(directory)
        except FileExistsError:
            raise
        except RequestError:
            raise
        except OSError as err:
            raise RequestError("move_failed", str(err))
        finally:
            if tmp is not None:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
        self._unlink_source(src)

    def _copy_to_exclusive_dest(self, src, dest):
        """Copy src into a destination created with O_EXCL (never replaces)."""
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC | _O_BINARY
        try:
            fd = os.open(dest, flags, 0o600)
        except FileExistsError:
            raise
        except OSError as err:
            raise RequestError("move_failed", str(err))
        try:
            with open(src, "rb") as in_fh, os.fdopen(fd, "wb") as out_fh:
                shutil.copyfileobj(in_fh, out_fh, 1024 * 1024)
                out_fh.flush()
                os.fsync(out_fh.fileno())
            try:
                shutil.copystat(src, dest)
            except OSError:
                pass
        except OSError as err:
            try:
                os.unlink(dest)
            except OSError:
                pass
            raise RequestError("move_failed", str(err))

    def _copy_replace_then_unlink(self, src, dest):
        """Cross-volume move that may replace dest (used by 'edit').

        Only the temporary file is ever cleaned up on failure; an existing
        destination (e.g. a previous _Edit file) is replaced atomically by
        os.replace and never deleted by a failed copy.
        """
        directory = os.path.dirname(dest)
        tmp = None
        try:
            with open(src, "rb") as in_fh:
                tmp, out_fd = _create_temp_file(directory, os.path.basename(dest))
                with os.fdopen(out_fd, "wb") as out_fh:
                    shutil.copyfileobj(in_fh, out_fh, 1024 * 1024)
                    out_fh.flush()
                    os.fsync(out_fh.fileno())
            try:
                shutil.copystat(src, tmp)
            except OSError:
                pass
            os.replace(tmp, dest)
            tmp = None
            _fsync_dir(directory)
        except OSError as err:
            raise RequestError("move_failed", str(err))
        finally:
            if tmp is not None:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
        self._unlink_source(src)

    def _unlink_source(self, src):
        try:
            os.unlink(src)
            _fsync_dir(os.path.dirname(src))
        except OSError as err:
            # Destination is already published: keep the request and journal so a
            # later pass finishes removing the source instead of failing the move.
            raise RequestError(
                "move_failed", "copied to destination but could not remove source: %s" % err,
                retry=True,
            )

    # ─── results / heartbeat / retention ─────────────────────────────────────

    def _publish(self, dirs, request_id, subdir, instance, op, status,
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
        try:
            dirs[subdir].write_json(request_id + ".json", payload)
            self._deferred_warned.discard(request_id)
            return True
        except OSError as err:
            LOG.error("Could not write %s result for %s: %s", subdir, request_id, err)
            return False

    def _write_heartbeat(self, root, phase, stats):
        try:
            with root.open_child(STATE_DIR, create=True) as state_dir:
                payload = {
                    "version": 1,
                    "helper_version": HELPER_VERSION,
                    "pid": os.getpid(),
                    "host": socket.gethostname(),
                    "phase": phase,
                    "started_at": self._started_at,
                    "last_run_at": utc_now(),
                    "stats": stats,
                    "ops": self.supported_ops(),
                    "exiftool_version": self.exiftool_version,
                }
                state_dir.write_json(HEARTBEAT_FILE, payload)
        except OSError as err:
            LOG.warning("Could not write heartbeat: %s", err)

    def _prune(self, root):
        if self.retention_days <= 0:
            return 0
        cutoff = time.time() - self.retention_days * 86400
        pruned = 0
        for name in self._list_instances(root):
            try:
                instance_dir = root.open_child(name)
            except OSError:
                continue
            try:
                for sub in (DONE, FAILED, CANCELLED):
                    try:
                        sub_dir = instance_dir.open_child(sub)
                    except OSError:
                        continue
                    try:
                        try:
                            entries = sub_dir.listdir()
                        except OSError:
                            entries = []
                        for entry in entries:
                            if not RESULT_NAME_RE.match(entry):
                                continue
                            try:
                                st = sub_dir.lstat(entry)
                                if not stat.S_ISREG(st.st_mode) or st.st_mtime >= cutoff:
                                    continue
                                sub_dir.unlink(entry)
                                pruned += 1
                            except OSError as err:
                                LOG.warning("Could not prune %s/%s/%s: %s", name, sub, entry, err)
                    finally:
                        sub_dir.close()
            finally:
                instance_dir.close()
        pruned += self._prune_journals(cutoff)
        return pruned

    def _prune_journals(self, cutoff):
        """Prune stale journals from the private state directory."""
        if not os.path.isdir(self.state_dir):
            return 0
        pruned = 0
        try:
            state_root = SafeDir.open(self.state_dir)
        except OSError:
            return 0
        with state_root:
            try:
                names = state_root.listdir()
            except OSError:
                return 0
            for name in names:
                if not INSTANCE_NAME_RE.match(name):
                    continue
                try:
                    if not stat.S_ISDIR(state_root.lstat(name).st_mode):
                        continue
                    instance_dir = state_root.open_child(name)
                except OSError:
                    continue
                try:
                    try:
                        entries = instance_dir.listdir()
                    except OSError:
                        entries = []
                    for entry in entries:
                        if not (
                            entry.endswith(JOURNAL_SUFFIX)
                            and HEX_ID_RE.match(entry[: -len(JOURNAL_SUFFIX)])
                        ):
                            continue
                        try:
                            st = instance_dir.lstat(entry)
                            if not stat.S_ISREG(st.st_mode) or st.st_mtime >= cutoff:
                                continue
                            # A journal whose request is still being processed is
                            # recovery state, not an orphan: never prune it by age.
                            stem = entry[: -len(JOURNAL_SUFFIX)]
                            pending = os.path.join(
                                self.spool_root, name, PROCESSING, stem + ".json"
                            )
                            if os.path.exists(pending):
                                continue
                            instance_dir.unlink(entry)
                            pruned += 1
                        except OSError as err:
                            LOG.warning("Could not prune journal %s/%s: %s", name, entry, err)
                finally:
                    instance_dir.close()
        return pruned


class InstanceLock:
    """Single-instance lock so overlapping scheduled runs cannot race.

    The lock lives in the private ``state_dir`` (outside the Home Assistant
    writable spool share): a spool writer could otherwise rename/recreate a
    lock directory inside the share and let a second helper run concurrently.
    """

    def __init__(self, state_dir):
        self.state_dir = state_dir
        self._lock_dir = None
        self._handle = None

    def acquire(self):
        """Acquire the lock.

        Returns True when acquired, False when another run holds it; raises
        OSError when the lock storage itself is unreachable (missing volume,
        permissions, ...) so the caller can distinguish contention from failure.
        """
        if not os.path.isdir(self.state_dir):
            os.makedirs(self.state_dir, mode=0o700, exist_ok=True)
            _chmod_path(self.state_dir, 0o700)
        lock_dir = SafeDir.open(self.state_dir)
        try:
            handle = lock_dir.open_lock_file(LOCK_FILE)
        except BaseException:
            lock_dir.close()
            raise
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as err:
            handle.close()
            lock_dir.close()
            if err.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                return False
            raise
        self._lock_dir = lock_dir
        self._handle = handle
        return True

    def release(self):
        handle, self._handle = self._handle, None
        if handle is not None:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            finally:
                handle.close()
        lock_dir, self._lock_dir = self._lock_dir, None
        if lock_dir is not None:
            lock_dir.close()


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
    LOG.debug(
        "Configured instances: %s",
        "; ".join(
            "%s -> %s (%s)"
            % (name, entry["nas_path"], "present" if os.path.isdir(entry["nas_path"]) else "missing")
            for name, entry in sorted(agent.instances.items())
        ),
    )
    lock = InstanceLock(agent.state_dir)
    loop_mode = args.loop or not args.once
    sleep_s = args.sleep if args.sleep is not None else config.get("poll_interval", 5)

    if not loop_mode:
        try:
            acquired = lock.acquire()
        except OSError as err:
            LOG.error("Spool storage %s is unavailable: %s", agent.spool_root, err)
            return 1
        if not acquired:
            LOG.warning("Another media_index_move_agent run holds the lock; exiting")
            return 0
        try:
            agent.run_once()
            return 0
        except SpoolUnavailable as err:
            LOG.error("Spool storage %s is unavailable: %s", agent.spool_root, err)
            return 1
        finally:
            lock.release()

    LOG.info("Media Index move agent %s started (loop, sleep=%ss)", HELPER_VERSION, sleep_s)
    try:
        while True:
            try:
                if not lock.acquire():
                    LOG.warning("Another media_index_move_agent run holds the lock; retrying")
                else:
                    try:
                        agent.run_once()
                    except SpoolUnavailable as err:
                        LOG.error("Spool storage %s is unavailable: %s", agent.spool_root, err)
                    except Exception as err:  # noqa: BLE001 - keep the loop alive
                        LOG.exception("Error during pass: %s", err)
                    finally:
                        lock.release()
            except OSError as err:
                # Storage not mounted yet (boot-up task) or temporarily gone:
                # report it and retry instead of exiting successfully.
                LOG.error(
                    "Spool storage %s is unavailable (%s); retrying in %ss",
                    agent.spool_root, err, sleep_s,
                )
            time.sleep(max(1.0, float(sleep_s)))
    except KeyboardInterrupt:
        LOG.info("Interrupted; exiting")
        return 0


if __name__ == "__main__":
    sys.exit(main())
