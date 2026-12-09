"""Comprehensive cross-platform unit tests for DesktopEngine tools and helper paths."""

from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import a11y
import capture
import computer_use_mcp as mcp
import fast_ocr
import uinput_driver


def _make_frame(
    w: int = 320,
    h: int = 200,
    color: tuple[int, int, int, int] = (30, 40, 50, 255),
    *,
    ox: int = 0,
    oy: int = 0,
    scale: float = 1.0,
    backend: str = "synthetic",
) -> capture.Frame:
    arr = np.zeros((h, w, 4), dtype=np.uint8)
    arr[:, :] = color
    return capture.Frame(
        rgba=arr,
        origin_x=ox,
        origin_y=oy,
        width=w,
        height=h,
        scale=scale,
        backend=backend,
        capture_ms=0.5,
    )


def _make_elem(
    ref: int,
    name: str,
    bbox: list[int],
    *,
    role: str = "button",
    value: str = "",
    states: list[str] | None = None,
) -> dict[str, Any]:
    x, y, w, h = bbox
    return {
        "ref": ref,
        "role": role,
        "name": name,
        "value": value,
        "states": list(states or []),
        "bbox": list(bbox),
        "center": [x + w // 2, y + h // 2],
    }


class RecordingWindowManager:
    def __init__(
        self,
        bounds: tuple[int, int, int, int] = (0, 0, 1920, 1080),
        cursor: tuple[int, int] = (500, 400),
        active: dict[str, Any] | None = None,
        windows: list[dict[str, Any]] | None = None,
    ):
        self.backend = "mock-wm"
        self._bounds = bounds
        self._cursor = cursor
        default_win = {
            "id": "win-1",
            "title": "notes.txt - Kate",
            "app": "kate",
            "pid": 1234,
            "x": 100,
            "y": 50,
            "w": 1000,
            "h": 800,
            "active": True,
            "minimized": False,
            "fullscreen": False,
        }
        self._active = default_win if active is None else active
        self._windows = list(windows) if windows is not None else ([self._active] if self._active else [])
        self.controls: list[tuple[str, dict[str, Any]]] = []
        self.launches: list[tuple[Any, dict[str, Any]]] = []
        self.find_calls: list[dict[str, Any]] = []
        self.fail_focus = False

    def virtual_bounds(self) -> tuple[int, int, int, int]:
        return self._bounds

    def screen_size(self) -> tuple[int, int]:
        return self._bounds[2], self._bounds[3]

    def cursor_pos(self) -> tuple[int, int]:
        return self._cursor

    def state(self) -> dict[str, Any]:
        vx, vy, vw, vh = self._bounds
        return {
            "screen": {"x": vx, "y": vy, "w": vw, "h": vh},
            "cursor": {"x": self._cursor[0], "y": self._cursor[1]},
            "windows": list(self._windows),
            "active": self._active,
        }

    def find_window(self, *, window_id=None, app=None, title=None):
        self.find_calls.append({"window_id": window_id, "app": app, "title": title})
        for w in self._windows:
            if window_id is not None and w["id"] == window_id:
                return w
            if app is not None and app.lower() in (w.get("app") or "").lower():
                return w
            if title is not None and title.lower() in (w.get("title") or "").lower():
                return w
        return None

    def control(self, action: str, **kwargs):
        self.controls.append((action, kwargs))
        if action == "focus" and self.fail_focus:
            raise RuntimeError("window not running")
        target = self._active or {"id": "win-0", "app": kwargs.get("app") or "app", "title": kwargs.get("title") or ""}
        return {**target, "action": action}

    def launch(self, command, **kwargs):
        self.launches.append((command, kwargs))
        return {"pid": 9999, "command": command, "window": self._active}


class RecordingCapture(capture.ScreenCapture):
    def __init__(self, frames: list[capture.Frame] | None = None, *, backend: str = "synthetic"):
        self._bus = None
        self._kwin_ss = None
        self._backend = backend
        self._last_thumb = None
        self._last_frame_rect = None
        self._jpeg_needs_rgb = False
        self._tj = capture.TurboJpegEncoder()
        self._frames = list(frames or [_make_frame(320, 200)])
        self._idx = 0
        self.capture_calls: list[dict[str, Any]] = []
        self.encode_calls: list[dict[str, Any]] = []
        self.closed = 0

    def close(self) -> None:
        self.closed += 1
        super().close()

    def capture(self, **kwargs) -> capture.Frame:
        self.capture_calls.append(dict(kwargs))
        f = self._frames[min(self._idx, len(self._frames) - 1)]
        self._idx += 1
        return f

    def encode(self, frame, *, max_width=1280, fmt="jpeg", quality=75, annotations=None, grid=False, cursor=None):
        self.encode_calls.append({
            "frame_rect": (frame.origin_x, frame.origin_y, frame.width, frame.height),
            "max_width": max_width,
            "fmt": fmt,
            "quality": quality,
            "annotations": annotations,
            "grid": grid,
            "cursor": cursor,
        })
        raw = b"\xff\xd8\xff\xe0MOCKJPEG\xff\xd9" if fmt == "jpeg" else b"\x89PNGMOCKIEND"
        return {
            "data_b64": base64.b64encode(raw).decode("ascii"),
            "mime_type": "image/jpeg" if fmt == "jpeg" else "image/png",
            "bytes": len(raw),
            "image_w": min(frame.width, max_width),
            "image_h": frame.height,
            "capture_ms": frame.capture_ms,
            "encode_ms": 0.1,
            "total_ms": frame.capture_ms + 0.1,
        }


class RecordingA11y:
    def __init__(self, elements: list[dict[str, Any]] | None = None, *, available: bool = True, is_diff: bool = False):
        self.available = available
        self._elements = list(elements or [])
        self._ref_map = {e["ref"]: e for e in self._elements}
        self._is_diff = is_diff
        self.actions: list[tuple[int, str | None]] = []
        self.snapshot_calls: list[dict[str, Any]] = []

    def get_ref(self, ref_id: int):
        return self._ref_map.get(int(ref_id))

    def find_by_text(self, query: str):
        q = query.lower()
        for e in self._ref_map.values():
            if q in e["name"].lower():
                return e
        return None

    def do_action(self, ref_id: int, action_name=None):
        self.actions.append((ref_id, action_name))
        return {"ok": True, "ref": ref_id, "action": action_name or "click"}

    def snapshot(self, **kwargs):
        self.snapshot_calls.append(dict(kwargs))
        elems = self._elements
        if kwargs.get("find"):
            q = str(kwargs["find"]).lower()
            elems = [e for e in elems if q in e["name"].lower()]
        return {
            "available": self.available,
            "window_key": kwargs.get("window_id") or "win-1",
            "elements": elems,
            "text_lines": [],
            "formatted": "\n".join(a11y.A11yTree._format_elem(e) for e in elems) or "(empty)",
            "is_diff": self._is_diff,
            "visited": len(elems),
            "elapsed_ms": 0.9,
        }


class RecordingClipboard:
    def __init__(self, initial: str = "initial-clip", backend: str = "mock"):
        self.backend = backend
        self.value = initial
        self.history: list[str] = []

    def get_text(self) -> str:
        return self.value

    def set_text(self, text: str) -> None:
        self.value = text
        self.history.append(text)


class RecordingInput:
    def __init__(self, layout: str = "us"):
        self.backend = "mock-input"
        self.layout = layout
        self._last_pos: tuple[int, int] | None = None
        self.events: list[tuple[str, Any]] = []

    def close(self) -> None:
        pass

    def move(self, x: int, y: int) -> tuple[int, int]:
        self._last_pos = (x, y)
        self.events.append(("move", (x, y)))
        return x, y

    def click(self, x=None, y=None, *, button="left", count=1, modifiers=None):
        if x is not None and y is not None:
            self._last_pos = (x, y)
        self.events.append(("click", (x, y, button, count, modifiers)))
        return (x, y) if x is not None and y is not None else None

    def drag(self, x1, y1, x2, y2, *, button="left", duration_ms=140, steps=14, on_step=None):
        self._last_pos = (x2, y2)
        if on_step:
            on_step(x2, y2)
        self.events.append(("drag", (x1, y1, x2, y2, button)))
        return (x1, y1), (x2, y2)

    def scroll(self, direction="down", clicks=5, *, x=None, y=None):
        self.events.append(("scroll", (direction, clicks, x, y)))

    def hotkey(self, keys, *, count=1):
        self.events.append(("hotkey", (keys, count)))

    def type_keys(self, text, *, key_delay_ms=0):
        self.events.append(("type_keys", text))

    def is_pure_ascii_typable(self, text: str) -> bool:
        return all(uinput_driver.char_to_uinput(ch, layout=self.layout) is not None for ch in text)


class RecordingOverlay:
    def __init__(self):
        self.backend = "mock-overlay"
        self.moves: list[tuple[float, float, str]] = []
        self.clicks: list[tuple[float, float, str, bool]] = []

    def show_move(self, x: float, y: float, label: str = "AI") -> None:
        self.moves.append((x, y, label))

    def show_click(self, x: float, y: float, *, button: str = "left", double: bool = False) -> None:
        self.clicks.append((x, y, button, double))

    def close(self) -> None:
        pass


class RecordingBackground:
    def __init__(self, frames: list[capture.Frame] | None = None):
        self.active = True
        self.size = (1280, 720)
        self._frames = list(frames or [_make_frame(320, 200, (15, 25, 35, 255), backend="mock-bg")])
        self._idx = 0
        self.events: list[tuple[str, Any]] = []
        self.capture_areas: list[Any] = []

    def status(self):
        return {"active": self.active, "backend": "mock-bg", "size": list(self.size)}

    def start(self, width=1920, height=1080):
        self.active = True
        self.size = (width, height)
        self.events.append(("start", (width, height)))
        return self.status()

    def attach(self, **kwargs):
        self.active = True
        self.events.append(("attach", kwargs))
        return {"attached": True, **kwargs, **self.status()}

    def stop(self):
        self.active = False
        self.events.append(("stop", None))
        return {"active": False}

    def launch(self, cmd, **kwargs):
        self.events.append(("launch", (cmd, kwargs)))
        return {"pid": 4242, "command": cmd, **kwargs}

    def capture(self, area=None):
        self.capture_areas.append(area)
        f = self._frames[min(self._idx, len(self._frames) - 1)]
        self._idx += 1
        return f

    def move(self, x, y):
        self.events.append(("move", (x, y)))
        return x, y

    def click(self, x, y, *, button="left", count=1):
        self.events.append(("click", (x, y, button, count)))
        return x, y

    def drag(self, x1, y1, x2, y2, *, button="left", duration_ms=120, steps=10):
        self.events.append(("drag", (x1, y1, x2, y2, button)))
        return (x1, y1), (x2, y2)

    def scroll(self, direction="down", clicks=5, *, x=None, y=None):
        self.events.append(("scroll", (direction, clicks, x, y)))

    def type_text(self, text):
        self.events.append(("type_text", text))

    def hotkey(self, keys, *, count=1):
        self.events.append(("hotkey", (keys, count)))


class RecordingOCR:
    def __init__(self, words: list[dict[str, Any]] | None = None, *, available: bool = True, backend_name: str = "mock-ocr"):
        self.available = available
        self.backend_name = backend_name
        self._words = list(words or [])
        self.scans = 0

    def prewarm(self) -> None:
        pass

    def close(self) -> None:
        pass

    def scan_frame(self, frame, *, min_conf: float = 35.0) -> list[dict[str, Any]]:
        self.scans += 1
        return list(self._words)

    def find_text(self, frame, query: str) -> dict[str, Any] | None:
        return fast_ocr.match_ocr_phrase(self.scan_frame(frame), query)


def _build_engine(
    *,
    bounds: tuple[int, int, int, int] = (0, 0, 1920, 1080),
    cursor: tuple[int, int] = (500, 400),
    active: dict[str, Any] | None = None,
    windows: list[dict[str, Any]] | None = None,
    frames: list[capture.Frame] | None = None,
    bg_frames: list[capture.Frame] | None = None,
    elements: list[dict[str, Any]] | None = None,
    a11y_available: bool = True,
    a11y_diff: bool = False,
    ocr_words: list[dict[str, Any]] | None = None,
    ocr_available: bool = True,
    clip_initial: str = "initial-clip",
):
    wm = RecordingWindowManager(bounds=bounds, cursor=cursor, active=active, windows=windows)
    cap = RecordingCapture(frames=frames)
    ax = RecordingA11y(elements=elements, available=a11y_available, is_diff=a11y_diff)
    clip = RecordingClipboard(initial=clip_initial)
    inp = RecordingInput()
    ov = RecordingOverlay()
    bg = RecordingBackground(frames=bg_frames)
    ocr = RecordingOCR(words=ocr_words, available=ocr_available)
    eng = mcp.DesktopEngine(
        bus=False,
        windows=wm,
        capture=cap,
        a11y=ax,
        clipboard=clip,
        input_driver=inp,
        overlay=ov,
        background=bg,
        ocr=ocr,
    )
    return eng, wm, cap, ax, clip, inp, ov, bg, ocr


class TestDesktopStatusAndClipboard(unittest.TestCase):
    def test_tool_status_linux_windows_and_macos_branches(self):
        elems = [_make_elem(1, "OK", [10, 10, 40, 20])]
        eng, *_ = _build_engine(bounds=(-1920, -200, 3840, 1280), elements=elems)
        eng.last_image_rect = (10, 20, 300, 200)

        # Linux Wayland / X11 / headless session detection
        eng._is_windows = False
        eng._is_macos = False
        with mock.patch.dict(os.environ, {"WAYLAND_DISPLAY": "wayland-0", "XDG_CURRENT_DESKTOP": "KDE"}, clear=False):
            info_wl = json.loads(eng.tool_status({})[0]["text"])
        self.assertEqual(info_wl["session"], "wayland")
        self.assertEqual(info_wl["desktop"], "KDE")
        self.assertEqual(info_wl["screen"], {"x": -1920, "y": -200, "w": 3840, "h": 1280})
        self.assertEqual(info_wl["backends"]["a11y"], "atspi2")
        self.assertEqual(info_wl["backends"]["ocr"], "mock-ocr")
        self.assertEqual(info_wl["cached_refs"], 1)
        self.assertEqual(info_wl["last_image_rect"], [10, 20, 300, 200])

        with mock.patch.dict(os.environ, {"WAYLAND_DISPLAY": "", "DISPLAY": ":0"}, clear=False):
            info_x11 = json.loads(eng.tool_status({})[0]["text"])
        self.assertEqual(info_x11["session"], "x11")

        with mock.patch.dict(os.environ, {"WAYLAND_DISPLAY": "", "DISPLAY": ""}, clear=False):
            info_hl = json.loads(eng.tool_status({})[0]["text"])
        self.assertEqual(info_hl["session"], "headless")

        # Windows branch
        eng._is_windows = True
        eng._is_macos = False
        info_win = json.loads(eng.tool_status({})[0]["text"])
        self.assertEqual(info_win["session"], "windows-win32")
        self.assertEqual(info_win["desktop"], "Windows")
        self.assertEqual(info_win["backends"]["a11y"], "uia-com")
        self.assertIsNone(info_win["uinput_writable"])

        # macOS branch (with mocked mac_ver and unavailable a11y)
        eng._is_windows = False
        eng._is_macos = True
        eng.a11y.available = False
        with mock.patch.object(mcp.platform, "mac_ver", return_value=("15.3", ("", "", ""), "arm64")):
            info_mac = json.loads(eng.tool_status({})[0]["text"])
        self.assertEqual(info_mac["session"], "macos-aqua")
        self.assertEqual(info_mac["desktop"], "macOS 15.3")
        self.assertEqual(info_mac["backends"]["a11y"], "unavailable")
        self.assertIsNone(info_mac["uinput_writable"])

    def test_tool_clipboard_get_set_clear_and_cancel_pending_restore(self):
        eng, _, _, _, clip, *_ = _build_engine(clip_initial="hello-clip")

        # Default action is get
        self.assertEqual(eng.tool_clipboard({})[0]["text"], "hello-clip")
        self.assertEqual(eng.tool_clipboard({"action": "get"})[0]["text"], "hello-clip")

        # Pending async restore must be canceled by explicit set and clear
        t1 = threading.Timer(10.0, lambda: None)
        t1.daemon = True
        t1.start()
        eng._clip_restore_timer = t1
        eng._clip_saved_orig = "stale-orig"
        try:
            res_set = eng.tool_clipboard({"action": "set", "text": "new-value"})[0]["text"]
            self.assertIn("9 chars", res_set)
            self.assertEqual(clip.value, "new-value")
            self.assertIsNone(eng._clip_restore_timer)
            self.assertIsNone(eng._clip_saved_orig)
            self.assertTrue(t1.finished.is_set())
        finally:
            t1.cancel()

        t2 = threading.Timer(10.0, lambda: None)
        t2.daemon = True
        t2.start()
        eng._clip_restore_timer = t2
        eng._clip_saved_orig = "stale-orig-2"
        try:
            res_clear = eng.tool_clipboard({"action": "clear"})[0]["text"]
            self.assertIn("cleared", res_clear)
            self.assertEqual(clip.value, "")
            self.assertIsNone(eng._clip_restore_timer)
            self.assertIsNone(eng._clip_saved_orig)
            self.assertTrue(t2.finished.is_set())
        finally:
            t2.cancel()

        for bad_act in ("paste", 123):
            with self.assertRaisesRegex(ValueError, "Unsupported clipboard action"):
                eng.tool_clipboard({"action": bad_act})


class TestDesktopWindowsAndBackground(unittest.TestCase):
    def test_tool_windows_list_launch_control_and_validation(self):
        wins = [
            {
                "id": f"w-{i}",
                "title": f"Window {i}",
                "app": f"app{i}",
                "pid": 1000 + i,
                "x": i * 10,
                "y": 0,
                "w": 400,
                "h": 300,
                "active": i == 0,
                "minimized": i == 1,
                "fullscreen": i == 2,
            }
            for i in range(22)
        ]
        eng, wm, _, _, _, _, _, bg, _ = _build_engine(active=wins[0], windows=wins)
        eng._is_windows = False
        eng._is_macos = False

        # List formats screen, cursor, active, flags, and truncates past max_windows=20
        txt = eng.tool_windows({})[0]["text"]
        self.assertIn("SCREEN: 1920x1080", txt)
        self.assertIn("WINDOWS (22):", txt)
        self.assertIn("[ACTIVE]", txt)
        self.assertIn("[min]", txt)
        self.assertIn("[fs]", txt)
        self.assertIn("+2 more", txt)
        self.assertEqual(mcp.format_windows_compact([]), "(none)")

        # Launch: foreground Linux, background Linux, missing command
        res_fg = json.loads(eng.tool_windows({"action": "launch", "command": "kate", "wait_app": "kate", "timeout_ms": 2000})[0]["text"])
        self.assertEqual(res_fg["command"], "kate")
        self.assertEqual(wm.launches[-1], ("kate", {"wait_app": "kate", "timeout_ms": 2000}))

        res_bg_linux = json.loads(eng.tool_windows({"action": "launch", "command": "xterm", "background": True, "wait_ms": 250})[0]["text"])
        self.assertEqual(res_bg_linux["command"], "xterm")
        self.assertEqual(bg.events[-1], ("launch", ("xterm", {"wait_ms": 250})))

        with self.assertRaisesRegex(ValueError, "Missing 'command'"):
            eng.tool_windows({"action": "launch"})

        # Launch with background=True on macOS passes background=True and attaches window
        eng._is_macos = True
        eng.last_bg_image_rect = (0, 0, 100, 100)
        eng.tool_windows({"action": "launch", "command": "Safari", "background": True})
        self.assertEqual(wm.launches[-1][1].get("background"), True)
        self.assertIsNone(eng.last_bg_image_rect)
        self.assertEqual(bg.events[-1], ("attach", {"window_id": "w-0"}))

        # Window control actions forward coordinates and reject unknown actions
        for act in ("focus", "minimize", "maximize", "unmaximize", "close", "move_resize"):
            res_ctl = json.loads(
                eng.tool_windows({"action": act, "app": "app0", "x": 10, "y": 20, "w": 600, "h": 400})[0]["text"]
            )
            self.assertEqual(res_ctl["action"], act)
        self.assertEqual(wm.controls[-1][0], "move_resize")
        self.assertEqual(wm.controls[-1][1]["w"], 600)

        for bad_act in ("teleport", 42):
            with self.assertRaisesRegex(ValueError, "Unsupported window action"):
                eng.tool_windows({"action": bad_act})

    def test_tool_background_linux_windows_and_macos_actions(self):
        eng, wm, _, _, _, _, _, bg, _ = _build_engine()

        # Status & stop clear last_bg_image_rect
        st = json.loads(eng.tool_background({})[0]["text"])
        self.assertTrue(st["active"])
        eng.last_bg_image_rect = (0, 0, 800, 600)
        stopped = json.loads(eng.tool_background({"action": "stop"})[0]["text"])
        self.assertFalse(stopped["active"])
        self.assertIsNone(eng.last_bg_image_rect)

        # Linux start (with and without command), launch, errors
        eng._is_windows = False
        eng._is_macos = False
        eng.last_bg_image_rect = (0, 0, 800, 600)
        started = json.loads(
            eng.tool_background({"action": "start", "width": 1600, "height": 900, "command": "calc", "wait_ms": 120})[0]["text"]
        )
        self.assertEqual(started["size"], [1600, 900])
        self.assertEqual(started["launched"]["command"], "calc")
        self.assertIsNone(eng.last_bg_image_rect)

        launched = json.loads(eng.tool_background({"action": "launch", "command": "gedit", "wait_ms": 80})[0]["text"])
        self.assertEqual(launched["command"], "gedit")

        with self.assertRaisesRegex(ValueError, "Missing 'command'"):
            eng.tool_background({"action": "launch"})
        eng.last_bg_image_rect = (0, 0, 800, 600)
        att_linux = json.loads(eng.tool_background({"action": "attach", "app": "gedit"})[0]["text"])
        self.assertTrue(att_linux["attached"])
        self.assertEqual(att_linux["app"], "gedit")
        self.assertIsNone(eng.last_bg_image_rect)
        with self.assertRaisesRegex(ValueError, "Unsupported Linux background action"):
            eng.tool_background({"action": "bogus"})

        # Windows attach, start+command, launch, invalid action
        eng._is_windows = True
        eng._is_macos = False
        eng.last_bg_image_rect = (0, 0, 800, 600)
        att = json.loads(eng.tool_background({"action": "attach", "app": "notepad"})[0]["text"])
        self.assertTrue(att["attached"])
        self.assertEqual(att["app"], "notepad")
        self.assertIsNone(eng.last_bg_image_rect)

        eng.tool_background({"action": "start", "command": "notepad.exe", "wait_app": "notepad"})
        self.assertEqual(wm.launches[-1], ("notepad.exe", {"wait_app": "notepad", "timeout_ms": 4000}))
        self.assertEqual(bg.events[-1], ("attach", {"window_id": "win-1"}))

        res_wl = json.loads(eng.tool_background({"action": "launch", "command": "calc.exe"})[0]["text"])
        self.assertEqual(res_wl["launched"]["command"], "calc.exe")
        with self.assertRaisesRegex(ValueError, "Missing 'command'"):
            eng.tool_background({"action": "launch"})
        with self.assertRaisesRegex(ValueError, "Unsupported Windows background action"):
            eng.tool_background({"action": "bogus"})

        # macOS sets background=True on launch and names macOS in error
        eng._is_windows = False
        eng._is_macos = True
        eng.tool_background({"action": "launch", "command": "TextEdit"})
        self.assertTrue(wm.launches[-1][1]["background"])
        with self.assertRaisesRegex(ValueError, "Unsupported macOS background action"):
            eng.tool_background({"action": "bogus"})


class TestDesktopScreenshotAndObserve(unittest.TestCase):
    def test_tool_screenshot_scopes_formats_diff_and_error_validation(self):
        f1 = _make_frame(320, 200, (20, 20, 20, 255), ox=0, oy=0)
        f2 = _make_frame(320, 200, (20, 20, 20, 255), ox=0, oy=0)
        f3 = _make_frame(320, 200, (20, 20, 20, 255), ox=0, oy=0)
        f3.rgba[40:120, 50:180, :3] = (230, 230, 230)
        full_frame = _make_frame(1920, 1080, (25, 30, 35, 255), ox=-1920, oy=-200)

        elems = [_make_elem(7, "Save", [-1910, -195, 80, 30])]
        eng, wm, cap, ax, _, _, _, bg, _ = _build_engine(
            bounds=(-1920, -200, 3840, 1280),
            frames=[f1, f2, f3, full_frame],
            elements=elems,
        )

        # 1. Default screen JPEG + diff state tracking (first frame has no diff, second is 0%, third > 0%)
        b1 = eng.tool_screenshot({"grid": True, "annotate": True})
        self.assertEqual(len(b1), 2)
        self.assertEqual(b1[1]["mimeType"], "image/jpeg")
        self.assertIn("CURSOR: (500,400)", b1[0]["text"])
        self.assertIn("coord_scope='last_image'", b1[0]["text"])
        self.assertNotIn("DIFF:", b1[0]["text"])
        self.assertEqual(eng.last_image_rect, (0, 0, 320, 200))
        self.assertEqual(len(cap.encode_calls[-1]["annotations"]), 1)

        b2 = eng.tool_screenshot({"cursor": False, "format": "PNG"})
        self.assertEqual(b2[1]["mimeType"], "image/png")
        self.assertNotIn("CURSOR:", b2[0]["text"])
        self.assertIn("DIFF: changed=0.0%", b2[0]["text"])

        b3 = eng.tool_screenshot({"diff_from_last": True})
        self.assertIn("DIFF: changed=", b3[0]["text"])
        self.assertNotIn("DIFF: changed=0.0%", b3[0]["text"])

        # 2. scope="active", scope="window", scope="area", scope="ref" (with negative-origin clamp)
        eng.tool_screenshot({"scope": "active", "diff_from_last": False})
        self.assertEqual(cap.capture_calls[-1]["scope"], "active")
        self.assertEqual(cap.capture_calls[-1]["active_rect"], (100, 50, 1000, 800))

        eng.tool_screenshot({"scope": "window", "app": "kate", "diff_from_last": False})
        self.assertEqual(cap.capture_calls[-1]["scope"], "window")
        self.assertEqual(cap.capture_calls[-1]["window_id"], "win-1")

        with self.assertRaisesRegex(ValueError, "Target window not found"):
            eng.tool_screenshot({"scope": "window", "app": "does-not-exist"})

        eng.tool_screenshot({"scope": "area", "area": [10, 20, 150, 90], "diff_from_last": False})
        self.assertEqual(cap.capture_calls[-1]["scope"], "area")
        self.assertEqual(cap.capture_calls[-1]["area"], (10, 20, 150, 90))

        eng.tool_screenshot({"scope": "ref", "ref": 7, "pad": 40, "diff_from_last": False})
        self.assertEqual(cap.capture_calls[-1]["scope"], "area")
        # Clamped cleanly to virtual bounds left=-1920, top=-200
        self.assertEqual(cap.capture_calls[-1]["area"], (-1920, -200, 130, 75))

        # 3. Background screenshot updates last_bg_image_rect, validates area
        eng.last_image_rect = (1, 2, 3, 4)
        b_bg = eng.tool_screenshot({"background": True, "area": [5, 6, 100, 80], "grid": True, "diff_from_last": False})
        self.assertIn("BG_SCREENSHOT", b_bg[0]["text"])
        self.assertIn("coord_scope='last_image'", b_bg[0]["text"])
        self.assertEqual(bg.capture_areas[-1], (5, 6, 100, 80))
        self.assertEqual(eng.last_bg_image_rect, (0, 0, 320, 200))
        self.assertEqual(eng.last_image_rect, (1, 2, 3, 4))

        # 4. Invalid scope, format, ref, and malformed area arguments raise ValueError
        with self.assertRaisesRegex(ValueError, "Unsupported screenshot scope"):
            eng.tool_screenshot({"scope": "monitor"})
        with self.assertRaisesRegex(ValueError, "Unsupported screenshot format"):
            eng.tool_screenshot({"format": "bmp"})
        with self.assertRaisesRegex(ValueError, "requires ref"):
            eng.tool_screenshot({"scope": "ref"})
        with self.assertRaisesRegex(ValueError, "Unknown ref"):
            eng.tool_screenshot({"scope": "ref", "ref": 999})
        for bad_area in (None, [1, 2, 3], 123, "1234", {"x": 0, "y": 0, "w": 10, "h": 10}, [0, 0, 0, 50], [0, 0, 50, -1]):
            with self.assertRaises(ValueError, msg=f"bad_area={bad_area!r}"):
                eng.tool_screenshot({"scope": "area", "area": bad_area})
        with self.assertRaises(ValueError):
            eng.tool_screenshot({"background": True, "area": "1234"})

    def test_tool_observe_modes_fallback_and_validation(self):
        rich_elems = [_make_elem(i, f"Btn{i}", [10 * i, 10, 40, 20]) for i in range(1, 7)]
        many_words = [
            {"text": w, "x": 20 + i * 70, "y": 40, "w": 55, "h": 18, "conf": 95.0}
            for i, w in enumerate(("Settings", "Profile", "Billing", "Security", "Logout"))
        ]
        few_words = [{"text": "Icon", "x": 20, "y": 40, "w": 40, "h": 18, "conf": 95.0}]

        # 1. background=True delegates to background screenshot
        eng_bg, *_ = _build_engine()
        obs_bg = eng_bg.tool_observe({"background": True})
        self.assertEqual(len(obs_bg), 2)
        self.assertIn("BG_SCREENSHOT", obs_bg[0]["text"])

        # 2. mode="windows" skips AX & capture
        eng_w, _, cap_w, ax_w, *_ = _build_engine(elements=rich_elems)
        obs_w = eng_w.tool_observe({"mode": "windows"})
        self.assertEqual(len(obs_w), 1)
        self.assertIn("WINDOWS (1):", obs_w[0]["text"])
        self.assertEqual(ax_w.snapshot_calls, [])
        self.assertEqual(cap_w.capture_calls, [])

        # 3. mode="ax" with is_diff=True and find filter
        eng_ax, _, cap_ax, ax_ax, *_ = _build_engine(elements=rich_elems, a11y_diff=True)
        obs_ax = eng_ax.tool_observe({"mode": "ax", "find": "Btn3", "max_elements": 25, "diff": True})
        self.assertEqual(len(obs_ax), 1)
        self.assertIn("AX_DIFF", obs_ax[0]["text"])
        self.assertIn("Btn3", obs_ax[0]["text"])
        self.assertNotIn("Btn1", obs_ax[0]["text"])
        self.assertEqual(cap_ax.capture_calls, [])

        # 4. mode="ocr" with find filter
        eng_ocr, _, _, _, _, _, _, _, ocr_rec = _build_engine(ocr_words=many_words)
        obs_ocr = eng_ocr.tool_observe({"mode": "ocr", "find": "sec"})
        self.assertEqual(len(obs_ocr), 1)
        self.assertIn("OCR_TEXT (1 words", obs_ocr[0]["text"])
        self.assertIn("Security", obs_ocr[0]["text"])
        self.assertNotIn("Billing", obs_ocr[0]["text"])

        # 5. mode="vision" attaches screenshot even with rich AX, and scope="active" passes active_rect
        eng_v, _, cap_v, *_ = _build_engine(elements=rich_elems)
        obs_v = eng_v.tool_observe({"mode": "vision", "scope": "active", "grid": True, "annotate": False})
        self.assertEqual(len(obs_v), 2)
        self.assertIn("VISUAL:", obs_v[0]["text"])
        self.assertEqual(cap_v.capture_calls[-1]["scope"], "active")
        self.assertEqual(cap_v.capture_calls[-1]["active_rect"], (100, 50, 1000, 800))

        # 6. mode="hybrid" with rich AX skips OCR and skips image
        eng_hr, _, cap_hr, _, _, _, _, _, ocr_hr = _build_engine(elements=rich_elems, ocr_words=many_words)
        obs_hr = eng_hr.tool_observe({"mode": "hybrid"})
        self.assertEqual(len(obs_hr), 1)
        self.assertEqual(ocr_hr.scans, 0)
        self.assertEqual(cap_hr.capture_calls, [])

        # 7. mode="hybrid" sparse AX + >=5 OCR words -> inline OCR_TEXT + SCREENSHOT_PATH, zero image block
        eng_hs, *_ = _build_engine(elements=[], ocr_words=many_words)
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(mcp.tempfile, "gettempdir", return_value=td):
                obs_hs = eng_hs.tool_observe({"mode": "hybrid"})
            self.assertEqual(len(obs_hs), 1)
            self.assertIn("OCR_TEXT (5 words", obs_hs[0]["text"])
            self.assertIn("SCREENSHOT_PATH:", obs_hs[0]["text"])

        # 8. mode="hybrid" sparse AX + <5 OCR words -> automatic screenshot fallback (2 blocks)
        eng_icon, *_ = _build_engine(elements=[], ocr_words=few_words)
        obs_icon = eng_icon.tool_observe({"mode": "hybrid"})
        self.assertEqual(len(obs_icon), 2)
        self.assertEqual(obs_icon[1]["type"], "image")

        # 9. screenshot="false" suppresses image fallback even when OCR unavailable
        eng_no_ss, *_ = _build_engine(elements=[], ocr_available=False)
        obs_no_ss = eng_no_ss.tool_observe({"mode": "hybrid", "screenshot": "false"})
        self.assertEqual(len(obs_no_ss), 1)

        # 10. Invalid mode / scope raise ValueError
        with self.assertRaisesRegex(ValueError, "Unsupported observe mode"):
            eng_hr.tool_observe({"mode": "invalid"})
        with self.assertRaisesRegex(ValueError, "Unsupported observe scope"):
            eng_hr.tool_observe({"scope": "monitor"})


class TestDesktopActAndCoordResolution(unittest.TestCase):
    def test_resolve_point_and_scope_rects(self):
        elems = [_make_elem(3, "Run", [200, 100, 60, 24])]
        eng, wm, _, _, _, _, _, bg, _ = _build_engine(bounds=(-1920, -200, 3840, 1280), elements=elems)
        active = wm._active

        # ref + offset_x / offset_y
        self.assertEqual(eng.resolve_point({"op": "click", "ref": 3, "offset_x": 10, "offset_y": -2}), (240, 110))
        with self.assertRaisesRegex(ValueError, "Unknown or stale ref"):
            eng.resolve_point({"op": "click", "ref": 99})

        # Out-of-bounds x/y clamped to virtual bounds on foreground, unclamped on background
        self.assertEqual(eng.resolve_point({"op": "click", "x": -9999, "y": 9999}), (-1920, 1079))
        self.assertEqual(eng.resolve_point({"op": "click", "x": -50, "y": 2000}, background=True), (-50, 2000))

        # nx/ny across screen, active, last_image, and background scopes
        self.assertEqual(
            eng.resolve_point({"op": "click", "nx": 0, "ny": 0, "coord_scope": "screen"}, active_win=active),
            (-1920, -200),
        )
        self.assertEqual(
            eng.resolve_point({"op": "click", "nx": 500, "ny": 500, "coord_scope": "active"}, active_win=active),
            (600, 450),
        )
        eng.last_image_rect = (300, 400, 201, 101)
        self.assertEqual(
            eng.resolve_point({"op": "click", "nx": 500, "ny": 500, "coord_scope": "last_image"}),
            (400, 450),
        )
        eng.last_bg_image_rect = (10, 20, 201, 101)
        self.assertEqual(eng.resolve_point({"op": "click", "nx": 500, "ny": 500}, background=True), (110, 70))
        eng.last_bg_image_rect = None
        eng._is_windows = False
        eng._is_macos = False
        bg.size = (1001, 501)
        self.assertEqual(eng.resolve_point({"op": "click", "nx": 500, "ny": 500}, background=True), (500, 250))
        eng._is_windows = True
        bg.window_rect = lambda: (20, 40, 201, 101)
        self.assertEqual(eng.resolve_point({"op": "click", "nx": 500, "ny": 500}, background=True), (120, 90))

        # Missing target raises when required=True, returns None when required=False
        self.assertIsNone(eng.resolve_point({"op": "scroll"}, required=False))
        with self.assertRaisesRegex(ValueError, "Missing target"):
            eng.resolve_point({"op": "move"}, required=True)

    def test_tool_act_validation_shorthand_continue_on_error_and_ops(self):
        elems = [_make_elem(4, "Apply", [100, 100, 60, 24])]
        f_before = _make_frame(400, 300, (20, 20, 20, 255))
        f_after = _make_frame(400, 300, (20, 20, 20, 255))
        f_after.rgba[80:160, 120:220, :3] = (230, 230, 230)
        eng, wm, cap, ax, _, inp, _, bg, _ = _build_engine(elements=elems, frames=[f_before, f_after])

        # Missing steps / empty steps / invalid observe
        with self.assertRaisesRegex(ValueError, "Provide 'steps'"):
            eng.tool_act({})
        with self.assertRaisesRegex(ValueError, "non-empty list"):
            eng.tool_act({"steps": []})
        with self.assertRaisesRegex(ValueError, "non-empty list"):
            eng.tool_act({"steps": "click"})
        with self.assertRaisesRegex(ValueError, "Unsupported observe mode"):
            eng.tool_act({"op": "wait", "ms": 0, "observe": "bad"})

        # Single-step shorthand with op and action
        b_short = eng.tool_act({"op": "wait", "ms": 0, "observe": "none", "settle": "none"})
        self.assertIn("1/1 ok", b_short[0]["text"])
        b_alias = eng.tool_act({"action": "key", "keys": "enter", "observe": "none", "settle": "none"})
        self.assertIn("1/1 ok", b_alias[0]["text"])
        self.assertIn(("hotkey", ("enter", 1)), inp.events)

        # Non-dict step and non-string op fail gracefully without crashing
        b_nondict = eng.tool_act({"steps": ["not-an-object"], "observe": "none", "settle": "none"})
        self.assertIn("0/1 ok", b_nondict[0]["text"])
        self.assertIn("Step must be an object", b_nondict[0]["text"])

        b_badop = eng.tool_act({"steps": [{"op": 123}], "observe": "none", "settle": "none"})
        self.assertIn("0/1 ok", b_badop[0]["text"])
        self.assertIn("Unknown desktop_act op", b_badop[0]["text"])

        # continue_on_error=True runs subsequent steps after error; default stops early
        b_stop = eng.tool_act({
            "observe": "none",
            "settle": "none",
            "steps": [{"op": "ax_action"}, {"op": "wait", "ms": 0}],
        })
        self.assertIn("0/2 ok", b_stop[0]["text"])
        b_cont = eng.tool_act({
            "observe": "none",
            "settle": "none",
            "steps": [{"op": "ax_action", "continue_on_error": True}, {"op": "wait", "ms": 0}],
        })
        self.assertIn("1/2 ok", b_cont[0]["text"])

        # Foreground ops: move, drag, scroll, ax_action, focus, window, launch, wait(app), screenshot, crop_changed
        b_ops = eng.tool_act({
            "observe": "none",
            "settle": "none",
            "steps": [
                {"op": "hover", "x": 120, "y": 130, "smooth": False},
                {"op": "drag", "from_x": 10, "from_y": 20, "to_x": 80, "to_y": 90, "smooth": False},
                {"op": "scroll", "direction": "up", "amount": 3, "x": 150, "y": 160, "smooth": False},
                {"op": "ax_action", "ref": 4, "action_name": "press"},
                {"op": "focus", "app": "kate"},
                {"op": "window", "window_action": "maximize", "app": "kate"},
                {"op": "launch", "command": "kate"},
                {"op": "wait", "app": "kate", "timeout_ms": 0},
                {"op": "screenshot", "diff_from_last": False},
            ],
        })
        self.assertIn("9/9 ok", b_ops[0]["text"])
        self.assertEqual(len(b_ops), 2)
        self.assertEqual(b_ops[1]["type"], "image")
        self.assertEqual(ax.actions[-1], (4, "press"))
        self.assertEqual(wm.controls[-1][0], "maximize")

        # open_url falls back to launch when focus fails
        wm.fail_focus = True
        b_url = eng.tool_act({
            "observe": "none",
            "settle": "none",
            "steps": [{"op": "open_url", "app": "brave", "url": "https://example.com"}],
        })
        self.assertIn("1/1 ok", b_url[0]["text"])
        self.assertEqual(wm.launches[-1][0], "brave")
        wm.fail_focus = False

        # observe="crop_changed" diffs before/after frames and crops screenshot to changed region
        eng_crop, _, cap_crop, *_ = _build_engine(frames=[f_before, f_after])
        b_crop = eng_crop.tool_act({
            "observe": "crop_changed",
            "settle": "none",
            "steps": [{"op": "key", "keys": "enter"}],
        })
        self.assertEqual(len(b_crop), 2)
        self.assertIn("PIXEL_DIFF: changed=", b_crop[0]["text"])
        _, _, cw, ch = cap_crop.encode_calls[-1]["frame_rect"]
        self.assertLess(cw, 400)
        self.assertLess(ch, 300)

        # Invalid op parameters report clean step errors
        bad_steps = [
            ({"op": "window", "window_action": "bogus"}, "Unsupported window action"),
            ({"op": "key"}, "Missing 'keys'"),
            ({"op": "keys", "sequence": []}, "non-empty 'sequence'"),
            ({"op": "launch"}, "Missing 'command'"),
            ({"op": "open_url"}, "requires 'url'"),
            ({"op": "wait_and_click"}, "requires 'text'"),
            ({"op": "wait", "change": True, "area": [1, 2]}, "4-element list"),
        ]
        for step, expected_msg in bad_steps:
            res = eng.tool_act({"observe": "none", "settle": "none", "steps": [step]})
            self.assertIn("0/1 ok", res[0]["text"], msg=f"step={step!r}")
            self.assertIn(expected_msg, res[0]["text"], msg=f"step={step!r}")

        # Background ops validation & extra screenshot block
        b_bg_ops = eng.tool_act({
            "background": True,
            "observe": "none",
            "settle": "none",
            "steps": [
                {"op": "move", "x": 40, "y": 50},
                {"op": "drag", "from_x": 10, "from_y": 10, "to_x": 90, "to_y": 90},
                {"op": "scroll", "direction": "down", "clicks": 2, "x": 50, "y": 50},
                {"op": "keys", "sequence": ["ctrl+a", "ctrl+c"], "delay_ms": 0},
                {"op": "screenshot", "diff_from_last": False},
            ],
        })
        self.assertIn("5/5 ok", b_bg_ops[0]["text"])
        self.assertEqual(len(b_bg_ops), 2)
        self.assertEqual(b_bg_ops[1]["type"], "image")

        for bg_step, expected_msg in (
            ({"op": "key"}, "Missing 'keys'"),
            ({"op": "keys", "sequence": []}, "non-empty 'sequence'"),
            ({"op": "launch"}, "Missing 'command'"),
            ({"op": "wait_and_click"}, "requires 'text'"),
            ({"op": "unsupported_bg"}, "Unsupported background op"),
        ):
            res_bg = eng.tool_act({"background": True, "observe": "none", "settle": "none", "steps": [bg_step]})
            self.assertIn("0/1 ok", res_bg[0]["text"], msg=f"bg_step={bg_step!r}")
            self.assertIn(expected_msg, res_bg[0]["text"], msg=f"bg_step={bg_step!r}")

    def test_tool_act_ocr_recaptures_disjoint_active_window_and_hidpi_crop_floor_ceil(self):
        # 1. When obs_frame covers window A (0, 0, 800, 600) and focus moves to window B
        #    (1000, 100, 500, 400) outside obs_frame, tool_act must recapture window B
        #    instead of cropping obs_frame to a 1px sliver.
        win_a = {
            "id": "win-a", "title": "App A", "app": "appa", "pid": 100,
            "x": 0, "y": 0, "w": 800, "h": 600,
            "active": True, "minimized": False, "fullscreen": False,
        }
        win_b = {
            "id": "win-b", "title": "App B", "app": "appb", "pid": 200,
            "x": 1000, "y": 100, "w": 500, "h": 400,
            "active": True, "minimized": False, "fullscreen": False,
        }
        f_before = _make_frame(800, 600, (10, 10, 10, 255), ox=0, oy=0)
        f_after_stale = _make_frame(800, 600, (20, 20, 20, 255), ox=0, oy=0)
        f_recap_b = _make_frame(500, 400, (30, 30, 30, 255), ox=1000, oy=100)

        ocr_words = [{"text": "DialogOK", "x": 1120, "y": 240, "w": 80, "h": 20, "conf": 96.0}]
        eng, wm, cap, _, _, _, _, _, ocr = _build_engine(
            active=win_a,
            windows=[win_a, win_b],
            frames=[f_before, f_after_stale, f_recap_b],
            elements=[],
            ocr_words=ocr_words,
        )
        scanned_frames: list[capture.Frame] = []
        orig_scan = ocr.scan_frame

        def _capture_scan(frame, *, min_conf: float = 35.0):
            scanned_frames.append(frame)
            return orig_scan(frame, min_conf=min_conf)

        ocr.scan_frame = _capture_scan

        orig_control = wm.control

        def _focus_switches_to_b(action, **kwargs):
            wm._active = win_b
            return orig_control(action, **kwargs)

        wm.control = _focus_switches_to_b

        res = eng.tool_act({
            "observe": "ocr",
            "verify_change": True,
            "settle": "none",
            "steps": [{"op": "focus", "app": "appb"}],
        })
        self.assertIn("DialogOK", res[0]["text"])
        self.assertEqual(cap.capture_calls[-1]["scope"], "area")
        self.assertEqual(cap.capture_calls[-1]["area"], (1000, 100, 500, 400))
        self.assertEqual(len(scanned_frames), 1)
        self.assertEqual(
            (scanned_frames[0].origin_x, scanned_frames[0].origin_y, scanned_frames[0].width, scanned_frames[0].height),
            (1000, 100, 500, 400),
        )

        # 2. When active_after IS contained inside a larger obs_frame, it crops in-memory without recapturing
        f_full_before = _make_frame(1920, 1080, (10, 10, 10, 255), ox=0, oy=0)
        f_full_after = _make_frame(1920, 1080, (20, 20, 20, 255), ox=0, oy=0)
        eng2, _, cap2, _, _, _, _, _, ocr2 = _build_engine(
            active=win_b,
            windows=[win_b],
            frames=[f_full_before, f_full_after],
            elements=[],
            ocr_words=ocr_words,
        )
        scanned2: list[capture.Frame] = []
        orig_scan2 = ocr2.scan_frame
        ocr2.scan_frame = lambda fr, **kw: (scanned2.append(fr) or orig_scan2(fr, **kw))
        eng2.tool_act({
            "observe": "ocr",
            "verify_change": True,
            "settle": "none",
            "steps": [{"op": "key", "keys": "enter"}],
        })
        self.assertEqual(len(cap2.capture_calls), 2)
        self.assertEqual(
            (scanned2[0].origin_x, scanned2[0].origin_y, scanned2[0].width, scanned2[0].height),
            (1000, 100, 500, 400),
        )

        # 3. _crop_frame_logical uses floor/ceil at fractional HiDPI scale (1.5x) without clipping edges
        hi_frame = _make_frame(600, 450, (40, 50, 60, 255), ox=0, oy=0, scale=1.5)
        # Mark exact physical boundaries: floor(11*1.5)=16 .. ceil(32*1.5)=48, floor(13*1.5)=19 .. ceil(32*1.5)=48
        hi_frame.rgba[19, 16, :3] = (201, 102, 53)
        hi_frame.rgba[47, 47, :3] = (77, 88, 99)
        cropped = mcp.DesktopEngine._crop_frame_logical(hi_frame, (11, 13, 21, 19), pad=0)
        self.assertEqual((cropped.width, cropped.height, cropped.scale), (32, 29, 1.5))
        self.assertEqual((cropped.origin_x, cropped.origin_y), (11, 13))
        self.assertEqual(tuple(int(v) for v in cropped.rgba[0, 0, :3]), (201, 102, 53))
        self.assertEqual(tuple(int(v) for v in cropped.rgba[-1, -1, :3]), (77, 88, 99))

        # 4. observe="crop_changed" delegates to _crop_frame_logical on HiDPI frames cleanly
        hi_before = _make_frame(600, 450, (20, 20, 20, 255), ox=0, oy=0, scale=1.5)
        hi_after = _make_frame(600, 450, (20, 20, 20, 255), ox=0, oy=0, scale=1.5)
        hi_after.rgba[150:210, 180:270, :3] = (240, 240, 240)
        eng_hi, _, cap_hi, *_ = _build_engine(frames=[hi_before, hi_after])
        res_hi = eng_hi.tool_act({
            "observe": "crop_changed",
            "settle": "none",
            "steps": [{"op": "key", "keys": "enter"}],
        })
        self.assertEqual(len(res_hi), 2)
        ox, oy, cw, ch = cap_hi.encode_calls[-1]["frame_rect"]
        self.assertGreater(ox, 0)
        self.assertGreater(oy, 0)
        self.assertLess(cw, 600)
        self.assertLess(ch, 450)


class TestLifecycleHotReloadAndCleanup(unittest.TestCase):
    def test_hot_reload_syntax_error_preserves_live_engine_and_mtimes(self):
        import importlib.util
        import types

        with tempfile.TemporaryDirectory() as td:
            sample = Path(td) / "sample_mod.py"
            sample.write_text("VALUE = 1\n", encoding="utf-8")

            shutdown_calls = 0

            class _FakeEngine:
                def shutdown(self) -> None:
                    nonlocal shutdown_calls
                    shutdown_calls += 1

            srv = mcp.MCPServer.__new__(mcp.MCPServer)
            srv.engine = _FakeEngine()

            with mock.patch.object(mcp, "_SCRIPT_DIR", td):
                mtimes_ok = mcp.MCPServer._script_mtimes()
                # Write transient invalid syntax with a bumped mtime
                sample.write_text("def broken(:\n", encoding="utf-8")
                bumped_ns = mtimes_ok["sample_mod.py"] + 1_000_000_000
                os.utime(sample, ns=(bumped_ns, bumped_ns))

                ret_srv, ret_mtimes = srv._maybe_hot_reload(mtimes_ok)
                self.assertIs(ret_srv, srv)
                self.assertEqual(ret_mtimes, mtimes_ok)
                self.assertEqual(shutdown_calls, 0)

                # Once the file is saved cleanly again, pre-validation passes and reload proceeds
                sample.write_text("VALUE = 2\n", encoding="utf-8")
                fixed_ns = bumped_ns + 1_000_000_000
                os.utime(sample, ns=(fixed_ns, fixed_ns))
                new_srv_sentinel = object()

                class _FakeLoader:
                    @staticmethod
                    def exec_module(mod):
                        mod.MCPServer = lambda: new_srv_sentinel

                fake_spec = types.SimpleNamespace(name="computer_use_mcp_live", loader=_FakeLoader())
                with (
                    mock.patch.object(importlib, "reload", side_effect=lambda m: m),
                    mock.patch.object(importlib.util, "spec_from_file_location", return_value=fake_spec),
                    mock.patch.object(importlib.util, "module_from_spec", return_value=types.ModuleType("computer_use_mcp_live")),
                ):
                    reloaded_srv, reloaded_mtimes = srv._maybe_hot_reload(ret_mtimes)

                self.assertIs(reloaded_srv, new_srv_sentinel)
                self.assertEqual(shutdown_calls, 1)
                self.assertEqual(reloaded_mtimes["sample_mod.py"], fixed_ns)

    def test_shutdown_closes_capture_and_unlinks_pid_scoped_quick_screenshot(self):
        frame = _make_frame(320, 200, (30, 40, 50, 255))
        eng, _, cap, *_ = _build_engine(frames=[frame])
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(mcp.tempfile, "gettempdir", return_value=td):
                saved = eng._save_quick_screenshot(frame, cursor_pos=(50, 60))
                self.assertIsNotNone(saved)
                dst, scope_tag = saved
                self.assertEqual(scope_tag, "last_image")
                self.assertIn(f"-{os.getpid()}.jpg", os.path.basename(dst))
                self.assertTrue(os.path.isfile(dst))
                self.assertEqual(eng._quick_screenshot_path, dst)

                # On POSIX with O_NOFOLLOW, a symlink at the temp path must not overwrite its target
                if hasattr(os, "O_NOFOLLOW") and hasattr(os, "symlink"):
                    victim = os.path.join(td, "victim.txt")
                    Path(victim).write_text("keep-me", encoding="utf-8")
                    os.symlink(victim, f"{dst}.tmp")
                    self.assertIsNone(eng._save_quick_screenshot(frame, cursor_pos=(50, 60)))
                    self.assertEqual(Path(victim).read_text(encoding="utf-8"), "keep-me")
                    os.unlink(f"{dst}.tmp")

                eng.shutdown()
                self.assertEqual(cap.closed, 1)
                self.assertIsNone(eng._quick_screenshot_path)
                self.assertFalse(os.path.exists(dst))
                # Idempotent second shutdown does not fail
                eng.shutdown()

    def test_weak_atexit_allows_gc_unregisters_on_close_and_capture_close_idempotent(self):
        import gc
        import weakref

        import cursor_overlay
        import linux_bg
        import macos_backend
        import win32_backend

        # 1. Verify weakref atexit never pins instances and unregisters cleanly on close()/stop()
        cases = [
            (a11y, lambda: a11y.A11yTree(), "close"),
            (cursor_overlay, lambda: cursor_overlay.CursorOverlay(), "close"),
            (uinput_driver, lambda: uinput_driver.InputDriver(lambda: (1920, 1080)), "close"),
            (linux_bg, lambda: linux_bg.LinuxBackgroundSession(), "stop"),
            (fast_ocr, lambda: fast_ocr.FastOCR(workers=1), "close"),
        ]
        for mod, factory, close_name in cases:
            registered: list[Any] = []
            unregistered: list[Any] = []
            with (
                mock.patch.object(mod.atexit, "register", side_effect=registered.append),
                mock.patch.object(mod.atexit, "unregister", side_effect=unregistered.append),
            ):
                # Check GC is not pinned by atexit registration
                obj_gc = factory()
                wref = weakref.ref(obj_gc)
                self.assertEqual(len(registered), 1, msg=f"{mod.__name__} did not register atexit")
                del obj_gc
                gc.collect()
                self.assertIsNone(wref(), msg=f"{mod.__name__} was pinned by strong atexit ref")
                # Invoking dead weak callback is a safe no-op
                registered[0]()

                # Check close()/stop() unregisters the exact callback idempotently
                obj_cl = factory()
                self.assertEqual(len(registered), 2)
                cb = registered[1]
                getattr(obj_cl, close_name)()
                getattr(obj_cl, close_name)()
                self.assertEqual(unregistered, [cb], msg=f"{mod.__name__}.{close_name} did not unregister once")

        # 2. TurboJpegEncoder registers via weakref and unregisters on close()
        destroyed: list[int] = []

        class _FakeTJLib:
            def __init__(self):
                self.tjInitCompress = mock.Mock(return_value=0xBEEF)
                self.tjCompress2 = mock.Mock()
                self.tjFree = mock.Mock()
                self.tjDestroy = mock.Mock(side_effect=lambda h: destroyed.append(h))

        tj_reg: list[Any] = []
        tj_unreg: list[Any] = []
        with (
            mock.patch.object(capture.ctypes.util, "find_library", return_value="libturbojpeg.so"),
            mock.patch.object(capture.ctypes, "CDLL", return_value=_FakeTJLib()),
            mock.patch.object(capture.atexit, "register", side_effect=tj_reg.append),
            mock.patch.object(capture.atexit, "unregister", side_effect=tj_unreg.append),
        ):
            enc_gc = capture.TurboJpegEncoder()
            w_tj = weakref.ref(enc_gc)
            self.assertTrue(enc_gc.available)
            del enc_gc
            gc.collect()
            self.assertIsNone(w_tj())
            tj_reg[0]()

            enc_cl = capture.TurboJpegEncoder()
            cb_tj = tj_reg[1]
            enc_cl.close()
            enc_cl.close()
            self.assertFalse(enc_cl.available)
            self.assertEqual(destroyed, [0xBEEF])
            self.assertEqual(tj_unreg, [cb_tj])

        # 3. ScreenCapture.close(), WinScreenCapture.close(), and MacScreenCapture.close() release resources
        sc = capture.ScreenCapture.__new__(capture.ScreenCapture)
        sc._tj = mock.MagicMock()
        sc._last_thumb = np.zeros((2, 2, 3), dtype=np.uint8)
        sc._last_frame_rect = (0, 0, 10, 10, 1.0)
        sc._kwin_ss = object()
        sc.close()
        sc._tj.close.assert_called_once()
        self.assertIsNone(sc._last_thumb)
        self.assertIsNone(sc._kwin_ss)

        wsc = win32_backend.WinScreenCapture.__new__(win32_backend.WinScreenCapture)
        wsc._tj = mock.MagicMock()
        wsc._gdiplus = mock.MagicMock()
        wsc._gdip_token = win32_backend._ULONG_PTR(42)
        wsc._atexit_cb = lambda: None
        wsc._last_thumb = np.zeros((2, 2, 3), dtype=np.uint8)
        wsc._last_frame_rect = (0, 0, 10, 10, 1.0)
        with mock.patch.object(win32_backend.atexit, "unregister") as mock_win_unreg:
            wsc.close()
            wsc.close()
        wsc._gdiplus.GdiplusShutdown.assert_called_once()
        mock_win_unreg.assert_called_once()
        self.assertEqual(wsc._gdip_token.value, 0)
        self.assertEqual(wsc._tj.close.call_count, 2)
        self.assertIsNone(wsc._last_thumb)

        msc = macos_backend.MacScreenCapture.__new__(macos_backend.MacScreenCapture)
        msc._turbo = mock.MagicMock()
        msc._last_thumb = np.zeros((2, 2, 3), dtype=np.uint8)
        msc._last_frame_rect = (0, 0, 10, 10, 1.0)
        msc.close()
        msc._turbo.close.assert_called_once()
        self.assertIsNone(msc._last_thumb)

    def test_status_exposes_keyboard_layout_and_ocr_tessdata_fast(self):
        eng, _, _, _, _, inp, _, _, ocr = _build_engine()
        inp.layout = "gb"
        ocr.tessdata_fast = True
        st1 = json.loads(eng.tool_status({})[0]["text"])
        self.assertEqual(st1["keyboard_layout"], "gb")
        self.assertTrue(st1["ocr_tessdata_fast"])

        inp.layout = "us"
        ocr.tessdata_fast = False
        st2 = json.loads(eng.tool_status({})[0]["text"])
        self.assertEqual(st2["keyboard_layout"], "us")
        self.assertFalse(st2["ocr_tessdata_fast"])

        # FastOCR.tessdata_fast property and clear_cache() behavior
        focr = fast_ocr.FastOCR(workers=1)
        try:
            with mock.patch.object(focr, "_find_lib", return_value=None):
                self.assertFalse(focr.tessdata_fast)
            with (
                mock.patch.object(focr, "_find_lib", return_value="libtesseract.so.5"),
                mock.patch.object(focr, "_find_tessdata_dir", return_value=b"/tmp/tessdata"),
            ):
                self.assertTrue(focr.tessdata_fast)
            with (
                mock.patch.object(focr, "_find_lib", return_value="libtesseract.so.5"),
                mock.patch.object(focr, "_find_tessdata_dir", return_value=None),
            ):
                self.assertFalse(focr.tessdata_fast)
            focr._init_done = True
            focr._available = True
            focr._tessdata_fast = True
            self.assertTrue(focr.tessdata_fast)
            focr._cache_fp = b"1234"
            focr._cache_rect = (0, 0, 10, 10, 1.0, 35.0)
            focr._cache_words = [{"text": "Hi"}]
            focr.clear_cache()
            self.assertIsNone(focr._cache_fp)
            self.assertIsNone(focr._cache_rect)
            self.assertEqual(focr._cache_words, [])
        finally:
            focr.close()

    def test_null_json_argument_coercion_across_mcp_tools(self):
        # 1. Direct helper behavior (None -> default, valid values, strict rejection of invalid non-nulls)
        self.assertEqual(mcp._opt_int(None, 896), 896)
        self.assertEqual(mcp._opt_int(0, 896), 0)
        self.assertEqual(mcp._opt_int("640", 896), 640)
        for bad_int in (True, False, "abc", [1]):
            with self.assertRaises(ValueError, msg=f"bad_int={bad_int!r}"):
                mcp._opt_int(bad_int, 10)

        self.assertEqual(mcp._opt_float(None, 0.15), 0.15)
        self.assertEqual(mcp._opt_float(0.0, 0.15), 0.0)
        self.assertEqual(mcp._opt_float("2.5", 0.15), 2.5)
        for bad_float in (True, False, "nan", float("nan"), float("inf"), "nope"):
            with self.assertRaises(ValueError, msg=f"bad_float={bad_float!r}"):
                mcp._opt_float(bad_float, 1.0)

        self.assertIs(mcp._opt_bool(None, True), True)
        self.assertIs(mcp._opt_bool(None, False), False)
        self.assertIs(mcp._opt_bool(False, True), False)
        self.assertIs(mcp._opt_bool("false", True), False)
        self.assertIs(mcp._opt_bool("0", True), False)
        self.assertIs(mcp._opt_bool("true", False), True)
        self.assertEqual(mcp._opt_str(None, "jpeg"), "jpeg")
        self.assertEqual(mcp._opt_str("", "jpeg"), "")

        # 2. MCP tools/call with explicit JSON null (None) for optional params falls back cleanly
        elems = [_make_elem(1, "Save", [100, 100, 60, 24])]
        eng, wm, cap, ax, clip, inp, ov, bg, ocr = _build_engine(elements=elems)
        eng._is_windows = False
        eng._is_macos = False
        srv = mcp.MCPServer(engine=eng)

        def call_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            resp = srv.handle_request({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            })
            assert resp is not None
            return resp["result"]

        # desktop_screenshot with null optional parameters preserves defaults (max_width=1280, quality=75, jpeg, cursor=True)
        r_ss = call_tool("desktop_screenshot", {
            "background": None, "scope": None, "annotate": None, "grid": None,
            "cursor": None, "diff_from_last": None, "max_width": None, "quality": None,
            "format": None, "pad": None, "area": None,
        })
        self.assertFalse(r_ss["isError"], msg=r_ss)
        self.assertEqual(cap.encode_calls[-1]["max_width"], 1280)
        self.assertEqual(cap.encode_calls[-1]["quality"], 75)
        self.assertEqual(cap.encode_calls[-1]["fmt"], "jpeg")
        self.assertIsNotNone(cap.encode_calls[-1]["cursor"])

        # desktop_screenshot(scope="ref", pad=None) uses default pad=40
        r_ref = call_tool("desktop_screenshot", {"scope": "ref", "ref": 1, "pad": None})
        self.assertFalse(r_ref["isError"], msg=r_ref)
        self.assertEqual(cap.capture_calls[-1]["area"], (60, 60, 140, 104))

        # desktop_observe with null optional parameters uses defaults cleanly
        r_obs = call_tool("desktop_observe", {
            "mode": None, "scope": None, "diff": None, "screenshot": None,
            "max_elements": None, "max_width": None, "quality": None,
            "grid": None, "annotate": None, "ocr": None, "background": None,
        })
        self.assertFalse(r_obs["isError"], msg=r_obs)
        r_obs_bg = call_tool("desktop_observe", {"background": True, "grid": None, "max_width": None, "quality": None})
        self.assertFalse(r_obs_bg["isError"], msg=r_obs_bg)
        self.assertEqual(cap.encode_calls[-1]["max_width"], 896)
        self.assertEqual(cap.encode_calls[-1]["quality"], 62)
        self.assertTrue(cap.encode_calls[-1]["grid"])

        # desktop_clipboard(action="set", text=None) writes empty string, not "None"
        r_clip = call_tool("desktop_clipboard", {"action": "set", "text": None})
        self.assertFalse(r_clip["isError"], msg=r_clip)
        self.assertEqual(clip.value, "")

        # desktop_background and desktop_windows with null width/height/wait_ms/timeout_ms
        r_bg_start = call_tool("desktop_background", {
            "action": "start", "width": None, "height": None, "command": "xterm", "wait_ms": None,
        })
        self.assertFalse(r_bg_start["isError"], msg=r_bg_start)
        self.assertEqual(bg.events[-2], ("start", (1920, 1080)))
        self.assertEqual(bg.events[-1], ("launch", ("xterm", {"wait_ms": 500})))

        r_win = call_tool("desktop_windows", {
            "action": "launch", "command": "kate", "wait_ms": None, "timeout_ms": None, "background": None,
        })
        self.assertFalse(r_win["isError"], msg=r_win)
        self.assertEqual(wm.launches[-1], ("kate", {"wait_app": None, "timeout_ms": 4000}))

        # desktop_act (foreground and background) with explicit null optional parameters on batch and steps
        r_act = call_tool("desktop_act", {
            "background": None, "fast": None, "observe": None, "verify_change": None,
            "detect_takeover": None, "independent_cursor": None, "smooth": None,
            "settle": None, "max_width": None, "quality": None, "grid": None, "annotate": None,
            "steps": [
                {"op": "click", "x": 100, "y": 120, "offset_x": None, "offset_y": None, "button": None, "count": None, "double": None, "duration_ms": None, "smooth": None, "independent_cursor": None},
                {"op": "click", "text": "Save", "text_target": None, "ocr": None, "offset_x": None, "offset_y": None},
                {"op": "scroll", "direction": None, "clicks": None, "amount": 3},
                {"op": "scroll", "direction": None, "clicks": None, "amount": None},
                {"op": "drag", "from_x": 10, "from_y": 20, "to_x": 80, "to_y": 90, "button": None, "duration_ms": None, "steps": None},
                {"op": "type", "text": None, "mode": None, "key_delay_ms": None, "clear": None, "submit": None},
                {"op": "key", "keys": "enter", "count": None},
                {"op": "keys", "sequence": ["a"], "delay_ms": None},
                {"op": "wait", "ms": 0, "timeout_ms": None, "poll_ms": None, "threshold_pct": None, "change": None},
            ],
        })
        self.assertFalse(r_act["isError"], msg=r_act)
        self.assertIn("9/9 ok", r_act["content"][0]["text"])
        self.assertIn(("scroll", ("down", 3, None, None)), inp.events)
        self.assertIn(("scroll", ("down", 5, None, None)), inp.events)

        r_bg_act = call_tool("desktop_act", {
            "background": True, "observe": "none", "settle": "none",
            "max_width": None, "quality": None, "grid": None,
            "steps": [
                {"op": "click", "x": 40, "y": 50, "offset_x": None, "offset_y": None, "button": None, "count": None, "double": None},
                {"op": "scroll", "direction": None, "clicks": None, "amount": None},
                {"op": "type", "text": None, "clear": None, "submit": None},
                {"op": "key", "keys": "enter", "count": None},
                {"op": "wait", "ms": 0, "timeout_ms": None, "poll_ms": None, "change": None},
            ],
        })
        self.assertFalse(r_bg_act["isError"], msg=r_bg_act)
        self.assertIn("5/5 ok", r_bg_act["content"][0]["text"])

        # 3. Invalid non-null values still produce clean error responses
        r_bad_w = call_tool("desktop_screenshot", {"max_width": "wide"})
        self.assertTrue(r_bad_w["isError"])
        self.assertIn("Expected integer", r_bad_w["content"][0]["text"])

        r_bad_q = call_tool("desktop_screenshot", {"quality": True})
        self.assertTrue(r_bad_q["isError"])
        self.assertIn("Expected integer", r_bad_q["content"][0]["text"])

        r_bad_step = call_tool("desktop_act", {
            "observe": "none", "settle": "none",
            "steps": [{"op": "scroll", "clicks": "many"}],
        })
        self.assertIn("0/1 ok", r_bad_step["content"][0]["text"])
        self.assertIn("Expected integer", r_bad_step["content"][0]["text"])


class TestAuditRotationStepValidationAndDryRun(unittest.TestCase):
    def test_audit_log_rotation_retention_permissions_concurrency_and_resilience(self):
        import stat

        # 1. Env var config parsing & invalid fallback
        with mock.patch.dict(
            os.environ,
            {"COMPUTER_USE_AUDIT_MAX_BYTES": "4096", "COMPUTER_USE_AUDIT_BACKUPS": "5"},
        ):
            eng_env, *_ = _build_engine()
            self.assertEqual(eng_env._audit_max_bytes, 4096)
            self.assertEqual(eng_env._audit_backups, 5)
        with mock.patch.dict(
            os.environ,
            {"COMPUTER_USE_AUDIT_MAX_BYTES": "not-an-int", "COMPUTER_USE_AUDIT_BACKUPS": "-9"},
        ):
            eng_bad, *_ = _build_engine()
            self.assertEqual(eng_bad._audit_max_bytes, mcp._AUDIT_DEFAULT_MAX_BYTES)
            self.assertEqual(eng_bad._audit_backups, 0)

        with tempfile.TemporaryDirectory() as td:
            # 2. Size-based rotation + backup retention cap + POSIX 0o600 permissions
            log_path = os.path.join(td, "nested", "audit.jsonl")
            eng, *_ = _build_engine()
            eng._audit_path = log_path
            eng._audit_max_bytes = 220
            eng._audit_backups = 2

            for i in range(12):
                eng.audit("desktop_act", {"idx": i, "note": f"entry-{i:02d}"}, True, 1.5)

            self.assertTrue(os.path.isfile(log_path))
            self.assertTrue(os.path.isfile(f"{log_path}.1"))
            self.assertTrue(os.path.isfile(f"{log_path}.2"))
            self.assertFalse(os.path.exists(f"{log_path}.3"))
            self.assertLessEqual(os.path.getsize(log_path), 220)

            for p in (log_path, f"{log_path}.1", f"{log_path}.2"):
                lines = Path(p).read_text(encoding="utf-8").splitlines()
                self.assertGreaterEqual(len(lines), 1)
                for ln in lines:
                    rec = json.loads(ln)
                    self.assertEqual(rec["tool"], "desktop_act")
                if sys.platform != "win32":
                    mode = stat.S_IMODE(os.stat(p).st_mode)
                    self.assertEqual(mode, 0o600, msg=f"{p} mode={oct(mode)}")

            # 3. Pre-existing loose 0o644 file is tightened to 0o600 on POSIX
            if sys.platform != "win32":
                loose_path = os.path.join(td, "loose.jsonl")
                Path(loose_path).write_text("", encoding="utf-8")
                os.chmod(loose_path, 0o644)
                eng._audit_path = loose_path
                eng._audit_max_bytes = 1024 * 1024
                eng.audit("desktop_status", {}, True, 0.5)
                self.assertEqual(stat.S_IMODE(os.stat(loose_path).st_mode), 0o600)

            # 4. Symlink at audit path is rejected via O_NOFOLLOW without crashing or modifying target
            if hasattr(os, "O_NOFOLLOW") and hasattr(os, "symlink"):
                victim = os.path.join(td, "victim.txt")
                Path(victim).write_text("untouched", encoding="utf-8")
                link = os.path.join(td, "symlink.jsonl")
                os.symlink(victim, link)
                eng._audit_path = link
                eng.audit("desktop_status", {}, True, 0.2)
                self.assertEqual(Path(victim).read_text(encoding="utf-8"), "untouched")

            # 5. backups=0 replaces active log cleanly without leaving .1 backups
            zero_path = os.path.join(td, "zero.jsonl")
            eng._audit_path = zero_path
            eng._audit_max_bytes = 180
            eng._audit_backups = 0
            for i in range(6):
                eng.audit("desktop_status", {"n": i}, True, 0.3)
            self.assertTrue(os.path.isfile(zero_path))
            self.assertFalse(os.path.exists(f"{zero_path}.1"))

            # 6. Thread-safe concurrent writes + rotations produce valid JSONL with zero exceptions
            conc_path = os.path.join(td, "concurrent.jsonl")
            eng._audit_path = conc_path
            eng._audit_max_bytes = 260
            eng._audit_backups = 3
            errs: list[Exception] = []

            def _worker(tid: int) -> None:
                try:
                    for j in range(15):
                        eng.audit("desktop_act", {"t": tid, "j": j}, True, 0.4)
                except Exception as exc:
                    errs.append(exc)

            threads = [threading.Thread(target=_worker, args=(t,)) for t in range(4)]
            for th in threads:
                th.start()
            for th in threads:
                th.join(timeout=5.0)
            self.assertEqual(errs, [])
            for p in (conc_path, f"{conc_path}.1", f"{conc_path}.2", f"{conc_path}.3"):
                if os.path.isfile(p):
                    for ln in Path(p).read_text(encoding="utf-8").splitlines():
                        self.assertIn("tool", json.loads(ln))

            # 7. Unwritable path (existing directory) never crashes audit() or renames the directory
            bad_dir = os.path.join(td, "not-a-file")
            os.mkdir(bad_dir)
            eng._audit_path = bad_dir
            eng.audit("desktop_status", {}, True, 0.1)
            self.assertTrue(os.path.isdir(bad_dir))
            self.assertFalse(os.path.exists(f"{bad_dir}.1"))

    def test_validate_act_steps_all_valid_and_malformed_cases(self):
        # 1. Valid foreground batch covering all ops including nested repeat
        fg_steps = [
            {"op": "click", "x": 100, "y": 200, "button": "right", "count": 2},
            {"op": "click", "nx": 0, "ny": 1000, "coord_scope": "screen"},
            {"op": "click_and_type", "target": "Search", "value": "rust"},
            {"op": "wait_and_click", "text": "Accept", "timeout_ms": 1000, "poll_ms": 20},
            {"op": "open_url", "url": "https://example.com", "new_tab": True},
            {"op": "move", "x": 50, "y": 60},
            {"op": "hover", "ref": 1},
            {"op": "drag", "from_x": 10, "from_y": 20, "to_nx": 500, "to_ny": 500, "steps": 8},
            {"op": "scroll", "direction": "up", "clicks": 4},
            {"op": "type", "text": "hello", "mode": "keys"},
            {"op": "key", "keys": "ctrl+s", "count": 1},
            {"op": "hotkey", "keys": ["ctrl", " "]},
            {"op": "press", "key": "enter"},
            {"op": "keys", "sequence": ["ctrl+a", "ctrl+c"], "delay_ms": 5},
            {"op": "ax_action", "ref": 3},
            {"op": "focus", "app": "kate"},
            {"op": "window", "window_action": "move_resize", "x": 0, "y": 0, "w": 800, "h": 600},
            {"op": "launch", "command": "kate"},
            {"op": "wait", "ms": 0},
            {"op": "screenshot", "scope": "area", "area": [0, 0, 100, 100], "format": "png"},
            {
                "op": "repeat",
                "count": 3,
                "steps": [
                    {"op": "repeat", "count": 2, "steps": [{"op": "key", "keys": "down"}]},
                    {"op": "wait", "ms": 0},
                ],
            },
        ]
        plan = mcp.validate_act_steps(fg_steps, background=False)
        self.assertTrue(plan["ok"])
        self.assertFalse(plan["background"])
        self.assertEqual(plan["step_count"], len(fg_steps))
        # 20 non-repeat steps + 3 * (2 * 1 + 1) = 29 expanded steps
        self.assertEqual(plan["expanded_steps"], 29)
        self.assertEqual(len(plan["ops"]), len(fg_steps))

        # 2. Valid background batch
        bg_plan = mcp.validate_act_steps(
            [
                {"op": "move", "x": 10, "y": 20},
                {"op": "click", "x": 10, "y": 20},
                {"op": "type", "text": "bg"},
                {"op": "repeat", "count": 2, "steps": [{"op": "key", "keys": "enter"}]},
            ],
            background=True,
        )
        self.assertTrue(bg_plan["ok"])
        self.assertTrue(bg_plan["background"])
        self.assertEqual(bg_plan["expanded_steps"], 5)

        # 3. Malformed cases raise StepValidationError with accurate step[i] path
        bad_cases: list[tuple[list[Any], bool, str]] = [
            (["not-a-dict"], False, r"step\[0\]: Step must be an object"),
            ([{"op": "teleport"}], False, r"step\[0\]: Unknown desktop_act op"),
            ([{"op": "focus", "app": "kate"}], True, r"step\[0\]: Unsupported background op"),
            ([{"op": "click", "x": 10, "y": 20, "button": "side"}], False, r"step\[0\]: Unsupported button"),
            ([{"op": "click", "x": 10, "y": 20, "count": 0}], False, r"step\[0\]: click count must be >= 1"),
            ([{"op": "click", "x": 10, "y": 20, "count": -2}], False, r"step\[0\]: click count must be >= 1"),
            ([{"op": "click", "nx": -1, "ny": 500}], False, r"step\[0\]: nx/ny must be within \[0, 1000\]"),
            ([{"op": "click", "nx": 500, "ny": 1001}], False, r"step\[0\]: nx/ny must be within \[0, 1000\]"),
            ([{"op": "click", "nx": 500}], False, r"step\[0\]: Both 'nx' and 'ny' must be provided together"),
            ([{"op": "click", "x": 100}], False, r"step\[0\]: Both 'x' and 'y' must be provided together"),
            ([{"op": "click", "nx": 500, "ny": 500, "coord_scope": "monitor"}], False, r"step\[0\]: Unsupported coord_scope"),
            ([{"op": "click"}], True, r"step\[0\]: Missing target"),
            ([{"op": "move"}], False, r"step\[0\]: Missing target"),
            ([{"op": "drag", "from_x": 1, "from_y": 2}], False, r"step\[0\]: Missing target"),
            ([{"op": "scroll", "direction": "diagonal"}], False, r"step\[0\]: Invalid scroll direction"),
            ([{"op": "scroll", "clicks": 0}], False, r"step\[0\]: scroll clicks must be >= 1"),
            ([{"op": "type"}], False, r"step\[0\]: op='type' requires 'text'"),
            ([{"op": "type", "text": "hi", "mode": "telepathy"}], False, r"step\[0\]: Unsupported type mode"),
            ([{"op": "click_and_type", "target": "Search"}], False, r"step\[0\]: op='click_and_type' requires 'text' or 'value'"),
            ([{"op": "keys", "sequence": []}], False, r"step\[0\]: op='keys' requires a non-empty 'sequence' list"),
            ([{"op": "keys", "sequence": ["ctrl+a", ""]}], False, r"step\[0\]: op='keys' sequence\[1\]"),
            ([{"op": "repeat", "count": 0, "steps": [{"op": "wait", "ms": 0}]}], False, r"step\[0\]: repeat count must be >= 1"),
            ([{"op": "repeat", "count": 201, "steps": [{"op": "wait", "ms": 0}]}], False, r"step\[0\]: repeat count exceeds maximum"),
            ([{"op": "repeat", "count": 2}], False, r"step\[0\]: op='repeat' requires non-empty 'steps'"),
            (
                [{"op": "repeat", "count": 2, "steps": [{"op": "wait", "ms": 0}, {"op": "scroll", "direction": "sideways"}]}],
                False,
                r"step\[0\]\.repeat\.step\[1\]: Invalid scroll direction",
            ),
            (
                [{
                    "op": "repeat",
                    "count": 20,
                    "steps": [{
                        "op": "repeat",
                        "count": 20,
                        "steps": [{"op": "key", "keys": "a"}, {"op": "key", "keys": "b"}, {"op": "key", "keys": "c"}],
                    }],
                }],
                False,
                r"step\[0\]: Expanded step count \(1200\) exceeds maximum \(1000\)",
            ),
        ]
        for steps, is_bg, pattern in bad_cases:
            with self.assertRaisesRegex(mcp.StepValidationError, pattern, msg=f"steps={steps!r}"):
                mcp.validate_act_steps(steps, background=is_bg)

    def test_tool_act_fail_fast_never_mutates_earlier_steps_on_later_invalid_step(self):
        invalid_step_3_cases = [
            {"op": "bogus_op"},
            {"op": "click", "x": 10, "y": 20, "button": "extra"},
            {"op": "click", "nx": 1500, "ny": 500},
            {"op": "type"},
            {"op": "repeat", "count": 0, "steps": [{"op": "wait", "ms": 0}]},
            {"op": "repeat", "count": 2, "steps": [{"op": "key"}]},
        ]
        for bad_step in invalid_step_3_cases:
            eng, wm, cap, ax, clip, inp, ov, bg, ocr = _build_engine()
            res = eng.tool_act({
                "observe": "none",
                "settle": "none",
                "steps": [
                    {"op": "click", "x": 100, "y": 100, "smooth": False},
                    {"op": "type", "text": "must-not-run"},
                    {"op": "key", "keys": "enter"},
                    bad_step,
                    {"op": "wait", "ms": 0},
                ],
            })
            txt = res[0]["text"]
            self.assertIn("0/5 ok", txt, msg=f"bad_step={bad_step!r}")
            self.assertIn("VALIDATION_FAILED", txt, msg=f"bad_step={bad_step!r}")
            self.assertIn("step[3]", txt, msg=f"bad_step={bad_step!r}")
            self.assertEqual(inp.events, [], msg=f"Earlier input executed despite invalid step[3]: {bad_step!r}")
            self.assertEqual(ov.moves, [])
            self.assertEqual(ov.clicks, [])
            self.assertEqual(cap.capture_calls, [])

        # Background batch also fails fast before executing earlier background steps
        eng_bg, _, _, _, _, inp_bg, _, bg_rec, _ = _build_engine()
        res_bg = eng_bg.tool_act({
            "background": True,
            "observe": "none",
            "settle": "none",
            "steps": [
                {"op": "move", "x": 50, "y": 50},
                {"op": "click", "x": 50, "y": 50},
                {"op": "focus", "app": "kate"},
                {"op": "wait", "ms": 0},
            ],
        })
        self.assertIn("BG_ACT: 0/4 ok", res_bg[0]["text"])
        self.assertIn("step[2]: Unsupported background op", res_bg[0]["text"])
        self.assertEqual(bg_rec.events, [])
        self.assertEqual(inp_bg.events, [])

    def test_desktop_act_dry_run_returns_plan_with_zero_side_effects(self):
        # Verify dry_run is exposed in desktop_act MCP tool schema
        act_schema = next(t for t in mcp.TOOLS if t["name"] == "desktop_act")
        self.assertIn("dry_run", act_schema["inputSchema"]["properties"])

        eng, wm, cap, ax, clip, inp, ov, bg, ocr = _build_engine()
        srv = mcp.MCPServer(engine=eng)

        resp = srv.handle_request({
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {
                "name": "desktop_act",
                "arguments": {
                    "dry_run": True,
                    "steps": [
                        {"op": "click", "x": 120, "y": 240},
                        {"op": "type", "text": "hello"},
                        {"op": "repeat", "count": 4, "steps": [{"op": "key", "keys": "down"}]},
                    ],
                },
            },
        })
        assert resp is not None
        self.assertFalse(resp["result"]["isError"])
        plan = json.loads(resp["result"]["content"][0]["text"])
        self.assertTrue(plan["dry_run"])
        self.assertTrue(plan["ok"])
        self.assertFalse(plan["background"])
        self.assertEqual(plan["step_count"], 3)
        self.assertEqual(plan["expanded_steps"], 6)
        self.assertEqual(plan["ops"], ["click", "type", "repeat"])
        self.assertEqual(inp.events, [])
        self.assertEqual(ov.moves, [])
        self.assertEqual(ov.clicks, [])
        self.assertEqual(cap.capture_calls, [])
        self.assertEqual(wm.controls, [])
        self.assertEqual(bg.events, [])

        # Single-step shorthand dry_run works too
        r_short = eng.tool_act({"op": "click", "x": 10, "y": 20, "dry_run": True})
        short_plan = json.loads(r_short[0]["text"])
        self.assertTrue(short_plan["dry_run"])
        self.assertEqual(short_plan["ops"], ["click"])
        self.assertEqual(inp.events, [])

        # Invalid dry_run reports isError=True with exact step[i] message and zero side effects
        resp_bad = srv.handle_request({
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {
                "name": "desktop_act",
                "arguments": {
                    "dry_run": True,
                    "steps": [
                        {"op": "click", "x": 10, "y": 20},
                        {"op": "scroll", "direction": "up", "clicks": -5},
                    ],
                },
            },
        })
        assert resp_bad is not None
        self.assertTrue(resp_bad["result"]["isError"])
        self.assertIn("step[1]: scroll clicks must be >= 1", resp_bad["result"]["content"][0]["text"])
        self.assertEqual(inp.events, [])


if __name__ == "__main__":
    unittest.main()
