"""Tests for unified cross-OS window matching/ranking and clipboard safety/size guards."""

from __future__ import annotations

import json
import os
import sys
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import clipboard
import computer_use_mcp as mcp
import macos_backend
import win32_backend
import windows


class _StubClipboard:
    backend = "mock"

    def __init__(self, initial: str = "") -> None:
        self.value = initial
        self.writes: list[str] = []

    def get_text(self) -> str:
        return self.value

    def set_text(self, text: str) -> None:
        self.value = text
        self.writes.append(text)


class _StubInput:
    backend = "mock"
    layout = "us"
    _last_pos = None

    def __init__(self) -> None:
        self.hotkeys: list[Any] = []
        self.typed: list[str] = []

    def is_pure_ascii_typable(self, text: str) -> bool:
        return all(32 <= ord(ch) <= 126 for ch in text)

    def hotkey(self, keys: Any, count: int = 1) -> None:
        self.hotkeys.append((keys, count))

    def type_keys(self, text: str, key_delay_ms: int = 0) -> None:
        self.typed.append(text)

    def move(self, x: int, y: int) -> tuple[int, int]:
        return (x, y)

    def close(self) -> None:
        return None


class _StubWM:
    backend = "mock"

    def virtual_bounds(self) -> tuple[int, int, int, int]:
        return (0, 0, 1920, 1080)

    def screen_size(self) -> tuple[int, int]:
        return (1920, 1080)

    def state(self) -> dict[str, Any]:
        return {
            "screen": {"x": 0, "y": 0, "w": 1920, "h": 1080},
            "cursor": {"x": 100, "y": 100},
            "windows": [{"id": "w1", "app": "kate", "title": "Editor", "x": 0, "y": 0, "w": 800, "h": 600, "active": True}],
            "active": {"id": "w1", "app": "kate", "title": "Editor", "x": 0, "y": 0, "w": 800, "h": 600, "active": True},
        }


class _StubSimple:
    backend = "mock"
    available = False
    active = False
    _ref_map: dict[int, Any] = {}

    def active_dirty_rect(self) -> None:
        return None

    def close(self) -> None:
        return None


def _make_engine(clip_initial: str = "") -> tuple[mcp.DesktopEngine, _StubClipboard, _StubInput]:
    clip = _StubClipboard(clip_initial)
    inp = _StubInput()
    eng = mcp.DesktopEngine(
        windows=_StubWM(),
        capture=_StubSimple(),
        a11y=_StubSimple(),
        clipboard=clip,
        input_driver=inp,
        overlay=_StubSimple(),
        background=_StubSimple(),
        ocr=_StubSimple(),
    )
    return eng, clip, inp


