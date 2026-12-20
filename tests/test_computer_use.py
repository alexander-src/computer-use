"""Cross-platform unit, TurboJPEG/Cairo, Win32/COM, Xvfb background, overlay, and MCP stdio tests."""

from __future__ import annotations

import base64
import copy
import ctypes
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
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
import cursor_overlay
import fast_ocr
import macos_backend
import uinput_driver
import win32_backend


class FakeWindowManager:
    def __init__(self, bounds=(0, 0, 1920, 1080), cursor=(500, 400), active_app="kate"):
        self.backend = "mock"
        self._bounds = bounds
        self._cursor = cursor
        self._active = {
            "id": "win-1",
            "title": "notes.txt - Kate",
            "app": active_app,
            "pid": 1234,
            "x": 100,
            "y": 50,
            "w": 1000,
            "h": 800,
            "active": True,
            "minimized": False,
            "fullscreen": False,
        }
        self.controls: list[tuple[str, dict[str, Any]]] = []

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
            "windows": [self._active],
            "active": self._active,
        }

    def find_window(self, **kwargs):
        return self._active

    def control(self, action: str, **kwargs):
        self.controls.append((action, kwargs))
        return {**self._active, "action": action}

    def launch(self, command, **kwargs):
        return {"pid": 9999, "command": command, "window": self._active}


class FakeClipboard:
    def __init__(self, initial: str = "original-clip"):
        self.backend = "mock"
        self.value = initial
        self.history: list[str] = []

    def get_text(self) -> str:
        return self.value

    def set_text(self, text: str) -> None:
        self.value = text
        self.history.append(text)


class FakeInputDriver:
    def __init__(self, layout: str = "us"):
        self.backend = "mock"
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


class FakeOverlay:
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


class FakeBackground:
    def __init__(self):
        self.active = True
        self.size = (1280, 720)
        self.events: list[tuple[str, Any]] = []

    def status(self):
        return {"active": self.active, "backend": "mock-bg"}

    def start(self, width=1920, height=1080):
        self.active = True
        self.size = (width, height)
        return self.status()

    def attach(self, **kwargs):
        self.active = True
        return self.status()

    def stop(self):
        self.active = False
        return {"active": False}

    def launch(self, cmd, **kwargs):
        self.events.append(("launch", cmd))
        return {"pid": 4242, "command": cmd}

    def capture(self, area=None):
        return SyntheticCapture._make_frame(320, 200, (15, 25, 35, 255))

    def move(self, x, y):
        self.events.append(("move", (x, y)))
        return x, y

    def click(self, x, y, *, button="left", count=1):
        self.events.append(("click", (x, y, button, count)))
        return x, y

    def scroll(self, direction="down", clicks=5, *, x=None, y=None):
        self.events.append(("scroll", (direction, clicks, x, y)))

    def type_text(self, text):
        self.events.append(("type_text", text))

    def hotkey(self, keys, *, count=1):
        self.events.append(("hotkey", (keys, count)))


class FakeA11y:
    def __init__(self, elements: list[dict[str, Any]] | None = None):
        self.available = True
        self._elements = elements or []
        self._ref_map = {e["ref"]: e for e in self._elements}
        self.actions: list[tuple[int, str | None]] = []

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
        return {
            "available": True,
            "window_key": "win-1",
            "elements": self._elements,
            "text_lines": [],
            "formatted": "\n".join(a11y.A11yTree._format_elem(e) for e in self._elements) or "(empty)",
            "is_diff": False,
            "visited": len(self._elements),
            "elapsed_ms": 1.2,
        }


class SyntheticCapture(capture.ScreenCapture):
    def __init__(self, frames: list[capture.Frame] | None = None):
        self._bus = None
        self._kwin_ss = None
        self._backend = "synthetic"
        self._last_thumb = None
        self._last_frame_rect = None
        self._jpeg_needs_rgb = False
        self._tj = capture.TurboJpegEncoder()
        self._frames = list(frames or [self._make_frame(320, 200, (30, 40, 50, 255))])
        self._idx = 0

    @staticmethod
    def _make_frame(w: int, h: int, color=(30, 40, 50, 255), ox=0, oy=0) -> capture.Frame:
        arr = np.zeros((h, w, 4), dtype=np.uint8)
        arr[:, :] = color
        return capture.Frame(rgba=arr, origin_x=ox, origin_y=oy, width=w, height=h, scale=1.0, backend="synthetic", capture_ms=0.5)

    def capture(self, **kwargs) -> capture.Frame:
        f = self._frames[min(self._idx, len(self._frames) - 1)]
        self._idx += 1
        return f


class TestInputAndLayouts(unittest.TestCase):
    def test_parse_key_combo_linux_and_windows(self):
        combo = uinput_driver.parse_key_combo("ctrl+shift+t")
        self.assertEqual([c for _, c in combo], [29, 42, 20])
        plus = uinput_driver.parse_key_combo("+")
        self.assertEqual([c for _, c in plus], [42, 13])
        with self.assertRaises(ValueError):
            uinput_driver.parse_key_combo("ctrl+notakey")

        wcombo = win32_backend.parse_win_key_combo("ctrl+shift+t")
        self.assertEqual([c for _, c in wcombo], [0x11, 0x10, 0x54])
        self.assertEqual(win32_backend.parse_win_key_combo(["win", "r"]), [("win", 0x5B), ("r", 0x52)])
        # Also verify 'ctrl++', UK '#' / '~' / '\' / '¬', and X11 keysym mapping
        self.assertEqual([c for _, c in uinput_driver.parse_key_combo("ctrl++")], [29, 42, 13])
        self.assertEqual([c for _, c in uinput_driver.parse_key_combo("#", layout="gb")], [43])
        self.assertEqual(uinput_driver.char_to_uinput("\u00ac", layout="gb"), (True, 41))
        self.assertEqual(uinput_driver.to_x11_combo("ctrl+enter"), "ctrl+Return")
        self.assertEqual(uinput_driver.to_x11_combo("ctrl+shift++"), "ctrl+shift+plus")
        self.assertEqual([c for _, c in win32_backend.parse_win_key_combo("ctrl++")], [0x11, 0xBB])

        # Space, trailing '+ ', spaced '+', and list combos across all 3 platforms
        self.assertEqual(uinput_driver._split_combo_tokens(" "), ["space"])
        self.assertEqual(uinput_driver._split_combo_tokens("ctrl+ "), ["ctrl", "space"])
        self.assertEqual(uinput_driver._split_combo_tokens("ctrl+shift+ "), ["ctrl", "shift", "space"])
        self.assertEqual(uinput_driver._split_combo_tokens(["ctrl", " "]), ["ctrl", "space"])
        self.assertEqual(uinput_driver._split_combo_tokens(["ctrl+shift", " "]), ["ctrl", "shift", "space"])
        self.assertEqual(uinput_driver._split_combo_tokens([" "]), ["space"])
        self.assertEqual(uinput_driver._split_combo_tokens("ctrl + +"), ["ctrl", "+"])
        self.assertEqual(uinput_driver._split_combo_tokens("ctrl++ "), ["ctrl", "+"])
        self.assertEqual(uinput_driver._split_combo_tokens("+ "), ["+"])
        self.assertEqual(uinput_driver._split_combo_tokens("   "), [])
        self.assertEqual(uinput_driver._split_combo_tokens(["", "   "]), [])

        self.assertEqual(uinput_driver.parse_key_combo(" "), [("space", 57)])
        self.assertEqual(uinput_driver.parse_key_combo("ctrl+ "), [("ctrl", 29), ("space", 57)])
        self.assertEqual(uinput_driver.parse_key_combo(["ctrl", " "]), [("ctrl", 29), ("space", 57)])
        self.assertEqual([c for _, c in uinput_driver.parse_key_combo("ctrl + +")], [29, 42, 13])
        self.assertEqual(uinput_driver.to_x11_combo(" "), "space")
        self.assertEqual(uinput_driver.to_x11_combo("ctrl+ "), "ctrl+space")
        self.assertEqual(uinput_driver.to_x11_combo(["ctrl", " "]), "ctrl+space")
        self.assertEqual(uinput_driver.to_x11_combo("ctrl + +"), "ctrl+plus")
        self.assertEqual(win32_backend.parse_win_key_combo(" "), [("space", 0x20)])
        self.assertEqual(win32_backend.parse_win_key_combo("ctrl+ "), [("ctrl", 0x11), ("space", 0x20)])
        self.assertEqual(win32_backend.parse_win_key_combo(["ctrl", " "]), [("ctrl", 0x11), ("space", 0x20)])
        self.assertEqual(win32_backend.parse_win_key_combo("ctrl + +"), [("ctrl", 0x11), ("+", 0xBB)])
        for bad in ("", "   ", [], ["", "   "]):
            with self.assertRaisesRegex(ValueError, "Empty key"):
                uinput_driver.parse_key_combo(bad)
            with self.assertRaisesRegex(ValueError, "Empty key"):
                uinput_driver.to_x11_combo(bad)
            with self.assertRaisesRegex(ValueError, "Empty key"):
                win32_backend.parse_win_key_combo(bad)

    def test_layout_aware_uinput_mapping(self):
        # US layout: '"' on apostrophe (40), '@' on '2' (3)
        self.assertEqual(uinput_driver.char_to_uinput('"', layout="us"), (True, 40))
        self.assertEqual(uinput_driver.char_to_uinput("@", layout="us"), (True, 3))
        # UK (gb) layout: '"' on '2' (3), '@' on apostrophe (40), '#' on 43, '\' on 86, '£' on Shift+3
        self.assertEqual(uinput_driver.char_to_uinput('"', layout="gb"), (True, 3))
        self.assertEqual(uinput_driver.char_to_uinput("@", layout="gb"), (True, 40))
        self.assertEqual(uinput_driver.char_to_uinput("#", layout="gb"), (False, 43))
        self.assertEqual(uinput_driver.char_to_uinput("\\", layout="gb"), (False, 86))
        self.assertEqual(uinput_driver.char_to_uinput("\u00a3", layout="gb"), (True, 4))
        # International (e.g. German/French) returns None for letters/symbols -> routes safely to atomic clipboard paste
        self.assertIsNone(uinput_driver.char_to_uinput("z", layout="de"))
        self.assertIsNone(uinput_driver.char_to_uinput("\u00e9", layout="us"))

    def test_win32_input_struct_size_and_utf16_surrogates(self):
        expected = 40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28
        self.assertEqual(ctypes.sizeof(win32_backend.INPUT), expected)
        # Astral plane emoji (U+1F680 rocket) -> 2 UTF-16 surrogate code units
        units = win32_backend.text_to_utf16_units("A\U0001F680")
        self.assertEqual(units, [0x0041, 0xD83D, 0xDE80])

    def test_macos_keycodes_utf16_structs_and_appkit_coords(self):
        # Exact CoreGraphics C struct ABI sizes (CGFloat = double on 64-bit macOS)
        self.assertEqual(ctypes.sizeof(macos_backend.CGPoint), 16)
        self.assertEqual(ctypes.sizeof(macos_backend.CGSize), 16)
        self.assertEqual(ctypes.sizeof(macos_backend.CGRect), 32)

        # Key combo parser (including cmd++ edge case & modifiers)
        codes, flags = macos_backend.parse_mac_key_combo("cmd+shift+s")
        self.assertEqual(codes, [0x37, 0x38, 0x01])
        self.assertEqual(flags, macos_backend.MAC_FLAG_CMD | macos_backend.MAC_FLAG_SHIFT)
        codes_plus, flags_plus = macos_backend.parse_mac_key_combo("cmd++")
        self.assertEqual(codes_plus, [0x37, 0x18])
        self.assertEqual(flags_plus, macos_backend.MAC_FLAG_CMD)
        self.assertEqual(macos_backend.parse_mac_key_combo(" "), ([0x31], 0))
        self.assertEqual(macos_backend.parse_mac_key_combo("cmd+ "), ([0x37, 0x31], macos_backend.MAC_FLAG_CMD))

        # UTF-16 surrogate-safe chunker never splits a surrogate pair across chunks (including max_units=1!)
        self.assertEqual(macos_backend.split_utf16_chunks("A\U0001F680B", max_units=1), [[0x0041], [0xD83D, 0xDE80], [0x0042]])
        sample = "abc\U0001F680def\U0001F525xyz" * 3
        for cap in (1, 2, 3, 5, 7, 16):
            chunks = macos_backend.split_utf16_chunks(sample, max_units=cap)
            reconstructed = bytearray()
            for ch in chunks:
                self.assertGreater(len(ch), 0)
                self.assertFalse(0xD800 <= ch[-1] <= 0xDBFF, f"Split high surrogate in {ch}")
                self.assertFalse(0xDC00 <= ch[0] <= 0xDFFF, f"Orphan low surrogate in {ch}")
                for u in ch:
                    reconstructed.extend(u.to_bytes(2, "little"))
            self.assertEqual(reconstructed.decode("utf-16-le"), sample)

        # AppKit bottom-left coordinate conversion (primary and negative-Y secondary monitor)
        self.assertEqual(macos_backend.cg_top_left_to_appkit_bottom_left(100, 50, 160, 900), (100.0, 690.0))
        self.assertEqual(macos_backend.cg_top_left_to_appkit_bottom_left(-400, -200, 160, 900), (-400.0, 940.0))

        # AX role normalization
        self.assertEqual(macos_backend.normalize_mac_role("AXButton"), "button")
        self.assertEqual(macos_backend.normalize_mac_role("AXPopUpButton"), "combobox")
        self.assertEqual(macos_backend.normalize_mac_role("AXTextField"), "text")

    def test_negative_multimonitor_virtual_bounds(self):
        bounds = (-1920, -200, 3840, 1280)
        drv = uinput_driver.InputDriver(screen_size_fn=lambda: (3840, 1280), virtual_bounds_fn=lambda: bounds)
        self.assertEqual(drv._screen_to_abs(-1920, -200), (-1920, -200, 0, 0))
        self.assertEqual(drv._screen_to_abs(1919, 1079), (1919, 1079, 65535, 65535))
        self.assertEqual(win32_backend.win_virtual_to_abs(-1920, -200, bounds), (-1920, -200, 0, 0))
        self.assertEqual(win32_backend.win_virtual_to_abs(1919, 1079, bounds), (1919, 1079, 65535, 65535))

    def test_normalized_to_screen(self):
        self.assertEqual(mcp.normalized_to_screen(0, 0, (-1920, 0, 3840, 1080)), (-1920, 0))
        self.assertEqual(mcp.normalized_to_screen(1000, 1000, (0, 0, 1920, 1080)), (1919, 1079))
        self.assertEqual(mcp.normalized_to_screen(500, 500, (100, 200, 401, 201)), (300, 300))


