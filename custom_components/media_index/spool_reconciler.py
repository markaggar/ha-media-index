"""Reconciles spooled file-move results written by the NAS helper.

Runs inside Home Assistant when move_mode is 'spool': polls the spool's done/
and failed/ folders, updates move_history, handles timeouts, enqueues inverse
restores for cancelled requests the helper had already processed, and tracks
helper liveness via _state/heartbeat.json.

See dev-docs/SPOOLED_FILE_OPERATIONS.md §4.7.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .cache_manager import (
    MOVE_STATUS_CANCELLED,
    MOVE_STATUS_COMPLETED,
    MOVE_STATUS_FAILED,
    MOVE_STATUS_PENDING,
    MOVE_STATUS_RESTORE_PENDING,
    MOVE_STATUS_RESTORED,
)
from .file_mover import (
    MoveOp,
    MoveRequest,
    SPOOL_DONE_DIR,
    SPOOL_FAILED_DIR,
    SPOOL_HEARTBEAT_FILE,
    SPOOL_STATE_DIR,
    STATUS_QUEUED,
    validate_relative_path,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

# Helper heartbeat older than this is considered stale
HELPER_STALE_SECONDS = 300


class SpoolReconciler:
    """Polls spool results and reconciles them with move_history."""

    def __init__(
        self,
        hass: HomeAssistant,
        mover: Any,
        cache_manager: Any,
        scanner: Any,
        base_folder: str,
        spool_root: str,
        instance_name: str,
        pending_timeout_hours: float = 24,
    ) -> None:
        self._hass = hass
        self._mover = mover
        self._cache = cache_manager
        self._scanner = scanner
        self._base_folder = base_folder
        self._spool_root = spool_root
        self.instance_name = instance_name
        # Per-instance subtree for inbox/cancelled/results; _state stays at the root
        self._instance_root = Path(spool_root) / instance_name
        self._pending_timeout_hours = pending_timeout_hours
        self._task: asyncio.Task | None = None
        # Serialises result reconciliation, timeout sweeping and cancellation so a
        # cancellation can never observe (or race with) a half-applied result.
        self._lock = asyncio.Lock()
        # Result files that could not be deleted (read-only done/failed) are skipped
        # on later polls once they have been processed.
        self._ignored_result_files: set[str] = set()
        # Malformed/partially-visible results are retried on later polls; warn once
        self._warned_malformed_files: set[str] = set()
        # Results whose reconciliation raised are kept for retry; warn once per file
        self._warned_failed_files: set[str] = set()
        self.helper_last_seen: float | None = None
        self.helper_stale: bool = True

    # ─── scheduling ──────────────────────────────────────────────────────────

    async def async_start(self, interval: float) -> None:
        if self._task is not None:
            return
        coro = self._run_loop(max(1.0, float(interval)))
        create_background = getattr(self._hass, "async_create_background_task", None)
        if create_background is not None:
            # Background task: long-lived helper loop must not hold up HA startup
            self._task = create_background(coro, "media_index_spool_reconciler")
        else:
            self._task = self._hass.async_create_task(coro)

    async def async_stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._task = None

    async def _run_loop(self, interval: float) -> None:
        while True:
            try:
                await self.reconcile_once()
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001 - keep the loop alive
                _LOGGER.error("Spool reconciliation error: %s", err, exc_info=True)
            await asyncio.sleep(interval)

    # ─── main pass ───────────────────────────────────────────────────────────

    async def reconcile_once(self) -> dict:
        """Process all available results, sweep timeouts, refresh helper state."""
        stats = {
            "completed": 0,
            "failed": 0,
            "cancelled": 0,
            "timed_out": 0,
            "inverse_restores": 0,
        }

        for subdir, default_status in (
            (SPOOL_DONE_DIR, MOVE_STATUS_COMPLETED),
            (SPOOL_FAILED_DIR, MOVE_STATUS_FAILED),
        ):
            entries = await self._hass.async_add_executor_job(self._read_results, subdir)
            for filename, result in entries:
                if filename in self._ignored_result_files:
                    continue
                if result is None:
                    # Malformed or not-yet-flushed result — retry on the next poll
                    # (a helper writing over a network mount may be briefly visible
                    # as an empty/partial file)
                    key = f"{subdir}/{filename}"
                    if key not in self._warned_malformed_files:
                        self._warned_malformed_files.add(key)
                        _LOGGER.warning("Skipping unreadable spool result %s (will retry)", key)
                    continue
                async with self._lock:
                    try:
                        await self._handle_result(result, default_status, stats)
                    except Exception as err:  # noqa: BLE001 - keep the result for retry
                        key = f"{subdir}/{filename}"
                        if key not in self._warned_failed_files:
                            self._warned_failed_files.add(key)
                            _LOGGER.error(
                                "Failed processing spool result %s (will retry): %s",
                                key, err, exc_info=True,
                            )
                        else:
                            _LOGGER.debug(
                                "Retrying spool result %s still failing: %s", key, err
                            )
                        continue
                    removed = await self._hass.async_add_executor_job(
                        self._remove_result, subdir, filename
                    )
                    if not removed:
                        self._ignored_result_files.add(filename)

        async with self._lock:
            await self._sweep_timeouts(stats)
        await self._refresh_helper_state()
        return stats

    # ─── result handling ─────────────────────────────────────────────────────

    async def _handle_result(self, data: dict, default_status: str, stats: dict) -> None:
        request_id = data.get("request_id")
        if not request_id or not isinstance(request_id, str):
            _LOGGER.warning("Spool result missing request_id; ignoring")
            return
        row = await self._cache.get_move_by_request_id(request_id)
        if row is None:
            _LOGGER.warning("Spool result for unknown request_id %s; ignoring", request_id)
            return

        if self._already_reconciled(row):
            _LOGGER.debug(
                "Ignoring replayed result for %s: row already %s", request_id, row["status"]
            )
            return

        result_status = data.get("status") or default_status
        error = data.get("error")
        if result_status == MOVE_STATUS_COMPLETED:
            await self._handle_completed(row, data, stats)
        elif result_status == MOVE_STATUS_CANCELLED:
            await self._handle_cancelled(row, error, stats)
        else:
            await self._handle_failed(row, error, stats)

    @staticmethod
    def _already_reconciled(row: dict) -> bool:
        """True when this result was already applied (idempotent replay guard).

        Genuine late completions arrive on rows in 'pending' (never applied) or
        'failed' (timed out) state; rows that are completed/restored/restoring
        have already consumed their result.
        """
        status = row.get("status")
        if row.get("move_reason") == "restore":
            return status == MOVE_STATUS_COMPLETED
        return status in (MOVE_STATUS_COMPLETED, MOVE_STATUS_RESTORED, MOVE_STATUS_RESTORE_PENDING)

    async def _handle_completed(self, row: dict, data: dict, stats: dict) -> None:
        request_id = row["request_id"]
        dest_abs = self._resolve_result_path(data.get("dest_path"))

        if row["move_reason"] == "restore":
            await self._cache.update_move_status(
                MOVE_STATUS_COMPLETED,
                request_id=request_id,
                new_path=dest_abs or row["original_path"],
                error=None,
            )
            await self._resolve_source_move(row)
            await self._scanner.scan_file(row["original_path"])
            stats["completed"] += 1
            _LOGGER.info("Spool restore completed: %s", row["original_path"])
            return

        was_cancelled = row["status"] == MOVE_STATUS_CANCELLED
        await self._cache.update_move_status(
            MOVE_STATUS_COMPLETED,
            request_id=request_id,
            new_path=dest_abs or row["new_path"],
            error=None,
        )
        # The move actually happened: ensure the original path is not in the index
        await self._cache.delete_file(row["original_path"])
        stats["completed"] += 1
        _LOGGER.info(
            "Spool move completed: %s -> %s", row["original_path"], dest_abs or row["new_path"]
        )

        if was_cancelled:
            # A restore cancelled this request while the helper had already claimed
            # it. The file moved anyway, so enqueue the inverse restore.
            await self._enqueue_inverse_restore(row, dest_abs, stats)

    async def _handle_failed(self, row: dict, error: str | None, stats: dict) -> None:
        request_id = row["request_id"]
        err = error or "helper reported failure"
        if row["move_reason"] == "restore":
            await self._cache.update_move_status(
                MOVE_STATUS_FAILED, request_id=request_id, error=err
            )
            await self._release_source_move(row, MOVE_STATUS_COMPLETED)
            stats["failed"] += 1
            _LOGGER.warning("Spool restore failed for %s: %s", row["original_path"], err)
            return

        await self._cache.update_move_status(
            MOVE_STATUS_FAILED, request_id=request_id, error=err
        )
        # File never moved: bring it back into the index
        await self._scanner.scan_file(row["original_path"])
        stats["failed"] += 1
        _LOGGER.warning("Spool move failed for %s: %s", row["original_path"], err)

    async def _handle_cancelled(self, row: dict, error: str | None, stats: dict) -> None:
        if row["move_reason"] == "restore":
            await self._handle_failed(row, error or "cancelled", stats)
            return
        await self._cache.update_move_status(
            MOVE_STATUS_CANCELLED, request_id=row["request_id"], error=error
        )
        # Treat as restored so the row is no longer offered as a pending restore
        await self._cache.mark_move_restored(row["id"])
        await self._scanner.scan_file(row["original_path"])
        stats["cancelled"] += 1
        _LOGGER.info("Spool move cancelled by helper: %s", row["original_path"])

    async def _get_source_row(self, restore_row: dict) -> dict | None:
        """Resolve the junk/edit row a restore request belongs to.

        The restore request stores the exact source row id; older requests
        without one fall back to the latest un-restored row for the path.
        """
        source_id = restore_row.get("source_move_id")
        if source_id:
            return await self._cache.get_move_by_id(source_id)
        return await self._cache.find_active_move_for_original(restore_row["original_path"])

    async def _resolve_source_move(self, restore_row: dict) -> None:
        """Mark the source junk/edit move restored after a restore completes."""
        source = await self._get_source_row(restore_row)
        if source is None:
            return
        await self._cache.update_move_status(MOVE_STATUS_RESTORED, move_id=source["id"])
        await self._cache.mark_move_restored(source["id"])

    async def _release_source_move(self, restore_row: dict, status: str) -> None:
        """Return a source row waiting on a failed restore to an unrestored state."""
        source = await self._get_source_row(restore_row)
        if source is None or source["status"] != MOVE_STATUS_RESTORE_PENDING:
            return
        await self._cache.update_move_status(status, move_id=source["id"])

    async def _enqueue_inverse_restore(
        self, row: dict, current_path: str | None, stats: dict
    ) -> None:
        original_path = row["original_path"]
        source_path = current_path or row["new_path"]
        restore_request = MoveRequest(
            op=MoveOp.RESTORE,
            source_path=source_path,
            destination_path=original_path,
            request_id=uuid.uuid4().hex,
        )
        # The cancellation marked this row restored; reopen it (unrestored) so the
        # quarantine entry stays available to the restore services and tracks the
        # inverse restore that is about to be queued.
        await self._cache.reopen_move_for_restore(row["id"])
        await self._cache.record_file_move(
            original_path=original_path,
            new_path=original_path,
            reason="restore",
            request_id=restore_request.request_id,
            status=MOVE_STATUS_RESTORE_PENDING,
            source_move_id=row["id"],
        )
        result = await self._mover.move(restore_request)
        if result.status == STATUS_QUEUED:
            stats["inverse_restores"] += 1
            _LOGGER.info(
                "Queued inverse restore for cancelled move: %s -> %s",
                source_path, original_path,
            )
        else:
            await self._cache.update_move_status(
                MOVE_STATUS_FAILED,
                request_id=restore_request.request_id,
                error=result.error or result.status,
            )
            # The file is still quarantined: leave the source row completed and
            # unrestored so the user can retry the restore.
            await self._cache.update_move_status(MOVE_STATUS_COMPLETED, move_id=row["id"])
            _LOGGER.warning(
                "Inverse restore could not be queued for %s: %s",
                original_path, result.error or result.status,
            )

    # ─── cancellation (called by the restore service handlers) ───────────────

    async def async_cancel_pending_move(self, move_id: int, request_id: str) -> str:
        """Cancel a queued move if it is still pending.

        Runs under the reconciliation lock and re-reads the row, so a result the
        helper already produced is never missed while the marker is written.

        Returns:
            "cancelled"       marker written and row marked cancelled/restored
            "already_handled" the row is no longer pending (result applied, restore
                              queued, or helper already reported an outcome)
            "failed"          the cancel marker could not be written; row untouched
        """
        async with self._lock:
            row = await self._cache.get_move_by_id(move_id)
            if row is None or row["status"] != MOVE_STATUS_PENDING:
                return "already_handled"
            if not await self._mover.cancel(request_id):
                return "failed"
            await self._cache.update_move_status(MOVE_STATUS_CANCELLED, move_id=move_id)
            # Treat as restored so the row is no longer offered as a pending restore
            await self._cache.mark_move_restored(move_id)
            await self._scanner.scan_file(row["original_path"])
            _LOGGER.info(
                "Cancelled pending move for %s (file remains at original location)",
                row["original_path"],
            )
            return "cancelled"

    # ─── timeout sweep ───────────────────────────────────────────────────────

    async def _sweep_timeouts(self, stats: dict) -> None:
        cutoff = int(time.time() - float(self._pending_timeout_hours) * 3600)
        stale = await self._cache.get_stale_pending_moves(cutoff)
        for row in stale:
            if row["move_reason"] == "restore":
                await self._cache.update_move_status(
                    MOVE_STATUS_FAILED, move_id=row["id"], error="helper_timeout"
                )
                # Only the restore request timed out; the quarantined file is still
                # there, so return its source row to an unrestored state.
                await self._release_source_move(row, MOVE_STATUS_COMPLETED)
            else:
                await self._cache.update_move_status(
                    MOVE_STATUS_FAILED, move_id=row["id"], error="helper_timeout"
                )
                # File never moved: bring it back into the index
                await self._scanner.scan_file(row["original_path"])
            stats["timed_out"] += 1
            _LOGGER.warning(
                "Spool request %s timed out (%s): %s",
                row["request_id"], row["move_reason"], row["original_path"],
            )

    # ─── helper heartbeat ────────────────────────────────────────────────────

    async def _refresh_helper_state(self) -> None:
        last_seen = await self._hass.async_add_executor_job(self._read_heartbeat_mtime)
        self.helper_last_seen = last_seen
        self.helper_stale = (
            last_seen is None or (time.time() - last_seen) > HELPER_STALE_SECONDS
        )

    # ─── blocking helpers (run in executor) ──────────────────────────────────

    def _read_results(self, subdir: str) -> list[tuple[str, dict | None]]:
        directory = self._instance_root / subdir
        out: list[tuple[str, dict | None]] = []
        try:
            names = sorted(os.listdir(directory))
        except OSError:
            return out
        for name in names:
            if not name.endswith(".json"):
                continue
            try:
                with open(directory / name, encoding="utf-8") as fh:
                    data = json.load(fh)
            except (OSError, ValueError) as err:
                _LOGGER.debug("Unreadable spool result %s/%s: %s", subdir, name, err)
                out.append((name, None))
                continue
            out.append((name, data if isinstance(data, dict) else None))
        return out

    def _remove_result(self, subdir: str, filename: str) -> bool:
        path = self._instance_root / subdir / filename
        try:
            path.unlink()
            return True
        except FileNotFoundError:
            return True
        except OSError as err:
            _LOGGER.debug("Could not remove spool result %s: %s", path, err)
            return False

    def _read_heartbeat_mtime(self) -> float | None:
        path = Path(self._spool_root) / SPOOL_STATE_DIR / SPOOL_HEARTBEAT_FILE
        try:
            return os.path.getmtime(path)
        except OSError:
            return None

    def _resolve_result_path(self, rel_dest: Any) -> str | None:
        if not rel_dest or not isinstance(rel_dest, str):
            return None
        try:
            rel = validate_relative_path(rel_dest)
        except ValueError as err:
            _LOGGER.warning("Ignoring invalid dest_path in spool result: %s", err)
            return None
        return str(Path(self._base_folder) / rel)
