"""Unit tests for SpoolMover (file_mover.py) â€” phase 2 spool protocol."""

import importlib.util
import json
import os
import stat
import sys

import pytest


def _load(name):
    path = os.path.join(
        os.path.dirname(__file__), "..", "..", "custom_components", "media_index", f"{name}.py"
    )
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


_fm = _load("file_mover")
SpoolMover = _fm.SpoolMover
MoveOp = _fm.MoveOp
MoveRequest = _fm.MoveRequest
prepare_spool_root = _fm.prepare_spool_root
STATUS_DESTINATION_EXISTS = _fm.STATUS_DESTINATION_EXISTS
STATUS_FAILED = _fm.STATUS_FAILED
STATUS_NOT_FOUND = _fm.STATUS_NOT_FOUND
STATUS_QUEUED = _fm.STATUS_QUEUED


class _FakeHass:
    async def async_add_executor_job(self, func, *args):
        return func(*args)


class _FakeCacheManager:
    def __init__(self, pending=0, own_request_id=None):
        self.pending = pending
        # When set, the caller's own row is included in ``pending`` and only
        # excluded when count_pending_moves(exclude_request_id=...) matches.
        self.own_request_id = own_request_id
        self.seen_excludes = []

    async def count_pending_moves(self, exclude_request_id=None):
        self.seen_excludes.append(exclude_request_id)
        pending = self.pending
        if self.own_request_id and exclude_request_id == self.own_request_id:
            pending -= 1
        return pending


@pytest.fixture
def env(tmp_path):
    base = tmp_path / "media"
    base.mkdir()
    spool = tmp_path / "spool"
    spool.mkdir()
    _write_heartbeat(spool)
    return base, spool


@pytest.fixture
def mover(env):
    base, spool = env
    return SpoolMover(_FakeHass(), str(base), str(spool), INSTANCE)


