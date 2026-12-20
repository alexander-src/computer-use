"""Headless cross-platform unit and CLI tests for wait_window and expanded --print-config."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from typing import Any

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
SCRIPTS_DIR = os.path.join(os.path.dirname(TESTS_DIR), "scripts")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import computer_use_mcp as mcp  # noqa: E402
import trace_stats  # noqa: E402


class _SequencedWindowManager:
    """Mock WindowManager cycling through preconfigured window lists on each state() call."""

    def __init__(self, states: list[list[dict[str, Any]]]) -> None:
        self._states = list(states)
        self.calls = 0

    def state(self) -> dict[str, Any]:
        idx = min(self.calls, len(self._states) - 1)
        self.calls += 1
        wins = [dict(w) for w in self._states[idx]]
        active = next((w for w in wins if w.get("active")), None)
        return {"windows": wins, "active": active, "backend": "mock"}


class _StubBackground:
    active = True


class _StubOverlay:
    def move_to(self, *_args: Any, **_kwargs: Any) -> None:
        pass

    def pulse(self, *_args: Any, **_kwargs: Any) -> None:
        pass


def _make_stub_engine(states: list[list[dict[str, Any]]]) -> mcp.DesktopEngine:
    eng = object.__new__(mcp.DesktopEngine)
    eng.windows = _SequencedWindowManager(states)
    eng.background = _StubBackground()
    eng.overlay = _StubOverlay()
    eng._policy = mcp.AppPolicy()
    eng._is_macos = False
    eng._is_windows = False
    eng._last_wait_frame = None
    eng._last_match_meta = None
    eng._audit_logger = None
    eng._trace_logger = None
    eng._telemetry = {}
    eng._telemetry_lock = None
    return eng


class TestWaitWindow(unittest.TestCase):
    def test_immediate_match_zero_extra_polls_and_prefers_active(self) -> None:
        wins = [
            {"id": "w1", "app": "Code", "title": "other.py", "active": False, "minimized": False},
            {"id": "w2", "app": "Code", "title": "main.py", "active": True, "minimized": False},
        ]
        eng = _make_stub_engine([wins])
        res = eng._run_wait_window({"op": "wait_window", "app": "code", "timeout_ms": 500, "poll_ms": 50})
        self.assertTrue(res["matched"])
        self.assertEqual(res["count"], 2)
        self.assertEqual(res["polls"], 1)
        self.assertEqual(res["window"]["id"], "w2")
        self.assertEqual(eng.windows.calls, 1)

    def test_polls_until_window_appears_and_supports_regex_exact_and_case(self) -> None:
        eng = _make_stub_engine([
            [{"id": "w0", "app": "Terminal", "title": "bash"}],
            [{"id": "w0", "app": "Terminal", "title": "bash"}],
            [
                {"id": "w0", "app": "Terminal", "title": "bash"},
                {"id": "w9", "app": "KCalc", "title": "KCalc - Scientific", "active": True},
            ],
        ])
        res = eng._run_wait_window({
            "op": "wait_window",
            "app": r"^KCalc$",
            "title": r"Scientific$",
            "match": "regex",
            "case_sensitive": True,
            "timeout_ms": 1000,
            "poll_ms": 1,
        })
        self.assertTrue(res["matched"])
        self.assertEqual(res["polls"], 3)
        self.assertEqual(res["match"], "regex")
        self.assertEqual(res["window"]["id"], "w9")

    def test_polls_until_window_disappears_with_absent_true(self) -> None:
        eng = _make_stub_engine([
            [{"id": "dlg", "app": "Dialog", "title": "Saving..."}],
            [{"id": "dlg", "app": "Dialog", "title": "Saving..."}],
            [],
        ])
        res = eng._run_wait_window({
            "op": "wait_window",
            "app": "Dialog",
            "title": "Saving...",
            "match": "exact",
            "absent": True,
            "timeout_ms": 1000,
            "poll_ms": 1,
        })
        self.assertTrue(res["absent"])
        self.assertEqual(res["count"], 0)
        self.assertEqual(res["polls"], 3)

    def test_timeout_raises_target_not_found_and_integrates_with_optional_and_retry(self) -> None:
        eng = _make_stub_engine([[{"id": "w1", "app": "Browser", "title": "Docs"}]])
        with self.assertRaisesRegex(mcp.TargetNotFoundError, "wait_window timed out"):
            eng._run_wait_window({
                "op": "wait_window",
                "app": "NeverAppears",
                "timeout_ms": 15,
                "poll_ms": 5,
            })

        # absent=True timeout reports remaining window details
        with self.assertRaisesRegex(mcp.TargetNotFoundError, "still present"):
            eng._run_wait_window({
                "op": "wait_window",
                "app": "Browser",
                "absent": True,
                "timeout_ms": 15,
                "poll_ms": 5,
            })

        # optional: true skips timeout cleanly across foreground and background
        for bg in (False, True):
            ok, out, _imgs, _aw, exc, meta = eng._exec_step_resilient(
                "wait_window",
                {"op": "wait_window", "app": "NeverAppears", "timeout_ms": 10, "poll_ms": 5, "optional": True},
                None,
                bg=bg,
                smooth=False,
                independent_cursor=False,
            )
            self.assertTrue(ok)
            self.assertIsNone(exc)
            self.assertTrue(out["skipped_optional"])
            self.assertTrue(meta["skipped_optional"])

        # retry recovers when window appears on second attempt
        eng_retry = _make_stub_engine([
            [],
            [{"id": "w2", "app": "ReadyApp", "title": "Loaded"}],
        ])
        ok, out, _imgs, _aw, exc, meta = eng_retry._exec_step_resilient(
            "wait_window",
            {"op": "wait_window", "app": "ReadyApp", "timeout_ms": 0, "poll_ms": 0, "retry": {"attempts": 3, "delay_ms": 0}},
            None,
            bg=False,
            smooth=False,
            independent_cursor=False,
        )
        self.assertTrue(ok)
        self.assertIsNone(exc)
        self.assertTrue(out["matched"])
        self.assertEqual(out["attempts_used"], 2)
        self.assertTrue(meta["retried"])

    def test_validation_schema_validate_steps_export_and_timeline(self) -> None:
        bad_steps = [
            {"op": "wait_window"},
            {"op": "wait_window", "app": ""},
            {"op": "wait_window", "app": "Code", "timeout_ms": -1},
            {"op": "wait_window", "app": "Code", "timeout_ms": True},
            {"op": "wait_window", "app": "Code", "poll_ms": -5},
            {"op": "wait_window", "app": "Code", "poll_ms": float("nan")},
            {"op": "wait_window", "app": "[broken", "match": "regex"},
        ]
        for bad in bad_steps:
            with self.assertRaises(mcp.StepValidationError):
                mcp.validate_act_steps([bad], background=False)

        valid_step = {
            "op": "wait_window",
            "app": "Firefox",
            "title": "Settings",
            "absent": True,
            "match": "substring",
            "timeout_ms": 1500,
            "poll_ms": 20,
        }
        plan = mcp.validate_act_steps([valid_step], background=True)
        self.assertEqual(plan["plan"][0]["op"], "wait_window")
        self.assertEqual(plan["plan"][0]["timeout_ms"], 1500)
        self.assertEqual(plan["plan"][0]["poll_ms"], 20.0)
        self.assertTrue(plan["plan"][0]["absent"])

        # Schema documents wait_window
        schema = mcp.export_mcp_schema()
        act_tool = next(t for t in schema["tools"] if t["name"] == "desktop_act")
        self.assertIn("wait_window", act_tool["description"])
        self.assertIn("wait_window", act_tool["inputSchema"]["properties"]["steps"]["description"])

        # --validate-steps accepts wait_window
        vrep, vrc = mcp.validate_steps_source("-", stdin_stream=io.StringIO(json.dumps([valid_step])))
        self.assertEqual(vrc, 0)
        self.assertTrue(vrep["valid"])

        # Trace timeline and --export-steps handle wait_window cleanly
        with tempfile.TemporaryDirectory() as td:
            trace_path = os.path.join(td, "wait_win.jsonl")
            rec = {
                "schema_version": 1,
                "ts": "2026-12-20T12:00:00Z",
                "tool": "desktop_act",
                "background": False,
                "ok": True,
                "elapsed_ms": 42.5,
                "steps": [
                    {
                        "step": 0,
                        "op": "wait_window",
                        "ok": True,
                        "elapsed_ms": 42.5,
                        "args": valid_step,
                    }
                ],
            }
            with open(trace_path, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(rec) + "\n")

            tl = trace_stats.build_trace_timeline(trace_path)
            self.assertEqual(tl["steps"][0]["op"], "wait_window")
            self.assertEqual(tl["steps"][0]["target"], "absent:Firefox / Settings")

            exp = trace_stats.extract_steps_from_trace(trace_path)
            self.assertEqual([s["op"] for s in exp["steps"]], ["wait_window"])


class TestExpandedPrintConfig(unittest.TestCase):
    def test_new_clients_have_os_specific_paths_and_mcp_servers_shape(self) -> None:
        for client in ("claude-desktop", "windsurf", "cline"):
            self.assertIn(client, mcp.VALID_CONFIG_CLIENTS)

        cd_mac = mcp.build_client_config("claude-desktop", platform_name="darwin")
        self.assertIn("Library/Application Support/Claude/claude_desktop_config.json", cd_mac["config_path"])
        cd_win = mcp.build_client_config("claude-desktop", platform_name="win32")
        self.assertIn(r"%APPDATA%\Claude\claude_desktop_config.json", cd_win["config_path"])
        cd_lin = mcp.build_client_config("claude-desktop", platform_name="linux")
        self.assertEqual(cd_lin["config_path"], "~/.config/Claude/claude_desktop_config.json")

        ws = mcp.build_client_config("windsurf", platform_name="linux")
        self.assertEqual(ws["config_path"], "~/.codeium/windsurf/mcp_config.json")
        self.assertIn("computer-use", ws["config"]["mcpServers"])

        cline_win = mcp.build_client_config("cline", platform_name="win32")
        self.assertIn("cline_mcp_settings.json", cline_win["config_path"])

    def test_print_config_all_api_and_cli(self) -> None:
        all_payload = mcp.build_all_client_configs(
            python_exe="/usr/bin/python3",
            server_script="/opt/cu/computer_use_mcp.py",
            platform_name="linux",
        )
        self.assertEqual(all_payload["server"], "computer-use")
        self.assertEqual(all_payload["version"], mcp.SERVER_VERSION)
        self.assertEqual(
            [c["client"] for c in all_payload["clients"]],
            list(mcp.VALID_CONFIG_CLIENTS),
        )

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = mcp.run_print_config("all", as_json=False, platform_name="linux")
        self.assertEqual(rc, 0)
        text = buf.getvalue()
        for client in mcp.VALID_CONFIG_CLIENTS:
            self.assertIn(f"Client: {client} ", text)

        out = subprocess.check_output(
            [sys.executable, os.path.join(SCRIPTS_DIR, "computer_use_mcp.py"), "--print-config", "all", "--json"],
            text=True,
        )
        parsed = json.loads(out)
        self.assertEqual(len(parsed["clients"]), len(mcp.VALID_CONFIG_CLIENTS))
        self.assertEqual(parsed["version"], mcp.SERVER_VERSION)


if __name__ == "__main__":
    unittest.main()