class TestCaptureAndOverlayRendering(unittest.TestCase):
    def test_diff_frames_identical_and_localized(self):
        f1 = SyntheticCapture._make_frame(400, 300, (20, 20, 20, 255))
        f2 = SyntheticCapture._make_frame(400, 300, (20, 20, 20, 255))
        sc = SyntheticCapture()
        d0 = sc.diff_frames(f1, f2)
        self.assertEqual(d0["changed_pct"], 0.0)
        self.assertIsNone(d0["changed_bbox"])

        f2.rgba[100:160, 200:280, :3] = (240, 240, 240)
        d1 = sc.diff_frames(f1, f2)
        self.assertGreater(d1["changed_pct"], 3.0)
        bx, by, bw, bh = d1["changed_bbox"]
        self.assertAlmostEqual(bx, 200, delta=4)
        self.assertAlmostEqual(by, 100, delta=4)
        self.assertAlmostEqual(bw, 80, delta=6)
        # Verify diff_frames ignore_rects suppresses overlay/ripple pixels cleanly
        d_masked = sc.diff_frames(f1, f2, ignore_rects=[(195, 95, 95, 70)])
        self.assertEqual(d_masked["changed_pct"], 0.0)
        self.assertIsNone(d_masked["changed_bbox"])

        # Verify zero-dep 5x7 digit pill renderer writes crisp pixels on BGRA buffer
        bgra = np.zeros((40, 80, 4), dtype=np.uint8)
        win32_backend.blit_pill_digits_bgra(bgra, 4, 4, "420", bg_bgr=(24, 16, 12), fg_bgr=(255, 240, 100))
        self.assertGreater(int((bgra[:, :, 3] == 255).sum()), 150)

        # Verify Wayland AT-SPI2 window-local -> global offset calibration
        old_wl = os.environ.get("WAYLAND_DISPLAY")
        os.environ["WAYLAND_DISPLAY"] = "wayland-0"
        try:
            dx, dy = a11y.A11yTree._wayland_coord_offset((0, 0, 1084, 723), (427, 138, 1066, 705))
            self.assertEqual((dx, dy), (418, 129))
        finally:
            if old_wl is None:
                os.environ.pop("WAYLAND_DISPLAY", None)
            else:
                os.environ["WAYLAND_DISPLAY"] = old_wl

    @unittest.skipUnless(sys.platform.startswith("linux"), "Cairo/GdkPixbuf test runs on Linux")
    def test_encode_turbojpeg_and_png_with_cairo_overlays(self):
        f = SyntheticCapture._make_frame(640, 480, (25, 35, 55, 255))
        sc = SyntheticCapture()
        anns = [{"ref": 7, "bbox": (40, 50, 120, 40)}]
        enc_jpg = sc.encode(f, max_width=320, fmt="jpeg", quality=80, annotations=anns, grid=True, cursor=(100, 80))
        self.assertEqual(enc_jpg["mime_type"], "image/jpeg")
        self.assertEqual(enc_jpg["image_w"], 320)
        self.assertEqual(enc_jpg["image_h"], 240)
        raw_jpg = base64.b64decode(enc_jpg["data_b64"])
        self.assertTrue(raw_jpg.startswith(b"\xff\xd8\xff"))

        enc_png = sc.encode(f, max_width=640, fmt="png", grid=True)
        self.assertEqual(enc_png["mime_type"], "image/png")
        raw_png = base64.b64decode(enc_png["data_b64"])
        self.assertTrue(raw_png.startswith(b"\x89PNG"))

    def test_win32_overlay_argb_buffer_rendering(self):
        size = 160
        buf = bytearray(size * size * 4)
        now = 10.0
        ripples = [cursor_overlay._Ripple(x=200.0, y=200.0, started_at=9.92, color=(0.22, 0.78, 0.99), double=True)]
        cursor_overlay._draw_win32_argb_buffer(buf, size, cx=200.0, cy=200.0, win_x=120, win_y=120, alpha=1.0, ripples=ripples, now=now)
        # Center hotspot + ripple must have non-zero premultiplied alpha pixels
        nonzero_alpha = sum(1 for i in range(3, len(buf), 4) if buf[i] > 0)
        self.assertGreater(nonzero_alpha, 150)


class FakeOCR:
    def __init__(self, responses: list[list[dict[str, Any]]] | None = None):
        self.available = True
        self._responses = list(responses or [[]])
        self._calls = 0

    def prewarm(self) -> None:
        pass

    def close(self) -> None:
        pass

    def scan_frame(self, frame, *, min_conf: float = 35.0) -> list[dict[str, Any]]:
        words = self._responses[min(self._calls, len(self._responses) - 1)]
        self._calls += 1
        return words

    def find_text(self, frame, query: str) -> dict[str, Any] | None:
        return fast_ocr.match_ocr_phrase(self.scan_frame(frame), query)


class MockEncodeCapture(SyntheticCapture):
    """OS-independent mock capture encoder for DesktopEngine protocol unit tests."""

    def encode(self, frame, *, max_width=1280, fmt="jpeg", quality=75, annotations=None, grid=False, cursor=None):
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


