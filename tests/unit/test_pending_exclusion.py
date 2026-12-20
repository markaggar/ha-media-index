"""Tests that files with queued spool moves are excluded from scans (phase 3)."""

import os
import sys
import types

import pytest_asyncio
from PIL import Image

_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

# geocoding.py (imported by scanner) imports aiohttp at module level; stub it when
# absent so these unit tests don't require the full runtime dependency set.
try:
    import aiohttp  # noqa: F401
except ImportError:
    sys.modules["aiohttp"] = types.ModuleType("aiohttp")

# scanner.py imports HomeAssistant only for type hints; the test conftest stubs
# homeassistant.core as an empty module.
if "homeassistant.core" in sys.modules and not hasattr(
    sys.modules["homeassistant.core"], "HomeAssistant"
):
    sys.modules["homeassistant.core"].HomeAssistant = object

from custom_components.media_index.cache_manager import CacheManager
from custom_components.media_index.scanner import MediaScanner


@pytest_asyncio.fixture
async def cache(tmp_path):
    mgr = CacheManager(str(tmp_path / "test.db"))
    assert await mgr.async_setup()
    yield mgr
    await mgr.close()


def _make_jpeg(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (8, 8), color=(120, 60, 30)).save(path, format="JPEG")
    return path


async def _mark_pending(cache, original, new_path, request_id="a" * 32):
    await cache.record_file_move(
        str(original), str(new_path), "junk", request_id=request_id, status="pending"
    )


class TestPendingExclusion:
    async def test_scan_file_skips_pending_move(self, tmp_path, cache):
        base = tmp_path / "media"
        img = _make_jpeg(base / "2024" / "img.jpg")
        await _mark_pending(cache, img, base / "_Junk" / "img.jpg")

        scanner = MediaScanner(cache)
        assert await scanner.scan_file(str(img)) is False
        assert await cache.get_file_by_path(str(img)) is None

    async def test_scan_file_indexes_non_pending_file(self, tmp_path, cache):
        base = tmp_path / "media"
        pending = _make_jpeg(base / "pending.jpg")
        normal = _make_jpeg(base / "normal.jpg")
        await _mark_pending(cache, pending, base / "_Junk" / "pending.jpg")

        scanner = MediaScanner(cache)
        assert await scanner.scan_file(str(normal)) is True
        assert await cache.get_file_by_path(str(normal)) is not None

    async def test_scan_folder_skips_pending_file(self, tmp_path, cache):
        base = tmp_path / "media"
        pending = _make_jpeg(base / "pending.jpg")
        normal = _make_jpeg(base / "normal.jpg")
        await _mark_pending(cache, pending, base / "_Junk" / "pending.jpg")

        scanner = MediaScanner(cache)
        added = await scanner.scan_folder(str(base), force=True)

        assert added == 1
        assert await cache.get_file_by_path(str(normal)) is not None
        assert await cache.get_file_by_path(str(pending)) is None

    async def test_failed_move_file_is_scanned_again(self, tmp_path, cache):
        base = tmp_path / "media"
        img = _make_jpeg(base / "img.jpg")
        await _mark_pending(cache, img, base / "_Junk" / "img.jpg")
        await cache.update_move_status("failed", request_id="a" * 32, error="helper_timeout")

        scanner = MediaScanner(cache)
        assert await scanner.scan_file(str(img)) is True
