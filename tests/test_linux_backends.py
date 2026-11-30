"""OS-independent unit tests for Linux capture, windows, background, and clipboard backends."""

from __future__ import annotations

import os
import subprocess
import sys
import types
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import capture
import clipboard
import linux_bg
import windows


class TestCaptureCLIAndStrides(unittest.TestCase):
    def test_maim_negative_and_positive_monitor_geometry(self):
        cap = capture.ScreenCapture.__new__(capture.ScreenCapture)
        cap._backend = "maim"
        cap._virtual_bounds_fn = lambda: (-1920, -200, 3840, 1280)
        recorded_cmds: list[list[str]] = []

        def _fake_run(cmd, **kwargs):
            recorded_cmds.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        fake_rgba = np.full((300, 400, 4), 128, dtype=np.uint8)
        with (
            mock.patch.object(capture.subprocess, "run", side_effect=_fake_run),
            mock.patch.object(cap, "_load_png_rgba", return_value=fake_rgba),
        ):
            f_neg = cap._capture_cli(scope="area", area=(-100, -50, 400, 300), active_rect=None, t0=0.0)
            f_mix = cap._capture_cli(scope="area", area=(-100, 0, 400, 300), active_rect=None, t0=0.0)
            f_pos = cap._capture_cli(scope="area", area=(10, 20, 400, 300), active_rect=None, t0=0.0)

        self.assertEqual(recorded_cmds[0][:3], ["maim", "-g", "400x300-100-50"])
        self.assertEqual(recorded_cmds[1][:3], ["maim", "-g", "400x300-100+0"])
        self.assertEqual(recorded_cmds[2][:3], ["maim", "-g", "400x300+10+20"])
        self.assertEqual((f_neg.origin_x, f_neg.origin_y, f_neg.width, f_neg.height), (-100, -50, 400, 300))
        self.assertEqual((f_mix.origin_x, f_mix.origin_y), (-100, 0))
        self.assertEqual((f_pos.origin_x, f_pos.origin_y), (10, 20))

    def test_unpack_strided_pixels_odd_strides_unpadded_last_row_and_validation(self):
        # 1. Non-multiple-of-4 rowstride (w=5, h=3, nch=4 -> 20 bytes/row, rowstride=22)
        w, h, nch, rs = 5, 3, 4, 22
        expected = np.arange(h * w * nch, dtype=np.uint8).reshape((h, w, nch))
        padded = np.full((h, rs), 0xEE, dtype=np.uint8)
        padded[:, : w * nch] = expected.reshape((h, w * nch))
        out = capture._unpack_strided_pixels(padded.tobytes(), w, h, rs, nch)
        self.assertTrue(np.array_equal(out, expected))

        # 2. Unpadded final row (standard GdkPixbuf byte length: (h - 1) * rs + w * nch)
        rs2 = 24
        padded2 = np.full((h, rs2), 0xDD, dtype=np.uint8)
        padded2[:, : w * nch] = expected.reshape((h, w * nch))
        unpadded_buf = padded2.tobytes()[: (h - 1) * rs2 + w * nch]
        out2 = capture._unpack_strided_pixels(unpadded_buf, w, h, rs2, nch)
        self.assertTrue(np.array_equal(out2, expected))

        # 3. Validation errors for invalid dimensions, short rowstride, and truncated buffers
        with self.assertRaisesRegex(ValueError, "Invalid image dimensions"):
            capture._unpack_strided_pixels(b"", 0, 3, 20, 4)
        with self.assertRaisesRegex(ValueError, "Rowstride"):
            capture._unpack_strided_pixels(bytes(100), 5, 3, 16, 4)
        with self.assertRaisesRegex(ValueError, "Truncated pixel buffer"):
            capture._unpack_strided_pixels(bytes(10), 5, 3, 24, 4)

    def test_load_png_rgba_and_strip_alpha_handle_unpadded_and_odd_rowstrides(self):
        w, h, rs = 5, 3, 22  # odd non-multiple-of-4 rowstride with unpadded final row
        expected = np.arange(h * w * 4, dtype=np.uint8).reshape((h, w, 4))
        rows = np.full((h, rs), 99, dtype=np.uint8)
        rows[:, : w * 4] = expected.reshape((h, w * 4))
        short_bytes = rows.tobytes()[: (h - 1) * rs + w * 4]

        created_rgb: dict[str, Any] = {}

        class _FakePixbuf:
            def __init__(self, data: bytes, width: int, height: int, rowstride: int, nch: int, has_alpha: bool):
                self._data = data
                self._w = width
                self._h = height
                self._rs = rowstride
                self._nch = nch
                self._alpha = has_alpha

            def get_has_alpha(self):
                return self._alpha

            def get_width(self):
                return self._w

            def get_height(self):
                return self._h

            def get_rowstride(self):
                return self._rs

            def get_n_channels(self):
                return self._nch

            def get_pixels(self):
                return self._data

            @staticmethod
            def new_from_file(path):
                return _FakePixbuf(short_bytes, w, h, rs, 4, True)

            @staticmethod
            def new_from_bytes(gbytes, colorspace, has_alpha, bps, width, height, rowstride):
                created_rgb["bytes"] = gbytes
                created_rgb["shape"] = (height, width, 3 if not has_alpha else 4)
                created_rgb["rowstride"] = rowstride
                return _FakePixbuf(gbytes, width, height, rowstride, 3, has_alpha)

        fake_gdkpixbuf = types.SimpleNamespace(Pixbuf=_FakePixbuf, Colorspace=types.SimpleNamespace(RGB=0))
        fake_glib = types.SimpleNamespace(Bytes=types.SimpleNamespace(new=lambda b: b))
        fake_repo = types.ModuleType("gi.repository")
        fake_repo.GdkPixbuf = fake_gdkpixbuf
        fake_repo.GLib = fake_glib
        fake_gi = types.ModuleType("gi")
        fake_gi.require_version = lambda *a, **kw: None
        fake_gi.repository = fake_repo

        with mock.patch.dict(sys.modules, {"gi": fake_gi, "gi.repository": fake_repo}):
            rgba = capture.ScreenCapture._load_png_rgba("dummy.png")
            self.assertTrue(np.array_equal(rgba, expected))

            stripped = capture.ScreenCapture._strip_alpha(_FakePixbuf(short_bytes, w, h, rs, 4, True))
            self.assertEqual(created_rgb["shape"], (h, w, 3))
            self.assertEqual(created_rgb["rowstride"], w * 3)
            got_rgb = np.frombuffer(created_rgb["bytes"], dtype=np.uint8).reshape((h, w, 3))
            self.assertTrue(np.array_equal(got_rgb, expected[:, :, :3]))
            self.assertFalse(stripped.get_has_alpha())

        # Cairo fallback branch when GdkPixbuf fails
        bgra_rows = np.zeros((h, w * 4 + 2), dtype=np.uint8)
        bgra_pix = np.zeros((h, w, 4), dtype=np.uint8)
        bgra_pix[:, :, 0] = 30   # B
        bgra_pix[:, :, 1] = 120  # G
        bgra_pix[:, :, 2] = 240  # R
        bgra_rows[:, : w * 4] = bgra_pix.reshape((h, w * 4))

        class _FakeCairoSurf:
            @staticmethod
            def create_from_png(path):
                return _FakeCairoSurf()

            def get_width(self):
                return w

            def get_height(self):
                return h

            def get_stride(self):
                return w * 4 + 2

            def get_data(self):
                return bgra_rows.tobytes()

        fake_cairo = types.ModuleType("cairo")
        fake_cairo.ImageSurface = _FakeCairoSurf
        broken_gi = types.ModuleType("gi")
        broken_gi.require_version = mock.Mock(side_effect=ImportError("no gi"))
        with mock.patch.dict(sys.modules, {"gi": broken_gi, "cairo": fake_cairo}):
            rgba_c = capture.ScreenCapture._load_png_rgba("dummy.png")
        self.assertEqual(rgba_c.shape, (h, w, 4))
        self.assertEqual(tuple(int(v) for v in rgba_c[0, 0]), (240, 120, 30, 255))

    def test_capture_cli_hidpi_scale_derivation_and_post_crop(self):
        # 1. spectacle on 2x HiDPI screen (logical 1920x1080, physical 3840x2160)
        cap_sp = capture.ScreenCapture.__new__(capture.ScreenCapture)
        cap_sp._backend = "spectacle"
        cap_sp._virtual_bounds_fn = lambda: (0, 0, 1920, 1080)
        full_2x = np.full((2160, 3840, 4), 20, dtype=np.uint8)
        # Logical (100, 50) + (5, 5) -> physical (210, 110)
        full_2x[110, 210, :3] = (250, 125, 60)

        with (
            mock.patch.object(capture.subprocess, "run", return_value=subprocess.CompletedProcess(["spectacle"], 0, b"", b"")),
            mock.patch.object(cap_sp, "_load_png_rgba", return_value=full_2x),
        ):
            f_sp = cap_sp._capture_cli(scope="area", area=(100, 50, 400, 300), active_rect=None, t0=0.0)

        self.assertEqual(f_sp.scale, 2.0)
        self.assertEqual((f_sp.origin_x, f_sp.origin_y), (100, 50))
        self.assertEqual((f_sp.width, f_sp.height), (800, 600))
        self.assertEqual((f_sp.logical_width, f_sp.logical_height), (400, 300))
        self.assertEqual(tuple(int(v) for v in f_sp.rgba[10, 10, :3]), (250, 125, 60))

        # 2. grim region capture at 2x HiDPI derives scale from physical vs requested logical size
        cap_gr = capture.ScreenCapture.__new__(capture.ScreenCapture)
        cap_gr._backend = "grim"
        cap_gr._virtual_bounds_fn = lambda: (0, 0, 1920, 1080)
        grim_2x = np.full((600, 800, 4), 40, dtype=np.uint8)
        with (
            mock.patch.object(capture.subprocess, "run", return_value=subprocess.CompletedProcess(["grim"], 0, b"", b"")),
            mock.patch.object(cap_gr, "_load_png_rgba", return_value=grim_2x),
        ):
            f_gr = cap_gr._capture_cli(scope="area", area=(100, 50, 400, 300), active_rect=None, t0=0.0)
        self.assertEqual(f_gr.scale, 2.0)
        self.assertEqual((f_gr.origin_x, f_gr.origin_y, f_gr.logical_width, f_gr.logical_height), (100, 50, 400, 300))

        # 3. scrot at fractional 1.5x scale with negative multi-monitor origin uses floor/ceil
        cap_sc = capture.ScreenCapture.__new__(capture.ScreenCapture)
        cap_sc._backend = "scrot"
        cap_sc._virtual_bounds_fn = lambda: (-100, -50, 400, 300)
        scrot_15x = np.full((450, 600, 4), 15, dtype=np.uint8)
        scrot_15x[19, 16, :3] = (11, 22, 33)
        scrot_15x[47, 47, :3] = (44, 55, 66)
        with (
            mock.patch.object(capture.subprocess, "run", return_value=subprocess.CompletedProcess(["scrot"], 0, b"", b"")),
            mock.patch.object(cap_sc, "_load_png_rgba", return_value=scrot_15x),
        ):
            f_sc = cap_sc._capture_cli(scope="area", area=(-89, -37, 21, 19), active_rect=None, t0=0.0)
        self.assertEqual(f_sc.scale, 1.5)
        self.assertEqual((f_sc.origin_x, f_sc.origin_y, f_sc.width, f_sc.height), (-89, -37, 32, 29))
        self.assertEqual(tuple(int(v) for v in f_sc.rgba[0, 0, :3]), (11, 22, 33))
        self.assertEqual(tuple(int(v) for v in f_sc.rgba[-1, -1, :3]), (44, 55, 66))

    def test_diff_frames_origin_and_scale_mismatch_and_diff_from_last(self):
        cap = capture.ScreenCapture.__new__(capture.ScreenCapture)
        cap._last_thumb = None
        cap._last_frame_rect = None
        pixels = np.full((200, 400, 4), 50, dtype=np.uint8)
        f_a = capture.Frame(pixels.copy(), origin_x=10, origin_y=20, width=400, height=200, scale=2.0, backend="synthetic", capture_ms=0.1)
        f_shifted = capture.Frame(pixels.copy(), origin_x=90, origin_y=20, width=400, height=200, scale=2.0, backend="synthetic", capture_ms=0.1)
        f_1x = capture.Frame(pixels.copy(), origin_x=10, origin_y=20, width=400, height=200, scale=1.0, backend="synthetic", capture_ms=0.1)

        # Identical origin + scale + pixels -> 0.0%
        self.assertEqual(cap.diff_frames(f_a, f_a), {"changed_pct": 0.0, "changed_bbox": None})
        # Origin mismatch with identical pixels -> 100.0% covering logical destination
        self.assertEqual(
            cap.diff_frames(f_a, f_shifted),
            {"changed_pct": 100.0, "changed_bbox": [90, 20, 200, 100]},
        )
        # Scale mismatch with identical pixels -> 100.0% covering logical destination
        self.assertEqual(
            cap.diff_frames(f_a, f_1x),
            {"changed_pct": 100.0, "changed_bbox": [10, 20, 400, 200]},
        )
        # diff_from_last resets cleanly when scale or origin changes
        self.assertIsNone(cap.diff_from_last(f_a))
        self.assertEqual(cap.diff_from_last(f_a), {"changed_pct": 0.0, "changed_bbox": None})
        self.assertIsNone(cap.diff_from_last(f_1x))
        self.assertIsNone(cap.diff_from_last(f_shifted))


