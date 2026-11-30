"""Headless cross-platform unit and CLI tests for assert_clipboard and --filter-trace."""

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


def _solid_frame(w: int = 400, h: int = 300) -> Frame:
    return Frame(
        rgba=bytes([24, 24, 24, 255]) * (w * h),
        origin_x=0,
        origin_y=0,
        width=w,
        height=h,
        scale=1.0,
        backend="mock",
        capture_ms=1.0,
    )


def _parse_steps(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    txt = blocks[0]["text"]
    for line in txt.splitlines():
        if line.startswith("STEPS: "):
            return json.loads(line[len("STEPS: "):])
    raise AssertionError(f"STEPS line missing:\n{txt}")


class _MockWindows:
    backend = "mock-windows"

    def screen_size(self) -> tuple[int, int]:
        return (400, 300)

    def virtual_bounds(self) -> tuple[int, int, int, int]:
        return (0, 0, 400, 300)

    def cursor_pos(self) -> tuple[int, int]:
        return (10, 10)

    def state(self) -> dict[str, Any]:
        w = {"id": "w1", "app": "App", "title": "Main", "x": 0, "y": 0, "w": 400, "h": 300, "active": True}
        return {"screen": {"x": 0, "y": 0, "w": 400, "h": 300}, "cursor": {"x": 10, "y": 10}, "active": w, "windows": [w]}


class _MockCapture:
    backend = "mock-capture"

    def capture(self, **kw: Any) -> Frame:
        return _solid_frame()

    def diff_frames(self, a: Frame, b: Frame, ignore_rects=None) -> dict[str, Any]:
        return {"changed_pct": 0.0, "changed_bbox": None, "changed_regions": []}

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

    def move(self, x, y, **kw):
        return (x, y)

    def hotkey(self, keys, count=1):
        pass

    def type_text(self, text, **kw):
        pass

    def close(self):
        pass


class _MockA11y:
    available = False

    def snapshot(self, *a, **kw):
        return {"elements": [], "formatted": "(none)", "is_diff": False, "elapsed_ms": 0.0}

    def find_by_text(self, *a, **kw):
        return None

    def get_ref(self, ref_id: int):
        return None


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


class _SequenceClipboard:
    backend = "mock-clipboard"

    def __init__(self, seq: list[str | None]) -> None:
        self._seq = list(seq)
        self.calls = 0

    def get_text(self) -> str | None:
        idx = min(self.calls, len(self._seq) - 1)
        self.calls += 1
        return self._seq[idx]

    def set_text(self, text: str) -> None:
        self._seq = [text]


class _MockOCR:
    available = False
    backend_name = "mock-ocr"
    tessdata_fast = True

    def scan_frame(self, frame: Frame, **kw):
        return []

    def find_text(self, frame: Frame, query: str, **kw):
        return None

    def close(self):
        pass


class _MockBackground:
    active = True

    def status(self):
        return {"active": True, "backend": "mock-bg"}

    def capture(self, area=None, **kw):
        return _solid_frame()

    def click(self, x, y, *, button="left", count=1):
        return (x, y)


def _build_engine(clip_seq: list[str | None]) -> tuple[mcp.DesktopEngine, _SequenceClipboard, _MockInput]:
    clip = _SequenceClipboard(clip_seq)
    inp = _MockInput()
    eng = mcp.DesktopEngine(
        windows=_MockWindows(),
        capture=_MockCapture(),
        a11y=_MockA11y(),
        input_driver=inp,
        clipboard=clip,
        overlay=_MockOverlay(),
        ocr=_MockOCR(),
        background=_MockBackground(),
        policy=policy.AppPolicy(),
    )
    return eng, clip, inp


def _run_cli(*args: str, stdin_text: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPTS / "computer_use_mcp.py"), *args],
        input=stdin_text,
        capture_output=True,
        text=True,
        timeout=15,
    )


