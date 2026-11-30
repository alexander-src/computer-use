"""OS-independent unit tests for scripts/win32_backend.py (runs on Linux, macOS, and Windows)."""

from __future__ import annotations

import ctypes
import gc
import sys
import unittest
import weakref
from pathlib import Path
from typing import Any
from unittest import mock

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import capture
import win32_backend


def _make_stub_input_driver(bounds=(0, 0, 1920, 1080)) -> tuple[win32_backend.WinInputDriver, list[list[win32_backend.INPUT]]]:
    drv = win32_backend.WinInputDriver.__new__(win32_backend.WinInputDriver)
    drv._bounds_fn = lambda: bounds
    drv._last_pos = None

    class _FakeUser32:
        @staticmethod
        def MapVirtualKeyW(vk: int, map_type: int) -> int:
            return vk & 0xFF

    drv._user32 = _FakeUser32()
    sent: list[list[win32_backend.INPUT]] = []
    drv._send = lambda items: sent.append(list(items))
    return drv, sent


def _make_stub_bg_session() -> tuple[win32_backend.WinBackgroundSession, list[tuple[int, int, int, int]]]:
    bg = win32_backend.WinBackgroundSession.__new__(win32_backend.WinBackgroundSession)
    bg._wm = None
    bg._cap = None
    bg._target_hwnd = 1234
    bg._last_child_hwnd = 1234
    bg._target_title = "Doc"
    bg._target_app = "notepad"
    posted: list[tuple[int, int, int, int]] = []

    class _FakeUser32:
        @staticmethod
        def IsWindow(hwnd: int) -> bool:
            return hwnd == 1234

        @staticmethod
        def IsIconic(hwnd: int) -> bool:
            return False

        @staticmethod
        def GetWindowRect(hwnd: int, rect_ptr) -> bool:
            rc = ctypes.cast(rect_ptr, ctypes.POINTER(win32_backend._RECT)).contents
            rc.left, rc.top, rc.right, rc.bottom = 100, 50, 900, 650
            return True

        @staticmethod
        def ScreenToClient(hwnd: int, pt_ptr) -> bool:
            pt = ctypes.cast(pt_ptr, ctypes.POINTER(win32_backend._POINT)).contents
            pt.x -= 100
            pt.y -= 50
            return True

        @staticmethod
        def ChildWindowFromPointEx(hwnd: int, pt, flags: int) -> int:
            return hwnd

        @staticmethod
        def PostMessageW(hwnd: int, msg: int, wp: int, lp: int) -> bool:
            posted.append((int(hwnd), int(msg), int(wp), int(lp)))
            return True

        @staticmethod
        def MapVirtualKeyW(vk: int, map_type: int) -> int:
            return vk & 0xFF

    bg._user32 = _FakeUser32()
    return bg, posted