class TestLinuxWindowManager(unittest.TestCase):
    def _make_wm(self, wins: list[dict[str, Any]]) -> windows.WindowManager:
        wm = windows.WindowManager.__new__(windows.WindowManager)
        wm._backend = "x11"
        wm._cached_bounds = (0, 0, 1920, 1080)
        wm._cached_bounds_at = 0.0
        wm.state = lambda: {
            "screen": {"x": 0, "y": 0, "w": 1920, "h": 1080},
            "cursor": {"x": 0, "y": 0},
            "windows": list(wins),
            "active": wins[0] if wins else None,
        }
        return wm

    def test_find_window_intersection_exact_precedence_and_window_id(self):
        wins = [
            {"id": "{aaaa-1111}", "app": "vscode", "title": "Release Notes - VS Code"},
            {"id": "{bbbb-2222}", "app": "chrome_helper", "title": "Notes - Draft"},
            {"id": "{cccc-3333}", "app": "chrome", "title": "Inbox - Gmail"},
            {"id": "{dddd-4444}", "app": "chrome", "title": "GitHub PR #9"},
            {"id": "{eeee-5555}", "app": "code", "title": "Notes"},
            {"id": "{ffff-6666}", "app": "chrome", "title": "Notes"},
        ]
        wm = self._make_wm(wins)

        # Explicit window_id matches exact first, then substring, and never falls through to app/title
        self.assertEqual(wm.find_window(window_id="{dddd-4444}")["id"], "{dddd-4444}")
        self.assertEqual(wm.find_window(window_id="dddd-4444")["id"], "{dddd-4444}")
        self.assertIsNone(wm.find_window(window_id="missing-id", app="chrome"))
        self.assertIsNone(wm.find_window())

        # Intersection: app + title skips app-only Gmail (#cccc) and matches #dddd
        self.assertEqual(wm.find_window(app="chrome", title="GitHub")["id"], "{dddd-4444}")
        self.assertIsNone(wm.find_window(app="chrome", title="Nonexistent"))

        # Exact match beats earlier substring match
        self.assertEqual(wm.find_window(app="code")["id"], "{eeee-5555}")
        self.assertEqual(wm.find_window(title="Notes")["id"], "{eeee-5555}")
        self.assertEqual(wm.find_window(app="chrome", title="Notes")["id"], "{ffff-6666}")

    def test_kscreen_doctor_ansi_colored_and_disabled_output_parsing(self):
        sample = (
            "\x1b[01;32mOutput: \x1b[0;0m1 HDMI-A-1\n"
            "\t\x1b[01;32menabled\x1b[0;0m\n"
            "\x1b[01;33m\tGeometry: \x1b[0;0m-1920,0 1920x1080\n"
            "\x1b[01;33m\tScale: \x1b[0;0m1\n"
            "\x1b[01;32mOutput: \x1b[0;0m2 HDMI-A-2\n"
            "\t\x1b[01;32menabled\x1b[0;0m\n"
            "\x1b[01;33m\tGeometry: \x1b[0;0m0,0 2259x1271\n"
            "\x1b[01;33m\tScale: \x1b[0;0m1.7\n"
            "\x1b[01;32mOutput: \x1b[0;0m3 DP-1\n"
            "\t\x1b[01;31mdisabled\x1b[0;0m\n"
            "\x1b[01;33m\tGeometry: \x1b[0;0m5000,0 1920x1080\n"
        )
        self.assertEqual(windows._parse_kscreen_doctor_bounds(sample), (-1920, 0, 4179, 1271))

        # Integration through _query_virtual_bounds()
        wm = windows.WindowManager.__new__(windows.WindowManager)
        wm._backend = "none"
        with (
            mock.patch.object(windows.shutil, "which", side_effect=lambda name: "/usr/bin/kscreen-doctor" if name == "kscreen-doctor" else None),
            mock.patch.object(windows.subprocess, "run", return_value=subprocess.CompletedProcess(["kscreen-doctor", "-o"], 0, sample, "")),
        ):
            self.assertEqual(wm._query_virtual_bounds(), (-1920, 0, 4179, 1271))

    def test_x11_state_skips_malformed_wmctrl_rows(self):
        wm = windows.WindowManager.__new__(windows.WindowManager)
        wm._backend = "x11"
        wm._cached_bounds = (0, 0, 1920, 1080)
        wm._cached_bounds_at = 1e18

        wmctrl_stdout = "\n".join([
            "",
            "too few columns here",
            "NOTHEX 0 1234 10 20 800 600 bad.App host Bad Hex",
            "0x01000001 0 N/A 10 20 800 600 bad.Pid host Bad Pid",
            "0x01000002 0 555 10 20 0 600 zero.Width host Zero Width",
            "0x02000003 0 1111 100 50 1000 700 code.Code host Project - VS Code",
            "0x02000004 0 2222 10 20 800 600 firefox.Firefox host",
        ])

        def _fake_run(cmd, **kwargs):
            if cmd[:2] == ["xdotool", "getmouselocation"]:
                return subprocess.CompletedProcess(cmd, 0, "X=321\nY=654\n", "")
            if cmd[:2] == ["xdotool", "getactivewindow"]:
                return subprocess.CompletedProcess(cmd, 0, str(0x02000003) + "\n", "")
            if cmd[:2] == ["wmctrl", "-lpGx"]:
                return subprocess.CompletedProcess(cmd, 0, wmctrl_stdout, "")
            raise AssertionError(f"Unexpected cmd: {cmd}")

        with (
            mock.patch.object(windows.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}" if name in ("xdotool", "wmctrl") else None),
            mock.patch.object(windows.subprocess, "run", side_effect=_fake_run),
        ):
            st = wm._x11_state()

        self.assertEqual(st["cursor"], {"x": 321, "y": 654})
        self.assertEqual(len(st["windows"]), 2)
        self.assertEqual(st["windows"][0]["id"], hex(0x02000003))
        self.assertEqual(st["windows"][0]["title"], "Project - VS Code")
        self.assertTrue(st["windows"][0]["active"])
        self.assertEqual(st["windows"][1]["id"], hex(0x02000004))
        self.assertEqual(st["windows"][1]["title"], "")
        self.assertEqual(st["active"]["id"], hex(0x02000003))


