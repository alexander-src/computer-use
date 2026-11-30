"""Headless cross-platform unit and CLI tests for assert_window and --export-steps."""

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


class _SequenceWindows:
    backend = "mock-windows"

    def __init__(self, seq: list[list[dict[str, Any]]]) -> None:
        self._seq = [list(wins) for wins in seq]
        self.state_calls = 0

    def screen_size(self) -> tuple[int, int]:
        return (400, 300)

    def virtual_bounds(self) -> tuple[int, int, int, int]:
        return (0, 0, 400, 300)

    def cursor_pos(self) -> tuple[int, int]:
        return (10, 10)

    def state(self) -> dict[str, Any]:
        idx = min(self.state_calls, len(self._seq) - 1)
        self.state_calls += 1
        wins = [dict(w) for w in self._seq[idx]]
        active = next((w for w in wins if w.get("active")), wins[0] if wins else None)
        return {
            "screen": {"x": 0, "y": 0, "w": 400, "h": 300},
            "cursor": {"x": 10, "y": 10},
            "active": active,
            "windows": wins,
        }


class _MockCapture:
    backend = "mock-capture"

    def capture(self, **kwargs: Any) -> Frame:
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
        self.typed: list[str] = []

    def click(self, x=None, y=None, *, button="left", count=1, modifiers=None):
        self.clicks.append((x, y, button, count))
        return (x or 0, y or 0)

    def move(self, x, y, **kwargs):
        return (x, y)

    def hotkey(self, keys, count=1):
        pass

    def type_text(self, text, **kwargs):
        self.typed.append(text)

    def type_keys(self, text, **kwargs):
        self.typed.append(text)

    def is_pure_ascii_typable(self, text: str) -> bool:
        return True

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


class _MockClipboard:
    backend = "mock-clipboard"

    def get_text(self):
        return ""

    def set_text(self, text: str):
        pass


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


def _build_engine(win_seq: list[list[dict[str, Any]]]) -> tuple[mcp.DesktopEngine, _SequenceWindows, _MockInput]:
    win = _SequenceWindows(win_seq)
    inp = _MockInput()
    eng = mcp.DesktopEngine(
        windows=win,
        capture=_MockCapture(),
        a11y=_MockA11y(),
        input_driver=inp,
        clipboard=_MockClipboard(),
        overlay=_MockOverlay(),
        ocr=_MockOCR(),
        background=_MockBackground(),
        policy=policy.AppPolicy(),
    )
    return eng, win, inp


def _run_cli(*args: str, stdin_text: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPTS / "computer_use_mcp.py"), *args],
        input=stdin_text,
        capture_output=True,
        text=True,
        timeout=15,
    )