class TestAssertClipboardStepOp(unittest.TestCase):
    def test_assert_clipboard_substring_exact_regex_case_sensitive(self) -> None:
        eng, _, _ = _build_engine(["Order #A-4821 Confirmed"])
        res = _parse_steps(eng.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [
                {"op": "assert_clipboard", "text": "confirmed"},
                {"op": "assert_clipboard", "text": "Order #A-4821 Confirmed", "exact": True, "case_sensitive": True},
                {"op": "assert_clipboard", "text": r"#[A-Z]-\d{4}", "regex": True},
            ],
        }))
        self.assertEqual([r["ok"] for r in res], [True, True, True])
        self.assertEqual([r["matched"] for r in res], [True, True, True])
        self.assertEqual([r["match"] for r in res], ["substring", "exact", "regex"])
        self.assertEqual([r["length"] for r in res], [23, 23, 23])

    def test_assert_clipboard_absent_and_zero_secret_leak_on_failure(self) -> None:
        clip_secret = "LIVE_BEARER_TOKEN_998877"
        expected_secret = "EXPECTED_SECRET_XYZ123"
        eng, _, _ = _build_engine([clip_secret])

        # absent=True succeeds when pattern is not present
        ok_res = _parse_steps(eng.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [{"op": "assert_clipboard", "text": expected_secret, "absent": True}],
        }))
        self.assertTrue(ok_res[0]["ok"])
        self.assertTrue(ok_res[0]["absent"])
        self.assertEqual(ok_res[0]["length"], len(clip_secret))
        self.assertNotIn(clip_secret, json.dumps(ok_res))
        self.assertNotIn(expected_secret, json.dumps(ok_res))

        # Mismatch failure NEVER leaks clipboard content or expected pattern
        fail_res = _parse_steps(eng.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [{"op": "assert_clipboard", "text": expected_secret}],
        }))
        self.assertFalse(fail_res[0]["ok"])
        self.assertTrue(fail_res[0].get("assertion_failed"))
        self.assertNotIn(clip_secret, fail_res[0]["error"])
        self.assertNotIn(expected_secret, fail_res[0]["error"])
        self.assertIn(f"length={len(clip_secret)}", fail_res[0]["error"])

        # absent=True failure NEVER leaks clipboard content or forbidden pattern
        fail_abs = _parse_steps(eng.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [{"op": "assert_clipboard", "text": clip_secret, "absent": True}],
        }))
        self.assertFalse(fail_abs[0]["ok"])
        self.assertNotIn(clip_secret, fail_abs[0]["error"])

    def test_assert_clipboard_optional_retry_repeat_and_background_parity(self) -> None:
        eng, _, inp = _build_engine(["old", "copied-result-42", "copied-result-42", "copied-result-42"])
        res = _parse_steps(eng.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [
                {"op": "assert_clipboard", "text": "copied-result-42", "exact": True, "retry": {"attempts": 3, "delay_ms": 0}},
                {"op": "assert_clipboard", "text": "never-present", "optional": True},
                {"op": "repeat", "count": 2, "delay_ms": 0, "steps": [{"op": "assert_clipboard", "text": r"\d+$", "regex": True}]},
                {"op": "click", "x": 15, "y": 25},
            ],
        }))
        self.assertEqual([r["ok"] for r in res], [True, True, True, True])
        self.assertEqual(res[0]["attempts_used"], 2)
        self.assertTrue(res[1]["skipped_optional"])
        self.assertEqual(inp.clicks, [(15, 25, "left", 1)])

        # Background mode parity
        eng_bg, _, _ = _build_engine(["bg-clip-ok"])
        res_bg = _parse_steps(eng_bg.tool_act({
            "background": True,
            "observe": "none",
            "settle": "none",
            "steps": [
                {"op": "assert_clipboard", "text": "bg-clip-ok", "match": "exact"},
                {"op": "assert_clipboard", "text": "nope", "absent": True},
            ],
        }))
        self.assertEqual([r["ok"] for r in res_bg], [True, True])
        self.assertTrue(res_bg[0]["matched"])
        self.assertTrue(res_bg[1]["absent"])

    def test_assert_clipboard_redaction_in_trace_audit_export_and_dry_run(self) -> None:
        secret = "ghp_TopSecretClipboardToken99"
        with tempfile.TemporaryDirectory() as td:
            tf = os.path.join(td, "clip_trace.jsonl")
            af = os.path.join(td, "clip_audit.jsonl")
            with mock.patch.dict(os.environ, {"COMPUTER_USE_TRACE_FILE": tf, "COMPUTER_USE_AUDIT_LOG": af}):
                eng, _, _ = _build_engine([secret])
                step_list = [{"op": "assert_clipboard", "text": secret, "exact": True}]

                # dry_run never echoes raw secret text
                dry = eng.tool_act({"dry_run": True, "steps": step_list})
                self.assertNotIn(secret, dry[0]["text"])
                dry_obj = json.loads(dry[0]["text"])
                self.assertEqual(dry_obj["plan"][0]["chars"], len(secret))

                # Execute + audit + trace
                eng.tool_act({"observe": "none", "settle": "none", "fast": True, "steps": step_list})
                eng.audit("desktop_act", {"steps": step_list}, True, 1.5)

            raw_trace = Path(tf).read_text(encoding="utf-8")
            raw_audit = Path(af).read_text(encoding="utf-8")
            self.assertNotIn(secret, raw_trace)
            self.assertNotIn(secret, raw_audit)

            # All analyzers validate cleanly with zero redaction violations
            self.assertTrue(mcp.validate_trace_file(tf)["ok"])
            t_stats = trace_stats.analyze_trace_file(tf)
            self.assertTrue(t_stats["ok"])
            self.assertTrue(t_stats["redaction"]["ok"])
            self.assertEqual(t_stats["redaction"]["redacted_fields"], 1)

            a_stats = trace_stats.analyze_audit_log(af)
            self.assertTrue(a_stats["ok"])
            self.assertTrue(a_stats["redaction"]["ok"])
            self.assertEqual(a_stats["redaction"]["redacted_fields"], 1)

            # Export -> validate roundtrip never leaks secret
            r_exp = _run_cli("--export-steps", tf)
            self.assertEqual(r_exp.returncode, 0, msg=r_exp.stderr)
            self.assertNotIn(secret, r_exp.stdout)
            r_val = _run_cli("--validate-steps", "-", "--json", stdin_text=r_exp.stdout)
            self.assertEqual(r_val.returncode, 0, msg=r_val.stderr)
            self.assertTrue(json.loads(r_val.stdout)["valid"])

    def test_assert_clipboard_validation_errors_and_schema(self) -> None:
        for bad in (
            {"op": "assert_clipboard"},
            {"op": "assert_clipboard", "text": ""},
            {"op": "assert_clipboard", "text": "   "},
            {"op": "assert_clipboard", "text": 123},
            {"op": "assert_clipboard", "text": "ok", "absent": "no"},
            {"op": "assert_clipboard", "text": "ok", "case_sensitive": 1},
            {"op": "assert_clipboard", "text": "ok", "match": "glob"},
            {"op": "assert_clipboard", "text": "[unclosed", "regex": True},
            {"op": "assert_clipboard", "text": "ok", "exact": True, "regex": True},
        ):
            with self.assertRaises(mcp.StepValidationError, msg=f"bad={bad!r}"):
                mcp.validate_act_steps([bad])

        schema = mcp.export_mcp_schema()
        act_desc = next(t for t in schema["tools"] if t["name"] == "desktop_act")["inputSchema"]["properties"]["steps"]["description"]
        self.assertIn("assert_clipboard", act_desc)

    def test_assert_clipboard_handles_empty_or_none_clipboard(self) -> None:
        eng_empty, _, _ = _build_engine([None, ""])
        res = _parse_steps(eng_empty.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [
                {"op": "assert_clipboard", "text": "anything", "absent": True},
                {"op": "assert_clipboard", "text": "anything"},
            ],
        }))
        self.assertTrue(res[0]["ok"])
        self.assertEqual(res[0]["length"], 0)
        self.assertFalse(res[1]["ok"])
        self.assertTrue(res[1].get("assertion_failed"))


