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
    SPOOL_INBOX_DIR,
    SPOOL_PROCESSING_DIR,
    SPOOL_STATE_DIR,
    STATUS_DESTINATION_EXISTS,
    STATUS_NOT_FOUND,
    STATUS_QUEUED,
    validate_relative_path,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

# Helper heartbeat older than this is considered stale
HELPER_STALE_SECONDS = 300


async def _probe_path(file_path: str, media_root: str | None) -> str:
    """Return 'present', 'absent', or 'unavailable' (media root not reachable).

    A missing file only counts as absent when the media root looks like a
    populated library: an unmounted share can leave an empty mountpoint
    directory behind, where `isdir` alone proves nothing.
    """

    def _probe() -> str:
        if os.path.isfile(file_path):
            return "present"
        if media_root:
            if not os.path.isdir(media_root):
                return "unavailable"
            try:
                with os.scandir(media_root) as entries:
                    if not any(True for _ in entries):
                        return "unavailable"
            except OSError:
                return "unavailable"
        return "absent"

    return await asyncio.to_thread(_probe)


async def reinstate_indexed_file(
    cache: Any,
    scanner: Any,
    file_path: str,
    snapshot_json: Any,
    media_root: str | None = None,
) -> bool:
    """Put a file that never left (or returned to) its original path back in the index.

    - Nothing is indexed for a path that is missing on disk; when the media root
      itself is unreachable absence cannot be trusted, so RuntimeError is raised
      and the caller keeps its result for retry.
    - The DB snapshot removed at enqueue time (favorites, ratings, burst data) is
      only restored when the file is not already indexed, so a repeated
      reinstatement cannot revert edits made since. Snapshot parse errors fall
      back to the scan; database errors propagate (retry) instead of being
      swallowed into a scan that would recreate the row without that metadata.
    - The scan is forced because a restored snapshot carries the old modification
      time, which would otherwise make scan_file skip extraction. The saved
      database favourite is authoritative and is re-applied afterwards: a forced
      re-extraction must not resurrect a stale 5-star file tag (e.g. an
      unfavourite stored only in the database while the helper had no ExifTool).
    """
    probe = await _probe_path(file_path, media_root)
    if probe == "unavailable":
        raise RuntimeError(
            "media root %s is unavailable; cannot reinstate %s" % (media_root, file_path)
        )
    if probe == "absent":
        _LOGGER.warning("Not reinstating %s: file is not present on disk", file_path)
        return False
    snapshot = None
    if snapshot_json:
        try:
            snapshot = (
                json.loads(snapshot_json) if isinstance(snapshot_json, str) else snapshot_json
            )
        except (TypeError, ValueError) as err:
            _LOGGER.warning("Malformed DB snapshot for %s (%s); relying on scan", file_path, err)
    if snapshot is not None and await cache.get_file_by_path(file_path) is None:
        await cache.restore_file_snapshot(snapshot)
    before = await cache.get_file_by_path(file_path)
    prior_favorite = None if before is None else bool(before.get("is_favorited"))
    indexed = await scanner.scan_file(file_path, force=True)
    after = await cache.get_file_by_path(file_path)
    if after is None and not indexed:
        if await _probe_path(file_path, media_root) == "absent":
            return False
        raise RuntimeError("scan of %s did not index the file" % file_path)
    if (
        prior_favorite is not None
        and after is not None
        and bool(after.get("is_favorited")) != prior_favorite
    ):
        await cache.update_favorite(file_path, prior_favorite)
    return True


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
        # Serialises result reconciliation, timeout sweeping, cancellation and
        # complete service operations (reserve -> delete -> publish, rating
        # supersede, options re-check) so nothing observes a half-applied state.
        # The mover's operation lock is shared with the service handlers.
        self._lock = getattr(mover, "operation_lock", None) or asyncio.Lock()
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

        async with self._lock:
            await self._republish_unpublished()

        for subdir, default_status in (
            (SPOOL_DONE_DIR, MOVE_STATUS_COMPLETED),
            (SPOOL_FAILED_DIR, MOVE_STATUS_FAILED),
        ):
            entries = await self._hass.async_add_executor_job(
                self._read_results, subdir, self._ignored_result_files
            )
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

    # ─── unpublished request replay ──────────────────────────────────────────

    def _request_trace_exists(self, request_id: str) -> bool | None:
        """True/False when the spool can be inspected, None when it cannot.

        None (share not mounted, helper never ran) must never be read as "no
        trace": a published request would look unpublished and be re-sent.
        """
        root = Path(self._spool_root)
        if not root.is_dir() or not (root / SPOOL_STATE_DIR / SPOOL_HEARTBEAT_FILE).is_file():
            return None
        for subdir in (
            SPOOL_INBOX_DIR, SPOOL_PROCESSING_DIR, SPOOL_DONE_DIR, SPOOL_FAILED_DIR,
        ):
            if (self._instance_root / subdir / f"{request_id}.json").exists():
                return True
        return False

    async def _republish_unpublished(self) -> None:
        """Re-publish requests whose publication was interrupted.

        A crash between recording the pending row (and removing the file from
        the index) and writing the request leaves a row with no spool file. When
        the spool can be inspected and no trace of the request exists, it is
        published again under the same request id (idempotent when it was in
        fact written). An unsuccessful replay leaves the row pending and
        unsettled for retry and the normal timeout sweep.
        """
        try:
            pending = await self._cache.get_pending_requests()
        except Exception as err:  # noqa: BLE001 - keep the pass alive
            _LOGGER.debug("Could not read pending requests for republication: %s", err)
            return
        for row in pending:
            request_id = row["request_id"]
            reason = row["move_reason"]
            try:
                trace = await self._hass.async_add_executor_job(
                    self._request_trace_exists, request_id
                )
                if trace is not False:
                    continue
                if reason == "restore":
                    source_id = row.get("source_move_id")
                    source = (
                        await self._cache.get_move_by_id(source_id) if source_id else None
                    )
                    if source is None:
                        continue
                    request = MoveRequest(
                        op=MoveOp.RESTORE,
                        source_path=source["new_path"],
                        destination_path=row["original_path"],
                        request_id=request_id,
                    )
                elif reason == "rate":
                    if row.get("rating") is None:
                        continue
                    request = MoveRequest(
                        op=MoveOp.RATE,
                        source_path=row["original_path"],
                        request_id=request_id,
                        rating=row["rating"],
                    )
                elif reason in ("junk", "edit"):
                    request = MoveRequest(
                        op=MoveOp.JUNK if reason == "junk" else MoveOp.EDIT,
                        source_path=row["original_path"],
                        request_id=request_id,
                    )
                else:
                    continue
                result = await self._mover.move(request)
            except Exception as err:  # noqa: BLE001 - retried on the next pass
                _LOGGER.warning("Could not republish request %s: %s", request_id, err)
                continue
            if result.status == STATUS_QUEUED:
                _LOGGER.info(
                    "Republished %s request %s for %s",
                    reason, request_id, row["original_path"],
                )
            else:
                # Leave the row pending/unsettled: the helper may still have the
                # request, and the timeout sweep provides the final outcome.
                _LOGGER.warning(
                    "Could not republish %s request %s for %s: %s (will retry)",
                    reason, request_id, row["original_path"], result.error or result.status,
                )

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
                "Ignoring replayed result for %s: row already settled", request_id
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
        """True when this result was already fully applied.

        'settled' is only set after every side effect of a result has been
        committed, so an interrupted reconciliation (crash, reload, DB error)
        leaves settled=0 and the retained result is processed again on retry.
        """
        return bool(row.get("settled"))

    async def _handle_completed(self, row: dict, data: dict, stats: dict) -> None:
        request_id = row["request_id"]
        dest_abs = self._resolve_result_path(data.get("dest_path"))
        reason = row["move_reason"]

        if reason == "restore":
            source = await self._resolve_source_move(row)
            # Record completion (still unsettled, so a crash is retried) before
            # reinstating: the in-flight restore row would otherwise keep the
            # original path reserved and skip the reinstatement scan.
            await self._cache.update_move_status(
                MOVE_STATUS_COMPLETED,
                request_id=request_id,
                new_path=dest_abs or row["original_path"],
                error=None,
                settled=False,
            )
            await self._reinstate_restored_file(row, source)
            await self._cache.mark_move_settled(request_id=request_id)
            stats["completed"] += 1
            _LOGGER.info("Spool restore completed: %s", row["original_path"])
            return

        if reason == "rate":
            # The rating was rewritten in place; force re-extraction so the index
            # row reflects the file even if its mtime was preserved. The database
            # favourite is authoritative (updated synchronously when the user
            # rated): re-apply it so an older completion's scan cannot resurrect a
            # superseded favourite from the file tag.
            existing = await self._cache.get_file_by_path(row["original_path"])
            prior_favorite = None if existing is None else bool(existing.get("is_favorited"))
            await self._scanner.scan_file(row["original_path"], force=True)
            if (
                prior_favorite is not None
                and await self._cache.get_file_by_path(row["original_path"]) is not None
            ):
                await self._cache.update_favorite(row["original_path"], prior_favorite)
            await self._cache.update_move_status(
                MOVE_STATUS_COMPLETED, request_id=request_id, error=None, settled=True
            )
            stats["completed"] += 1
            _LOGGER.info("Spool rating write completed: %s", row["original_path"])
            return

        if row["status"] == MOVE_STATUS_RESTORE_PENDING:
            # A completion whose inverse-restore handoff was interrupted: finish
            # handing off (idempotent) before settling the original result.
            await self._enqueue_inverse_restore(row, dest_abs, stats)
            await self._cache.mark_move_settled(move_id=row["id"])
            return

        was_cancelled = row["status"] == MOVE_STATUS_CANCELLED
        # The move actually happened: ensure the original path is not in the index
        await self._cache.delete_file(row["original_path"])
        if was_cancelled:
            # A restore cancelled this request while the helper had already claimed
            # it. The file moved anyway, so hand off to an inverse restore. The row
            # keeps its 'cancelled' status until the restore is recorded and
            # published, so a replay still recognises the cancellation.
            await self._enqueue_inverse_restore(row, dest_abs, stats)
            await self._cache.mark_move_settled(move_id=row["id"])
        else:
            # Record completion (still unsettled, so a crash is retried) before the
            # side effects, and settle only once they are committed: an
            # interrupted re-open would otherwise leave the row acknowledged
            # (restored=1) while the file sits in quarantine.
            await self._cache.update_move_status(
                MOVE_STATUS_COMPLETED,
                request_id=request_id,
                new_path=dest_abs or row["new_path"],
                error=None,
                settled=False,
            )
            if row["restored"]:
                # Late completion of a move whose earlier failure was already
                # acknowledged: the file really is in quarantine now, so offer it
                # for restore again.
                await self._cache.mark_move_unrestored(row["id"])
            await self._cache.mark_move_settled(request_id=request_id)
        stats["completed"] += 1
        _LOGGER.info(
            "Spool move completed: %s -> %s", row["original_path"], dest_abs or row["new_path"]
        )

    async def _handle_failed(self, row: dict, error: str | None, stats: dict) -> None:
        request_id = row["request_id"]
        err = error or "helper reported failure"
        reason = row["move_reason"]
        if reason == "restore":
            await self._release_source_move(row, MOVE_STATUS_COMPLETED)
            await self._cache.update_move_status(
                MOVE_STATUS_FAILED, request_id=request_id, error=err, settled=True
            )
            stats["failed"] += 1
            _LOGGER.warning("Spool restore failed for %s: %s", row["original_path"], err)
            return

        if reason == "rate":
            await self._cache.update_move_status(
                MOVE_STATUS_FAILED, request_id=request_id, error=err, settled=True
            )
            stats["failed"] += 1
            _LOGGER.warning("Spool rating write failed for %s: %s", row["original_path"], err)
            return

        # Mark the request failed first (releasing the pending-path reservation so
        # the scan is not skipped) and settle only after reinstatement succeeds, so
        # an interrupted recovery is retried.
        await self._cache.update_move_status(
            MOVE_STATUS_FAILED, request_id=request_id, error=err, settled=False
        )
        await reinstate_indexed_file(
            self._cache, self._scanner, row["original_path"], row.get("snapshot_json"),
            media_root=self._base_folder,
        )
        # Acknowledge the failed move: the file is back in the index, nothing is
        # left to restore, and failed_moves stops counting it. `settled` stays 0
        # so a late helper result can still reconcile.
        await self._cache.mark_move_restored(row["id"])
        await self._cache.mark_move_settled(request_id=request_id)
        stats["failed"] += 1
        _LOGGER.warning("Spool move failed for %s: %s", row["original_path"], err)

    async def _handle_cancelled(self, row: dict, error: str | None, stats: dict) -> None:
        if row["move_reason"] == "restore":
            await self._handle_failed(row, error or "cancelled", stats)
            return
        if row["move_reason"] == "rate":
            await self._cache.update_move_status(
                MOVE_STATUS_CANCELLED,
                request_id=row["request_id"],
                error=error,
                settled=True,
            )
            stats["cancelled"] += 1
            _LOGGER.info("Spool rating write cancelled by helper: %s", row["original_path"])
            return
        # Treat as restored so the row is no longer offered as a pending restore,
        # and mark the request cancelled first so the pending-path reservation is
        # released before the reinstatement scan runs.
        await self._cache.mark_move_restored(row["id"])
        await self._cache.update_move_status(
            MOVE_STATUS_CANCELLED,
            request_id=row["request_id"],
            error=error,
            settled=False,
        )
        await reinstate_indexed_file(
            self._cache, self._scanner, row["original_path"], row.get("snapshot_json"),
            media_root=self._base_folder,
        )
        await self._cache.mark_move_settled(request_id=row["request_id"])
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

    async def _resolve_source_move(self, restore_row: dict) -> dict | None:
        """Mark the source junk/edit move restored after a restore completes."""
        source = await self._get_source_row(restore_row)
        if source is None:
            return None
        await self._cache.update_move_status(MOVE_STATUS_RESTORED, move_id=source["id"])
        await self._cache.mark_move_restored(source["id"])
        return source

    async def _reinstate_restored_file(self, restore_row: dict, source: dict | None) -> None:
        """Re-index a restored file, restoring DB-only metadata from its snapshot."""
        await reinstate_indexed_file(
            self._cache,
            self._scanner,
            restore_row["original_path"],
            source.get("snapshot_json") if source else None,
            media_root=self._base_folder,
        )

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
        # Reuse a restore request recorded by an earlier attempt so a crash between
        # recording and publishing republishes the same request instead of creating
        # a duplicate.
        existing = await self._cache.find_restore_request_for_source(row["id"])
        reusable = (
            existing is not None
            and existing["status"] == MOVE_STATUS_RESTORE_PENDING
            and existing.get("request_id")
        )
        # Reopen the source row with the helper's real destination first, so a
        # restart before the publish republishes the restore from the correct
        # (possibly suffixed) quarantine path.
        await self._cache.reopen_move_for_restore(row["id"], new_path=source_path)
        if reusable:
            trace = await self._hass.async_add_executor_job(
                self._request_trace_exists, existing["request_id"]
            )
            if trace is not False:
                # Already published (in flight, or its result awaits
                # reconciliation) or the spool cannot be inspected: leave it to
                # reconciliation instead of resubmitting a request whose file
                # may already be back.
                return
        restore_request = MoveRequest(
            op=MoveOp.RESTORE,
            source_path=source_path,
            destination_path=original_path,
            request_id=existing["request_id"] if reusable else uuid.uuid4().hex,
        )
        if not reusable:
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
                settled=True,
            )
            # The file is still quarantined: leave the source row completed and
            # unrestored so the user can retry the restore.
            await self._cache.update_move_status(MOVE_STATUS_COMPLETED, move_id=row["id"])
            _LOGGER.warning(
                "Inverse restore could not be queued for %s: %s",
                original_path, result.error or result.status,
            )

    # ─── restore service support (called by the service handlers) ────────────

    async def async_resolve_restore(self, move_id: int) -> dict:
        """Cancel a pending move or queue its restore, atomically.

        Runs under the reconciliation lock: the source row is re-read, cancelled
        or claimed, and the restore request is recorded and published without a
        concurrent reconciliation or second restore call interleaving. The
        result carries the fresh paths from the row.

        Returns a dict with ``original_path``, ``current_path`` and ``status``
        (``queued``/``cancelled``/``restored``/``failed``/``not_found``/
        ``destination_exists``/``error``), plus ``request_id`` or ``error``.
        """
        async with self._lock:
            row = await self._cache.get_move_by_id(move_id)
            if row is None:
                return {"status": "not_found"}
            base = {
                "original_path": row["original_path"],
                "current_path": row["new_path"],
            }
            if row["status"] == MOVE_STATUS_PENDING:
                if not row.get("request_id"):
                    return {**base, "status": "failed"}
                if not await self._mover.cancel(row["request_id"]):
                    return {**base, "status": "error", "error": "cancel_failed"}
                await self._cache.update_move_status(MOVE_STATUS_CANCELLED, move_id=move_id)
                # Treat as restored so the row is no longer offered as pending restore
                await self._cache.mark_move_restored(move_id)
                try:
                    await reinstate_indexed_file(
                        self._cache, self._scanner, row["original_path"],
                        row.get("snapshot_json"), media_root=self._base_folder,
                    )
                except Exception as err:  # noqa: BLE001 - a scan/watcher will re-add it
                    _LOGGER.error(
                        "Could not reinstate %s after cancelling: %s",
                        row["original_path"], err,
                    )
                _LOGGER.info(
                    "Cancelled pending move for %s (file remains at original location)",
                    row["original_path"],
                )
                return {**base, "status": "cancelled"}
            if row["restored"] or row["status"] in (
                MOVE_STATUS_CANCELLED, MOVE_STATUS_RESTORED
            ):
                return {**base, "status": "cancelled"}
            if row["status"] == MOVE_STATUS_RESTORE_PENDING:
                return {**base, "status": "queued"}
            if row["status"] == MOVE_STATUS_FAILED:
                return {**base, "status": "failed"}

            previous_status = row["status"] or MOVE_STATUS_COMPLETED
            restore_request = MoveRequest(
                op=MoveOp.RESTORE,
                source_path=row["new_path"],
                destination_path=row["original_path"],
                request_id=uuid.uuid4().hex,
            )
            # Claim and record in one transaction so a crash cannot leave the
            # source row waiting on a restore request that was never recorded.
            if not await self._cache.claim_move_and_record_restore(
                move_id, row["original_path"], restore_request.request_id
            ):
                return {**base, "status": "queued"}
            result = await self._mover.move(restore_request)
            if result.status == STATUS_QUEUED:
                return {**base, "status": "queued", "request_id": restore_request.request_id}
            # Roll the claim back so the quarantined file can be retried
            await self._cache.update_move_status(
                MOVE_STATUS_FAILED,
                request_id=restore_request.request_id,
                error=result.error or result.status,
                settled=True,
            )
            await self._cache.release_restore_claim(move_id, previous_status)
            if result.status == STATUS_NOT_FOUND:
                _LOGGER.warning("File not found at %s, skipping restore", row["new_path"])
                return {**base, "status": "not_found"}
            if result.status == STATUS_DESTINATION_EXISTS:
                _LOGGER.warning(
                    "Destination %s already exists, skipping restore", row["original_path"]
                )
                return {**base, "status": "destination_exists"}
            return {**base, "status": "error", "error": result.error or result.status}

    # ─── timeout sweep ───────────────────────────────────────────────────────

    async def _sweep_timeouts(self, stats: dict) -> None:
        cutoff = int(time.time() - float(self._pending_timeout_hours) * 3600)
        stale = await self._cache.get_stale_pending_moves(cutoff)
        for row in stale:
            reason = row["move_reason"]
            if reason == "restore":
                # Only the restore request timed out; the quarantined file is still
                # there, so return its source row to an unrestored state first — an
                # interruption before that leaves the request to be swept again
                # instead of a source row stuck in restore_pending.
                await self._release_source_move(row, MOVE_STATUS_COMPLETED)
                await self._cache.update_move_status(
                    MOVE_STATUS_FAILED, move_id=row["id"], error="helper_timeout"
                )
            elif reason == "rate":
                # Rating writes never move files; nothing to reinstate
                await self._cache.update_move_status(
                    MOVE_STATUS_FAILED, move_id=row["id"], error="helper_timeout"
                )
            else:
                # Mark the timeout first so the pending-path reservation is
                # released, then bring the file back into the index (snapshot + scan).
                await self._cache.update_move_status(
                    MOVE_STATUS_FAILED, move_id=row["id"], error="helper_timeout"
                )
                try:
                    await reinstate_indexed_file(
                        self._cache, self._scanner, row["original_path"],
                        row.get("snapshot_json"), media_root=self._base_folder,
                    )
                except Exception as err:  # noqa: BLE001 - retried below when the share returns
                    _LOGGER.error(
                        "Could not reinstate %s after timeout (will retry): %s",
                        row["original_path"], err,
                    )
                else:
                    # Nothing left to restore: acknowledge so failed_moves stops
                    # counting it (settled stays 0 for a late helper result).
                    await self._cache.mark_move_restored(row["id"])
            stats["timed_out"] += 1
            _LOGGER.warning(
                "Spool request %s timed out (%s): %s",
                row["request_id"], reason, row["original_path"],
            )

        # Retry reinstatement of earlier failures independently of the helper
        # outcome (e.g. the media share was unavailable when the failure arrived).
        retry_before = int(time.time() - 300)
        for row in await self._cache.get_failed_unreinstated_moves(retry_before):
            try:
                await reinstate_indexed_file(
                    self._cache, self._scanner, row["original_path"],
                    row.get("snapshot_json"), media_root=self._base_folder,
                )
            except Exception as err:  # noqa: BLE001 - retried on the next pass
                _LOGGER.debug(
                    "Reinstatement of %s still failing: %s", row["original_path"], err
                )
                continue
            await self._cache.mark_move_restored(row["id"])
            _LOGGER.info("Reinstated %s after an earlier failure", row["original_path"])

    # ─── helper heartbeat ────────────────────────────────────────────────────

    async def _refresh_helper_state(self) -> None:
        last_seen = await self._hass.async_add_executor_job(self._read_heartbeat_mtime)
        self.helper_last_seen = last_seen
        self.helper_stale = (
            last_seen is None or (time.time() - last_seen) > HELPER_STALE_SECONDS
        )

    # ─── blocking helpers (run in executor) ──────────────────────────────────

    def _read_results(
        self, subdir: str, ignored: set[str] | None = None
    ) -> list[tuple[str, dict | None]]:
        directory = self._instance_root / subdir
        out: list[tuple[str, dict | None]] = []
        try:
            names = sorted(os.listdir(directory))
        except OSError:
            return out
        ignored = ignored or set()
        for name in names:
            if not name.endswith(".json") or name in ignored:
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