class TestEngineAndProtocol(unittest.TestCase):
    def _make_engine(self, *, active_app="kate", elements=None, frames=None, layout="us", ocr=None):
        wm = FakeWindowManager(active_app=active_app)
        clip = FakeClipboard("saved-user-clip")
        inp = FakeInputDriver(layout=layout)
        ax = FakeA11y(elements=elements)
        cap = MockEncodeCapture(frames=frames)
        ov = FakeOverlay()
        bg = FakeBackground()
        eng = mcp.DesktopEngine(
            bus=False, windows=wm, capture=cap, a11y=ax, clipboard=clip,
            input_driver=inp, overlay=ov, background=bg, ocr=ocr or FakeOCR(),
        )
        return eng, wm, clip, inp, ax, ov, bg

    def test_independent_cursor_restores_user_mouse_and_glides_overlay(self):
        eng, wm, clip, inp, ax, ov, bg = self._make_engine()
        wm._cursor = (1500, 900)  # User's real mouse position
        eng._ai_cursor_pos = (100.0, 100.0)
        blocks = eng.tool_act({
            "steps": [{"op": "click", "x": 400, "y": 300, "duration_ms": 40}],
            "settle": "none",
            "verify_change": False,
            "observe": "none",
        })
        self.assertIn("1/1 ok", blocks[0]["text"])
        # AI overlay glided smoothly in multiple steps + fired click ripple at (400, 300)
        self.assertGreaterEqual(len(ov.moves), 4)
        self.assertEqual(ov.clicks[-1][:3], (400, 300, "left"))
        # Physical OS click happened at (400, 300), then user's real cursor was immediately restored to (1500, 900)!
        self.assertIn(("click", (400, 300, "left", 1, None)), inp.events)
        self.assertEqual(inp.events[-1], ("move", (1500, 900)))

    def test_moving_user_mouse_does_not_abort_by_default(self):
        eng, wm, clip, inp, ax, ov, bg = self._make_engine()
        wm._cursor = (1400, 900)
        blocks = eng.tool_act({
            "steps": [
                {"op": "click", "x": 100, "y": 100, "smooth": False},
                {"op": "click", "x": 200, "y": 200, "smooth": False},
            ],
            "settle": "none",
            "verify_change": False,
            "observe": "none",
        })
        self.assertIn("2/2 ok", blocks[0]["text"])
        clicks = [ev for ev in inp.events if ev[0] == "click"]
        self.assertEqual(len(clicks), 2)

    def test_opt_in_takeover_abort_still_works(self):
        eng, wm, clip, inp, ax, ov, bg = self._make_engine()
        wm._cursor = (1400, 900)
        blocks = eng.tool_act({
            "steps": [
                {"op": "click", "x": 100, "y": 100, "smooth": False},
                {"op": "click", "x": 200, "y": 200, "smooth": False},
            ],
            "detect_takeover": True,
            "independent_cursor": False,
            "settle": "none",
            "verify_change": False,
            "observe": "none",
        })
        self.assertIn("takeover_detected", blocks[0]["text"])
        clicks = [ev for ev in inp.events if ev[0] == "click"]
        self.assertEqual(len(clicks), 1)

    def test_background_act_never_touches_live_input(self):
        eng, wm, clip, inp, ax, ov, bg = self._make_engine()
        blocks = eng.tool_act({
            "background": True,
            "steps": [
                {"op": "click", "x": 120, "y": 80},
                {"op": "type", "text": "hello bg"},
                {"op": "key", "keys": "enter"},
            ],
            "settle": "none",
            "verify_change": False,
            "observe": "none",
        })
        self.assertIn("3/3 ok", blocks[0]["text"])
        self.assertEqual(inp.events, [])  # Live OS mouse/keyboard completely untouched!
        self.assertIn(("click", (120, 80, "left", 1)), bg.events)
        self.assertIn(("type_text", "hello bg"), bg.events)

    def test_type_modes_and_terminal_paste(self):
        # Linux auto mode: >24 chars in terminal uses atomic ctrl+shift+v paste and restores clipboard
        eng, wm, clip, inp, ax, ov, bg = self._make_engine(active_app="konsole")
        eng._is_windows = False
        eng._is_macos = False
        eng.tool_act({
            "steps": [{"op": "type", "text": "echo 'hello world from terminal paste test'"}],
            "settle": "none",
            "verify_change": False,
            "observe": "none",
        })
        self.assertIn(("hotkey", ("ctrl+shift+v", 1)), inp.events)
        self.assertEqual(clip.value, "saved-user-clip")

        # Windows auto mode: <=500 chars uses KEYEVENTF_UNICODE directly without touching clipboard
        eng_w, _, clip_w, inp_w, _, _, _ = self._make_engine(active_app="powershell")
        eng_w._is_windows = True
        eng_w._is_macos = False
        eng_w.tool_act({
            "steps": [{"op": "type", "text": "echo 'hello world from windows unicode typing'"}],
            "settle": "none",
            "verify_change": False,
            "observe": "none",
        })
        self.assertIn(("type_keys", "echo 'hello world from windows unicode typing'"), inp_w.events)
        self.assertEqual(clip_w.value, "saved-user-clip")

        # Windows explicit paste mode: classic PowerShell/cmd uses ctrl+v, Windows Terminal uses ctrl+shift+v
        eng_w.tool_act({
            "steps": [{"op": "type", "text": "pasted-ps", "mode": "paste"}],
            "settle": "none",
            "verify_change": False,
            "observe": "none",
        })
        self.assertIn(("hotkey", ("ctrl+v", 1)), inp_w.events)
        self.assertEqual(clip_w.value, "saved-user-clip")

        eng_wt, _, clip_wt, inp_wt, _, _, _ = self._make_engine(active_app="windowsterminal")
        eng_wt._is_windows = True
        eng_wt._is_macos = False
        eng_wt.tool_act({
            "steps": [{"op": "type", "text": "pasted-wt", "mode": "paste"}],
            "settle": "none",
            "verify_change": False,
            "observe": "none",
        })
        self.assertIn(("hotkey", ("ctrl+shift+v", 1)), inp_wt.events)
        self.assertEqual(clip_wt.value, "saved-user-clip")

        # macOS auto mode uses CGEventKeyboardSetUnicodeString; clear=True uses cmd+a; paste uses cmd+v
        eng_m, _, clip_m, inp_m, _, _, _ = self._make_engine(active_app="Terminal")
        eng_m._is_windows = False
        eng_m._is_macos = True
        eng_m.tool_act({
            "steps": [
                {"op": "type", "text": "echo 'hello macos unicode typing'", "clear": True},
                {"op": "type", "text": "pasted-mac", "mode": "paste"},
            ],
            "settle": "none",
            "verify_change": False,
            "observe": "none",
        })
        self.assertIn(("hotkey", ("cmd+a", 1)), inp_m.events)
        self.assertIn(("type_keys", "echo 'hello macos unicode typing'"), inp_m.events)
        self.assertIn(("hotkey", ("cmd+v", 1)), inp_m.events)
        self.assertEqual(clip_m.value, "saved-user-clip")

    def test_mcp_protocol_7_tools_and_audit_log(self):
        with tempfile.TemporaryDirectory() as td:
            audit_file = os.path.join(td, "audit.jsonl")
            os.environ["COMPUTER_USE_AUDIT_LOG"] = audit_file
            try:
                eng, *_ = self._make_engine()
                srv = mcp.MCPServer(engine=eng)
                r1 = srv.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
                self.assertEqual(r1["result"]["serverInfo"]["name"], "computer-use")
                r2 = srv.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
                self.assertEqual(len(r2["result"]["tools"]), 7)
                r3 = srv.handle_request({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "desktop_status", "arguments": {}}})
                self.assertFalse(r3["result"]["isError"])
                with open(audit_file, encoding="utf-8") as f:
                    rec = json.loads(f.readline())
                self.assertEqual(rec["tool"], "desktop_status")
            finally:
                os.environ.pop("COMPUTER_USE_AUDIT_LOG", None)

    def test_stdio_subprocess_roundtrip(self):
        reqs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "desktop_status", "arguments": {}}},
        ]
        payload = "".join(json.dumps(r) + "\n" for r in reqs)
        with subprocess.Popen(
            [sys.executable, str(SCRIPTS / "computer_use_mcp.py")],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        ) as proc:
            stdout, stderr = proc.communicate(payload, timeout=20)
            self.assertEqual(proc.returncode, 0, msg=stderr)
            lines = [json.loads(line) for line in stdout.splitlines() if line.strip()]
            self.assertEqual(len(lines), 3, msg=stderr)
            self.assertEqual(len(lines[1]["result"]["tools"]), 7)
            status = json.loads(lines[2]["result"]["content"][0]["text"])
            self.assertIn("backends", status)
            self.assertIn("ocr", status["backends"])

    def test_fast_ocr_phrase_matching_and_compact_format(self):
        words = [
            {"text": "Save", "x": 100, "y": 40, "w": 42, "h": 18, "conf": 95.0},
            {"text": "Changes", "x": 150, "y": 41, "w": 68, "h": 18, "conf": 92.0},
            # Far-right column on same visual row (>160px away -> must NOT merge as phrase with "Save")
            {"text": "Cancel", "x": 600, "y": 40, "w": 56, "h": 18, "conf": 96.0},
            {"text": "Settings", "x": 100, "y": 90, "w": 70, "h": 18, "conf": 91.0},
            {"text": "SettingsPanelExtra", "x": 300, "y": 90, "w": 140, "h": 18, "conf": 99.0},
        ]
        # Exact word beats longer substring even with slightly lower confidence
        hit_s = fast_ocr.match_ocr_phrase(words, "Settings")
        self.assertIsNotNone(hit_s)
        self.assertEqual(hit_s["match_type"], "exact")
        self.assertEqual(hit_s["center"], [135, 99])

        # Multi-word contiguous phrase bounding box
        hit_p = fast_ocr.match_ocr_phrase(words, "save changes")
        self.assertIsNotNone(hit_p)
        self.assertEqual(hit_p["match_type"], "phrase_exact")
        self.assertEqual(hit_p["bbox"], [100, 40, 118, 19])
        self.assertEqual(hit_p["center"], [159, 49])

        # Wide horizontal gap rejects cross-column false phrase
        self.assertIsNone(fast_ocr.match_ocr_phrase(words, "changes cancel"))

        # Compact formatter splits wide gaps into separate clickable [x,y] entries
        compact = fast_ocr.format_ocr_compact(words)
        self.assertIn('[159,49] "Save Changes"', compact)
        self.assertIn('[628,49] "Cancel"', compact)

    def test_compound_ops_inline_ocr_and_hot_reload(self):
        ocr_words = [
            {"text": "Search", "x": 400, "y": 100, "w": 60, "h": 20, "conf": 94.0},
            {"text": "Accept", "x": 500, "y": 240, "w": 60, "h": 20, "conf": 95.0},
            {"text": "All", "x": 568, "y": 240, "w": 24, "h": 20, "conf": 93.0},
        ]
        # First OCR call empty, second call reveals "Accept All" -> wait_and_click must poll and click immediately
        fake_ocr = FakeOCR(responses=[[], ocr_words])
        eng, wm, clip, inp, ax, ov, bg = self._make_engine(elements=[], ocr=fake_ocr)

        # wait_and_click + click_and_type + open_url + keys + repeat in ONE call!
        eng._is_windows = False
        eng._is_macos = False
        blocks = eng.tool_act({
            "observe": "none",
            "steps": [
                {"op": "wait_and_click", "text": "Accept All", "poll_ms": 20, "timeout_ms": 500, "smooth": False},
                {"op": "click_and_type", "target": "Search", "text": "rust", "submit": True, "smooth": False},
                {"op": "open_url", "url": "https://example.com", "new_tab": True, "smooth": False},
                {"op": "keys", "sequence": ["ctrl+a", "ctrl+c"], "delay_ms": 0},
                {"op": "repeat", "count": 3, "delay_ms": 0, "steps": [{"op": "key", "keys": "down"}]},
            ],
        })
        self.assertIn("5/5 ok", blocks[0]["text"])
        self.assertIn(("click", (546, 250, "left", 1, None)), inp.events)
        self.assertIn(("click", (430, 110, "left", 1, None)), inp.events)
        self.assertIn(("type_keys", "rust"), inp.events)
        self.assertIn(("hotkey", ("ctrl+t", 1)), inp.events)
        self.assertIn(("type_keys", "https://example.com"), inp.events)
        self.assertEqual(inp.events.count(("hotkey", ("down", 1))), 3)

        # desktop_observe(mode="ocr") returns clickable text coords with ZERO image block!
        obs = eng.tool_observe({"mode": "ocr"})
        self.assertEqual(len(obs), 1)
        self.assertIn("OCR_TEXT", obs[0]["text"])
        self.assertIn('[430,110] "Search"', obs[0]["text"])

        # In hybrid mode on sparse-AX apps, >=5 OCR words returns inline OCR_TEXT with ZERO image offload!
        rich_ocr = FakeOCR(responses=[[
            {"text": "Create", "x": 100, "y": 100, "w": 50, "h": 18, "conf": 95.0},
            {"text": "My", "x": 158, "y": 100, "w": 22, "h": 18, "conf": 95.0},
            {"text": "Own", "x": 186, "y": 100, "w": 32, "h": 18, "conf": 95.0},
            {"text": "Server", "x": 224, "y": 100, "w": 48, "h": 18, "conf": 95.0},
            {"text": "Cancel", "x": 100, "y": 200, "w": 52, "h": 18, "conf": 95.0},
        ]])
        eng2, *_ = self._make_engine(elements=[], ocr=rich_ocr)
        obs_h = eng2.tool_observe({"mode": "hybrid"})
        self.assertEqual(len(obs_h), 1)
        self.assertIn("SCREENSHOT_PATH:", obs_h[0]["text"])
        self.assertIn("Create My Own Server", obs_h[0]["text"])
        act_a = eng2.tool_act({"steps": [{"op": "wait", "ms": 0}], "observe": "auto"})
        self.assertEqual(len(act_a), 1)
        self.assertIn("SCREENSHOT_PATH:", act_a[0]["text"])
        # Verify offset_x / offset_y shifts text click coordinates cleanly (e.g. input box 28px below label)
        eng2_blocks = eng2.tool_act({
            "observe": "none",
            "steps": [{"op": "click", "text": "Cancel", "offset_x": 15, "offset_y": 28, "smooth": False}],
        })
        self.assertIn("1/1 ok", eng2_blocks[0]["text"])
        self.assertIn("[141,237]", eng2_blocks[0]["text"])
        # Explicit screenshot=True still attaches the JPEG image!
        obs_v = eng2.tool_observe({"mode": "hybrid", "screenshot": True})
        self.assertEqual(len(obs_v), 2)
        self.assertEqual(obs_v[1]["type"], "image")

        # Verify wait(gone=...) exits immediately once text disappears from OCR
        gone_ocr = FakeOCR(responses=[[{"text": "Create", "x": 100, "y": 100, "w": 50, "h": 18, "conf": 95.0}], []])
        eng3, *_ = self._make_engine(elements=[], ocr=gone_ocr)
        gone_res = eng3.tool_act({
            "observe": "none",
            "steps": [{"op": "wait", "gone": "Create", "timeout_ms": 1000}],
        })
        self.assertIn('"gone":true', gone_res[0]["text"])

        # Verify script mtime tracker works cleanly for in-process hot-reload
        mtimes = mcp.MCPServer._script_mtimes()
        self.assertIn("computer_use_mcp.py", mtimes)

    def test_wait_text_diff_crop_prevents_stale_preclick_match(self):
        # Regression test for Discord "Create Role" -> wait(text="Permissions"):
        # Pre-click page has stale "Default permissions"; must NOT match while screen hasn't painted,
        # and once new pane paints (<72% of window), must OCR ONLY the changed crop!
        w, h = 1000, 700
        old_arr = np.full((h, w, 4), 40, dtype=np.uint8)
        old_arr[:, :, 3] = 255
        new_arr = old_arr.copy()
        new_arr[120:460, 520:920, :3] = 220  # Newly painted right pane (~19% of window)

        class SeqCapture:
            backend = "kwin-sim"
            diff_frames = capture.ScreenCapture.diff_frames

            def __init__(self):
                self._last_frame = None
                self.calls = 0

            def capture(self, scope="screen", area=None, window_id=None, active_rect=None, include_cursor=True):
                self.calls += 1
                # Call 1 = pre-step snapshot (old), calls 2-3 = still painting (old), call 4+ = painted (new)
                arr = old_arr if self.calls <= 3 else new_arr
                if area is not None:
                    ax, ay, aw, ah = area
                    sub = arr[ay:ay + ah, ax:ax + aw, :].copy()
                    return capture.Frame(sub, ax, ay, sub.shape[1], sub.shape[0], 1.0, "kwin-sim", 0.5)
                return capture.Frame(arr.copy(), 0, 0, w, h, 1.0, "kwin-sim", 0.5)

        class TrackingOCR:
            available = True
            backend_name = "mock-track"

            def __init__(self):
                self.scanned_sizes: list[tuple[int, int]] = []

            def scan_frame(self, frame, *, min_conf=35.0):
                self.scanned_sizes.append((frame.width, frame.height))
                # If scanning full old frame -> would falsely return stale "Permissions" at (888, 651)
                if frame.width == w and frame.height == h:
                    return [{"text": "Permissions", "x": 850, "y": 640, "w": 76, "h": 22, "conf": 95.0}]
                # Cropped newly painted right pane -> returns NEW "Permissions" tab at (720, 250)
                return [{"text": "Permissions", "x": 680, "y": 240, "w": 80, "h": 20, "conf": 96.0}]

            def find_text(self, frame, query):
                return fast_ocr.match_ocr_phrase(self.scan_frame(frame), query)

            def close(self):
                pass

        cap = SeqCapture()
        t_ocr = TrackingOCR()
        eng, *_ = self._make_engine(elements=[], ocr=t_ocr)
        eng.capture = cap
        eng.windows._active.update({"x": 0, "y": 0, "w": w, "h": h})

        blocks = eng.tool_act({
            "observe": "none",
            "steps": [
                {"op": "click", "x": 600, "y": 300, "smooth": False},
                {"op": "wait", "text": "Permissions", "poll_ms": 18, "timeout_ms": 1500},
            ],
        })
        txt = blocks[0]["text"]
        self.assertIn("2/2 ok", txt)
        self.assertIn("ocr-popup(exact)", txt)
        self.assertIn("[720,250]", txt)
        # Must NEVER have scanned the full 1000x700 old frame!
        self.assertEqual(len(t_ocr.scanned_sizes), 1)
        self.assertLess(t_ocr.scanned_sizes[0][0], w)
        self.assertLess(t_ocr.scanned_sizes[0][1], h)

    def test_wait_gone_bbox_lock_and_pixel_diff_gate(self):
        # Verify wait(gone=...) locks onto the text's tight bbox, skips OCR while unchanged,
        # and verifies disappearance with a single tiny-crop OCR when pixels change!
        w, h = 1000, 700
        open_arr = np.full((h, w, 4), 40, dtype=np.uint8)
        open_arr[:, :, 3] = 255
        open_arr[300:328, 400:540, :3] = 230  # Modal button text region
        closed_arr = np.full((h, w, 4), 40, dtype=np.uint8)
        closed_arr[:, :, 3] = 255

        class GoneCapture:
            backend = "kwin-sim"
            diff_frames = capture.ScreenCapture.diff_frames

            def __init__(self):
                self._last_frame = None
                self.area_calls: list[tuple[int, int, int, int] | None] = []

            def capture(self, scope="screen", area=None, window_id=None, active_rect=None, include_cursor=True):
                self.area_calls.append(area)
                # Calls 1-3: modal open; Call 4+: modal closed!
                arr = open_arr if len(self.area_calls) <= 3 else closed_arr
                if area is not None:
                    ax, ay, aw, ah = area
                    sub = arr[ay:ay + ah, ax:ax + aw, :].copy()
                    return capture.Frame(sub, ax, ay, sub.shape[1], sub.shape[0], 1.0, "kwin-sim", 0.2)
                return capture.Frame(arr.copy(), 0, 0, w, h, 1.0, "kwin-sim", 0.2)

        class GoneOCR:
            available = True
            backend_name = "mock-gone"

            def __init__(self):
                self.scans: list[tuple[int, int]] = []

            def scan_frame(self, frame, *, min_conf=35.0):
                self.scans.append((frame.width, frame.height))
                # If bright button pixels are present, return "Create Channel"; otherwise empty!
                if int((frame.rgba[:, :, 1] > 180).sum()) > 50:
                    return [
                        {"text": "Create", "x": 400, "y": 300, "w": 64, "h": 28, "conf": 96.0},
                        {"text": "Channel", "x": 470, "y": 300, "w": 70, "h": 28, "conf": 95.0},
                    ]
                return []

            def find_text(self, frame, query):
                return fast_ocr.match_ocr_phrase(self.scan_frame(frame), query)

            def close(self):
                pass

        cap = GoneCapture()
        g_ocr = GoneOCR()
        eng, *_ = self._make_engine(elements=[], ocr=g_ocr)
        eng.capture = cap
        eng.windows._active.update({"x": 0, "y": 0, "w": w, "h": h})

        blocks = eng.tool_act({
            "observe": "none",
            "steps": [{"op": "wait", "gone": "Create Channel", "timeout_ms": 1500}],
        })
        self.assertIn('"gone":true', blocks[0]["text"])
        # Exactly 2 OCR scans total: initial active-window locate + 1 tiny-crop verify (0 OCR while unchanged!)
        self.assertEqual(len(g_ocr.scans), 2)
        self.assertEqual(g_ocr.scans[0], (w, h))
        self.assertLess(g_ocr.scans[1][0], 250)
        self.assertLess(g_ocr.scans[1][1], 120)

    def test_cursor_overlay_glide_to_is_non_blocking(self):
        # Even with a long 250ms glide animation, glide_to() must return in <10ms (async on overlay thread)
        ov = cursor_overlay.CursorOverlay()
        ov._enabled = True
        ov._ensure_started = lambda: None  # Test pure glide_to state machine without opening a native window
        try:
            t0 = time.perf_counter()
            ov.glide_to(800, 600, label="Click", duration_ms=250, from_pos=(100, 100))
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.assertLess(elapsed_ms, 15.0)
            self.assertEqual((ov._anim_tx, ov._anim_ty), (800.0, 600.0))
            self.assertGreater(ov._anim_dur, 0.0)
        finally:
            ov.close()

    @unittest.skipUnless(sys.platform.startswith("linux") and fast_ocr.FastOCR().available, "Requires Linux with Cairo + libtesseract")
    def test_live_libtesseract_ocr_on_cairo_dark_ui(self):
        import cairo
        # Regression test for real Discord layout: dark app background + white modal + blurple button!
        w, h = 760, 420
        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)
        ctx = cairo.Context(surf)
        # Dark Discord background (#1e1f22)
        ctx.set_source_rgb(0.118, 0.122, 0.133)
        ctx.paint()
        ctx.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        ctx.set_font_size(20.0)
        ctx.set_source_rgb(0.92, 0.93, 0.96)
        ctx.move_to(24, 60)
        ctx.show_text("Sidebar Settings")
        # Dim Discord-style placeholder text (#6d6f78 on #1e1f22)
        ctx.set_font_size(15.0)
        ctx.set_source_rgb(0x6d / 255.0, 0x6f / 255.0, 0x78 / 255.0)
        ctx.move_to(24, 115)
        ctx.show_text("Search permissions")
        # Bright WHITE modal dialog (#ffffff) in the center (must NOT be inverted to black!)
        ctx.set_source_rgb(1.0, 1.0, 1.0)
        ctx.rectangle(240, 60, 380, 300)
        ctx.fill()
        ctx.set_source_rgb(0.08, 0.09, 0.11)
        ctx.set_font_size(22.0)
        ctx.move_to(280, 145)
        ctx.show_text("Create My Own")
        ctx.move_to(280, 210)
        ctx.show_text("For me and my friends")
        # Blurple button (#5865f2) with white text inside the white modal!
        ctx.set_source_rgb(0.345, 0.396, 0.949)
        ctx.rectangle(460, 285, 130, 46)
        ctx.fill()
        ctx.set_source_rgb(1.0, 1.0, 1.0)
        ctx.move_to(488, 315)
        ctx.show_text("Create")
        surf.flush()
        bgra = np.frombuffer(surf.get_data(), dtype=np.uint8).reshape((h, w, 4))
        rgba = bgra[:, :, [2, 1, 0, 3]].copy()
        frame = capture.Frame(rgba=rgba, origin_x=200, origin_y=100, width=w, height=h, scale=1.0, backend="synthetic", capture_ms=0.1)

        ocr = fast_ocr.FastOCR(workers=4)
        try:
            # Dark sidebar text + dim placeholder text (#6d6f78 on #1e1f22)
            hit_dark = ocr.find_text(frame, "Sidebar Settings")
            self.assertIsNotNone(hit_dark, "Failed to detect light text on dark sidebar")
            hit_dim = ocr.find_text(frame, "Search permissions")
            self.assertIsNotNone(hit_dim, "Failed to detect dim placeholder text on dark background")
            # White modal text over dark background
            hit_modal = ocr.find_text(frame, "Create My Own")
            self.assertIsNotNone(hit_modal, "Failed to detect dark text inside white modal over dark app!")
            self.assertTrue(440 <= hit_modal["center"][0] <= 760, f"Unexpected modal cx={hit_modal['center']}")
            self.assertTrue(210 <= hit_modal["center"][1] <= 270, f"Unexpected modal cy={hit_modal['center']}")
            # Blurple button inside white modal (isolated button beats "Create" inside "Create My Own")
            hit_btn = ocr.find_text(frame, "Create")
            self.assertIsNotNone(hit_btn, "Failed to detect white text on blurple Create button inside white modal!")
            self.assertTrue(640 <= hit_btn["center"][0] <= 790, f"Expected isolated Create button, got {hit_btn}")
            # Second call hits frame fingerprint cache in <2 ms
            t0 = time.perf_counter()
            hit2 = ocr.find_text(frame, "For me and my friends")
            self.assertIsNotNone(hit2)
            self.assertLess((time.perf_counter() - t0) * 1000.0, 5.0)
        finally:
            ocr.close()

        # Also verify memfd+mmap isolated OMP_THREAD_LIMIT=1 helper worker works cleanly with zero leaks
        if hasattr(os, "memfd_create"):
            iso = fast_ocr._IsolatedOCRClient(workers=4)
            try:
                self.assertTrue(iso.start())
                ws = iso.scan_gray(np.ascontiguousarray(rgba[:, :, 1]), 200, 100, 1.0, 35.0)
                self.assertIsNotNone(ws)
                hit_iso = fast_ocr.match_ocr_phrase(ws, "Create My Own")
                self.assertIsNotNone(hit_iso)
            finally:
                iso.close()

    def test_fast_ocr_ensure_init_exception_no_deadlock_or_handle_leak(self):
        class _Fn:
            def __init__(self, fn):
                self._fn = fn
                self.argtypes = None
                self.restype = None

            def __call__(self, *args):
                return self._fn(*args)

        ocr = fast_ocr.FastOCR(workers=3)
        created: list[int] = []
        deleted: list[tuple[int, bool]] = []
        init_calls = 0

        def fake_create():
            handle = 1001 + len(created)
            created.append(handle)
            return handle

        def fake_init3(handle, data_dir, lang):
            nonlocal init_calls
            init_calls += 1
            if init_calls == 2:
                raise RuntimeError("simulated Tesseract init failure")
            return 0

        def fake_delete(handle):
            deleted.append((int(handle), ocr._lock.locked()))

        class _FakeLib:
            def __init__(self):
                self.TessBaseAPICreate = _Fn(fake_create)
                self.TessBaseAPIInit3 = _Fn(fake_init3)
                self.TessBaseAPISetVariable = _Fn(lambda *a: True)
                self.TessBaseAPISetPageSegMode = _Fn(lambda *a: None)
                self.TessBaseAPISetImage = _Fn(lambda *a: None)
                self.TessBaseAPISetSourceResolution = _Fn(lambda *a: None)
                self.TessBaseAPIGetTsvText = _Fn(lambda *a: 0)
                self.TessDeleteText = _Fn(lambda *a: None)
                self.TessBaseAPIDelete = _Fn(fake_delete)

        result: list[bool] = []
        try:
            with (
                mock.patch.object(fast_ocr, "_omp_is_clean", return_value=True),
                mock.patch.object(fast_ocr, "_silence_leptonica", return_value=None),
                mock.patch.object(ocr, "_find_lib", return_value="fake-tesseract"),
                mock.patch.object(ocr, "_find_tessdata_dir", return_value=None),
                mock.patch.object(fast_ocr.ctypes, "CDLL", return_value=_FakeLib()),
            ):
                t = threading.Thread(target=lambda: result.append(ocr._ensure_init()), daemon=True)
                t.start()
                t.join(timeout=1.0)
                self.assertFalse(t.is_alive(), "FastOCR._ensure_init() deadlocked on exception cleanup")

            self.assertEqual(result, [False])
            self.assertTrue(ocr._init_done)
            self.assertFalse(ocr._available)
            self.assertEqual(ocr._apis, [])
            self.assertIsNone(ocr._lib)
            self.assertIsNone(ocr._pool)
            self.assertFalse(ocr._lock.locked())
            self.assertEqual(created, [1001, 1002])
            self.assertEqual(deleted, [(1001, False), (1002, False)])
            # Follow-up close() must not double-delete any handle
            ocr.close()
            self.assertEqual(deleted, [(1001, False), (1002, False)])
        finally:
            ocr.close()

    def test_fast_ocr_scan_frame_cache_respects_min_conf(self):
        ocr = fast_ocr.FastOCR(workers=2)
        raw_words = [
            {"text": "Confirm", "x": 20, "y": 20, "w": 60, "h": 18, "conf": 92.0},
            {"text": "Hint", "x": 100, "y": 20, "w": 40, "h": 18, "conf": 42.0},
        ]
        scan_confs: list[float] = []

        def fake_scan(green_u8, ox, oy, sc, min_conf):
            scan_confs.append(min_conf)
            return [w for w in raw_words if w["conf"] >= min_conf]

        frame = SyntheticCapture._make_frame(160, 100, (30, 40, 50, 255))
        try:
            ocr._init_done = True
            ocr._available = True
            ocr._lib = object()
            ocr._apis = [1]
            with mock.patch.object(ocr, "_scan_green_inprocess", side_effect=fake_scan):
                hi_1 = ocr.scan_frame(frame, min_conf=80.0)
                hi_2 = ocr.scan_frame(frame, min_conf=80.0)
                lo_1 = ocr.scan_frame(frame, min_conf=35.0)
                lo_2 = ocr.scan_frame(frame, min_conf=35.0)

            self.assertEqual([w["text"] for w in hi_1], ["Confirm"])
            self.assertEqual([w["text"] for w in hi_2], ["Confirm"])
            self.assertEqual([w["text"] for w in lo_1], ["Confirm", "Hint"])
            self.assertEqual([w["text"] for w in lo_2], ["Confirm", "Hint"])
            self.assertEqual(scan_confs, [80.0, 35.0])
        finally:
            ocr._lib = None
            ocr._apis = []
            ocr.close()

    def test_uinput_driver_close_serializes_with_prewarm_and_prevents_leak(self):
        drv = uinput_driver.InputDriver(screen_size_fn=lambda: (1920, 1080))
        drv2 = uinput_driver.InputDriver(screen_size_fn=lambda: (1920, 1080))
        in_open = threading.Event()
        allow_finish = threading.Event()
        close_done = threading.Event()

        next_fd = 700
        opened_fds: list[int] = []
        destroyed_fds: list[int] = []
        closed_fds: list[int] = []

        real_access = os.access
        real_open = os.open
        real_close = os.close
        real_sleep = time.sleep

        class _FakeFcntl:
            @staticmethod
            def ioctl(fd, req, *args):
                if req == uinput_driver.UI_DEV_DESTROY:
                    destroyed_fds.append(fd)
                return 0

        def fake_access(path, mode):
            if path == "/dev/uinput":
                return True
            return real_access(path, mode)

        def fake_open(path, flags, *args, **kwargs):
            nonlocal next_fd
            if path == "/dev/uinput":
                next_fd += 1
                opened_fds.append(next_fd)
                return next_fd
            return real_open(path, flags, *args, **kwargs)

        def fake_sleep(secs):
            if threading.current_thread().name == "agcu-uinput-prewarm":
                in_open.set()
                allow_finish.wait(timeout=2.0)
                return
            real_sleep(secs)

        def fake_close(fd):
            if fd in opened_fds:
                closed_fds.append(fd)
                return
            real_close(fd)

        try:
            with (
                mock.patch.object(uinput_driver, "fcntl", _FakeFcntl),
                mock.patch.object(uinput_driver.os, "access", side_effect=fake_access),
                mock.patch.object(uinput_driver.os, "open", side_effect=fake_open),
                mock.patch.object(uinput_driver.os, "close", side_effect=fake_close),
                mock.patch.object(uinput_driver.time, "sleep", side_effect=fake_sleep),
            ):
                drv.prewarm()
                self.assertTrue(
                    in_open.wait(timeout=1.0),
                    f"prewarm did not reach device open (error={drv._uinput_error!r})",
                )

                close_thread = threading.Thread(
                    target=lambda: (drv.close(), close_done.set()),
                    daemon=True,
                )
                close_thread.start()
                self.assertFalse(close_done.wait(timeout=0.05), "close() returned before in-flight prewarm finished")

                allow_finish.set()
                close_thread.join(timeout=1.0)
                self.assertTrue(close_done.is_set(), "close() did not finish after prewarm released lock")

                self.assertTrue(drv._closed)
                self.assertIsNone(drv._ptr_fd)
                self.assertIsNone(drv._kbd_fd)
                self.assertEqual(opened_fds, [701, 702])
                self.assertEqual(destroyed_fds, [701, 702])
                self.assertEqual(closed_fds, [701, 702])
                # Closed driver must never reopen /dev/uinput
                self.assertFalse(drv._ensure_uinput())
                self.assertEqual(opened_fds, [701, 702])

                # Calling close() before prewarm() prevents any /dev/uinput open
                drv2.close()
                drv2.prewarm()
                self.assertFalse(drv2._ensure_uinput())
                self.assertEqual(opened_fds, [701, 702])
        finally:
            allow_finish.set()
            drv._ptr_fd = None
            drv._kbd_fd = None
            drv._closed = True
            drv2._ptr_fd = None
            drv2._kbd_fd = None
            drv2._closed = True

    def test_shutdown_flushes_pending_clipboard_restore(self):
        eng, wm, clip, inp, ax, ov, bg = self._make_engine(active_app="kate")
        clip.backend = "wl-copy"
        real_timer = threading.Timer

        with mock.patch.object(
            mcp.threading,
            "Timer",
            side_effect=lambda interval, fn, *a, **kw: real_timer(5.0, fn, *a, **kw),
        ):
            eng._type_with_atomic_paste("temporary-paste-payload", wm._active)

        pending_timer = eng._clip_restore_timer
        self.assertIsNotNone(pending_timer)
        self.assertEqual(clip.value, "temporary-paste-payload")
        self.assertEqual(eng._clip_saved_orig, "saved-user-clip")

        eng.shutdown()

        self.assertEqual(clip.value, "saved-user-clip")
        self.assertIsNone(eng._clip_saved_orig)
        self.assertIsNone(eng._clip_restore_timer)
        self.assertTrue(pending_timer.finished.is_set())
        self.assertEqual(clip.history, ["temporary-paste-payload", "saved-user-clip"])

        # Repeated shutdown must not clobber clipboard written later
        clip.set_text("user-new-clip")
        eng.shutdown()
        self.assertEqual(clip.value, "user-new-clip")

    def test_resolve_point_action_type_and_drag_prefix_guard(self):
        ocr = FakeOCR(responses=[[{"text": "Search", "x": 400, "y": 100, "w": 60, "h": 20, "conf": 95.0}]])
        eng, wm, clip, inp, ax, ov, bg = self._make_engine(elements=[], ocr=ocr)

        # action="type" without op must type directly instead of searching AX/OCR for the text value
        blocks = eng.tool_act({
            "observe": "none",
            "settle": "none",
            "steps": [{"action": "type", "text": "hello-alias"}],
        })
        self.assertIn("1/1 ok", blocks[0]["text"])
        self.assertIn(("type_keys", "hello-alias"), inp.events)
        self.assertEqual([ev for ev in inp.events if ev[0] == "click"], [])
        self.assertIsNone(eng.resolve_point({"action": "type", "text": "never-on-screen"}, required=False))

        # Explicit text_target with action="type" still resolves the target box
        self.assertEqual(
            eng.resolve_point({"action": "type", "text_target": "Search", "text": "query"}, required=False),
            (430, 110),
        )

        # Drag prefix ("to_") must never fall through to unprefixed text_target
        with self.assertRaisesRegex(ValueError, "Missing target"):
            eng.resolve_point(
                {"op": "drag", "from_x": 10, "from_y": 20, "text_target": "Search"},
                prefix="to_",
                required=True,
            )

    def test_scroll_invalid_direction_before_move_and_cursor_restore_on_errors(self):
        # InputDriver.scroll() validates direction before moving the cursor
        drv = uinput_driver.InputDriver(screen_size_fn=lambda: (1920, 1080))
        moves: list[tuple[int, int]] = []
        try:
            with mock.patch.object(drv, "move", side_effect=lambda x, y: moves.append((x, y)) or (x, y)):
                with self.assertRaises(ValueError):
                    drv.scroll(direction="diagonal", clicks=3, x=250, y=350)
            self.assertEqual(moves, [])
        finally:
            drv.close()

        # click, drag, and scroll must all restore the user's physical cursor when input raises
        cases = (
            ("click", {"op": "click", "x": 300, "y": 200, "smooth": False}),
            ("drag", {"op": "drag", "from_x": 100, "from_y": 100, "to_x": 300, "to_y": 200, "smooth": False}),
            ("scroll", {"op": "scroll", "x": 300, "y": 200, "direction": "down", "clicks": 3, "smooth": False}),
        )
        for method_name, step in cases:
            eng, wm, clip, inp, ax, ov, bg = self._make_engine()
            wm._cursor = (1500, 900)
            with mock.patch.object(inp, method_name, side_effect=RuntimeError(f"{method_name}-failed")):
                blocks = eng.tool_act({
                    "observe": "none",
                    "settle": "none",
                    "steps": [step],
                })
            self.assertIn("0/1 ok", blocks[0]["text"], msg=f"case={method_name}")
            self.assertIn(f"{method_name}-failed", blocks[0]["text"], msg=f"case={method_name}")
            self.assertEqual(inp.events[-1], ("move", (1500, 900)), msg=f"cursor stranded after {method_name} error")

    def test_background_wait_and_click_offsets_and_bg_wait_ops(self):
        base_frame = SyntheticCapture._make_frame(320, 200, (20, 20, 20, 255))
        changed_frame = SyntheticCapture._make_frame(320, 200, (20, 20, 20, 255))
        changed_frame.rgba[40:120, 60:200, :3] = (240, 240, 240)

        class SeqBackground(FakeBackground):
            def __init__(self, frames: list[capture.Frame]):
                super().__init__()
                self._frames = list(frames)
                self._cap_idx = 0

            def capture(self, area=None):
                f = self._frames[min(self._cap_idx, len(self._frames) - 1)]
                self._cap_idx += 1
                return f

        # 1. Background wait_and_click applies offset_x / offset_y before background.click()
        ocr_click = FakeOCR(responses=[[{"text": "Email", "x": 100, "y": 80, "w": 50, "h": 20, "conf": 95.0}]])
        eng, _, _, _, _, _, bg = self._make_engine(elements=[], ocr=ocr_click)
        res_click = eng.tool_act({
            "background": True,
            "observe": "none",
            "settle": "none",
            "steps": [{"op": "wait_and_click", "text": "Email", "offset_x": 15, "offset_y": 28, "poll_ms": 20, "timeout_ms": 500}],
        })
        self.assertIn("1/1 ok", res_click[0]["text"])
        self.assertIn("[140,118]", res_click[0]["text"])
        self.assertIn(("click", (140, 118, "left", 1)), bg.events)

        # 2. Background wait(text=...) polls until OCR text appears
        ocr_text = FakeOCR(responses=[[], [{"text": "Ready", "x": 200, "y": 100, "w": 60, "h": 20, "conf": 96.0}]])
        eng_t, *_ = self._make_engine(elements=[], ocr=ocr_text)
        res_text = eng_t.tool_act({
            "background": True,
            "observe": "none",
            "settle": "none",
            "steps": [{"op": "wait", "text": "Ready", "poll_ms": 18, "timeout_ms": 1000}],
        })
        self.assertIn("1/1 ok", res_text[0]["text"])
        self.assertIn('"found":true', res_text[0]["text"])
        self.assertIn("[230,110]", res_text[0]["text"])

        # 3. Background wait(gone=...) polls until OCR text disappears
        ocr_gone = FakeOCR(responses=[[{"text": "Spinner", "x": 100, "y": 100, "w": 60, "h": 20, "conf": 94.0}], []])
        eng_g, *_ = self._make_engine(elements=[], ocr=ocr_gone)
        res_gone = eng_g.tool_act({
            "background": True,
            "observe": "none",
            "settle": "none",
            "steps": [{"op": "wait", "gone": "Spinner", "poll_ms": 18, "timeout_ms": 1000}],
        })
        self.assertIn("1/1 ok", res_gone[0]["text"])
        self.assertIn('"gone":true', res_gone[0]["text"])

        # 4. Background wait(change=True) diffs background.capture() frames until pixels change
        eng_c, *_ = self._make_engine(elements=[])
        eng_c.background = SeqBackground([base_frame, base_frame, changed_frame])
        res_change = eng_c.tool_act({
            "background": True,
            "observe": "none",
            "settle": "none",
            "steps": [{"op": "wait", "change": True, "poll_ms": 18, "timeout_ms": 1000, "threshold_pct": 1.0}],
        })
        self.assertIn("1/1 ok", res_change[0]["text"])
        self.assertIn('"changed":true', res_change[0]["text"])

    def test_repeat_guards_and_keys_prestep_snapshot(self):
        ocr = FakeOCR(responses=[[{"text": "Search", "x": 400, "y": 100, "w": 60, "h": 20, "conf": 95.0}]])
        eng, *_ = self._make_engine(elements=[], ocr=ocr)

        # Non-dict sub-steps in repeat fail with ValueError (foreground and background)
        fg_bad = eng.tool_act({
            "observe": "none",
            "settle": "none",
            "steps": [{"op": "repeat", "count": 2, "steps": ["not-a-dict"]}],
        })
        self.assertIn("0/1 ok", fg_bad[0]["text"])
        self.assertIn("must be an object", fg_bad[0]["text"])

        bg_bad = eng.tool_act({
            "background": True,
            "observe": "none",
            "settle": "none",
            "steps": [{"op": "repeat", "count": 2, "steps": [123]}],
        })
        self.assertIn("0/1 ok", bg_bad[0]["text"])
        self.assertIn("must be an object", bg_bad[0]["text"])

        # Deeply nested repeat hits nesting depth limit cleanly (foreground and background)
        deep_repeat = {
            "op": "repeat",
            "count": 1,
            "delay_ms": 0,
            "steps": [{
                "op": "repeat",
                "count": 1,
                "delay_ms": 0,
                "steps": [{
                    "op": "repeat",
                    "count": 1,
                    "delay_ms": 0,
                    "steps": [{"op": "key", "keys": "down"}],
                }],
            }],
        }
        fg_deep = eng.tool_act({"observe": "none", "settle": "none", "steps": [deep_repeat]})
        self.assertIn("0/1 ok", fg_deep[0]["text"])
        self.assertIn("repeat nesting limit exceeded", fg_deep[0]["text"])

        bg_deep = eng.tool_act({"background": True, "observe": "none", "settle": "none", "steps": [deep_repeat]})
        self.assertIn("0/1 ok", bg_deep[0]["text"])
        self.assertIn("repeat nesting limit exceeded", bg_deep[0]["text"])

        # op='keys' snapshots pre-step frame before a follow-up wait(text=...)
        snap_calls: list[Any] = []
        with mock.patch.object(eng, "_snapshot_pre_step", side_effect=lambda aw: snap_calls.append(aw)):
            res_keys = eng.tool_act({
                "observe": "none",
                "settle": "none",
                "steps": [
                    {"op": "keys", "sequence": ["ctrl+k"], "delay_ms": 0},
                    {"op": "wait", "text": "Search", "poll_ms": 18, "timeout_ms": 500},
                ],
            })
        self.assertIn("2/2 ok", res_keys[0]["text"])
        self.assertEqual(len(snap_calls), 1)


@unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("Xvfb"), "Requires Linux with Xvfb")
class TestLinuxXvfbBackground(unittest.TestCase):
    def test_xvfb_background_capture_and_input(self):
        import linux_bg
        bg = linux_bg.LinuxBackgroundSession()
        try:
            st = bg.start(640, 480)
            self.assertTrue(st["active"])
            f = bg.capture()
            self.assertEqual((f.width, f.height), (640, 480))
            self.assertEqual(bg.move(120, 90), (120, 90))
            self.assertEqual(bg.click(140, 110), (140, 110))
        finally:
            bg.stop()


@unittest.skipUnless(sys.platform == "win32", "Windows-only live Win32 integration tests")
class TestWindowsLiveIntegration(unittest.TestCase):
    def test_win32_windows_capture_clipboard_uia_overlay(self):
        wm = win32_backend.WinWindowManager()
        vx, vy, vw, vh = wm.virtual_bounds()
        self.assertGreater(vw, 0)
        self.assertGreater(vh, 0)
        st = wm.state()
        self.assertIn("windows", st)

        # Clipboard roundtrip with Unicode + emoji (restore previous value)
        cb = win32_backend.WinClipboard()
        prev = cb.get_text()
        try:
            sample = "computer-use Win32 test \u00a3 \u2713 \U0001F680"
            cb.set_text(sample)
            self.assertEqual(cb.get_text(), sample)
        finally:
            cb.set_text(prev)

        # GDI BitBlt + GDI+ JPEG & PNG encode with grid & Set-of-Marks
        cap = win32_backend.WinScreenCapture(virtual_bounds_fn=wm.virtual_bounds)
        f = cap.capture(scope="area", area=(vx, vy, min(400, vw), min(300, vh)))
        self.assertGreater(f.width, 0)
        enc_jpg = cap.encode(f, max_width=320, fmt="jpeg", quality=75, grid=True, cursor=(vx + 50, vy + 50), annotations=[{"ref": 1, "bbox": (vx + 10, vy + 10, 80, 30)}])
        self.assertTrue(base64.b64decode(enc_jpg["data_b64"]).startswith(b"\xff\xd8\xff"))
        enc_png = cap.encode(f, max_width=320, fmt="png")
        self.assertTrue(base64.b64decode(enc_png["data_b64"]).startswith(b"\x89PNG"))

        # UI Automation COM init + snapshot
        uia = win32_backend.WinA11yTree()
        self.assertTrue(uia.available)
        snap = uia.snapshot(diff=False)
        self.assertTrue(snap["available"])
        uia.close()

        # Second layered overlay instance must NOT crash with UAF after first closes!
        for _ in range(2):
            ov = cursor_overlay._Win32LayeredOverlay()
            try:
                self.assertTrue(ov.ready)
                ov.render(200.0, 200.0, 1.0, "AI", [], 1.0)
            finally:
                ov.close()

        # Verify GDI+ JPEG ends cleanly at EOI (0xFFD9) and PNG ends at IEND with no GlobalSize garbage
        raw_jpg = base64.b64decode(enc_jpg["data_b64"])
        raw_png = base64.b64decode(enc_png["data_b64"])
        self.assertTrue(raw_jpg.endswith(b"\xff\xd9"))
        self.assertIn(b"IEND", raw_png[-16:])