class TestWinInputDriver(unittest.TestCase):
    def test_parse_win_key_combo_deduplication_and_edge_cases(self):
        self.assertEqual(
            win32_backend.parse_win_key_combo("ctrl+shift+t"),
            [("ctrl", 0x11), ("shift", 0x10), ("t", 0x54)],
        )
        # Duplicate modifiers and aliases deduplicate cleanly
        self.assertEqual(
            win32_backend.parse_win_key_combo("ctrl+control+shift+shift+a"),
            [("ctrl", 0x11), ("shift", 0x10), ("a", 0x41)],
        )
        # Bare '+', leading '+', trailing '++', spaced '+', and space key combos
        self.assertEqual(win32_backend.parse_win_key_combo("+"), [("+", 0xBB)])
        self.assertEqual(win32_backend.parse_win_key_combo("+ "), [("+", 0xBB)])
        self.assertEqual(win32_backend.parse_win_key_combo("+a"), [("+", 0xBB), ("a", 0x41)])
        self.assertEqual(win32_backend.parse_win_key_combo("ctrl++"), [("ctrl", 0x11), ("+", 0xBB)])
        self.assertEqual(win32_backend.parse_win_key_combo("ctrl + +"), [("ctrl", 0x11), ("+", 0xBB)])
        self.assertEqual(win32_backend.parse_win_key_combo(" "), [("space", 0x20)])
        self.assertEqual(win32_backend.parse_win_key_combo("ctrl+ "), [("ctrl", 0x11), ("space", 0x20)])
        self.assertEqual(win32_backend.parse_win_key_combo(["ctrl", " "]), [("ctrl", 0x11), ("space", 0x20)])
        self.assertEqual(win32_backend.parse_win_key_combo(["ctrl+shift", "s"]), [("ctrl", 0x11), ("shift", 0x10), ("s", 0x53)])

        for bad in ("", "   ", []):
            with self.assertRaisesRegex(ValueError, "Empty key"):
                win32_backend.parse_win_key_combo(bad)
        with self.assertRaisesRegex(ValueError, "Unknown Windows key"):
            win32_backend.parse_win_key_combo("ctrl+not_a_key")

    def test_scroll_validates_direction_before_move_and_clamps_clicks(self):
        drv, sent = _make_stub_input_driver()
        moves: list[tuple[int, int]] = []
        with mock.patch.object(drv, "move", side_effect=lambda x, y: moves.append((x, y)) or (x, y)):
            with self.assertRaisesRegex(ValueError, "Invalid scroll direction"):
                drv.scroll(direction="diagonal", clicks=3, x=250, y=350)
        self.assertEqual(moves, [])
        self.assertEqual(sent, [])

        # Valid directions clamp clicks to [1, 100] and emit proper wheel/hwheel flags
        with mock.patch.object(win32_backend.time, "sleep", return_value=None):
            drv.scroll(direction="up", clicks=250, x=400, y=300)
            drv.scroll(direction="down", clicks=0)
            drv.scroll(direction="right", clicks=2)
            drv.scroll(direction="left", clicks=3)

        # Move + 4 wheel events = 5 sends
        self.assertEqual(len(sent), 5)
        self.assertEqual(sent[1][0].mi.dwFlags, drv.MOUSEEVENTF_WHEEL)
        self.assertEqual(sent[1][0].mi.mouseData, 120 * 100)
        self.assertEqual(sent[2][0].mi.dwFlags, drv.MOUSEEVENTF_WHEEL)
        self.assertEqual(sent[2][0].mi.mouseData, (-120) & 0xFFFFFFFF)
        self.assertEqual(sent[3][0].mi.dwFlags, drv.MOUSEEVENTF_HWHEEL)
        self.assertEqual(sent[3][0].mi.mouseData, 240)
        self.assertEqual(sent[4][0].mi.dwFlags, drv.MOUSEEVENTF_HWHEEL)
        self.assertEqual(sent[4][0].mi.mouseData, (-360) & 0xFFFFFFFF)

    def test_click_and_hotkey_release_modifiers_in_finally_on_error(self):
        # 1. click() releases pressed modifiers even when mouse-down raises
        drv, _ = _make_stub_input_driver()
        events: list[tuple[str, int, int]] = []
        call_idx = 0

        def flaky_click_send(items):
            nonlocal call_idx
            call_idx += 1
            for it in items:
                if it.type == drv.INPUT_KEYBOARD:
                    events.append(("key", int(it.ki.wVk), int(it.ki.dwFlags)))
                else:
                    events.append(("mouse", int(it.mi.dwFlags), 0))
            if call_idx == 3:
                raise RuntimeError("mouse down failed")

        drv._send = flaky_click_send
        with mock.patch.object(win32_backend.time, "sleep", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "mouse down failed"):
                drv.click(modifiers=["ctrl", "control", "shift"])

        # Deduplicated modifiers pressed (ctrl, shift), mouse failed, then released in reverse (shift, ctrl)
        key_events = [(vk, bool(flags & drv.KEYEVENTF_KEYUP)) for kind, vk, flags in events if kind == "key"]
        self.assertEqual(key_events, [(0x11, False), (0x10, False), (0x10, True), (0x11, True)])

        # 2. hotkey() releases already-pressed modifiers when final key press raises
        drv2, _ = _make_stub_input_driver()
        hk_events: list[tuple[int, bool]] = []

        def flaky_hk_send(items):
            for it in items:
                vk = int(it.ki.wVk)
                is_up = bool(it.ki.dwFlags & drv2.KEYEVENTF_KEYUP)
                if vk == 0x54 and not is_up:
                    raise RuntimeError("key T failed")
                hk_events.append((vk, is_up))

        drv2._send = flaky_hk_send
        with mock.patch.object(win32_backend.time, "sleep", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "key T failed"):
                drv2.hotkey("ctrl+shift+t")

        self.assertEqual(hk_events, [(0x11, False), (0x10, False), (0x10, True), (0x11, True)])

        # 3. drag() rejects invalid button and always emits UP in finally on mid-drag error
        drv3, sent3 = _make_stub_input_driver()
        with self.assertRaisesRegex(ValueError, "Unsupported button"):
            drv3.drag(10, 10, 50, 50, button="xbutton")
        self.assertEqual(sent3, [])

        drag_flags: list[int] = []

        def flaky_drag_send(items):
            for it in items:
                drag_flags.append(int(it.mi.dwFlags))
            if len(drag_flags) == 3:
                raise RuntimeError("mid-drag move failed")

        drv3._send = flaky_drag_send
        with mock.patch.object(win32_backend.time, "sleep", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "mid-drag move failed"):
                drv3.drag(10, 10, 80, 80, button="right", steps=4)
        self.assertIn(drv3.MOUSEEVENTF_RIGHTDOWN, drag_flags)
        self.assertEqual(drag_flags[-1], drv3.MOUSEEVENTF_RIGHTUP)


