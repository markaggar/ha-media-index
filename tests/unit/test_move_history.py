"""Unit tests for move_history spool support in CacheManager."""

import importlib.util
import os
import sqlite3
import time

import pytest
import pytest_asyncio


def _load(name):
    path = os.path.join(
        os.path.dirname(__file__), "..", "..", "custom_components", "media_index", f"{name}.py"
    )
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_cm = _load("cache_manager")
CacheManager = _cm.CacheManager
MOVE_STATUS_CANCELLED = _cm.MOVE_STATUS_CANCELLED
MOVE_STATUS_COMPLETED = _cm.MOVE_STATUS_COMPLETED
MOVE_STATUS_FAILED = _cm.MOVE_STATUS_FAILED
MOVE_STATUS_PENDING = _cm.MOVE_STATUS_PENDING
MOVE_STATUS_RESTORE_PENDING = _cm.MOVE_STATUS_RESTORE_PENDING


@pytest_asyncio.fixture
async def cache(tmp_path):
    db_path = str(tmp_path / "test.db")
    mgr = CacheManager(db_path)
    assert await mgr.async_setup()
    yield mgr
    await mgr.close()


async def _rows(cache, sql, params=()):
    async with cache._db.execute(sql, params) as cur:
        return [tuple(r) for r in await cur.fetchall()]


# ─── schema / migration ──────────────────────────────────────────────────────


