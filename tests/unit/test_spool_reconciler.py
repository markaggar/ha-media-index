"""Unit tests for SpoolReconciler (phase 3) using simulated helper results."""

import json
import os
import sys
import time

import pytest
import pytest_asyncio

_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

from custom_components.media_index.cache_manager import CacheManager
from custom_components.media_index.file_mover import SpoolMover
from custom_components.media_index.spool_reconciler import SpoolReconciler


class _FakeHass:
    async def async_add_executor_job(self, func, *args):
        return func(*args)


class _FakeScanner:
    def __init__(self, cache=None, promote_favorite=False):
        self.scanned = []
        self.forced = []
        self.cache = cache
        self.promote_favorite = promote_favorite
        self.pending_at_scan = []

    async def scan_file(self, file_path, force=False):
        self.scanned.append(file_path)
        self.forced.append((file_path, force))
        if self.cache is not None:
            self.pending_at_scan.append(await self.cache.has_pending_move(file_path))
        if self.promote_favorite and self.cache is not None:
            # Simulates a stale 5-star file tag that scan_file would favourite
            await self.cache.update_favorite(file_path, True)
        return True


INSTANCE = "media_test"


@pytest_asyncio.fixture
async def env(tmp_path):
    base = tmp_path / "media"
    base.mkdir()
    spool_root = tmp_path / "spool"
    spool = spool_root / INSTANCE
    for d in ("inbox", "processing", "done", "failed", "cancelled"):
        (spool / d).mkdir(parents=True)
    (spool_root / "_state").mkdir(parents=True)
    (spool_root / "_state" / "heartbeat.json").write_text(
        json.dumps({"ops": ["junk", "edit", "restore"]})
    )
    cache = CacheManager(str(tmp_path / "test.db"))
    assert await cache.async_setup()
    hass = _FakeHass()
    mover = SpoolMover(
        hass, str(base), str(spool_root), INSTANCE, cache_manager=cache, max_pending=100
    )
    scanner = _FakeScanner()
    reconciler = SpoolReconciler(
        hass, mover, cache, scanner, str(base), str(spool_root), INSTANCE,
        pending_timeout_hours=24,
    )
    yield {
        "base": base,
        "spool": spool,
        "spool_root": spool_root,
        "cache": cache,
        "mover": mover,
        "scanner": scanner,
        "reconciler": reconciler,
    }
    await cache.close()


def _file_data(path):
    return {
        "path": path,
        "filename": os.path.basename(path),
        "folder": os.path.dirname(path),
        "file_type": "image",
        "file_size": 100,
        "modified_time": "2024-01-01T00:00:00",
        "created_time": "2024-01-01T00:00:00",
    }


