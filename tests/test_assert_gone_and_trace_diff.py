"""Headless cross-platform unit and CLI tests for assert_gone step op and --diff-traces."""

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

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import computer_use_mcp as mcp  # noqa: E402
import policy  # noqa: E402
import trace_stats  # noqa: E402
from capture import Frame  # noqa: E402


def _solid_frame(w: int = 500, h: int = 320, value: int = 24) -> Frame:
    return Frame(
        rgba=bytes([value, value, value, 255]) * (w * h),
        origin_x=0,
        origin_y=0,
        width=w,
        height=h,
        scale=1.0,
        backend="mock",
        capture_ms=1.0,
    )


def _word(text: str, x: int, y: int, w: int = 60, h: int = 20, conf: float = 95.0) -> dict[str, Any]:
    return {
        "text": text,
        "x": x,
        "y": y,
        "w": w,
        "h": h,
        "cx": x + w // 2,
        "cy": y + h // 2,
        "conf": conf,
    }


def _parse_steps(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    txt = blocks[0]["text"]
    for line in txt.splitlines():
        if line.startswith("STEPS: "):
            return json.loads(line[len("STEPS: "):])
    raise AssertionError(f"STEPS line missing:\n{txt}")


class _MockWindows:
    backend = "mock-windows"

    def screen_size(self) -> tuple[int, int]:
        return (500, 320)

    def virtual_bounds(self) -> tuple[int, int, int, int]:
        return (0, 0, 500, 320)

    def cursor_pos(self) -> tuple[int, int]:
        return (10, 10)

    def state(self) -> dict[str, Any]:
        win = {"id": "w1", "app": "App", "title": "Main", "x": 0, "y": 0, "w": 500, "h": 320, "active": True}
        return {"screen": {"x": 0, "y": 0, "w": 500, "h": 320}, "cursor": {"x": 10, "y": 10}, "active": win, "windows": [win]}


class _MockCapture:
    backend = "mock-capture"

    def __init__(self) -> None:
        self.n = 0

    def capture(self, **kwargs: Any) -> Frame:
        self.n += 1
        return _solid_frame(value=(20 + self.n * 3) % 240)

    def diff_frames(self, a: Frame, b: Frame, ignore_rects=None) -> dict[str, Any]:
        return {"changed_pct": 10.0, "changed_bbox": [0, 0, 500, 320], "changed_regions": []}

    def diff_from_last(self, f: Frame, ignore_rects=None):
        return None


class _MockInput:
    backend = "mock-input"
    layout = "us"

    def __init__(self) -> None:
        self.clicks: list[tuple[int | None, int | None, str, int]] = []

    def click(self, x=None, y=None, *, button="left", count=1, modifiers=None):
        self.clicks.append((x, y, button, count))
        return (x or 0, y or 0)

    def move(self, x, y, **kwargs):
        return (x, y)

    def hotkey(self, keys, count=1):
        pass

    def type_text(self, text, **kwargs):
        pass

    def close(self):
        pass


class _MockA11y:
    def __init__(self, elements: list[dict[str, Any]] | None = None) -> None:
        self.available = bool(elements)
        self._elements = list(elements or [])
        self._ref_map = {i + 1: dict(el) for i, el in enumerate(self._elements)}

    def snapshot(self, *args, **kwargs):
        return {"elements": list(self._elements), "formatted": "(mock)", "is_diff": False, "elapsed_ms": 0.1}

    def find_by_text(self, query: str):
        ql = query.lower()
        for el in self._elements:
            if ql in str(el.get("name") or "").lower():
                return dict(el)
        return None

    def get_ref(self, ref_id: int):
        return self._ref_map.get(ref_id)


class _MockOverlay:
    backend = "disabled"

    def ignore_rects(self):
        return []

    def active_dirty_rect(self):
        return None

    def show_move(self, *a, **kw):
        pass

    def show_click(self, *a, **kw):
        pass

    def glide_to(self, *a, **kw):
        pass

    def close(self):
        pass


class _MockClipboard:
    backend = "mock-clipboard"

    def get_text(self):
        return ""

    def set_text(self, text: str):
        pass


class _SequenceOCR:
    available = True
    backend_name = "mock-ocr"
    tessdata_fast = True

    def __init__(self, seq: list[list[dict[str, Any]]]) -> None:
        self._seq = list(seq)
        self.calls = 0

    def scan_frame(self, frame: Frame, **kwargs) -> list[dict[str, Any]]:
        idx = min(self.calls, len(self._seq) - 1)
        self.calls += 1
        return list(self._seq[idx])

    def find_text(self, frame: Frame, query: str, **kwargs):
        words = self.scan_frame(frame)
        return mcp.match_ocr_phrase(words, query, case_sensitive=kwargs.get("case_sensitive", False))

    def close(self):
        pass


class _MockBackground:
    active = True

    def __init__(self) -> None:
        self.clicks: list[tuple[int, int, str, int]] = []
        self._n = 0

    def status(self):
        return {"active": True, "backend": "mock-bg"}

    def capture(self, area=None, **kwargs):
        self._n += 1
        return _solid_frame(value=(30 + self._n * 4) % 240)

    def click(self, x, y, *, button="left", count=1):
        self.clicks.append((x, y, button, count))
        return (x, y)


def _build_engine(
    *,
    ocr_seq: list[list[dict[str, Any]]],
    a11y_elements: list[dict[str, Any]] | None = None,
) -> tuple[mcp.DesktopEngine, _SequenceOCR, _MockInput]:
    ocr = _SequenceOCR(ocr_seq)
    inp = _MockInput()
    eng = mcp.DesktopEngine(
        windows=_MockWindows(),
        capture=_MockCapture(),
        a11y=_MockA11y(a11y_elements),
        input_driver=inp,
        clipboard=_MockClipboard(),
        overlay=_MockOverlay(),
        ocr=ocr,
        background=_MockBackground(),
        policy=policy.AppPolicy(),
    )
    return eng, ocr, inp


class TestAssertGoneStepOp(unittest.TestCase):
    def test_assert_gone_passes_absent_and_fails_present_with_coords_ocr_and_ax(self) -> None:
        # 1. Absent -> instant pass with absent=True and zero sleep
        eng_ok, ocr_ok, _ = _build_engine(ocr_seq=[[_word("Ready", 100, 80)]])
        steps_ok = _parse_steps(eng_ok.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [{"op": "assert_gone", "text": "Loading"}],
        }))
        self.assertTrue(steps_ok[0]["ok"])
        self.assertTrue(steps_ok[0]["absent"])
        self.assertEqual(steps_ok[0]["text"], "Loading")
        self.assertEqual(steps_ok[0]["match"], "substring")
        self.assertEqual(ocr_ok.calls, 1)

        # 2. Present in OCR -> fails with matched text and [x,y] coordinates
        eng_fail, _, _ = _build_engine(ocr_seq=[[_word("Loading", 160, 120, 70, 20)]])
        steps_fail = _parse_steps(eng_fail.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [{"op": "assert_gone", "text": "Loading"}],
        }))
        self.assertFalse(steps_fail[0]["ok"])
        self.assertTrue(steps_fail[0].get("assertion_failed"))
        self.assertIn("Loading", steps_fail[0]["error"])
        self.assertIn("[195, 130]", steps_fail[0]["error"])

        # 3. Present in AX tree -> fails via AX without needing OCR
        eng_ax, ocr_ax, _ = _build_engine(
            ocr_seq=[[]],
            a11y_elements=[{"name": "Fatal: timeout", "bbox": [200, 90, 120, 24], "center": [260, 102]}],
        )
        steps_ax = _parse_steps(eng_ax.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [{"op": "assert_gone", "text": r"Fatal:\s+\w+", "regex": True}],
        }))
        self.assertFalse(steps_ax[0]["ok"])
        self.assertIn("Fatal: timeout", steps_ax[0]["error"])
        self.assertIn("[260, 102]", steps_ax[0]["error"])
        self.assertEqual(ocr_ax.calls, 0)

    def test_assert_gone_exact_regex_area_near_case_sensitive(self) -> None:
        words = [
            _word("Saved", 40, 40, 50, 20),
            _word("Error", 320, 180, 45, 20),
            _word("503", 372, 180, 35, 20),
            _word("Email", 40, 120, 50, 20),
            _word("Password", 40, 220, 70, 20),
            _word("Invalid", 40, 260, 60, 20),
        ]
        eng, _, _ = _build_engine(ocr_seq=[words])

        # Exact match: "Save" does NOT match "Saved"; "Saved" DOES match; case_sensitive distinguishes "saved"
        res_exact = _parse_steps(eng.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [
                {"op": "assert_gone", "text": "Save", "exact": True},
                {"op": "assert_gone", "text": "saved", "match": "exact", "case_sensitive": True},
                {"op": "assert_gone", "text": "Error", "area": [0, 0, 250, 300]},
                {"op": "assert_gone", "text": "Invalid", "near": {"text": "Email", "direction": "below", "max_dist": 80}},
            ],
        }))
        self.assertEqual([s["ok"] for s in res_exact], [True, True, True, True])
        self.assertEqual([s["absent"] for s in res_exact], [True, True, True, True])

        # Multi-word regex matches "Error 503" inside its area ROI -> fails with matched text + coords
        res_rx = _parse_steps(eng.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [{"op": "assert_gone", "text": r"Error\s+\d{3}", "match": "regex", "area": [300, 150, 150, 80]}],
        }))
        self.assertFalse(res_rx[0]["ok"])
        self.assertIn("Error 503", res_rx[0]["error"])
        self.assertIn("ocr(regex)", res_rx[0]["error"])

        # Spatial near catches "Invalid" below "Password"
        res_near = _parse_steps(eng.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [{"op": "assert_gone", "text": "Invalid", "near": {"text": "Password", "direction": "below", "max_dist": 80}}],
        }))
        self.assertFalse(res_near[0]["ok"])
        self.assertIn("[70, 270]", res_near[0]["error"])

    def test_assert_gone_optional_retry_background_repeat_validation_and_schema(self) -> None:
        # 1. Bounded retry succeeds on attempt 2 when spinner vanishes; optional skips persistent warning
        eng, ocr, inp = _build_engine(ocr_seq=[
            [_word("Spinner", 100, 100), _word("Warning", 220, 100)],
            [_word("Warning", 220, 100), _word("Done", 340, 100)],
            [_word("Warning", 220, 100), _word("Done", 340, 100)],
            [_word("Warning", 220, 100), _word("Done", 340, 100)],
        ])
        res = _parse_steps(eng.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [
                {"op": "assert_gone", "text": "Spinner", "retry": {"attempts": 3, "delay_ms": 0}},
                {"op": "assert_gone", "text": "Warning", "optional": True},
                {"op": "click", "text": "Done"},
            ],
        }))
        self.assertEqual([r["ok"] for r in res], [True, True, True])
        self.assertEqual(res[0]["attempts_used"], 2)
        self.assertTrue(res[0]["absent"])
        self.assertTrue(res[1]["skipped_optional"])
        self.assertEqual(inp.clicks, [(370, 110, "left", 1)])
        self.assertGreaterEqual(ocr.calls, 3)

        # 2. Background mode & repeat support
        eng_bg, _, _ = _build_engine(ocr_seq=[[_word("OK", 50, 50)]])
        res_bg = _parse_steps(eng_bg.tool_act({
            "background": True,
            "observe": "none",
            "settle": "none",
            "steps": [
                {"op": "assert_gone", "text": "Error"},
                {"op": "repeat", "count": 2, "delay_ms": 0, "steps": [{"op": "assert_gone", "text": "Crash"}]},
            ],
        }))
        self.assertEqual([r["ok"] for r in res_bg], [True, True])
        self.assertTrue(res_bg[0]["absent"])

        # 3. Validation rejects bad text, invalid regex, and conflicting match flags
        for bad in (
            {"op": "assert_gone", "text": ""},
            {"op": "assert_gone", "text": "   "},
            {"op": "assert_gone", "text": "[unclosed", "regex": True},
            {"op": "assert_gone", "text": "Err", "exact": True, "regex": True},
            {"op": "assert_gone", "text": "Err", "exact": True, "match": "regex"},
            {"op": "assert_gone", "text": "Err", "match": "glob"},
            {"op": "assert_gone", "text": "Err", "exact": "yes"},
            {"op": "assert_gone", "text": "Err", "timeout_ms": -1},
        ):
            with self.assertRaises(mcp.StepValidationError, msg=f"bad={bad!r}"):
                mcp.validate_act_steps([bad])

        # 4. dry_run, --schema, and trace replay roundtrip
        plan = mcp.validate_act_steps([
            {"op": "assert_gone", "text": r"Err-\d+", "regex": True, "optional": True, "retry": 2},
        ])
        self.assertTrue(plan["ok"])
        self.assertEqual(plan["plan"][0]["match"], "regex")
        self.assertTrue(plan["plan"][0]["optional"])
        self.assertEqual(plan["plan"][0]["retry"], {"attempts": 2, "delay_ms": 100})

        schema = mcp.export_mcp_schema()
        act_desc = next(t for t in schema["tools"] if t["name"] == "desktop_act")["inputSchema"]["properties"]["steps"]["description"]
        self.assertIn("assert_gone", act_desc)

        with tempfile.TemporaryDirectory() as td:
            tf = os.path.join(td, "ag.jsonl")
            with mock.patch.dict(os.environ, {"COMPUTER_USE_TRACE_FILE": tf}):
                eng_t, _, _ = _build_engine(ocr_seq=[[_word("Clean", 50, 50)]])
                eng_t.tool_act({
                    "observe": "none",
                    "settle": "none",
                    "fast": True,
                    "steps": [{"op": "assert_gone", "text": "Error", "exact": True}],
                })
            self.assertTrue(mcp.validate_trace_file(tf)["ok"])