@unittest.skipUnless(sys.platform == "darwin", "macOS-only live CoreGraphics/ImageIO/AX/AppKit integration tests")
class TestMacOSLiveIntegration(unittest.TestCase):
    def test_macos_frameworks_windows_clipboard_imageio_orientation_a11y_overlay(self):
        fw = macos_backend._MacFrameworks.get()
        self.assertIsNotNone(fw.cf)
        self.assertIsNotNone(fw.cg)

        wm = macos_backend.MacWindowManager()
        vx, vy, vw, vh = wm.virtual_bounds()
        self.assertGreater(vw, 0)
        self.assertGreater(vh, 0)
        st = wm.state()
        self.assertIn("windows", st)
        self.assertIn("cursor", st)

        # UTF-8 + emoji clipboard roundtrip (skip cleanly in headless SSH sessions without pboard)
        cb = macos_backend.MacClipboard()
        try:
            prev = cb.get_text()
            try:
                sample = "computer-use macOS test \u00a3 \u2713 \U0001F680"
                cb.set_text(sample)
                self.assertEqual(cb.get_text(), sample)
            finally:
                try:
                    cb.set_text(prev)
                except Exception:
                    pass
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            pass

        # Synthetic orientation test: top half RED, bottom half BLUE -> resize + encode PNG & JPEG -> decode PNG
        # Verifies CGBitmapContext does NOT flip the image vertically and ImageIO quality/format encode cleanly!
        cap = macos_backend.MacScreenCapture(virtual_bounds_fn=wm.virtual_bounds)
        arr = np.zeros((120, 240, 4), dtype=np.uint8)
        arr[:60, :, :] = (230, 30, 30, 255)   # Top half RED
        arr[60:, :, :] = (30, 60, 235, 255)   # Bottom half BLUE
        frame = capture.Frame(rgba=arr, origin_x=0, origin_y=0, width=240, height=120, scale=2.0, backend="synthetic", capture_ms=0.1)

        enc_jpg = cap.encode(
            frame, max_width=160, fmt="jpeg", quality=80, grid=True, cursor=(40, 30),
            annotations=[{"ref": 7, "bbox": (10, 10, 40, 20)}],
        )
        raw_jpg = base64.b64decode(enc_jpg["data_b64"])
        self.assertTrue(raw_jpg.startswith(b"\xff\xd8\xff"))
        self.assertTrue(raw_jpg.endswith(b"\xff\xd9"))

        enc_png = cap.encode(frame, max_width=120, fmt="png")
        raw_png = base64.b64decode(enc_png["data_b64"])
        self.assertTrue(raw_png.startswith(b"\x89PNG"))
        self.assertIn(b"IEND", raw_png[-16:])

        decoded = cap._decode_image_bytes_to_rgba(raw_png)
        self.assertEqual(decoded.shape[:2], (60, 120))
        top_px = decoded[10, 60, :3]
        bot_px = decoded[50, 60, :3]
        self.assertGreater(int(top_px[0]), 180, f"Expected RED on top, got {top_px}")
        self.assertGreater(int(bot_px[2]), 180, f"Expected BLUE on bottom, got {bot_px}")

        # MacA11yTree non-crashing snapshot + cleanup (works whether Accessibility TCC is granted or not)
        ax = macos_backend.MacA11yTree()
        snap = ax.snapshot(diff=False)
        self.assertIn("formatted", snap)
        self.assertIn("text_lines", snap)
        ax.close()

        # AppKit cursor overlay helper spawns and shuts down cleanly without hanging or crashing
        ov = cursor_overlay._MacAppKitOverlayProxy()
        try:
            if ov.ready:
                ov.render(200.0, 200.0, 1.0, "AI", [], time.monotonic())
        finally:
            ov.close()