def _touch_file(path, content="data"):
    """Create a file on disk so reinstatement sees it present."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


def _write_result(spool, subdir, request_id, op, status, dest_path=None, error=None):
    payload = {
        "version": 1,
        "request_id": request_id,
        "op": op,
        "status": status,
        "dest_path": dest_path,
        "error": error,
        "completed_at": "2026-12-19T18:00:00Z",
        "helper_version": "1.0.0",
    }
    path = spool / subdir / f"{request_id}.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _inbox_requests(spool):
    return sorted(p.name for p in (spool / "inbox").glob("*.json"))


async def _row(env, request_id):
    return await env["cache"].get_move_by_request_id(request_id)


# â”€â”€â”€ completed / failed results â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€


class TestResultHandling:
    async def test_completed_junk_updates_row_and_index(self, env):
        base, spool, cache = env["base"], env["spool"], env["cache"]
        rid = "a" * 32
        original = str(base / "2024" / "img.jpg")
        expected = str(base / "_Junk" / "img.jpg")
        await cache.add_file(_file_data(original))
        await cache.record_file_move(
            original, expected, "junk", request_id=rid, status="pending"
        )
        await cache.delete_file(original)  # delete_media removes the DB row on enqueue

        _write_result(spool, "done", rid, "junk", "completed", dest_path="_Junk/img_1.jpg")
        stats = await env["reconciler"].reconcile_once()

        assert stats["completed"] == 1
        row = await _row(env, rid)
        assert row["status"] == "completed"
        assert row["new_path"] == str(base / "_Junk" / "img_1.jpg")
        assert row["error"] is None
        assert not (spool / "done" / f"{rid}.json").exists()
        assert await cache.get_file_by_path(original) is None

    async def test_completed_rejects_invalid_dest_path(self, env):
        base, spool, cache = env["base"], env["spool"], env["cache"]
        rid = "b" * 32
        original = str(base / "img.jpg")
        expected = str(base / "_Junk" / "img.jpg")
        await cache.record_file_move(original, expected, "junk", request_id=rid, status="pending")

        _write_result(spool, "done", rid, "junk", "completed", dest_path="../evil.jpg")
        await env["reconciler"].reconcile_once()

        row = await _row(env, rid)
        assert row["status"] == "completed"
        assert row["new_path"] == expected

    async def test_failed_junk_records_error_and_rescans(self, env):
        base, spool, cache, scanner = (
            env["base"], env["spool"], env["cache"], env["scanner"]
        )
        rid = "c" * 32
        original = str(base / "img.jpg")
        _touch_file(base / "img.jpg")
        await cache.record_file_move(
            original, str(base / "_Junk" / "img.jpg"), "junk",
            request_id=rid, status="pending",
        )

        _write_result(spool, "failed", rid, "junk", "failed", error="not_found")
        stats = await env["reconciler"].reconcile_once()

        assert stats["failed"] == 1
        row = await _row(env, rid)
        assert row["status"] == "failed"
        assert row["error"] == "not_found"
        # File is still at original location â†’ bring it back into the index
        assert scanner.scanned == [original]
        assert not (spool / "failed" / f"{rid}.json").exists()

    async def test_failed_result_in_done_dir_uses_status_field(self, env):
        base, spool, cache = env["base"], env["spool"], env["cache"]
        rid = "d" * 32
        original = str(base / "img.jpg")
        await cache.record_file_move(
            original, str(base / "_Junk" / "img.jpg"), "junk",
            request_id=rid, status="pending",
        )
        _write_result(spool, "done", rid, "junk", "failed", error="path_outside_root")
        await env["reconciler"].reconcile_once()
        row = await _row(env, rid)
        assert row["status"] == "failed"
        assert row["error"] == "path_outside_root"

    async def test_cancelled_result_marks_cancelled_and_rescans(self, env):
        base, spool, cache, scanner = (
            env["base"], env["spool"], env["cache"], env["scanner"]
        )
        rid = "e" * 32
        original = str(base / "img.jpg")
        _touch_file(base / "img.jpg")
        await cache.record_file_move(
            original, str(base / "_Junk" / "img.jpg"), "junk",
            request_id=rid, status="pending",
        )
        _write_result(spool, "done", rid, "junk", "cancelled")
        stats = await env["reconciler"].reconcile_once()

        assert stats["cancelled"] == 1
        row = await _row(env, rid)
        assert row["status"] == "cancelled"
        assert row["restored"] == 1
        assert scanner.scanned == [original]

    async def test_unknown_request_id_ignored_and_removed(self, env):
        spool = env["spool"]
        _write_result(spool, "done", "9" * 32, "junk", "completed", dest_path="_Junk/x.jpg")
        stats = await env["reconciler"].reconcile_once()
        assert stats == {
            "completed": 0, "failed": 0, "cancelled": 0, "timed_out": 0, "inverse_restores": 0,
        }
        assert not (spool / "done" / ("9" * 32 + ".json")).exists()

    async def test_malformed_result_retried_until_readable(self, env):
        base, spool, cache = env["base"], env["spool"], env["cache"]
        rid = "0" * 32
        original = str(base / "img.jpg")
        expected = str(base / "_Junk" / "img.jpg")
        await cache.record_file_move(
            original, expected, "junk", request_id=rid, status="pending"
        )
        # Simulates a partial/not-yet-flushed file over a network mount
        bad = spool / "done" / f"{rid}.json"
        bad.write_text("{not json", encoding="utf-8")
        stats = await env["reconciler"].reconcile_once()
        assert stats["completed"] == 0
        assert bad.exists()  # not deleted, will be retried

        _write_result(spool, "done", rid, "junk", "completed", dest_path="_Junk/img.jpg")
        stats = await env["reconciler"].reconcile_once()
        assert stats["completed"] == 1
        assert (await _row(env, rid))["status"] == "completed"

    async def test_duplicate_result_processing_is_idempotent(self, env):
        base, spool, cache = env["base"], env["spool"], env["cache"]
        rid = "f" * 32
        original = str(base / "img.jpg")
        expected = str(base / "_Junk" / "img.jpg")
        await cache.record_file_move(
            original, expected, "junk", request_id=rid, status="pending"
        )
        for _ in range(2):
            _write_result(spool, "done", rid, "junk", "completed", dest_path="_Junk/img.jpg")
            await env["reconciler"].reconcile_once()
        row = await _row(env, rid)
        assert row["status"] == "completed"
        assert row["new_path"] == expected


# â”€â”€â”€ timeout sweep â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€


class TestTimeoutSweep:
    async def test_stale_pending_fails_and_rescans(self, env):
        base, cache, scanner = env["base"], env["cache"], env["scanner"]
        rid = "1" * 32
        original = str(base / "img.jpg")
        _touch_file(base / "img.jpg")
        await cache.record_file_move(
            original, str(base / "_Junk" / "img.jpg"), "junk",
            request_id=rid, status="pending",
        )
        old = int(time.time()) - 48 * 3600
        await cache._db.execute(
            "UPDATE move_history SET moved_at = ?, updated_at = ? WHERE request_id = ?",
            (old, old, rid),
        )
        await cache._db.commit()
        stats = await env["reconciler"].reconcile_once()

        assert stats["timed_out"] == 1
        row = await _row(env, rid)
        assert row["status"] == "failed"
        assert row["error"] == "helper_timeout"
        assert scanner.scanned == [original]

    async def test_fresh_pending_not_timed_out(self, env):
        base, cache = env["base"], env["cache"]
        rid = "2" * 32
        _touch_file(base / "img.jpg")
        await cache.record_file_move(
            str(base / "img.jpg"), str(base / "_Junk" / "img.jpg"), "junk",
            request_id=rid, status="pending",
        )
        stats = await env["reconciler"].reconcile_once()
        assert stats["timed_out"] == 0
        assert (await _row(env, rid))["status"] == "pending"

    async def test_stale_restore_pending_unblocks_source(self, env):
        base, cache = env["base"], env["cache"]
        original = str(base / "img.jpg")
        rid = "3" * 32
        src_id = await _insert_move(cache, original, str(base / "_Junk" / "img.jpg"), "junk", "restore_pending")
        await cache.record_file_move(
            original, original, "restore", request_id=rid, status="restore_pending"
        )
        old = int(time.time()) - 48 * 3600
        await cache._db.execute(
            "UPDATE move_history SET moved_at = ?, updated_at = ? WHERE request_id = ?",
            (old, old, rid),
        )
        await cache._db.commit()
        stats = await env["reconciler"].reconcile_once()

        assert stats["timed_out"] == 1
        assert (await _row(env, rid))["status"] == "failed"
        src = await cache.find_active_move_for_original(original)
        assert src["id"] == src_id
        assert src["status"] == "completed"

    async def test_late_completion_after_timeout_reconciles(self, env):
        base, spool, cache, scanner = (
            env["base"], env["spool"], env["cache"], env["scanner"]
        )
        rid = "4" * 32
        original = str(base / "img.jpg")
        expected = str(base / "_Junk" / "img.jpg")
        _touch_file(base / "img.jpg")
        await cache.record_file_move(
            original, expected, "junk", request_id=rid, status="pending"
        )
        old = int(time.time()) - 48 * 3600
        await cache._db.execute(
            "UPDATE move_history SET moved_at = ?, updated_at = ? WHERE request_id = ?",
            (old, old, rid),
        )
        await cache._db.commit()
        await env["reconciler"].reconcile_once()
        assert (await _row(env, rid))["status"] == "failed"
        assert scanner.scanned == [original]

        # Timeout rescan brought the file back into the index; the late result
        # reports the move happened after all â†’ index entry must be removed again.
        await cache.add_file(_file_data(original))
        _write_result(spool, "done", rid, "junk", "completed", dest_path="_Junk/img.jpg")
        await env["reconciler"].reconcile_once()

        row = await _row(env, rid)
        assert row["status"] == "completed"
        assert row["error"] is None
        assert await cache.get_file_by_path(original) is None

    async def test_interrupted_reopen_after_timeout_is_retried(self, env, monkeypatch):
        """A failure between 'completed' and un-acknowledging keeps the result retryable."""
        base, spool, cache = env["base"], env["spool"], env["cache"]
        rid = "9" * 32
        original = str(base / "img.jpg")
        _touch_file(base / "img.jpg")
        await cache.record_file_move(
            original, str(base / "_Junk" / "img.jpg"), "junk", request_id=rid, status="pending"
        )
        old = int(time.time()) - 48 * 3600
        await cache._db.execute(
            "UPDATE move_history SET moved_at = ?, updated_at = ? WHERE request_id = ?",
            (old, old, rid),
        )
        await cache._db.commit()
        await env["reconciler"].reconcile_once()
        row = await _row(env, rid)
        # Timed out and reinstated: acknowledged (restored=1) but still unsettled
        assert row["status"] == "failed"
        assert row["restored"] == 1
        assert row["settled"] == 0
        await cache.add_file(_file_data(original))

        _write_result(spool, "done", rid, "junk", "completed", dest_path="_Junk/img.jpg")
        real_unrestored = cache.mark_move_unrestored
        calls = {"n": 0}

        async def flaky_unrestored(move_id):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("crash before re-open")
            return await real_unrestored(move_id)

        monkeypatch.setattr(cache, "mark_move_unrestored", flaky_unrestored)

        await env["reconciler"].reconcile_once()
        # The completion is kept and the row stays unsettled, so it is retried
        assert (spool / "done" / f"{rid}.json").exists()
        assert (await _row(env, rid))["settled"] == 0

        await env["reconciler"].reconcile_once()
        assert not (spool / "done" / f"{rid}.json").exists()
        row = await _row(env, rid)
        assert row["status"] == "completed"
        assert row["restored"] == 0
        assert row["settled"] == 1
        # The quarantined file is offered to the restore services again
        pending = [
            m for m in await cache.get_pending_restores("_Junk")
            if m["original_path"] == original
        ]
        assert [m["id"] for m in pending] == [row["id"]]


async def _insert_move(cache, original, new_path, reason, status):
    await cache.record_file_move(original, new_path, reason, status=status)
    rows = await cache._db.execute_fetchall("SELECT id FROM move_history ORDER BY id DESC LIMIT 1")
    return rows[0][0]


# â”€â”€â”€ cancel race + restore ordering â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€


class TestRestoreOrdering:
    async def test_cancel_race_enqueues_inverse_restore(self, env):
        base, spool, cache, scanner = (
            env["base"], env["spool"], env["cache"], env["scanner"]
        )
        rid = "5" * 32
        original = str(base / "img.jpg")
        junk = base / "_Junk" / "img.jpg"
        junk.parent.mkdir(parents=True)
        junk.write_text("moved by helper")

        await cache.add_file(_file_data(original))
        await cache.record_file_move(
            original, str(junk), "junk", request_id=rid, status="pending"
        )
        # User cancelled while the move was still pending (restore handler path)
        await cache.update_move_status("cancelled", request_id=rid)
        await cache.mark_move_restored(
            (await _row(env, rid))["id"]
        )
        await cache.add_file(_file_data(original))  # handler rescans original path

        _write_result(spool, "done", rid, "junk", "completed", dest_path="_Junk/img.jpg")
        stats = await env["reconciler"].reconcile_once()

        assert stats["completed"] == 1
        assert stats["inverse_restores"] == 1
        row = await _row(env, rid)
        # Reopened as unrestored and tracked as awaiting the inverse restore, so
        # the quarantined file stays available to the restore services.
        assert row["status"] == "restore_pending"
        assert row["restored"] == 0
        assert await cache.get_file_by_path(original) is None

        # Inverse restore request was written to the spool
        inbox = _inbox_requests(spool)
        assert len(inbox) == 1
        restore_payload = json.loads((spool / "inbox" / inbox[0]).read_text())
        assert restore_payload["op"] == "restore"
        assert restore_payload["path"] == "_Junk/img.jpg"
        assert restore_payload["restore_target"] == "img.jpg"
        restore_rid = restore_payload["request_id"]

        restore_row = await _row(env, restore_rid)
        assert restore_row["move_reason"] == "restore"
        assert restore_row["status"] == "restore_pending"
        assert restore_row["source_move_id"] == row["id"]

        # Helper completes the inverse restore
        _touch_file(base / "img.jpg")
        _write_result(spool, "done", restore_rid, "restore", "completed", dest_path="img.jpg")
        stats2 = await env["reconciler"].reconcile_once()

        assert stats2["completed"] == 1
        assert (await _row(env, restore_rid))["status"] == "completed"
        source = await _row(env, rid)
        assert source["status"] == "restored"
        assert source["restored"] == 1
        assert original in scanner.scanned

    async def test_restore_after_completed_move(self, env):
        base, spool, cache, scanner = (
            env["base"], env["spool"], env["cache"], env["scanner"]
        )
        rid = "6" * 32
        original = str(base / "img.jpg")
        junk = str(base / "_Junk" / "img.jpg")
        await cache.record_file_move(
            original, junk, "junk", request_id=rid, status="pending"
        )

        # 1. Helper completes the junk move
        _write_result(spool, "done", rid, "junk", "completed", dest_path="_Junk/img.jpg")
        await env["reconciler"].reconcile_once()
        row = await _row(env, rid)
        assert row["status"] == "completed"
        assert row["restored"] == 0

        # 2. Restore service enqueues a restore (simulated handler actions)
        restore_rid = "7" * 32
        await cache.record_file_move(
            original, original, "restore", request_id=restore_rid, status="restore_pending"
        )
        await cache.update_move_status("restore_pending", move_id=row["id"])

        # 3. Helper completes the restore
        _touch_file(base / "img.jpg")
        _write_result(spool, "done", restore_rid, "restore", "completed", dest_path="img.jpg")
        stats = await env["reconciler"].reconcile_once()

        assert stats["completed"] == 1
        assert (await _row(env, restore_rid))["status"] == "completed"
        source = (await cache._db.execute_fetchall(
            "SELECT restored, status FROM move_history WHERE request_id = ?", (rid,)
        ))[0]
        assert tuple(source) == (1, "restored")
        assert scanner.scanned == [original]

    async def test_restore_failure_unblocks_source(self, env):
        base, spool, cache = env["base"], env["spool"], env["cache"]
        original = str(base / "img.jpg")
        junk = str(base / "_Junk" / "img.jpg")
        await cache.record_file_move(
            original, junk, "junk", request_id="8" * 32, status="completed"
        )
        source_id = (await cache._db.execute_fetchall(
            "SELECT id FROM move_history ORDER BY id DESC LIMIT 1"
        ))[0][0]
        restore_rid = "9" * 32
        await cache.record_file_move(
            original, original, "restore", request_id=restore_rid, status="restore_pending"
        )
        await cache.update_move_status("restore_pending", move_id=source_id)

        _write_result(spool, "failed", restore_rid, "restore", "failed", error="dest_exists")
        stats = await env["reconciler"].reconcile_once()

        assert stats["failed"] == 1
        restore_row = await _row(env, restore_rid)
        assert restore_row["status"] == "failed"
        assert restore_row["error"] == "dest_exists"
        source = await cache.find_active_move_for_original(original)
        assert source["status"] == "completed"


# â”€â”€â”€ heartbeat â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€


class TestHeartbeat:
    async def test_missing_heartbeat_is_stale(self, env):
        reconciler = env["reconciler"]
        (env["spool_root"] / "_state" / "heartbeat.json").unlink()
        await reconciler.reconcile_once()
        assert reconciler.helper_last_seen is None
        assert reconciler.helper_stale is True

    async def test_recent_heartbeat_is_fresh(self, env):
        spool_root, reconciler = env["spool_root"], env["reconciler"]
        hb = spool_root / "_state" / "heartbeat.json"
        hb.write_text(json.dumps({"pid": 123, "last_run_at": "now"}), encoding="utf-8")
        await reconciler.reconcile_once()
        assert reconciler.helper_last_seen is not None
        assert reconciler.helper_stale is False

    async def test_old_heartbeat_is_stale(self, env):
        spool_root, reconciler = env["spool_root"], env["reconciler"]
        hb = spool_root / "_state" / "heartbeat.json"
        hb.write_text(json.dumps({"pid": 123}), encoding="utf-8")
        old = time.time() - 3600
        os.utime(hb, (old, old))
        await reconciler.reconcile_once()
        assert reconciler.helper_stale is True


# â”€â”€â”€ shared spool root isolation â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€


class TestSharedSpoolRoot:
    async def test_second_instance_ignores_other_instances_results(self, tmp_path):
        """Two Media Index instances sharing a spool root must not touch each other's results."""
        base = tmp_path / "media"
        base.mkdir()
        spool_root = tmp_path / "spool"
        for inst in ("inst_a", "inst_b"):
            for d in ("inbox", "done", "failed", "cancelled"):
                (spool_root / inst / d).mkdir(parents=True)
        (spool_root / "_state").mkdir(parents=True)
        (spool_root / "_state" / "heartbeat.json").write_text(
            json.dumps({"ops": ["junk", "edit", "restore"]})
        )

        hass = _FakeHass()
        cache_a = CacheManager(str(tmp_path / "a.db"))
        cache_b = CacheManager(str(tmp_path / "b.db"))
        assert await cache_a.async_setup() and await cache_b.async_setup()
        try:
            original_a = str(base / "a.jpg")
            original_b = str(base / "b.jpg")
            _touch_file(base / "a.jpg")
            _touch_file(base / "b.jpg")
            mover_a = SpoolMover(hass, str(base), str(spool_root), "inst_a", cache_manager=cache_a, max_pending=100)
            mover_b = SpoolMover(hass, str(base), str(spool_root), "inst_b", cache_manager=cache_b, max_pending=100)
            scanner_a, scanner_b = _FakeScanner(), _FakeScanner()
            rec_a = SpoolReconciler(hass, mover_a, cache_a, scanner_a, str(base), str(spool_root), "inst_a")
            rec_b = SpoolReconciler(hass, mover_b, cache_b, scanner_b, str(base), str(spool_root), "inst_b")

            rid_a = "a" * 32
            rid_b = "b" * 32
            await cache_a.record_file_move(original_a, str(base / "_Junk" / "a.jpg"), "junk", request_id=rid_a, status="pending")
            await cache_b.record_file_move(original_b, str(base / "_Junk" / "b.jpg"), "junk", request_id=rid_b, status="pending")

            # Result for instance A lands in A's done folder only
            _write_result(spool_root / "inst_a", "done", rid_a, "junk", "completed", dest_path="_Junk/a.jpg")

            # Instance B reconciler must leave A's result untouched
            stats_b = await rec_b.reconcile_once()
            assert stats_b["completed"] == 0
            assert (spool_root / "inst_a" / "done" / f"{rid_a}.json").exists()
            assert (await cache_a.get_move_by_request_id(rid_a))["status"] == "pending"

            # Instance A processes its own result
            stats_a = await rec_a.reconcile_once()
            assert stats_a["completed"] == 1
            assert (await cache_a.get_move_by_request_id(rid_a))["status"] == "completed"
            assert (await cache_b.get_move_by_request_id(rid_b))["status"] == "pending"
            assert not (spool_root / "inst_a" / "done" / f"{rid_a}.json").exists()
        finally:
            await cache_a.close()
            await cache_b.close()


