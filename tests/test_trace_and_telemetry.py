"""Tests for sanitized action trace export, --replay-dry-run validator, and desktop_status telemetry."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import numpy as np

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import capture
import computer_use_mcp as mcp
import fast_ocr


def _make_frame(
    w: int = 200,
    h: int = 120,
    fill: tuple[int, int, int, int] = (25, 30, 35, 255),
    *,
    capture_ms: float = 4.0,
) -> capture.Frame:
    arr = np.empty((h, w, 4), dtype=np.uint8)
    arr[:, :] = fill
    return capture.Frame(
        rgba=arr,
        origin_x=0,
        origin_y=0,
        width=w,
        height=h,
        scale=1.0,
        backend="synthetic",
        capture_ms=capture_ms,
    )


class _SeqCapture:
    backend = "mock"

    def __init__(self, frames: list[capture.Frame]) -> None:
        self._frames = list(frames)
        self._idx = 0
        self._real_diff = capture.ScreenCapture.__new__(capture.ScreenCapture)
        self._real_diff._last_thumb = None
        self._real_diff._last_frame_rect = None

    def capture(self, **kwargs: Any) -> capture.Frame:
        fr = self._frames[min(self._idx, len(self._frames) - 1)]
        self._idx += 1
        return fr

    def diff_frames(self, before: capture.Frame, after: capture.Frame, **kwargs: Any) -> dict[str, Any]:
        return self._real_diff.diff_frames(before, after, **kwargs)

    def diff_from_last(self, frame: capture.Frame, **kwargs: Any) -> dict[str, Any] | None:
        return self._real_diff.diff_from_last(frame, **kwargs)

    def encode(self, frame: capture.Frame, **kwargs: Any) -> dict[str, Any]:
        return {
            "data_b64": "",
            "mime_type": "image/jpeg",
            "bytes": 1024,
            "image_w": frame.width,
            "image_h": frame.height,
            "capture_ms": frame.capture_ms,
            "encode_ms": 0.5,
            "total_ms": frame.capture_ms + 0.5,
        }


class _MockWM:
    backend = "mock"

    def virtual_bounds(self) -> tuple[int, int, int, int]:
        return (0, 0, 1920, 1080)

    def screen_size(self) -> tuple[int, int]:
        return (1920, 1080)

    def state(self) -> dict[str, Any]:
        win = {"id": "w1", "app": "kate", "title": "Editor", "x": 0, "y": 0, "w": 800, "h": 600, "active": True}
        return {"screen": {"x": 0, "y": 0, "w": 1920, "h": 1080}, "cursor": {"x": 100, "y": 100}, "windows": [win], "active": win}


class _MockA11y:
    available = True

    def __init__(self) -> None:
        self._ref_map: dict[int, dict[str, Any]] = {
            1: {"ref": 1, "name": "Sign In", "bbox": [50, 50, 100, 32], "center": [100, 66]},
            2: {"ref": 2, "name": "API Key", "bbox": [50, 100, 120, 32], "center": [110, 116]},
        }

    def get_ref(self, ref_id: int) -> dict[str, Any] | None:
        return self._ref_map.get(int(ref_id))

    def find_by_text(self, query: str) -> dict[str, Any] | None:
        q = query.strip().lower()
        for el in self._ref_map.values():
            if el["name"].lower() == q:
                return el
        return None

    def snapshot(self, **kwargs: Any) -> dict[str, Any]:
        return {"available": True, "elements": [], "text_lines": [], "formatted": "(sparse)", "is_diff": False, "elapsed_ms": 0.1}


class _MockClip:
    backend = "mock"

    def __init__(self) -> None:
        self.value = ""

    def get_text(self) -> str:
        return self.value

    def set_text(self, text: str) -> None:
        self.value = text


class _MockInput:
    backend = "mock"
    layout = "us"
    _last_pos = None

    def is_pure_ascii_typable(self, text: str) -> bool:
        return len(text) <= 24 and all(32 <= ord(c) <= 126 for c in text)

    def move(self, x: int, y: int) -> tuple[int, int]:
        return (x, y)

    def click(self, x: int | None = None, y: int | None = None, **kwargs: Any) -> tuple[int, int] | None:
        return (x, y) if (x is not None and y is not None) else None

    def hotkey(self, keys: Any, count: int = 1) -> None:
        return None

    def type_keys(self, text: str, key_delay_ms: int = 0) -> None:
        return None

    def close(self) -> None:
        return None


class _MockOverlay:
    backend = "mock"

    def active_dirty_rect(self) -> None:
        return None

    def show_move(self, *args: Any, **kwargs: Any) -> None:
        return None

    def glide_to(self, *args: Any, **kwargs: Any) -> None:
        return None

    def show_click(self, *args: Any, **kwargs: Any) -> None:
        return None

    def close(self) -> None:
        return None


class _MockBg:
    active = True
    size = (800, 600)

    def __init__(self, frame: capture.Frame | None = None) -> None:
        self._frame = frame or _make_frame(capture_ms=3.0)

    def status(self) -> dict[str, Any]:
        return {"active": True, "backend": "mock"}

    def capture(self, area: Any = None) -> capture.Frame:
        return self._frame

    def click(self, x: int, y: int, **kwargs: Any) -> tuple[int, int]:
        return (x, y)

    def hotkey(self, keys: Any, count: int = 1) -> None:
        return None

    def type_text(self, text: str) -> None:
        return None

    def stop(self) -> dict[str, Any]:
        return {"active": False}


def _make_caching_ocr(words: list[dict[str, Any]] | None = None) -> fast_ocr.FastOCR:
    """Create a real FastOCR instance exercising the actual fingerprint cache without needing live libtesseract."""
    ocr = fast_ocr.FastOCR.__new__(fast_ocr.FastOCR)
    ocr._scan_lock = threading.Lock()
    ocr._lock = threading.Lock()
    ocr._workers = 2
    ocr._lib = object()
    ocr._apis = [1]
    ocr._pool = None
    ocr._isolated = None
    ocr._init_done = True
    ocr._available = True
    ocr._tessdata_fast = True
    ocr._cache_fp = None
    ocr._cache_rect = None
    ocr._cache_words = []
    ocr.cache_hits = 0
    ocr.cache_misses = 0
    sample = words or [
        {"text": w, "x": 10 + i * 35, "y": 20, "w": 30, "h": 14, "conf": 95.0}
        for i, w in enumerate(("One", "Two", "Three", "Four", "Five"))
    ]
    ocr._ensure_init = lambda: True  # type: ignore[method-assign]
    ocr._scan_green_inprocess = lambda *args, **kwargs: list(sample)  # type: ignore[method-assign]
    return ocr


def _build_engine(
    frames: list[capture.Frame] | None = None,
    *,
    ocr: Any = None,
) -> mcp.DesktopEngine:
    fr_list = frames or [_make_frame()]
    return mcp.DesktopEngine(
        windows=_MockWM(),
        capture=_SeqCapture(fr_list),
        a11y=_MockA11y(),
        clipboard=_MockClip(),
        input_driver=_MockInput(),
        overlay=_MockOverlay(),
        background=_MockBg(fr_list[0]),
        ocr=ocr if ocr is not None else _make_caching_ocr(),
    )


class TestActionTraceExportAndRedaction(unittest.TestCase):
    def test_trace_export_via_env_var_schema_and_secret_redaction(self) -> None:
        f_before = _make_frame(fill=(20, 20, 20, 255), capture_ms=3.0)
        f_after = _make_frame(fill=(20, 20, 20, 255), capture_ms=5.0)
        f_after.rgba[20:60, 30:110, :3] = (230, 230, 230)

        with tempfile.TemporaryDirectory() as td:
            trace_file = os.path.join(td, "sub", "actions.jsonl")
            with mock.patch.dict(os.environ, {"COMPUTER_USE_TRACE_FILE": trace_file}):
                eng = _build_engine([f_before, f_after])
                eng.tool_act({
                    "observe": "none",
                    "settle": "none",
                    "verify_change": True,
                    "steps": [
                        {"op": "click", "text": "Sign In", "smooth": False},
                        {"op": "type", "text": "hunter2-secret-pw", "mode": "paste"},
                        {"op": "click_and_type", "target": "API Key", "value": "sk-live-99999"},
                        {"op": "repeat", "count": 2, "steps": [{"op": "type", "text": "nested-secret", "mode": "keys"}]},
                    ],
                })
                eng.tool_act({
                    "background": True,
                    "observe": "none",
                    "settle": "none",
                    "steps": [{"op": "type", "text": "bg-secret"}],
                })

            raw_text = Path(trace_file).read_text(encoding="utf-8")
            # Zero credentials/typed text may ever appear on disk
            for secret in ("hunter2-secret-pw", "sk-live-99999", "nested-secret", "bg-secret"):
                self.assertNotIn(secret, raw_text)

            lines = [json.loads(ln) for ln in raw_text.splitlines() if ln.strip()]
            self.assertEqual(len(lines), 2)

            fg = lines[0]
            self.assertEqual(fg["schema_version"], 1)
            self.assertTrue(fg["ts"].endswith("Z"))
            self.assertEqual(fg["mode"], "foreground")
            self.assertEqual(fg["step_count"], 4)
            self.assertTrue(fg["ok"])
            self.assertGreaterEqual(fg["elapsed_ms"], 0.0)
            self.assertGreater(fg["changed_pct"], 0.0)
            self.assertEqual(len(fg["steps"]), 4)
            # Click UI label stays readable, typed/secret values become <redacted:N chars>
            self.assertEqual(fg["steps"][0]["args"]["text"], "Sign In")
            self.assertEqual(fg["steps"][1]["args"]["text"], "<redacted:17 chars>")
            self.assertEqual(fg["steps"][2]["args"]["value"], "<redacted:13 chars>")
            self.assertEqual(fg["steps"][3]["args"]["steps"][0]["text"], "<redacted:13 chars>")

            bg = lines[1]
            self.assertEqual(bg["mode"], "background")
            self.assertTrue(bg["ok"])
            self.assertEqual(bg["steps"][0]["args"]["text"], "<redacted:9 chars>")

            if os.name == "posix":
                mode_bits = stat.S_IMODE(os.lstat(trace_file).st_mode)
                self.assertEqual(mode_bits, 0o600)

    def test_trace_flag_schema_explicit_toggle_and_validation_error_trace(self) -> None:
        act_schema = next(t for t in mcp.TOOLS if t["name"] == "desktop_act")
        self.assertIn("trace", act_schema["inputSchema"]["properties"])

        with tempfile.TemporaryDirectory() as td:
            trace_file = os.path.join(td, "toggle.jsonl")
            # 1. Explicit trace=False suppresses writing even when COMPUTER_USE_TRACE_FILE is configured
            with mock.patch.dict(os.environ, {"COMPUTER_USE_TRACE_FILE": trace_file}):
                eng = _build_engine()
                eng.tool_act({"observe": "none", "settle": "none", "trace": False, "steps": [{"op": "key", "keys": "enter"}]})
                self.assertFalse(os.path.exists(trace_file))

                # 2. Explicit trace=True writes trace and includes TRACE: line in response
                out = eng.tool_act({"observe": "none", "settle": "none", "trace": True, "steps": [{"op": "key", "keys": "enter"}]})
                self.assertIn(f"TRACE: {trace_file}", out[0]["text"])
                self.assertTrue(os.path.isfile(trace_file))

                # 3. Validation error also records a sanitized failed trace entry
                eng.tool_act({"observe": "none", "settle": "none", "steps": [{"op": "type", "text": "top-secret", "mode": "bogus"}]})

            recs = [json.loads(ln) for ln in Path(trace_file).read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(recs), 2)
            self.assertTrue(recs[0]["ok"])
            self.assertFalse(recs[1]["ok"])
            self.assertEqual(recs[1]["steps"][0]["args"]["text"], "<redacted:10 chars>")

    def test_trace_refuses_symlinks_tightens_perms_and_serializes_concurrent_writes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            eng = _build_engine()
            rec = {
                "schema_version": 1,
                "ts": "2026-11-30T03:20:00.000Z",
                "mode": "foreground",
                "step_count": 1,
                "ok": True,
                "elapsed_ms": 1.2,
                "steps": [{"step": 0, "op": "key", "ok": True, "elapsed_ms": 1.0, "args": {"op": "key", "keys": "enter"}}],
            }

            # 1. Symlink target must be refused without touching decoy
            if os.name == "posix" and hasattr(os, "symlink"):
                decoy = os.path.join(td, "decoy.txt")
                Path(decoy).write_text("UNTOUCHED", encoding="utf-8")
                link_path = os.path.join(td, "trace_link.jsonl")
                os.symlink(decoy, link_path)
                self.assertFalse(eng._write_trace_record(link_path, rec))
                self.assertEqual(Path(decoy).read_text(encoding="utf-8"), "UNTOUCHED")

                # 2. Pre-existing 0o644 regular file is tightened to 0o600
                loose = os.path.join(td, "loose.jsonl")
                Path(loose).write_text("", encoding="utf-8")
                os.chmod(loose, 0o644)
                self.assertTrue(eng._write_trace_record(loose, rec))
                self.assertEqual(stat.S_IMODE(os.lstat(loose).st_mode), 0o600)

            # 3. Concurrent appends remain valid JSONL with zero line corruption
            conc_path = os.path.join(td, "concurrent.jsonl")
            threads = [
                threading.Thread(target=eng._write_trace_record, args=(conc_path, rec))
                for _ in range(12)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5.0)
            parsed = [json.loads(ln) for ln in Path(conc_path).read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(parsed), 12)


class TestReplayDryRunValidator(unittest.TestCase):
    def test_replay_dry_run_valid_trace_api_and_cli(self) -> None:
        script = str(SCRIPTS_DIR / "computer_use_mcp.py")
        with tempfile.TemporaryDirectory() as td:
            trace_file = os.path.join(td, "session.jsonl")
            with mock.patch.dict(os.environ, {"COMPUTER_USE_TRACE_FILE": trace_file}):
                eng = _build_engine()
                eng.tool_act({
                    "observe": "none",
                    "settle": "none",
                    "steps": [
                        {"op": "click", "x": 100, "y": 200, "smooth": False},
                        {"op": "type", "text": "my-password", "mode": "keys"},
                    ],
                })
                eng.tool_act({
                    "background": True,
                    "observe": "none",
                    "settle": "none",
                    "steps": [{"op": "key", "keys": "enter"}],
                })
                # Record one failed step (missing ref)
                eng.tool_act({
                    "observe": "none",
                    "settle": "none",
                    "steps": [{"op": "click", "ref": 999}],
                })

            rep = mcp.validate_trace_file(trace_file)
            self.assertTrue(rep["ok"], msg=rep["errors"])
            self.assertEqual(rep["records"], 3)
            self.assertEqual(rep["total_steps"], 4)
            self.assertEqual(rep["ok_steps"], 3)
            self.assertEqual(rep["failed_steps"], 1)
            self.assertAlmostEqual(rep["error_rate"], 0.25)
            self.assertEqual(rep["ops"], {"click": 2, "key": 1, "type": 1})
            self.assertEqual(rep["modes"], {"background": 1, "foreground": 2})
            self.assertGreaterEqual(rep["total_elapsed_ms"], 0.0)
            self.assertEqual(rep["errors"], [])

            # CLI plain text & --json both return exit code 0
            r_txt = subprocess.run([sys.executable, script, "--replay-dry-run", trace_file], capture_output=True, text=True, timeout=15)
            self.assertEqual(r_txt.returncode, 0, msg=r_txt.stderr)
            self.assertIn("VALID", r_txt.stdout)
            self.assertIn("records=3", r_txt.stdout)

            r_json = subprocess.run([sys.executable, script, "--replay-dry-run", trace_file, "--json"], capture_output=True, text=True, timeout=15)
            self.assertEqual(r_json.returncode, 0, msg=r_json.stderr)
            cli_rep = json.loads(r_json.stdout)
            self.assertTrue(cli_rep["ok"])
            self.assertEqual(cli_rep["total_steps"], 4)
            self.assertEqual(cli_rep["ops"], {"click": 2, "key": 1, "type": 1})

    def test_replay_dry_run_rejects_malformed_empty_missing_and_bad_args(self) -> None:
        script = str(SCRIPTS_DIR / "computer_use_mcp.py")
        with tempfile.TemporaryDirectory() as td:
            # 1. Missing file
            missing = os.path.join(td, "does-not-exist.jsonl")
            self.assertFalse(mcp.validate_trace_file(missing)["ok"])

            # 2. Directory (not a regular file)
            dir_rep = mcp.validate_trace_file(td)
            self.assertFalse(dir_rep["ok"])
            self.assertIn("regular file", dir_rep["errors"][0])

            # 3. Empty file
            empty = os.path.join(td, "empty.jsonl")
            Path(empty).write_text("\n   \n", encoding="utf-8")
            empty_rep = mcp.validate_trace_file(empty)
            self.assertFalse(empty_rep["ok"])
            self.assertIn("no records", empty_rep["errors"][0])

            # 4. Malformed JSON, invalid schema fields, and invalid args on ok=True step
            bad = os.path.join(td, "bad.jsonl")
            bad_lines = [
                "{not-json",
                json.dumps({"ts": "", "mode": "teleport", "step_count": 0, "ok": "yes", "elapsed_ms": -1, "changed_pct": 150, "steps": []}),
                json.dumps({
                    "ts": "2026-11-30T03:20:00.000Z",
                    "mode": "foreground",
                    "step_count": 1,
                    "ok": True,
                    "elapsed_ms": 2.0,
                    "steps": [{"step": 0, "op": "click", "ok": True, "elapsed_ms": 1.0, "args": {"op": "click", "button": "bogus"}}],
                }),
            ]
            Path(bad).write_text("\n".join(bad_lines) + "\n", encoding="utf-8")
            bad_rep = mcp.validate_trace_file(bad)
            self.assertFalse(bad_rep["ok"])
            joined = "\n".join(bad_rep["errors"])
            self.assertIn("line 1: invalid JSON", joined)
            self.assertIn("line 2: invalid 'mode'", joined)
            self.assertIn("line 3 step[0]: invalid step args", joined)

            r_bad = subprocess.run([sys.executable, script, "--replay-dry-run", bad, "--json"], capture_output=True, text=True, timeout=15)
            self.assertNotEqual(r_bad.returncode, 0)
            cli_bad = json.loads(r_bad.stdout)
            self.assertFalse(cli_bad["ok"])
            self.assertGreaterEqual(len(cli_bad["errors"]), 3)


class TestDesktopStatusTelemetry(unittest.TestCase):
    def test_desktop_status_telemetry_counters_across_actions_captures_and_ocr_cache(self) -> None:
        # Three captures with known capture_ms: 4.0, 8.0, 6.0 -> avg 6.0 ms
        # Frames 2 and 3 have identical pixels/metadata so OCR hits cache on the 2nd observe
        f1 = _make_frame(fill=(10, 20, 30, 255), capture_ms=4.0)
        f2 = _make_frame(fill=(50, 60, 70, 255), capture_ms=8.0)
        f3 = _make_frame(fill=(50, 60, 70, 255), capture_ms=6.0)
        ocr = _make_caching_ocr()
        eng = _build_engine([f1, f2, f3], ocr=ocr)

        # Initial telemetry is zeroed and existing status keys remain intact
        st0 = json.loads(eng.tool_status({})[0]["text"])
        for existing_key in ("server", "platform", "session", "desktop", "screen", "backends", "cached_refs"):
            self.assertIn(existing_key, st0)
        self.assertEqual(
            st0["telemetry"],
            {
                "total_act_calls": 0,
                "total_steps_executed": 0,
                "total_captures": 0,
                "ocr_cache_hits": 0,
                "ocr_cache_misses": 0,
                "avg_capture_ms": 0.0,
            },
        )

        # 1. Screenshot -> capture #1 (4.0 ms)
        eng.tool_screenshot({"diff_from_last": False})
        # 2. Observe OCR -> capture #2 (8.0 ms), OCR miss #1
        eng.tool_observe({"mode": "ocr", "screenshot": False})
        # 3. Observe OCR on identical pixels -> capture #3 (6.0 ms), OCR hit #1
        eng.tool_observe({"mode": "ocr", "screenshot": False})

        # 4. Normal 2-step desktop_act
        eng.tool_act({
            "observe": "none",
            "settle": "none",
            "steps": [
                {"op": "click", "x": 20, "y": 30, "smooth": False},
                {"op": "key", "keys": "enter"},
            ],
        })
        # 5. dry_run does not increment act/step execution counters
        eng.tool_act({"dry_run": True, "steps": [{"op": "key", "keys": "enter"}]})
        # 6. Validation-failed batch increments total_act_calls (+1) with 0 executed steps
        eng.tool_act({"observe": "none", "settle": "none", "steps": [{"op": "teleport"}]})

        st1 = json.loads(eng.tool_status({})[0]["text"])
        self.assertEqual(
            st1["telemetry"],
            {
                "total_act_calls": 2,
                "total_steps_executed": 2,
                "total_captures": 3,
                "ocr_cache_hits": 1,
                "ocr_cache_misses": 1,
                "avg_capture_ms": 6.0,
            },
        )

    def test_telemetry_concurrent_capture_recording_is_thread_safe(self) -> None:
        eng = _build_engine()
        fr = _make_frame(capture_ms=2.5)
        threads = [
            threading.Thread(target=lambda: [eng._record_capture_telemetry(fr) for _ in range(25)])
            for _ in range(8)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)
        tel = eng.get_telemetry()
        self.assertEqual(tel["total_captures"], 200)
        self.assertEqual(tel["avg_capture_ms"], 2.5)


if __name__ == "__main__":
    unittest.main()