class TestWinBackgroundSession(unittest.TestCase):
    def test_drag_supports_all_buttons_rejects_invalid_and_posts_up_on_error(self):
        with mock.patch.object(win32_backend.time, "sleep", return_value=None):
            for btn, down_m, up_m, mk in (
                ("left", win32_backend.WinBackgroundSession.WM_LBUTTONDOWN, win32_backend.WinBackgroundSession.WM_LBUTTONUP, 0x0001),
                ("right", win32_backend.WinBackgroundSession.WM_RBUTTONDOWN, win32_backend.WinBackgroundSession.WM_RBUTTONUP, 0x0002),
                ("middle", win32_backend.WinBackgroundSession.WM_MBUTTONDOWN, win32_backend.WinBackgroundSession.WM_MBUTTONUP, 0x0010),
            ):
                bg, posted = _make_stub_bg_session()
                res = bg.drag(150, 100, 250, 200, button=btn, steps=3)
                self.assertEqual(res, ((150, 100), (250, 200)))
                self.assertEqual(posted[0][1:3], (down_m, mk))
                self.assertTrue(any(m == bg.WM_MOUSEMOVE and wp == mk for _, m, wp, _ in posted[1:-1]))
                self.assertEqual(posted[-1][1:3], (up_m, 0))

        # Invalid button rejected cleanly before posting
        bg_bad, posted_bad = _make_stub_bg_session()
        with self.assertRaisesRegex(ValueError, "Unsupported button"):
            bg_bad.drag(150, 100, 250, 200, button="side")
        self.assertEqual(posted_bad, [])

        # Mid-drag error still posts matching BUTTONUP in finally
        bg_err, posted_err = _make_stub_bg_session()
        orig_post = bg_err._user32.PostMessageW
        fail_once = {"armed": True}

        def failing_post(hwnd, msg, wp, lp):
            if msg == bg_err.WM_MOUSEMOVE and fail_once["armed"]:
                fail_once["armed"] = False
                raise RuntimeError("post failed mid-drag")
            return orig_post(hwnd, msg, wp, lp)

        bg_err._user32.PostMessageW = failing_post
        with mock.patch.object(win32_backend.time, "sleep", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "post failed mid-drag"):
                bg_err.drag(150, 100, 250, 200, button="middle", steps=4)
        self.assertEqual(posted_err[0][1], bg_err.WM_MBUTTONDOWN)
        self.assertEqual(posted_err[-1][1:3], (bg_err.WM_MBUTTONUP, 0))

    def test_click_scroll_and_hotkey_validation_and_finally_cleanup(self):
        bg, posted = _make_stub_bg_session()
        with self.assertRaisesRegex(ValueError, "Unsupported button"):
            bg.click(120, 80, button="bogus")
        self.assertEqual(posted, [])

        # scroll() validates direction before querying window_rect or posting
        with mock.patch.object(bg, "window_rect", side_effect=AssertionError("should not query window_rect")):
            with self.assertRaisesRegex(ValueError, "Invalid scroll direction"):
                bg.scroll(direction="sideways", clicks=2)

        # hotkey() releases already-pressed keys in finally if a keydown fails
        bg_hk, posted_hk = _make_stub_bg_session()
        orig_post = bg_hk._user32.PostMessageW

        def fail_on_t_down(hwnd, msg, wp, lp):
            if msg == bg_hk.WM_KEYDOWN and wp == 0x54:
                raise RuntimeError("keydown failed")
            return orig_post(hwnd, msg, wp, lp)

        bg_hk._user32.PostMessageW = fail_on_t_down
        with mock.patch.object(win32_backend.time, "sleep", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "keydown failed"):
                bg_hk.hotkey("ctrl+shift+t")
        msgs = [(m, wp) for _, m, wp, _ in posted_hk]
        self.assertEqual(
            msgs,
            [
                (bg_hk.WM_KEYDOWN, 0x11),
                (bg_hk.WM_KEYDOWN, 0x10),
                (bg_hk.WM_KEYUP, 0x10),
                (bg_hk.WM_KEYUP, 0x11),
            ],
        )

    def test_capture_area_clamping_and_hidpi_scale(self):
        bg, _ = _make_stub_bg_session()
        # 1. 1x window at (100, 50, 400x300): area starting before window origin must NOT shift right/bottom edge
        arr_1x = np.full((300, 400, 4), 20, dtype=np.uint8)
        arr_1x[0, 0, :3] = (11, 22, 33)
        arr_1x[49, 79, :3] = (99, 88, 77)
        win_frame_1x = capture.Frame(arr_1x, origin_x=100, origin_y=50, width=400, height=300, scale=1.0, backend="win-printwindow", capture_ms=0.5)
        bg._cap = mock.MagicMock()
        bg._cap.capture_window_bg.return_value = win_frame_1x

        cropped = bg.capture(area=(60, 20, 120, 80))
        self.assertEqual((cropped.origin_x, cropped.origin_y, cropped.width, cropped.height, cropped.scale), (100, 50, 80, 50, 1.0))
        self.assertEqual(tuple(int(v) for v in cropped.rgba[0, 0, :3]), (11, 22, 33))
        self.assertEqual(tuple(int(v) for v in cropped.rgba[-1, -1, :3]), (99, 88, 77))

        # 2. 2x HiDPI window at (100, 50, physical 800x600 / logical 400x300) preserves scale=2.0
        arr_2x = np.full((600, 800, 4), 30, dtype=np.uint8)
        arr_2x[99, 159, :3] = (123, 45, 67)
        win_frame_2x = capture.Frame(arr_2x, origin_x=100, origin_y=50, width=800, height=600, scale=2.0, backend="win-printwindow", capture_ms=0.5)
        bg._cap.capture_window_bg.return_value = win_frame_2x

        cropped_2x = bg.capture(area=(60, 20, 120, 80))
        self.assertEqual((cropped_2x.origin_x, cropped_2x.origin_y), (100, 50))
        self.assertEqual((cropped_2x.width, cropped_2x.height, cropped_2x.scale), (160, 100, 2.0))
        self.assertEqual((cropped_2x.logical_width, cropped_2x.logical_height), (80, 50))
        self.assertEqual(tuple(int(v) for v in cropped_2x.rgba[-1, -1, :3]), (123, 45, 67))