class TestFilterTraceCLI(unittest.TestCase):
    @staticmethod
    def _sample_records() -> list[dict[str, Any]]:
        return [
            {
                "schema_version": 1,
                "ts": "2026-11-30T07:00:01.000Z",
                "mode": "foreground",
                "step_count": 1,
                "ok": True,
                "elapsed_ms": 12.0,
                "steps": [{"step": 0, "op": "click", "ok": True, "elapsed_ms": 12.0, "args": {"op": "click", "x": 10, "y": 20}}],
            },
            {
                "schema_version": 1,
                "ts": "2026-11-30T07:00:02.000Z",
                "mode": "foreground",
                "step_count": 1,
                "ok": False,
                "elapsed_ms": 45.0,
                "steps": [{"step": 0, "op": "click", "ok": False, "elapsed_ms": 45.0, "args": {"op": "click", "text": "Missing"}, "error": "not found"}],
            },
            {
                "schema_version": 1,
                "ts": "2026-11-30T07:00:03.000Z",
                "mode": "foreground",
                "step_count": 1,
                "ok": True,
                "elapsed_ms": 80.0,
                "steps": [{"step": 0, "op": "type", "ok": True, "elapsed_ms": 80.0, "args": {"op": "type", "text": "<redacted:8 chars>"}}],
            },
            {
                "schema_version": 1,
                "ts": "2026-11-30T07:00:04.000Z",
                "mode": "foreground",
                "step_count": 1,
                "ok": False,
                "elapsed_ms": 120.0,
                "steps": [{"step": 0, "op": "assert_clipboard", "ok": False, "elapsed_ms": 120.0, "args": {"op": "assert_clipboard", "text": "<redacted:9 chars>"}, "error": "mismatch"}],
            },
        ]

    @staticmethod
    def _write_jsonl(path: str, records: list[dict[str, Any]]) -> None:
        Path(path).write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")

    def test_filter_trace_op_repeatable_and_comma_separated_stdout_jsonl(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tf = os.path.join(td, "in.jsonl")
            self._write_jsonl(tf, self._sample_records())

            # Comma-separated --op
            r1 = _run_cli("--filter-trace", tf, "--op", "type,assert_clipboard")
            self.assertEqual(r1.returncode, 0, msg=r1.stderr)
            out1 = [json.loads(ln) for ln in r1.stdout.splitlines() if ln.strip()]
            self.assertEqual(len(out1), 2)
            self.assertEqual([r["steps"][0]["op"] for r in out1], ["type", "assert_clipboard"])

            # Repeatable --op
            r2 = _run_cli("--filter-trace", tf, "--op", "click", "--op", "type")
            self.assertEqual(r2.returncode, 0, msg=r2.stderr)
            out2 = [json.loads(ln) for ln in r2.stdout.splitlines() if ln.strip()]
            self.assertEqual(len(out2), 3)

    def test_filter_trace_errors_only_min_ms_and_composable_and(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tf = os.path.join(td, "in.jsonl")
            self._write_jsonl(tf, self._sample_records())

            # --errors-only
            r_err = _run_cli("--filter-trace", tf, "--errors-only", "--json")
            self.assertEqual(r_err.returncode, 0, msg=r_err.stderr)
            d_err = json.loads(r_err.stdout)
            self.assertEqual(d_err["matched_records"], 2)
            self.assertEqual(d_err["dropped_records"], 2)

            # --min-ms 50
            r_ms = _run_cli("--filter-trace", tf, "--min-ms", "50", "--json")
            self.assertEqual(r_ms.returncode, 0, msg=r_ms.stderr)
            d_ms = json.loads(r_ms.stdout)
            self.assertEqual(d_ms["matched_records"], 2)
            self.assertEqual([r["elapsed_ms"] for r in d_ms["records"]], [80.0, 120.0])

            # Composable AND: --op click --errors-only --min-ms 30 -> only record #2 (45ms failed click)
            r_and = _run_cli("--filter-trace", tf, "--op", "click", "--errors-only", "--min-ms", "30", "--json")
            self.assertEqual(r_and.returncode, 0, msg=r_and.stderr)
            d_and = json.loads(r_and.stdout)
            self.assertEqual(d_and["matched_records"], 1)
            self.assertEqual(d_and["records"][0]["elapsed_ms"], 45.0)
            self.assertEqual(d_and["filters"], {"ops": ["click"], "errors_only": True, "min_ms": 30.0})

    def test_filter_trace_atomic_out_file_and_pipe_to_trace_stats(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tf = os.path.join(td, "in.jsonl")
            out_dir = os.path.join(td, "filtered")
            out_p = os.path.join(out_dir, "errors.jsonl")
            self._write_jsonl(tf, self._sample_records())

            r = _run_cli("--filter-trace", tf, "--errors-only", "--out", out_p, "--json")
            self.assertEqual(r.returncode, 0, msg=r.stderr)
            summary = json.loads(r.stdout)
            self.assertTrue(summary["ok"])
            self.assertEqual(summary["out_path"], out_p)
            self.assertEqual(summary["matched_records"], 2)
            self.assertNotIn("records", summary)
            self.assertEqual(os.listdir(out_dir), ["errors.jsonl"])

            # Filtered trace validates cleanly with --trace-stats
            r_stats = _run_cli("--trace-stats", out_p, "--json")
            self.assertEqual(r_stats.returncode, 0, msg=r_stats.stderr)
            st = json.loads(r_stats.stdout)
            self.assertTrue(st["ok"])
            self.assertEqual(st["total_events"], 2)
            self.assertEqual(st["error_count"], 2)

    def test_filter_trace_enforces_redaction_on_unredacted_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tf = os.path.join(td, "leaky.jsonl")
            out_p = os.path.join(td, "clean.jsonl")
            sec_a = "LEAKED_TYPE_SECRET_11"
            sec_b = "LEAKED_CLIP_SECRET_22"
            self._write_jsonl(tf, [
                {
                    "ts": "2026-11-30T07:00:00Z",
                    "mode": "foreground",
                    "step_count": 2,
                    "ok": True,
                    "elapsed_ms": 15.0,
                    "steps": [
                        {"step": 0, "op": "type", "ok": True, "elapsed_ms": 10.0, "args": {"op": "type", "text": sec_a}},
                        {"step": 1, "op": "assert_clipboard", "ok": True, "elapsed_ms": 5.0, "args": {"op": "assert_clipboard", "text": sec_b}},
                    ],
                }
            ])

            r = _run_cli("--filter-trace", tf, "--out", out_p, "--json")
            self.assertEqual(r.returncode, 0, msg=r.stderr)
            summary = json.loads(r.stdout)
            self.assertEqual(summary["redacted_fields_fixed"], 2)
            clean_txt = Path(out_p).read_text(encoding="utf-8")
            self.assertNotIn(sec_a, clean_txt)
            self.assertNotIn(sec_b, clean_txt)
            self.assertIn(f"<redacted:{len(sec_a)} chars>", clean_txt)
            self.assertIn(f"<redacted:{len(sec_b)} chars>", clean_txt)
            self.assertTrue(trace_stats.analyze_trace_file(out_p)["redaction"]["ok"])

    def test_filter_trace_zero_matches_returns_exit_0(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tf = os.path.join(td, "in.jsonl")
            out_p = os.path.join(td, "empty_out.jsonl")
            self._write_jsonl(tf, self._sample_records())

            r = _run_cli("--filter-trace", tf, "--op", "scroll", "--out", out_p, "--json")
            self.assertEqual(r.returncode, 0, msg=r.stderr)
            self.assertEqual(json.loads(r.stdout)["matched_records"], 0)
            self.assertEqual(Path(out_p).read_text(encoding="utf-8"), "")

    def test_filter_trace_errors_and_dangling_flag_guards_exit_2(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tf = os.path.join(td, "good.jsonl")
            self._write_jsonl(tf, self._sample_records()[:1])

            # Missing file, directory, malformed JSONL, oversized trace, directory --out -> exit 1
            self.assertEqual(_run_cli("--filter-trace", os.path.join(td, "missing.jsonl")).returncode, 1)
            self.assertEqual(_run_cli("--filter-trace", td).returncode, 1)
            bad_p = os.path.join(td, "bad.jsonl")
            Path(bad_p).write_text("{broken\n", encoding="utf-8")
            self.assertEqual(_run_cli("--filter-trace", bad_p).returncode, 1)
            self.assertEqual(_run_cli("--filter-trace", tf, "--out", td).returncode, 1)
            rep_big = trace_stats.filter_trace_file(tf, max_bytes=10)
            self.assertFalse(rep_big["ok"])

            # Invalid/negative --min-ms, empty --op, and dangling flags without --filter-trace -> exit 2
            for bad_args in (
                ("--op", "click"),
                ("--errors-only",),
                ("--min-ms", "10"),
                ("--out", os.path.join(td, "x.jsonl")),
                ("--filter-trace", tf, "--min-ms", "-1"),
                ("--filter-trace", tf, "--min-ms", "nan"),
                ("--filter-trace", tf, "--op", " , "),
            ):
                r_bad = _run_cli(*bad_args)
                self.assertEqual(r_bad.returncode, 2, msg=f"args={bad_args}, stderr={r_bad.stderr}")


if __name__ == "__main__":
    unittest.main()