class TestLinuxBackgroundSession(unittest.TestCase):
    def _make_bg(self, *, with_xtst: bool = True):
        bg = linux_bg.LinuxBackgroundSession.__new__(linux_bg.LinuxBackgroundSession)
        bg._proc = mock.MagicMock()
        bg._proc.poll.return_value = None
        bg._display_str = ":99"
        bg._auth_path = None
        bg._width = 1280
        bg._height = 720
        bg._dpy = 12345
        bg._root = 1
        bg._apps = []
        bg._cursor = (0, 0)

        events: list[tuple[str, Any]] = []

        class _FakeX11:
            @staticmethod
            def XFlush(dpy):
                events.append(("flush", dpy))

        class _FakeXTst:
            @staticmethod
            def XTestFakeMotionEvent(dpy, screen, x, y, delay):
                events.append(("motion", (x, y)))

            @staticmethod
            def XTestFakeButtonEvent(dpy, btn, is_press, delay):
                events.append(("btn", (int(btn), int(is_press))))

        bg._x11 = _FakeX11()
        bg._xtst = _FakeXTst() if with_xtst else None
        bg._focus_window_under_cursor = lambda: None
        return bg, events

    def test_validation_and_scroll_clicks_clamping(self):
        bg, events = self._make_bg(with_xtst=True)
        with (
            mock.patch.object(bg, "start", side_effect=AssertionError("should not start on invalid arg")),
            mock.patch.object(bg, "move", side_effect=AssertionError("should not move on invalid arg")),
        ):
            with self.assertRaisesRegex(ValueError, "Unsupported button"):
                bg.click(10, 10, button="side")
            with self.assertRaisesRegex(ValueError, "Unsupported button"):
                bg.drag(10, 10, 50, 50, button="side")
            with self.assertRaisesRegex(ValueError, "Invalid scroll direction"):
                bg.scroll(direction="diagonal", clicks=3, x=10, y=10)
        self.assertEqual(events, [])

        # Scroll clamps clicks to [1, 100]
        bg.scroll(direction="up", clicks=500, x=20, y=30)
        btn_presses = [ev for kind, ev in events if kind == "btn"]
        self.assertEqual(len(btn_presses), 200)  # 100 down + 100 up
        self.assertTrue(all(btn == 4 for btn, _ in btn_presses))

        events.clear()
        bg.scroll(direction="left", clicks=0)
        self.assertEqual([ev for kind, ev in events if kind == "btn"], [(6, 1), (6, 0)])

    def test_xtest_and_xdotool_drag_and_click_release_in_finally(self):
        # 1. XTest click releases button in finally if sleep raises
        bg, events = self._make_bg(with_xtst=True)
        with mock.patch.object(linux_bg.time, "sleep", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                bg.click(40, 50, button="right")
        btns = [ev for kind, ev in events if kind == "btn"]
        self.assertEqual(btns, [(3, 1), (3, 0)])

        # 2. XTest drag releases button in finally on mid-drag error
        bg2, events2 = self._make_bg(with_xtst=True)
        orig_move = bg2.move
        move_count = 0

        def _flaky_move(x, y):
            nonlocal move_count
            move_count += 1
            if move_count == 2:
                raise RuntimeError("mid-drag move boom")
            return orig_move(x, y)

        bg2.move = _flaky_move
        with mock.patch.object(linux_bg.time, "sleep", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "mid-drag move boom"):
                bg2.drag(10, 10, 100, 100, button="middle", steps=4)
        btns2 = [ev for kind, ev in events2 if kind == "btn"]
        self.assertEqual(btns2, [(2, 1), (2, 0)])

        # 3. xdotool fallback drag posts mouseup in finally on error (and works normally when libXtst missing)
        bg3, _ = self._make_bg(with_xtst=False)
        cmds: list[list[str]] = []

        def _fake_subproc(cmd, **kwargs):
            cmds.append(list(cmd))
            if len(cmds) == 3:
                raise RuntimeError("xdotool mousemove failed")
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        with (
            mock.patch.object(linux_bg.shutil, "which", side_effect=lambda name: "/usr/bin/xdotool" if name == "xdotool" else None),
            mock.patch.object(linux_bg.subprocess, "run", side_effect=_fake_subproc),
            mock.patch.object(linux_bg.time, "sleep", return_value=None),
        ):
            with self.assertRaisesRegex(RuntimeError, "xdotool mousemove failed"):
                bg3.drag(10, 10, 90, 90, button="right", steps=3)

        self.assertEqual(cmds[0][:2], ["xdotool", "mousemove"])
        self.assertEqual(cmds[1], ["xdotool", "mousedown", "3"])
        self.assertEqual(cmds[-1], ["xdotool", "mouseup", "3"])

    def test_launch_and_status_reap_exited_child_processes(self):
        bg, _ = self._make_bg(with_xtst=True)
        bg._env = lambda: {"DISPLAY": ":99"}

        class _FakePopen:
            def __init__(self, pid: int, rc: int | None):
                self.pid = pid
                self._rc = rc
                self.poll_calls = 0

            def poll(self):
                self.poll_calls += 1
                return self._rc

        dead1 = _FakePopen(101, 0)
        dead2 = _FakePopen(102, 1)
        alive1 = _FakePopen(103, None)
        launched = _FakePopen(104, None)
        bg._apps = [dead1, alive1, dead2]

        with mock.patch.object(linux_bg.subprocess, "Popen", return_value=launched):
            res = bg.launch(["my-app", "--flag"], wait_ms=0)

        self.assertEqual(res["pid"], 104)
        self.assertEqual([p.pid for p in bg._apps], [103, 104])
        self.assertGreaterEqual(dead1.poll_calls, 1)
        self.assertGreaterEqual(dead2.poll_calls, 1)

        # When alive1 later exits, status() also reaps and drops it from _apps
        alive1._rc = 0
        st = bg.status()
        self.assertEqual(st["launched_pids"], [104])
        self.assertEqual([p.pid for p in bg._apps], [104])


class TestLinuxA11ySparseCache(unittest.TestCase):
    def test_sparse_cache_prunes_expired_ttl_entries(self):
        import a11y

        ax = a11y.A11yTree.__new__(a11y.A11yTree)
        ax._bus = None
        ax._atspi = types.SimpleNamespace(get_desktop=lambda _idx: object())
        ax._enabled_tried = True
        ax._orig_is_enabled = None
        ax._orig_sr_enabled = None
        ax._interactive_role_ids = set()
        ax._text_role_ids = set()
        ax._next_ref = 1
        ax._key_to_ref = {}
        ax._ref_map = {}
        ax._ref_objs = {}
        ax._last_window_key = ""
        ax._last_lines = {}
        ax._sparse_cache = {}
        ax._available = True
        ax._atexit_cb = None
        ax._pick_root = lambda desktop, **kw: None

        clock = [10.0]
        with mock.patch.object(a11y.time, "perf_counter", side_effect=lambda: clock[0]):
            ax.snapshot(window_id="w1")
            self.assertEqual(set(ax._sparse_cache.keys()), {"w1"})

            clock[0] = 11.0
            ax.snapshot(window_id="w2")
            self.assertEqual(set(ax._sparse_cache.keys()), {"w1", "w2"})

            # At t=14.5, w1 (age 4.5s >= 4.0s) is pruned while w2 (age 3.5s < 4.0s) stays
            clock[0] = 14.5
            ax.snapshot(window_id="w3")
            self.assertEqual(set(ax._sparse_cache.keys()), {"w2", "w3"})

            # At t=15.1, w2 (age 4.1s >= 4.0s) is pruned too
            clock[0] = 15.1
            ax.snapshot(window_id="w4")
            self.assertEqual(set(ax._sparse_cache.keys()), {"w3", "w4"})


class TestLinuxClipboard(unittest.TestCase):
    def test_klipper_dbus_failover_to_wayland_and_x11(self):
        # 1. Klipper get_text() fails -> clears cached proxy and falls through to wl-paste
        cb = clipboard.Clipboard.__new__(clipboard.Clipboard)
        cb._bus = None
        cb._backend = "klipper-dbus"

        class _DeadKlipper:
            def getClipboardContents(self):
                raise RuntimeError("DBus service org.kde.klipper disappeared")

            def setClipboardContents(self, text):
                raise RuntimeError("DBus service org.kde.klipper disappeared")

        cb._klipper = _DeadKlipper()

        with (
            mock.patch.dict(os.environ, {"WAYLAND_DISPLAY": "wayland-0"}, clear=True),
            mock.patch.object(clipboard.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}" if name == "wl-paste" else None),
            mock.patch.object(clipboard.subprocess, "run", return_value=subprocess.CompletedProcess(["wl-paste"], 0, "from-wayland", "")),
        ):
            self.assertEqual(cb.get_text(), "from-wayland")
        self.assertIsNone(cb._klipper)
        self.assertEqual(cb.backend, "wl-clipboard")

        # 2. Klipper set_text() fails -> falls through to xclip on X11
        cb2 = clipboard.Clipboard.__new__(clipboard.Clipboard)
        cb2._bus = None
        cb2._backend = "klipper-dbus"
        cb2._klipper = _DeadKlipper()
        calls: list[tuple[list[str], Any]] = []

        def _fake_run(cmd, **kwargs):
            calls.append((list(cmd), kwargs.get("input")))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with (
            mock.patch.dict(os.environ, {"DISPLAY": ":0"}, clear=True),
            mock.patch.object(clipboard.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}" if name == "xclip" else None),
            mock.patch.object(clipboard.subprocess, "run", side_effect=_fake_run),
        ):
            cb2.set_text("hello-x11")
        self.assertIsNone(cb2._klipper)
        self.assertEqual(cb2.backend, "xclip")
        self.assertEqual(calls, [(["xclip", "-selection", "clipboard", "-i"], "hello-x11")])

        # 3. No working backend raises RuntimeError cleanly
        cb3 = clipboard.Clipboard.__new__(clipboard.Clipboard)
        cb3._bus = None
        cb3._backend = "unavailable"
        cb3._klipper = None
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(clipboard.shutil, "which", return_value=None),
        ):
            with self.assertRaisesRegex(RuntimeError, "No clipboard backend available"):
                cb3.get_text()
            with self.assertRaisesRegex(RuntimeError, "No clipboard backend available"):
                cb3.set_text("x")

    def test_wayland_wl_copy_clear_and_failover(self):
        cb = clipboard.Clipboard.__new__(clipboard.Clipboard)
        cb._bus = None
        cb._backend = "wl-clipboard"
        cb._klipper = None
        calls: list[tuple[list[str], Any]] = []

        def _fake_run(cmd, **kwargs):
            calls.append((list(cmd), kwargs.get("input")))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with (
            mock.patch.dict(os.environ, {"WAYLAND_DISPLAY": "wayland-0"}, clear=True),
            mock.patch.object(clipboard.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}" if name == "wl-copy" else None),
            mock.patch.object(clipboard.subprocess, "run", side_effect=_fake_run),
        ):
            cb.set_text("")
            cb.clear()
            cb.set_text("copied text")

        self.assertEqual(
            calls,
            [
                (["wl-copy", "--clear"], None),
                (["wl-copy", "--clear"], None),
                (["wl-copy"], "copied text"),
            ],
        )

        # If wl-copy --clear fails and xclip is available, fall through gracefully to xclip
        calls2: list[list[str]] = []

        def _fail_wl_copy(cmd, **kwargs):
            calls2.append(list(cmd))
            if cmd[0] == "wl-copy":
                raise subprocess.CalledProcessError(1, cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with (
            mock.patch.dict(os.environ, {"WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0"}, clear=True),
            mock.patch.object(clipboard.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}" if name in ("wl-copy", "xclip") else None),
            mock.patch.object(clipboard.subprocess, "run", side_effect=_fail_wl_copy),
        ):
            cb.clear()
        self.assertEqual(calls2, [["wl-copy", "--clear"], ["xclip", "-selection", "clipboard", "-i"]])


if __name__ == "__main__":
    unittest.main()