class TestWinScreenCapture(unittest.TestCase):
    def _make_stub_capture(self, *, fail_at: str | None = None):
        cap = win32_backend.WinScreenCapture.__new__(win32_backend.WinScreenCapture)
        cap._bounds_fn = lambda: (0, 0, 160, 120)
        cap._last_thumb = None
        cap._last_frame_rect = None
        cap._gdip_token = win32_backend._ULONG_PTR(0)
        cap._tj = capture.TurboJpegEncoder()
        ops: list[tuple[str, Any]] = []

        class _FakeUser32:
            @staticmethod
            def IsIconic(hwnd):
                return False

            @staticmethod
            def GetWindowRect(hwnd, rect_ptr):
                rc = ctypes.cast(rect_ptr, ctypes.POINTER(win32_backend._RECT)).contents
                rc.left, rc.top, rc.right, rc.bottom = 10, 20, 170, 140
                return True

            @staticmethod
            def GetDC(hwnd):
                if fail_at == "GetDC":
                    return 0
                ops.append(("GetDC", 101))
                return 101

            @staticmethod
            def ReleaseDC(hwnd, hdc):
                ops.append(("ReleaseDC", hdc))
                return 1

            @staticmethod
            def PrintWindow(hwnd, hdc, flags):
                return 1

        class _FakeGdi32:
            @staticmethod
            def CreateCompatibleDC(hdc):
                if fail_at == "CreateCompatibleDC":
                    return 0
                ops.append(("CreateCompatibleDC", 202))
                return 202

            @staticmethod
            def CreateCompatibleBitmap(hdc, w, h):
                if fail_at == "CreateCompatibleBitmap":
                    return 0
                ops.append(("CreateCompatibleBitmap", 303))
                return 303

            @staticmethod
            def SelectObject(hdc, obj):
                if fail_at == "SelectObject" and obj == 303:
                    return 0
                ops.append(("SelectObject", (hdc, obj)))
                return 404 if obj == 303 else 303

            @staticmethod
            def BitBlt(*args):
                return 0 if fail_at == "BitBlt" else 1

            @staticmethod
            def DeleteObject(obj):
                ops.append(("DeleteObject", obj))
                return 1

            @staticmethod
            def DeleteDC(hdc):
                ops.append(("DeleteDC", hdc))
                return 1

        cap._user32 = _FakeUser32()
        cap._gdi32 = _FakeGdi32()
        cap._read_dib_rgba = lambda hdc, hbmp, w, h: np.full((h, w, 4), 100, dtype=np.uint8)
        return cap, ops

    def test_gdi_handle_cleanup_on_null_handles_and_failures(self):
        for fn_name in ("capture", "capture_window_bg"):
            def _invoke(cap_obj, name=fn_name):
                if name == "capture":
                    return cap_obj.capture(scope="screen")
                return cap_obj.capture_window_bg(555)

            cap_dc0, ops_dc0 = self._make_stub_capture(fail_at="GetDC")
            with self.assertRaisesRegex(RuntimeError, "GetDC"):
                _invoke(cap_dc0)
            self.assertEqual(ops_dc0, [])

            cap_mem0, ops_mem0 = self._make_stub_capture(fail_at="CreateCompatibleDC")
            with self.assertRaisesRegex(RuntimeError, "CreateCompatibleDC"):
                _invoke(cap_mem0)
            self.assertEqual(ops_mem0, [("GetDC", 101), ("ReleaseDC", 101)])

            cap_bmp0, ops_bmp0 = self._make_stub_capture(fail_at="CreateCompatibleBitmap")
            with self.assertRaisesRegex(RuntimeError, "CreateCompatibleBitmap"):
                _invoke(cap_bmp0)
            self.assertEqual(
                ops_bmp0,
                [("GetDC", 101), ("CreateCompatibleDC", 202), ("DeleteDC", 202), ("ReleaseDC", 101)],
            )

            cap_sel0, ops_sel0 = self._make_stub_capture(fail_at="SelectObject")
            with self.assertRaisesRegex(RuntimeError, "SelectObject"):
                _invoke(cap_sel0)
            self.assertEqual(
                ops_sel0,
                [
                    ("GetDC", 101),
                    ("CreateCompatibleDC", 202),
                    ("CreateCompatibleBitmap", 303),
                    ("DeleteObject", 303),
                    ("DeleteDC", 202),
                    ("ReleaseDC", 101),
                ],
            )

        # BitBlt failure cleans up all 4 GDI resources in reverse order
        cap_blt, ops_blt = self._make_stub_capture(fail_at="BitBlt")
        with self.assertRaisesRegex(RuntimeError, "BitBlt failed"):
            cap_blt.capture(scope="screen")
        self.assertEqual(
            ops_blt[-4:],
            [("SelectObject", (202, 404)), ("DeleteObject", 303), ("DeleteDC", 202), ("ReleaseDC", 101)],
        )

    def test_diff_frames_and_diff_from_last_respect_scale_and_mismatches(self):
        cap, _ = self._make_stub_capture()
        arr1 = np.full((200, 400, 4), 20, dtype=np.uint8)
        arr2 = arr1.copy()
        arr2[100:160, 200:320, :3] = 240  # physical [200..320, 100..160] -> at scale=2.0: logical [100..160, 50..80]
        f1 = capture.Frame(arr1, origin_x=10, origin_y=20, width=400, height=200, scale=2.0, backend="synthetic", capture_ms=0.2)
        f2 = capture.Frame(arr2, origin_x=10, origin_y=20, width=400, height=200, scale=2.0, backend="synthetic", capture_ms=0.2)
        f_small = capture.Frame(
            np.full((100, 200, 4), 20, dtype=np.uint8),
            origin_x=5, origin_y=6, width=200, height=100, scale=2.0, backend="synthetic", capture_ms=0.2,
        )

        # Identical frames
        self.assertEqual(cap.diff_frames(f1, f1), {"changed_pct": 0.0, "changed_bbox": None})

        # Mismatched size, origin, and scale all return 100% covering logical destination
        d_mis = cap.diff_frames(f1, f_small)
        self.assertEqual(d_mis, {"changed_pct": 100.0, "changed_bbox": [5, 6, 100, 50]})
        f_shifted = capture.Frame(arr1.copy(), origin_x=90, origin_y=20, width=400, height=200, scale=2.0, backend="synthetic", capture_ms=0.2)
        f_1x = capture.Frame(arr1.copy(), origin_x=10, origin_y=20, width=400, height=200, scale=1.0, backend="synthetic", capture_ms=0.2)
        self.assertEqual(cap.diff_frames(f1, f_shifted), {"changed_pct": 100.0, "changed_bbox": [90, 20, 200, 100]})
        self.assertEqual(cap.diff_frames(f1, f_1x), {"changed_pct": 100.0, "changed_bbox": [10, 20, 400, 200]})

        # Scaled diff converts bbox to logical coordinates and respects ignore_rects
        d_scaled = cap.diff_frames(f1, f2)
        self.assertGreater(d_scaled["changed_pct"], 5.0)
        bx, by, bw, bh = d_scaled["changed_bbox"]
        self.assertAlmostEqual(bx, 110, delta=2)
        self.assertAlmostEqual(by, 70, delta=2)
        self.assertAlmostEqual(bw, 60, delta=3)
        self.assertAlmostEqual(bh, 30, delta=3)

        d_masked = cap.diff_frames(f1, f2, ignore_rects=[(105, 65, 70, 40)])
        self.assertEqual(d_masked, {"changed_pct": 0.0, "changed_bbox": None})

        # diff_from_last tracks scaled frame changes cleanly and resets on scale change
        self.assertIsNone(cap.diff_from_last(f1))
        d_last = cap.diff_from_last(f2)
        self.assertIsNotNone(d_last)
        self.assertAlmostEqual(d_last["changed_bbox"][0], 110, delta=2)
        self.assertAlmostEqual(d_last["changed_bbox"][1], 70, delta=2)
        self.assertIsNone(cap.diff_from_last(f_1x))

    def test_encode_uses_logical_dimensions_for_hidpi_scaling_and_overlays(self):
        cap, _ = self._make_stub_capture()
        drawn_rects: list[tuple[int, int, int, int]] = []
        drawn_ellipses: list[tuple[int, int, int, int]] = []

        class _FakeGdip:
            @staticmethod
            def _set_ptr(ptr_arg, val: int) -> int:
                ctypes.cast(ptr_arg, ctypes.POINTER(ctypes.c_void_p))[0] = val
                return 0

            def GdipCreateBitmapFromScan0(self, w, h, stride, fmt, data, out_ptr):
                return self._set_ptr(out_ptr, 1001)

            def GdipGetImageGraphicsContext(self, img, out_ptr):
                return self._set_ptr(out_ptr, 2002)

            def GdipSetCompositingMode(self, gfx, mode):
                return 0

            def GdipSetInterpolationMode(self, gfx, mode):
                return 0

            def GdipDrawImageRectI(self, gfx, img, x, y, w, h):
                return 0

            def GdipCreatePen1(self, color, width, unit, out_ptr):
                return self._set_ptr(out_ptr, 3003)

            def GdipDrawRectangleI(self, gfx, pen, x, y, w, h):
                drawn_rects.append((int(x), int(y), int(w), int(h)))
                return 0

            def GdipDrawEllipseI(self, gfx, pen, x, y, w, h):
                drawn_ellipses.append((int(x), int(y), int(w), int(h)))
                return 0

            def GdipDeletePen(self, pen):
                return 0

            def GdipDeleteGraphics(self, gfx):
                return 0

            def GdipDisposeImage(self, img):
                return 0

        class _FakeTJ:
            available = True

            @staticmethod
            def compress(buf, *, pixel_format, quality):
                return b"FAKEJPG"

        cap._gdiplus = _FakeGdip()
        cap._tj = _FakeTJ()

        # 400x200 physical at scale=2.0 -> logical 200x100, origin (10, 20)
        f_hi = capture.Frame(
            np.full((200, 400, 4), 40, dtype=np.uint8),
            origin_x=10, origin_y=20, width=400, height=200, scale=2.0, backend="synthetic", capture_ms=1.0,
        )
        anns = [{"ref": 1, "bbox": [60, 45, 50, 25]}]
        meta_200 = cap.encode(f_hi, max_width=200, fmt="jpeg", quality=75, annotations=anns, cursor=(110, 70))
        self.assertEqual(meta_200["image_w"], 200)
        self.assertEqual(meta_200["image_h"], 100)
        self.assertEqual(meta_200["screen_origin"], [10, 20])
        self.assertEqual(meta_200["screen_size"], [200, 100])
        self.assertEqual(meta_200["scale_to_screen"], 1.0)
        # Annotation (60-10, 45-20, 50, 25) * (out_w=200 / log_w=200) = (50, 25, 50, 25)
        self.assertEqual(drawn_rects, [(50, 25, 50, 25)])
        # Cursor (110-10, 70-20) = (100, 50) -> ellipse at (92, 42, 16, 16)
        self.assertEqual(drawn_ellipses, [(92, 42, 16, 16)])

        # Unscaled output (max_width=400 -> out_w=400): scale_to_screen = log_w / out_w = 0.5
        drawn_rects.clear()
        meta_400 = cap.encode(f_hi, max_width=400, fmt="jpeg", quality=75, annotations=anns)
        self.assertEqual(meta_400["screen_size"], [200, 100])
        self.assertEqual(meta_400["scale_to_screen"], 0.5)
        self.assertEqual(drawn_rects, [(100, 50, 100, 50)])


