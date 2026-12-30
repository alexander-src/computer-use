"""Headless cross-platform unit and CLI tests for the set_clipboard step op."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from typing import Any

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
SCRIPTS_DIR = os.path.join(os.path.dirname(TESTS_DIR), "scripts")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import computer_use_mcp as mcp  # noqa: E402
import trace_stats  # noqa: E402


class _RecordingClipboard:
    """Mock clipboard backend recording set_text writes."""

    backend = "mock-clipboard"

    def __init__(self) -> None:
        self.writes: list[str] = []

    def set_text(self, text: str) -> None:
        self.writes.append(text)


class TestSetClipboard(unittest.TestCase):
    def _engine_with_clipboard(self) -> tuple[mcp.DesktopEngine, _RecordingClipboard, list[int]]:
        eng = mcp.DesktopEngine.__new__(mcp.DesktopEngine)
        clip = _RecordingClipboard()
        eng.clipboard = clip
        cancelled: list[int] = []
        eng._cancel_clip_restore = lambda: cancelled.append(1)  # type: ignore[method-assign]
        return eng, clip, cancelled

    def test_normalize_spec_validates_set_clear_and_rejects_bad_inputs(self) -> None:
        spec_set = mcp.normalize_set_clipboard_spec({"op": "set_clipboard", "text": "hello world"})
        self.assertEqual(spec_set, {"action": "set", "text": "hello world"})

        spec_clear = mcp.normalize_set_clipboard_spec({"op": "set_clipboard", "action": "clear"})
        self.assertEqual(spec_clear, {"action": "clear", "text": ""})

        spec_clear_flag = mcp.normalize_set_clipboard_spec({"op": "set_clipboard", "clear": True})
        self.assertEqual(spec_clear_flag, {"action": "clear", "text": ""})

        for bad in (
            {"op": "set_clipboard"},
            {"op": "set_clipboard", "action": "get"},
            {"op": "set_clipboard", "action": "set", "clear": True, "text": "x"},
            {"op": "set_clipboard", "clear": "yes"},
            {"op": "set_clipboard", "text": 123},
            {"op": "set_clipboard", "text": "bad\x00nul"},
        ):
            with self.assertRaises(ValueError):
                mcp.normalize_set_clipboard_spec(bad)

    def test_run_set_clipboard_writes_clears_and_never_leaks_text(self) -> None:
        eng, clip, cancelled = self._engine_with_clipboard()
        res_set = eng._run_set_clipboard({"op": "set_clipboard", "text": "secret_payload_42"})
        self.assertEqual(res_set, {"action": "set", "length": 17, "backend": "mock-clipboard"})
        self.assertNotIn("secret_payload_42", json.dumps(res_set))
        self.assertEqual(clip.writes, ["secret_payload_42"])
        self.assertEqual(len(cancelled), 1)

        res_clear = eng._run_set_clipboard({"op": "set_clipboard", "clear": True})
        self.assertEqual(res_clear, {"action": "clear", "length": 0, "backend": "mock-clipboard"})
        self.assertEqual(clip.writes, ["secret_payload_42", ""])
        self.assertEqual(len(cancelled), 2)

    def test_dry_run_redaction_trace_timeline_export_and_schema_cover_set_clipboard(self) -> None:
        steps: list[dict[str, Any]] = [
            {"op": "set_clipboard", "text": "top_secret_clip_value"},
            {"op": "set_clipboard", "action": "clear"},
        ]
        plan = mcp.validate_act_steps(steps, background=True)
        self.assertEqual(plan["plan"][0]["op"], "set_clipboard")
        self.assertEqual(plan["plan"][0]["action"], "set")
        self.assertEqual(plan["plan"][0]["chars"], len("top_secret_clip_value"))
        self.assertEqual(plan["plan"][1]["action"], "clear")
        self.assertEqual(plan["plan"][1]["chars"], 0)
        self.assertNotIn("top_secret_clip_value", json.dumps(plan))

        audit_clean = mcp.DesktopEngine._sanitize_audit_args(steps[0])
        self.assertEqual(audit_clean["text"], f"<{len('top_secret_clip_value')} chars>")

        sanitized_set = mcp._sanitize_trace_step(steps[0])
        self.assertEqual(sanitized_set["text"], f"<redacted:{len('top_secret_clip_value')} chars>")
        sanitized_clear = mcp._sanitize_trace_step(steps[1])

        schema = mcp.export_mcp_schema()
        act_tool = next(t for t in schema["tools"] if t["name"] == "desktop_act")
        self.assertIn("set_clipboard", act_tool["description"])
        self.assertIn("set_clipboard", act_tool["inputSchema"]["properties"]["steps"]["description"])

        vrep, vrc = mcp.validate_steps_source("-", stdin_stream=io.StringIO(json.dumps({"steps": steps, "background": True})))
        self.assertEqual(vrc, 0)
        self.assertTrue(vrep["valid"])

        with tempfile.TemporaryDirectory() as tmpdir:
            trace_file = os.path.join(tmpdir, "trace.jsonl")
            trace_row = {
                "schema_version": 1,
                "ts": "2026-12-30T10:00:00Z",
                "tool": "desktop_act",
                "background": True,
                "ok": True,
                "elapsed_ms": 3.2,
                "steps": [
                    {
                        "step": 0,
                        "op": "set_clipboard",
                        "ok": True,
                        "elapsed_ms": 2.1,
                        "args": sanitized_set,
                        "result": {"action": "set", "length": 21, "backend": "mock-clipboard"},
                    },
                    {
                        "step": 1,
                        "op": "set_clipboard",
                        "ok": True,
                        "elapsed_ms": 1.1,
                        "args": sanitized_clear,
                        "result": {"action": "clear", "length": 0, "backend": "mock-clipboard"},
                    },
                ],
            }
            with open(trace_file, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(trace_row) + "\n")

            stats = trace_stats.analyze_trace_file(trace_file)
            self.assertTrue(stats["redaction"]["ok"])
            self.assertEqual(stats["redaction"]["checked_fields"], 1)

            tl = trace_stats.build_trace_timeline(trace_file)
            self.assertEqual(tl["steps"][0]["target"], "clipboard:set")
            self.assertEqual(tl["steps"][1]["target"], "clipboard:clear")

            exp = trace_stats.extract_steps_from_trace(trace_file)
            self.assertEqual([s["op"] for s in exp["steps"]], ["set_clipboard", "set_clipboard"])
            self.assertNotIn("top_secret_clip_value", json.dumps(exp))


if __name__ == "__main__":
    unittest.main()
