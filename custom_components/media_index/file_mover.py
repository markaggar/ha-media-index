"""File move abstraction for Media Index.

All quarantine/restore filesystem operations go through a FileMover so that
direct moves (performed in the HA process) and future spooled moves (delegated
to a NAS-side helper) share one code path.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

JUNK_FOLDER = "_Junk"
EDIT_FOLDER = "_Edit"

# Spool layout (see dev-docs/SPOOLED_FILE_OPERATIONS.md)
# One spool share per NAS can host several Media Index instances; each instance
# gets its own subfolder (<spool_root>/<instance_name>/) so queues and results
# never cross between instances. Helper state (_state) lives at the spool root.
SPOOL_INBOX_DIR = "inbox"
SPOOL_PROCESSING_DIR = "processing"
SPOOL_DONE_DIR = "done"
SPOOL_FAILED_DIR = "failed"
SPOOL_CANCELLED_DIR = "cancelled"
SPOOL_STATE_DIR = "_state"
SPOOL_HEARTBEAT_FILE = "heartbeat.json"
SPOOL_REQUEST_VERSION = 2

# MoveResult.status values
STATUS_COMPLETED = "completed"
STATUS_QUEUED = "queued"
STATUS_CANCELLED = "cancelled"
STATUS_NOT_FOUND = "not_found"
STATUS_DESTINATION_EXISTS = "destination_exists"
STATUS_FAILED = "failed"


class MoveOp(str, Enum):
    """Supported file operations."""

    JUNK = "junk"
    EDIT = "edit"
    RESTORE = "restore"
    # In-place rating write (favourite); carries MoveRequest.rating
    RATE = "rate"


@dataclass(frozen=True)
class MoveRequest:
    """A single move request.

    Paths are absolute paths as seen by Home Assistant. For RESTORE,
    destination_path is the original location the quarantined file returns to.
    For RATE, rating is the star value (0 = not favourite, 5 = favourite).
    """

    op: MoveOp
    source_path: str
    destination_path: str | None = None
    request_id: str | None = None
    rating: int | None = None


@dataclass
class MoveResult:
    """Outcome of a move request."""

    status: str
    source_path: str
    dest_path: str | None = None
    error: str | None = None
    request_id: str | None = None


def junk_destination(base_folder: str, source_path: str) -> Path:
    """Compute the _Junk destination, appending _1, _2... on name collisions."""
    junk_folder = Path(base_folder) / JUNK_FOLDER
    src = Path(source_path)
    dest = junk_folder / src.name
    counter = 1
    while dest.exists():
        dest = junk_folder / f"{src.stem}_{counter}{src.suffix}"
        counter += 1
    return dest


def edit_destination(base_folder: str, source_path: str) -> Path:
    """Compute the _Edit destination (same filename; existing file is overwritten)."""
    return Path(base_folder) / EDIT_FOLDER / Path(source_path).name


class FileMover:
    """Base class for move backends."""

    # True when move() enqueues the operation instead of performing it now
    deferred: bool = False

    async def expected_destination(self, request: MoveRequest) -> str | None:
        """Best-effort destination path before the move executes."""
        return None

    async def move(self, request: MoveRequest) -> MoveResult:
        raise NotImplementedError

    async def cancel(self, request_id: str) -> bool:
        """Cancel a queued request if the backend supports it."""
        return False


class DirectMover(FileMover):
    """Moves files directly with shutil.move (requires write access to the share)."""

    deferred = False

    def __init__(self, hass: HomeAssistant, base_folder: str) -> None:
        self._hass = hass
        self._base_folder = base_folder
        self._read_only_warned = False

    async def expected_destination(self, request: MoveRequest) -> str | None:
        if request.op is MoveOp.JUNK:
            return str(
                await self._hass.async_add_executor_job(
                    junk_destination, self._base_folder, request.source_path
                )
            )
        if request.op is MoveOp.EDIT:
            return str(edit_destination(self._base_folder, request.source_path))
        if request.op is MoveOp.RESTORE:
            return request.destination_path
        return None

    async def move(self, request: MoveRequest) -> MoveResult:
        return await self._hass.async_add_executor_job(self._move_sync, request)

    def _move_sync(self, request: MoveRequest) -> MoveResult:
        try:
            if request.op is MoveOp.JUNK:
                dest = junk_destination(self._base_folder, request.source_path)
                self._ensure_dir(dest.parent)
                shutil.move(request.source_path, str(dest))
                return MoveResult(
                    STATUS_COMPLETED,
                    request.source_path,
                    str(dest),
                    request_id=request.request_id,
                )

            if request.op is MoveOp.EDIT:
                dest = edit_destination(self._base_folder, request.source_path)
                self._ensure_dir(dest.parent)
                # Overwrites an existing _Edit entry with the same name (existing behaviour)
                shutil.move(request.source_path, str(dest))
                return MoveResult(
                    STATUS_COMPLETED,
                    request.source_path,
                    str(dest),
                    request_id=request.request_id,
                )

            if request.op is MoveOp.RESTORE:
                return self._restore(request)

            return MoveResult(
                STATUS_FAILED,
                request.source_path,
                error=f"Unsupported move operation: {request.op}",
                request_id=request.request_id,
            )
        except PermissionError as e:
            if not self._read_only_warned:
                self._read_only_warned = True
                _LOGGER.warning(
                    "Permission denied moving %s: the media share appears to be "
                    "read-only. Configure move_mode 'spool' with a spool folder to "
                    "delegate moves to the NAS.",
                    request.source_path,
                )
            return MoveResult(
                STATUS_FAILED,
                request.source_path,
                error=(
                    f"{e} (media share may be read-only; configure move_mode "
                    "'spool' to delegate moves to the NAS)"
                ),
                request_id=request.request_id,
            )
        except Exception as e:  # noqa: BLE001 - surfaced to caller as MoveResult.error
            _LOGGER.debug(
                "Move failed (%s %s): %s", request.op.value, request.source_path, e
            )
            return MoveResult(
                STATUS_FAILED,
                request.source_path,
                error=str(e),
                request_id=request.request_id,
            )

    def _restore(self, request: MoveRequest) -> MoveResult:
        if not request.destination_path:
            return MoveResult(
                STATUS_FAILED,
                request.source_path,
                error="Restore requires destination_path",
                request_id=request.request_id,
            )

        if not os.path.exists(request.source_path):
            return MoveResult(
                STATUS_NOT_FOUND,
                request.source_path,
                request.destination_path,
                request_id=request.request_id,
            )

        if os.path.exists(request.destination_path):
            return MoveResult(
                STATUS_DESTINATION_EXISTS,
                request.source_path,
                request.destination_path,
                request_id=request.request_id,
            )

        self._ensure_dir(Path(request.destination_path).parent)
        shutil.move(request.source_path, request.destination_path)
        return MoveResult(
            STATUS_COMPLETED,
            request.source_path,
            request.destination_path,
            request_id=request.request_id,
        )

    @staticmethod
    def _ensure_dir(path: Path) -> None:
        if not path.exists():
            path.mkdir(parents=True, exist_ok=True)


def spool_instance_dir_name(entry_id: str, base_folder: str) -> str:
    """Return the stable per-instance subfolder name under a shared spool root.

    Derived from the media folder name plus the full config entry id so several
    Media Index instances (even across different installs) can share one NAS
    spool share without colliding.
    """
    name = os.path.basename(base_folder.rstrip("/")) or "media"
    # ASCII-only so the NAS agent's INSTANCE_NAME_RE always accepts the folder
    slug = "".join(
        ch if ((ch.isascii() and ch.isalnum()) or ch in "-_") else "_" for ch in name
    )
    slug = slug.strip("_")[:40] or "media"
    return f"{slug}_{entry_id}"


def _require_spool_sentinel(root: Path) -> None:
    """Refuse a spool root that carries no helper heartbeat.

    A mounted NAS share always holds ``_state/heartbeat.json`` written by the
    helper. An unmounted share can leave an empty mountpoint directory behind,
    and queueing requests into it would silently lose them once the share is
    mounted over it.
    """
    if not root.is_dir():
        raise FileNotFoundError(f"spool folder does not exist: {root}")
    heartbeat = root / SPOOL_STATE_DIR / SPOOL_HEARTBEAT_FILE
    if not heartbeat.is_file():
        raise FileNotFoundError(
            f"spool folder {root} has no helper heartbeat "
            f"({SPOOL_STATE_DIR}/{SPOOL_HEARTBEAT_FILE}): the share may not be mounted, "
            "or the NAS helper has not run yet"
        )


def _make_shared_dir(path: Path) -> None:
    """Create a spool directory writable by both HA and the helper account.

    The mode is set explicitly (umask may be 077) so a separate helper account
    sharing the spool can write inbox requests and remove processed results.
    """
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o775)
    except OSError:
        pass


def prepare_spool_root(spool_root: str, instance_name: str) -> None:
    """Create the instance spool directories HA writes to and verify they are writable.

    The shared spool root (normally a mounted NAS share) must already exist and
    carry the helper's heartbeat; creating it locally would queue requests
    somewhere the NAS helper never sees.
    """
    root = Path(spool_root)
    _require_spool_sentinel(root)
    instance_root = root / instance_name
    inbox = instance_root / SPOOL_INBOX_DIR
    cancelled = instance_root / SPOOL_CANCELLED_DIR
    _make_shared_dir(instance_root)
    _make_shared_dir(inbox)
    _make_shared_dir(cancelled)
    probe = inbox / ".ha_write_test"
    with open(probe, "w", encoding="utf-8") as fh:
        fh.write("ok")
    probe.unlink()


def validate_relative_path(rel_path: str) -> str:
    """Validate a media-root-relative POSIX path (defence in depth on the HA side)."""
    if not rel_path or rel_path.startswith("/") or "\\" in rel_path or "\x00" in rel_path:
        raise ValueError(f"Invalid relative path: {rel_path!r}")
    parts = rel_path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"Invalid relative path: {rel_path!r}")
    return rel_path


class SpoolMover(FileMover):
    """Writes move requests to a spool folder for a NAS-side helper to execute.

    Home Assistant only needs read access to the media share and write access to
    the spool folder. Requests carry media-root-relative paths; the helper
    decides final destination names and performs the move.
    """

    deferred = True

    def __init__(
        self,
        hass: HomeAssistant,
        base_folder: str,
        spool_root: str,
        instance_name: str,
        cache_manager: Any = None,
        max_pending: int | None = None,
    ) -> None:
        self._hass = hass
        # The raw configured root is what the sensor advertises as media_path and
        # what the helper compares against the instance's mapped media_root, so
        # send it verbatim.
        self._media_root = base_folder
        self._base_folder = base_folder.rstrip("/") or "/"
        self._spool_root = spool_root
        self._instance_root = Path(spool_root) / instance_name
        self._instance_name = instance_name
        self._cache_manager = cache_manager
        self._max_pending = max_pending
        # Serialises admission (pending count + request write) across concurrent calls
        self._admission_lock = asyncio.Lock()
        # Serialises whole operations (reserve -> DB delete -> publish, rating
        # supersede -> record -> publish, reconciliation, options re-check) so a
        # request can never be observed half-recorded or half-published.
        self.operation_lock = asyncio.Lock()

    def _to_relative(self, absolute_path: str) -> str:
        """Convert an HA absolute path under base_folder to a relative POSIX path."""
        try:
            rel = Path(absolute_path).relative_to(Path(self._base_folder))
        except ValueError:
            raise ValueError(f"Path is outside media root: {absolute_path}") from None
        return validate_relative_path(rel.as_posix())

    async def expected_destination(self, request: MoveRequest) -> str | None:
        if request.op is MoveOp.JUNK:
            return str(
                await self._hass.async_add_executor_job(
                    junk_destination, self._base_folder, request.source_path
                )
            )
        if request.op is MoveOp.EDIT:
            return str(edit_destination(self._base_folder, request.source_path))
        if request.op is MoveOp.RESTORE:
            return request.destination_path
        return None

    async def move(self, request: MoveRequest) -> MoveResult:
        request_id = request.request_id or uuid.uuid4().hex

        try:
            rel_source = self._to_relative(request.source_path)
            rel_target = None
            if request.op is MoveOp.RESTORE:
                if not request.destination_path:
                    return MoveResult(
                        STATUS_FAILED,
                        request.source_path,
                        error="Restore requires destination_path",
                        request_id=request_id,
                    )
                rel_target = self._to_relative(request.destination_path)
            elif request.op is MoveOp.RATE:
                if (
                    isinstance(request.rating, bool)
                    or not isinstance(request.rating, int)
                    or not 0 <= request.rating <= 5
                ):
                    return MoveResult(
                        STATUS_FAILED,
                        request.source_path,
                        error="rating must be an integer 0-5",
                        request_id=request_id,
                    )
            elif request.op not in (MoveOp.JUNK, MoveOp.EDIT):
                return MoveResult(
                    STATUS_FAILED,
                    request.source_path,
                    error=f"Unsupported move operation: {request.op}",
                    request_id=request_id,
                )
        except ValueError as e:
            return MoveResult(
                STATUS_FAILED,
                request.source_path,
                error=str(e),
                request_id=request_id,
            )

        # Read-only preconditions (no write access to the media share required)
        precondition = await self._hass.async_add_executor_job(
            self._check_preconditions, request
        )
        if precondition is not None:
            return precondition

        expected_dest = await self.expected_destination(request)
        payload = {
            "version": SPOOL_REQUEST_VERSION,
            "request_id": request_id,
            "instance": self._instance_name,
            "media_root": self._media_root,
            "op": request.op.value,
            "path": rel_source,
            "restore_target": rel_target,
            "requested_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "source": "ha-media-index",
        }
        if request.op is MoveOp.RATE:
            payload["rating"] = request.rating

        # Admission is serialised so the cap is enforced atomically across
        # concurrent service calls; the caller's own row (already recorded with
        # this request id) does not count against the cap.
        async with self._admission_lock:
            if self._max_pending is not None and self._cache_manager is not None:
                pending = await self._cache_manager.count_pending_moves(
                    exclude_request_id=request_id
                )
                if pending >= self._max_pending:
                    return MoveResult(
                        STATUS_FAILED,
                        request.source_path,
                        error=(
                            f"Spool queue full ({pending} pending, max "
                            f"{self._max_pending}) — is the NAS helper running?"
                        ),
                        request_id=request_id,
                    )

            try:
                await self._hass.async_add_executor_job(
                    self._write_request, request_id, payload
                )
            except Exception as e:  # noqa: BLE001 - surfaced to caller
                _LOGGER.error("Failed to write spool request %s: %s", request_id, e)
                return MoveResult(
                    STATUS_FAILED,
                    request.source_path,
                    error=f"Failed to write spool request: {e}",
                    request_id=request_id,
                )

        return MoveResult(
            STATUS_QUEUED,
            request.source_path,
            expected_dest,
            request_id=request_id,
        )

    async def cancel(self, request_id: str) -> bool:
        try:
            await self._hass.async_add_executor_job(self._write_cancel_marker, request_id)
            return True
        except Exception as e:  # noqa: BLE001
            _LOGGER.warning("Failed to write cancel marker for %s: %s", request_id, e)
            return False

    def _read_helper_capabilities(self) -> list:
        """Return the ops the helper advertises in its heartbeat ([] when unknown)."""
        path = Path(self._spool_root) / SPOOL_STATE_DIR / SPOOL_HEARTBEAT_FILE
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return []
        ops = data.get("ops") if isinstance(data, dict) else None
        return ops if isinstance(ops, list) else []

    async def supports_op(self, op: MoveOp) -> bool:
        """True when the running NAS helper advertises support for this op.

        Older helpers omit the heartbeat ``ops`` list, so an op that needs a
        newer helper (RATE needs ExifTool) is only queued once advertised.
        """
        ops = await self._hass.async_add_executor_job(self._read_helper_capabilities)
        return op.value in ops

    def _check_preconditions(self, request: MoveRequest) -> MoveResult | None:
        """Perform read-only checks; returns a non-None result when the move cannot queue."""
        if not os.path.exists(request.source_path):
            if request.op is MoveOp.RESTORE:
                return MoveResult(
                    STATUS_NOT_FOUND,
                    request.source_path,
                    request.destination_path,
                    request_id=request.request_id,
                )
            return MoveResult(
                STATUS_FAILED,
                request.source_path,
                error=f"Source file not found: {request.source_path}",
                request_id=request.request_id,
            )
        if request.op is MoveOp.RESTORE and request.destination_path:
            if os.path.exists(request.destination_path):
                return MoveResult(
                    STATUS_DESTINATION_EXISTS,
                    request.source_path,
                    request.destination_path,
                    request_id=request.request_id,
                )
        return None

    def _ensure_spool_subdir(self, name: str) -> Path:
        """Return an instance subfolder, creating only levels below the shared root.

        The shared root must already exist and carry the helper heartbeat; an
        unmounted share can leave its mountpoint directory behind, and writing
        requests there would queue them where the NAS helper never sees them.
        """
        root = Path(self._spool_root)
        _require_spool_sentinel(root)
        _make_shared_dir(self._instance_root)
        subdir = self._instance_root / name
        _make_shared_dir(subdir)
        return subdir

    def _write_request(self, request_id: str, payload: dict) -> None:
        inbox = self._ensure_spool_subdir(SPOOL_INBOX_DIR)
        tmp = inbox / f"{request_id}.json.tmp"
        final = inbox / f"{request_id}.json"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, separators=(",", ":"))
            fh.flush()
            os.fsync(fh.fileno())
        # Request files inherit the HA process umask; a separate helper account
        # must be able to read them, so set a shared-readable mode explicitly.
        try:
            os.chmod(tmp, 0o644)
        except OSError:
            pass
        os.replace(tmp, final)

    def _write_cancel_marker(self, request_id: str) -> None:
        cancelled = self._ensure_spool_subdir(SPOOL_CANCELLED_DIR)
        marker = cancelled / f"{request_id}.cancel"
        marker.write_text(
            datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            encoding="utf-8",
        )
        try:
            os.chmod(marker, 0o644)
        except OSError:
            pass