class TestWinA11yTreeLifecycle(unittest.TestCase):
    def test_close_idempotent_and_weak_atexit_does_not_pin_gc(self):
        uninit_calls = 0
        released_ptrs: list[int] = []

        class _FakeOle32:
            @staticmethod
            def CoUninitialize():
                nonlocal uninit_calls
                uninit_calls += 1

        def _make_stub_a11y() -> win32_backend.WinA11yTree:
            ax = win32_backend.WinA11yTree.__new__(win32_backend.WinA11yTree)
            ax._ole32 = _FakeOle32()
            ax._com_inited = True
            ax._available = True
            ax._uia = ctypes.c_void_p(0x1111)
            ax._walker = ctypes.c_void_p(0x2222)
            ax._ref_ptrs = {1: ctypes.c_void_p(0x3333)}
            ax._ref_map = {}
            return ax

        ax = _make_stub_a11y()
        registered: list[Any] = []
        with (
            mock.patch.object(win32_backend, "_com_release", side_effect=lambda p: released_ptrs.append(p.value) if getattr(p, "value", None) else None),
            mock.patch.object(win32_backend.atexit, "register", side_effect=registered.append),
        ):
            win32_backend._register_weak_atexit(ax, "close")
            self.assertEqual(len(registered), 1)
            # Trigger registered atexit callback once, then call close() again -> idempotent!
            registered[0]()
            ax.close()

        self.assertFalse(ax.available)
        self.assertEqual(uninit_calls, 1)
        self.assertEqual(released_ptrs, [0x3333, 0x2222, 0x1111])
        self.assertEqual(ax._ref_ptrs, {})
        self.assertIsNone(ax._uia.value)
        self.assertIsNone(ax._walker.value)

        # Verify weakref atexit does not keep unreferenced instances alive across GC
        ax2 = _make_stub_a11y()
        wref = weakref.ref(ax2)
        reg2: list[Any] = []
        with mock.patch.object(win32_backend.atexit, "register", side_effect=reg2.append):
            win32_backend._register_weak_atexit(ax2, "close")
        del ax2
        gc.collect()
        self.assertIsNone(wref())
        # Calling the callback after GC is a safe no-op
        reg2[0]()
        self.assertEqual(uninit_calls, 1)