class TestAssertWindowStepOp(unittest.TestCase):
    def test_assert_window_present_substring_active_preference_and_count(self) -> None:
        wins = [
            {"id": "w1", "app": "Firefox", "title": "Docs - Mozilla Firefox", "x": 0, "y": 0, "w": 800, "h": 600, "active": False},
            {"id": "w2", "app": "Firefox", "title": "Settings - Mozilla Firefox", "x": 50, "y": 50, "w": 800, "h": 600, "active": True},
        ]
        eng, _, _ = _build_engine([wins])
        steps = _parse_steps(eng.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [{"op": "assert_window", "app": "firefox"}],
        }))
        self.assertTrue(steps[0]["ok"])
        self.assertTrue(steps[0]["matched"])
        self.assertEqual(steps[0]["count"], 2)
        self.assertEqual(steps[0]["window"]["id"], "w2")
        self.assertEqual(steps[0]["window"]["title"], "Settings - Mozilla Firefox")

        # Missing window fails cleanly with AssertionError
        steps_miss = _parse_steps(eng.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [{"op": "assert_window", "app": "Blender"}],
        }))
        self.assertFalse(steps_miss[0]["ok"])
        self.assertTrue(steps_miss[0].get("assertion_failed"))
        self.assertIn("Blender", steps_miss[0]["error"])
        self.assertIn("0 matching windows", steps_miss[0]["error"])

    def test_assert_window_absent_true_passes_and_fails_with_details(self) -> None:
        wins = [
            {"id": "w1", "app": "TextEdit", "title": "Draft.txt", "x": 0, "y": 0, "w": 500, "h": 400, "active": True},
        ]
        eng, _, _ = _build_engine([wins])

        # Absent succeeds immediately with {absent: True, count: 0}
        ok_steps = _parse_steps(eng.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [{"op": "assert_window", "app": "CrashDialog", "absent": True}],
        }))
        self.assertTrue(ok_steps[0]["ok"])
        self.assertTrue(ok_steps[0]["absent"])
        self.assertEqual(ok_steps[0]["count"], 0)

        # Unexpectedly present window fails with details of matched window
        fail_steps = _parse_steps(eng.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [{"op": "assert_window", "app": "TextEdit", "absent": True}],
        }))
        self.assertFalse(fail_steps[0]["ok"])
        self.assertTrue(fail_steps[0].get("assertion_failed"))
        self.assertIn("Draft.txt", fail_steps[0]["error"])
        self.assertIn("w1", fail_steps[0]["error"])

    def test_assert_window_exact_regex_case_sensitive_and_intersection(self) -> None:
        wins = [
            {"id": "w1", "app": "Code", "title": "main.py - workspace", "x": 0, "y": 0, "w": 900, "h": 700, "active": True},
            {"id": "w2", "app": "CodeHelper", "title": "Helper", "x": 10, "y": 10, "w": 200, "h": 200, "active": False},
        ]
        eng, _, _ = _build_engine([wins])
        res = _parse_steps(eng.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [
                {"op": "assert_window", "app": "Code", "match": "exact"},
                {"op": "assert_window", "app": "code", "match": "exact", "case_sensitive": True, "absent": True},
                {"op": "assert_window", "app": r"^Code$", "title": r"main\.py\s+-\s+\w+", "match": "regex"},
                # Intersection: app matches w1, title does NOT match w1 -> absent=True passes
                {"op": "assert_window", "app": "Code", "title": "Helper", "match": "exact", "absent": True},
            ],
        }))
        self.assertEqual([r["ok"] for r in res], [True, True, True, True])
        self.assertEqual(res[0]["count"], 1)  # exact "Code" excludes "CodeHelper"
        self.assertEqual(res[2]["window"]["id"], "w1")

    def test_assert_window_optional_retry_and_repeat_resilience(self) -> None:
        # Window appears on 2nd state() call (succeeds on retry attempt 2)
        eng, _, inp = _build_engine([
            [{"id": "w0", "app": "Splash", "title": "Starting", "x": 0, "y": 0, "w": 300, "h": 200, "active": True}],
            [{"id": "w1", "app": "Editor", "title": "Ready", "x": 0, "y": 0, "w": 800, "h": 600, "active": True}],
        ])
        res = _parse_steps(eng.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [
                {"op": "assert_window", "app": "Editor", "retry": {"attempts": 3, "delay_ms": 0}},
                {"op": "assert_window", "app": "OptionalModal", "optional": True},
                {"op": "repeat", "count": 2, "delay_ms": 0, "steps": [{"op": "assert_window", "title": "Ready"}]},
                {"op": "click", "x": 20, "y": 30},
            ],
        }))
        self.assertEqual([r["ok"] for r in res], [True, True, True, True])
        self.assertEqual(res[0]["attempts_used"], 2)
        self.assertTrue(res[0]["matched"])
        self.assertTrue(res[1]["skipped_optional"])
        self.assertEqual(inp.clicks, [(20, 30, "left", 1)])

    def test_assert_window_background_mode_parity(self) -> None:
        wins = [
            {"id": "wb", "app": "Calculator", "title": "Calculator", "x": 0, "y": 0, "w": 300, "h": 400, "active": False},
        ]
        eng, _, _ = _build_engine([wins])
        res = _parse_steps(eng.tool_act({
            "background": True,
            "observe": "none",
            "settle": "none",
            "steps": [
                {"op": "assert_window", "app": "Calculator"},
                {"op": "assert_window", "title": "Error", "absent": True},
            ],
        }))
        self.assertEqual([r["ok"] for r in res], [True, True])
        self.assertEqual(res[0]["window"]["id"], "wb")
        self.assertTrue(res[1]["absent"])

    def test_assert_window_validation_dry_run_validate_steps_and_schema(self) -> None:
        for bad in (
            {"op": "assert_window"},
            {"op": "assert_window", "app": ""},
            {"op": "assert_window", "title": "   "},
            {"op": "assert_window", "app": 123},
            {"op": "assert_window", "app": "App", "absent": "yes"},
            {"op": "assert_window", "app": "App", "case_sensitive": 1},
            {"op": "assert_window", "app": "App", "match": "glob"},
            {"op": "assert_window", "app": "[unclosed", "match": "regex"},
            {"op": "assert_window", "app": "App", "title": "[unclosed", "match": "regex"},
        ):
            with self.assertRaises(mcp.StepValidationError, msg=f"bad={bad!r}"):
                mcp.validate_act_steps([bad])

        plan = mcp.validate_act_steps([
            {"op": "assert_window", "app": "Firefox", "title": r"Docs.*", "match": "regex", "absent": False},
        ])
        self.assertTrue(plan["ok"])
        self.assertEqual(plan["plan"][0]["app"], "Firefox")
        self.assertEqual(plan["plan"][0]["match"], "regex")
        self.assertFalse(plan["plan"][0]["absent"])

        # Schema exposes assert_window
        schema = mcp.export_mcp_schema()
        act_desc = next(t for t in schema["tools"] if t["name"] == "desktop_act")["inputSchema"]["properties"]["steps"]["description"]
        self.assertIn("assert_window", act_desc)

        # --validate-steps accepts assert_window cleanly
        r_val = _run_cli(
            "--validate-steps", "-", "--json",
            stdin_text=json.dumps([{"op": "assert_window", "app": "Firefox", "absent": True}]),
        )
        self.assertEqual(r_val.returncode, 0, msg=r_val.stderr)
        self.assertTrue(json.loads(r_val.stdout)["valid"])


