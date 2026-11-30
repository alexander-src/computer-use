"""Deterministic unit tests for app policy guard and --doctor host diagnostics.

Runs headless across Linux, macOS, and Windows without requiring live displays,
uinput permissions, Tesseract, or OS-specific GUI frameworks.
"""

from __future__ import annotations

import io
import json
import ntpath
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

import numpy as np

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import computer_use_mcp as mcp  # noqa: E402
import doctor  # noqa: E402
import policy  # noqa: E402
from capture import Frame  # noqa: E402


class _FakeWindows:
    backend = "mock-wm"

    def __init__(self, windows: list[dict[str, Any]] | None = None) -> None:
        self._windows = list(windows) if windows is not None else [
            {"id": "w-firefox", "app": "firefox", "title": "Docs - Mozilla Firefox", "x": 0, "y": 0, "w": 1200, "h": 800, "active": True, "minimized": False, "fullscreen": False},
            {"id": "w-vault", "app": "1Password", "title": "Personal Vault", "x": 100, "y": 100, "w": 800, "h": 600, "active": False, "minimized": False, "fullscreen": False},
            {"id": "w-keepass", "app": "KeePassXC", "title": "work.kdbx [Locked]", "x": 200, "y": 150, "w": 700, "h": 500, "active": False, "minimized": False, "fullscreen": False},
            {"id": "w-editor", "app": "kate", "title": "notes.md", "x": 50, "y": 50, "w": 900, "h": 700, "active": False, "minimized": False, "fullscreen": False},
        ]
        self.controls: list[tuple[str, dict[str, Any]]] = []
        self.launches: list[tuple[Any, dict[str, Any]]] = []

    def screen_size(self) -> tuple[int, int]:
        return 1920, 1080

    def virtual_bounds(self) -> tuple[int, int, int, int]:
        return 0, 0, 1920, 1080

    def cursor_pos(self) -> tuple[int, int]:
        return 400, 300

    def state(self) -> dict[str, Any]:
        active = next((w for w in self._windows if w.get("active")), None)
        return {
            "screen": {"w": 1920, "h": 1080},
            "cursor": {"x": 400, "y": 300},
            "active": active,
            "windows": list(self._windows),
        }

    def find_window(self, *, window_id=None, app=None, title=None) -> dict[str, Any] | None:
        if window_id is not None:
            for w in self._windows:
                if str(w["id"]) == str(window_id):
                    return dict(w)
            return None
        for w in self._windows:
            if app and str(app).lower() not in w["app"].lower():
                continue
            if title and str(title).lower() not in w["title"].lower():
                continue
            if app or title:
                return dict(w)
        return None

    def control(self, action: str, **kw: Any) -> dict[str, Any]:
        self.controls.append((action, dict(kw)))
        w = self.find_window(window_id=kw.get("window_id"), app=kw.get("app"), title=kw.get("title"))
        if w is None:
            raise ValueError("No window matched")
        return {"action": action, "id": w["id"], "app": w["app"], "title": w["title"]}

    def launch(self, cmd: Any, **kw: Any) -> dict[str, Any]:
        self.launches.append((cmd, dict(kw)))
        return {
            "pid": 4242,
            "command": cmd,
            "window": {"id": "w-launched", "app": policy.extract_command_basename(cmd), "title": "Launched"},
        }


class _FakeCapture:
    backend = "mock-cap"

    def capture(self, scope: str = "screen", area=None, include_cursor: bool = False) -> Frame:
        w, h = (area[2], area[3]) if area else (320, 200)
        return Frame(
            rgba=np.zeros((h, w, 4), dtype=np.uint8),
            origin_x=area[0] if area else 0,
            origin_y=area[1] if area else 0,
            width=w,
            height=h,
            scale=1.0,
            backend="mock",
            capture_ms=0.1,
        )

    def encode(self, frame: Frame, **kw: Any) -> dict[str, Any]:
        return {"data": b"\xff\xd8\xff\xd9", "mime": "image/jpeg", "image_w": frame.width, "image_h": frame.height, "bytes": 4, "total_ms": 0.1}

    def diff_frames(self, a: Frame, b: Frame, **kw: Any) -> dict[str, Any]:
        return {"changed_pct": 0.0, "changed_bbox": None}

    def close(self) -> None:
        pass


class _FakeA11y:
    available = False
    _ref_map: dict[int, Any] = {}

    def snapshot(self, **kw: Any) -> dict[str, Any]:
        return {"elements": [], "is_diff": False, "formatted": "(none)", "elapsed_ms": 0.1}

    def close(self) -> None:
        pass


class _FakeClipboard:
    backend = "mock-clip"

    def get_text(self) -> str:
        return ""

    def set_text(self, s: str) -> None:
        pass