class TestUnifiedWindowMatching(unittest.TestCase):
    """Verify match_window() scoring, tie-breakers, empty guards, and 3-OS parity."""

    def test_match_quality_hierarchy_exact_prefix_word_boundary_substring(self) -> None:
        # Ordering intentionally puts weaker matches earlier to verify scoring beats list order
        wins = [
            {"id": "1", "app": "mycodeapp", "title": "Keynotes", "w": 1200, "h": 800, "active": True},
            {"id": "2", "app": "vs code", "title": "Release Notes - Draft", "w": 1000, "h": 700},
            {"id": "3", "app": "code-insiders", "title": "Notes - Scratch", "w": 900, "h": 600},
            {"id": "4", "app": "code", "title": "Notes", "w": 800, "h": 500},
        ]
        # Exact (4) beats prefix (3) beats word-boundary (2) beats inner substring (1)
        self.assertEqual(windows.match_window(wins, app="code")["id"], "4")
        self.assertEqual(windows.match_window(wins[:3], app="code")["id"], "3")
        self.assertEqual(windows.match_window(wins[:2], app="code")["id"], "2")
        self.assertEqual(windows.match_window(wins[:1], app="code")["id"], "1")

        # Same hierarchy on title (case-insensitive)
        self.assertEqual(windows.match_window(wins, title="NOTES")["id"], "4")
        self.assertEqual(windows.match_window(wins[:3], title="notes")["id"], "3")
        self.assertEqual(windows.match_window(wins[:2], title="notes")["id"], "2")
        self.assertEqual(windows.match_window(wins[:1], title="notes")["id"], "1")

        # Word-boundary later in the same string still beats substring-only match
        wb_wins = [
            {"id": "sub", "app": "vscode", "title": "sub", "w": 800, "h": 600},
            {"id": "wb", "app": "vscode - code", "title": "wb", "w": 800, "h": 600},
        ]
        self.assertEqual(windows.match_window(wb_wins, app="code")["id"], "wb")

    def test_tie_breakers_visible_positive_area_active_area_and_order(self) -> None:
        # 1. Non-minimized positive-area visible window beats minimized, zero-area, and offscreen
        vis_wins = [
            {"id": "min", "app": "chrome", "title": "Tab", "w": 1920, "h": 1080, "minimized": True, "active": True},
            {"id": "zero", "app": "chrome", "title": "Tab", "w": 0, "h": 0, "minimized": False, "active": True},
            {"id": "off", "app": "chrome", "title": "Tab", "w": 1920, "h": 1080, "on_screen": False, "active": True},
            {"id": "vis", "app": "chrome", "title": "Tab", "w": 800, "h": 600, "minimized": False, "active": False},
        ]
        self.assertEqual(windows.match_window(vis_wins, app="chrome")["id"], "vis")

        # 2. Active visible window beats larger inactive visible window
        act_wins = [
            {"id": "big", "app": "chrome", "title": "Tab", "w": 1920, "h": 1080, "active": False},
            {"id": "act", "app": "chrome", "title": "Tab", "w": 800, "h": 600, "active": True},
        ]
        self.assertEqual(windows.match_window(act_wins, app="chrome")["id"], "act")

        # 3. Larger visible area beats smaller visible area when neither is active
        area_wins = [
            {"id": "popup", "app": "chrome", "title": "Tab", "w": 300, "h": 200, "active": False},
            {"id": "main", "app": "chrome", "title": "Tab", "w": 1440, "h": 900, "active": False},
            {"id": "med", "app": "chrome", "title": "Tab", "w": 800, "h": 600, "active": False},
        ]
        self.assertEqual(windows.match_window(area_wins, app="chrome")["id"], "main")

        # 4. Exact tie breaks deterministically on original list order
        order_wins = [
            {"id": "first", "app": "chrome", "title": "Tab", "w": 800, "h": 600, "active": False},
            {"id": "second", "app": "chrome", "title": "Tab", "w": 800, "h": 600, "active": False},
        ]
        self.assertEqual(windows.match_window(order_wins, app="chrome")["id"], "first")

    def test_empty_whitespace_and_window_id_guards(self) -> None:
        wins = [
            {"id": "13", "app": "chrome", "title": "GitHub", "w": 1200, "h": 800, "active": True},
            {"id": "1", "app": "code", "title": "Notes", "w": 1000, "h": 700},
        ]
        # Empty / whitespace / non-string filters cleanly return None (never match random windows)
        for kw in (
            {},
            {"app": ""},
            {"app": "   "},
            {"title": ""},
            {"title": " \t\n "},
            {"app": "   ", "title": "GitHub"},
            {"app": "chrome", "title": "   "},
            {"app": "", "title": "GitHub"},
            {"window_id": ""},
            {"window_id": "   "},
            {"window_id": "   ", "app": "chrome"},
            {"app": 123},
            {"title": ["GitHub"]},
        ):
            self.assertIsNone(windows.match_window(wins, **kw), msg=f"Should reject {kw!r}")  # type: ignore[arg-type]

        # Exact window_id beats app/title and supports int IDs; strict mode never substring-matches numeric IDs
        self.assertEqual(windows.match_window(wins, window_id="13", app="code")["id"], "13")
        self.assertEqual(windows.match_window(wins, window_id=13)["id"], "13")
        self.assertIsNone(windows.match_window([wins[0]], window_id="1", allow_id_substring=False))
        self.assertEqual(windows.match_window([wins[0]], window_id="1", allow_id_substring=True)["id"], "13")
        self.assertIsNone(windows.match_window([], app="chrome"))

    def test_cross_os_parity_linux_win32_and_macos_find_window(self) -> None:
        shared_wins = [
            {"id": "101", "pid": 1, "app": "chrome_helper", "title": "Notes - Draft", "x": 0, "y": 0, "w": 1600, "h": 900, "minimized": False, "active": False},
            {"id": "102", "pid": 2, "app": "chrome", "title": "Inbox", "x": 0, "y": 0, "w": 1600, "h": 900, "minimized": True, "active": False},
            {"id": "103", "pid": 2, "app": "chrome", "title": "Docs", "x": 0, "y": 0, "w": 600, "h": 400, "minimized": False, "active": False},
            {"id": "104", "pid": 2, "app": "chrome", "title": "Dashboard", "x": 0, "y": 0, "w": 1400, "h": 900, "minimized": False, "active": False},
            {"id": "105", "pid": 3, "app": "code", "title": "main.py", "x": 0, "y": 0, "w": 0, "h": 0, "minimized": False, "active": True},
            {"id": "106", "pid": 3, "app": "code", "title": "app.py", "x": 0, "y": 0, "w": 1200, "h": 800, "minimized": False, "active": False},
        ]

        # Stub Linux WindowManager
        wm_lin = windows.WindowManager.__new__(windows.WindowManager)
        wm_lin.state = lambda: {"windows": list(shared_wins), "active": None}  # type: ignore[method-assign]

        # Stub Win32 WinWindowManager
        wm_win = win32_backend.WinWindowManager.__new__(win32_backend.WinWindowManager)
        wm_win.state = lambda: {"windows": list(shared_wins), "active": None}  # type: ignore[method-assign]

        # Stub macOS MacWindowManager
        wm_mac = macos_backend.MacWindowManager.__new__(macos_backend.MacWindowManager)
        wm_mac._saved_bounds = {}
        wm_mac.window_info_by_id = lambda wid: next((w for w in shared_wins if w["id"] == str(wid)), None)  # type: ignore[method-assign]
        wm_mac.state = lambda: {"windows": list(shared_wins), "active": None}  # type: ignore[method-assign]

        queries = [
            ({"window_id": "103"}, "103"),
            ({"app": "chrome"}, "104"),  # exact beats chrome_helper; visible beats minimized #102; larger #104 beats smaller #103
            ({"app": "code"}, "106"),    # positive-area #106 beats 0x0 #105
            ({"app": "chrome", "title": "Draft"}, "101"),  # intersection requires both
            ({"app": "   "}, None),
            ({"title": "   "}, None),
            ({"window_id": "   "}, None),
            ({"app": "chrome", "title": "   "}, None),
        ]
        for kw, expected_id in queries:
            for os_name, wm in (("linux", wm_lin), ("win32", wm_win), ("macos", wm_mac)):
                hit = wm.find_window(**kw)
                got_id = hit["id"] if hit else None
                self.assertEqual(got_id, expected_id, msg=f"{os_name} query={kw!r}")


