"""Headless cross-platform unit and CLI tests for the wait_clipboard step op."""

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


class _SequencedClipboard:
    """Mock clipboard backend returning a scripted sequence of clipboard strings."""

    def __init__(self, values: list[str | None]) -> None:
        self._values = list(values)
        self.calls = 0

    def get_text(self) -> str | None:
        idx = min(self.calls, len(self._values) - 1)
        self.calls += 1
        return self._values[idx]


class TestWaitClipboard(unittest.TestCase):
    def _engine_with_clipboard(self, values: list[str | None]) -> mcp.DesktopEngine:
        eng = mcp.DesktopEngine.__new__(mcp.DesktopEngine)
        eng.clipboard = _SequencedClipboard(values)
        return eng

    def test_normalize_spec_validates_defaults_and_rejects_bad_inputs(self) -> None:
        spec = mcp.normalize_wait_clipboard_spec({"op": "wait_clipboard", "text": "tok_123"})
        self.assertEqual(spec["text"], "tok_123")
        self.assertFalse(spec["absent"])
        self.assertFalse(spec["case_sensitive"])
        self.assertEqual(spec["match"], "substring")
        self.assertEqual(spec["timeout_ms"], 2500)
        self.assertEqual(spec["poll_ms"], 25.0)

        spec_rx = mcp.normalize_wait_clipboard_spec({
            "op": "wait_clipboard",
            "text": r"code=\d+",
            "regex": True,
            "absent": True,
            "timeout_ms": 150,
            "poll_ms": 10,
        })
        self.assertTrue(spec_rx["absent"])
        self.assertEqual(spec_rx["match"], "regex")
        self.assertEqual(spec_rx["timeout_ms"], 150)
        self.assertEqual(spec_rx["poll_ms"], 10.0)

        for bad in (
            {"op": "wait_clipboard"},
            {"op": "wait_clipboard", "text": "  "},
            {"op": "wait_clipboard", "text": "ok", "timeout_ms": -1},
            {"op": "wait_clipboard", "text": "ok", "poll_ms": float("nan")},
            {"op": "wait_clipboard", "text": "ok", "absent": "yes"},
            {"op": "wait_clipboard", "text": "[", "regex": True},
        ):
            with self.assertRaises(ValueError):
                mcp.normalize_wait_clipboard_spec(bad)

    def test_wait_clipboard_returns_immediately_and_polls_until_matched_or_absent(self) -> None:
        eng_now = self._engine_with_clipboard(["Bearer secret_abc"])
        res_now = eng_now._run_wait_clipboard({
            "op": "wait_clipboard",
            "text": "secret_abc",
            "timeout_ms": 500,
            "poll_ms": 20,
        })
        self.assertTrue(res_now["matched"])
        self.assertEqual(res_now["polls"], 1)
        self.assertEqual(res_now["length"], len("Bearer secret_abc"))
        self.assertNotIn("secret_abc", json.dumps(res_now))

        eng_wait = self._engine_with_clipboard(["old", "", "code=4821"])
        res_wait = eng_wait._run_wait_clipboard({
            "op": "wait_clipboard",
            "text": r"code=\d{4}",
            "match": "regex",
            "timeout_ms": 500,
            "poll_ms": 1,
        })
        self.assertTrue(res_wait["matched"])
        self.assertEqual(res_wait["polls"], 3)

        eng_absent = self._engine_with_clipboard(["SECRET", None])
        res_abs = eng_absent._run_wait_clipboard({
            "op": "wait_clipboard",
            "text": "SECRET",
            "absent": True,
            "timeout_ms": 500,
            "poll_ms": 1,
        })
        self.assertTrue(res_abs["absent"])
        self.assertEqual(res_abs["polls"], 2)

    def test_wait_clipboard_timeout_never_leaks_secret_and_supports_optional(self) -> None:
        eng = self._engine_with_clipboard(["ACTUAL_CLIPBOARD_SECRET", "ACTUAL_CLIPBOARD_SECRET"])
        with self.assertRaises(mcp.TargetNotFoundError) as ctx:
            eng._run_wait_clipboard({
                "op": "wait_clipboard",
                "text": "EXPECTED_SECRET_TOKEN",
                "exact": True,
                "timeout_ms": 10,
                "poll_ms": 1,
            })
        msg = str(ctx.exception)
        self.assertIn("timed out", msg)
        self.assertNotIn("ACTUAL_CLIPBOARD_SECRET", msg)
        self.assertNotIn("EXPECTED_SECRET_TOKEN", msg)
        self.assertTrue(mcp._is_optional_skippable_error(ctx.exception))

    def test_dry_run_redaction_trace_timeline_export_and_schema_cover_wait_clipboard(self) -> None:
        steps: list[dict[str, Any]] = [
            {
                "op": "wait_clipboard",
                "text": "super_secret_token",
                "match": "regex",
                "timeout_ms": 400,
                "poll_ms": 10,
            }
        ]
        plan = mcp.validate_act_steps(steps, background=False)
        self.assertEqual(plan["plan"][0]["op"], "wait_clipboard")
        self.assertEqual(plan["plan"][0]["timeout_ms"], 400)
        self.assertEqual(plan["plan"][0]["chars"], len("super_secret_token"))
        self.assertNotIn("super_secret_token", json.dumps(plan))

        audit_clean = mcp.DesktopEngine._sanitize_audit_args(steps[0])
        self.assertEqual(audit_clean["text"], f"<{len('super_secret_token')} chars>")

        sanitized = mcp._sanitize_trace_step(steps[0])
        self.assertEqual(sanitized["text"], f"<redacted:{len('super_secret_token')} chars>")

        schema = mcp.export_mcp_schema()
        act_tool = next(t for t in schema["tools"] if t["name"] == "desktop_act")
        self.assertIn("wait_clipboard", act_tool["description"])
        self.assertIn("wait_clipboard", act_tool["inputSchema"]["properties"]["steps"]["description"])

        vrep, vrc = mcp.validate_steps_source("-", stdin_stream=io.StringIO(json.dumps({"steps": steps, "background": True})))
        self.assertEqual(vrc, 0)
        self.assertTrue(vrep["valid"])

        with tempfile.TemporaryDirectory() as tmpdir:
            trace_file = os.path.join(tmpdir, "trace.jsonl")
            trace_row = {
                "schema_version": 1,
                "ts": "2026-12-25T10:00:00Z",
                "tool": "desktop_act",
                "background": True,
                "ok": True,
                "elapsed_ms": 12.5,
                "steps": [
                    {
                        "step": 0,
                        "op": "wait_clipboard",
                        "ok": True,
                        "elapsed_ms": 12.5,
                        "args": sanitized,
                        "result": {"matched": True, "length": 18, "polls": 2},
                    }
                ],
            }
            with open(trace_file, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(trace_row) + "\n")

            tl = trace_stats.build_trace_timeline(trace_file)
            self.assertEqual(tl["steps"][0]["op"], "wait_clipboard")
            self.assertIn("clipboard(regex)", tl["steps"][0]["target"])

            exp = trace_stats.extract_steps_from_trace(trace_file)
            self.assertEqual([s["op"] for s in exp["steps"]], ["wait_clipboard"])
            self.assertNotIn("super_secret_token", json.dumps(exp))


if __name__ == "__main__":
    unittest.main()