class _FakeInput:
    backend = "mock-input"
    layout = "us"

    def __init__(self) -> None:
        self.events: list[tuple[Any, ...]] = []

    def move(self, x: int, y: int) -> None:
        self.events.append(("move", x, y))

    def click(self, x=None, y=None, button: str = "left", count: int = 1, modifiers=None) -> tuple[int, int]:
        self.events.append(("click", x, y, button, count))
        return (x or 0, y or 0)

    def hotkey(self, keys: Any, count: int = 1) -> None:
        self.events.append(("hotkey", keys, count))

    def type_keys(self, text: str, key_delay_ms: int = 0) -> None:
        self.events.append(("type_keys", text))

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


class _FakeBackground:
    active = False

    def __init__(self) -> None:
        self.events: list[tuple[str, Any]] = []

    def status(self) -> dict[str, Any]:
        return {"backend": "mock-bg", "active": self.active}

    def start(self, width: int = 1920, height: int = 1080) -> dict[str, Any]:
        self.active = True
        self.events.append(("start", (width, height)))
        return {"backend": "mock-bg", "active": True}

    def attach(self, **kw: Any) -> dict[str, Any]:
        self.active = True
        self.events.append(("attach", dict(kw)))
        return {"backend": "mock-bg", "active": True, "attached": dict(kw)}

    def launch(self, cmd: Any, **kw: Any) -> dict[str, Any]:
        self.events.append(("launch", cmd))
        return {"pid": 5150, "command": cmd}

    def stop(self) -> dict[str, Any]:
        self.active = False
        self.events.append(("stop", None))
        return {"backend": "mock-bg", "active": False}


class _FakeOCR:
    available = False
    backend_name = "unavailable"
    tessdata_fast = False

    def prewarm(self) -> None:
        pass

    def close(self) -> None:
        pass


def _build_engine(
    *,
    policy_obj: policy.AppPolicy | None = None,
    audit_path: str | None = None,
    is_windows: bool = False,
    is_macos: bool = False,
) -> tuple[mcp.DesktopEngine, _FakeWindows, _FakeInput, _FakeBackground]:
    wm = _FakeWindows()
    inp = _FakeInput()
    bg = _FakeBackground()
    eng = mcp.DesktopEngine(
        bus=False,
        windows=wm,
        capture=_FakeCapture(),
        a11y=_FakeA11y(),
        clipboard=_FakeClipboard(),
        input_driver=inp,
        overlay=_FakeOverlay(),
        background=bg,
        ocr=_FakeOCR(),
        policy=policy_obj,
    )
    eng._is_windows = is_windows
    eng._is_macos = is_macos
    if audit_path is not None:
        eng._audit_path = audit_path
    return eng, wm, inp, bg


