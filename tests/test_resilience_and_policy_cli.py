"""Headless cross-platform unit tests for desktop_act step resilience (optional, retry)
and the non-destructive --check-policy CLI evaluator.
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

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import computer_use_mcp as mcp  # noqa: E402
import policy  # noqa: E402
import trace_stats  # noqa: E402
from capture import Frame  # noqa: E402


def _solid_frame(w: int = 400, h: int = 300, value: int = 20) -> Frame:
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
    raise AssertionError(f"STEPS line missing from output:\n{txt}")


class _MockWindows:
    backend = "mock-windows"

    def __init__(self, windows: list[dict[str, Any]] | None = None) -> None:
        self._windows = list(windows or [
            {"id": "w-main", "app": "TextEdit", "title": "Notes", "x": 0, "y": 0, "w": 400, "h": 300, "active": True},
        ])
        self.find_calls = 0
        self.control_calls: list[tuple[str, dict[str, Any]]] = []

    def screen_size(self) -> tuple[int, int]:
        return (400, 300)

    def virtual_bounds(self) -> tuple[int, int, int, int]:
        return (0, 0, 400, 300)

    def cursor_pos(self) -> tuple[int, int]:
        return (10, 10)

    def state(self) -> dict[str, Any]:
        active = next((w for w in self._windows if w.get("active")), self._windows[0] if self._windows else None)
        return {
            "screen": {"x": 0, "y": 0, "w": 400, "h": 300},
            "cursor": {"x": 10, "y": 10},
            "active": active,
            "windows": list(self._windows),
        }

    def find_window(self, *, window_id=None, app=None, title=None):
        self.find_calls += 1
        for w in self._windows:
            if window_id is not None and str(w["id"]) == str(window_id):
                return dict(w)
            if app is not None and app.lower() in w["app"].lower():
                return dict(w)
            if title is not None and title.lower() in w["title"].lower():
                return dict(w)
        return None

    def control(self, action: str, *, window_id=None, app=None, title=None, **kwargs):
        self.control_calls.append((action, {"window_id": window_id, "app": app, "title": title, **kwargs}))
        w = self.find_window(window_id=window_id, app=app, title=title)
        if w is None:
            raise ValueError(f"Window not found (window_id={window_id!r}, app={app!r}, title={title!r})")
        return {"ok": True, "action": action, "window": w}

    def launch(self, command, **kwargs):
        return {"ok": True, "command": command}


class _MockCapture:
    backend = "mock-capture"

    def __init__(self) -> None:
        self.frame_idx = 0

    def capture(self, **kwargs) -> Frame:
        self.frame_idx += 1
        return _solid_frame(value=(15 + self.frame_idx * 3) % 240)

    def diff_frames(self, a: Frame, b: Frame, ignore_rects=None) -> dict[str, Any]:
        return {"changed_pct": 12.0, "changed_bbox": [0, 0, 400, 300], "changed_regions": []}

    def diff_from_last(self, f: Frame, ignore_rects=None):
        return None


class _MockInput:
    backend = "mock-input"
    layout = "us"

    def __init__(self) -> None:
        self.clicks: list[tuple[int | None, int | None, str, int]] = []
        self.typed: list[str] = []
        self.hotkeys: list[Any] = []

    def click(self, x=None, y=None, *, button="left", count=1, modifiers=None):
        self.clicks.append((x, y, button, count))
        return (x or 0, y or 0)

    def move(self, x, y, **kwargs):
        return (x, y)

    def hotkey(self, keys, count=1):
        self.hotkeys.append((keys, count))

    def type_text(self, text, **kwargs):
        self.typed.append(text)

    def scroll(self, **kwargs):
        pass

    def close(self):
        pass


class _MockA11y:
    available = False

    def snapshot(self, *args, **kwargs):
        return {"elements": [], "formatted": "(none)", "is_diff": False, "elapsed_ms": 0.0}

    def find_by_text(self, *args, **kwargs):
        return None

    def get_ref(self, ref_id: int):
        return None

    def perform_action(self, *args, **kwargs):
        raise ValueError("Unknown or stale ref")


class _MockOverlay:
    backend = "disabled"

    def ignore_rects(self):
        return []

    def active_dirty_rect(self):
        return None

    def show_move(self, *args, **kwargs):
        pass

    def show_click(self, *args, **kwargs):
        pass

    def glide_to(self, *args, **kwargs):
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
        self.hotkeys: list[Any] = []
        self._n = 0

    def status(self):
        return {"active": self.active, "backend": "mock-bg"}

    def capture(self, area=None, **kwargs):
        self._n += 1
        return _solid_frame(value=(30 + self._n * 5) % 240)

    def click(self, x, y, *, button="left", count=1):
        self.clicks.append((x, y, button, count))
        return (x, y)

    def move(self, x, y):
        return (x, y)

    def hotkey(self, keys, count=1):
        self.hotkeys.append((keys, count))

    def type_text(self, text: str):
        pass

    def stop(self):
        pass


def _build_engine(
    *,
    ocr_seq: list[list[dict[str, Any]]],
    windows: list[dict[str, Any]] | None = None,
    app_policy: policy.AppPolicy | None = None,
) -> tuple[mcp.DesktopEngine, _SequenceOCR, _MockInput, _MockWindows, _MockBackground]:
    ocr = _SequenceOCR(ocr_seq)
    inp = _MockInput()
    win = _MockWindows(windows=windows)
    bg = _MockBackground()
    eng = mcp.DesktopEngine(
        windows=win,
        capture=_MockCapture(),
        a11y=_MockA11y(),
        input_driver=inp,
        clipboard=_MockClipboard(),
        overlay=_MockOverlay(),
        ocr=ocr,
        background=bg,
        policy=app_policy if app_policy is not None else policy.AppPolicy(),
    )
    return eng, ocr, inp, win, bg


class TestOptionalAndRetryResilience(unittest.TestCase):
    def test_optional_skips_missing_text_timeout_assertion_and_continues(self) -> None:
        eng, _, inp, _, _ = _build_engine(
            ocr_seq=[
                [_word("Continue", 120, 140)],
                [_word("Continue", 120, 140)],
                [_word("Continue", 120, 140)],
                [_word("Continue", 120, 140)],
                [_word("Continue", 120, 140)],
                [_word("Continue", 120, 140)],
            ]
        )
        blocks = eng.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [
                {"op": "click", "text": "Dismiss", "optional": True},
                {"op": "wait_and_click", "text": "Accept Cookies", "timeout_ms": 25, "poll_ms": 10, "optional": True},
                {"op": "assert_text", "text": "Promo Banner", "timeout_ms": 10, "optional": True},
                {"op": "focus", "app": "NotRunningApp", "optional": True},
                {"op": "click", "text": "Continue"},
            ],
        })
        steps = _parse_steps(blocks)
        self.assertEqual(len(steps), 5)
        self.assertEqual([s["ok"] for s in steps], [True, True, True, True, True])
        for i in range(4):
            self.assertTrue(steps[i].get("skipped_optional"), msg=f"step {i}: {steps[i]}")
            self.assertIn("skipped_error", steps[i])
        self.assertNotIn("skipped_optional", steps[4])
        self.assertEqual(steps[4]["pos"], [150, 150])
        self.assertEqual(inp.clicks, [(150, 150, "left", 1)])
        self.assertIn("ACT: 5/5 ok", blocks[0]["text"])

    def test_optional_never_bypasses_policy_prevalidation_or_runtime(self) -> None:
        pol = policy.AppPolicy(deny_patterns="1password")
        eng, _, _, win, _ = _build_engine(
            ocr_seq=[[_word("Save", 100, 100)]],
            windows=[
                {"id": "w-main", "app": "TextEdit", "title": "Notes", "x": 0, "y": 0, "w": 400, "h": 300, "active": True},
                {"id": "w-vault", "app": "1Password", "title": "Personal Vault", "x": 20, "y": 20, "w": 400, "h": 300, "active": False},
            ],
            app_policy=pol,
        )

        # 1. Pre-execution policy block on launch/focus(app=...) NEVER bypassed by optional: true
        blocks_pre = eng.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [
                {"op": "launch", "command": "1password", "optional": True},
                {"op": "click", "text": "Save"},
            ],
        })
        self.assertIn("POLICY_DENIED", blocks_pre[0]["text"])
        steps_pre = _parse_steps(blocks_pre)
        self.assertFalse(steps_pre[0]["ok"])
        self.assertTrue(steps_pre[0].get("policy_denied"))
        self.assertNotIn("skipped_optional", steps_pre[0])

        # 2. Runtime policy block via window_id resolving to denied app NEVER bypassed by optional: true or continue_on_error
        blocks_rt = eng.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [
                {"op": "focus", "window_id": "w-vault", "optional": True, "continue_on_error": True},
                {"op": "click", "text": "Save"},
            ],
        })
        steps_rt = _parse_steps(blocks_rt)
        self.assertEqual(len(steps_rt), 1)
        self.assertFalse(steps_rt[0]["ok"])
        self.assertTrue(steps_rt[0].get("policy_denied"))
        self.assertEqual(steps_rt[0].get("policy_rule"), "1password")
        self.assertNotIn("skipped_optional", steps_rt[0])
        self.assertEqual(win.control_calls, [])

    def test_retry_succeeds_on_second_attempt_exhausts_and_combines_with_optional(self) -> None:
        # 1. Succeeds on attempt 2 and records attempts_used=2
        eng_ok, ocr_ok, inp_ok, _, _ = _build_engine(
            ocr_seq=[
                [_word("Loading", 50, 50)],
                [_word("Submit", 200, 120)],
            ]
        )
        res_ok = _parse_steps(eng_ok.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [
                {"op": "click", "text": "Submit", "retry": {"attempts": 3, "delay_ms": 0}},
            ],
        }))
        self.assertTrue(res_ok[0]["ok"])
        self.assertEqual(res_ok[0]["attempts_used"], 2)
        self.assertEqual(res_ok[0]["pos"], [230, 130])
        self.assertEqual(ocr_ok.calls, 2)
        self.assertEqual(inp_ok.clicks, [(230, 130, "left", 1)])

        # 2. Exhausts all 3 attempts on persistent failure and halts subsequent steps
        eng_fail, ocr_fail, inp_fail, _, _ = _build_engine(ocr_seq=[[_word("Loading", 50, 50)]])
        res_fail = _parse_steps(eng_fail.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [
                {"op": "click", "text": "Missing", "retry": {"attempts": 3, "delay_ms": 0}},
                {"op": "click", "text": "Loading"},
            ],
        }))
        self.assertEqual(len(res_fail), 1)
        self.assertFalse(res_fail[0]["ok"])
        self.assertEqual(res_fail[0]["attempts_used"], 3)
        self.assertEqual(ocr_fail.calls, 3)
        self.assertEqual(inp_fail.clicks, [])

        # 3. Combined retry + optional retries 3 times then skips and runs next step
        eng_comb, ocr_comb, inp_comb, _, _ = _build_engine(ocr_seq=[[_word("Next", 80, 90)]])
        res_comb = _parse_steps(eng_comb.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [
                {"op": "click", "text": "Banner", "retry": {"attempts": 3, "delay_ms": 0}, "optional": True},
                {"op": "click", "text": "Next"},
            ],
        }))
        self.assertEqual(len(res_comb), 2)
        self.assertTrue(res_comb[0]["ok"])
        self.assertTrue(res_comb[0]["skipped_optional"])
        self.assertEqual(res_comb[0]["attempts_used"], 3)
        self.assertTrue(res_comb[1]["ok"])
        self.assertEqual(inp_comb.clicks, [(110, 100, "left", 1)])
        self.assertEqual(ocr_comb.calls, 4)

    def test_retry_never_retries_policy_denial_and_works_in_background_and_repeat(self) -> None:
        # 1. Runtime policy denial NEVER retries (attempts_used=1, single find_window lookup)
        pol = policy.AppPolicy(deny_patterns="1password")
        eng_pol, _, _, win_pol, _ = _build_engine(
            ocr_seq=[[_word("Save", 100, 100)]],
            windows=[
                {"id": "w-vault", "app": "1Password", "title": "Vault", "x": 0, "y": 0, "w": 400, "h": 300, "active": True},
            ],
            app_policy=pol,
        )
        res_pol = _parse_steps(eng_pol.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [
                {"op": "focus", "window_id": "w-vault", "retry": {"attempts": 4, "delay_ms": 500}},
            ],
        }))
        self.assertFalse(res_pol[0]["ok"])
        self.assertTrue(res_pol[0]["policy_denied"])
        self.assertEqual(res_pol[0]["attempts_used"], 1)
        self.assertEqual(win_pol.find_calls, 1)

        # 2. Background mode optional + retry parity
        eng_bg, _, _, _, bg = _build_engine(
            ocr_seq=[
                [_word("Wait", 10, 10)],
                [_word("Run", 140, 160)],
                [_word("Run", 140, 160)],
            ]
        )
        res_bg = _parse_steps(eng_bg.tool_act({
            "background": True,
            "observe": "none",
            "settle": "none",
            "steps": [
                {"op": "click", "text": "Run", "retry": {"attempts": 2, "delay_ms": 0}},
                {"op": "click", "text": "NoPopup", "optional": True},
            ],
        }))
        self.assertEqual([r["ok"] for r in res_bg], [True, True])
        self.assertEqual(res_bg[0]["attempts_used"], 2)
        self.assertTrue(res_bg[1]["skipped_optional"])
        self.assertEqual(bg.clicks, [(170, 170, "left", 1)])

        # 3. Optional inside repeat continues cleanly; policy inside repeat still hard-fails
        eng_rep, _, inp_rep, _, _ = _build_engine(ocr_seq=[[_word("Item", 60, 60)]])
        res_rep = _parse_steps(eng_rep.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [
                {
                    "op": "repeat",
                    "count": 2,
                    "delay_ms": 0,
                    "steps": [
                        {"op": "click", "text": "Popup", "optional": True},
                        {"op": "click", "text": "Item"},
                    ],
                }
            ],
        }))
        self.assertTrue(res_rep[0]["ok"])
        self.assertEqual(len(inp_rep.clicks), 2)

    def test_validation_bounds_dry_run_schema_and_trace_stats_counters(self) -> None:
        bad_steps = [
            {"op": "click", "text": "OK", "optional": "yes"},
            {"op": "click", "text": "OK", "optional": 1},
            {"op": "click", "text": "OK", "retry": 0},
            {"op": "click", "text": "OK", "retry": -1},
            {"op": "click", "text": "OK", "retry": 6},
            {"op": "click", "text": "OK", "retry": True},
            {"op": "click", "text": "OK", "retry": "2"},
            {"op": "click", "text": "OK", "retry": {}},
            {"op": "click", "text": "OK", "retry": {"attempts": 0}},
            {"op": "click", "text": "OK", "retry": {"attempts": 6}},
            {"op": "click", "text": "OK", "retry": {"attempts": True}},
            {"op": "click", "text": "OK", "retry": {"attempts": 2, "delay_ms": -1}},
            {"op": "click", "text": "OK", "retry": {"attempts": 2, "delay_ms": 2001}},
            {"op": "click", "text": "OK", "retry": {"attempts": 2, "delay_ms": float("inf")}},
            {"op": "click", "text": "OK", "retry": {"attempts": 2, "delay_ms": True}},
            {"op": "click", "text": "OK", "retry": {"attempts": 2, "extra": 1}},
        ]
        for step in bad_steps:
            with self.assertRaises(mcp.StepValidationError, msg=f"step={step!r}"):
                mcp.validate_act_steps([step])

        # dry_run surfaces normalized optional & retry config without executing
        plan = mcp.validate_act_steps([
            {"op": "click", "text": "Dismiss", "optional": True},
            {"op": "click", "text": "Save", "retry": 3},
            {"op": "wait_and_click", "text": "OK", "retry": {"attempts": 5, "delay_ms": 2000}},
        ])
        self.assertTrue(plan["ok"])
        self.assertTrue(plan["plan"][0]["optional"])
        self.assertEqual(plan["plan"][1]["retry"], {"attempts": 3, "delay_ms": 100})
        self.assertEqual(plan["plan"][2]["retry"], {"attempts": 5, "delay_ms": 2000})

        # Schema documents optional and retry
        schema = mcp.export_mcp_schema()
        act_desc = next(t for t in schema["tools"] if t["name"] == "desktop_act")["inputSchema"]["properties"]["steps"]["description"]
        self.assertIn("optional", act_desc)
        self.assertIn("retry", act_desc)

        # Trace export -> --replay-dry-run & --trace-stats counters
        with tempfile.TemporaryDirectory() as td:
            tf = os.path.join(td, "resilience.jsonl")
            with mock.patch.dict(os.environ, {"COMPUTER_USE_TRACE_FILE": tf}):
                eng, _, _, _, _ = _build_engine(
                    ocr_seq=[
                        [_word("Ready", 50, 50)],  # step 0 optional miss
                        [_word("Loading", 50, 50)],  # step 1 retry attempt 1 miss
                        [_word("Submit", 120, 80)],  # step 1 retry attempt 2 hit
                        [_word("Submit", 120, 80)],  # step 2 retry attempt 1 hit (NOT counted as retried)
                    ]
                )
                eng.tool_act({
                    "observe": "none",
                    "settle": "none",
                    "fast": True,
                    "steps": [
                        {"op": "click", "text": "Dismiss", "optional": True},
                        {"op": "click", "text": "Submit", "retry": {"attempts": 3, "delay_ms": 0}},
                        {"op": "click", "text": "Submit", "retry": {"attempts": 2, "delay_ms": 0}},
                    ],
                })

            replay = mcp.validate_trace_file(tf)
            self.assertTrue(replay["ok"], msg=replay["errors"])
            self.assertEqual(replay["skipped_optional_steps"], 1)
            self.assertEqual(replay["retried_steps"], 1)

            stats = trace_stats.analyze_trace_file(tf)
            self.assertTrue(stats["ok"])
            self.assertEqual(stats["total_events"], 3)
            self.assertEqual(stats["ok_count"], 3)
            self.assertEqual(stats["skipped_optional_steps"], 1)
            self.assertEqual(stats["retried_steps"], 1)
            self.assertEqual(stats["per_op"]["click"]["skipped_optional"], 1)
            self.assertEqual(stats["per_op"]["click"]["retried"], 1)
            txt = trace_stats.format_trace_stats_text(stats)
            self.assertIn("skipped_optional=1", txt)
            self.assertIn("retried=1", txt)


class TestCheckPolicyCLI(unittest.TestCase):
    def _run_cli(self, *args: str, allow: str = "", deny: str = "") -> subprocess.CompletedProcess[str]:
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
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
        )

    def test_check_policy_allowed_denied_and_json_output(self) -> None:
        # Permissive mode (no env vars) -> exit 0
        r_perm = self._run_cli("--check-policy", "Firefox", "--json")
        self.assertEqual(r_perm.returncode, 0, msg=r_perm.stderr)
        p_perm = json.loads(r_perm.stdout)
        self.assertTrue(p_perm["allowed"])
        self.assertEqual(p_perm["verdict"], "ALLOWED")
        self.assertEqual(p_perm["policy_mode"], "permissive")
        self.assertEqual(p_perm["kind"], "app")
        self.assertEqual(p_perm["basename"], "firefox")

        # Allowed by allow list -> exit 0
        r_allow = self._run_cli("--check-policy", "Firefox", "--kind", "app", "--json", allow="firefox,code")
        self.assertEqual(r_allow.returncode, 0, msg=r_allow.stderr)
        p_allow = json.loads(r_allow.stdout)
        self.assertTrue(p_allow["allowed"])
        self.assertEqual(p_allow["matched_rule"], "firefox")

        # Denied when not in allow list -> exit 2
        r_no_allow = self._run_cli("--check-policy", "Terminal", "--kind", "app", "--json", allow="firefox,code")
        self.assertEqual(r_no_allow.returncode, 2)
        p_no_allow = json.loads(r_no_allow.stdout)
        self.assertFalse(p_no_allow["allowed"])
        self.assertEqual(p_no_allow["verdict"], "DENIED")
        self.assertIsNone(p_no_allow["matched_rule"])

        # Deny takes precedence over wildcard allow -> exit 2 + human-readable text output
        r_deny_txt = self._run_cli("--check-policy", "1Password", "--kind", "app", allow="*", deny="1password,keepass*")
        self.assertEqual(r_deny_txt.returncode, 2)
        self.assertIn("Policy check [DENIED]", r_deny_txt.stdout)
        self.assertIn("rule='1password'", r_deny_txt.stdout)
        self.assertIn("basename=1password", r_deny_txt.stdout)

        # --kind without --check-policy fails argparse cleanly
        r_bad_kind = self._run_cli("--kind", "app")
        self.assertNotEqual(r_bad_kind.returncode, 0)
        self.assertIn("--kind requires --check-policy", r_bad_kind.stderr)

    def test_check_policy_shell_wrapper_spoofing_and_cross_os_paths(self) -> None:
        # 1. Shell-wrapper deny catch: bash -c "1password" -> exit 2
        r_sh_deny = self._run_cli(
            "--check-policy", 'bash -c "1password"', "--kind", "command", "--json", deny="1password"
        )
        self.assertEqual(r_sh_deny.returncode, 2)
        p_sh_deny = json.loads(r_sh_deny.stdout)
        self.assertFalse(p_sh_deny["allowed"])
        self.assertEqual(p_sh_deny["basename"], "bash")
        self.assertEqual(p_sh_deny["matched_rule"], "1password")

        # 2. Shell-wrapper allow spoofing blocked: bash -c "firefox; evil" CANNOT satisfy ALLOW="firefox"
        r_spoof = self._run_cli(
            "--check-policy", 'bash -c "firefox; evil"', "--kind", "command", "--json", allow="firefox"
        )
        self.assertEqual(r_spoof.returncode, 2)
        p_spoof = json.loads(r_spoof.stdout)
        self.assertFalse(p_spoof["allowed"])
        self.assertEqual(p_spoof["basename"], "bash")

        # 3. Windows cmd /c inner deny catch -> exit 2
        r_cmd = self._run_cli(
            "--check-policy", 'cmd /c "1password.exe"', "--json", deny="1password"
        )
        self.assertEqual(r_cmd.returncode, 2)
        p_cmd = json.loads(r_cmd.stdout)
        self.assertEqual(p_cmd["kind"], "command")
        self.assertEqual(p_cmd["basename"], "cmd")
        self.assertEqual(p_cmd["matched_rule"], "1password")

        # 4. Windows unquoted path with spaces -> basename=1password.exe, denied!
        r_win = self._run_cli(
            "--check-policy", r"C:\Program Files\1Password\1Password.exe --silent", "--json", deny="1password*"
        )
        self.assertEqual(r_win.returncode, 2)
        p_win = json.loads(r_win.stdout)
        self.assertEqual(p_win["kind"], "command")
        self.assertEqual(p_win["basename"], "1password.exe")
        self.assertEqual(p_win["matched_rule"], "1password*")

        # 5. Windows path allowed when matching allow rule
        r_win_ok = self._run_cli(
            "--check-policy", r"C:\Program Files\Mozilla Firefox\firefox.exe", "--kind", "app", "--json", allow="firefox*"
        )
        self.assertEqual(r_win_ok.returncode, 0, msg=r_win_ok.stderr)
        p_win_ok = json.loads(r_win_ok.stdout)
        self.assertEqual(p_win_ok["basename"], "firefox.exe")
        self.assertEqual(p_win_ok["matched_rule"], "firefox*")

        # 6. macOS .app bundle executable and `open -a` launcher -> basename extracted cleanly
        r_mac = self._run_cli(
            "--check-policy", "/Applications/1Password.app/Contents/MacOS/1Password", "--json", deny="1password.app"
        )
        self.assertEqual(r_mac.returncode, 2)
        p_mac = json.loads(r_mac.stdout)
        self.assertEqual(p_mac["basename"], "1password")
        self.assertEqual(p_mac["matched_rule"], "1password.app")

        r_mac_open = self._run_cli(
            "--check-policy", 'open -a "1Password"', "--kind", "command", "--json", deny="1password"
        )
        self.assertEqual(r_mac_open.returncode, 2)
        p_mac_open = json.loads(r_mac_open.stdout)
        self.assertEqual(p_mac_open["basename"], "1password")

    def test_check_policy_url_kind_and_spoofing_guard(self) -> None:
        # Allowed URL by hostname
        r_ok = self._run_cli(
            "--check-policy", "https://docs.example.com/api", "--kind", "url", "--json", allow="docs.example.com"
        )
        self.assertEqual(r_ok.returncode, 0, msg=r_ok.stderr)
        p_ok = json.loads(r_ok.stdout)
        self.assertEqual(p_ok["kind"], "url")
        self.assertEqual(p_ok["host"], "docs.example.com")
        self.assertEqual(p_ok["basename"], "docs.example.com")

        # Query-string and userinfo spoofing CANNOT satisfy ALLOW
        for spoof_url in (
            "https://evil.com/?next=docs.example.com",
            "https://docs.example.com@evil.com/login",
        ):
            r_bad = self._run_cli(
                "--check-policy", spoof_url, "--kind", "url", "--json", allow="docs.example.com"
            )
            self.assertEqual(r_bad.returncode, 2, msg=f"url={spoof_url}")
            p_bad = json.loads(r_bad.stdout)
            self.assertFalse(p_bad["allowed"])
            self.assertEqual(p_bad["host"], "evil.com")

        # Deny matches host or file:// bundle path
        r_deny_url = self._run_cli(
            "--check-policy", "https://vault.bitwarden.com/login", "--json", deny="*bitwarden*"
        )
        self.assertEqual(r_deny_url.returncode, 2)
        p_deny_url = json.loads(r_deny_url.stdout)
        self.assertEqual(p_deny_url["kind"], "url")
        self.assertEqual(p_deny_url["matched_rule"], "*bitwarden*")

        r_file_url = self._run_cli(
            "--check-policy", "file:///Applications/1Password.app", "--kind", "url", "--json", deny="1password"
        )
        self.assertEqual(r_file_url.returncode, 2)
        p_file_url = json.loads(r_file_url.stdout)
        self.assertEqual(p_file_url["basename"], "1password.app")
        self.assertEqual(p_file_url["matched_rule"], "1password")


if __name__ == "__main__":
    unittest.main()