class TestMCPProtocolAndSchemas(unittest.TestCase):
    def _make_server(self, *, audit_path: str | None = None):
        eng = mcp.DesktopEngine(
            bus=False,
            windows=FakeWindowManager(),
            capture=MockEncodeCapture(),
            a11y=FakeA11y(),
            clipboard=FakeClipboard(),
            input_driver=FakeInputDriver(),
            overlay=FakeOverlay(),
            background=FakeBackground(),
            ocr=FakeOCR(),
        )
        eng._audit_path = audit_path
        return mcp.MCPServer(engine=eng), eng

    def test_tools_handler_parity_schemas_and_version(self):
        srv, _ = self._make_server()
        tool_names = [t["name"] for t in mcp.TOOLS]
        self.assertEqual(len(tool_names), len(set(tool_names)), "Duplicate tool names in TOOLS")
        self.assertEqual(set(tool_names), set(srv.handlers.keys()))

        by_name: dict[str, dict[str, Any]] = {}
        for tool in mcp.TOOLS:
            self.assertIsInstance(tool["name"], str)
            self.assertTrue(tool["name"])
            self.assertIsInstance(tool["description"], str)
            self.assertTrue(tool["description"])
            schema = tool["inputSchema"]
            self.assertIsInstance(schema, dict)
            self.assertEqual(schema.get("type"), "object")
            props = schema.get("properties")
            self.assertIsInstance(props, dict)
            for prop_name, prop_schema in props.items():
                self.assertIsInstance(prop_schema, dict, f"Invalid property schema for {tool['name']}.{prop_name}")
                self.assertTrue(
                    "type" in prop_schema or "oneOf" in prop_schema,
                    f"Missing type/oneOf for {tool['name']}.{prop_name}",
                )
            by_name[tool["name"]] = tool

        # Verify aligned schema fields match runtime implementation
        settle_schema = by_name["desktop_act"]["inputSchema"]["properties"]["settle"]
        self.assertEqual(settle_schema.get("default"), "fast_flip")
        str_branch = next(b for b in settle_schema["oneOf"] if b.get("type") == "string")
        self.assertIn("fast_flip", str_branch["enum"])
        self.assertEqual(
            by_name["desktop_windows"]["inputSchema"]["properties"].get("wait_ms"),
            {"type": "integer", "default": 500},
        )
        self.assertIn("ocr", by_name["desktop_status"]["description"].lower())

        plugin_meta = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(plugin_meta["version"], mcp.SERVER_VERSION)

    def test_jsonrpc_validation_ping_notifications_and_errors(self):
        srv, _ = self._make_server()

        # -32600 Invalid Request: non-object payloads and missing/non-string method
        for bad_req in ("not-an-object", [1, 2], 42, None):
            resp = srv.handle_request(bad_req)
            self.assertEqual(resp["error"]["code"], -32600)
            self.assertIsNone(resp["id"])

        for req_id, bad_method_req in (
            (10, {"jsonrpc": "2.0", "id": 10}),
            (11, {"jsonrpc": "2.0", "id": 11, "method": 99}),
            (12, {"jsonrpc": "2.0", "id": 12, "method": ""}),
        ):
            resp = srv.handle_request(bad_method_req)
            self.assertEqual(resp["id"], req_id)
            self.assertEqual(resp["error"]["code"], -32600)

        # -32602 Invalid params: non-dict params (including falsy values like [] or "")
        for idx, bad_params in enumerate(([], ["x"], "", "bad", 0, 123, False), start=20):
            resp_init = srv.handle_request({"jsonrpc": "2.0", "id": idx, "method": "initialize", "params": bad_params})
            self.assertEqual(resp_init["id"], idx)
            self.assertEqual(resp_init["error"]["code"], -32602)

            resp_call = srv.handle_request({"jsonrpc": "2.0", "id": idx + 100, "method": "tools/call", "params": bad_params})
            self.assertEqual(resp_call["id"], idx + 100)
            self.assertEqual(resp_call["error"]["code"], -32602)

        # -32602 Invalid params: bad tool name or non-dict arguments
        for idx, bad_name in enumerate((None, "", 123, ["desktop_status"]), start=40):
            resp = srv.handle_request({
                "jsonrpc": "2.0",
                "id": idx,
                "method": "tools/call",
                "params": {"name": bad_name, "arguments": {}},
            })
            self.assertEqual(resp["id"], idx)
            self.assertEqual(resp["error"]["code"], -32602)

        for idx, bad_args in enumerate(([], ["x"], "", "bad", 0, 123, False), start=50):
            resp = srv.handle_request({
                "jsonrpc": "2.0",
                "id": idx,
                "method": "tools/call",
                "params": {"name": "desktop_status", "arguments": bad_args},
            })
            self.assertEqual(resp["id"], idx)
            self.assertEqual(resp["error"]["code"], -32602)

        # Omitted or null arguments default cleanly to {}
        for idx, params in (
            (60, {"name": "desktop_status"}),
            (61, {"name": "desktop_status", "arguments": None}),
        ):
            resp = srv.handle_request({"jsonrpc": "2.0", "id": idx, "method": "tools/call", "params": params})
            self.assertEqual(resp["id"], idx)
            self.assertFalse(resp["result"]["isError"])

        # -32601 Method / Tool not found
        r_method = srv.handle_request({"jsonrpc": "2.0", "id": 70, "method": "no/such_method"})
        self.assertEqual(r_method["error"]["code"], -32601)
        r_tool = srv.handle_request({
            "jsonrpc": "2.0",
            "id": 71,
            "method": "tools/call",
            "params": {"name": "desktop_missing", "arguments": {}},
        })
        self.assertEqual(r_tool["error"]["code"], -32601)

        # ping and notification suppression
        self.assertEqual(
            srv.handle_request({"jsonrpc": "2.0", "id": 80, "method": "ping"}),
            {"jsonrpc": "2.0", "id": 80, "result": {}},
        )
        self.assertIsNone(srv.handle_request({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertIsNone(srv.handle_request({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}}))
        self.assertIsNone(srv.handle_request({"jsonrpc": "2.0", "method": "custom/notification"}))

        # Handler exceptions surface as tool result with isError=True
        srv.handlers["desktop_status"] = lambda _args: (_ for _ in ()).throw(RuntimeError("boom-handler"))
        r_err = srv.handle_request({
            "jsonrpc": "2.0",
            "id": 90,
            "method": "tools/call",
            "params": {"name": "desktop_status", "arguments": {}},
        })
        self.assertEqual(r_err["id"], 90)
        self.assertTrue(r_err["result"]["isError"])
        self.assertIn("boom-handler", r_err["result"]["content"][0]["text"])

    def test_serve_stdio_defensive_internal_error_handler(self):
        srv, _ = self._make_server()
        real_handle = srv.handle_request

        def flaky_handle(req):
            if isinstance(req, dict) and req.get("id") == 1:
                raise RuntimeError("unexpected-dispatch-failure")
            return real_handle(req)

        stdin_buf = io.StringIO(
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\n"
            + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}) + "\n"
        )
        stdout_buf = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"COMPUTER_USE_HOT_RELOAD": "0"}),
            mock.patch.object(srv, "handle_request", side_effect=flaky_handle),
            mock.patch.object(sys, "stdin", stdin_buf),
            mock.patch.object(sys, "stdout", stdout_buf),
        ):
            srv.serve_stdio()

        lines = [json.loads(ln) for ln in stdout_buf.getvalue().splitlines() if ln.strip()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0]["id"], 1)
        self.assertEqual(lines[0]["error"]["code"], -32603)
        self.assertIn("unexpected-dispatch-failure", lines[0]["error"]["message"])
        self.assertEqual(lines[1], {"jsonrpc": "2.0", "id": 2, "result": {}})

    def test_audit_redacts_nested_text_without_mutating_args(self):
        with tempfile.TemporaryDirectory() as td:
            audit_file = os.path.join(td, "audit.jsonl")
            _, eng = self._make_server(audit_path=audit_file)
            secret_top = "TOP_SECRET_" + "0" * 44
            secret_step = "STEP_SECRET_" + "1" * 40
            secret_val = "VALUE_SECRET_" + "2" * 35
            secret_type_text = "TYPETEXT_SECRET_" + "3" * 45
            secret_repeat = "REPEAT_SECRET_" + "4" * 32
            secret_nested = "NESTED_SECRET_" + "5" * 38
            short_exact = "x" * 40

            args: dict[str, Any] = {
                "text": secret_top,
                "steps": [
                    {"op": "type", "text": secret_step},
                    {"op": "type", "text": short_exact},
                    {"op": "click_and_type", "target": "Search", "value": secret_val},
                    {"op": "wait_and_click", "text": "Submit", "type_text": secret_type_text},
                    {
                        "op": "repeat",
                        "count": 2,
                        "steps": [
                            {"op": "type", "text": secret_repeat},
                            {
                                "op": "repeat",
                                "count": 1,
                                "steps": [{"op": "click_and_type", "target": "Box", "value": secret_nested}],
                            },
                        ],
                    },
                ],
            }
            snapshot = copy.deepcopy(args)
            eng.audit("desktop_act", args, True, 4.2)

            # Input payload must remain completely unmutated
            self.assertEqual(args, snapshot)

            raw_log = Path(audit_file).read_text(encoding="utf-8")
            for secret in (secret_top, secret_step, secret_val, secret_type_text, secret_repeat, secret_nested):
                self.assertNotIn(secret, raw_log)

            rec = json.loads(raw_log.splitlines()[0])
            logged_args = rec["args"]
            self.assertEqual(logged_args["text"], f"<{len(secret_top)} chars>")
            steps = logged_args["steps"]
            self.assertEqual(steps[0]["text"], f"<{len(secret_step)} chars>")
            self.assertEqual(steps[1]["text"], short_exact)
            self.assertEqual(steps[2]["target"], "Search")
            self.assertEqual(steps[2]["value"], f"<{len(secret_val)} chars>")
            self.assertEqual(steps[3]["text"], "Submit")
            self.assertEqual(steps[3]["type_text"], f"<{len(secret_type_text)} chars>")
            self.assertEqual(steps[4]["steps"][0]["text"], f"<{len(secret_repeat)} chars>")
            self.assertEqual(steps[4]["steps"][1]["steps"][0]["value"], f"<{len(secret_nested)} chars>")

    def test_save_quick_screenshot_writes_complete_bytes(self):
        _, eng = self._make_server()
        frame = SyntheticCapture._make_frame(320, 200, (15, 25, 35, 255))
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(mcp.tempfile, "gettempdir", return_value=td):
                saved = eng._save_quick_screenshot(frame, cursor_pos=(10, 20))
            self.assertIsNotNone(saved)
            dst, scope_label = saved
            self.assertEqual(scope_label, "last_image")
            self.assertEqual(Path(dst).read_bytes(), b"\xff\xd8\xff\xe0MOCKJPEG\xff\xd9")
            # Atomic replace leaves no stray .tmp file behind
            self.assertEqual([p.name for p in Path(td).iterdir()], [Path(dst).name])