class TestAppPolicyMatchingAndParsing(unittest.TestCase):
    def test_permissive_default_when_env_unset_or_blank(self) -> None:
        for env_map in (
            {},
            {policy.ALLOW_APPS_ENV: "", policy.DENY_APPS_ENV: ""},
            {policy.ALLOW_APPS_ENV: " , , ", policy.DENY_APPS_ENV: "   "},
        ):
            pol = policy.AppPolicy.from_env(env=env_map)
            self.assertFalse(pol.active)
            self.assertEqual(pol.mode, "permissive")
            dec = pol.check(command="/usr/bin/1password --silent", app="1Password", title="Vault")
            self.assertTrue(dec.allowed)
            self.assertEqual(dec.mode, "permissive")

    def test_extract_command_basename_paths_flags_and_wrappers(self) -> None:
        cases = [
            ("/usr/bin/1password --silent --lock", "1password"),
            (["/opt/bitwarden/Bitwarden-Desktop", "--no-sandbox"], "bitwarden-desktop"),
            (r'"C:\Program Files\KeePassXC\KeePassXC.exe" --pw-stdin', "keepassxc.exe"),
            (r"C:\Program Files\1Password\1Password.exe --silent", "1password.exe"),
            (r"C:\Windows\System32\notepad.exe C:\tmp\other.exe", "notepad.exe"),
            (r"C:\Windows\System32\notepad.exe C:\tmp\notes.txt", "notepad.exe"),
            ('"/Applications/1Password.app/Contents/MacOS/1Password" --silent', "1password"),
            ("DISPLAY=:0 GTK_THEME=Adwaita /usr/bin/gimp --new-instance", "gimp"),
            ("env -u FOO BAR=1 /usr/local/bin/keepassxc --minimized", "keepassxc"),
            ("nohup /usr/bin/bitwarden", "bitwarden"),
            ("sudo -u alice /usr/bin/1password", "1password"),
            ("flatpak run org.keepassxc.KeePassXC --minimized", "org.keepassxc.keepassxc"),
            ("open -a '1Password'", "1password"),
            ("open -na /Applications/Bitwarden.app", "bitwarden.app"),
            ("/usr/bin/1password 'unclosed quote", "1password"),
            ("", ""),
            (None, ""),
        ]
        for cmd, expected in cases:
            self.assertEqual(policy.extract_command_basename(cmd), expected, msg=f"cmd={cmd!r}")

    def test_deny_precedence_glob_substring_and_case_insensitivity(self) -> None:
        pol = policy.AppPolicy(
            allow_patterns="*",
            deny_patterns="*1Password*, *keepass*, bitwarden, calc?.exe",
        )
        self.assertTrue(pol.active)
        self.assertEqual(pol.mode, "allow+deny")

        # Denied targets (precedence over allow="*")
        for kwargs in (
            {"command": "/usr/bin/1password --silent"},
            {"command": r'"C:\Program Files\1Password\1Password.exe"'},
            {"command": '"/Applications/1Password.app/Contents/MacOS/1Password"'},
            {"command": "flatpak run org.keepassxc.KeePassXC"},
            {"command": "open -a 'Bitwarden'"},
            {"app": "firefox", "title": "1Password Extension - Mozilla Firefox"},
            {"app": "KeePassXC"},
            {"command": r"C:\Tools\calc2.exe"},
        ):
            dec = pol.check(**kwargs)
            self.assertFalse(dec.allowed, msg=f"Should be denied: {kwargs}")
            self.assertEqual(dec.mode, "deny")
            self.assertIsNotNone(dec.rule)

        # Allowed targets
        for kwargs in (
            {"command": "/usr/bin/firefox --new-tab https://example.com"},
            {"app": "kate", "title": "notes.md"},
            {"command": r"C:\Tools\calc12.exe"},  # calc?.exe requires single char
        ):
            dec = pol.check(**kwargs)
            self.assertTrue(dec.allowed, msg=f"Should be allowed: {kwargs}")

    def test_allowlist_anti_spoofing_and_shell_wrapper_deny(self) -> None:
        allow_only = policy.AppPolicy(allow_patterns="firefox, gimp*")
        self.assertTrue(allow_only.check(command="/usr/bin/firefox --new-window").allowed)
        self.assertTrue(allow_only.check(command="/usr/bin/gimp-2.10 photo.png").allowed)
        self.assertTrue(allow_only.check(app="Mozilla Firefox").allowed)
        self.assertTrue(allow_only.check(title="GIMP - photo.png").allowed)
        self.assertFalse(allow_only.check(title="Untitled - GIMP").allowed)  # gimp* is a prefix glob

        # Arguments, wait_app, and shell wrappers must NEVER bypass allowlist for unallowed commands
        self.assertFalse(allow_only.check(command="/usr/bin/rm -rf /tmp/firefox").allowed)
        self.assertFalse(allow_only.check(command="/usr/bin/1password --browser=firefox").allowed)
        self.assertFalse(allow_only.check(command="/usr/bin/rm -rf /", wait_app="firefox").allowed)
        self.assertFalse(allow_only.check(command="bash -c 'firefox; id'").allowed)
        self.assertFalse(allow_only.check(command="/usr/bin/mygimp").allowed)  # gimp* is prefix glob

        # Shell wrappers MUST still trigger DENY rules
        deny_pw = policy.AppPolicy(deny_patterns="*1password*,*keepass*")
        self.assertFalse(deny_pw.check(command="bash -c '/usr/bin/1password --locked'").allowed)
        self.assertFalse(deny_pw.check(command="sh -c 'true && keepassxc'").allowed)
        self.assertFalse(deny_pw.check(command="cmd /c start 1password.exe").allowed)
        # Non-shell file arguments should not false-positive when basename is unrelated
        self.assertTrue(deny_pw.check(command="code /tmp/1password_notes.md").allowed)

    def test_helper_functions_and_summary(self) -> None:
        env = {
            policy.ALLOW_APPS_ENV: "Firefox, Kate",
            policy.DENY_APPS_ENV: "*1password*",
        }
        d_ok = policy.check_app_policy(app="firefox", env=env)
        self.assertTrue(d_ok.allowed)
        self.assertEqual(d_ok.to_dict()["allowed"], True)

        with self.assertRaises(policy.PolicyViolationError) as ctx:
            policy.enforce_app_policy(command="/usr/bin/1password", env=env, action="launch")
        self.assertEqual(ctx.exception.mode, "deny")
        self.assertEqual(ctx.exception.rule, "*1password*")
        self.assertEqual(ctx.exception.target["command_basename"], "1password")

        pol = policy.AppPolicy.from_env(env=env)
        s_full = pol.summary(include_patterns=True)
        self.assertEqual(s_full["allow_patterns"], ["firefox", "kate"])
        self.assertEqual(s_full["deny_patterns"], ["*1password*"])
        s_redacted = pol.summary(include_patterns=False)
        self.assertNotIn("allow_patterns", s_redacted)
        self.assertNotIn("deny_patterns", s_redacted)
        self.assertEqual(s_redacted["allow_count"], 2)
        self.assertEqual(s_redacted["deny_count"], 1)


