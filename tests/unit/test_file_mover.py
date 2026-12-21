"""Unit tests for DirectMover (file_mover.py)."""

import importlib.util
import os
import sys

import pytest


def _load(name):
    path = os.path.join(
        os.path.dirname(__file__), "..", "..", "custom_components", "media_index", f"{name}.py"
    )
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    # Required for dataclasses under `from __future__ import annotations` on 3.14+
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


_fm = _load("file_mover")
DirectMover = _fm.DirectMover
MoveOp = _fm.MoveOp
MoveRequest = _fm.MoveRequest
STATUS_COMPLETED = _fm.STATUS_COMPLETED
STATUS_DESTINATION_EXISTS = _fm.STATUS_DESTINATION_EXISTS
STATUS_FAILED = _fm.STATUS_FAILED
STATUS_NOT_FOUND = _fm.STATUS_NOT_FOUND


class _FakeHass:
    """Minimal stand-in for HomeAssistant.async_add_executor_job."""

    async def async_add_executor_job(self, func, *args):
        return func(*args)


@pytest.fixture
def base(tmp_path):
    root = tmp_path / "media"
    root.mkdir()
    return root


@pytest.fixture
def mover(base):
    return DirectMover(_FakeHass(), str(base))


def _write(path, content="data"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


# ─── JUNK ────────────────────────────────────────────────────────────────────


class TestJunk:
    async def test_moves_file_to_junk_folder(self, base, mover):
        src = _write(base / "2024" / "img001.jpg")
        result = await mover.move(MoveRequest(op=MoveOp.JUNK, source_path=str(src)))
        assert result.status == STATUS_COMPLETED
        dest = base / "_Junk" / "img001.jpg"
        assert result.dest_path == str(dest)
        assert not src.exists()
        assert dest.exists()

    async def test_collision_appends_suffix(self, base, mover):
        existing = _write(base / "_Junk" / "img001.jpg", "old")
        src = _write(base / "img001.jpg", "new")
        result = await mover.move(MoveRequest(op=MoveOp.JUNK, source_path=str(src)))
        assert result.status == STATUS_COMPLETED
        assert result.dest_path == str(base / "_Junk" / "img001_1.jpg")
        assert existing.read_text() == "old"
        assert (base / "_Junk" / "img001_1.jpg").read_text() == "new"

    async def test_collision_increments_suffix(self, base, mover):
        _write(base / "_Junk" / "img001.jpg")
        _write(base / "_Junk" / "img001_1.jpg")
        src = _write(base / "img001.jpg")
        result = await mover.move(MoveRequest(op=MoveOp.JUNK, source_path=str(src)))
        assert result.status == STATUS_COMPLETED
        assert result.dest_path == str(base / "_Junk" / "img001_2.jpg")

    async def test_missing_source_fails(self, base, mover):
        result = await mover.move(
            MoveRequest(op=MoveOp.JUNK, source_path=str(base / "missing.jpg"))
        )
        assert result.status == STATUS_FAILED
        assert result.error
        assert result.dest_path is None


# ─── EDIT ────────────────────────────────────────────────────────────────────


class TestEdit:
    async def test_moves_file_to_edit_folder(self, base, mover):
        src = _write(base / "2024" / "img002.png")
        result = await mover.move(MoveRequest(op=MoveOp.EDIT, source_path=str(src)))
        assert result.status == STATUS_COMPLETED
        dest = base / "_Edit" / "img002.png"
        assert result.dest_path == str(dest)
        assert not src.exists()
        assert dest.exists()

    async def test_overwrites_existing_edit_file(self, base, mover):
        existing = _write(base / "_Edit" / "img002.png", "old")
        src = _write(base / "img002.png", "new")
        result = await mover.move(MoveRequest(op=MoveOp.EDIT, source_path=str(src)))
        assert result.status == STATUS_COMPLETED
        assert result.dest_path == str(existing)
        assert existing.read_text() == "new"


# ─── RESTORE ─────────────────────────────────────────────────────────────────


class TestRestore:
    async def test_moves_file_back_to_original(self, base, mover):
        quarantined = _write(base / "_Junk" / "img003.jpg")
        original = base / "2024" / "img003.jpg"
        result = await mover.move(
            MoveRequest(
                op=MoveOp.RESTORE,
                source_path=str(quarantined),
                destination_path=str(original),
            )
        )
        assert result.status == STATUS_COMPLETED
        assert result.dest_path == str(original)
        assert not quarantined.exists()
        assert original.exists()

    async def test_missing_source_returns_not_found(self, base, mover):
        original = base / "img004.jpg"
        result = await mover.move(
            MoveRequest(
                op=MoveOp.RESTORE,
                source_path=str(base / "_Junk" / "img004.jpg"),
                destination_path=str(original),
            )
        )
        assert result.status == STATUS_NOT_FOUND
        assert not original.exists()

    async def test_existing_destination_returns_destination_exists(self, base, mover):
        quarantined = _write(base / "_Junk" / "img005.jpg", "quarantined")
        original = _write(base / "img005.jpg", "current")
        result = await mover.move(
            MoveRequest(
                op=MoveOp.RESTORE,
                source_path=str(quarantined),
                destination_path=str(original),
            )
        )
        assert result.status == STATUS_DESTINATION_EXISTS
        assert quarantined.read_text() == "quarantined"
        assert original.read_text() == "current"

    async def test_missing_destination_path_fails(self, base, mover):
        quarantined = _write(base / "_Junk" / "img006.jpg")
        result = await mover.move(
            MoveRequest(op=MoveOp.RESTORE, source_path=str(quarantined))
        )
        assert result.status == STATUS_FAILED
        assert result.error
        assert quarantined.exists()