class TestExportStepsCLI(unittest.TestCase):
    def test_export_steps_stdout_roundtrip_into_validate_steps_and_replay_dry_run(self) -> None:
        wins = [{"id": "w1", "app": "Notes", "title": "Scratch", "x": 0, "y": 0, "w": 400, "h": 300, "active": True}]
        with tempfile.TemporaryDirectory() as td:
            tf = os.path.join(td, "session.jsonl")
            secret = "MyTopSecretPass99!"
            with mock.patch.dict(os.environ, {"COMPUTER_USE_TRACE_FILE": tf}):
                eng, _, _ = _build_engine([wins])
                eng.tool_act({
                    "observe": "none",
                    "settle": "none",
                    "fast": True,
                    "steps": [
                        {"op": "assert_window", "app": "Notes"},
                        {"op": "click", "x": 50, "y": 60},
                        {"op": "type", "text": secret},
                        {"op": "repeat", "count": 2, "delay_ms": 0, "steps": [{"op": "click", "x": 80, "y": 90}]},
                    ],
                })

            # Trace passes --replay-dry-run
            self.assertTrue(mcp.validate_trace_file(tf)["ok"])

            # --export-steps emits clean replayable JSON workflow to stdout without unmasking secret
            r_exp = _run_cli("--export-steps", tf)
            self.assertEqual(r_exp.returncode, 0, msg=r_exp.stderr)
            self.assertNotIn(secret, r_exp.stdout)
            workflow = json.loads(r_exp.stdout)
            self.assertIn("steps", workflow)
            self.assertEqual(len(workflow["steps"]), 4)
            self.assertEqual([s["op"] for s in workflow["steps"]], ["assert_window", "click", "type", "repeat"])
            self.assertEqual(workflow["steps"][2]["text"], f"<redacted:{len(secret)} chars>")
            for st in workflow["steps"]:
                for forbidden in ("ts", "ok", "elapsed_ms", "pid", "error", "result", "attempt"):
                    self.assertNotIn(forbidden, st)

            # Pipe exported JSON straight into --validate-steps - --json
            r_val = _run_cli("--validate-steps", "-", "--json", stdin_text=r_exp.stdout)
            self.assertEqual(r_val.returncode, 0, msg=r_val.stderr)
            vrep = json.loads(r_val.stdout)
            self.assertTrue(vrep["valid"])
            self.assertEqual(vrep["step_count"], 4)
            self.assertEqual(vrep["expanded_steps"], 5)

    def test_export_steps_atomic_out_file_and_json_summary(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tf = os.path.join(td, "trace.jsonl")
            out_dir = os.path.join(td, "nested")
            out_p = os.path.join(out_dir, "workflow.json")
            Path(tf).write_text(
                json.dumps({
                    "schema_version": 1,
                    "ts": "2026-11-30T07:00:00.000Z",
                    "mode": "foreground",
                    "step_count": 2,
                    "ok": True,
                    "elapsed_ms": 12.0,
                    "steps": [
                        {"step": 0, "op": "click", "ok": True, "elapsed_ms": 5.0, "args": {"op": "click", "x": 10, "y": 20}},
                        {"step": 1, "op": "wait", "ok": True, "elapsed_ms": 7.0, "args": {"op": "wait", "ms": 50}},
                    ],
                }) + "\n",
                encoding="utf-8",
            )

            r = _run_cli("--export-steps", tf, "--out", out_p, "--json")
            self.assertEqual(r.returncode, 0, msg=r.stderr)
            summary = json.loads(r.stdout)
            self.assertTrue(summary["ok"])
            self.assertEqual(summary["out_path"], out_p)
            self.assertEqual(summary["step_count"], 2)

            # File exists cleanly with zero lingering temp files
            self.assertEqual(os.listdir(out_dir), ["workflow.json"])
            written = json.loads(Path(out_p).read_text(encoding="utf-8"))
            self.assertEqual(len(written["steps"]), 2)

            # Written file validates directly with --validate-steps
            r_val = _run_cli("--validate-steps", out_p, "--json")
            self.assertEqual(r_val.returncode, 0, msg=r_val.stderr)
            self.assertTrue(json.loads(r_val.stdout)["valid"])

    def test_export_steps_background_mode_and_flat_records(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bg_tf = os.path.join(td, "bg.jsonl")
            Path(bg_tf).write_text(
                json.dumps({
                    "ts": "2026-11-30T07:00:00Z",
                    "mode": "background",
                    "step_count": 1,
                    "ok": True,
                    "elapsed_ms": 4.0,
                    "steps": [{"step": 0, "op": "click", "ok": True, "elapsed_ms": 4.0, "args": {"op": "click", "x": 5, "y": 6}}],
                }) + "\n",
                encoding="utf-8",
            )
            r_bg = _run_cli("--export-steps", bg_tf)
            self.assertEqual(r_bg.returncode, 0, msg=r_bg.stderr)
            wf_bg = json.loads(r_bg.stdout)
            self.assertTrue(wf_bg.get("background"))
            self.assertEqual(wf_bg["steps"], [{"op": "click", "x": 5, "y": 6}])

            # Flat JSONL trace strips telemetry while preserving drag duration_ms
            flat_tf = os.path.join(td, "flat.jsonl")
            Path(flat_tf).write_text(
                "\n".join([
                    json.dumps({"ts": 123.4, "pid": 999, "ok": True, "elapsed_ms": 10.0, "attempt": 2, "result": {"pos": [1, 2]}, "op": "drag", "from_x": 1, "from_y": 2, "to_x": 20, "to_y": 30, "duration_ms": 120}),
                    json.dumps({"ts": 124.0, "pid": 999, "ok": True, "duration_ms": 5.0, "op": "wait", "ms": 25}),
                ]) + "\n",
                encoding="utf-8",
            )
            r_flat = _run_cli("--export-steps", flat_tf)
            self.assertEqual(r_flat.returncode, 0, msg=r_flat.stderr)
            wf_flat = json.loads(r_flat.stdout)
            self.assertEqual(wf_flat["steps"][0], {"op": "drag", "from_x": 1, "from_y": 2, "to_x": 20, "to_y": 30, "duration_ms": 120})
            self.assertEqual(wf_flat["steps"][1], {"op": "wait", "ms": 25})

    def test_export_steps_re_redacts_unredacted_secrets_and_skips_non_act_tools(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tf = os.path.join(td, "mixed.jsonl")
            raw_secret = "RAW_UNREDACTED_SECRET_42"
            Path(tf).write_text(
                "\n".join([
                    json.dumps({"ts": 1.0, "tool": "desktop_status", "ok": True, "elapsed_ms": 0.5, "args": {}}),
                    json.dumps({
                        "ts": 2.0,
                        "tool": "desktop_act",
                        "mode": "foreground",
                        "step_count": 2,
                        "ok": True,
                        "elapsed_ms": 9.0,
                        "steps": [
                            {"step": 0, "op": "type", "ok": True, "elapsed_ms": 5.0, "args": {"op": "type", "text": raw_secret}},
                            {"step": 1, "op": "click_and_type", "ok": True, "elapsed_ms": 4.0, "args": {"op": "click_and_type", "target": "Token", "value": "tok_secret"}},
                        ],
                    }),
                ]) + "\n",
                encoding="utf-8",
            )
            r = _run_cli("--export-steps", tf)
            self.assertEqual(r.returncode, 0, msg=r.stderr)
            self.assertNotIn(raw_secret, r.stdout)
            self.assertNotIn("tok_secret", r.stdout)
            wf = json.loads(r.stdout)
            self.assertEqual(len(wf["steps"]), 2)
            self.assertEqual(wf["steps"][0]["text"], f"<redacted:{len(raw_secret)} chars>")
            self.assertEqual(wf["steps"][1]["value"], "<redacted:10 chars>")

    def test_export_steps_rejects_invalid_exported_plan_before_writing_out(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tf = os.path.join(td, "bad_step.jsonl")
            out_p = os.path.join(td, "should_not_exist.json")
            Path(tf).write_text(
                json.dumps({
                    "ts": "2026-11-30T07:00:00Z",
                    "mode": "foreground",
                    "step_count": 1,
                    "ok": False,
                    "elapsed_ms": 1.0,
                    "steps": [{"step": 0, "op": "click", "ok": False, "elapsed_ms": 1.0, "args": {"op": "click", "text": "OK", "retry": 99}}],
                }) + "\n",
                encoding="utf-8",
            )
            r = _run_cli("--export-steps", tf, "--out", out_p)
            self.assertEqual(r.returncode, 1)
            self.assertFalse(os.path.exists(out_p))
            self.assertIn("failed validation", r.stderr.lower())

    def test_export_steps_error_handling_missing_malformed_empty_oversized_and_out_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # Missing file
            r_miss = _run_cli("--export-steps", os.path.join(td, "missing.jsonl"))
            self.assertEqual(r_miss.returncode, 1)

            # Directory instead of file
            r_dir = _run_cli("--export-steps", td)
            self.assertEqual(r_dir.returncode, 1)

            # Malformed JSONL
            bad_p = os.path.join(td, "bad.jsonl")
            Path(bad_p).write_text("{broken json\n", encoding="utf-8")
            r_bad = _run_cli("--export-steps", bad_p)
            self.assertEqual(r_bad.returncode, 1)

            # Empty trace
            empty_p = os.path.join(td, "empty.jsonl")
            Path(empty_p).write_text("\n", encoding="utf-8")
            r_empty = _run_cli("--export-steps", empty_p)
            self.assertEqual(r_empty.returncode, 1)

            # Size cap enforcement
            small_p = os.path.join(td, "small.jsonl")
            Path(small_p).write_text('{"op": "wait", "ms": 10}\n', encoding="utf-8")
            res_big, rc_big = mcp.export_steps_from_trace(small_p, max_bytes=5)
            self.assertEqual(rc_big, 1)
            self.assertFalse(res_big["ok"])

            # Directory as --out target fails cleanly
            r_out_dir = _run_cli("--export-steps", small_p, "--out", td)
            self.assertEqual(r_out_dir.returncode, 1)

            # --out without --export-steps fails argparse cleanly
            r_orphan_out = _run_cli("--out", os.path.join(td, "x.json"))
            self.assertNotEqual(r_orphan_out.returncode, 0)
            self.assertIn("--out requires --export-steps", r_orphan_out.stderr)


if __name__ == "__main__":
    unittest.main()