class TestDiffTracesCLI(unittest.TestCase):
    @staticmethod
    def _write_trace(path: str, records: list[dict[str, Any]]) -> None:
        with open(path, "w", encoding="utf-8") as fh:
            for rec in records:
                fh.write(json.dumps(rec) + "\n")

    @staticmethod
    def _rec(steps: list[dict[str, Any]], *, elapsed_ms: float | None = None) -> dict[str, Any]:
        tot = elapsed_ms if elapsed_ms is not None else sum(float(s.get("elapsed_ms", 0.0)) for s in steps)
        return {
            "schema_version": 1,
            "ts": "2026-11-30T06:00:00.000Z",
            "mode": "foreground",
            "step_count": len(steps),
            "ok": all(bool(s.get("ok")) for s in steps),
            "elapsed_ms": tot,
            "steps": steps,
        }

    def _run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPTS / "computer_use_mcp.py"), *args],
            capture_output=True,
            text=True,
            timeout=15,
        )

    def test_diff_traces_improved_and_per_op_added_removed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            before_p = os.path.join(td, "before.jsonl")
            after_p = os.path.join(td, "after.jsonl")
            self._write_trace(before_p, [
                self._rec([
                    {"step": 0, "op": "click", "ok": True, "elapsed_ms": 40.0, "args": {"op": "click", "x": 10, "y": 10}},
                    {"step": 1, "op": "type", "ok": False, "elapsed_ms": 60.0, "args": {"op": "type", "text": "<redacted:5 chars>"}},
                    {"step": 2, "op": "wait", "ok": True, "elapsed_ms": 100.0, "args": {"op": "wait", "ms": 100}},
                ]),
            ])
            self._write_trace(after_p, [
                self._rec([
                    {"step": 0, "op": "click", "ok": True, "elapsed_ms": 20.0, "args": {"op": "click", "x": 10, "y": 10}},
                    {"step": 1, "op": "type", "ok": True, "elapsed_ms": 30.0, "args": {"op": "type", "text": "<redacted:5 chars>"}},
                    {"step": 2, "op": "assert_gone", "ok": True, "elapsed_ms": 15.0, "skipped_optional": True, "args": {"op": "assert_gone", "text": "Err", "optional": True}},
                ]),
            ])

            r = self._run_cli("--diff-traces", before_p, after_p, "--fail-on-regression", "--json")
            self.assertEqual(r.returncode, 0, msg=r.stderr)
            rep = json.loads(r.stdout)
            self.assertTrue(rep["ok"])
            self.assertEqual(rep["status"], "IMPROVED")
            self.assertFalse(rep["has_regression"])
            self.assertEqual(rep["overall"]["error_count"], {"before": 1, "after": 0, "delta": -1})
            self.assertEqual(rep["overall"]["skipped_optional_steps"], {"before": 0, "after": 1, "delta": 1})
            self.assertEqual(rep["added_ops"], ["assert_gone"])
            self.assertEqual(rep["removed_ops"], ["wait"])
            self.assertLess(rep["overall"]["latency_ms"]["p95"]["delta_ms"], 0.0)

    def test_diff_traces_regressions_failures_latency_and_redaction_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base_p = os.path.join(td, "base.jsonl")
            fail_p = os.path.join(td, "fail.jsonl")
            slow_p = os.path.join(td, "slow.jsonl")
            leak_p = os.path.join(td, "leak.jsonl")

            self._write_trace(base_p, [
                self._rec([
                    {"step": 0, "op": "click", "ok": True, "elapsed_ms": 20.0, "args": {"op": "click", "x": 1, "y": 1}},
                    {"step": 1, "op": "type", "ok": True, "elapsed_ms": 20.0, "args": {"op": "type", "text": "<redacted:6 chars>"}},
                ]),
            ])
            self._write_trace(fail_p, [
                self._rec([
                    {"step": 0, "op": "click", "ok": False, "elapsed_ms": 20.0, "attempts_used": 3, "retried": True, "args": {"op": "click", "x": 1, "y": 1}},
                    {"step": 1, "op": "type", "ok": True, "elapsed_ms": 20.0, "args": {"op": "type", "text": "<redacted:6 chars>"}},
                ]),
            ])
            self._write_trace(slow_p, [
                self._rec([
                    {"step": 0, "op": "click", "ok": True, "elapsed_ms": 30.0, "args": {"op": "click", "x": 1, "y": 1}},
                    {"step": 1, "op": "type", "ok": True, "elapsed_ms": 40.0, "args": {"op": "type", "text": "<redacted:6 chars>"}},
                ]),
            ])
            self._write_trace(leak_p, [
                self._rec([
                    {"step": 0, "op": "type", "ok": True, "elapsed_ms": 20.0, "args": {"op": "type", "text": "PLAINTEXT_SECRET"}},
                ]),
            ])

            # 1. New failure: exit 0 without --fail-on-regression, exit 2 with --fail-on-regression
            r_no_fail = self._run_cli("--diff-traces", base_p, fail_p)
            self.assertEqual(r_no_fail.returncode, 0, msg=r_no_fail.stderr)
            self.assertIn("Trace diff [REGRESSION]", r_no_fail.stdout)
            self.assertIn("REGRESSIONS (1):", r_no_fail.stdout)

            r_fail = self._run_cli("--diff-traces", base_p, fail_p, "--fail-on-regression", "--json")
            self.assertEqual(r_fail.returncode, 2)
            rep_fail = json.loads(r_fail.stdout)
            self.assertTrue(rep_fail["has_regression"])
            self.assertEqual([g["kind"] for g in rep_fail["regressions"]], ["failures"])
            self.assertEqual(rep_fail["regressed_ops"], ["click"])
            self.assertEqual(rep_fail["overall"]["retried_steps"]["delta"], 1)

            # 2. p95 latency regression: 20ms -> 39.5ms (+97.5%) fails default 25%, passes 120%
            r_slow_2 = self._run_cli("--diff-traces", base_p, slow_p, "--fail-on-regression", "--json")
            self.assertEqual(r_slow_2.returncode, 2)
            rep_slow = json.loads(r_slow_2.stdout)
            self.assertEqual([g["kind"] for g in rep_slow["regressions"]], ["p95_latency"])

            r_slow_0 = self._run_cli(
                "--diff-traces", base_p, slow_p, "--fail-on-regression", "--latency-threshold-pct", "120", "--json"
            )
            self.assertEqual(r_slow_0.returncode, 0, msg=r_slow_0.stderr)
            self.assertFalse(json.loads(r_slow_0.stdout)["has_regression"])

            # 3. Redaction regression detected -> exit 2 with --fail-on-regression
            r_leak = self._run_cli("--diff-traces", base_p, leak_p, "--fail-on-regression", "--json")
            self.assertEqual(r_leak.returncode, 2)
            rep_leak = json.loads(r_leak.stdout)
            self.assertIn("redaction", [g["kind"] for g in rep_leak["regressions"]])
            self.assertEqual(rep_leak["overall"]["redaction"]["delta_unredacted"], 1)

    def test_diff_traces_malformed_missing_and_cli_arg_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            good_p = os.path.join(td, "good.jsonl")
            bad_p = os.path.join(td, "bad.jsonl")
            miss_p = os.path.join(td, "missing.jsonl")
            self._write_trace(good_p, [
                self._rec([{"step": 0, "op": "click", "ok": True, "elapsed_ms": 10.0, "args": {"op": "click", "x": 1, "y": 1}}]),
            ])
            with open(bad_p, "w", encoding="utf-8") as fh:
                fh.write("{not valid json\n")

            r_bad = self._run_cli("--diff-traces", good_p, bad_p, "--json")
            self.assertEqual(r_bad.returncode, 1)
            rep_bad = json.loads(r_bad.stdout)
            self.assertFalse(rep_bad["ok"])
            self.assertEqual(rep_bad["status"], "ERROR")
            self.assertTrue(rep_bad["errors"])

            r_miss = self._run_cli("--diff-traces", good_p, miss_p)
            self.assertEqual(r_miss.returncode, 1)

            # Argparse guards
            r_for = self._run_cli("--fail-on-regression")
            self.assertNotEqual(r_for.returncode, 0)
            self.assertIn("--fail-on-regression requires --diff-traces", r_for.stderr)

            r_ltp = self._run_cli("--latency-threshold-pct", "10")
            self.assertNotEqual(r_ltp.returncode, 0)
            self.assertIn("--latency-threshold-pct requires --diff-traces", r_ltp.stderr)

            r_neg = self._run_cli("--diff-traces", good_p, good_p, "--latency-threshold-pct", "-5")
            self.assertNotEqual(r_neg.returncode, 0)


if __name__ == "__main__":
    unittest.main()