class TestPolicyEngineAndMCPIntegration(unittest.TestCase):
    def test_validate_act_steps_and_dry_run_surface_policy_violations(self) -> None:
        pol = policy.AppPolicy(allow_patterns="firefox,kate", deny_patterns="*1password*,*keepass*")

        # Allowed steps validate cleanly
        ok_plan = mcp.validate_act_steps(
            [
                {"op": "launch", "command": "/usr/bin/firefox --new-tab"},
                {"op": "focus", "app": "kate"},
                {"op": "window", "window_action": "maximize", "app": "firefox"},
                {"op": "open_url", "url": "https://example.com", "app": "firefox"},
            ],
            policy=pol,
        )
        self.assertTrue(ok_plan["ok"])

        # Denied launch, focus, window, open_url, nested repeat, and allowlist miss all fail validation
        denied_batches = [
            ([{"op": "launch", "command": "/usr/bin/1password --silent"}], r"step\[0\]: App policy denied launch"),
            ([{"op": "focus", "app": "KeePassXC"}], r"step\[0\]: App policy denied focus"),
            ([{"op": "window", "window_action": "close", "title": "Personal Vault - 1Password"}], r"step\[0\]: App policy denied window:close"),
            ([{"op": "open_url", "url": "https://vault.example", "app": "1Password"}], r"step\[0\]: App policy denied open_url"),
            ([{"op": "launch", "command": "/usr/bin/gimp"}], r"step\[0\]: App policy denied launch"),
            (
                [{"op": "repeat", "count": 2, "steps": [{"op": "focus", "app": "1Password"}]}],
                r"step\[0\]\.repeat\.step\[0\]: App policy denied focus",
            ),
        ]
        for steps, pat in denied_batches:
            with self.assertRaisesRegex(mcp.StepValidationError, pat) as ctx:
                mcp.validate_act_steps(steps, policy=pol)
            self.assertIsNotNone(ctx.exception.policy_violation)

        # dry_run=True via MCPServer returns isError=True and logs exactly ONE policy denial audit entry
        with tempfile.TemporaryDirectory() as td:
            audit_file = os.path.join(td, "audit.jsonl")
            eng, wm, inp, _ = _build_engine(policy_obj=pol, audit_path=audit_file)
            srv = mcp.MCPServer(engine=eng)
            resp = srv.handle_request({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "desktop_act",
                    "arguments": {
                        "dry_run": True,
                        "steps": [{"op": "launch", "command": "/usr/bin/1password"}],
                    },
                },
            })
            assert resp is not None
            self.assertTrue(resp["result"]["isError"])
            self.assertIn("App policy denied launch", resp["result"]["content"][0]["text"])
            self.assertEqual(wm.launches, [])
            self.assertEqual(inp.events, [])

            records = [json.loads(ln) for ln in Path(audit_file).read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(records), 1)
            self.assertFalse(records[0]["ok"])
            self.assertTrue(records[0]["policy_denied"])
            self.assertEqual(records[0]["policy_mode"], "deny")
            self.assertEqual(records[0]["policy_rule"], "*1password*")

    def test_desktop_windows_enforcement_and_audit_logging(self) -> None:
        pol = policy.AppPolicy(deny_patterns="*1password*,*keepass*")
        with tempfile.TemporaryDirectory() as td:
            audit_file = os.path.join(td, "audit.jsonl")
            eng, wm, _, _ = _build_engine(policy_obj=pol, audit_path=audit_file)
            srv = mcp.MCPServer(engine=eng)

            # list remains allowed
            r_list = srv.handle_request({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "desktop_windows", "arguments": {"action": "list"}},
            })
            assert r_list is not None
            self.assertFalse(r_list["result"]["isError"])

            # Allowed app focus & launch succeed
            r_ok_focus = srv.handle_request({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "desktop_windows", "arguments": {"action": "focus", "app": "firefox"}},
            })
            assert r_ok_focus is not None
            self.assertFalse(r_ok_focus["result"]["isError"])
            r_ok_launch = srv.handle_request({
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "desktop_windows", "arguments": {"action": "launch", "command": "/usr/bin/kate"}},
            })
            assert r_ok_launch is not None
            self.assertFalse(r_ok_launch["result"]["isError"])

            wm.controls.clear()
            wm.launches.clear()

            # Denied actions across launch, focus, close, minimize, maximize, unmaximize, move_resize (including window_id lookup!)
            denied_calls = [
                {"action": "launch", "command": "/usr/bin/1password --silent"},
                {"action": "focus", "app": "1Password"},
                {"action": "close", "window_id": "w-vault"},
                {"action": "minimize", "window_id": "w-keepass"},
                {"action": "maximize", "title": "Personal Vault"},
                {"action": "unmaximize", "app": "KeePassXC"},
                {"action": "move_resize", "window_id": "w-vault", "x": 0, "y": 0, "w": 500, "h": 400},
            ]
            for i, call_args in enumerate(denied_calls, start=10):
                resp = srv.handle_request({
                    "jsonrpc": "2.0", "id": i, "method": "tools/call",
                    "params": {"name": "desktop_windows", "arguments": call_args},
                })
                assert resp is not None
                self.assertTrue(resp["result"]["isError"], msg=f"Expected denial for {call_args}")
                self.assertIn("App policy denied", resp["result"]["content"][0]["text"])

            self.assertEqual(wm.controls, [])
            self.assertEqual(wm.launches, [])

            records = [json.loads(ln) for ln in Path(audit_file).read_text(encoding="utf-8").splitlines()]
            # 3 allowed + 7 denied = 10 exact audit records (zero duplicates!)
            self.assertEqual(len(records), 10)
            denied_recs = [r for r in records if r.get("policy_denied")]
            self.assertEqual(len(denied_recs), 7)
            for rec in denied_recs:
                self.assertFalse(rec["ok"])
                self.assertEqual(rec["tool"], "desktop_windows")
                self.assertEqual(rec["policy_mode"], "deny")

    def test_desktop_act_fail_fast_runtime_window_id_and_bg_launch_denial(self) -> None:
        pol = policy.AppPolicy(deny_patterns="*1password*,*bitwarden*")
        with tempfile.TemporaryDirectory() as td:
            audit_file = os.path.join(td, "audit.jsonl")
            eng, wm, inp, bg = _build_engine(policy_obj=pol, audit_path=audit_file)
            srv = mcp.MCPServer(engine=eng)

            # 1. Fail-fast pre-validation blocks step[1] BEFORE step[0] click runs
            r_pre = srv.handle_request({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {
                    "name": "desktop_act",
                    "arguments": {
                        "observe": "none",
                        "settle": "none",
                        "steps": [
                            {"op": "click", "x": 100, "y": 100, "smooth": False},
                            {"op": "launch", "command": "/usr/bin/bitwarden"},
                        ],
                    },
                },
            })
            assert r_pre is not None
            txt = r_pre["result"]["content"][0]["text"]
            self.assertIn("0/2 ok", txt)
            self.assertIn("POLICY_DENIED", txt)
            self.assertEqual(inp.events, [])
            self.assertEqual(wm.launches, [])

            # 2. Runtime window_id-only focus/window check catches 1Password via windows.find_window
            r_wid = srv.handle_request({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {
                    "name": "desktop_act",
                    "arguments": {
                        "observe": "none",
                        "settle": "none",
                        "steps": [{"op": "focus", "window_id": "w-vault"}],
                    },
                },
            })
            assert r_wid is not None
            txt_wid = r_wid["result"]["content"][0]["text"]
            self.assertIn("0/1 ok", txt_wid)
            self.assertIn('"policy_denied":true', txt_wid)
            self.assertEqual(wm.controls, [])

            # 3. Background desktop_act launch denial
            r_bg = srv.handle_request({
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {
                    "name": "desktop_act",
                    "arguments": {
                        "background": True,
                        "observe": "none",
                        "settle": "none",
                        "steps": [{"op": "launch", "command": "/usr/bin/1password"}],
                    },
                },
            })
            assert r_bg is not None
            self.assertIn("POLICY_DENIED", r_bg["result"]["content"][0]["text"])
            self.assertEqual(bg.events, [])

            records = [json.loads(ln) for ln in Path(audit_file).read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(records), 3)
            self.assertTrue(all(r.get("policy_denied") is True and r["ok"] is False for r in records))

    def test_desktop_background_policy_enforcement_linux_and_win_mac(self) -> None:
        pol = policy.AppPolicy(deny_patterns="*1password*")
        # Linux background start(command=...) and launch(...)
        eng_lin, wm_lin, _, bg_lin = _build_engine(policy_obj=pol, is_windows=False, is_macos=False)
        with self.assertRaises(policy.PolicyViolationError):
            eng_lin.tool_background({"action": "start", "command": "/usr/bin/1password"})
        with self.assertRaises(policy.PolicyViolationError):
            eng_lin.tool_background({"action": "launch", "command": "/usr/bin/1password"})
        self.assertEqual(bg_lin.events, [])
        # Allowed Linux background launch works
        eng_lin.tool_background({"action": "launch", "command": "/usr/bin/kate"})
        self.assertEqual(len(bg_lin.events), 1)

        # Windows/macOS background attach (by window_id / app) and launch
        eng_win, wm_win, _, bg_win = _build_engine(policy_obj=pol, is_windows=True, is_macos=False)
        with self.assertRaises(policy.PolicyViolationError):
            eng_win.tool_background({"action": "attach", "window_id": "w-vault"})
        with self.assertRaises(policy.PolicyViolationError):
            eng_win.tool_background({"action": "attach", "app": "1Password"})
        with self.assertRaises(policy.PolicyViolationError):
            eng_win.tool_background({"action": "launch", "command": r"C:\Program Files\1Password\1Password.exe"})
        self.assertEqual(bg_win.events, [])
        self.assertEqual(wm_win.launches, [])
        # Allowed Windows attach succeeds
        eng_win.tool_background({"action": "attach", "window_id": "w-firefox"})
        self.assertEqual(len(bg_win.events), 1)

    def test_desktop_status_reports_active_policy_summary(self) -> None:
        with mock.patch.dict(
            os.environ,
            {policy.ALLOW_APPS_ENV: "firefox,kate", policy.DENY_APPS_ENV: "*1password*,*keepass*"},
            clear=False,
        ):
            eng, _, _, _ = _build_engine()
            res = eng.tool_status({})
            status = json.loads(res[0]["text"])
            self.assertIn("policy", status)
            pol_info = status["policy"]
            self.assertTrue(pol_info["active"])
            self.assertEqual(pol_info["mode"], "allow+deny")
            self.assertEqual(pol_info["allow_count"], 2)
            self.assertEqual(pol_info["deny_count"], 2)
            self.assertEqual(pol_info["allow_patterns"], ["firefox", "kate"])
            self.assertEqual(pol_info["deny_patterns"], ["*1password*", "*keepass*"])