class TestCLIAndSelftest(unittest.TestCase):
    def test_cli_version_help_and_json_flag_validation(self):
        script = str(SCRIPTS / "computer_use_mcp.py")
        expected_ver = f"{mcp.SERVER_NAME} {mcp.SERVER_VERSION}"

        for flag in ("--version", "-V"):
            r = subprocess.run([sys.executable, script, flag], capture_output=True, text=True, timeout=15)
            self.assertEqual(r.returncode, 0, msg=r.stderr)
            self.assertEqual(r.stdout.strip(), expected_ver)

        r_help = subprocess.run([sys.executable, script, "--help"], capture_output=True, text=True, timeout=15)
        self.assertEqual(r_help.returncode, 0, msg=r_help.stderr)
        for token in ("--version", "--selftest", "--doctor", "--schema", "--print-config", "--check-policy", "--kind", "--validate-steps", "--audit-summary", "--export-steps", "--filter-trace", "--trace-timeline", "--format", "--merge-traces", "--dedupe", "--op", "--errors-only", "--min-ms", "--out", "--output", "--json", "--bench", "--replay-dry-run", "--trace-stats", "--diff-traces", "--fail-on-regression", "--latency-threshold-pct"):
            self.assertIn(token, r_help.stdout)

        r_bad = subprocess.run([sys.executable, script, "--json"], capture_output=True, text=True, timeout=15)
        self.assertNotEqual(r_bad.returncode, 0)
        self.assertIn("--json requires --selftest, --bench, --doctor, --print-config, --check-policy, --validate-steps, --audit-summary, --export-steps, --filter-trace, --trace-timeline, --merge-traces, --replay-dry-run, --trace-stats, or --diff-traces", r_bad.stderr)

        r_both = subprocess.run(
            [sys.executable, script, "--selftest", "--bench", "--json"],
            capture_output=True, text=True, timeout=15,
        )
        self.assertNotEqual(r_both.returncode, 0)
        self.assertIn("--json cannot combine --selftest, --bench, --doctor, --print-config, --check-policy, --validate-steps, --audit-summary, --export-steps, --filter-trace, --trace-timeline, --merge-traces, --replay-dry-run, --trace-stats, and --diff-traces", r_both.stderr)

    def test_run_bench_json_and_uncached_ocr(self):
        class _CachingMockOCR:
            available = True
            backend_name = "libtesseract-parallel"
            tessdata_fast = True

            def __init__(self):
                self._cached = False
                self.clear_calls = 0
                self.uncached_scans = 0
                self.cached_hits = 0

            def prewarm(self):
                pass

            def close(self):
                pass

            def clear_cache(self):
                self.clear_calls += 1
                self._cached = False

            def scan_frame(self, frame, *, min_conf: float = 35.0):
                if self._cached:
                    self.cached_hits += 1
                else:
                    self.uncached_scans += 1
                    self._cached = True
                return [{"text": "Save", "x": 10, "y": 10, "w": 40, "h": 16, "conf": 95.0}]

        wm = FakeWindowManager()
        cap = MockEncodeCapture()
        ax = FakeA11y()
        clip = FakeClipboard("bench-clip")
        inp = FakeInputDriver(layout="gb")
        ocr = _CachingMockOCR()
        eng = mcp.DesktopEngine(
            bus=False, windows=wm, capture=cap, a11y=ax, clipboard=clip,
            input_driver=inp, ocr=ocr, overlay=FakeOverlay(), background=FakeBackground(),
        )
        srv = mcp.MCPServer(engine=eng)

        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = mcp.run_bench(srv, runs=3, as_json=True)
        self.assertEqual(rc, 0)
        report = json.loads(buf.getvalue())
        self.assertEqual(report["server"], mcp.SERVER_NAME)
        self.assertEqual(report["version"], mcp.SERVER_VERSION)
        self.assertEqual(report["platform"], sys.platform)
        self.assertEqual(report["runs"], 3)
        self.assertTrue(report["ok"])
        self.assertEqual(report["keyboard_layout"], "gb")
        self.assertTrue(report["ocr_tessdata_fast"])
        self.assertIn("capture", report["backends"])

        by_name = {b["name"]: b for b in report["benchmarks"]}
        self.assertIn("fast_ocr scan_frame (uncached)", by_name)
        self.assertIn("fast_ocr scan_frame (cached)", by_name)
        for item in report["benchmarks"]:
            self.assertEqual(item["runs"], 3)
            self.assertGreaterEqual(item["median_ms"], 0.0)
            self.assertLessEqual(item["min_ms"], item["median_ms"])
            self.assertGreaterEqual(item["max_ms"], item["median_ms"])
        # Warmup + 3 timed iterations of uncached OCR must clear cache 4 times and execute 4 real scans
        self.assertEqual(ocr.clear_calls, 4)
        self.assertEqual(ocr.uncached_scans, 4)
        # Warmup + 3 timed iterations of cached OCR reuse the warm cache (4 cache hits)
        self.assertEqual(ocr.cached_hits, 4)

        # Plain-text mode also works and labels uncached + cached OCR clearly
        buf_txt = io.StringIO()
        with mock.patch("sys.stdout", buf_txt):
            rc_txt = mcp.run_bench(srv, runs=2, as_json=False)
        self.assertEqual(rc_txt, 0)
        self.assertIn("fast_ocr scan_frame (uncached)", buf_txt.getvalue())
        self.assertIn("fast_ocr scan_frame (cached)", buf_txt.getvalue())

    def test_run_selftest_json_includes_ping_background_and_skips(self):
        class _LargeMockCapture(MockEncodeCapture):
            def encode(self, frame, *, max_width=1280, fmt="jpeg", quality=75, annotations=None, grid=False, cursor=None):
                res = super().encode(
                    frame, max_width=max_width, fmt=fmt, quality=quality,
                    annotations=annotations, grid=grid, cursor=cursor,
                )
                raw = b"\xff\xd8\xff\xe0" + (b"X" * 256) + b"\xff\xd9"
                res["data_b64"] = base64.b64encode(raw).decode("ascii")
                res["bytes"] = len(raw)
                return res

        wm = FakeWindowManager()
        cap = _LargeMockCapture()
        ax = FakeA11y()
        clip = FakeClipboard("clip-val")
        bg = FakeBackground()
        eng = mcp.DesktopEngine(
            bus=False, windows=wm, capture=cap, a11y=ax, clipboard=clip,
            input_driver=FakeInputDriver(), ocr=FakeOCR(), overlay=FakeOverlay(), background=bg,
        )
        srv = mcp.MCPServer(engine=eng)

        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"DISPLAY": ":0"}), mock.patch("sys.stdout", buf):
            rc = mcp.run_selftest(srv, as_json=True)
        self.assertEqual(rc, 0)
        report = json.loads(buf.getvalue())
        self.assertEqual(report["server"], mcp.SERVER_NAME)
        self.assertEqual(report["version"], mcp.SERVER_VERSION)
        self.assertEqual(report["platform"], sys.platform)
        self.assertTrue(report["ok"])
        self.assertEqual(report["failed"], 0)
        by_name = {c["name"]: c for c in report["checks"]}
        for required in (
            "MCP initialize",
            "MCP ping",
            "MCP tools/list",
            "desktop_status",
            "desktop_background(status)",
            "desktop_windows(list)",
            "desktop_clipboard(get)",
            "desktop_observe(hybrid)",
        ):
            self.assertIn(required, by_name)
            self.assertTrue(by_name[required]["ok"], msg=by_name[required])
        self.assertEqual(by_name["MCP initialize"]["detail"], f"{mcp.SERVER_NAME} {mcp.SERVER_VERSION}")

        # Headless / unavailable clipboard & capture produce clean skip entries and rc=0
        clip_unavail = mock.MagicMock(backend="unavailable")
        cap_unavail = mock.MagicMock(backend="unavailable")
        eng2 = mcp.DesktopEngine(
            bus=False, windows=wm, capture=cap_unavail, a11y=ax, clipboard=clip_unavail,
            input_driver=FakeInputDriver(), ocr=FakeOCR(), overlay=FakeOverlay(), background=bg,
        )
        srv2 = mcp.MCPServer(engine=eng2)
        buf2 = io.StringIO()
        with mock.patch("sys.stdout", buf2):
            rc2 = mcp.run_selftest(srv2, as_json=True)
        self.assertEqual(rc2, 0)
        rep2 = json.loads(buf2.getvalue())
        self.assertTrue(rep2["ok"])
        self.assertEqual(rep2["skipped"], 2)
        by_name2 = {c["name"]: c for c in rep2["checks"]}
        self.assertEqual(by_name2["desktop_clipboard(get)"]["status"], "skip")
        self.assertEqual(by_name2["desktop_screenshot(live)"]["status"], "skip")


@unittest.skipUnless(sys.platform in ("win32", "darwin") or os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY"), "Requires live desktop")
class TestLiveSelftest(unittest.TestCase):
    def test_live_selftest_passes(self):
        r = subprocess.run(
            [sys.executable, str(SCRIPTS / "computer_use_mcp.py"), "--selftest"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=25,
        )
        self.assertEqual(r.returncode, 0, msg=r.stdout + "\n" + r.stderr)
        self.assertIn("ALL PASSED", r.stdout)

    def test_live_selftest_json_passes(self):
        r = subprocess.run(
            [sys.executable, str(SCRIPTS / "computer_use_mcp.py"), "--selftest", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=25,
        )
        self.assertEqual(r.returncode, 0, msg=r.stdout + "\n" + r.stderr)
        rep = json.loads(r.stdout)
        self.assertTrue(rep["ok"])
        self.assertEqual(rep["version"], mcp.SERVER_VERSION)
        by_name = {c["name"]: c for c in rep["checks"]}
        self.assertTrue(by_name["MCP ping"]["ok"])
        self.assertTrue(by_name["desktop_background(status)"]["ok"])


if __name__ == "__main__":
    unittest.main()
