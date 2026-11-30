"""Deterministic tests for wait_any, assert_text, and --trace-stats analytics CLI.

Runs headless across Linux, macOS, and Windows with zero external GUI or OCR libraries.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import numpy as np

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import computer_use_mcp as mcp  # noqa: E402
import fast_ocr  # noqa: E402
import trace_stats  # noqa: E402
from capture import Frame  # noqa: E402


class _MockWindows:
    backend = "mock-wm"

    def screen_size(self) -> tuple[int, int]:
        return 1920, 1080

    def virtual_bounds(self) -> tuple[int, int, int, int]:
        return 0, 0, 1920, 1080

    def cursor_pos(self) -> tuple[int, int]:
        return 300, 200

    def state(self) -> dict[str, Any]:
        active = {
            "id": "w-1",
            "app": "editor",
            "title": "Document",
            "x": 0,
            "y": 0,
            "w": 1200,
            "h": 800,
            "active": True,
            "minimized": False,
            "fullscreen": False,
        }
        return {
            "screen": {"x": 0, "y": 0, "w": 1920, "h": 1080},
            "cursor": {"x": 300, "y": 200},
            "active": active,
            "windows": [active],
        }


class _SeqCapture:
    backend = "mock"

    def __init__(self, frame_count: int = 8) -> None:
        self._idx = 0
        self._count = frame_count

    def capture(self, scope: str = "screen", area=None, include_cursor: bool = False, **kw: Any) -> Frame:
        val = min(250, 20 + self._idx * 25)
        self._idx += 1
        w, h = (area[2], area[3]) if area else (1200, 800)
        ox, oy = (area[0], area[1]) if area else (0, 0)
        return Frame(
            rgba=np.full((h, w, 4), val, dtype=np.uint8),
            origin_x=ox,
            origin_y=oy,
            width=w,
            height=h,
            scale=1.0,
            backend="mock",
            capture_ms=0.1,
        )

    def diff_frames(self, a: Frame, b: Frame, **kw: Any) -> dict[str, Any]:
        return {"changed_pct": 10.0, "changed_bbox": [0, 0, b.logical_width, b.logical_height]}

    def encode(self, frame: Frame, **kw: Any) -> dict[str, Any]:
        return {
            "data_b64": "/9j/2Q==",
            "mime_type": "image/jpeg",
            "image_w": frame.logical_width,
            "image_h": frame.logical_height,
            "bytes": 4,
            "capture_ms": 0.1,
            "encode_ms": 0.1,
            "total_ms": 0.2,
        }

    def close(self) -> None:
        pass


class _ScriptedOCR:
    available = True
    backend_name = "mock-ocr"
    tessdata_fast = True

    def __init__(self, sequence: list[list[dict[str, Any]]]) -> None:
        self._seq = list(sequence)
        self.scan_calls = 0

    def scan_frame(self, frame: Frame, *, min_conf: float = 35.0) -> list[dict[str, Any]]:
        idx = min(self.scan_calls, len(self._seq) - 1) if self._seq else 0
        self.scan_calls += 1
        return list(self._seq[idx]) if self._seq else []

    def find_text(self, frame: Frame, query: str, *, case_sensitive: bool = False) -> dict[str, Any] | None:
        return fast_ocr.match_ocr_phrase(self.scan_frame(frame), query, case_sensitive=case_sensitive)

    def prewarm(self) -> None:
        pass

    def close(self) -> None:
        pass


class _MockA11y:
    def __init__(self, elements: list[dict[str, Any]] | None = None) -> None:
        self.available = bool(elements)
        self._ref_map: dict[int, dict[str, Any]] = {
            i: dict(el) for i, el in enumerate(elements or [], start=1)
        }

    def snapshot(self, **kw: Any) -> dict[str, Any]:
        return {"elements": list(self._ref_map.values()), "is_diff": False, "formatted": "(none)", "elapsed_ms": 0.1}

    def find_by_text(self, query: str) -> dict[str, Any] | None:
        q = query.strip().lower()
        for el in self._ref_map.values():
            if q and q in str(el.get("name") or "").lower():
                return dict(el)
        return None

    def close(self) -> None:
        pass


class _FakeClipboard:
    backend = "mock-clip"

    def get_text(self) -> str:
        return ""

    def set_text(self, s: str) -> None:
        pass


class _RecordingInput:
    backend = "mock-input"
    layout = "us"

    def __init__(self) -> None:
        self.clicks: list[tuple[int | None, int | None, str, int]] = []
        self.typed: list[str] = []

    def move(self, x: int, y: int) -> None:
        pass

    def click(self, x=None, y=None, button: str = "left", count: int = 1, modifiers=None) -> tuple[int, int]:
        self.clicks.append((x, y, button, count))
        return (x or 0, y or 0)

    def hotkey(self, keys: Any, count: int = 1) -> None:
        pass

    def type_keys(self, text: str, key_delay_ms: int = 0) -> None:
        self.typed.append(text)

    def is_pure_ascii_typable(self, text: str) -> bool:
        return True

    def close(self) -> None:
        pass


class _FakeOverlay:
    backend = "mock-overlay"

    def show_move(self, *a: Any, **kw: Any) -> None:
        pass

    def show_click(self, *a: Any, **kw: Any) -> None:
        pass

    def active_dirty_rect(self) -> None:
        return None

    def close(self) -> None:
        pass


class _MockBackground:
    active = True

    def __init__(self) -> None:
        self.clicks: list[tuple[int, int, str, int]] = []
        self._cap = _SeqCapture()

    def status(self) -> dict[str, Any]:
        return {"backend": "mock-bg", "active": self.active}

    def capture(self, area=None, **kw: Any) -> Frame:
        return self._cap.capture(area=area)

    def click(self, x: int, y: int, button: str = "left", count: int = 1) -> tuple[int, int]:
        self.clicks.append((x, y, button, count))
        return (x, y)

    def stop(self) -> dict[str, Any]:
        self.active = False
        return self.status()


def _word(text: str, x: int, y: int, w: int = 60, h: int = 20, conf: float = 95.0) -> dict[str, Any]:
    return {"text": text, "x": x, "y": y, "w": w, "h": h, "conf": conf}


def _build_engine(
    *,
    ocr_seq: list[list[dict[str, Any]]] | None = None,
    a11y_elements: list[dict[str, Any]] | None = None,
) -> tuple[mcp.DesktopEngine, _ScriptedOCR, _RecordingInput, _MockBackground]:
    ocr = _ScriptedOCR(ocr_seq if ocr_seq is not None else [[]])
    inp = _RecordingInput()
    bg = _MockBackground()
    eng = mcp.DesktopEngine(
        bus=False,
        windows=_MockWindows(),
        capture=_SeqCapture(),
        a11y=_MockA11y(a11y_elements),
        clipboard=_FakeClipboard(),
        input_driver=inp,
        overlay=_FakeOverlay(),
        background=bg,
        ocr=ocr,
    )
    return eng, ocr, inp, bg


def _parse_act_steps(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    txt = blocks[0]["text"]
    line = next(ln for ln in txt.splitlines() if ln.startswith("STEPS: "))
    return json.loads(line[len("STEPS: "):])


class TestWaitAnyStepOp(unittest.TestCase):
    def test_wait_any_first_match_no_click_and_second_match_polling(self) -> None:
        # 1. Immediate first-candidate match with click=False
        eng1, ocr1, inp1, _ = _build_engine(ocr_seq=[[_word("Save", 100, 200, 60, 20)]])
        res1 = _parse_act_steps(eng1.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [{"op": "wait_any", "texts": ["Save", "Replace", "Overwrite"], "timeout_ms": 300}],
        }))
        self.assertTrue(res1[0]["ok"])
        self.assertEqual(res1[0]["matched_text"], "Save")
        self.assertEqual(res1[0]["matched_index"], 0)
        self.assertEqual(res1[0]["pos"], [130, 210])
        self.assertFalse(res1[0]["clicked"])
        self.assertEqual(inp1.clicks, [])
        self.assertEqual(ocr1.scan_calls, 1)

        # 2. Second candidate appears on poll #3 (scans ONCE per frame, not 3x per frame)
        eng2, ocr2, inp2, _ = _build_engine(ocr_seq=[
            [_word("Loading", 50, 50)],
            [_word("Working", 50, 50)],
            [_word("Replace", 400, 300, 80, 24)],
        ])
        res2 = _parse_act_steps(eng2.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [{"op": "wait_any", "texts": ["Save", "Replace", "Overwrite"], "timeout_ms": 600, "poll_ms": 10}],
        }))
        self.assertTrue(res2[0]["ok"])
        self.assertEqual(res2[0]["matched_text"], "Replace")
        self.assertEqual(res2[0]["matched_index"], 1)
        self.assertEqual(res2[0]["pos"], [440, 312])
        self.assertEqual(ocr2.scan_calls, 3)
        self.assertEqual(inp2.clicks, [])

    def test_wait_any_click_offsets_button_double_case_sensitive_and_timeout(self) -> None:
        # 1. click=True with offsets, button="right", double=True, case_sensitive=True
        eng, _, inp, _ = _build_engine(ocr_seq=[[
            _word("overwrite", 100, 100, 80, 20),  # lowercase should NOT match "Overwrite" when case_sensitive=True
            _word("Overwrite", 500, 260, 80, 20),
        ]])
        res = _parse_act_steps(eng.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [{
                "op": "wait_any",
                "texts": ["Save", "Overwrite"],
                "case_sensitive": True,
                "click": True,
                "offset_x": 15,
                "offset_y": -5,
                "button": "right",
                "double": True,
                "timeout_ms": 300,
            }],
        }))
        self.assertTrue(res[0]["ok"])
        self.assertEqual(res[0]["matched_text"], "Overwrite")
        self.assertTrue(res[0]["clicked"])
        self.assertEqual(res[0]["pos"], [555, 265])
        self.assertEqual(res[0]["button"], "right")
        self.assertEqual(res[0]["count"], 2)
        self.assertEqual(inp.clicks, [(555, 265, "right", 2)])

        # 2. Timeout lists all expected texts and stops remaining steps
        eng_to, _, inp_to, _ = _build_engine(ocr_seq=[[_word("Cancel", 100, 100)]])
        res_to = _parse_act_steps(eng_to.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [
                {"op": "wait_any", "texts": ["Save", "Replace", "Overwrite"], "timeout_ms": 40, "poll_ms": 10},
                {"op": "click", "x": 10, "y": 10},
            ],
        }))
        self.assertEqual(len(res_to), 1)
        self.assertFalse(res_to[0]["ok"])
        for label in ("Save", "Replace", "Overwrite"):
            self.assertIn(label, res_to[0]["error"])
        self.assertEqual(inp_to.clicks, [])

    def test_wait_any_background_and_validation_errors(self) -> None:
        # Background mode click + offsets
        eng, _, _, bg = _build_engine(ocr_seq=[[_word("Continue", 200, 120, 80, 20)]])
        res_bg = _parse_act_steps(eng.tool_act({
            "background": True,
            "observe": "none",
            "settle": "none",
            "steps": [{
                "op": "wait_any",
                "texts": ["Accept", "Continue"],
                "click": True,
                "offset_x": 5,
                "offset_y": 3,
                "timeout_ms": 200,
            }],
        }))
        self.assertTrue(res_bg[0]["ok"])
        self.assertEqual(res_bg[0]["matched_text"], "Continue")
        self.assertTrue(res_bg[0]["clicked"])
        self.assertEqual(bg.clicks, [(245, 133, "left", 1)])

        # Validation rejects empty/invalid texts, bad button/count/timeouts/area
        bad_steps = [
            {"op": "wait_any"},
            {"op": "wait_any", "texts": []},
            {"op": "wait_any", "texts": "Save"},
            {"op": "wait_any", "texts": ["Save", "   "]},
            {"op": "wait_any", "texts": ["Save", 42]},
            {"op": "wait_any", "texts": ["Save"], "timeout_ms": -1},
            {"op": "wait_any", "texts": ["Save"], "poll_ms": -5},
            {"op": "wait_any", "texts": ["Save"], "button": "extra"},
            {"op": "wait_any", "texts": ["Save"], "count": 0},
            {"op": "wait_any", "texts": ["Save"], "area": [0, 0, 0, 10]},
        ]
        for step in bad_steps:
            with self.assertRaises(mcp.StepValidationError, msg=f"step={step!r}"):
                mcp.validate_act_steps([step])

        # Valid dry_run returns normalized plan
        plan = mcp.validate_act_steps([{"op": "wait_any", "texts": ["Save", "Replace"], "click": True, "double": True}])
        self.assertTrue(plan["ok"])
        self.assertEqual(plan["plan"][0]["texts"], ["Save", "Replace"])
        self.assertTrue(plan["plan"][0]["click"])
        self.assertEqual(plan["plan"][0]["count"], 2)


class TestAssertTextStepOp(unittest.TestCase):
    def test_assert_text_present_true_immediate_polling_and_failure(self) -> None:
        # 1. Immediate present=True pass via OCR
        eng_ok, _, _, _ = _build_engine(ocr_seq=[[_word("Saved", 200, 100), _word("successfully", 270, 100)]])
        res_ok = _parse_act_steps(eng_ok.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [{"op": "assert_text", "text": "Saved successfully"}],
        }))
        self.assertTrue(res_ok[0]["ok"])
        self.assertTrue(res_ok[0]["expected_present"])
        self.assertTrue(res_ok[0]["observed_present"])

        # 2. Polling present=True waits until text appears on poll #3
        eng_poll, ocr_poll, _, _ = _build_engine(ocr_seq=[
            [_word("Saving", 200, 100)],
            [_word("Saving", 200, 100)],
            [_word("Done", 200, 100)],
        ])
        res_poll = _parse_act_steps(eng_poll.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [{"op": "assert_text", "text": "Done", "present": True, "timeout_ms": 500, "poll_ms": 10}],
        }))
        self.assertTrue(res_poll[0]["ok"])
        self.assertEqual(ocr_poll.scan_calls, 3)

        # 3. present=True failure aborts batch with structured assertion_failed diagnostics
        eng_fail, _, inp_fail, _ = _build_engine(ocr_seq=[[_word("Error", 100, 100)]])
        res_fail = _parse_act_steps(eng_fail.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [
                {"op": "assert_text", "text": "Saved", "present": True, "timeout_ms": 0},
                {"op": "click", "x": 50, "y": 50},
            ],
        }))
        self.assertEqual(len(res_fail), 1)
        self.assertFalse(res_fail[0]["ok"])
        self.assertTrue(res_fail[0]["assertion_failed"])
        self.assertIn("expected 'Saved' to be present", res_fail[0]["error"])
        self.assertEqual(inp_fail.clicks, [])

    def test_assert_text_present_false_polling_case_sensitivity_and_background(self) -> None:
        # 1. Immediate present=False passes when absent
        eng_abs, _, _, _ = _build_engine(ocr_seq=[[_word("Ready", 100, 100)]])
        res_abs = _parse_act_steps(eng_abs.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [{"op": "assert_text", "text": "Loading", "present": False}],
        }))
        self.assertTrue(res_abs[0]["ok"])
        self.assertFalse(res_abs[0]["expected_present"])
        self.assertFalse(res_abs[0]["observed_present"])

        # 2. Immediate present=False fails with coordinates when still visible
        eng_vis, _, _, _ = _build_engine(ocr_seq=[[_word("Spinner", 300, 220, 60, 20)]])
        res_vis = _parse_act_steps(eng_vis.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [{"op": "assert_text", "text": "Spinner", "present": False, "timeout_ms": 0}],
        }))
        self.assertFalse(res_vis[0]["ok"])
        self.assertTrue(res_vis[0]["assertion_failed"])
        self.assertIn("expected 'Spinner' to be absent", res_vis[0]["error"])
        self.assertIn("[330, 230]", res_vis[0]["error"])

        # 3. present=False with timeout_ms > 0 polls until gone
        eng_gone, ocr_gone, _, _ = _build_engine(ocr_seq=[
            [_word("Uploading", 300, 220)],
            [_word("Uploading", 300, 220)],
            [_word("Complete", 300, 220)],
        ])
        res_gone = _parse_act_steps(eng_gone.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [{"op": "assert_text", "text": "Uploading", "present": False, "timeout_ms": 500, "poll_ms": 10}],
        }))
        self.assertTrue(res_gone[0]["ok"])
        self.assertGreaterEqual(ocr_gone.scan_calls, 3)

        # 4. case_sensitive=True distinguishes "ERROR" vs "error" (both OCR and AX)
        eng_cs, _, _, _ = _build_engine(
            ocr_seq=[[_word("error", 100, 100)]],
            a11y_elements=[{"name": "error", "center": [120, 110]}],
        )
        res_cs_abs = _parse_act_steps(eng_cs.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [{"op": "assert_text", "text": "ERROR", "present": False, "case_sensitive": True}],
        }))
        self.assertTrue(res_cs_abs[0]["ok"])

        # 5. Background assert_text (present=True and present=False)
        eng_bg, _, _, _ = _build_engine(ocr_seq=[
            [_word("Pending", 100, 100)],
            [_word("Finished", 100, 100)],
            [_word("Finished", 100, 100)],
        ])
        res_bg = _parse_act_steps(eng_bg.tool_act({
            "background": True,
            "observe": "none",
            "settle": "none",
            "steps": [
                {"op": "assert_text", "text": "Pending", "present": False, "timeout_ms": 300, "poll_ms": 10},
                {"op": "assert_text", "text": "Finished", "present": True, "timeout_ms": 0},
            ],
        }))
        self.assertEqual([r["ok"] for r in res_bg], [True, True])

        # 6. Validation errors
        for bad_step in (
            {"op": "assert_text"},
            {"op": "assert_text", "text": ""},
            {"op": "assert_text", "text": "   "},
            {"op": "assert_text", "text": 123},
            {"op": "assert_text", "text": "Ok", "timeout_ms": -10},
            {"op": "assert_text", "text": "Ok", "poll_ms": -1},
            {"op": "assert_text", "text": "Ok", "area": [1, 2, 3]},
        ):
            with self.assertRaises(mcp.StepValidationError, msg=f"bad_step={bad_step!r}"):
                mcp.validate_act_steps([bad_step])


class TestSchemaAndTraceStatsCLI(unittest.TestCase):
    def test_schema_documents_wait_any_and_assert_text_and_trace_roundtrip(self) -> None:
        exported = mcp.export_mcp_schema()
        act_tool = next(t for t in exported["tools"] if t["name"] == "desktop_act")
        self.assertIn("wait_any", act_tool["description"])
        self.assertIn("assert_text", act_tool["description"])
        steps_desc = act_tool["inputSchema"]["properties"]["steps"]["description"]
        self.assertIn("wait_any", steps_desc)
        self.assertIn("assert_text", steps_desc)

        # Roundtrip live tool_act trace with wait_any, assert_text, and type -> replay-dry-run & trace-stats both pass
        with tempfile.TemporaryDirectory() as td:
            trace_file = os.path.join(td, "workflow.jsonl")
            with mock.patch.dict(os.environ, {"COMPUTER_USE_TRACE_FILE": trace_file}):
                eng, _, _, _ = _build_engine(ocr_seq=[
                    [_word("Save", 120, 80)],
                    [_word("Saved", 120, 80)],
                ])
                eng.tool_act({
                    "observe": "none",
                    "settle": "none",
                    "fast": True,
                    "steps": [
                        {"op": "type", "text": "super-secret-value", "mode": "keys"},
                        {"op": "wait_any", "texts": ["Save", "Replace"], "click": True, "timeout_ms": 200},
                        {"op": "assert_text", "text": "Saved", "present": True, "timeout_ms": 0},
                    ],
                })
            replay_rep = mcp.validate_trace_file(trace_file)
            self.assertTrue(replay_rep["ok"], msg=replay_rep)
            stats_rep = trace_stats.analyze_trace_file(trace_file)
            self.assertTrue(stats_rep["ok"], msg=stats_rep)
            self.assertEqual(stats_rep["total_events"], 3)
            self.assertEqual(stats_rep["ok_count"], 3)
            self.assertEqual(stats_rep["error_count"], 0)
            self.assertEqual(stats_rep["op_counts"], {"assert_text": 1, "type": 1, "wait_any": 1})
            self.assertTrue(stats_rep["redaction"]["ok"])
            self.assertEqual(stats_rep["redaction"]["checked_fields"], 1)
            self.assertEqual(stats_rep["redaction"]["redacted_fields"], 1)

    def test_percentile_math_flat_and_nested_traces(self) -> None:
        self.assertIsNone(trace_stats.compute_percentile([], 50.0))
        self.assertEqual(trace_stats.compute_percentile([42.0], 95.0), 42.0)
        self.assertEqual(trace_stats.compute_percentile([10.0, 20.0, 30.0, 40.0, 50.0], 50.0), 30.0)
        self.assertEqual(trace_stats.compute_percentile([10.0, 20.0, 30.0, 40.0, 50.0], 95.0), 48.0)
        self.assertEqual(trace_stats.compute_percentile([float(i) for i in range(1, 101)], 95.0), 95.05)

        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "flat.jsonl")
            rows = [
                {"op": "click", "ok": True, "duration_ms": 10.0},
                {"op": "click", "ok": True, "duration_ms": 20.0},
                {"op": "type", "ok": True, "duration_ms": 30.0, "args": {"op": "type", "text": "<redacted:5 chars>"}},
                {"op": "wait_any", "ok": False, "duration_ms": 40.0, "error": "timeout"},
                {"op": "assert_text", "ok": True, "duration_ms": 50.0},
            ]
            Path(p).write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            rep = trace_stats.analyze_trace_file(p)
            self.assertTrue(rep["ok"])
            self.assertEqual(rep["valid_records"], 5)
            self.assertEqual(rep["total_events"], 5)
            self.assertEqual(rep["ok_count"], 4)
            self.assertEqual(rep["error_count"], 1)
            self.assertEqual(rep["error_rate"], 0.2)
            self.assertEqual(rep["duration_ms"]["p50"], 30.0)
            self.assertEqual(rep["duration_ms"]["p95"], 48.0)
            self.assertEqual(rep["duration_ms"]["max"], 50.0)
            self.assertEqual(rep["duration_ms"]["mean"], 30.0)
            self.assertEqual(rep["per_op"]["click"]["count"], 2)
            self.assertEqual(rep["per_op"]["wait_any"]["error_rate"], 1.0)
            self.assertTrue(rep["redaction"]["ok"])

    def test_trace_stats_malformed_lines_unredacted_secrets_empty_and_cli(self) -> None:
        script = str(SCRIPTS / "computer_use_mcp.py")
        with tempfile.TemporaryDirectory() as td:
            # 1. Empty trace file does not crash and exits 0
            empty_p = os.path.join(td, "empty.jsonl")
            Path(empty_p).write_text("\n   \n", encoding="utf-8")
            r_empty = subprocess.run([sys.executable, script, "--trace-stats", empty_p, "--json"], capture_output=True, text=True, timeout=15)
            self.assertEqual(r_empty.returncode, 0, msg=r_empty.stderr)
            empty_rep = json.loads(r_empty.stdout)
            self.assertTrue(empty_rep["ok"])
            self.assertTrue(empty_rep["empty"])
            self.assertEqual(empty_rep["total_events"], 0)
            self.assertIsNone(empty_rep["duration_ms"]["p50"])

            # 2. Malformed lines + valid records -> does not crash, computes stats, flags malformed, exits 1
            corrupt_p = os.path.join(td, "corrupt.jsonl")
            Path(corrupt_p).write_text(
                json.dumps({"mode": "foreground", "ok": True, "elapsed_ms": 12.0, "steps": [{"step": 0, "op": "click", "ok": True, "elapsed_ms": 12.0}]}) + "\n"
                + "{not valid json\n"
                + "[]\n"
                + json.dumps({"mode": "background", "ok": False, "elapsed_ms": 28.0, "steps": [{"step": 0, "op": "wait_any", "ok": False, "elapsed_ms": 28.0}]}) + "\n",
                encoding="utf-8",
            )
            r_corrupt = subprocess.run([sys.executable, script, "--trace-stats", corrupt_p, "--json"], capture_output=True, text=True, timeout=15)
            self.assertEqual(r_corrupt.returncode, 1)
            c_rep = json.loads(r_corrupt.stdout)
            self.assertFalse(c_rep["ok"])
            self.assertEqual(c_rep["valid_records"], 2)
            self.assertEqual(c_rep["malformed_count"], 2)
            self.assertEqual([m["line"] for m in c_rep["malformed_lines"]], [2, 3])
            self.assertEqual(c_rep["total_events"], 2)
            self.assertEqual(c_rep["ok_count"], 1)
            self.assertEqual(c_rep["error_count"], 1)
            self.assertEqual(c_rep["modes"], {"background": 1, "foreground": 1})

            # 3. Unredacted sensitive fields fail integrity check without leaking raw secrets
            leak_p = os.path.join(td, "leak.jsonl")
            leak_rec = {
                "mode": "foreground",
                "ok": True,
                "elapsed_ms": 5.0,
                "steps": [
                    {"step": 0, "op": "type", "ok": True, "elapsed_ms": 2.0, "args": {"op": "type", "text": "TOPSECRET_PASS_123"}},
                    {"step": 1, "op": "repeat", "ok": True, "elapsed_ms": 3.0, "args": {"op": "repeat", "steps": [{"op": "click_and_type", "value": "RAW_TOKEN_XYZ"}]}},
                ],
            }
            Path(leak_p).write_text(json.dumps(leak_rec) + "\n", encoding="utf-8")
            r_leak_json = subprocess.run([sys.executable, script, "--trace-stats", leak_p, "--json"], capture_output=True, text=True, timeout=15)
            self.assertEqual(r_leak_json.returncode, 1)
            self.assertNotIn("TOPSECRET_PASS_123", r_leak_json.stdout)
            self.assertNotIn("RAW_TOKEN_XYZ", r_leak_json.stdout)
            l_rep = json.loads(r_leak_json.stdout)
            self.assertFalse(l_rep["ok"])
            self.assertFalse(l_rep["redaction"]["ok"])
            self.assertEqual(l_rep["redaction"]["unredacted_count"], 2)

            r_leak_txt = subprocess.run([sys.executable, script, "--trace-stats", leak_p], capture_output=True, text=True, timeout=15)
            self.assertEqual(r_leak_txt.returncode, 1)
            self.assertIn("redaction: FAILED", r_leak_txt.stdout)
            self.assertNotIn("TOPSECRET_PASS_123", r_leak_txt.stdout)

            # 4. Missing file and directory return exit 1 cleanly
            r_miss = subprocess.run([sys.executable, script, "--trace-stats", os.path.join(td, "missing.jsonl")], capture_output=True, text=True, timeout=15)
            self.assertEqual(r_miss.returncode, 1)
            r_dir = subprocess.run([sys.executable, script, "--trace-stats", td, "--json"], capture_output=True, text=True, timeout=15)
            self.assertEqual(r_dir.returncode, 1)
            self.assertFalse(json.loads(r_dir.stdout)["ok"])

            # 5. Combining --trace-stats with --doctor --json is rejected cleanly
            r_bad = subprocess.run([sys.executable, script, "--trace-stats", empty_p, "--doctor", "--json"], capture_output=True, text=True, timeout=15)
            self.assertNotEqual(r_bad.returncode, 0)
            self.assertIn("--json cannot combine", r_bad.stderr)


if __name__ == "__main__":
    unittest.main()