class TestHostDoctorDiagnostics(unittest.TestCase):
    def test_linux_ready_vs_headless_missing_capabilities(self) -> None:
        # 1. Fully ready Linux Wayland+X11 host (also verify isolation with host PIL masked and ntpath simulated)
        with mock.patch.dict(sys.modules, {"PIL": None}), mock.patch.object(doctor.os, "path", ntpath):
            ready = doctor.collect_doctor_report(
                platform_name="linux",
                python_version=(3, 12, 4),
                env={
                    "WAYLAND_DISPLAY": "wayland-0",
                    "DISPLAY": ":0",
                    "XDG_CURRENT_DESKTOP": "KDE",
                    "COMPUTER_USE_TESSDATA_DIR": "/opt/tessdata",
                },
                find_spec=lambda name: object() if name in ("numpy", "ctypes", "PIL", "gi") else None,
                get_module_version=lambda name: {"numpy": "2.1.0", "PIL": "10.4.0"}.get(name),
                which=lambda cmd: {"tesseract": "/usr/bin/tesseract", "Xvfb": "/usr/bin/Xvfb", "xdotool": "/usr/bin/xdotool"}.get(cmd),
                find_library=lambda lib: {"tesseract": "libtesseract.so.5", "atspi": "libatspi.so.0"}.get(lib),
                path_exists=lambda p: p == "/dev/uinput",
                is_file=lambda p: p == "/opt/tessdata/eng.traineddata",
                is_dir=lambda p: True,
                is_symlink=lambda p: False,
                access=lambda p, m: p == "/dev/uinput",
                check_gi_atspi=lambda: True,
                plugin_root="/opt/computer-use",
            )
        self.assertTrue(ready["ok"])
        self.assertEqual(ready["summary"]["failed"], 0)
        self.assertEqual(ready["summary"]["warned"], 0)
        self.assertEqual(ready["remediations"], [])
        txt = doctor.format_doctor_text(ready)
        self.assertIn("Doctor result: READY", txt)

        # 2. Headless Linux host missing uinput rw, Xvfb, atspi, PIL, tesseract, tessdata
        headless = doctor.collect_doctor_report(
            platform_name="linux",
            python_version=(3, 12, 4),
            env={},
            find_spec=lambda name: object() if name in ("numpy", "ctypes") else None,
            get_module_version=lambda name: "2.0.0" if name == "numpy" else None,
            which=lambda cmd: None,
            find_library=lambda lib: None,
            path_exists=lambda p: p == "/dev/uinput",
            is_file=lambda p: False,
            is_dir=lambda p: False,
            is_symlink=lambda p: False,
            access=lambda p, m: False,
            check_gi_atspi=lambda: False,
            plugin_root="/opt/computer-use",
        )
        self.assertTrue(headless["ok"])  # Core runtime checks pass -> exit code 0
        by_id = {c["id"]: c for c in headless["checks"]}
        for cid in ("dep_pillow", "ocr_libtesseract", "ocr_tessdata", "linux_display", "linux_uinput", "linux_xvfb", "linux_atspi"):
            self.assertEqual(by_id[cid]["status"], "warn", msg=f"check={cid}")
            self.assertTrue(by_id[cid]["remediation"], msg=f"missing remediation for {cid}")
        self.assertEqual(len(headless["remediations"]), 7)

    def test_critical_runtime_failures_return_nonzero(self) -> None:
        # Python < 3.10 + missing numpy + missing ctypes -> critical failures -> exit code 1
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = doctor.run_doctor(
                as_json=True,
                platform_name="linux",
                python_version=(3, 9, 18),
                env={},
                find_spec=lambda name: None,
                get_module_version=lambda name: None,
                which=lambda cmd: None,
                find_library=lambda lib: None,
                path_exists=lambda p: False,
                is_file=lambda p: False,
                is_dir=lambda p: False,
                is_symlink=lambda p: False,
                access=lambda p, m: False,
                check_gi_atspi=lambda: False,
                plugin_root="/opt/computer-use",
            )
        self.assertEqual(rc, 1)
        rep = json.loads(buf.getvalue())
        self.assertFalse(rep["ok"])
        self.assertEqual(rep["summary"]["critical_failed"], 3)
        by_id = {c["id"]: c for c in rep["checks"]}
        self.assertEqual(by_id["python_version"]["status"], "fail")
        self.assertEqual(by_id["dep_numpy"]["status"], "fail")
        self.assertEqual(by_id["dep_ctypes"]["status"], "fail")

    def test_macos_and_windows_platform_readiness_checks(self) -> None:
        # macOS ready
        mac_ok = doctor.collect_doctor_report(
            platform_name="darwin",
            python_version=(3, 12, 2),
            env={},
            find_spec=lambda name: object() if name in ("numpy", "ctypes", "PIL") else None,
            get_module_version=lambda name: "2.0.0" if name == "numpy" else None,
            which=lambda cmd: "/opt/homebrew/bin/tesseract" if cmd == "tesseract" else None,
            find_library=lambda lib: None,
            is_file=lambda p: p in ("/opt/homebrew/lib/libtesseract.dylib", "/opt/homebrew/share/tessdata/eng.traineddata"),
            is_symlink=lambda p: False,
            plugin_root="/opt/computer-use",
            check_macos=lambda: {
                "quartz_module": True,
                "coregraphics": True,
                "application_services": True,
                "screen_recording": True,
                "accessibility": True,
            },
        )
        self.assertTrue(mac_ok["ok"])
        self.assertEqual(mac_ok["summary"]["warned"], 0)
        mac_by_id = {c["id"]: c for c in mac_ok["checks"]}
        self.assertEqual(mac_by_id["macos_quartz"]["status"], "pass")
        self.assertEqual(mac_by_id["macos_accessibility"]["status"], "pass")
        self.assertEqual(mac_by_id["ocr_libtesseract"]["status"], "pass")
        self.assertEqual(mac_by_id["ocr_tessdata"]["status"], "pass")

        # macOS missing TCC permissions -> warn with System Settings remediation
        mac_tcc = doctor.collect_doctor_report(
            platform_name="darwin",
            python_version=(3, 12, 2),
            env={},
            find_spec=lambda name: object() if name in ("numpy", "ctypes") else None,
            get_module_version=lambda name: "2.0.0" if name == "numpy" else None,
            which=lambda cmd: None,
            find_library=lambda lib: None,
            is_file=lambda p: False,
            is_symlink=lambda p: False,
            plugin_root="/opt/computer-use",
            check_macos=lambda: {
                "quartz_module": False,
                "coregraphics": True,
                "application_services": True,
                "screen_recording": False,
                "accessibility": False,
            },
        )
        self.assertTrue(mac_tcc["ok"])
        tcc_by_id = {c["id"]: c for c in mac_tcc["checks"]}
        self.assertEqual(tcc_by_id["macos_quartz"]["status"], "warn")
        self.assertIn("Screen Recording", tcc_by_id["macos_quartz"]["remediation"])
        self.assertEqual(tcc_by_id["macos_accessibility"]["status"], "warn")
        self.assertIn("Accessibility", tcc_by_id["macos_accessibility"]["remediation"])

        # Windows ready (including Windows Tesseract DLL and tessdata paths)
        win_ok = doctor.collect_doctor_report(
            platform_name="win32",
            python_version=(3, 12, 2),
            env={},
            find_spec=lambda name: object() if name in ("numpy", "ctypes", "PIL") else None,
            get_module_version=lambda name: "2.0.0",
            which=lambda cmd: r"C:\Program Files\Tesseract-OCR\tesseract.exe" if cmd == "tesseract" else None,
            find_library=lambda lib: None,
            is_file=lambda p: p in (
                r"C:\Program Files\Tesseract-OCR\libtesseract-5.dll",
                r"C:\Program Files\Tesseract-OCR\tessdata\eng.traineddata",
            ),
            is_symlink=lambda p: False,
            plugin_root=r"C:\computer-use",
            check_windows=lambda: {"user32": True, "dpi_v2_api": True, "dpi_shcore_api": True, "system_dpi": 144},
        )
        self.assertTrue(win_ok["ok"])
        self.assertEqual(win_ok["summary"]["warned"], 0)
        win_by_id = {c["id"]: c for c in win_ok["checks"]}
        self.assertEqual(win_by_id["windows_user32"]["status"], "pass")
        self.assertEqual(win_by_id["windows_dpi_awareness"]["status"], "pass")
        self.assertEqual(win_by_id["ocr_libtesseract"]["status"], "pass")
        self.assertEqual(win_by_id["ocr_tessdata"]["status"], "pass")
        self.assertIn("144", win_by_id["windows_dpi_awareness"]["detail"])

        # Windows missing user32 -> critical failure
        win_fail = doctor.collect_doctor_report(
            platform_name="win32",
            python_version=(3, 12, 2),
            env={},
            find_spec=lambda name: object() if name in ("numpy", "ctypes") else None,
            get_module_version=lambda name: "2.0.0",
            which=lambda cmd: None,
            find_library=lambda lib: None,
            is_file=lambda p: False,
            is_symlink=lambda p: False,
            plugin_root=r"C:\computer-use",
            check_windows=lambda: {"user32": False, "dpi_v2_api": False, "dpi_shcore_api": False, "system_dpi": None},
        )
        self.assertFalse(win_fail["ok"])
        self.assertEqual(win_fail["summary"]["critical_failed"], 1)

    def test_doctor_config_redacts_secrets_and_warns_on_symlink(self) -> None:
        secret_env = {
            "COMPUTER_USE_AUDIT_LOG": "/private/secret-tenant-xyz/audit.jsonl",
            "COMPUTER_USE_AUDIT_MAX_BYTES": "1048576",
            "COMPUTER_USE_AUDIT_BACKUPS": "5",
            "COMPUTER_USE_TRACE_FILE": r"C:\private\secret-tenant-win\trace.jsonl",
            "COMPUTER_USE_ALLOW_APPS": "internal-secret-app-name",
            "COMPUTER_USE_DENY_APPS": "*1password*,*keepass*",
            "OPENAI_API_KEY": "sk-super-secret-value",
            "AWS_SECRET_ACCESS_KEY": "aws-super-secret-value",
        }
        rep = doctor.collect_doctor_report(
            platform_name="linux",
            python_version=(3, 12, 2),
            env=secret_env,
            find_spec=lambda name: object() if name in ("numpy", "ctypes") else None,
            get_module_version=lambda name: "2.0.0",
            which=lambda cmd: None,
            find_library=lambda lib: None,
            path_exists=lambda p: False,
            is_file=lambda p: False,
            is_dir=lambda p: True,
            is_symlink=lambda p: p == "/private/secret-tenant-xyz/audit.jsonl",
            access=lambda p, m: False,
            check_gi_atspi=lambda: False,
            plugin_root="/opt/computer-use",
        )
        serialized = json.dumps(rep) + "\n" + doctor.format_doctor_text(rep)
        for forbidden in (
            "secret-tenant-xyz",
            "secret-tenant-win",
            "sk-super-secret-value",
            "aws-super-secret-value",
            "internal-secret-app-name",
        ):
            self.assertNotIn(forbidden, serialized)

        self.assertTrue(rep["config"]["audit"]["enabled"])
        self.assertEqual(rep["config"]["audit"]["filename"], "audit.jsonl")
        self.assertEqual(rep["config"]["audit"]["trace_filename"], "trace.jsonl")
        self.assertTrue(rep["config"]["audit"]["symlink_blocked"])
        self.assertEqual(rep["config"]["policy"]["mode"], "allow+deny")
        self.assertEqual(rep["config"]["policy"]["allow_count"], 1)
        self.assertEqual(rep["config"]["policy"]["deny_count"], 2)
        by_id = {c["id"]: c for c in rep["checks"]}
        self.assertEqual(by_id["config_audit"]["status"], "warn")
        self.assertIn("symlink", by_id["config_audit"]["detail"].lower())

    def test_cli_doctor_text_json_and_invalid_flag_combo(self) -> None:
        script = str(SCRIPTS / "computer_use_mcp.py")

        r_txt = subprocess.run([sys.executable, script, "--doctor"], capture_output=True, text=True, timeout=15)
        self.assertEqual(r_txt.returncode, 0, msg=r_txt.stderr)
        self.assertIn(f"{mcp.SERVER_NAME} v{mcp.SERVER_VERSION} host doctor", r_txt.stdout)
        self.assertIn("Doctor result: READY", r_txt.stdout)

        r_json = subprocess.run([sys.executable, script, "--doctor", "--json"], capture_output=True, text=True, timeout=15)
        self.assertEqual(r_json.returncode, 0, msg=r_json.stderr)
        rep = json.loads(r_json.stdout)
        self.assertTrue(rep["ok"])
        self.assertEqual(rep["server"], mcp.SERVER_NAME)
        self.assertEqual(rep["version"], mcp.SERVER_VERSION)
        self.assertEqual(rep["platform"], sys.platform)
        self.assertIn("checks", rep)
        self.assertIn("config", rep)

        r_combo = subprocess.run(
            [sys.executable, script, "--doctor", "--selftest", "--json"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertNotEqual(r_combo.returncode, 0)
        self.assertIn("--json cannot combine", r_combo.stderr)


if __name__ == "__main__":
    unittest.main()