class TestClipboardSafetyAndSizeGuards(unittest.TestCase):
    """Verify NUL rejection, UTF-8 byte limits, cross-OS enforcement, paste safety, and get truncation."""

    def test_validate_clipboard_text_nul_utf8_limit_and_env(self) -> None:
        self.assertEqual(clipboard.DEFAULT_MAX_CLIPBOARD_BYTES, 4 * 1024 * 1024)
        self.assertEqual(clipboard.validate_clipboard_text("hello"), "hello")
        self.assertEqual(clipboard.validate_clipboard_text(""), "")

        # Embedded NUL always rejected, even when size cap is disabled (0)
        with mock.patch.dict(os.environ, {"COMPUTER_USE_MAX_CLIPBOARD_BYTES": "0"}):
            self.assertEqual(clipboard.max_clipboard_bytes(), 0)
            for bad_nul in ("\x00", "abc\x00def", "tail\x00"):
                with self.assertRaisesRegex(ValueError, "NUL"):
                    clipboard.validate_clipboard_text(bad_nul)
            # Large text allowed when limit is explicitly disabled
            self.assertEqual(len(clipboard.validate_clipboard_text("x" * 1000)), 1000)

        # UTF-8 byte-accurate enforcement via env var
        with mock.patch.dict(os.environ, {"COMPUTER_USE_MAX_CLIPBOARD_BYTES": "16"}):
            self.assertEqual(clipboard.max_clipboard_bytes(), 16)
            self.assertEqual(clipboard.validate_clipboard_text("a" * 16), "a" * 16)
            with self.assertRaisesRegex(ValueError, "exceeds maximum size"):
                clipboard.validate_clipboard_text("a" * 17)
            # 10 chars of 'é' = 20 UTF-8 bytes > 16 byte limit
            with self.assertRaisesRegex(ValueError, "20 bytes > 16 bytes"):
                clipboard.validate_clipboard_text("é" * 10)

        # Malformed or negative env values fall back safely to 4 MiB default
        for bad_env in ("not-a-number", "-5"):
            with mock.patch.dict(os.environ, {"COMPUTER_USE_MAX_CLIPBOARD_BYTES": bad_env}):
                self.assertEqual(clipboard.max_clipboard_bytes(), clipboard.DEFAULT_MAX_CLIPBOARD_BYTES)

    def test_all_three_os_clipboard_backends_reject_nul_and_oversized_before_os_calls(self) -> None:
        with mock.patch.dict(os.environ, {"COMPUTER_USE_MAX_CLIPBOARD_BYTES": "12"}):
            # 1. Linux Clipboard
            lin_clip = clipboard.Clipboard.__new__(clipboard.Clipboard)
            lin_clip._backend = "wl-clipboard"
            lin_clip._klipper = None
            with mock.patch.object(clipboard.subprocess, "run") as m_lin_run:
                with self.assertRaisesRegex(ValueError, "NUL"):
                    lin_clip.set_text("a\x00b")
                with self.assertRaisesRegex(ValueError, "exceeds maximum size"):
                    lin_clip.set_text("x" * 20)
                m_lin_run.assert_not_called()

            # 2. Windows WinClipboard
            win_clip = win32_backend.WinClipboard.__new__(win32_backend.WinClipboard)
            win_clip._open = mock.MagicMock()  # type: ignore[method-assign]
            with self.assertRaisesRegex(ValueError, "NUL"):
                win_clip.set_text("a\x00b")
            with self.assertRaisesRegex(ValueError, "exceeds maximum size"):
                win_clip.set_text("x" * 20)
            win_clip._open.assert_not_called()

            # 3. macOS MacClipboard
            mac_clip = macos_backend.MacClipboard.__new__(macos_backend.MacClipboard)
            with mock.patch.object(macos_backend.subprocess, "run") as m_mac_run:
                with self.assertRaisesRegex(ValueError, "NUL"):
                    mac_clip.set_text("a\x00b")
                with self.assertRaisesRegex(ValueError, "exceeds maximum size"):
                    mac_clip.set_text("x" * 20)
                m_mac_run.assert_not_called()

    def test_tool_clipboard_get_truncation_metadata_and_set_validation(self) -> None:
        # Schema exposes max_chars with default 200000
        clip_tool = next(t for t in mcp.TOOLS if t["name"] == "desktop_clipboard")
        self.assertIn("max_chars", clip_tool["inputSchema"]["properties"])
        self.assertEqual(clip_tool["inputSchema"]["properties"]["max_chars"]["default"], 200000)

        # 1. Small clipboard preserves exact single-block plain-text return
        eng, clip, _ = _make_engine("small-text")
        res_small = eng.tool_clipboard({"action": "get"})
        self.assertEqual(len(res_small), 1)
        self.assertEqual(res_small[0]["text"], "small-text")
        self.assertEqual(eng.tool_clipboard({"action": "get", "max_chars": None})[0]["text"], "small-text")

        # 2. Oversized clipboard truncates cleanly and returns structured metadata block
        clip.value = "0123456789" * 50  # 500 chars
        res_trunc = eng.tool_clipboard({"action": "get", "max_chars": 120})
        self.assertEqual(len(res_trunc), 2)
        self.assertEqual(res_trunc[0]["text"], clip.value[:120])
        meta = json.loads(res_trunc[1]["text"])
        self.assertEqual(
            meta,
            {"truncated": True, "returned_chars": 120, "total_chars": 500, "max_chars": 120},
        )

        # Default 200,000 char cap triggers automatically on >200k clipboard
        clip.value = "A" * 200_050
        res_def = eng.tool_clipboard({"action": "get"})
        self.assertEqual(len(res_def), 2)
        self.assertEqual(len(res_def[0]["text"]), 200_000)
        meta_def = json.loads(res_def[1]["text"])
        self.assertTrue(meta_def["truncated"])
        self.assertEqual(meta_def["total_chars"], 200_050)
        self.assertEqual(meta_def["returned_chars"], 200_000)

        # Invalid max_chars raises ValueError
        for bad_mc in (0, -1, True, "abc"):
            with self.assertRaises(ValueError, msg=f"max_chars={bad_mc!r}"):
                eng.tool_clipboard({"action": "get", "max_chars": bad_mc})

        # 3. Failed set (NUL or > max bytes) does NOT cancel pending restore or mutate clipboard
        clip.value = "keep-me"
        t_pending = threading.Timer(10.0, lambda: None)
        t_pending.daemon = True
        t_pending.start()
        eng._clip_restore_timer = t_pending
        eng._clip_saved_orig = "orig-user"
        try:
            with mock.patch.dict(os.environ, {"COMPUTER_USE_MAX_CLIPBOARD_BYTES": "16"}):
                with self.assertRaisesRegex(ValueError, "NUL"):
                    eng.tool_clipboard({"action": "set", "text": "bad\x00clip"})
                with self.assertRaisesRegex(ValueError, "exceeds maximum size"):
                    eng.tool_clipboard({"action": "set", "text": "Z" * 32})
                self.assertEqual(clip.value, "keep-me")
                self.assertEqual(clip.writes, [])
                self.assertIs(eng._clip_restore_timer, t_pending)
                self.assertFalse(t_pending.finished.is_set())
        finally:
            t_pending.cancel()

    def test_paste_mode_type_enforces_clipboard_safety_and_handles_unsafe_prev_clip(self) -> None:
        eng, clip, inp = _make_engine("safe-prev")
        with mock.patch.dict(os.environ, {"COMPUTER_USE_MAX_CLIPBOARD_BYTES": "32"}):
            # Paste-mode and auto-mode NUL/oversized text fail before touching clipboard or sending paste hotkey
            with self.assertRaisesRegex(ValueError, "NUL"):
                eng._type_with_atomic_paste("hi\x00there", None)
            with self.assertRaisesRegex(ValueError, "exceeds maximum size"):
                eng._type_with_atomic_paste("X" * 64, None)
            self.assertEqual(clip.writes, [])
            self.assertEqual(inp.hotkeys, [])

            # tool_act with mode="paste" or mode="auto" (non-ASCII / NUL) reports step error without pasting
            res_err = eng.tool_act({
                "observe": "none",
                "settle": "none",
                "steps": [{"op": "type", "text": "bad\x00text", "mode": "paste"}],
            })
            self.assertIn("0/1 ok", res_err[0]["text"])
            self.assertIn("NUL", res_err[0]["text"])
            self.assertEqual(clip.writes, [])
            self.assertEqual(inp.hotkeys, [])

            # If pre-existing user clipboard exceeds limit or has NUL, pasting valid short text still succeeds safely
            clip.value = "oversized-" + ("Y" * 100)
            method = eng._type_with_atomic_paste("hello world", None)
            self.assertTrue(method.startswith("paste("))
            self.assertEqual(clip.writes, ["hello world"])
            self.assertEqual(len(inp.hotkeys), 1)
            self.assertIsNone(eng._clip_saved_orig)


if __name__ == "__main__":
    unittest.main()