class TestWinWindowManagerFindWindow(unittest.TestCase):
    def _make_stub_wm(self, wins: list[dict[str, Any]]) -> win32_backend.WinWindowManager:
        wm = win32_backend.WinWindowManager.__new__(win32_backend.WinWindowManager)
        wm.state = lambda: {
            "screen": {"x": 0, "y": 0, "w": 1920, "h": 1080},
            "cursor": {"x": 0, "y": 0},
            "windows": list(wins),
            "active": wins[0] if wins else None,
        }
        return wm

    def test_find_window_intersection_and_exact_precedence(self):
        wins = [
            {"id": "10", "app": "vscode", "title": "Release Notes - VS Code"},
            {"id": "11", "app": "chrome_helper", "title": "Notes - Draft"},
            {"id": "12", "app": "chrome", "title": "Inbox - Gmail"},
            {"id": "13", "app": "chrome", "title": "GitHub PR #7"},
            {"id": "14", "app": "code", "title": "Notes"},
            {"id": "15", "app": "chrome", "title": "Notes"},
        ]
        wm = self._make_stub_wm(wins)

        # Exact window_id match, and missing window_id returns None (never falls through)
        self.assertEqual(wm.find_window(window_id="13")["id"], "13")
        self.assertIsNone(wm.find_window(window_id="999", app="chrome"))

        # Intersection: app="chrome" + title="GitHub" skips Gmail (#12) and returns #13
        self.assertEqual(wm.find_window(app="chrome", title="GitHub")["id"], "13")
        # Empty intersection returns None instead of returning an app-only match
        self.assertIsNone(wm.find_window(app="chrome", title="Nonexistent"))

        # Exact app match ("code" #14) beats earlier substring match ("vscode" #10)
        self.assertEqual(wm.find_window(app="code")["id"], "14")

        # Exact title match ("Notes" #14) beats earlier substring match ("Release Notes - VS Code" #10)
        self.assertEqual(wm.find_window(title="Notes")["id"], "14")

        # Exact app + exact title (#15) beats substring app + substring title (#11)
        self.assertEqual(wm.find_window(app="chrome", title="Notes")["id"], "15")

        # No criteria -> None
        self.assertIsNone(wm.find_window())


if __name__ == "__main__":
    unittest.main()
