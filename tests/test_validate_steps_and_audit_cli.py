"""Headless cross-platform unit and CLI tests for --validate-steps and --audit-summary."""

from __future__ import annotations

import io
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


def _run_cli(
    *args: str,
    stdin_text: str | None = None,
    allow: str = "",
    deny: str = "",
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    if allow:
        env[policy.ALLOW_APPS_ENV] = allow
    else:
        env.pop(policy.ALLOW_APPS_ENV, None)
    if deny:
        env[policy.DENY_APPS_ENV] = deny
    else:
        env.pop(policy.DENY_APPS_ENV, None)
    return subprocess.run(
        [sys.executable, str(SCRIPTS / "computer_use_mcp.py"), *args],
        input=stdin_text,
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
    )


class TestValidateStepsCLI(unittest.TestCase):
    def test_validate_steps_file_and_stdin_valid_runbooks(self) -> None:
        runbook = [
            {"op": "launch", "command": "firefox --new-window"},
            {"op": "focus", "app": "Firefox"},
            {"op": "wait_any", "texts": ["Accept", "Continue"], "click": True, "optional": True},
            {"op": "assert_text", "text": "Dashboard", "retry": {"attempts": 3, "delay_ms": 50}},
            {"op": "assert_gone", "text": r"Error\s+\d{3}", "regex": True},
            {
                "op": "repeat",
                "count": 2,
                "steps": [{"op": "click", "text": "Next", "optional": True}],
            },
        ]
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "steps.json")
            Path(p).write_text(json.dumps(runbook), encoding="utf-8")

            r_json = _run_cli("--validate-steps", p, "--json", allow="firefox")
            self.assertEqual(r_json.returncode, 0, msg=r_json.stderr)
            rep = json.loads(r_json.stdout)
            self.assertTrue(rep["valid"])
            self.assertEqual(rep["step_count"], 6)
            self.assertEqual(rep["expanded_steps"], 7)
            self.assertTrue(rep["policy_active"])
            self.assertEqual(rep["policy_mode"], "allow")
            self.assertEqual(rep["ops_summary"], {
                "assert_gone": 1,
                "assert_text": 1,
                "focus": 1,
                "launch": 1,
                "repeat": 1,
                "wait_any": 1,
            })
            self.assertEqual(rep["errors"], [])

            # Human-readable text output
            r_txt = _run_cli("--validate-steps", p, allow="firefox")
            self.assertEqual(r_txt.returncode, 0, msg=r_txt.stderr)
            self.assertIn("Validate steps [VALID]", r_txt.stdout)

        # Object payload with background=true piped via stdin '-'
        bg_payload = json.dumps({
            "background": True,
            "steps": [
                {"op": "click", "x": 100, "y": 120},
                {"op": "assert_gone", "text": "Spinner", "exact": True},
            ],
        })
        r_stdin = _run_cli("--validate-steps", "-", "--json", stdin_text=bg_payload)
        self.assertEqual(r_stdin.returncode, 0, msg=r_stdin.stderr)
        rep_bg = json.loads(r_stdin.stdout)
        self.assertTrue(rep_bg["valid"])
        self.assertTrue(rep_bg["background"])
        self.assertEqual(rep_bg["source"], "<stdin>")
        self.assertEqual(rep_bg["step_count"], 2)

    def test_validate_steps_reports_all_schema_and_policy_errors_with_exit_2(self) -> None:
        bad_runbook = {
            "steps": [
                {"op": "launch", "command": "1password"},
                {"op": "focus", "app": "1Password"},
                {"op": "window", "window_action": "close", "app": "1Password"},
                {"op": "assert_gone", "text": "[unclosed", "regex": True},
                {"op": "click", "text": "OK", "retry": 9},
                {"op": "repeat", "count": 2, "steps": [{"op": "launch", "command": 'bash -c "1password"'}]},
            ]
        }
        r = _run_cli("--validate-steps", "-", "--json", stdin_text=json.dumps(bad_runbook), deny="1password")
        self.assertEqual(r.returncode, 2)
        rep = json.loads(r.stdout)
        self.assertFalse(rep["valid"])
        self.assertTrue(rep["policy_active"])
        self.assertEqual(rep["step_count"], 6)
        self.assertEqual(len(rep["errors"]), 6)

        by_idx = {e["step_index"]: e for e in rep["errors"]}
        self.assertEqual(by_idx[0]["kind"], "policy")
        self.assertEqual(by_idx[0]["policy_rule"], "1password")
        self.assertEqual(by_idx[1]["kind"], "policy")
        self.assertEqual(by_idx[2]["kind"], "policy")
        self.assertEqual(by_idx[3]["kind"], "schema")
        self.assertIn("regex", by_idx[3]["message"].lower())
        self.assertEqual(by_idx[4]["kind"], "schema")
        self.assertIn("retry", by_idx[4]["message"].lower())
        self.assertEqual(by_idx[5]["kind"], "policy")

        # Empty steps list and unsupported background op also return exit 2
        r_empty = _run_cli("--validate-steps", "-", "--json", stdin_text="[]")
        self.assertEqual(r_empty.returncode, 2)
        self.assertEqual(json.loads(r_empty.stdout)["errors"][0]["kind"], "schema")

        r_bg_bad = _run_cli(
            "--validate-steps", "-", "--json",
            stdin_text=json.dumps({"background": True, "steps": [{"op": "focus", "app": "App"}]}),
        )
        self.assertEqual(r_bg_bad.returncode, 2)

    def test_validate_steps_io_malformed_json_and_size_limit_exit_1(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            miss = os.path.join(td, "missing.json")
            r_miss = _run_cli("--validate-steps", miss, "--json")
            self.assertEqual(r_miss.returncode, 1)
            self.assertEqual(json.loads(r_miss.stdout)["errors"][0]["kind"], "input")

            r_dir = _run_cli("--validate-steps", td, "--json")
            self.assertEqual(r_dir.returncode, 1)

            bad_json = os.path.join(td, "bad.json")
            Path(bad_json).write_text("{not json", encoding="utf-8")
            r_bad = _run_cli("--validate-steps", bad_json, "--json")
            self.assertEqual(r_bad.returncode, 1)
            self.assertEqual(json.loads(r_bad.stdout)["errors"][0]["kind"], "json")

            # Enforce size limit on both file and stdin via direct unit call (fast, no 4 MiB disk write needed)
            small_file = os.path.join(td, "big.json")
            Path(small_file).write_text('[{"op": "wait", "ms": 10}]', encoding="utf-8")
            rep_f, rc_f = mcp.validate_steps_source(small_file, max_bytes=10)
            self.assertEqual(rc_f, 1)
            self.assertFalse(rep_f["valid"])
            self.assertEqual(rep_f["errors"][0]["kind"], "input")
            self.assertIn("maximum allowed size", rep_f["errors"][0]["message"])

            rep_s, rc_s = mcp.validate_steps_source(
                "-", max_bytes=10, stdin_stream=io.StringIO('[{"op": "wait", "ms": 10}]'),
            )
            self.assertEqual(rc_s, 1)
            self.assertEqual(rep_s["errors"][0]["kind"], "input")


class TestAuditSummaryCLI(unittest.TestCase):
    def test_audit_summary_reads_rotated_logs_denials_apps_windows_and_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            audit_p = os.path.join(td, "audit.jsonl")
            rot1_p = f"{audit_p}.1"
            rot2_p = f"{audit_p}.2"

            # Oldest rotated slice (.2)
            Path(rot2_p).write_text(
                json.dumps({
                    "ts": 1732940000.0,
                    "tool": "desktop_windows",
                    "args": {"action": "launch", "command": "/usr/bin/firefox --new-window", "app": "Firefox"},
                    "ok": True,
                    "elapsed_ms": 12.5,
                }) + "\n",
                encoding="utf-8",
            )
            # Middle rotated slice (.1) with a policy denial and a redacted audit secret
            Path(rot1_p).write_text(
                "\n".join([
                    json.dumps({
                        "ts": 1732940050.5,
                        "tool": "desktop_windows",
                        "args": {"action": "focus", "app": "1Password", "title": "Personal Vault"},
                        "ok": False,
                        "elapsed_ms": 1.2,
                        "error": "App policy denied focus: target '1password' matched deny rule '1password'",
                        "policy_denied": True,
                        "policy_mode": "deny",
                        "policy_rule": "1password",
                    }),
                    json.dumps({
                        "ts": 1732940080.0,
                        "tool": "desktop_act",
                        "args": {
                            "steps": [
                                {"op": "click", "text": "Submit"},
                                {"op": "type", "text": "<48 chars>"},
                                {"op": "click_and_type", "target": "Password", "value": "<redacted:16 chars>"},
                            ]
                        },
                        "ok": True,
                        "elapsed_ms": 25.0,
                    }),
                ]) + "\n",
                encoding="utf-8",
            )
            # Active log file with an error and window touch
            Path(audit_p).write_text(
                json.dumps({
                    "ts": "2026-11-30T06:10:00Z",
                    "tool": "desktop_act",
                    "args": {"steps": [{"op": "focus", "app": "TextEdit", "title": "Notes.md"}]},
                    "ok": False,
                    "elapsed_ms": 8.0,
                    "error": "Window not found",
                }) + "\n",
                encoding="utf-8",
            )

            r = _run_cli("--audit-summary", audit_p, "--json")
            self.assertEqual(r.returncode, 0, msg=r.stderr)
            rep = json.loads(r.stdout)
            self.assertTrue(rep["ok"])
            self.assertEqual(rep["rotated_files_included"], 2)
            self.assertEqual(rep["files_read"], [rot2_p, rot1_p, audit_p])
            self.assertEqual(rep["total_events"], 4)
            self.assertEqual(rep["ok_count"], 2)
            self.assertEqual(rep["error_count"], 2)
            self.assertEqual(rep["policy_denials"], 1)
            self.assertEqual(rep["policy_denials_by_rule"], {"1password": 1})
            self.assertEqual(rep["by_tool"], {"desktop_act": 2, "desktop_windows": 2})
            self.assertEqual(rep["by_op"]["click"], 1)
            self.assertEqual(rep["by_op"]["type"], 1)
            self.assertEqual(rep["by_op"]["focus"], 1)
            self.assertEqual(rep["by_op"]["desktop_windows:launch"], 1)
            self.assertEqual(rep["by_op"]["desktop_windows:focus"], 1)
            self.assertIn("Firefox", rep["apps_touched"])
            self.assertIn("firefox", rep["apps_touched"])
            self.assertIn("1Password", rep["apps_touched"])
            self.assertIn("TextEdit", rep["apps_touched"])
            self.assertIn("Personal Vault", rep["windows_touched"])
            self.assertIn("Notes.md", rep["windows_touched"])
            self.assertEqual(rep["first_ts"], 1732940000.0)
            self.assertEqual(rep["last_ts"], "2026-11-30T06:10:00Z")
            self.assertTrue(rep["redaction"]["ok"])
            self.assertEqual(rep["redaction"]["checked_fields"], 2)
            self.assertEqual(rep["redaction"]["redacted_fields"], 2)
            self.assertEqual(rep["redaction"]["unredacted_count"], 0)

            # Text output
            r_txt = _run_cli("--audit-summary", audit_p)
            self.assertEqual(r_txt.returncode, 0, msg=r_txt.stderr)
            self.assertIn("Audit summary [OK]", r_txt.stdout)
            self.assertIn("(+2 rotated)", r_txt.stdout)
            self.assertIn("policy_denials=1", r_txt.stdout)

    def test_audit_summary_catches_unredacted_secrets_malformed_and_missing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            leak_p = os.path.join(td, "leak.jsonl")
            secret_a = "SUPER_SECRET_PASSWORD_123"
            secret_b = "CLIPBOARD_API_TOKEN_XYZ"
            secret_c = "X" * 55
            Path(leak_p).write_text(
                "\n".join([
                    json.dumps({
                        "ts": 1732940100.0,
                        "tool": "desktop_act",
                        "args": {
                            "steps": [
                                {"op": "type", "text": secret_a},
                                {"op": "click_and_type", "target": "Pwd", "value": "hunter2"},
                                {"op": "click", "text": secret_c},
                            ]
                        },
                        "ok": True,
                        "elapsed_ms": 5.0,
                    }),
                    json.dumps({
                        "ts": 1732940105.0,
                        "tool": "desktop_clipboard",
                        "args": {"action": "set", "text": secret_b},
                        "ok": True,
                        "elapsed_ms": 1.0,
                    }),
                    "{corrupt json line",
                ]) + "\n",
                encoding="utf-8",
            )

            r = _run_cli("--audit-summary", leak_p, "--json")
            self.assertEqual(r.returncode, 1)
            # Secrets MUST NEVER be echoed in CLI output
            for secret in (secret_a, secret_b, secret_c, "hunter2"):
                self.assertNotIn(secret, r.stdout)
                self.assertNotIn(secret, r.stderr)
            rep = json.loads(r.stdout)
            self.assertFalse(rep["ok"])
            self.assertFalse(rep["redaction"]["ok"])
            self.assertEqual(rep["redaction"]["unredacted_count"], 4)
            self.assertEqual(rep["malformed_count"], 1)

            # Missing path and directory path -> exit 1
            r_miss = _run_cli("--audit-summary", os.path.join(td, "nope.jsonl"))
            self.assertEqual(r_miss.returncode, 1)

            r_dir = _run_cli("--audit-summary", td, "--json")
            self.assertEqual(r_dir.returncode, 1)
            self.assertFalse(json.loads(r_dir.stdout)["ok"])


if __name__ == "__main__":
    unittest.main()