def _write(path, content="data"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


INSTANCE = "media_test"


def _write_heartbeat(spool):
    """Create the helper heartbeat that marks a mounted, helper-managed spool root."""
    state = spool / "_state"
    state.mkdir(parents=True, exist_ok=True)
    (state / "heartbeat.json").write_text("{}", encoding="utf-8")


def _inbox_files(spool):
    inbox = spool / INSTANCE / "inbox"
    return sorted(os.listdir(inbox)) if inbox.exists() else []


# â”€â”€â”€ enqueue â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€


class TestRatingRequests:
    async def test_rate_payload_carries_rating(self, env, mover):
        base, spool = env
        src = _write(base / "img.jpg")
        result = await mover.move(
            MoveRequest(op=MoveOp.RATE, source_path=str(src), request_id="a" * 32, rating=5)
        )
        assert result.status == STATUS_QUEUED
        payload = json.loads((spool / INSTANCE / "inbox" / ("a" * 32 + ".json")).read_text())
        assert payload["op"] == "rate"
        assert payload["rating"] == 5
        assert payload["path"] == "img.jpg"
        assert payload["restore_target"] is None

    async def test_invalid_rating_fails_without_writing_request(self, env, mover):
        base, spool = env
        src = _write(base / "img.jpg")
        for bad in (None, 6, -1, True, "5"):
            result = await mover.move(
                MoveRequest(op=MoveOp.RATE, source_path=str(src), rating=bad)
            )
            assert result.status == STATUS_FAILED
        assert _inbox_files(spool) == []

    async def test_missing_source_fails_without_writing_request(self, env, mover):
        base, spool = env
        result = await mover.move(
            MoveRequest(op=MoveOp.RATE, source_path=str(base / "gone.jpg"), rating=5)
        )
        assert result.status == STATUS_FAILED
        assert _inbox_files(spool) == []

    async def test_supports_op_reads_helper_heartbeat(self, env, mover):
        _, spool = env
        state = spool / "_state"
        assert await mover.supports_op(MoveOp.RATE) is False
        (state / "heartbeat.json").write_text(json.dumps({"helper_version": "1.0.0"}))
        assert await mover.supports_op(MoveOp.RATE) is False
        (state / "heartbeat.json").write_text(
            json.dumps({"ops": ["junk", "edit", "restore", "rate"]})
        )
        assert await mover.supports_op(MoveOp.RATE) is True
        assert await mover.supports_op(MoveOp.JUNK) is True


class TestEnqueue:
    async def test_request_file_readable_under_umask_077(self, env, mover):
        if os.name == "nt":
            pytest.skip("POSIX permission bits only")
        base, spool = env
        src = _write(base / "img.jpg")
        old = os.umask(0o077)
        try:
            result = await mover.move(MoveRequest(op=MoveOp.JUNK, source_path=str(src)))
        finally:
            os.umask(old)
        assert result.status == STATUS_QUEUED
        request = spool / INSTANCE / "inbox" / (result.request_id + ".json")
        assert stat.S_IMODE(request.stat().st_mode) == 0o644

    async def test_junk_returns_queued_and_writes_request(self, env, mover):
        base, spool = env
        src = _write(base / "2024" / "img001.jpg")

        result = await mover.move(
            MoveRequest(op=MoveOp.JUNK, source_path=str(src), request_id="a" * 32)
        )

        assert result.status == STATUS_QUEUED
        assert result.request_id == "a" * 32
        assert result.dest_path == str(base / "_Junk" / "img001.jpg")
        # File is not moved by HA
        assert src.exists()
        # Only the final request file exists (tmp was renamed atomically)
        assert _inbox_files(spool) == ["a" * 32 + ".json"]
        payload = json.loads((spool / INSTANCE / "inbox" / ("a" * 32 + ".json")).read_text())
        assert payload == {
            "version": 2,
            "request_id": "a" * 32,
            "instance": INSTANCE,
            "media_root": str(base),
            "op": "junk",
            "path": "2024/img001.jpg",
            "restore_target": None,
            "requested_at": payload["requested_at"],
            "source": "ha-media-index",
        }
        assert payload["requested_at"].endswith("Z")

    async def test_generates_request_id_when_absent(self, env, mover):
        base, spool = env
        src = _write(base / "img.jpg")
        result = await mover.move(MoveRequest(op=MoveOp.EDIT, source_path=str(src)))
        assert result.status == STATUS_QUEUED
        assert result.request_id and len(result.request_id) == 32
        assert _inbox_files(spool) == [result.request_id + ".json"]
        payload = json.loads((spool / INSTANCE / "inbox" / (result.request_id + ".json")).read_text())
        assert payload["op"] == "edit"
        assert result.dest_path == str(base / "_Edit" / "img.jpg")

    async def test_junk_expected_destination_matches_collision_suffix(self, env, mover):
        base, spool = env
        _write(base / "_Junk" / "img.jpg")
        _write(base / "_Junk" / "img_1.jpg")
        src = _write(base / "img.jpg")
        result = await mover.move(MoveRequest(op=MoveOp.JUNK, source_path=str(src)))
        assert result.dest_path == str(base / "_Junk" / "img_2.jpg")

    async def test_missing_source_fails_without_writing_request(self, env, mover):
        base, spool = env
        result = await mover.move(
            MoveRequest(op=MoveOp.JUNK, source_path=str(base / "missing.jpg"))
        )
        assert result.status == STATUS_FAILED
        assert "not found" in result.error.lower()
        assert _inbox_files(spool) == []


# â”€â”€â”€ path validation â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€


class TestPathValidation:
    async def test_path_outside_base_is_rejected(self, env, mover):
        base, spool = env
        outside = _write(base.parent / "outside.jpg")
        result = await mover.move(MoveRequest(op=MoveOp.JUNK, source_path=str(outside)))
        assert result.status == STATUS_FAILED
        assert "outside media root" in result.error
        assert _inbox_files(spool) == []

    async def test_traversal_component_is_rejected(self, env, mover):
        base, spool = env
        outside = _write(base.parent / "secret.jpg")
        traversal_path = str(base) + "/../secret.jpg"
        result = await mover.move(MoveRequest(op=MoveOp.JUNK, source_path=traversal_path))
        assert result.status == STATUS_FAILED
        assert "Invalid relative path" in result.error
        assert outside.exists()
        assert _inbox_files(spool) == []

    async def test_restore_destination_outside_base_is_rejected(self, env, mover):
        base, spool = env
        quarantined = _write(base / "_Junk" / "x.jpg")
        result = await mover.move(
            MoveRequest(
                op=MoveOp.RESTORE,
                source_path=str(quarantined),
                destination_path=str(base.parent / "evil" / "x.jpg"),
            )
        )
        assert result.status == STATUS_FAILED
        assert _inbox_files(spool) == []


# â”€â”€â”€ restore â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€


class TestRestore:
    async def test_restore_request_contains_relative_paths(self, env, mover):
        base, spool = env
        quarantined = _write(base / "_Junk" / "img007.jpg")
        original = base / "2024" / "img007.jpg"

        result = await mover.move(
            MoveRequest(
                op=MoveOp.RESTORE,
                source_path=str(quarantined),
                destination_path=str(original),
                request_id="b" * 32,
            )
        )

        assert result.status == STATUS_QUEUED
        assert result.dest_path == str(original)
        payload = json.loads((spool / INSTANCE / "inbox" / ("b" * 32 + ".json")).read_text())
        assert payload["op"] == "restore"
        assert payload["path"] == "_Junk/img007.jpg"
        assert payload["restore_target"] == "2024/img007.jpg"

    async def test_restore_missing_source_returns_not_found(self, env, mover):
        base, spool = env
        result = await mover.move(
            MoveRequest(
                op=MoveOp.RESTORE,
                source_path=str(base / "_Junk" / "missing.jpg"),
                destination_path=str(base / "x.jpg"),
            )
        )
        assert result.status == STATUS_NOT_FOUND
        assert _inbox_files(spool) == []

    async def test_restore_existing_destination_returns_destination_exists(self, env, mover):
        base, spool = env
        quarantined = _write(base / "_Junk" / "img008.jpg")
        original = _write(base / "img008.jpg")
        result = await mover.move(
            MoveRequest(
                op=MoveOp.RESTORE,
                source_path=str(quarantined),
                destination_path=str(original),
            )
        )
        assert result.status == STATUS_DESTINATION_EXISTS
        assert _inbox_files(spool) == []


# â”€â”€â”€ queue cap / cancel / setup â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€


class TestQueueAndCancel:
    async def test_queue_cap_rejects_enqueue(self, env):
        base, spool = env
        mover = SpoolMover(
            _FakeHass(), str(base), str(spool), INSTANCE, cache_manager=_FakeCacheManager(2), max_pending=2
        )
        src = _write(base / "img.jpg")
        result = await mover.move(MoveRequest(op=MoveOp.JUNK, source_path=str(src)))
        assert result.status == STATUS_FAILED
        assert "queue full" in result.error.lower()
        assert _inbox_files(spool) == []

    async def test_queue_cap_allows_below_limit(self, env):
        base, spool = env
        mover = SpoolMover(
            _FakeHass(), str(base), str(spool), INSTANCE, cache_manager=_FakeCacheManager(1), max_pending=2
        )
        src = _write(base / "img.jpg")
        result = await mover.move(MoveRequest(op=MoveOp.JUNK, source_path=str(src)))
        assert result.status == STATUS_QUEUED

    async def test_queue_cap_excludes_callers_own_request(self, env):
        """The handler records the request row before calling move(); that row
        must not count against the cap, so max_pending=1 allows the first request."""
        base, spool = env
        rid = "d" * 32
        cache = _FakeCacheManager(pending=1, own_request_id=rid)
        mover = SpoolMover(
            _FakeHass(), str(base), str(spool), INSTANCE, cache_manager=cache, max_pending=1
        )
        src = _write(base / "img.jpg")
        result = await mover.move(
            MoveRequest(op=MoveOp.JUNK, source_path=str(src), request_id=rid)
        )
        assert result.status == STATUS_QUEUED
        assert cache.seen_excludes == [rid]

    async def test_queue_cap_rejects_second_request_with_max_one(self, env):
        base, spool = env
        other = "e" * 32
        # Two pending rows: one is the caller's own, the other is someone else's
        cache = _FakeCacheManager(pending=2, own_request_id=other)
        mover = SpoolMover(
            _FakeHass(), str(base), str(spool), INSTANCE, cache_manager=cache, max_pending=1
        )
        src = _write(base / "img.jpg")
        result = await mover.move(
            MoveRequest(op=MoveOp.JUNK, source_path=str(src), request_id=other)
        )
        assert result.status == STATUS_FAILED
        assert "queue full" in result.error.lower()

    async def test_cancel_writes_marker(self, env, mover):
        base, spool = env
        ok = await mover.cancel("c" * 32)
        assert ok is True
        assert (spool / INSTANCE / "cancelled" / ("c" * 32 + ".cancel")).exists()


class TestPrepareSpoolRoot:
    def test_creates_dirs_and_cleans_probe(self, tmp_path):
        spool = tmp_path / "spool"
        spool.mkdir()
        _write_heartbeat(spool)
        prepare_spool_root(str(spool), INSTANCE)
        assert (spool / INSTANCE / "inbox").is_dir()
        assert (spool / INSTANCE / "cancelled").is_dir()
        assert os.listdir(spool / INSTANCE / "inbox") == []

    def test_missing_root_is_not_created(self, tmp_path):
        spool = tmp_path / "spool"
        with pytest.raises(FileNotFoundError):
            prepare_spool_root(str(spool), INSTANCE)
        assert not spool.exists()

    def test_root_without_helper_heartbeat_is_rejected(self, tmp_path):
        """An empty mountpoint (unmounted share) must not become a spool."""
        spool = tmp_path / "spool"
        spool.mkdir()
        with pytest.raises(FileNotFoundError) as exc:
            prepare_spool_root(str(spool), INSTANCE)
        assert "heartbeat" in str(exc.value)
        assert not (spool / INSTANCE).exists()

    async def test_publish_refuses_root_without_helper_heartbeat(self, tmp_path):
        base = tmp_path / "media"
        base.mkdir()
        spool = tmp_path / "spool"
        spool.mkdir()
        src = base / "img.jpg"
        src.write_text("x")
        mover = SpoolMover(_FakeHass(), str(base), str(spool), INSTANCE)
        result = await mover.move(MoveRequest(op=MoveOp.JUNK, source_path=str(src)))
        assert result.status == STATUS_FAILED
        assert "heartbeat" in result.error
        assert os.listdir(spool) == []

    def test_unwritable_root_raises(self, tmp_path):
        blocker = tmp_path / "not_a_dir"
        blocker.write_text("x")
        with pytest.raises(OSError):
            prepare_spool_root(str(blocker), INSTANCE)


class TestInstanceScoping:
    def test_instance_dir_name_is_safe_and_unique(self):
        name_a = _fm.spool_instance_dir_name("01KRSCB3J8A7ZP5GNEPRF3JJJK", "/media/shareddata/TestPictures/PhotoLibrary")
        name_b = _fm.spool_instance_dir_name("01KAD80KYYSBY3X5NX9WKGG29B", "/media/shareddata/TestPictures/PhotoLibrary")
        assert name_a.startswith("PhotoLibrary_") and name_b.startswith("PhotoLibrary_")
        assert name_a != name_b
        assert "/" not in name_a and " " not in name_a
        # Full entry id: instances whose ids share a prefix must not collide
        assert name_a == "PhotoLibrary_01KRSCB3J8A7ZP5GNEPRF3JJJK"
        shared_a = _fm.spool_instance_dir_name("abcdef1200000000aaaa", "/media/x/Lib")
        shared_b = _fm.spool_instance_dir_name("abcdef1200000000bbbb", "/media/x/Lib")
        assert shared_a != shared_b

    def test_instance_dir_name_handles_edge_names(self):
        assert _fm.spool_instance_dir_name("abcdef123456", "/") .startswith("media_")
        assert _fm.spool_instance_dir_name("abcdef123456", "/a b/c:d").startswith("c_d_")

    async def test_two_instances_share_root_with_separate_inboxes(self, tmp_path):
        base = tmp_path / "media"
        base.mkdir()
        spool = tmp_path / "spool"
        spool.mkdir()
        _write_heartbeat(spool)
        src1 = base / "a.jpg"
        src2 = base / "b.jpg"
        src1.write_text("a")
        src2.write_text("b")
        mover_a = SpoolMover(_FakeHass(), str(base), str(spool), "inst_a")
        mover_b = SpoolMover(_FakeHass(), str(base), str(spool), "inst_b")
        ra = await mover_a.move(MoveRequest(op=MoveOp.JUNK, source_path=str(src1)))
        rb = await mover_b.move(MoveRequest(op=MoveOp.JUNK, source_path=str(src2)))
        assert ra.status == STATUS_QUEUED and rb.status == STATUS_QUEUED
        assert sorted(os.listdir(spool / "inst_a" / "inbox")) == [ra.request_id + ".json"]
        assert sorted(os.listdir(spool / "inst_b" / "inbox")) == [rb.request_id + ".json"]

    async def test_non_ascii_folder_name_produces_ascii_instance_dir(self):
        name = _fm.spool_instance_dir_name("abcdef123456", "/media/照片/家庭相册")
        assert name.isascii()
        assert name.startswith("media_") or name.endswith("_abcdef123456")

    async def test_media_root_payload_keeps_configured_trailing_slash(self, tmp_path):
        base = tmp_path / "media"
        base.mkdir()
        spool = tmp_path / "spool"
        spool.mkdir()
        _write_heartbeat(spool)
        src = base / "img.jpg"
        src.write_text("x")
        mover = SpoolMover(_FakeHass(), str(base) + "/", str(spool), INSTANCE)
        rid = "f" * 32
        result = await mover.move(
            MoveRequest(op=MoveOp.JUNK, source_path=str(src), request_id=rid)
        )
        assert result.status == STATUS_QUEUED
        payload = json.loads((spool / INSTANCE / "inbox" / f"{rid}.json").read_text())
        # media_root must be the configured root string (what the sensor advertises
        # as media_path and what the helper's media_roots map keys on)
        assert payload["media_root"] == str(base) + "/"
        assert payload["path"] == "img.jpg"

    async def test_missing_spool_root_fails_without_recreating_it(self, env):
        base, spool = env
        missing = spool.parent / "unmounted_spool"
        mover = SpoolMover(_FakeHass(), str(base), str(missing), INSTANCE)
        src = _write(base / "img.jpg")
        result = await mover.move(MoveRequest(op=MoveOp.JUNK, source_path=str(src)))
        assert result.status == STATUS_FAILED
        assert "spool folder" in result.error
        assert not missing.exists()

    async def test_cancel_fails_when_spool_root_missing(self, env):
        base, spool = env
        missing = spool.parent / "unmounted_spool"
        mover = SpoolMover(_FakeHass(), str(base), str(missing), INSTANCE)
        assert await mover.cancel("a" * 32) is False
        assert not missing.exists()