# â”€â”€â”€ idempotency / cancellation / retry semantics â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€


class TestReplayAndRetry:
    async def test_replayed_junk_result_does_not_undo_restore(self, env):
        base, spool, cache, scanner = (
            env["base"], env["spool"], env["cache"], env["scanner"]
        )
        rid = "a1" * 16
        original = str(base / "img.jpg")
        junk = str(base / "_Junk" / "img.jpg")
        await cache.record_file_move(
            original, junk, "junk", request_id=rid, status="pending"
        )

        # Helper completes the junk move; result is reconciled.
        _write_result(spool, "done", rid, "junk", "completed", dest_path="_Junk/img.jpg")
        await env["reconciler"].reconcile_once()
        row = await _row(env, rid)
        assert row["status"] == "completed"

        # User restores the file (restore request queued + completed).
        restore_rid = "b2" * 16
        await cache.record_file_move(
            original, original, "restore", request_id=restore_rid,
            status="restore_pending", source_move_id=row["id"],
        )
        await cache.update_move_status("restore_pending", move_id=row["id"])
        _write_result(spool, "done", restore_rid, "restore", "completed", dest_path="img.jpg")
        await env["reconciler"].reconcile_once()
        assert (await _row(env, rid))["status"] == "restored"
        assert (await _row(env, rid))["restored"] == 1

        # The restored file is back in the index and the old junk result is
        # replayed (e.g. it could not be removed before an HA restart).
        await cache.add_file(_file_data(original))
        _write_result(spool, "done", rid, "junk", "completed", dest_path="_Junk/img.jpg")
        stats = await env["reconciler"].reconcile_once()

        assert stats["completed"] == 0
        assert (await _row(env, rid))["status"] == "restored"
        assert (await _row(env, rid))["restored"] == 1
        assert await cache.get_file_by_path(original) is not None

    async def test_replayed_restore_result_is_ignored(self, env):
        base, spool, cache, scanner = (
            env["base"], env["spool"], env["cache"], env["scanner"]
        )
        original = str(base / "img.jpg")
        source_id = await _insert_move(
            cache, original, str(base / "_Junk" / "img.jpg"), "junk", "restore_pending"
        )
        restore_rid = "c3" * 16
        _touch_file(base / "img.jpg")
        await cache.record_file_move(
            original, original, "restore", request_id=restore_rid,
            status="restore_pending", source_move_id=source_id,
        )
        _write_result(spool, "done", restore_rid, "restore", "completed", dest_path="img.jpg")
        await env["reconciler"].reconcile_once()
        assert len(scanner.scanned) == 1

        _write_result(spool, "done", restore_rid, "restore", "completed", dest_path="img.jpg")
        stats = await env["reconciler"].reconcile_once()
        assert stats["completed"] == 0
        assert len(scanner.scanned) == 1

    async def test_restore_reconciles_exact_source_row(self, env):
        """Two deletes of the same path: first completed, second failed. A restore
        of the first must not touch the newer failed row."""
        base, spool, cache = env["base"], env["spool"], env["cache"]
        original = str(base / "img.jpg")
        junk = str(base / "_Junk" / "img.jpg")
        first = await _insert_move(cache, original, junk, "junk", "completed")
        second = await _insert_move(cache, original, junk, "junk", "failed")
        restore_rid = "d4" * 16
        await cache.record_file_move(
            original, original, "restore", request_id=restore_rid,
            status="restore_pending", source_move_id=first,
        )
        await cache.update_move_status("restore_pending", move_id=first)

        _write_result(spool, "done", restore_rid, "restore", "completed", dest_path="img.jpg")
        await env["reconciler"].reconcile_once()

        assert (await cache.get_move_by_id(first))["status"] == "restored"
        assert (await cache.get_move_by_id(first))["restored"] == 1
        assert (await cache.get_move_by_id(second))["status"] == "failed"
        assert (await cache.get_move_by_id(second))["restored"] == 0

    async def test_reconcile_error_keeps_result_for_retry(self, env):
        base, spool, cache = env["base"], env["spool"], env["cache"]
        rid = "e5" * 16
        original = str(base / "img.jpg")
        await cache.record_file_move(
            original, str(base / "_Junk" / "img.jpg"), "junk", request_id=rid, status="pending"
        )
        _write_result(spool, "done", rid, "junk", "completed", dest_path="_Junk/img.jpg")

        real_lookup = cache.get_move_by_request_id
        calls = {"n": 0}

        async def flaky_lookup(request_id):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("database busy")
            return await real_lookup(request_id)

        cache.get_move_by_request_id = flaky_lookup
        try:
            stats = await env["reconciler"].reconcile_once()
            assert stats["completed"] == 0
            assert (spool / "done" / f"{rid}.json").exists()
            assert (await real_lookup(rid))["status"] == "pending"

            stats = await env["reconciler"].reconcile_once()
            assert stats["completed"] == 1
            assert not (spool / "done" / f"{rid}.json").exists()
            assert (await real_lookup(rid))["status"] == "completed"
        finally:
            cache.get_move_by_request_id = real_lookup

    async def test_failed_inverse_restore_leaves_source_restorable(self, env):
        base, spool, cache = env["base"], env["spool"], env["cache"]
        rid = "f6" * 16
        original = str(base / "img.jpg")
        junk = base / "_Junk" / "img.jpg"
        junk.parent.mkdir(parents=True)
        junk.write_text("moved by helper")
        # The inverse restore cannot be queued because the original path is occupied
        base.joinpath("img.jpg").write_text("recreated")

        await cache.record_file_move(
            original, str(junk), "junk", request_id=rid, status="pending"
        )
        await cache.update_move_status("cancelled", request_id=rid)
        await cache.mark_move_restored((await _row(env, rid))["id"])

        _write_result(spool, "done", rid, "junk", "completed", dest_path="_Junk/img.jpg")
        stats = await env["reconciler"].reconcile_once()

        assert stats["inverse_restores"] == 0
        row = await _row(env, rid)
        assert row["status"] == "completed"
        assert row["restored"] == 0
        # Still offered to the restore services
        pending = [m for m in await cache.get_pending_restores("_Junk") if m["original_path"] == original]
        assert [m["id"] for m in pending] == [row["id"]]


