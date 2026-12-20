"""Unit tests for move_history spool support in CacheManager."""

import importlib.util
import os
import sqlite3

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
        assert {"request_id", "status", "error", "updated_at"} <= cols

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
            assert {"request_id", "status", "error", "updated_at"} <= cols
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