class TestMigration:
    async def test_new_db_has_move_history_columns(self, cache):
        cols = {r[1] for r in await _rows(cache, "PRAGMA table_info(move_history)")}
        assert {"request_id", "status", "error", "updated_at", "source_move_id"} <= cols

    async def test_legacy_db_migrates_and_marks_existing_rows_completed(self, tmp_path):
        db_path = tmp_path / "legacy.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            """CREATE TABLE move_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                original_path TEXT NOT NULL,
                new_path TEXT NOT NULL,
                moved_at INTEGER NOT NULL,
                move_reason TEXT,
                restored INTEGER DEFAULT 0,
                restored_at INTEGER
            )"""
        )
        conn.execute(
            "INSERT INTO move_history (original_path, new_path, moved_at, move_reason) "
            "VALUES ('/media/a.jpg', '/media/_Junk/a.jpg', 1, 'junk')"
        )
        conn.commit()
        conn.close()

        mgr = CacheManager(str(db_path))
        assert await mgr.async_setup()
        try:
            cols = {r[1] for r in await _rows(mgr, "PRAGMA table_info(move_history)")}
            assert {"request_id", "status", "error", "updated_at", "source_move_id"} <= cols
            rows = await _rows(mgr, "SELECT status, request_id FROM move_history")
            assert rows == [("completed", None)]
            # migration is idempotent
            assert await mgr.async_setup()
        finally:
            await mgr.close()


# ─── record / pending helpers ────────────────────────────────────────────────


class TestPendingMoves:
    async def test_pending_move_paths_and_count(self, cache):
        await cache.record_file_move(
            "/media/a.jpg", "/media/_Junk/a.jpg", "junk",
            request_id="1" * 32, status=MOVE_STATUS_PENDING,
        )
        await cache.record_file_move(
            "/media/b.jpg", "/media/_Junk/b.jpg", "junk",
            request_id="2" * 32, status=MOVE_STATUS_COMPLETED,
        )
        assert await cache.get_pending_move_paths() == {"/media/a.jpg"}
        assert await cache.count_pending_moves() == 1

    async def test_update_move_status_by_request_id_updates_path_and_error(self, cache):
        await cache.record_file_move(
            "/media/a.jpg", "/media/_Junk/a.jpg", "junk",
            request_id="1" * 32, status=MOVE_STATUS_PENDING,
        )
        assert await cache.update_move_status(
            MOVE_STATUS_FAILED, request_id="1" * 32,
            new_path="/media/_Junk/a_1.jpg", error="not_found",
        )
        row = (await _rows(cache, "SELECT status, new_path, error FROM move_history"))[0]
        assert row == ("failed", "/media/_Junk/a_1.jpg", "not_found")

        # error omitted -> unchanged; error=None -> cleared
        await cache.update_move_status(MOVE_STATUS_COMPLETED, request_id="1" * 32)
        assert (await _rows(cache, "SELECT error FROM move_history"))[0][0] == "not_found"
        await cache.update_move_status(MOVE_STATUS_COMPLETED, request_id="1" * 32, error=None)
        assert (await _rows(cache, "SELECT error FROM move_history"))[0][0] is None

    async def test_update_move_status_by_move_id(self, cache):
        await cache.record_file_move("/media/a.jpg", "/media/_Junk/a.jpg", "junk")
        move_id = (await _rows(cache, "SELECT id FROM move_history"))[0][0]
        assert await cache.update_move_status(MOVE_STATUS_CANCELLED, move_id=move_id)
        assert (await _rows(cache, "SELECT status FROM move_history"))[0][0] == "cancelled"

    async def test_update_move_status_unknown_request_returns_false(self, cache):
        assert not await cache.update_move_status(MOVE_STATUS_FAILED, request_id="deadbeef")

    async def test_update_move_status_requires_target(self, cache):
        with pytest.raises(ValueError):
            await cache.update_move_status(MOVE_STATUS_FAILED)


# ─── get_pending_restores filtering ──────────────────────────────────────────


class TestPendingRestores:
    async def test_filters_restore_pending_cancelled_failed_and_restore_rows(self, cache):
        await cache.record_file_move(
            "/media/a.jpg", "/media/_Junk/a.jpg", "junk",
            request_id="1" * 32, status=MOVE_STATUS_PENDING,
        )
        await cache.record_file_move(
            "/media/b.jpg", "/media/_Junk/b.jpg", "junk",
            request_id="2" * 32, status=MOVE_STATUS_COMPLETED,
        )
        await cache.record_file_move(
            "/media/c.jpg", "/media/_Junk/c.jpg", "junk",
            request_id="3" * 32, status=MOVE_STATUS_FAILED, error="x",
        )
        await cache.record_file_move(
            "/media/d.jpg", "/media/_Junk/d.jpg", "junk",
            request_id="4" * 32, status=MOVE_STATUS_CANCELLED,
        )
        await cache.record_file_move(
            "/media/e.jpg", "/media/_Junk/e.jpg", "junk",
            request_id="5" * 32, status=MOVE_STATUS_RESTORE_PENDING,
        )
        await cache.record_file_move(
            "/media/b.jpg", "/media/b.jpg", "restore",
            request_id="6" * 32, status=MOVE_STATUS_RESTORE_PENDING,
        )
        await cache.record_file_move(
            "/media/f.jpg", "/media/_Edit/f.jpg", "edit",
        )

        junk_restores = await cache.get_pending_restores("_Junk")
        assert [m["original_path"] for m in junk_restores] == ["/media/a.jpg", "/media/b.jpg"]
        # New fields are returned for the service handlers
        assert junk_restores[0]["request_id"] == "1" * 32
        assert junk_restores[0]["status"] == "pending"

        edit_restores = await cache.get_pending_restores("_Edit")
        assert [m["original_path"] for m in edit_restores] == ["/media/f.jpg"]

    async def test_count_failed_moves_excludes_restore_rows(self, cache):
        await cache.record_file_move(
            "/media/a.jpg", "/media/_Junk/a.jpg", "junk",
            request_id="1" * 32, status=MOVE_STATUS_FAILED,
        )
        await cache.record_file_move(
            "/media/b.jpg", "/media/b.jpg", "restore",
            request_id="2" * 32, status=MOVE_STATUS_FAILED,
        )
        assert await cache.count_failed_moves() == 1

    async def test_restored_rows_excluded(self, cache):
        await cache.record_file_move("/media/a.jpg", "/media/_Junk/a.jpg", "junk")
        move_id = (await _rows(cache, "SELECT id FROM move_history"))[0][0]
        await cache.mark_move_restored(move_id)
        assert await cache.get_pending_restores("_Junk") == []


# ─── pending counts / sweep scope / restore source tracking ──────────────────


class TestPendingCountsAndSweep:
    async def test_count_pending_moves_includes_restore_requests(self, cache):
        source_id = await _insert(cache, "/media/a.jpg", "/media/_Junk/a.jpg", "junk", "restore_pending")
        await cache.record_file_move(
            "/media/a.jpg", "/media/a.jpg", "restore",
            request_id="1" * 32, status=MOVE_STATUS_RESTORE_PENDING,
            source_move_id=source_id,
        )
        await cache.record_file_move(
            "/media/b.jpg", "/media/_Junk/b.jpg", "junk",
            request_id="2" * 32, status=MOVE_STATUS_PENDING,
        )
        # Source row (restore_pending, reason junk) is counted once via its restore
        # request, not twice.
        assert await cache.count_pending_moves() == 2

    async def test_count_pending_moves_excludes_given_request(self, cache):
        await cache.record_file_move(
            "/media/a.jpg", "/media/_Junk/a.jpg", "junk",
            request_id="1" * 32, status=MOVE_STATUS_PENDING,
        )
        await cache.record_file_move(
            "/media/b.jpg", "/media/_Junk/b.jpg", "junk",
            request_id="2" * 32, status=MOVE_STATUS_PENDING,
        )
        assert await cache.count_pending_moves(exclude_request_id="1" * 32) == 1
        assert await cache.count_pending_moves(exclude_request_id="9" * 32) == 2

    async def test_stale_sweep_excludes_restore_source_rows(self, cache):
        old = 1000
        source_id = await _insert(cache, "/media/a.jpg", "/media/_Junk/a.jpg", "junk", "restore_pending")
        await cache._db.execute(
            "UPDATE move_history SET moved_at = ?, updated_at = ? WHERE id = ?",
            (old, old, source_id),
        )
        await cache.record_file_move(
            "/media/a.jpg", "/media/a.jpg", "restore",
            request_id="1" * 32, status=MOVE_STATUS_RESTORE_PENDING,
            source_move_id=source_id,
        )
        await cache._db.execute(
            "UPDATE move_history SET moved_at = ?, updated_at = ? WHERE request_id = ?",
            (old, old, "1" * 32),
        )
        await cache._db.commit()

        stale = await cache.get_stale_pending_moves(2000)
        assert [r["move_reason"] for r in stale] == ["restore"]
        assert stale[0]["id"] != source_id

    async def test_count_outstanding_moves_counts_active_requests(self, cache):
        source_id = await _insert(cache, "/media/a.jpg", "/media/_Junk/a.jpg", "junk", "restore_pending")
        await cache.record_file_move(
            "/media/a.jpg", "/media/a.jpg", "restore",
            request_id="1" * 32, status=MOVE_STATUS_RESTORE_PENDING,
            source_move_id=source_id,
        )
        await cache.record_file_move(
            "/media/b.jpg", "/media/_Junk/b.jpg", "junk",
            request_id="4" * 32, status=MOVE_STATUS_PENDING,
        )
        # Direct-mode row (no request id) is never outstanding
        await cache.record_file_move("/media/c.jpg", "/media/_Junk/c.jpg", "junk")
        # Locally cancelled or timed-out requests no longer block a backend
        # change (a late helper result still reconciles and settles them)
        await cache.record_file_move(
            "/media/d.jpg", "/media/_Junk/d.jpg", "junk",
            request_id="2" * 32, status=MOVE_STATUS_CANCELLED,
        )
        await cache.record_file_move(
            "/media/e.jpg", "/media/_Junk/e.jpg", "junk",
            request_id="5" * 32, status=MOVE_STATUS_FAILED,
        )
        # A settled (helper-acknowledged) request is not outstanding
        await cache.record_file_move(
            "/media/f.jpg", "/media/_Junk/f.jpg", "junk",
            request_id="3" * 32, status=MOVE_STATUS_COMPLETED, settled=1,
        )
        assert await cache.count_outstanding_moves() == 2

        assert await cache.mark_move_settled(request_id="4" * 32)
        assert await cache.count_outstanding_moves() == 1

    async def test_settled_defaults_and_update(self, cache):
        await cache.record_file_move(
            "/media/a.jpg", "/media/_Junk/a.jpg", "junk", request_id="1" * 32, status="pending"
        )
        row = await cache.get_move_by_request_id("1" * 32)
        assert row["settled"] == 0
        await cache.update_move_status(MOVE_STATUS_COMPLETED, request_id="1" * 32, settled=True)
        assert (await cache.get_move_by_request_id("1" * 32))["settled"] == 1
        # Direct-mode rows start settled
        await cache.record_file_move("/media/b.jpg", "/media/_Junk/b.jpg", "junk")
        rows = await cache._db.execute_fetchall(
            "SELECT settled FROM move_history WHERE original_path = '/media/b.jpg'"
        )
        assert rows[0][0] == 1

    async def test_record_and_get_source_move_id(self, cache):
        source_id = await _insert(cache, "/media/a.jpg", "/media/_Junk/a.jpg", "junk", "completed")
        await cache.record_file_move(
            "/media/a.jpg", "/media/a.jpg", "restore",
            request_id="1" * 32, status=MOVE_STATUS_RESTORE_PENDING,
            source_move_id=source_id,
        )
        row = await cache.get_move_by_request_id("1" * 32)
        assert row["source_move_id"] == source_id
        by_id = await cache.get_move_by_id(source_id)
        assert by_id["original_path"] == "/media/a.jpg"
        assert await cache.get_move_by_id(99999) is None

    async def test_reopen_move_for_restore_clears_restored_flag(self, cache):
        move_id = await _insert(cache, "/media/a.jpg", "/media/_Junk/a.jpg", "junk", "cancelled")
        await cache.mark_move_restored(move_id)
        assert await cache.reopen_move_for_restore(move_id)
        row = await cache.get_move_by_id(move_id)
        assert row["restored"] == 0
        assert row["status"] == MOVE_STATUS_RESTORE_PENDING
        # In-flight (awaiting its restore request) -> not offered yet
        assert await cache.get_pending_restores("_Junk") == []
        # Released back to completed after a failed restore -> offered again
        await cache.update_move_status(MOVE_STATUS_COMPLETED, move_id=move_id)
        assert [m["id"] for m in await cache.get_pending_restores("_Junk")] == [move_id]


# ─── index insert reservation guard ──────────────────────────────────────────


class TestAddFileReservationGuard:
    async def test_add_file_refused_while_move_pending(self, cache):
        await cache.record_file_move(
            "/media/a.jpg", "/media/_Junk/a.jpg", "junk",
            request_id="1" * 32, status=MOVE_STATUS_PENDING,
        )
        assert await cache.add_file(_file_data("/media/a.jpg")) == 0
        assert await cache.get_file_by_path("/media/a.jpg") is None

    async def test_add_file_allowed_after_move_resolved(self, cache):
        await cache.record_file_move(
            "/media/a.jpg", "/media/_Junk/a.jpg", "junk",
            request_id="1" * 32, status=MOVE_STATUS_PENDING,
        )
        await cache.update_move_status(MOVE_STATUS_FAILED, request_id="1" * 32, error="timeout")
        assert await cache.add_file(_file_data("/media/a.jpg")) > 0
        assert await cache.get_file_by_path("/media/a.jpg") is not None

    async def test_add_file_updates_existing_row_when_no_move_pending(self, cache):
        assert await cache.add_file(_file_data("/media/a.jpg")) > 0
        assert await cache.add_file(_file_data("/media/a.jpg", size=200)) > 0
        row = await cache.get_file_by_path("/media/a.jpg")
        assert row["file_size"] == 200


async def _insert(cache, original, new_path, reason, status):
    await cache.record_file_move(original, new_path, reason, status=status)
    rows = await cache._db.execute_fetchall("SELECT id FROM move_history ORDER BY id DESC LIMIT 1")
    return rows[0][0]


def _file_data(path, size=100):
    return {
        "path": path,
        "filename": os.path.basename(path),
        "folder": os.path.dirname(path),
        "file_type": "image",
        "file_size": size,
        "modified_time": "2024-01-01T00:00:00",
        "created_time": "2024-01-01T00:00:00",
    }


# ─── rollback snapshot / restore claims / rate-row exclusion ─────────────────


class TestSnapshotAndClaims:
    async def test_snapshot_roundtrip_preserves_db_only_metadata(self, cache):
        await cache.add_file(_file_data("/media/a.jpg"))
        await cache.update_favorite("/media/a.jpg", True)
        file_id = (await cache.get_file_by_path("/media/a.jpg"))["id"]
        await cache._db.execute(
            "INSERT INTO exif_data (file_id, camera_make) VALUES (?, 'testcam')", (file_id,)
        )
        await cache._db.execute(
            "UPDATE exif_data SET burst_id = 'b-1', burst_favorites = '[\"/media/a.jpg\"]', "
            "burst_count = 2 WHERE file_id = ?",
            (file_id,),
        )
        await cache._db.commit()

        snapshot = await cache.get_file_snapshot("/media/a.jpg")
        assert snapshot["media"]["is_favorited"] == 1
        assert snapshot["exif"]["burst_id"] == "b-1"

        assert await cache.delete_file("/media/a.jpg")
        assert await cache.get_file_by_path("/media/a.jpg") is None

        assert await cache.restore_file_snapshot(snapshot)
        row = await cache.get_file_by_path("/media/a.jpg")
        assert row["is_favorited"] == 1
        assert row["rating"] == 5
        exif = await cache.get_exif_by_file_id(row["id"])
        assert exif["burst_id"] == "b-1"
        assert exif["burst_favorites"] == '["/media/a.jpg"]'
        assert exif["burst_count"] == 2

    async def test_snapshot_missing_path_returns_none(self, cache):
        assert await cache.get_file_snapshot("/media/nope.jpg") is None
        assert await cache.restore_file_snapshot({}) is False

    async def test_claim_and_release_restore(self, cache):
        source_id = await _insert(cache, "/media/a.jpg", "/media/_Junk/a.jpg", "junk", "completed")
        assert await cache.claim_move_for_restore(source_id) is True
        assert (await cache.get_move_by_id(source_id))["status"] == "restore_pending"
        # A second claim fails
        assert await cache.claim_move_for_restore(source_id) is False
        assert await cache.release_restore_claim(source_id, "completed") is True
        assert (await cache.get_move_by_id(source_id))["status"] == "completed"
        # Releasing an already-clear claim is a no-op
        assert await cache.release_restore_claim(source_id, "completed") is False

    async def test_clear_failed_restore_refuses_inflight_rows(self, cache):
        pending_id = await _insert(cache, "/media/a.jpg", "/media/_Junk/a.jpg", "junk", "pending")
        restore_id = await _insert(cache, "/media/b.jpg", "/media/_Junk/b.jpg", "junk", "restore_pending")
        failed_id = await _insert(cache, "/media/c.jpg", "/media/_Junk/c.jpg", "junk", "failed")
        assert await cache.clear_failed_restore(pending_id) is False
        assert await cache.clear_failed_restore(restore_id) is False
        assert await cache.clear_failed_restore(failed_id) is True
        assert (await cache.get_move_by_id(failed_id))["restored"] == 1
        assert (await cache.get_move_by_id(pending_id))["restored"] == 0

    async def test_rate_rows_excluded_from_move_queues_and_restores(self, cache):
        await cache.record_file_move(
            "/media/a.jpg", "/media/a.jpg", "rate",
            request_id="9" * 32, status=MOVE_STATUS_PENDING,
        )
        await cache.add_file(_file_data("/media/a.jpg"))
        # Pending rate request does not count as a move, block scans or rescan inserts
        assert await cache.count_pending_moves() == 0
        assert await cache.get_pending_move_paths() == set()
        assert await cache.get_pending_restores("_Junk") == []
        assert await cache.add_file(_file_data("/media/a.jpg")) > 0
        # But it is an outstanding helper request
        assert await cache.count_outstanding_moves() == 1

    async def test_claim_move_and_record_restore_is_atomic(self, cache):
        source_id = await _insert(cache, "/media/a.jpg", "/media/_Junk/a.jpg", "junk", "completed")
        request_id = "a1" * 16
        assert await cache.claim_move_and_record_restore(source_id, "/media/a.jpg", request_id)
        source = await cache.get_move_by_id(source_id)
        assert source["status"] == "restore_pending"
        restore = await cache.get_move_by_request_id(request_id)
        assert restore["move_reason"] == "restore"
        assert restore["source_move_id"] == source_id
        # A second claim is refused and records nothing
        assert not await cache.claim_move_and_record_restore(
            source_id, "/media/a.jpg", "a2" * 16
        )
        assert await cache.get_move_by_request_id("a2" * 16) is None

    async def test_has_pending_move_is_indexed_single_path_check(self, cache):
        await cache.record_file_move(
            "/media/a.jpg", "/media/_Junk/a.jpg", "junk",
            request_id="a3" * 16, status=MOVE_STATUS_PENDING,
        )
        await cache.record_file_move(
            "/media/b.jpg", "/media/b.jpg", "rate",
            request_id="a4" * 16, status=MOVE_STATUS_PENDING,
        )
        assert await cache.has_pending_move("/media/a.jpg") is True
        # Rating writes are not moves
        assert await cache.has_pending_move("/media/b.jpg") is False
        assert await cache.has_pending_move("/media/c.jpg") is False

    async def test_failed_rate_rows_not_counted_as_failed_moves(self, cache):
        await cache.record_file_move(
            "/media/a.jpg", "/media/a.jpg", "rate",
            request_id="9" * 32, status=MOVE_STATUS_FAILED,
        )
        assert await cache.count_failed_moves() == 0

    async def test_find_pending_rate_requests_supersede_candidates(self, cache):
        first = "a" * 32
        second = "b" * 32
        await cache.record_file_move(
            "/media/a.jpg", "/media/a.jpg", "rate", request_id=first,
            status=MOVE_STATUS_PENDING,
        )
        await cache.record_file_move(
            "/media/a.jpg", "/media/a.jpg", "rate", request_id=second,
            status=MOVE_STATUS_PENDING,
        )
        await cache.record_file_move(
            "/media/b.jpg", "/media/b.jpg", "rate", request_id="c" * 32,
            status=MOVE_STATUS_PENDING,
        )
        # A settled or completed rate row is not offered for superseding
        await cache.record_file_move(
            "/media/a.jpg", "/media/a.jpg", "rate", request_id="d" * 32,
            status=MOVE_STATUS_PENDING,
        )
        await cache.update_move_status(
            MOVE_STATUS_COMPLETED, request_id="d" * 32, settled=True
        )
        # A timed-out rate request is still unsettled and may still run in the
        # spool, so it is offered for superseding too
        await cache.record_file_move(
            "/media/a.jpg", "/media/a.jpg", "rate", request_id="f" * 32,
            status=MOVE_STATUS_PENDING,
        )
        await cache.update_move_status(
            MOVE_STATUS_FAILED, request_id="f" * 32, error="helper_timeout"
        )
        await cache.record_file_move(
            "/media/a.jpg", "/media/a.jpg", "rate", request_id="9" * 32,
            status=MOVE_STATUS_PENDING,
        )
        await cache.mark_move_settled(request_id="9" * 32)
        # Junk rows for the same path are not rate rows
        await cache.record_file_move(
            "/media/a.jpg", "/media/_Junk/a.jpg", "junk", request_id="e" * 32,
            status=MOVE_STATUS_PENDING,
        )

        pending = await cache.find_pending_rate_requests("/media/a.jpg")

        assert [row["request_id"] for row in pending] == [first, second, "f" * 32]

    async def test_record_reserved_move_rejects_second_pending_move(self, cache):
        rid1, rid2 = "b1" * 16, "b2" * 16
        assert await cache.record_reserved_move("/media/a.jpg", "/media/x/a.jpg", "junk", rid1)
        # The source is still on disk until the helper runs: a second request for
        # the same path must not be queued
        assert not await cache.record_reserved_move("/media/a.jpg", "/media/y/a.jpg", "edit", rid2)
        # A different path is unaffected
        assert await cache.record_reserved_move("/media/b.jpg", "/media/x/b.jpg", "junk", rid2)
        # Once the first move failed, a retry is allowed
        await cache.update_move_status(MOVE_STATUS_FAILED, request_id=rid1, settled=True)
        assert await cache.record_reserved_move("/media/a.jpg", "/media/x/a.jpg", "junk", "b3" * 16)

    async def test_has_pending_move_includes_in_flight_restore(self, cache):
        source_id = await _insert(cache, "/media/a.jpg", "/media/_Junk/a.jpg", "junk", "restore_pending")
        await cache.record_file_move(
            "/media/a.jpg", "/media/a.jpg", "restore", request_id="b4" * 16,
            status=MOVE_STATUS_RESTORE_PENDING, source_move_id=source_id,
        )
        assert await cache.has_pending_move("/media/a.jpg") is True
        assert "/media/a.jpg" in await cache.get_pending_move_paths()

    async def test_outstanding_moves_cutoff_for_unloaded_entry(self, cache):
        rid = "b5" * 16
        await cache.record_file_move(
            "/media/a.jpg", "/media/_Junk/a.jpg", "junk", request_id=rid, status=MOVE_STATUS_PENDING
        )
        old = int(time.time()) - 48 * 3600
        await cache._db.execute(
            "UPDATE move_history SET updated_at = ?, moved_at = ? WHERE request_id = ?",
            (old, old, rid),
        )
        await cache._db.commit()
        assert await cache.count_outstanding_moves() == 1
        cutoff = int(time.time() - 24 * 3600)
        assert await cache.count_outstanding_moves(active_since=cutoff) == 0

    async def test_pending_requests_include_rate_with_rating(self, cache):
        await cache.record_file_move(
            "/media/a.jpg", "/media/a.jpg", "rate", request_id="b6" * 16,
            status=MOVE_STATUS_PENDING, rating=5,
        )
        pending = await cache.get_pending_requests()
        assert [p["move_reason"] for p in pending] == ["rate"]
        assert pending[0]["rating"] == 5