class TestResolveRestore:
    @staticmethod
    def _touch(path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("quarantined")
        return path

    async def test_cancels_pending_request(self, env):
        base, spool, cache, scanner = (
            env["base"], env["spool"], env["cache"], env["scanner"]
        )
        rid = "17" * 16
        original = str(base / "img.jpg")
        _touch_file(base / "img.jpg")
        await cache.record_file_move(
            original, str(base / "_Junk" / "img.jpg"), "junk", request_id=rid, status="pending"
        )
        row = await _row(env, rid)

        outcome = await env["reconciler"].async_resolve_restore(row["id"])

        assert outcome["status"] == "cancelled"
        assert outcome["original_path"] == original
        assert (spool / "cancelled" / f"{rid}.cancel").exists()
        row = await _row(env, rid)
        assert row["status"] == "cancelled"
        assert row["restored"] == 1
        # Locally cancelled only: the helper outcome is still outstanding
        assert row["settled"] == 0
        assert scanner.scanned == [original]

    async def test_queues_restore_for_completed_row(self, env):
        base, spool, cache = env["base"], env["spool"], env["cache"]
        rid = "28" * 16
        original = str(base / "img.jpg")
        junk = str(base / "_Junk" / "img.jpg")
        self._touch(base / "_Junk" / "img.jpg")
        await cache.record_file_move(
            original, junk, "junk", request_id=rid, status="pending"
        )
        _write_result(spool, "done", rid, "junk", "completed", dest_path="_Junk/img.jpg")
        await env["reconciler"].reconcile_once()
        row = await _row(env, rid)
        assert row["settled"] == 1

        outcome = await env["reconciler"].async_resolve_restore(row["id"])

        assert outcome["status"] == "queued"
        restore_rid = outcome["request_id"]
        restore_row = await _row(env, restore_rid)
        assert restore_row["move_reason"] == "restore"
        assert restore_row["source_move_id"] == row["id"]
        assert restore_row["status"] == "restore_pending"
        assert restore_row["settled"] == 0
        assert (await _row(env, rid))["status"] == "restore_pending"
        assert restore_rid + ".json" in _inbox_requests(spool)

    async def test_second_call_does_not_duplicate_restore(self, env):
        base, spool, cache = env["base"], env["spool"], env["cache"]
        rid = "29" * 16
        original = str(base / "img.jpg")
        self._touch(base / "_Junk" / "img.jpg")
        await cache.record_file_move(
            original, str(base / "_Junk" / "img.jpg"), "junk",
            request_id=rid, status="completed", settled=1,
        )
        row = await _row(env, rid)

        first = await env["reconciler"].async_resolve_restore(row["id"])
        second = await env["reconciler"].async_resolve_restore(row["id"])

        assert first["status"] == "queued" and second["status"] == "queued"
        assert len(_inbox_requests(spool)) == 1

    async def test_marker_write_failure_leaves_row_pending(self, env):
        base, cache = env["base"], env["cache"]
        rid = "39" * 16
        await cache.record_file_move(
            str(base / "img.jpg"), str(base / "_Junk" / "img.jpg"), "junk",
            request_id=rid, status="pending",
        )
        row = await _row(env, rid)

        async def failing_cancel(request_id):
            return False

        env["mover"].cancel = failing_cancel
        outcome = await env["reconciler"].async_resolve_restore(row["id"])

        assert outcome["status"] == "error"
        assert outcome["error"] == "cancel_failed"
        assert (await _row(env, rid))["status"] == "pending"
        assert (await _row(env, rid))["restored"] == 0

    async def test_uses_reconciled_path_for_restore(self, env):
        """A helper collision suffix recorded in new_path must be used, not the
        stale expected path from before reconciliation."""
        base, spool, cache = env["base"], env["spool"], env["cache"]
        rid = "4a" * 16
        original = str(base / "img.jpg")
        self._touch(base / "_Junk" / "img_1.jpg")
        await cache.record_file_move(
            original, str(base / "_Junk" / "img.jpg"), "junk", request_id=rid, status="pending"
        )
        _write_result(spool, "done", rid, "junk", "completed", dest_path="_Junk/img_1.jpg")
        await env["reconciler"].reconcile_once()
        row = await _row(env, rid)
        assert row["new_path"] == str(base / "_Junk" / "img_1.jpg")

        outcome = await env["reconciler"].async_resolve_restore(row["id"])

        assert outcome["status"] == "queued"
        assert outcome["current_path"] == str(base / "_Junk" / "img_1.jpg")
        inbox = _inbox_requests(spool)
        assert len(inbox) == 1
        payload = json.loads((spool / "inbox" / inbox[0]).read_text())
        assert payload["path"] == "_Junk/img_1.jpg"
        assert payload["restore_target"] == "img.jpg"



class TestReinstateAndRepublish:
    async def test_absent_file_is_not_reinstated(self, env):
        base, spool, cache, scanner = env["base"], env["spool"], env["cache"], env["scanner"]
        rid = "aa" * 16
        original = str(base / "img.jpg")
        # The library root is populated by other photos, so absence is definitive
        _touch_file(base / "other.jpg")
        await cache.add_file(_file_data(original))
        await cache.update_favorite(original, True)
        snapshot = await cache.get_file_snapshot(original)
        await cache.record_file_move(
            original, str(base / "_Junk" / "img.jpg"), "junk",
            request_id=rid, status="pending", snapshot_json=json.dumps(snapshot),
        )
        await cache.delete_file(original)
        _write_result(spool, "failed", rid, "junk", "failed", error="not_found")

        await env["reconciler"].reconcile_once()

        # No index row is created for a path that is not on disk
        assert await cache.get_file_by_path(original) is None
        assert scanner.scanned == []
        assert (await _row(env, rid))["settled"] == 1

    async def test_unavailable_media_root_keeps_result_for_retry(self, env, tmp_path):
        base, spool, cache = env["base"], env["spool"], env["cache"]
        rid = "ab" * 16
        original = str(base / "img.jpg")
        _touch_file(base / "img.jpg")
        await cache.record_file_move(
            original, str(base / "_Junk" / "img.jpg"), "junk", request_id=rid, status="pending"
        )
        _write_result(spool, "failed", rid, "junk", "failed", error="move_failed")

        gone = tmp_path / "media_gone"
        base.rename(gone)
        try:
            await env["reconciler"].reconcile_once()
        finally:
            gone.rename(base)
        # Absence cannot be trusted while the root is unreachable
        assert (spool / "failed" / f"{rid}.json").exists()
        assert (await _row(env, rid))["settled"] == 0

        await env["reconciler"].reconcile_once()
        assert not (spool / "failed" / f"{rid}.json").exists()
        assert (await _row(env, rid))["settled"] == 1

    async def test_reinstatement_keeps_metadata_changed_since_cancel(self, env):
        base, spool, cache = env["base"], env["spool"], env["cache"]
        rid = "ac" * 16
        original = str(base / "img.jpg")
        _touch_file(base / "img.jpg")
        await cache.add_file(_file_data(original))
        snapshot = await cache.get_file_snapshot(original)
        await cache.record_file_move(
            original, str(base / "_Junk" / "img.jpg"), "junk",
            request_id=rid, status="pending", snapshot_json=json.dumps(snapshot),
        )
        await cache.delete_file(original)
        # Local cancel reinstated the file (status cancelled); user then favourites it
        await cache.update_move_status("cancelled", request_id=rid)
        await cache.add_file(_file_data(original))
        await cache.update_favorite(original, True)
        _write_result(spool, "done", rid, "junk", "cancelled")

        await env["reconciler"].reconcile_once()

        row = await cache.get_file_by_path(original)
        assert row is not None and row["is_favorited"] == 1

    async def test_unpublished_pending_request_is_republished(self, env):
        base, spool, cache = env["base"], env["spool"], env["cache"]
        rid = "ad" * 16
        _touch_file(base / "img.jpg")
        await cache.record_file_move(
            str(base / "img.jpg"), str(base / "_Junk" / "img.jpg"), "junk",
            request_id=rid, status="pending",
        )

        await env["reconciler"].reconcile_once()

        inbox = _inbox_requests(spool)
        assert inbox == [rid + ".json"]
        payload = json.loads((spool / "inbox" / inbox[0]).read_text())
        assert payload["op"] == "junk" and payload["request_id"] == rid

        # The published request is a trace: a further pass publishes nothing new
        await env["reconciler"].reconcile_once()
        assert _inbox_requests(spool) == [rid + ".json"]

    async def test_rate_completion_does_not_override_newer_db_favorite(self, env):
        base, spool, cache = env["base"], env["spool"], env["cache"]
        rid = "b7" * 16
        original = str(base / "img.jpg")
        _touch_file(base / "img.jpg")
        await cache.add_file(_file_data(original))
        # User unfavourited after the older rating request was queued
        await cache.update_favorite(original, False)
        scanner = _FakeScanner(cache=cache, promote_favorite=True)
        env["reconciler"]._scanner = scanner
        await cache.record_file_move(
            original, original, "rate", request_id=rid, status="pending"
        )
        _write_result(spool, "done", rid, "rate", "completed")

        await env["reconciler"].reconcile_once()

        row = await cache.get_file_by_path(original)
        assert row["is_favorited"] == 0
        assert scanner.scanned == [original]

    async def test_reinstatement_preserves_db_favorite_against_stale_tag(self, env):
        base, spool, cache = env["base"], env["spool"], env["cache"]
        rid = "b8" * 16
        original = str(base / "img.jpg")
        _touch_file(base / "img.jpg")
        await cache.add_file(_file_data(original))
        snapshot = await cache.get_file_snapshot(original)
        await cache.record_file_move(
            original, str(base / "_Junk" / "img.jpg"), "junk",
            request_id=rid, status="pending", snapshot_json=json.dumps(snapshot),
        )
        await cache.delete_file(original)
        env["reconciler"]._scanner = _FakeScanner(cache=cache, promote_favorite=True)
        _write_result(spool, "failed", rid, "junk", "failed", error="move_failed")

        await env["reconciler"].reconcile_once()

        row = await cache.get_file_by_path(original)
        assert row is not None and row["is_favorited"] == 0

    async def test_restore_rescan_runs_after_releasing_reservation(self, env):
        base, spool, cache = env["base"], env["spool"], env["cache"]
        original = str(base / "img.jpg")
        junk = base / "_Junk" / "img.jpg"
        _touch_file(junk, "quarantined")
        source_id = await _insert_move(
            cache, original, str(junk), "junk", "restore_pending"
        )
        restore_rid = "b9" * 16
        await cache.record_file_move(
            original, original, "restore", request_id=restore_rid,
            status="restore_pending", source_move_id=source_id,
        )
        scanner = _FakeScanner(cache=cache)
        env["reconciler"]._scanner = scanner
        _touch_file(base / "img.jpg")
        _write_result(spool, "done", restore_rid, "restore", "completed", dest_path="img.jpg")

        await env["reconciler"].reconcile_once()

        assert scanner.scanned == [original]
        # The in-flight restore must not reserve the path during the rescan
        assert scanner.pending_at_scan == [False]

    async def test_republish_skips_when_spool_cannot_be_inspected(self, env):
        base, spool, spool_root, cache = (
            env["base"], env["spool"], env["spool_root"], env["cache"]
        )
        rid = "ba" * 16
        _touch_file(base / "img.jpg")
        await cache.record_file_move(
            str(base / "img.jpg"), str(base / "_Junk" / "img.jpg"), "junk",
            request_id=rid, status="pending",
        )
        (spool_root / "_state" / "heartbeat.json").unlink()

        await env["reconciler"].reconcile_once()

        row = await _row(env, rid)
        assert row["status"] == "pending"
        assert row["settled"] == 0
        assert _inbox_requests(spool) == []

    async def test_failed_reinstatement_is_retried_independently(self, env):
        base, cache = env["base"], env["cache"]
        rid = "bb" * 16
        original = str(base / "img.jpg")
        _touch_file(base / "img.jpg")
        await cache.add_file(_file_data(original))
        await cache.update_favorite(original, True)
        snapshot = await cache.get_file_snapshot(original)
        await cache.record_file_move(
            original, str(base / "_Junk" / "img.jpg"), "junk",
            request_id=rid, status="failed", error="helper_timeout",
            snapshot_json=json.dumps(snapshot),
        )
        await cache.delete_file(original)
        old = int(time.time()) - 600
        await cache._db.execute(
            "UPDATE move_history SET updated_at = ?, moved_at = ? WHERE request_id = ?",
            (old, old, rid),
        )
        await cache._db.commit()

        await env["reconciler"].reconcile_once()

        row = await _row(env, rid)
        assert row["restored"] == 1
        restored = await cache.get_file_by_path(original)
        assert restored is not None and restored["is_favorited"] == 1

    async def test_interrupted_inverse_restore_handoff_is_resumed(self, env):
        base, spool, cache = env["base"], env["spool"], env["cache"]
        rid = "ae" * 16
        original = str(base / "img.jpg")
        junk = base / "_Junk" / "img.jpg"
        _touch_file(junk, "moved")
        await cache.record_file_move(
            original, str(junk), "junk", request_id=rid, status="pending"
        )
        await cache.update_move_status("cancelled", request_id=rid)
        await cache.mark_move_restored((await _row(env, rid))["id"])
        _write_result(spool, "done", rid, "junk", "completed", dest_path="_Junk/img.jpg")

        real_move = env["mover"].move
        calls = {"n": 0}

        async def flaky_move(request):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("crash before publish")
            return await real_move(request)

        env["mover"].move = flaky_move

        await env["reconciler"].reconcile_once()
        # Interrupted handoff: the completion result is kept, nothing published yet
        assert (spool / "done" / f"{rid}.json").exists()
        assert _inbox_requests(spool) == []

        await env["reconciler"].reconcile_once()

        # The recorded restore request is republished (once) and the original
        # completion is settled; no duplicate request is sent.
        inbox = _inbox_requests(spool)
        assert len(inbox) == 1
        payload = json.loads((spool / "inbox" / inbox[0]).read_text())
        assert payload["op"] == "restore" and payload["path"] == "_Junk/img.jpg"
        row = await _row(env, rid)
        assert row["status"] == "restore_pending"
        assert row["settled"] == 1
        assert not (spool / "done" / f"{rid}.json").exists()


class TestSnapshotReinstateAndRateResults:
    async def test_failed_move_reinstates_snapshot_metadata(self, env):
        base, spool, cache = env["base"], env["spool"], env["cache"]
        rid = "5b" * 16
        original = str(base / "img.jpg")
        _touch_file(base / "img.jpg")
        await cache.add_file(_file_data(original))
        await cache.update_favorite(original, True)
        snapshot = await cache.get_file_snapshot(original)
        await cache.record_file_move(
            original, str(base / "_Junk" / "img.jpg"), "junk",
            request_id=rid, status="pending", snapshot_json=json.dumps(snapshot),
        )
        await cache.delete_file(original)

        _write_result(spool, "failed", rid, "junk", "failed", error="move_failed")
        await env["reconciler"].reconcile_once()

        row = await cache.get_file_by_path(original)
        assert row is not None
        assert row["is_favorited"] == 1
        assert row["rating"] == 5

    async def test_timeout_reinstates_snapshot_metadata(self, env):
        base, cache = env["base"], env["cache"]
        rid = "5c" * 16
        original = str(base / "img.jpg")
        _touch_file(base / "img.jpg")
        await cache.add_file(_file_data(original))
        await cache.update_favorite(original, True)
        snapshot = await cache.get_file_snapshot(original)
        await cache.record_file_move(
            original, str(base / "_Junk" / "img.jpg"), "junk",
            request_id=rid, status="pending", snapshot_json=json.dumps(snapshot),
        )
        await cache.delete_file(original)
        old = int(time.time()) - 48 * 3600
        await cache._db.execute(
            "UPDATE move_history SET moved_at = ?, updated_at = ? WHERE request_id = ?",
            (old, old, rid),
        )
        await cache._db.commit()

        await env["reconciler"].reconcile_once()

        row = await cache.get_file_by_path(original)
        assert row is not None and row["is_favorited"] == 1

    async def test_rate_result_completed_rescans_and_settles(self, env):
        base, spool, cache, scanner = (
            env["base"], env["spool"], env["cache"], env["scanner"]
        )
        rid = "5d" * 16
        original = str(base / "img.jpg")
        await cache.add_file(_file_data(original))
        await cache.record_file_move(
            original, original, "rate", request_id=rid, status="pending"
        )

        _write_result(spool, "done", rid, "rate", "completed")
        stats = await env["reconciler"].reconcile_once()

        assert stats["completed"] == 1
        row = await _row(env, rid)
        assert row["status"] == "completed"
        assert row["settled"] == 1
        assert scanner.scanned == [original]
        # Forced so an in-place rewrite that preserves mtime is still re-extracted
        assert scanner.forced == [(original, True)]
        # Rating writes never remove the file from the index
        assert await cache.get_file_by_path(original) is not None

    async def test_rate_result_failed_marks_settled_without_index_change(self, env):
        base, spool, cache, scanner = (
            env["base"], env["spool"], env["cache"], env["scanner"]
        )
        rid = "5e" * 16
        original = str(base / "img.jpg")
        await cache.add_file(_file_data(original))
        await cache.record_file_move(
            original, original, "rate", request_id=rid, status="pending"
        )

        _write_result(spool, "failed", rid, "rate", "failed", error="rating_tool_unavailable")
        stats = await env["reconciler"].reconcile_once()

        assert stats["failed"] == 1
        row = await _row(env, rid)
        assert row["status"] == "failed"
        assert row["error"] == "rating_tool_unavailable"
        assert row["settled"] == 1
        assert scanner.scanned == []
        assert await cache.get_file_by_path(original) is not None

    async def test_settled_not_set_when_side_effect_fails(self, env):
        """A DB error mid-reconciliation keeps the result retryable."""
        base, spool, cache = env["base"], env["spool"], env["cache"]
        rid = "5f" * 16
        original = str(base / "img.jpg")
        await cache.record_file_move(
            original, str(base / "_Junk" / "img.jpg"), "junk", request_id=rid, status="pending"
        )
        _write_result(spool, "done", rid, "junk", "completed", dest_path="_Junk/img.jpg")

        real_delete = cache.delete_file
        calls = {"n": 0}

        async def flaky_delete(path):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("database busy")
            return await real_delete(path)

        cache.delete_file = flaky_delete
        try:
            stats = await env["reconciler"].reconcile_once()
            assert stats["completed"] == 0
            assert (spool / "done" / f"{rid}.json").exists()
            row = await _row(env, rid)
            assert row["settled"] == 0
            assert row["status"] == "pending"

            stats = await env["reconciler"].reconcile_once()
            assert stats["completed"] == 1
            row = await _row(env, rid)
            assert row["status"] == "completed"
            assert row["settled"] == 1
            assert not (spool / "done" / f"{rid}.json").exists()
        finally:
            cache.delete_file = real_delete
