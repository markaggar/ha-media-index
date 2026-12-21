"""Unit tests for the NAS-side helper (NAS_utils/media_index_move_agent.py)."""

import errno
import importlib.util
import json
import os
import sys
import time
import types

import pytest

# The helper targets Linux (Synology); fcntl isn't available on Windows test hosts.
try:
    import fcntl  # noqa: F401
except ImportError:
    sys.modules["fcntl"] = types.ModuleType("fcntl")
    fcntl = sys.modules["fcntl"]

_HAS_FLOCK = hasattr(fcntl, "flock")
if not _HAS_FLOCK:
    # Minimal no-op stub so lock code runs on Windows test hosts (no contention
    # detection there; the POSIX checks on the NAS cover real flock behaviour).
    fcntl.LOCK_EX = 2
    fcntl.LOCK_NB = 4
    fcntl.LOCK_UN = 8
    fcntl.flock = lambda fd, op: None


def _load_agent():
    path = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "..", "NAS_utils", "media_index_move_agent.py")
    )
    spec = importlib.util.spec_from_file_location("media_index_move_agent", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["media_index_move_agent"] = mod
    spec.loader.exec_module(mod)
    return mod


_agent_mod = _load_agent()
MoveAgent = _agent_mod.MoveAgent
load_config = _agent_mod.load_config

INSTANCE = "PhotoLibrary_01krscb3"
MEDIA_ROOT_KEY = "/media/shareddata/TestPictures/PhotoLibrary"


@pytest.fixture
def env(tmp_path):
    media = tmp_path / "nas_media"
    media.mkdir()
    spool = tmp_path / "spool"
    instance_dir = spool / INSTANCE
    (instance_dir / "inbox").mkdir(parents=True)
    (instance_dir / "cancelled").mkdir(parents=True)
    state_dir = tmp_path / "agent_state"
    config = {
        "spool_root": str(spool),
        "instances": {INSTANCE: {"media_root": MEDIA_ROOT_KEY, "nas_path": str(media)}},
        "allowed_extensions": _agent_mod.DEFAULT_MEDIA_EXTENSIONS,
        "retention_days": 30,
        "state_dir": str(state_dir),
    }
    return {
        "media": media,
        "spool": spool,
        "instance_dir": instance_dir,
        "state_dir": state_dir / INSTANCE,
        "config": config,
        "agent": MoveAgent(config),
    }


def _write_media(path, content="data"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


def _rid(ch="a"):
    return ch * 32


def _request_payload(request_id, op, path, media_root=MEDIA_ROOT_KEY, restore_target=None,
                     version=2, instance=INSTANCE):
    return {
        "version": version,
        "request_id": request_id,
        "instance": instance,
        "media_root": media_root,
        "op": op,
        "path": path,
        "restore_target": restore_target,
        "requested_at": "2026-12-19T18:00:00Z",
        "source": "ha-media-index",
    }


def _symlink_or_skip(src, dst):
    try:
        os.symlink(src, dst)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not permitted on this test host")


def _enqueue(env, payload, subdir="inbox"):
    request_id = payload.get("request_id") or "x"
    directory = env["instance_dir"] / subdir
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{request_id}.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _result(env, request_id, subdir="done"):
    path = env["instance_dir"] / subdir / f"{request_id}.json"
    assert path.exists(), f"missing result {subdir}/{request_id}.json"
    return json.loads(path.read_text(encoding="utf-8"))


# ─── rating writes (exiftool) ────────────────────────────────────────────────

_FAKE_EXIFTOOL = """import json, sys
args = sys.argv[1:]
VER = "__VERSION__"
FAIL = __FAIL__
ZERO = __ZERO__
LEAVE_TMP = __LEAVE_TMP__
if "-ver" in args:
    print(VER)
    sys.exit(0)
path = args[args.index("--") + 1] if "--" in args else args[-1]
if FAIL:
    if LEAVE_TMP:
        with open(path + "_exiftool_tmp", "w") as fh:
            fh.write("partial")
    sys.stderr.write("exiftool failed")
    sys.exit(1)
sidecar = path + ".rating.json"
if "-j" in args:
    try:
        with open(sidecar) as fh:
            data = json.load(fh)
    except OSError:
        print("[]")
        sys.exit(0)
    print(json.dumps([dict({"SourceFile": path}, **data)]))
    sys.exit(0)
values = {}
for arg in args:
    if arg.startswith("-EXIF:Rating="):
        values["EXIF:Rating"] = int(arg.split("=", 1)[1])
    if arg.startswith("-XMP:Rating="):
        values["XMP:Rating"] = int(arg.split("=", 1)[1])
if ZERO:
    values = dict.fromkeys(values, 0)
with open(sidecar, "w") as fh:
    json.dump(values, fh)
"""


def _fake_exiftool(tmp_path, version="13.10", fail=False, store_zero=False, leave_tmp=False):
    """Create an executable fake exiftool that keeps ratings in a sidecar file."""
    impl = tmp_path / "fake_exiftool_impl.py"
    impl.write_text(
        _FAKE_EXIFTOOL.replace("__VERSION__", version)
        .replace("__FAIL__", repr(bool(fail)))
        .replace("__ZERO__", repr(bool(store_zero)))
        .replace("__LEAVE_TMP__", repr(bool(leave_tmp))),
        encoding="utf-8",
    )
    if os.name == "nt":
        wrapper = tmp_path / "fake_exiftool.cmd"
        wrapper.write_text(
            '@echo off\r\n"%s" "%s" %%*\r\n' % (sys.executable, impl), encoding="ascii"
        )
    else:
        wrapper = tmp_path / "fake_exiftool"
        wrapper.write_text(
            '#!/bin/sh\nexec "%s" "%s" "$@"\n' % (sys.executable, impl), encoding="ascii"
        )
        os.chmod(wrapper, 0o755)
    return wrapper


def _rate_payload(request_id, path, rating):
    payload = _request_payload(request_id, "rate", path)
    payload["rating"] = rating
    return payload


class TestRating:
    def _agent(self, env, exiftool=None):
        config = dict(env["config"])
        if exiftool is not None:
            config["exiftool"] = str(exiftool)
        return MoveAgent(config)

    def _heartbeat(self, env):
        path = env["spool"] / "_state" / "heartbeat.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def test_rate_writes_rating_and_heartbeat_advertises_op(self, env, tmp_path):
        agent = self._agent(env, _fake_exiftool(tmp_path))
        _write_media(env["media"] / "shot.jpg", "jpegdata")
        _enqueue(env, _rate_payload("a" * 32, "shot.jpg", 5))

        stats = agent.run_once()

        assert stats["completed"] == 1
        result = _result(env, "a" * 32)
        assert result["op"] == "rate"
        assert result["status"] == "completed"
        sidecar = env["media"] / "shot.jpg.rating.json"
        assert json.loads(sidecar.read_text()) == {"EXIF:Rating": 5, "XMP:Rating": 5}
        heartbeat = self._heartbeat(env)
        assert "rate" in heartbeat["ops"]
        assert heartbeat["exiftool_version"] == "13.10"

    def test_rate_without_exiftool_fails_and_is_not_advertised(self, env, monkeypatch):
        monkeypatch.setattr(_agent_mod.shutil, "which", lambda name: None)
        agent = self._agent(env)
        _write_media(env["media"] / "shot.jpg", "jpegdata")
        _enqueue(env, _rate_payload("b" * 32, "shot.jpg", 5))

        stats = agent.run_once()

        assert stats["failed"] == 1
        assert _result(env, "b" * 32, "failed")["error"] == "rating_tool_unavailable"
        heartbeat = self._heartbeat(env)
        assert heartbeat["ops"] == ["junk", "edit", "restore"]
        assert heartbeat["exiftool_version"] is None

    def test_rate_rejects_bad_inputs(self, env, tmp_path):
        agent = self._agent(env, _fake_exiftool(tmp_path))
        _write_media(env["media"] / "shot.png", "png")
        _write_media(env["media"] / "shot.jpg", "jpeg")
        _enqueue(env, _rate_payload("c" * 32, "shot.png", 5))
        _enqueue(env, _rate_payload("d" * 32, "shot.jpg", 9))
        _enqueue(env, _rate_payload("e" * 32, "shot.jpg", True))

        agent.run_once()

        assert _result(env, "c" * 32, "failed")["error"] == "unsupported_rating_type"
        assert _result(env, "d" * 32, "failed")["error"] == "invalid_rating"
        assert _result(env, "e" * 32, "failed")["error"] == "invalid_rating"

    def test_rate_rejects_file_in_quarantine(self, env, tmp_path):
        agent = self._agent(env, _fake_exiftool(tmp_path))
        _write_media(env["media"] / "_Junk" / "shot.jpg", "jpeg")
        _enqueue(env, _rate_payload("f" * 32, "_Junk/shot.jpg", 5))

        agent.run_once()

        assert _result(env, "f" * 32, "failed")["error"] == "already_quarantined"

    def test_tool_failure_reports_rating_write_failed(self, env, tmp_path):
        agent = self._agent(env, _fake_exiftool(tmp_path, fail=True))
        _write_media(env["media"] / "shot.jpg", "jpeg")
        _enqueue(env, _rate_payload("1" * 32, "shot.jpg", 5))

        agent.run_once()

        assert _result(env, "1" * 32, "failed")["error"] == "rating_write_failed"

    def test_readback_mismatch_reports_verify_failure(self, env, tmp_path):
        agent = self._agent(env, _fake_exiftool(tmp_path, store_zero=True))
        _write_media(env["media"] / "shot.jpg", "jpeg")
        _enqueue(env, _rate_payload("2" * 32, "shot.jpg", 5))

        agent.run_once()

        assert _result(env, "2" * 32, "failed")["error"] == "rating_verify_failed"

    def test_failed_write_removes_exiftool_temp_file(self, env, tmp_path):
        agent = self._agent(env, _fake_exiftool(tmp_path, fail=True, leave_tmp=True))
        _write_media(env["media"] / "shot.jpg", "jpeg")
        _enqueue(env, _rate_payload("4" * 32, "shot.jpg", 5))

        agent.run_once()

        assert _result(env, "4" * 32, "failed")["error"] == "rating_write_failed"
        # A leftover temp file would make every later attempt fail
        assert not (env["media"] / "shot.jpg_exiftool_tmp").exists()

    def test_stale_exiftool_temp_file_is_cleaned_before_writing(self, env, tmp_path):
        agent = self._agent(env, _fake_exiftool(tmp_path))
        _write_media(env["media"] / "shot.jpg", "jpeg")
        stale = env["media"] / "shot.jpg_exiftool_tmp"
        stale.write_text("stale partial rewrite")
        _enqueue(env, _rate_payload("5" * 32, "shot.jpg", 5))

        stats = agent.run_once()

        assert stats["completed"] == 1
        assert not stale.exists()

    def test_cancelled_rate_is_not_written(self, env, tmp_path):
        agent = self._agent(env, _fake_exiftool(tmp_path))
        _write_media(env["media"] / "shot.jpg", "jpeg")
        _enqueue(env, _rate_payload("3" * 32, "shot.jpg", 5))
        cancelled = env["instance_dir"] / "cancelled"
        cancelled.mkdir(parents=True, exist_ok=True)
        (cancelled / ("3" * 32 + ".cancel")).write_text("now")

        stats = agent.run_once()

        assert stats["cancelled"] == 1
        assert _result(env, "3" * 32)["status"] == "cancelled"
        assert not (env["media"] / "shot.jpg.rating.json").exists()

    def test_rate_is_applied_before_a_move_of_the_same_file(self, env, tmp_path):
        agent = self._agent(env, _fake_exiftool(tmp_path))
        _write_media(env["media"] / "shot.jpg", "jpeg")
        # The junk id sorts before the rate id, so only op ordering rates first
        _enqueue(env, _request_payload("0" * 32, "junk", "shot.jpg"))
        _enqueue(env, _rate_payload("f" * 32, "shot.jpg", 5))

        stats = agent.run_once()

        assert stats["completed"] == 2
        assert stats["failed"] == 0
        assert _result(env, "f" * 32)["status"] == "completed"
        assert (env["media"] / "_Junk" / "shot.jpg").exists()


# ─── CLI ─────────────────────────────────────────────────────────────────────


class TestCli:
    def test_once_and_loop_are_mutually_exclusive(self):
        with pytest.raises(SystemExit) as exc:
            _agent_mod.main(["--config", "unused.json", "--loop", "--once"])
        assert exc.value.code == 2


# ─── load_config ─────────────────────────────────────────────────────────────


INSTANCES = {
    "PhotoLibrary_01krscb3": {
        "media_root": "/media/x",
        "nas_path": "/volume1/x",
    }
}


class TestLoadConfig:
    def test_missing_spool_root_raises(self, tmp_path):
        cfg = tmp_path / "c.json"
        cfg.write_text(json.dumps({"instances": INSTANCES}))
        with pytest.raises(ValueError):
            load_config(str(cfg))

    def test_missing_instances_raises(self, tmp_path):
        cfg = tmp_path / "c.json"
        cfg.write_text(json.dumps({"spool_root": str(tmp_path)}))
        with pytest.raises(ValueError):
            load_config(str(cfg))

    def test_legacy_media_roots_rejected(self, tmp_path):
        cfg = tmp_path / "c.json"
        cfg.write_text(json.dumps({
            "spool_root": str(tmp_path / "spool"),
            "media_roots": {"/media/x": "/volume1/x"},
        }))
        with pytest.raises(ValueError, match="instances"):
            load_config(str(cfg))

    def test_invalid_instance_name_raises(self, tmp_path):
        cfg = tmp_path / "c.json"
        cfg.write_text(json.dumps({
            "spool_root": str(tmp_path / "spool"),
            "instances": {"bad name!": {"media_root": "/media/x", "nas_path": "/volume1/x"}},
        }))
        with pytest.raises(ValueError):
            load_config(str(cfg))

    @pytest.mark.parametrize("name", ["_PhotoLibrary_01krscb3", "@hidden", ".dot"])
    def test_reserved_instance_name_prefix_rejected(self, tmp_path, name):
        """@ . _ prefixes are skipped by discovery, so such a mapping would never run."""
        cfg = tmp_path / "c.json"
        cfg.write_text(json.dumps({
            "spool_root": str(tmp_path / "spool"),
            "instances": {name: {"media_root": "/media/x", "nas_path": "/volume1/x"}},
        }))
        with pytest.raises(ValueError):
            load_config(str(cfg))

    @pytest.mark.parametrize("entry", [
        "not-an-object",
        {},
        {"media_root": "/media/x"},
        {"nas_path": "/volume1/x"},
        {"media_root": "", "nas_path": "/volume1/x"},
        {"media_root": "/media/x", "nas_path": "  "},
        {"media_root": "/media/x", "nas_path": "/volume1/x", "extra": 1},
    ])
    def test_malformed_instance_entry_raises(self, tmp_path, entry):
        cfg = tmp_path / "c.json"
        cfg.write_text(json.dumps({
            "spool_root": str(tmp_path / "spool"),
            "instances": {"PhotoLibrary_01krscb3": entry},
        }))
        with pytest.raises(ValueError):
            load_config(str(cfg))

    def test_instances_loaded_per_instance(self, tmp_path):
        cfg = tmp_path / "c.json"
        cfg.write_text(json.dumps({
            "spool_root": str(tmp_path / "spool"),
            "instances": {
                "OneDrive_01AAAA": {"media_root": "/media/photo/OneDrive", "nas_path": "/volume1/a"},
                "OneDrive_01BBBB": {"media_root": "/media/photo/OneDrive", "nas_path": "/volume1/b"},
            },
        }))
        loaded = load_config(str(cfg))
        assert loaded["instances"] == {
            "OneDrive_01AAAA": {"media_root": "/media/photo/OneDrive", "nas_path": "/volume1/a"},
            "OneDrive_01BBBB": {"media_root": "/media/photo/OneDrive", "nas_path": "/volume1/b"},
        }
        assert "media_roots" not in loaded

    def test_valid_config_normalises_extensions(self, tmp_path):
        cfg = tmp_path / "c.json"
        cfg.write_text(json.dumps({
            "spool_root": str(tmp_path / "spool"),
            "instances": INSTANCES,
            "allowed_extensions": ["JPG", ".png"],
            "retention_days": 10,
        }))
        loaded = load_config(str(cfg))
        assert loaded["allowed_extensions"] == [".jpg", ".png"]
        assert loaded["retention_days"] == 10.0

    def test_exiftool_and_rating_config(self, tmp_path):
        cfg = tmp_path / "c.json"
        cfg.write_text(json.dumps({
            "spool_root": str(tmp_path / "spool"),
            "instances": INSTANCES,
            "exiftool": "/volume1/photo/scripts/exiftool/exiftool",
            "rating_extensions": ["JPG"],
        }))
        loaded = load_config(str(cfg))
        assert loaded["exiftool"] == "/volume1/photo/scripts/exiftool/exiftool"
        assert loaded["rating_extensions"] == [".jpg"]

    def test_blank_exiftool_raises(self, tmp_path):
        cfg = tmp_path / "c.json"
        cfg.write_text(json.dumps({
            "spool_root": str(tmp_path / "spool"),
            "instances": INSTANCES,
            "exiftool": "   ",
        }))
        with pytest.raises(ValueError):
            load_config(str(cfg))

    def test_state_dir_inside_spool_root_raises(self, tmp_path):
        cfg = tmp_path / "c.json"
        cfg.write_text(json.dumps({
            "spool_root": str(tmp_path / "spool"),
            "instances": INSTANCES,
            "state_dir": str(tmp_path / "spool" / "state"),
        }))
        with pytest.raises(ValueError):
            load_config(str(cfg))

    def test_state_dir_equal_to_spool_root_raises(self, tmp_path):
        cfg = tmp_path / "c.json"
        spool = tmp_path / "spool"
        spool.mkdir()
        cfg.write_text(json.dumps({
            "spool_root": str(spool),
            "instances": INSTANCES,
            "state_dir": str(spool),
        }))
        with pytest.raises(ValueError):
            load_config(str(cfg))


# ─── happy paths ─────────────────────────────────────────────────────────────


class TestJunkAndEdit:
    def test_junk_moves_file_to_junk_folder(self, env):
        media = env["media"]
        src = _write_media(media / "2024" / "img.jpg")
        _enqueue(env, _request_payload(_rid(), "junk", "2024/img.jpg"))

        stats = env["agent"].run_once()

        assert stats["completed"] == 1
        assert not src.exists()
        dest = media / "_Junk" / "img.jpg"
        assert dest.exists()
        result = _result(env, _rid())
        assert result["status"] == "completed"
        assert result["dest_path"] == "_Junk/img.jpg"
        assert result["op"] == "junk"
        assert result["helper_version"]
        assert list((env["instance_dir"] / "inbox").glob("*.json")) == []
        # Heartbeat written at spool root
        hb = env["spool"] / "_state" / "heartbeat.json"
        assert hb.exists()
        assert json.loads(hb.read_text())["phase"] == "idle"

    def test_junk_collision_suffix(self, env):
        media = env["media"]
        _write_media(media / "_Junk" / "img.jpg", "old")
        _write_media(media / "_Junk" / "img_1.jpg", "older")
        src = _write_media(media / "img.jpg", "new")
        _enqueue(env, _request_payload(_rid(), "junk", "img.jpg"))
        env["agent"].run_once()
        assert not src.exists()
        assert (media / "_Junk" / "img_2.jpg").read_text() == "new"
        assert _result(env, _rid())["dest_path"] == "_Junk/img_2.jpg"

    def test_edit_overwrites_existing(self, env):
        media = env["media"]
        existing = _write_media(media / "_Edit" / "img.jpg", "old")
        src = _write_media(media / "img.jpg", "new")
        _enqueue(env, _request_payload(_rid(), "edit", "img.jpg"))
        env["agent"].run_once()
        assert not src.exists()
        assert existing.read_text() == "new"
        assert _result(env, _rid())["dest_path"] == "_Edit/img.jpg"

    def test_junk_of_quarantined_file_rejected(self, env):
        media = env["media"]
        _write_media(media / "_Junk" / "img.jpg")
        _enqueue(env, _request_payload(_rid(), "junk", "_Junk/img.jpg"))
        env["agent"].run_once()
        assert _result(env, _rid(), "failed")["error"] == "already_quarantined"

    def test_multiple_instances_processed_separately(self, env, tmp_path):
        media = env["media"]
        other_media = tmp_path / "nas_media_other"
        other_media.mkdir()
        other_dir = env["spool"] / "OtherInstance_12345678"
        (other_dir / "inbox").mkdir(parents=True)
        config = dict(env["config"])
        config["instances"] = dict(config["instances"])
        config["instances"]["OtherInstance_12345678"] = {
            "media_root": MEDIA_ROOT_KEY,
            "nas_path": str(other_media),
        }
        agent = MoveAgent(config)
        _write_media(media / "a.jpg")
        _write_media(other_media / "b.jpg")
        _enqueue(env, _request_payload(_rid("a"), "junk", "a.jpg"))
        payload_b = _request_payload(_rid("b"), "junk", "b.jpg", instance="OtherInstance_12345678")
        (other_dir / "inbox" / f"{_rid('b')}.json").write_text(json.dumps(payload_b))
        stats = agent.run_once()
        assert stats["completed"] == 2
        assert (media / "_Junk" / "a.jpg").exists()
        assert (other_media / "_Junk" / "b.jpg").exists()
        assert _result(env, _rid("a"))["status"] == "completed"
        res_b = json.loads((other_dir / "done" / f"{_rid('b')}.json").read_text())
        assert res_b["status"] == "completed"


class TestInstanceMapping:
    """The helper resolves each request through its own spool instance mapping."""

    def _agent_for(self, env, tmp_path, extra_instances):
        config = dict(env["config"])
        config["instances"] = dict(config["instances"], **extra_instances)
        config["spool_root"] = str(env["spool"])
        config["state_dir"] = str(tmp_path / "state_multi")
        return MoveAgent(config)

    def test_mismatched_media_root_rejected(self, env):
        src = _write_media(env["media"] / "img.jpg")
        _enqueue(env, _request_payload(_rid(), "junk", "img.jpg", media_root="/media/elsewhere"))
        stats = env["agent"].run_once()
        assert stats["failed"] == 1
        assert _result(env, _rid(), "failed")["error"] == "media_root_mismatch"
        assert src.exists()

    def test_unconfigured_instance_rejected(self, env):
        other = "Unmapped_0123456789"
        (env["spool"] / other / "inbox").mkdir(parents=True)
        src = _write_media(env["media"] / "img.jpg")
        payload = _request_payload(_rid(), "junk", "img.jpg", instance=other)
        (env["spool"] / other / "inbox" / f"{_rid()}.json").write_text(json.dumps(payload))
        stats = env["agent"].run_once()
        assert stats["failed"] == 1
        result = json.loads((env["spool"] / other / "failed" / f"{_rid()}.json").read_text())
        assert result["error"] == "unknown_instance"
        assert src.exists()

    def test_same_media_root_string_resolves_per_instance(self, env, tmp_path):
        """Two HAs sharing an HA-side base_folder can map to different NAS trees."""
        media_a = env["media"]
        media_b = tmp_path / "nas_media_b"
        media_b.mkdir()
        other = "OneDrive_01BBBBBBBB"
        (env["spool"] / other / "inbox").mkdir(parents=True)
        agent = self._agent_for(
            env, tmp_path,
            {other: {"media_root": MEDIA_ROOT_KEY, "nas_path": str(media_b)}},
        )
        _write_media(media_a / "img.jpg", "A")
        _write_media(media_b / "img.jpg", "B")
        _enqueue(env, _request_payload(_rid("a"), "junk", "img.jpg"))
        payload_b = _request_payload(_rid("b"), "junk", "img.jpg", instance=other)
        (env["spool"] / other / "inbox" / f"{_rid('b')}.json").write_text(json.dumps(payload_b))
        stats = agent.run_once()
        assert stats["completed"] == 2
        assert (media_a / "_Junk" / "img.jpg").read_text() == "A"
        assert (media_b / "_Junk" / "img.jpg").read_text() == "B"
        # instance B's request cannot reach instance A's tree (and vice versa)
        _write_media(media_a / "only_a.jpg", "secret")
        payload = _request_payload(_rid("c"), "junk", "only_a.jpg", instance=other)
        (env["spool"] / other / "inbox" / f"{_rid('c')}.json").write_text(json.dumps(payload))
        stats = agent.run_once()
        assert stats["failed"] == 1
        result = json.loads((env["spool"] / other / "failed" / f"{_rid('c')}.json").read_text())
        assert result["error"] == "not_found"
        assert (media_a / "only_a.jpg").exists()
        assert not (media_a / "_Junk" / "only_a.jpg").exists()

    def test_rate_uses_instance_mapping(self, env, tmp_path):
        media_a = env["media"]
        media_b = tmp_path / "nas_media_b"
        media_b.mkdir()
        other = "OneDrive_01BBBBBBBB"
        (env["spool"] / other / "inbox").mkdir(parents=True)
        agent = self._agent_for(
            env, tmp_path,
            {other: {"media_root": MEDIA_ROOT_KEY, "nas_path": str(media_b)}},
        )
        _write_media(media_a / "shot.jpg", "jpegA")
        shot_b = _write_media(media_b / "shot.jpg", "jpegB")
        payload = _rate_payload(_rid("b"), "shot.jpg", 5)
        payload["instance"] = other
        (env["spool"] / other / "inbox" / f"{_rid('b')}.json").write_text(json.dumps(payload))
        agent.exiftool = None
        stats = agent.run_once()
        # no exiftool configured -> rate rejected, but resolved through the right mapping
        result = json.loads((env["spool"] / other / "failed" / f"{_rid('b')}.json").read_text())
        assert result["error"] == "rating_tool_unavailable"
        assert shot_b.exists() and (media_a / "shot.jpg").exists()


class TestRestore:
    def test_restore_moves_back_and_creates_parents(self, env):
        media = env["media"]
        quarantined = _write_media(media / "_Junk" / "img.jpg")
        _enqueue(env, _request_payload(_rid(), "restore", "_Junk/img.jpg", restore_target="2024/06/img.jpg"))
        env["agent"].run_once()
        dest = media / "2024" / "06" / "img.jpg"
        assert not quarantined.exists()
        assert dest.exists()
        result = _result(env, _rid())
        assert result["status"] == "completed"
        assert result["dest_path"] == "2024/06/img.jpg"

    def test_restore_destination_exists_fails(self, env):
        media = env["media"]
        _write_media(media / "_Junk" / "img.jpg")
        _write_media(media / "img.jpg", "current")
        _enqueue(env, _request_payload(_rid(), "restore", "_Junk/img.jpg", restore_target="img.jpg"))
        env["agent"].run_once()
        assert _result(env, _rid(), "failed")["error"] == "dest_exists"
        assert (media / "img.jpg").read_text() == "current"

    def test_restore_source_not_in_quarantine_fails(self, env):
        media = env["media"]
        _write_media(media / "img.jpg")
        _enqueue(env, _request_payload(_rid(), "restore", "img.jpg", restore_target="x/img.jpg"))
        env["agent"].run_once()
        assert _result(env, _rid(), "failed")["error"] == "not_quarantined"

    def test_restore_is_pinned_to_recorded_origin(self, env):
        media = env["media"]
        _write_media(media / "2024" / "img.jpg")
        _enqueue(env, _request_payload(_rid("a"), "junk", "2024/img.jpg"))
        stats = env["agent"].run_once()
        assert stats["completed"] == 1

        # A restore to any other unused path is refused
        rid2 = _rid("b")
        _enqueue(
            env,
            _request_payload(rid2, "restore", "_Junk/img.jpg", restore_target="Other/renamed.jpg"),
        )
        stats2 = env["agent"].run_once()
        assert stats2["failed"] == 1
        assert _result(env, rid2, "failed")["error"] == "restore_target_mismatch"
        assert (media / "_Junk" / "img.jpg").exists()

        # Restoring to the recorded origin succeeds
        rid3 = _rid("c")
        _enqueue(
            env,
            _request_payload(rid3, "restore", "_Junk/img.jpg", restore_target="2024/img.jpg"),
        )
        env["agent"].run_once()
        assert _result(env, rid3)["status"] == "completed"
        assert (media / "2024" / "img.jpg").read_text() == "data"

    def test_restore_without_recorded_origin_is_legacy_allowed(self, env):
        media = env["media"]
        _write_media(media / "_Junk" / "old.jpg")
        _enqueue(
            env,
            _request_payload(_rid("d"), "restore", "_Junk/old.jpg", restore_target="new/old.jpg"),
        )

        stats = env["agent"].run_once()

        assert stats["completed"] == 1
        assert (media / "new" / "old.jpg").exists()

    def test_restore_target_inside_quarantine_rejected(self, env):
        media = env["media"]
        _write_media(media / "_Junk" / "img.jpg")
        _enqueue(env, _request_payload(_rid(), "restore", "_Junk/img.jpg", restore_target="_Junk/img.jpg"))
        env["agent"].run_once()
        assert _result(env, _rid(), "failed")["error"] == "invalid_restore_target"

    @pytest.mark.parametrize("content", ["{corrupt", "[]", "\xff\xfe\x00"])
    def test_restore_with_unreadable_ledger_fails_closed(self, env, content):
        media = env["media"]
        rid = _rid("e")
        _write_media(media / "_Junk" / "img.jpg")
        env["state_dir"].mkdir(parents=True, exist_ok=True)
        ledger = env["state_dir"] / _agent_mod.ORIGINS_FILE
        ledger.write_text(content, encoding="latin-1")

        _enqueue(
            env,
            _request_payload(rid, "restore", "_Junk/img.jpg", restore_target="anywhere/img.jpg"),
        )
        stats = env["agent"].run_once()

        # The ledger exists but cannot be trusted: never fall back to the
        # unpinned legacy restore path
        assert stats["failed"] == 1
        assert _result(env, rid, "failed")["error"] == "restore_origin_unreadable"
        assert (media / "_Junk" / "img.jpg").exists()
        assert not (media / "anywhere").exists()

    def test_move_completes_with_corrupt_ledger_and_leaves_it_untouched(self, env):
        media = env["media"]
        env["state_dir"].mkdir(parents=True, exist_ok=True)
        ledger = env["state_dir"] / _agent_mod.ORIGINS_FILE
        ledger.write_text("{corrupt", encoding="latin-1")

        _write_media(media / "img.jpg")
        _enqueue(env, _request_payload(_rid("a"), "junk", "img.jpg"))
        stats = env["agent"].run_once()

        assert stats["completed"] == 1
        assert (media / "_Junk" / "img.jpg").exists()
        assert ledger.read_text(encoding="latin-1") == "{corrupt"


# ─── validation / rejection ──────────────────────────────────────────────────


class TestValidation:
    def test_path_traversal_rejected(self, env):
        media = env["media"]
        _write_media(media / "keep.jpg")  # a populated root, so it is not "unavailable"
        outside = _write_media(env["spool"].parent / "outside.jpg")
        _enqueue(env, _request_payload(_rid(), "junk", "../outside.jpg"))
        env["agent"].run_once()
        assert _result(env, _rid(), "failed")["error"] == "invalid_path"
        assert outside.exists()

    def test_absolute_path_rejected(self, env):
        _write_media(env["media"] / "keep.jpg")
        _enqueue(env, _request_payload(_rid(), "junk", "/etc/passwd"))
        env["agent"].run_once()
        assert _result(env, _rid(), "failed")["error"] == "invalid_path"

    def test_backslash_path_rejected(self, env):
        _write_media(env["media"] / "keep.jpg")
        _enqueue(env, _request_payload(_rid(), "junk", "a\\b.jpg"))
        env["agent"].run_once()
        assert _result(env, _rid(), "failed")["error"] == "invalid_path"

    def test_symlink_source_rejected(self, env):
        media = env["media"]
        real = _write_media(media / "real.jpg")
        _symlink_or_skip(real, media / "link.jpg")
        _enqueue(env, _request_payload(_rid(), "junk", "link.jpg"))
        env["agent"].run_once()
        assert _result(env, _rid(), "failed")["error"] == "symlink_rejected"
        assert real.exists()

    def test_symlinked_parent_escaping_root_rejected(self, env, tmp_path):
        media = env["media"]
        outside_dir = tmp_path / "outside"
        outside_dir.mkdir()
        outside_file = _write_media(outside_dir / "img.jpg")
        _symlink_or_skip(outside_dir, media / "linkdir")
        _enqueue(env, _request_payload(_rid(), "junk", "linkdir/img.jpg"))
        env["agent"].run_once()
        assert _result(env, _rid(), "failed")["error"] == "path_outside_root"
        assert outside_file.exists()

    def test_missing_source_fails(self, env):
        _write_media(env["media"] / "keep.jpg")  # the library is populated
        _enqueue(env, _request_payload(_rid(), "junk", "missing.jpg"))
        env["agent"].run_once()
        assert _result(env, _rid(), "failed")["error"] == "not_found"

    def test_media_root_not_mapped_to_instance(self, env):
        _write_media(env["media"] / "img.jpg")
        _enqueue(env, _request_payload(_rid(), "junk", "img.jpg", media_root="/media/unknown"))
        env["agent"].run_once()
        assert _result(env, _rid(), "failed")["error"] == "media_root_mismatch"
        assert (env["media"] / "img.jpg").exists()

    def test_unsupported_version(self, env):
        _write_media(env["media"] / "img.jpg")
        _enqueue(env, _request_payload(_rid(), "junk", "img.jpg", version=1))
        env["agent"].run_once()
        assert _result(env, _rid(), "failed")["error"] == "unsupported_version"

    def test_request_id_mismatch_filename(self, env):
        _write_media(env["media"] / "img.jpg")
        payload = _request_payload(_rid("b"), "junk", "img.jpg")
        _enqueue(env, payload, )  # written under _rid("b") by default; now rename to callers id
        # Put a payload with mismatching id under a valid filename
        (env["instance_dir"] / "inbox" / f"{_rid('b')}.json").unlink()
        (env["instance_dir"] / "inbox" / f"{_rid('a')}.json").write_text(json.dumps(payload))
        env["agent"].run_once()
        assert _result(env, _rid("a"), "failed")["error"] == "invalid_request_id"

    def test_instance_mismatch(self, env):
        _write_media(env["media"] / "img.jpg")
        _enqueue(env, _request_payload(_rid(), "junk", "img.jpg", instance="Other_12345678"))
        env["agent"].run_once()
        assert _result(env, _rid(), "failed")["error"] == "instance_mismatch"

    def test_unsupported_op(self, env):
        _write_media(env["media"] / "img.jpg")
        _enqueue(env, _request_payload(_rid(), "rename", "img.jpg"))
        env["agent"].run_once()
        assert _result(env, _rid(), "failed")["error"] == "unsupported_op"

    def test_unsupported_extension(self, env):
        media = env["media"]
        _write_media(media / "notes.txt")
        env["agent"].allowed_extensions = {".jpg"}
        _enqueue(env, _request_payload(_rid(), "junk", "notes.txt"))
        env["agent"].run_once()
        assert _result(env, _rid(), "failed")["error"] == "unsupported_extension"
        assert (media / "notes.txt").exists()

    def test_malformed_json_writes_failed_result(self, env):
        (env["instance_dir"] / "inbox" / f"{_rid()}.json").write_text("{not json", encoding="utf-8")
        env["agent"].run_once()
        assert _result(env, _rid(), "failed")["error"] == "invalid_json"

    def test_non_json_and_tmp_files_ignored(self, env):
        inbox = env["instance_dir"] / "inbox"
        (inbox / "foo.json.tmp").write_text("{}")
        (inbox / "readme.txt").write_text("x")
        stats = env["agent"].run_once()
        assert stats["processed"] == 0
        assert (inbox / "readme.txt").exists()


# ─── cancel / recovery / retention ───────────────────────────────────────────


class TestCancelRecoveryRetention:
    def test_cancel_marker_skips_move(self, env):
        media = env["media"]
        src = _write_media(media / "img.jpg")
        _enqueue(env, _request_payload(_rid(), "junk", "img.jpg"))
        (env["instance_dir"] / "cancelled" / f"{_rid()}.cancel").write_text("now")
        stats = env["agent"].run_once()
        assert stats["cancelled"] == 1
        assert src.exists()
        assert _result(env, _rid())["status"] == "cancelled"

    def test_processing_leftover_is_recovered(self, env):
        media = env["media"]
        src = _write_media(media / "img.jpg")
        _enqueue(env, _request_payload(_rid(), "junk", "img.jpg"), subdir="processing")
        stats = env["agent"].run_once()
        assert stats["completed"] == 1
        assert not src.exists()
        assert (media / "_Junk" / "img.jpg").exists()

    def test_old_results_pruned(self, env):
        media = env["media"]
        _write_media(media / "img.jpg")
        _enqueue(env, _request_payload(_rid(), "junk", "img.jpg"))
        env["agent"].run_once()
        done_file = env["instance_dir"] / "done" / f"{_rid()}.json"
        old = time.time() - 40 * 86400
        os.utime(done_file, (old, old))
        stats = env["agent"].run_once()
        assert stats["pruned"] == 1
        assert not done_file.exists()


# ─── journal recovery / durable results ──────────────────────────────────────


def _journal(env, request_id, state, op, path, dest, media_root=MEDIA_ROOT_KEY):
    journal = {
        "version": 1,
        "request_id": request_id,
        "state": state,
        "op": op,
        "media_root": media_root,
        "path": path,
        "dest": dest,
        "updated_at": "2026-12-19T18:00:00Z",
    }
    directory = env["state_dir"]
    directory.mkdir(parents=True, exist_ok=True)
    path_obj = directory / f"{request_id}.journal"
    path_obj.write_text(json.dumps(journal), encoding="utf-8")
    return path_obj


class TestJournalRecovery:
    def test_interrupted_move_replays_outcome_from_journal(self, env):
        """Crash after the move but before the result: journal state 'moved'
        must publish the completion instead of re-probing and reporting not_found."""
        media = env["media"]
        rid = _rid("a")
        dest = _write_media(media / "_Junk" / "img.jpg", "moved")
        _enqueue(env, _request_payload(rid, "junk", "img.jpg"), subdir="processing")
        _journal(env, rid, "moved", "junk", "img.jpg", "_Junk/img.jpg")

        stats = env["agent"].run_once()

        assert stats["completed"] == 1
        result = _result(env, rid)
        assert result["status"] == "completed"
        assert result["dest_path"] == "_Junk/img.jpg"
        assert dest.read_text() == "moved"
        processing = env["instance_dir"] / "processing"
        assert list(processing.glob("*.json")) == []
        assert list(env["state_dir"].glob("*.journal")) == []

    def test_interrupted_move_without_dest_reexecutes(self, env):
        media = env["media"]
        rid = _rid("b")
        src = _write_media(media / "img.jpg", "data")
        _enqueue(env, _request_payload(rid, "junk", "img.jpg"), subdir="processing")
        _journal(env, rid, "executing", "junk", "img.jpg", "_Junk/img.jpg")

        stats = env["agent"].run_once()

        assert stats["completed"] == 1
        assert not src.exists()
        assert (media / "_Junk" / "img.jpg").read_text() == "data"
        assert _result(env, rid)["dest_path"] == "_Junk/img.jpg"

    def test_interrupted_move_finishes_when_dest_already_present(self, env):
        """Crash after a cross-volume copy was published but before the source
        unlink: the destination proves the move happened."""
        media = env["media"]
        rid = _rid("c")
        src = _write_media(media / "img.jpg", "data")
        dest = _write_media(media / "_Junk" / "img.jpg", "data")
        _enqueue(env, _request_payload(rid, "junk", "img.jpg"), subdir="processing")
        _journal(env, rid, "executing", "junk", "img.jpg", "_Junk/img.jpg")

        stats = env["agent"].run_once()

        assert stats["completed"] == 1
        assert not src.exists()
        assert dest.read_text() == "data"
        assert _result(env, rid)["status"] == "completed"

    def test_interrupted_move_missing_both_reports_not_found(self, env):
        rid = _rid("d")
        _write_media(env["media"] / "other.jpg")  # a populated root: absence is real
        _enqueue(env, _request_payload(rid, "junk", "img.jpg"), subdir="processing")
        _journal(env, rid, "executing", "junk", "img.jpg", "_Junk/img.jpg")

        stats = env["agent"].run_once()

        assert stats["failed"] == 1
        assert _result(env, rid, "failed")["error"] == "not_found"
        assert list(env["state_dir"].glob("*.journal")) == []

    def test_result_write_failure_keeps_request_for_retry(self, env, monkeypatch):
        media = env["media"]
        rid = _rid("e")
        src = _write_media(media / "img.jpg", "data")
        _enqueue(env, _request_payload(rid, "junk", "img.jpg"))
        processing = env["instance_dir"] / "processing"

        original_write_json = _agent_mod.SafeDir.write_json
        state = {"failed_once": False}

        def flaky_write_json(self_dir, name, payload, mode=0o644):
            if (
                self_dir._path
                and os.path.basename(self_dir._path) == "done"
                and not state["failed_once"]
            ):
                state["failed_once"] = True
                raise OSError(errno.EIO, "simulated result write failure")
            return original_write_json(self_dir, name, payload, mode)

        monkeypatch.setattr(_agent_mod.SafeDir, "write_json", flaky_write_json)

        stats = env["agent"].run_once()
        assert stats["completed"] == 0
        assert not (env["instance_dir"] / "done" / f"{rid}.json").exists()
        # The move happened; request + journal are retained for the next pass
        assert not src.exists()
        assert (processing / f"{rid}.json").exists()
        assert (env["state_dir"] / f"{rid}.journal").exists()

        stats = env["agent"].run_once()
        assert stats["completed"] == 1
        assert _result(env, rid)["status"] == "completed"
        assert _result(env, rid)["dest_path"] == "_Junk/img.jpg"
        assert list(processing.glob("*.json")) == []
        assert list(env["state_dir"].glob("*.journal")) == []

    def test_forged_journal_in_spool_is_ignored(self, env):
        """Journals live in private helper state; one planted in the HA-writable
        processing folder has no effect."""
        media = env["media"]
        rid = _rid("1")
        src = _write_media(media / "img.jpg", "real")
        _write_media(media / "_Junk" / "evil.jpg", "decoy")
        _enqueue(env, _request_payload(rid, "junk", "img.jpg"), subdir="processing")
        forged = {
            "version": 1, "request_id": rid, "state": "moved", "op": "junk",
            "media_root": MEDIA_ROOT_KEY, "path": "img.jpg", "dest": "_Junk/evil.jpg",
        }
        (env["instance_dir"] / "processing" / f"{rid}.journal").write_text(
            json.dumps(forged), encoding="utf-8"
        )

        stats = env["agent"].run_once()

        assert stats["completed"] == 1
        assert _result(env, rid)["dest_path"] == "_Junk/img.jpg"
        assert not src.exists()
        assert (media / "_Junk" / "img.jpg").read_text() == "real"
        assert (media / "_Junk" / "evil.jpg").read_text() == "decoy"

    def test_recovery_does_not_unlink_source_for_unrelated_destination(self, env):
        """If something other than this source's published copy occupies the
        journal destination, the source is re-planned instead of unlinked."""
        media = env["media"]
        rid = _rid("2")
        src = _write_media(media / "img.jpg", "new content")
        other = _write_media(media / "_Junk" / "img.jpg", "unrelated older file")
        _enqueue(env, _request_payload(rid, "junk", "img.jpg"), subdir="processing")
        _journal(env, rid, "executing", "junk", "img.jpg", "_Junk/img.jpg")

        stats = env["agent"].run_once()

        assert stats["completed"] == 1
        assert not src.exists()
        # Unrelated destination untouched; source moved to the next free name
        assert other.read_text() == "unrelated older file"
        assert (media / "_Junk" / "img_1.jpg").read_text() == "new content"
        assert _result(env, rid)["dest_path"] == "_Junk/img_1.jpg"

    def test_recovery_rejects_journal_destination_outside_junk(self, env):
        media = env["media"]
        rid = _rid("3")
        src = _write_media(media / "img.jpg", "data")
        _enqueue(env, _request_payload(rid, "junk", "img.jpg"), subdir="processing")
        _journal(env, rid, "moved", "junk", "img.jpg", "Other/img.jpg")

        stats = env["agent"].run_once()

        assert stats["completed"] == 1
        assert not src.exists()
        assert (media / "_Junk" / "img.jpg").exists()
        assert _result(env, rid)["dest_path"] == "_Junk/img.jpg"

    def test_recovery_rejects_symlinked_source(self, env):
        media = env["media"]
        rid = _rid("4")
        outside = _write_media(env["spool"].parent / "outside.jpg", "precious")
        _symlink_or_skip(outside, media / "link.jpg")
        _enqueue(env, _request_payload(rid, "junk", "link.jpg"), subdir="processing")
        _journal(env, rid, "executing", "junk", "link.jpg", "_Junk/link.jpg")

        env["agent"].run_once()

        assert outside.read_text() == "precious"
        assert _result(env, rid, "failed")["error"] == "symlink_rejected"

    def test_recovery_does_not_unlink_source_on_matching_size_and_mtime(self, env):
        """Identical size and mtime are not proof the destination is our copy."""
        media = env["media"]
        rid = _rid("5")
        src = _write_media(media / "img.jpg", "AAAA")
        dest = _write_media(media / "_Junk" / "img.jpg", "BBBB")
        os.utime(dest, ns=(os.stat(src).st_atime_ns, os.stat(src).st_mtime_ns))
        _enqueue(env, _request_payload(rid, "junk", "img.jpg"), subdir="processing")
        _journal(env, rid, "executing", "junk", "img.jpg", "_Junk/img.jpg")

        stats = env["agent"].run_once()

        assert stats["completed"] == 1
        # Unrelated destination untouched, source moved to the next free name
        assert dest.read_text() == "BBBB"
        assert (media / "_Junk" / "img_1.jpg").read_text() == "AAAA"
        assert not src.exists()
        assert _result(env, rid)["dest_path"] == "_Junk/img_1.jpg"

    def test_edit_recovery_replays_moved_journal_when_source_reappears(self, env):
        """A moved edit is published: a file that reappeared at the source must
        not overwrite the edited copy in _Edit."""
        media = env["media"]
        rid = _rid("6")
        edited = _write_media(media / "_Edit" / "img.jpg", "edited")
        new_src = _write_media(media / "img.jpg", "newer original")
        _enqueue(env, _request_payload(rid, "edit", "img.jpg"), subdir="processing")
        _journal(env, rid, "moved", "edit", "img.jpg", "_Edit/img.jpg")

        stats = env["agent"].run_once()

        assert stats["completed"] == 1
        assert edited.read_text() == "edited"
        assert new_src.read_text() == "newer original"
        assert _result(env, rid)["dest_path"] == "_Edit/img.jpg"


# ─── destination races ───────────────────────────────────────────────────────


class TestDestinationRaces:
    def test_junk_destination_created_after_plan_is_not_overwritten(self, env, monkeypatch):
        media = env["media"]
        rid = _rid("7")
        src = _write_media(media / "img.jpg", "ours")
        other = _write_media(media / "_Junk" / "img.jpg", "theirs")
        agent = env["agent"]
        real_plan = agent._plan

        def racing_plan(op, nas_root, media_root, request):
            planned = real_plan(op, nas_root, media_root, request)
            _write_media(media / "_Junk" / "img.jpg", "theirs")  # writer wins the race
            return planned

        monkeypatch.setattr(agent, "_plan", racing_plan)
        _enqueue(env, _request_payload(rid, "junk", "img.jpg"))

        stats = agent.run_once()

        assert stats["completed"] == 1
        assert other.read_text() == "theirs"
        assert (media / "_Junk" / "img_1.jpg").read_text() == "ours"
        assert not src.exists()
        assert _result(env, rid)["dest_path"] == "_Junk/img_1.jpg"

    def test_restore_target_created_after_plan_fails_without_overwrite(self, env, monkeypatch):
        media = env["media"]
        rid = _rid("8")
        quarantined = _write_media(media / "_Junk" / "img.jpg", "quarantined")
        agent = env["agent"]
        real_plan = agent._plan

        def racing_plan(op, nas_root, media_root, request):
            planned = real_plan(op, nas_root, media_root, request)
            _write_media(media / "img.jpg", "new file")
            return planned

        monkeypatch.setattr(agent, "_plan", racing_plan)
        _enqueue(env, _request_payload(rid, "restore", "_Junk/img.jpg", restore_target="img.jpg"))

        stats = agent.run_once()

        assert stats["failed"] == 1
        assert _result(env, rid, "failed")["error"] == "dest_exists"
        assert (media / "img.jpg").read_text() == "new file"
        assert quarantined.read_text() == "quarantined"

    def test_published_move_with_stuck_source_is_retried_not_failed(self, env, monkeypatch):
        media = env["media"]
        rid = _rid("9")
        src = _write_media(media / "img.jpg", "data")
        _enqueue(env, _request_payload(rid, "junk", "img.jpg"))
        real_unlink = os.unlink
        state = {"failed": False}

        def flaky_unlink(path, *args, **kwargs):
            if not state["failed"] and str(path) == str(src):
                state["failed"] = True
                raise OSError(errno.EACCES, "busy", str(path))
            return real_unlink(path, *args, **kwargs)

        monkeypatch.setattr(_agent_mod.os, "unlink", flaky_unlink)
        agent = env["agent"]

        first = agent.run_once()
        assert first["completed"] == 0 and first["failed"] == 0
        assert not (env["instance_dir"] / "done" / f"{rid}.json").exists()
        assert not (env["instance_dir"] / "failed" / f"{rid}.json").exists()
        assert (env["instance_dir"] / "processing" / f"{rid}.json").exists()
        assert (env["state_dir"] / f"{rid}.journal").exists()
        assert src.read_text() == "data"

        monkeypatch.setattr(_agent_mod.os, "unlink", real_unlink)
        second = agent.run_once()
        assert second["completed"] == 1
        assert _result(env, rid)["dest_path"] == "_Junk/img.jpg"
        assert (media / "_Junk" / "img.jpg").read_text() == "data"
        assert not src.exists()

    def test_collision_stepped_destination_is_journaled_before_publish(self, env, monkeypatch):
        media = env["media"]
        rid = _rid("b")
        _write_media(media / "img.jpg", "ours")
        _write_media(media / "_Junk" / "img.jpg", "theirs")
        agent = env["agent"]
        real_plan = agent._plan

        def racing_plan(op, nas_root, media_root, request):
            planned = real_plan(op, nas_root, media_root, request)
            _write_media(media / "_Junk" / "img.jpg", "theirs")
            return planned

        def stop_publish(src, dest):
            raise _agent_mod.RequestError("move_failed", "stop before publish", retry=True)

        monkeypatch.setattr(agent, "_plan", racing_plan)
        monkeypatch.setattr(agent, "_publish_exclusive", stop_publish)
        _enqueue(env, _request_payload(rid, "junk", "img.jpg"))

        agent.run_once()

        journal = json.loads((env["state_dir"] / f"{rid}.journal").read_text())
        assert journal["dest"] == "_Junk/img_1.jpg"
        assert (media / "_Junk" / "img.jpg").read_text() == "theirs"

    def test_unavailable_media_root_with_journal_is_deferred(self, env, tmp_path):
        media = env["media"]
        rid = _rid("c")
        _write_media(media / "_Junk" / "img.jpg", "moved")
        _enqueue(env, _request_payload(rid, "junk", "img.jpg"), subdir="processing")
        _journal(env, rid, "moved", "junk", "img.jpg", "_Junk/img.jpg")

        gone = tmp_path / "media_gone"
        media.rename(gone)
        try:
            stats = env["agent"].run_once()
        finally:
            gone.rename(media)
        # The journal may record a completed move: keep the request for replay
        assert stats["completed"] == 0 and stats["failed"] == 0
        assert (env["instance_dir"] / "processing" / f"{rid}.json").exists()
        assert (env["state_dir"] / f"{rid}.journal").exists()

        stats2 = env["agent"].run_once()
        assert stats2["completed"] == 1
        assert _result(env, rid)["dest_path"] == "_Junk/img.jpg"

    def test_empty_media_root_with_journal_is_deferred(self, env, tmp_path):
        """An unmounted volume can leave its mountpoint present but empty."""
        media = env["media"]
        rid = _rid("f")
        moved = _write_media(media / "_Junk" / "img.jpg", "moved")
        _enqueue(env, _request_payload(rid, "junk", "img.jpg"), subdir="processing")
        _journal(env, rid, "moved", "junk", "img.jpg", "_Junk/img.jpg")
        holding = tmp_path / "holding"
        holding.mkdir()
        moved.rename(holding / "img.jpg")
        (media / "_Junk").rmdir()
        assert list(media.iterdir()) == []

        stats = env["agent"].run_once()

        # Must not report not_found and discard the journal of a finished move
        assert stats["completed"] == 0 and stats["failed"] == 0
        assert (env["instance_dir"] / "processing" / f"{rid}.json").exists()
        assert (env["state_dir"] / f"{rid}.journal").exists()

        (media / "_Junk").mkdir()
        (holding / "img.jpg").rename(media / "_Junk" / "img.jpg")
        stats2 = env["agent"].run_once()
        assert stats2["completed"] == 1
        assert _result(env, rid)["dest_path"] == "_Junk/img.jpg"
        assert rid not in env["agent"]._deferred_warned

    def test_empty_media_root_without_journal_is_unavailable(self, env):
        media = env["media"]
        rid = _rid("e")
        _write_media(media / "img.jpg")
        _enqueue(env, _request_payload(rid, "junk", "img.jpg"))
        (media / "img.jpg").unlink()  # the root is now an empty directory

        stats = env["agent"].run_once()

        assert stats["failed"] == 1
        assert _result(env, rid, "failed")["error"] == "media_root_unavailable"

    def test_deferral_warning_is_logged_once_per_request(self, env, caplog):
        media = env["media"]
        rid = _rid("7")
        moved = _write_media(media / "_Junk" / "img.jpg", "moved")
        _enqueue(env, _request_payload(rid, "junk", "img.jpg"), subdir="processing")
        _journal(env, rid, "moved", "junk", "img.jpg", "_Junk/img.jpg")
        moved.unlink()
        (media / "_Junk").rmdir()

        with caplog.at_level("WARNING", logger="media_index_move_agent"):
            for _ in range(3):
                env["agent"].run_once()

        deferred = [r for r in caplog.records if "deferring" in r.getMessage()]
        assert len(deferred) == 1
        assert "deferring" in deferred[0].getMessage()

    def test_recovery_unlink_failure_is_retryable(self, env, monkeypatch):
        media = env["media"]
        rid = _rid("d")
        src = _write_media(media / "img.jpg", "same")
        _write_media(media / "_Junk" / "img.jpg", "same")
        _enqueue(env, _request_payload(rid, "junk", "img.jpg"), subdir="processing")
        _journal(env, rid, "executing", "junk", "img.jpg", "_Junk/img.jpg")
        real_unlink = os.unlink
        state = {"failed": False}

        def flaky_unlink(path, *args, **kwargs):
            if not state["failed"] and str(path) == str(src):
                state["failed"] = True
                raise OSError(errno.EACCES, "busy", str(path))
            return real_unlink(path, *args, **kwargs)

        monkeypatch.setattr(_agent_mod.os, "unlink", flaky_unlink)
        agent = env["agent"]

        first = agent.run_once()
        assert first["completed"] == 0 and first["failed"] == 0
        assert (env["instance_dir"] / "processing" / f"{rid}.json").exists()
        assert (env["state_dir"] / f"{rid}.journal").exists()

        monkeypatch.setattr(_agent_mod.os, "unlink", real_unlink)
        second = agent.run_once()
        assert second["completed"] == 1
        assert not src.exists()


# ─── cross-volume moves ──────────────────────────────────────────────────────


class TestCrossVolumeMove:
    @staticmethod
    def _force_exdev_for(monkeypatch, src):
        real_replace = os.replace

        def fake_replace(a, b, *args, **kwargs):
            if str(a) == str(src):
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            return real_replace(a, b, *args, **kwargs)

        monkeypatch.setattr(os, "replace", fake_replace)

    def test_edit_copy_failure_preserves_existing_destination(self, env, monkeypatch):
        media = env["media"]
        rid = _rid("a")
        existing = _write_media(media / "_Edit" / "img.jpg", "old")
        src = _write_media(media / "img.jpg", "new")
        _enqueue(env, _request_payload(rid, "edit", "img.jpg"))
        self._force_exdev_for(monkeypatch, src)

        def failing_copy(in_fh, out_fh, length=0):
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(_agent_mod.shutil, "copyfileobj", failing_copy)

        env["agent"].run_once()

        assert _result(env, rid, "failed")["error"] == "move_failed"
        # Existing _Edit destination untouched; no stray temp files left behind
        assert existing.read_text() == "old"
        assert src.read_text() == "new"
        assert sorted(p.name for p in (media / "_Edit").iterdir()) == ["img.jpg"]

    def test_edit_cross_volume_replaces_destination(self, env, monkeypatch):
        media = env["media"]
        rid = _rid("b")
        existing = _write_media(media / "_Edit" / "img.jpg", "old")
        src = _write_media(media / "img.jpg", "new")
        _enqueue(env, _request_payload(rid, "edit", "img.jpg"))
        self._force_exdev_for(monkeypatch, src)

        stats = env["agent"].run_once()

        assert stats["completed"] == 1
        assert existing.read_text() == "new"
        assert not src.exists()
        assert sorted(p.name for p in (media / "_Edit").iterdir()) == ["img.jpg"]

    def test_junk_cross_volume_moves_file(self, env, monkeypatch):
        media = env["media"]
        rid = _rid("c")
        src = _write_media(media / "img.jpg", "data")
        _enqueue(env, _request_payload(rid, "junk", "img.jpg"))
        self._force_exdev_for(monkeypatch, src)

        stats = env["agent"].run_once()

        assert stats["completed"] == 1
        assert not src.exists()
        assert (media / "_Junk" / "img.jpg").read_text() == "data"


# ─── spool confinement (symlinks) ────────────────────────────────────────────


class TestSpoolConfinement:
    def test_symlinked_result_dir_is_rejected(self, env):
        media = env["media"]
        rid = _rid("a")
        src = _write_media(media / "img.jpg")
        outside = env["spool"].parent / "outside_done"
        outside.mkdir()
        _symlink_or_skip(outside, env["instance_dir"] / "done")
        _enqueue(env, _request_payload(rid, "junk", "img.jpg"))

        stats = env["agent"].run_once()

        assert stats["completed"] == 0
        assert list(outside.iterdir()) == []
        assert src.exists()

    def test_prune_ignores_symlinks_and_foreign_names(self, env):
        media = env["media"]
        done = env["instance_dir"] / "done"
        done.mkdir(parents=True, exist_ok=True)
        old = time.time() - 40 * 86400
        valid = done / (_rid("a") + ".json")
        valid.write_text("{}", encoding="utf-8")
        foreign = done / "keep.txt"
        foreign.write_text("x", encoding="utf-8")
        os.utime(valid, (old, old))
        os.utime(foreign, (old, old))
        precious = _write_media(media / "precious.jpg")
        link = done / (_rid("b") + ".json")
        _symlink_or_skip(precious, link)

        stats = env["agent"].run_once()

        assert stats["pruned"] == 1
        assert not valid.exists()
        assert foreign.exists()
        assert precious.exists()
        assert link.is_symlink()

    def test_orphan_journal_is_removed(self, env):
        """A journal whose request is gone (outcome already published) is cleaned up."""
        _journal(env, _rid("f"), "moved", "junk", "img.jpg", "_Junk/img.jpg")

        stats = env["agent"].run_once()

        assert stats["processed"] == 0
        assert list(env["state_dir"].glob("*.journal")) == []

    def test_age_pruning_keeps_journal_of_request_in_processing(self, env):
        """Retention must not delete recovery state for a request still in flight."""
        rid = _rid("e")
        _write_media(env["media"] / "img.jpg", "data")
        journal = _journal(env, rid, "moved", "junk", "img.jpg", "_Junk/img.jpg")
        old = time.time() - 90 * 86400
        os.utime(journal, (old, old))
        # The request is still queued in processing, so the journal is live state
        (env["instance_dir"] / "processing").mkdir(parents=True, exist_ok=True)
        (env["instance_dir"] / "processing" / f"{rid}.json").write_text(
            json.dumps(_request_payload(rid, "junk", "img.jpg")), encoding="utf-8"
        )
        # A media root outage makes the pass defer the request without publishing
        missing = env["media"].parent / "media_gone"
        env["media"].rename(missing)
        try:
            env["agent"].run_once()
        finally:
            missing.rename(env["media"])

        assert journal.exists()


# ─── non-blocking open / lock failure handling / journal privacy ─────────────


class TestStorageAndSpecialFiles:
    def test_fifo_request_does_not_block_agent(self, env):
        """A FIFO planted as a request must be rejected without blocking the pass."""
        if not hasattr(os, "mkfifo"):
            pytest.skip("FIFOs not supported on this host")
        inbox = env["instance_dir"] / "inbox"
        os.mkfifo(str(inbox / f"{_rid('a')}.json"))
        _enqueue(env, _request_payload(_rid("b"), "junk", "img.jpg"))
        _write_media(env["media"] / "img.jpg")

        stats = env["agent"].run_once()

        assert stats["completed"] == 1
        assert _result(env, _rid("b"))["status"] == "completed"
        assert _result(env, _rid("a"), "failed")["error"] == "invalid_request"

    def test_fifo_in_state_journal_dir_is_rejected(self, env):
        if not hasattr(os, "mkfifo"):
            pytest.skip("FIFOs not supported on this host")
        state_dir = env["state_dir"]
        state_dir.mkdir(parents=True, exist_ok=True)
        os.mkfifo(str(state_dir / f"{_rid('a')}.journal"))
        src = _write_media(env["media"] / "img.jpg")
        _enqueue(env, _request_payload(_rid("a"), "junk", "img.jpg"))

        stats = env["agent"].run_once()

        # A non-regular journal is ignored; the move still executes normally
        assert stats["completed"] == 1
        assert not src.exists()
        assert _result(env, _rid("a"))["dest_path"] == "_Junk/img.jpg"

    def test_lock_acquire_raises_for_unusable_state_dir(self, tmp_path):
        blocker = tmp_path / "state"
        blocker.write_text("not a directory")
        lock = _agent_mod.InstanceLock(str(blocker))
        with pytest.raises(OSError):
            lock.acquire()

    def test_lock_lives_outside_the_spool_share(self, env, tmp_path):
        lock = _agent_mod.InstanceLock(str(env["config"]["state_dir"]))
        assert lock.acquire()
        try:
            # No lock file is created anywhere inside the HA-writable spool share
            found = (
                os.listdir(env["spool"] / "_state")
                if (env["spool"] / "_state").exists()
                else []
            )
            assert _agent_mod.LOCK_FILE not in found
            assert (env["config"]["state_dir"] and os.path.exists(
                os.path.join(env["config"]["state_dir"], _agent_mod.LOCK_FILE)
            ))
            if _HAS_FLOCK:
                other = _agent_mod.InstanceLock(str(env["config"]["state_dir"]))
                assert other.acquire() is False
        finally:
            lock.release()

    def test_main_once_reports_unavailable_storage(self, tmp_path):
        cfg = tmp_path / "config.json"
        cfg.write_text(json.dumps({
            "spool_root": str(tmp_path / "missing_spool"),
            "instances": {INSTANCE: {"media_root": MEDIA_ROOT_KEY, "nas_path": str(tmp_path)}},
            "state_dir": str(tmp_path / "state"),
        }), encoding="utf-8")
        assert _agent_mod.main(["--config", str(cfg), "--once"]) == 1

    def test_load_config_state_dir_defaults_next_to_config(self, tmp_path):
        cfg = tmp_path / "c.json"
        cfg.write_text(json.dumps({
            "spool_root": str(tmp_path / "spool"),
            "instances": INSTANCES,
        }))
        loaded = load_config(str(cfg))
        assert loaded["state_dir"] == str(tmp_path / _agent_mod.DEFAULT_STATE_DIR_NAME)

    def test_load_config_state_dir_override(self, tmp_path):
        cfg = tmp_path / "c.json"
        cfg.write_text(json.dumps({
            "spool_root": str(tmp_path / "spool"),
            "instances": INSTANCES,
            "state_dir": str(tmp_path / "custom_state"),
        }))
        assert load_config(str(cfg))["state_dir"] == str(tmp_path / "custom_state")

    def test_spool_results_readable_but_journals_private(self, env, monkeypatch):
        if os.name != "posix":
            pytest.skip("POSIX permission bits only")
        media = env["media"]
        rid = _rid("a")
        _write_media(media / "img.jpg")
        _enqueue(env, _request_payload(rid, "junk", "img.jpg"))

        original_write_json = _agent_mod.SafeDir.write_json
        state = {"failed": False}

        def flaky_write_json(self_dir, name, payload, mode=0o644):
            if (
                self_dir._path
                and os.path.basename(self_dir._path) == "done"
                and not state["failed"]
            ):
                state["failed"] = True
                raise OSError(errno.EIO, "simulated")
            return original_write_json(self_dir, name, payload, mode)

        monkeypatch.setattr(_agent_mod.SafeDir, "write_json", flaky_write_json)
        env["agent"].run_once()

        journal = env["state_dir"] / f"{rid}.journal"
        assert journal.exists()
        assert (journal.stat().st_mode & 0o777) == 0o600

        env["agent"].run_once()
        done = env["instance_dir"] / "done" / f"{rid}.json"
        assert done.exists()
        assert (done.stat().st_mode & 0o777) == 0o644
