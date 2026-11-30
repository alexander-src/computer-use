"""Deterministic adversarial fuzz suite and multi-monitor negative-origin invariant tests.

Zero external dependencies, fixed-seed RNGs, runs in <0.5s across Linux, macOS, and Windows.
"""

from __future__ import annotations

import math
import os
import random
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import numpy as np

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import a11y
import capture
import computer_use_mcp as mcp
import fast_ocr
import macos_backend
import uinput_driver
import win32_backend


def _make_frame(
    w: int,
    h: int,
    fill: tuple[int, int, int, int] = (20, 20, 20, 255),
    *,
    ox: int = 0,
    oy: int = 0,
    scale: float = 1.0,
    backend: str = "synthetic",
) -> capture.Frame:
    arr = np.empty((h, w, 4), dtype=np.uint8)
    arr[:, :] = fill
    return capture.Frame(
        rgba=arr,
        origin_x=ox,
        origin_y=oy,
        width=w,
        height=h,
        scale=scale,
        backend=backend,
        capture_ms=0.1,
    )


def _stub_linux_capture() -> capture.ScreenCapture:
    cap = capture.ScreenCapture.__new__(capture.ScreenCapture)
    cap._last_thumb = None
    cap._last_frame_rect = None
    return cap


def _stub_win_capture() -> win32_backend.WinScreenCapture:
    cap = win32_backend.WinScreenCapture.__new__(win32_backend.WinScreenCapture)
    cap._last_thumb = None
    cap._last_frame_rect = None
    return cap


def _stub_mac_capture() -> macos_backend.MacScreenCapture:
    cap = macos_backend.MacScreenCapture.__new__(macos_backend.MacScreenCapture)
    cap._last_thumb = None
    cap._last_frame_rect = None
    return cap


class _MinimalWM:
    def __init__(self, bounds: tuple[int, int, int, int], active: dict[str, Any] | None = None) -> None:
        self.backend = "mock"
        self._bounds = bounds
        self._active = active

    def virtual_bounds(self) -> tuple[int, int, int, int]:
        return self._bounds

    def screen_size(self) -> tuple[int, int]:
        return self._bounds[2], self._bounds[3]

    def state(self) -> dict[str, Any]:
        return {
            "active": self._active,
            "windows": [self._active] if self._active else [],
            "cursor": {"x": self._bounds[0] + 10, "y": self._bounds[1] + 10},
        }


class _MinimalA11y:
    def __init__(self, refs: dict[int, dict[str, Any]] | None = None) -> None:
        self.available = True
        self._ref_map = dict(refs or {})

    def get_ref(self, ref_id: int) -> dict[str, Any] | None:
        return self._ref_map.get(int(ref_id))

    def find_by_text(self, query: str) -> dict[str, Any] | None:
        q = query.strip().lower()
        for el in self._ref_map.values():
            if el.get("name", "").lower() == q:
                return el
        return None

    def snapshot(self, **kwargs: Any) -> dict[str, Any]:
        return {"available": True, "elements": list(self._ref_map.values()), "text_lines": [], "formatted": ""}


class _MinimalCapture:
    def __init__(self, frame: capture.Frame) -> None:
        self.backend = "mock"
        self.frame = frame
        self.calls: list[dict[str, Any]] = []

    def capture(self, **kwargs: Any) -> capture.Frame:
        self.calls.append(kwargs)
        return self.frame

    def diff_from_last(self, frame: capture.Frame, **kwargs: Any) -> None:
        return None

    def encode(self, frame: capture.Frame, **kwargs: Any) -> dict[str, Any]:
        return {
            "data_b64": "",
            "mime_type": "image/jpeg",
            "bytes": 1024,
            "image_w": frame.width,
            "image_h": frame.height,
            "capture_ms": 0.1,
            "encode_ms": 0.1,
            "total_ms": 0.2,
        }


class _MinimalOCR:
    def __init__(self, words: list[dict[str, Any]] | None = None) -> None:
        self.available = True
        self._words = list(words or [])

    def scan_frame(self, frame: capture.Frame, **kwargs: Any) -> list[dict[str, Any]]:
        return list(self._words)

    def find_text(self, frame: capture.Frame, query: str) -> dict[str, Any] | None:
        return fast_ocr.match_ocr_phrase(self._words, query)


class _DummyStub:
    backend = "mock"
    active = False

    def active_dirty_rect(self) -> None:
        return None

    def close(self) -> None:
        return None


def _build_neg_engine(
    bounds: tuple[int, int, int, int],
    *,
    active: dict[str, Any] | None = None,
    refs: dict[int, dict[str, Any]] | None = None,
    ocr_words: list[dict[str, Any]] | None = None,
) -> tuple[mcp.DesktopEngine, _MinimalCapture]:
    ox, oy, _, _ = bounds
    cap = _MinimalCapture(_make_frame(320, 200, ox=ox, oy=oy))
    eng = mcp.DesktopEngine(
        windows=_MinimalWM(bounds, active=active),
        capture=cap,
        a11y=_MinimalA11y(refs),
        clipboard=_DummyStub(),
        input_driver=_DummyStub(),
        overlay=_DummyStub(),
        background=_DummyStub(),
        ocr=_MinimalOCR(ocr_words),
    )
    return eng, cap


class TestNegativeMultiMonitorCoordinates(unittest.TestCase):
    """Explicit regression tests for left-of-primary and above-primary monitors and clipping."""

    def test_resolve_point_left_and_above_monitors(self) -> None:
        # Left monitor [-1920, 0) + Above monitor [0, -1080) + Primary [0, 1920) x [0, 1080)
        bounds = (-1920, -1080, 3840, 2160)
        active = {"id": "w1", "app": "kate", "title": "Notes", "x": -1600, "y": -900, "w": 800, "h": 600}
        refs = {
            1: {"ref": 1, "name": "Deploy", "bbox": [-1500, -800, 120, 36], "center": [-1440, -782]},
        }
        ocr_words = [
            {"text": "Save", "x": -1200, "y": -500, "w": 60, "h": 20, "conf": 95.0},
            {"text": "Draft", "x": -1130, "y": -500, "w": 60, "h": 20, "conf": 93.0},
        ]
        eng, _ = _build_neg_engine(bounds, active=active, refs=refs, ocr_words=ocr_words)

        # Negative absolute coords stay exact; out-of-bounds clamp to virtual bounds
        self.assertEqual(eng.resolve_point({"x": -1500, "y": -800}), (-1500, -800))
        self.assertEqual(eng.resolve_point({"x": -5000, "y": -5000}), (-1920, -1080))
        self.assertEqual(eng.resolve_point({"x": 9999, "y": 9999}), (1919, 1079))

        # Normalized 0..1000 over negative-origin virtual desktop and active window
        self.assertEqual(eng.resolve_point({"nx": 0, "ny": 0, "coord_scope": "screen"}), (-1920, -1080))
        self.assertEqual(eng.resolve_point({"nx": 1000, "ny": 1000, "coord_scope": "screen"}), (1919, 1079))
        self.assertEqual(
            eng.resolve_point({"nx": 0, "ny": 0, "coord_scope": "active"}, active_win=active),
            (-1600, -900),
        )
        self.assertEqual(
            eng.resolve_point({"nx": 1000, "ny": 1000, "coord_scope": "active"}, active_win=active),
            (-801, -301),
        )

        # Ref, text, and target alias on negative-origin monitors
        self.assertEqual(eng.resolve_point({"ref": 1, "offset_x": -10, "offset_y": 5}), (-1450, -777))
        self.assertEqual(eng.resolve_point({"op": "click", "target": "Deploy"}), (-1440, -782))
        self.assertEqual(eng.resolve_point({"op": "click", "text": "Save Draft"}), (-1135, -490))

    def test_crop_frame_logical_negative_origins_disjoint_and_degenerate(self) -> None:
        # Left+above monitor frame at (-1920, -1080), 1.5x fractional HiDPI (logical 400x300, physical 600x450)
        fr = _make_frame(600, 450, ox=-1920, oy=-1080, scale=1.5)
        fr.rgba[15, 30, :3] = (200, 100, 50)
        cropped = mcp.DesktopEngine._crop_frame_logical(fr, (-1900, -1070, 80, 60), pad=0)
        self.assertEqual((cropped.origin_x, cropped.origin_y), (-1900, -1070))
        self.assertEqual((cropped.width, cropped.height), (120, 90))
        self.assertEqual(tuple(int(v) for v in cropped.rgba[0, 0, :3]), (200, 100, 50))

        # Partial overlap clips cleanly without shifting far edge
        partial = mcp.DesktopEngine._crop_frame_logical(fr, (-1960, -1100, 100, 80), pad=0)
        self.assertEqual((partial.origin_x, partial.origin_y), (-1920, -1080))
        self.assertEqual((partial.width, partial.height), (90, 90))

        # Completely disjoint boxes (left of frame, right of frame, above, below) raise ValueError
        for bad_box in (
            (-2400, -1050, 100, 50),  # far left
            (-1920 - 100, -1050, 100, 50),  # touching left edge (zero overlap)
            (-1520, -1050, 100, 50),  # touching right edge (zero overlap)
            (-1800, -1200, 100, 120),  # touching top edge (zero overlap)
            (-1800, -780, 100, 50),  # touching bottom edge (zero overlap)
            (100, 100, 80, 40),  # primary monitor while frame is on left monitor
        ):
            with self.assertRaises(ValueError, msg=f"Expected disjoint error for {bad_box!r}"):
                mcp.DesktopEngine._crop_frame_logical(fr, bad_box, pad=0)

        # Degenerate dims, negative pad, bools, NaN/Inf, and empty frames raise ValueError
        for bad_box, pad in (
            ((-1900, -1070, 0, 50), 0),
            ((-1900, -1070, 50, -5), 0),
            ((-1900, -1070, 50, 50), -1),
            ((True, -1070, 50, 50), 0),
            ((float("nan"), -1070, 50, 50), 0),
            ((-1900, -1070, float("inf"), 50), 0),
        ):
            with self.assertRaises(ValueError, msg=f"bad_box={bad_box!r}, pad={pad!r}"):
                mcp.DesktopEngine._crop_frame_logical(fr, bad_box, pad=pad)  # type: ignore[arg-type]

        empty_fr = _make_frame(0, 0, ox=-1920, oy=0)
        with self.assertRaises(ValueError):
            mcp.DesktopEngine._crop_frame_logical(empty_fr, (-1920, 0, 10, 10), pad=0)

    def test_disjoint_ignore_rect_never_masks_edge_and_hidpi_edge_bbox_stays_in_bounds(self) -> None:
        # 1. Regression for _apply_ignore_rects false-masking column 0 from a disjoint left-monitor rect
        before = _make_frame(1080, 1080, (10, 10, 10, 255), ox=0, oy=0, scale=1.0)
        after = _make_frame(1080, 1080, (10, 10, 10, 255), ox=0, oy=0, scale=1.0)
        # Change column 0..5 right along the left border of primary monitor
        after.rgba[0:60, 0:6, :3] = (240, 240, 240)

        for cap in (_stub_linux_capture(), _stub_win_capture(), _stub_mac_capture()):
            d_raw = cap.diff_frames(before, after)
            self.assertGreater(d_raw["changed_pct"], 0.0)
            # Disjoint rect on left monitor touching x=0 and 5px away must NOT mask column 0!
            d_left_touch = cap.diff_frames(before, after, ignore_rects=[(-100, 0, 100, 100)])
            d_left_gap = cap.diff_frames(before, after, ignore_rects=[(-105, 0, 100, 100)])
            self.assertEqual(d_left_touch, d_raw)
            self.assertEqual(d_left_gap, d_raw)

        # 2. Regression for HiDPI banker's rounding overflow: width=12, scale=2.0, rightmost pixel x=11 changed
        b_hi = _make_frame(12, 12, (10, 10, 10, 255), ox=-1920, oy=-1080, scale=2.0)
        a_hi = _make_frame(12, 12, (10, 10, 10, 255), ox=-1920, oy=-1080, scale=2.0)
        a_hi.rgba[11, 11, :3] = (250, 250, 250)
        for cap in (_stub_linux_capture(), _stub_win_capture(), _stub_mac_capture()):
            d = cap.diff_frames(b_hi, a_hi)
            self.assertIsNotNone(d["changed_bbox"])
            bx, by, bw, bh = d["changed_bbox"]
            self.assertGreaterEqual(bx, -1920)
            self.assertGreaterEqual(by, -1080)
            self.assertLessEqual(bx + bw, -1920 + a_hi.logical_width)
            self.assertLessEqual(by + bh, -1080 + a_hi.logical_height)
            # Must feed directly back into _crop_frame_logical(pad=0) without error
            cropped = capture.crop_frame_logical(a_hi, (bx, by, bw, bh), pad=0)
            self.assertGreaterEqual(cropped.width, 1)
            self.assertGreaterEqual(cropped.height, 1)

    def test_tool_screenshot_and_parse_area_edge_cases(self) -> None:
        # _parse_area rejects bool, None entries, Inf/NaN, and malformed types with ValueError (never TypeError/OverflowError)
        for bad in (
            [True, 0, 10, 10],
            [0, False, 10, 10],
            [None, 0, 10, 10],
            [0, 0, None, 10],
            [float("inf"), 0, 10, 10],
            [float("-inf"), 0, 10, 10],
            [float("nan"), 0, 10, 10],
            [{}, 0, 10, 10],
            [[], 0, 10, 10],
            [0, 0, 0, 10],
            [0, 0, 10, -1],
        ):
            with self.assertRaises(ValueError, msg=f"bad_area={bad!r}"):
                mcp.DesktopEngine._parse_area(bad, required=False)

        self.assertEqual(mcp.DesktopEngine._parse_area([-1920, -1080, 800, 600]), (-1920, -1080, 800, 600))

        # tool_screenshot(scope="ref") handles negative-origin refs, rejects negative pad / degenerate / completely offscreen refs
        refs = {
            1: {"ref": 1, "name": "LeftBtn", "bbox": [-1910, -1070, 80, 30], "center": [-1870, -1055]},
            2: {"ref": 2, "name": "Offscreen", "bbox": [-3000, -2000, 80, 30], "center": [-2960, -1985]},
            3: {"ref": 3, "name": "ZeroBox", "bbox": [-500, -500, 0, 20], "center": [-500, -490]},
        }
        eng, cap = _build_neg_engine((-1920, -1080, 3840, 2160), refs=refs)
        eng.tool_screenshot({"scope": "ref", "ref": 1, "pad": 40, "diff_from_last": False})
        self.assertEqual(cap.calls[-1]["area"], (-1920, -1080, 130, 80))

        with self.assertRaisesRegex(ValueError, "pad must be >= 0"):
            eng.tool_screenshot({"scope": "ref", "ref": 1, "pad": -5})
        with self.assertRaisesRegex(ValueError, "outside virtual bounds"):
            eng.tool_screenshot({"scope": "ref", "ref": 2, "pad": 10})
        with self.assertRaisesRegex(ValueError, "degenerate bbox"):
            eng.tool_screenshot({"scope": "ref", "ref": 3, "pad": 10})

    def test_cli_scrot_disjoint_and_wayland_negative_offset(self) -> None:
        # scrot CLI crop rejects disjoint/degenerate area instead of clamping to 1px sliver
        cap_sc = capture.ScreenCapture.__new__(capture.ScreenCapture)
        cap_sc._backend = "scrot"
        cap_sc._virtual_bounds_fn = lambda: (-1920, -1080, 1920, 1080)
        full_img = np.full((1080, 1920, 4), 20, dtype=np.uint8)
        with (
            mock.patch.object(capture.subprocess, "run", return_value=subprocess.CompletedProcess(["scrot"], 0, b"", b"")),
            mock.patch.object(cap_sc, "_load_png_rgba", return_value=full_img),
        ):
            with self.assertRaisesRegex(ValueError, "does not intersect"):
                cap_sc._capture_cli(scope="area", area=(100, 100, 50, 50), active_rect=None, t0=0.0)
            with self.assertRaisesRegex(ValueError, "must be positive"):
                cap_sc._capture_cli(scope="area", area=(-500, -500, 0, 50), active_rect=None, t0=0.0)

        # Wayland AT-SPI2 coordinate offset calibration on left & above monitors + degenerate size guard
        with mock.patch.dict(os.environ, {"WAYLAND_DISPLAY": "wayland-0"}):
            self.assertEqual(
                a11y.A11yTree._wayland_coord_offset((0, 0, 1200, 800), (-1920, 0, 1200, 800)),
                (-1920, 0),
            )
            self.assertEqual(
                a11y.A11yTree._wayland_coord_offset((0, 0, 1200, 800), (0, -1080, 1200, 800)),
                (0, -1080),
            )
            # CSD shadow padding on negative-origin window
            self.assertEqual(
                a11y.A11yTree._wayland_coord_offset((0, 0, 1240, 840), (-1920, -1080, 1200, 800)),
                (-1940, -1100),
            )
            # Degenerate window_rect (ww=0, wh=0) must NOT apply bogus CSD padding
            self.assertEqual(
                a11y.A11yTree._wayland_coord_offset((0, 0, 50, 50), (-1920, -1080, 0, 0)),
                (-1920, -1080),
            )

    def test_negative_origin_bg_capture_ocr_fingerprint_and_abs_mapping(self) -> None:
        # 1. WinBackgroundSession and MacBackgroundSession crop negative-origin frames and reject disjoint/degenerate areas
        neg_frame = _make_frame(400, 300, (40, 50, 60, 255), ox=-1920, oy=-1080, scale=2.0)
        neg_frame.rgba[20, 40, :3] = (222, 111, 55)

        wbg = win32_backend.WinBackgroundSession.__new__(win32_backend.WinBackgroundSession)
        wbg._require_hwnd = lambda: 42  # type: ignore[method-assign]
        wbg._cap = mock.MagicMock()
        wbg._cap.capture_window_bg.return_value = neg_frame
        wcrop = wbg.capture(area=(-1900, -1070, 80, 60))
        self.assertEqual((wcrop.origin_x, wcrop.origin_y, wcrop.width, wcrop.height), (-1900, -1070, 160, 120))
        self.assertEqual(tuple(int(v) for v in wcrop.rgba[0, 0, :3]), (222, 111, 55))
        with self.assertRaises(ValueError):
            wbg.capture(area=(100, 100, 80, 60))  # completely disjoint (primary monitor)
        with self.assertRaises(ValueError):
            wbg.capture(area=(-1900, -1070, 0, 60))

        mbg = macos_backend.MacBackgroundSession.__new__(macos_backend.MacBackgroundSession)
        mbg._require = lambda: (99, 1001)  # type: ignore[method-assign]
        mbg.window_rect = lambda: (-1920, -1080, 200, 150)  # type: ignore[method-assign]
        mbg._capture = mock.MagicMock()
        mbg._capture.capture_window_bg.return_value = neg_frame
        mcrop = mbg.capture(area=(-1900, -1070, 80, 60))
        self.assertEqual((mcrop.origin_x, mcrop.origin_y, mcrop.width, mcrop.height), (-1900, -1070, 160, 120))
        self.assertEqual(tuple(int(v) for v in mcrop.rgba[0, 0, :3]), (222, 111, 55))
        with self.assertRaises(ValueError):
            mbg.capture(area=(100, 100, 80, 60))

        # 2. FastOCR._frame_fingerprint distinguishes identical pixels across negative vs primary origins
        pixels = np.full((64, 128, 4), 77, dtype=np.uint8)
        fp_primary = fast_ocr.FastOCR._frame_fingerprint(pixels, 0, 0, 1.0, 35.0)
        fp_left = fast_ocr.FastOCR._frame_fingerprint(pixels, -1920, 0, 1.0, 35.0)
        fp_above = fast_ocr.FastOCR._frame_fingerprint(pixels, 0, -1080, 1.0, 35.0)
        self.assertEqual(len({fp_primary, fp_left, fp_above}), 3)

        # 3. Absolute pointer mapping invariants across negative multi-monitor bounds (Linux uinput & Win32)
        rng = random.Random(20261134)
        for _ in range(100):
            vx = rng.choice([-3840, -1920, -1280, 0])
            vy = rng.choice([-1440, -1080, -720, 0])
            vw = rng.choice([1, 800, 1920, 3840, 5760])
            vh = rng.choice([1, 600, 1080, 2160])
            drv = uinput_driver.InputDriver.__new__(uinput_driver.InputDriver)
            drv._virtual_bounds_fn = lambda b=(vx, vy, vw, vh): b
            drv._screen_size_fn = lambda s=(vw, vh): s
            x = rng.randint(vx - 500, vx + vw + 500)
            y = rng.randint(vy - 500, vy + vh + 500)
            cx, cy, ax, ay = drv._screen_to_abs(x, y)
            wcx, wcy, wax, way = win32_backend.win_virtual_to_abs(x, y, (vx, vy, vw, vh))
            self.assertEqual((cx, cy, ax, ay), (wcx, wcy, wax, way))
            self.assertTrue(vx <= cx <= vx + vw - 1)
            self.assertTrue(vy <= cy <= vy + vh - 1)
            self.assertTrue(0 <= ax <= 65535)
            self.assertTrue(0 <= ay <= 65535)


class TestKeyComboFuzzInvariants(unittest.TestCase):
    """600+ deterministic adversarial key combo strings/lists across Linux, Windows, and macOS parsers."""

    def test_fuzz_key_combo_parsers_600_cases(self) -> None:
        rng = random.Random(20261130)
        atoms = [
            "ctrl", "shift", "alt", "super", "cmd", "win", "meta", "option", "lctrl", "rshift",
            "a", "z", "A", "0", "9", "f1", "f12", "enter", "return", "esc", "tab", "space",
            " ", "  ", "\t", "\n", "", "+", "++", "+++", "-", "=", "!", "@", "#", "$", "%",
            "~", "|", "\\", "/", ".", ",", "£", "¬", "日本語", "🔥", "\x00", "unknown_key",
            "up", "down", "left", "right", "pgup", "del", "backspace",
        ]
        delims = ["+", " + ", "+ ", " +", "++", "+++", "", " "]

        # Explicit adversarial cases first
        cases: list[Any] = [
            "", " ", "   ", "\t", "\n", "+", "++", "+++", "++++",
            "ctrl+", "+ctrl", "ctrl++", "ctrl+++", "ctrl+ ", "ctrl+shift+ ", "ctrl + +",
            "ctrl++ ", "+ ", "+a", "ctrl+1+!", "ctrl+!+!", "#+#", "shift+shift+a",
            ["ctrl", " "], ["ctrl+shift", " "], [" "], ["", "   "], ["+", "+"],
            ("ctrl", "a"), [], None, 123, True, {}, ["ctrl", None], ["ctrl", 42], [["ctrl"]],
        ]

        # Generate 600 randomized adversarial strings and lists
        for idx in range(600):
            kind = idx % 4
            if kind == 0:
                n = rng.randint(1, 5)
                parts = [rng.choice(atoms) for _ in range(n)]
                sep = rng.choice(delims)
                cases.append(sep.join(parts))
            elif kind == 1:
                n = rng.randint(1, 5)
                cases.append([rng.choice(atoms) for _ in range(n)])
            elif kind == 2:
                # Arbitrary random character mix including +, spaces, punctuation, Unicode
                alphabet = "abcXYZ01+ \t\n!@#$-=_/日本語🚀\x00"
                ln = rng.randint(0, 14)
                cases.append("".join(rng.choice(alphabet) for _ in range(ln)))
            else:
                # Mix valid tokens with occasional bad element types
                if rng.random() < 0.35:
                    cases.append([rng.choice(atoms), rng.choice([None, 0, True, {}, ["nested"]])])
                else:
                    cases.append(rng.choice(atoms) + "+" + rng.choice(atoms) + rng.choice(["", "+", " ", "++"]))

        self.assertGreaterEqual(len(cases), 600)

        for case in cases:
            # 1. _split_combo_tokens
            try:
                toks = uinput_driver._split_combo_tokens(case)
            except ValueError:
                toks = None
            if toks is not None:
                self.assertIsInstance(toks, list)
                for t in toks:
                    self.assertIsInstance(t, str)
                    self.assertTrue(len(t) > 0 and t == t.strip(), msg=f"Bad token {t!r} from {case!r}")

            # 2. Linux parse_key_combo (US and UK layouts): strictly deduplicated keycodes
            for lay in ("us", "gb"):
                try:
                    parsed = uinput_driver.parse_key_combo(case, layout=lay)
                except ValueError:
                    parsed = None
                if parsed is not None:
                    self.assertGreater(len(parsed), 0, msg=f"Empty parse for {case!r}")
                    codes = [c for _, c in parsed]
                    self.assertEqual(len(codes), len(set(codes)), msg=f"Duplicate keycodes for {case!r} ({lay}): {parsed}")
                    self.assertTrue(all(isinstance(c, int) and c > 0 for c in codes))

            # 3. X11 combo string
            try:
                x11 = uinput_driver.to_x11_combo(case)
            except ValueError:
                x11 = None
            if x11 is not None:
                self.assertIsInstance(x11, str)
                self.assertGreater(len(x11), 0)

            # 4. Windows parse_win_key_combo: strictly deduplicated VKs
            try:
                wparsed = win32_backend.parse_win_key_combo(case)
            except ValueError:
                wparsed = None
            if wparsed is not None:
                self.assertGreater(len(wparsed), 0)
                vks = [vk for _, vk in wparsed]
                self.assertEqual(len(vks), len(set(vks)), msg=f"Duplicate VKs for {case!r}: {wparsed}")

            # 5. macOS parse_mac_key_combo: strictly deduplicated keycodes & non-negative flags
            try:
                mparsed = macos_backend.parse_mac_key_combo(case)
            except ValueError:
                mparsed = None
            if mparsed is not None:
                mcodes, mflags = mparsed
                self.assertGreater(len(mcodes), 0)
                self.assertEqual(len(mcodes), len(set(mcodes)), msg=f"Duplicate mac keycodes for {case!r}: {mcodes}")
                self.assertGreaterEqual(mflags, 0)


class TestOcrPhraseFuzzInvariants(unittest.TestCase):
    """600+ deterministic adversarial OCR word layouts and queries."""

    def test_nan_conf_never_poisons_exact_match(self) -> None:
        words = [
            {"text": "SaveAll", "x": -1500, "y": -800, "w": 80, "h": 20, "conf": float("nan")},
            {"text": "Save", "x": -1200, "y": -800, "w": 60, "h": 20, "conf": 95.0},
        ]
        hit = fast_ocr.match_ocr_phrase(words, "Save")
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertEqual(hit["match_type"], "exact")
        self.assertEqual(hit["bbox"], [-1200, -800, 60, 20])
        self.assertEqual(hit["center"], [-1170, -790])

    def test_fuzz_match_ocr_phrase_and_compact_600_cases(self) -> None:
        rng = random.Random(20261131)
        vocab = [
            "Save", "Cancel", "Settings", "Export", "File", "Edit", "auto-save", "v2.9.0",
            "path/to/file.txt", "+", "-", ">", "|", "...", "?!", "Über", "Café", "日本語",
            "🚀", "OK", "Apply", "Changes", "", "   ",
        ]
        valid_match_types = {"exact", "substring", "phrase_exact", "phrase_sub"}

        for case_i in range(600):
            origin_x = rng.choice([-3840, -1920, -500, 0, 1920])
            origin_y = rng.choice([-1080, -400, 0, 500])
            n_words = rng.randint(0, 14)
            words: list[Any] = []
            for j in range(n_words):
                r = rng.random()
                if r < 0.14:
                    # Inject malformed / degenerate / non-finite word entries
                    bad_entry = rng.choice([
                        None,
                        "not-a-dict",
                        {"text": "MissingXY"},
                        {"text": 123, "x": origin_x, "y": origin_y, "w": 40, "h": 18, "conf": 90.0},
                        {"text": "ZeroW", "x": origin_x, "y": origin_y, "w": 0, "h": 18, "conf": 90.0},
                        {"text": "NegH", "x": origin_x, "y": origin_y, "w": 40, "h": -10, "conf": 90.0},
                        {"text": "NaNX", "x": float("nan"), "y": origin_y, "w": 40, "h": 18, "conf": 90.0},
                        {"text": "InfW", "x": origin_x, "y": origin_y, "w": float("inf"), "h": 18, "conf": 90.0},
                        {"text": "BoolY", "x": origin_x, "y": True, "w": 40, "h": 18, "conf": 90.0},
                        {"text": "NaNConf", "x": origin_x + j * 50, "y": origin_y, "w": 40, "h": 18, "conf": float("nan")},
                        {"text": "InfConf", "x": origin_x + j * 50, "y": origin_y, "w": 40, "h": 18, "conf": float("inf")},
                    ])
                    words.append(bad_entry)
                else:
                    row = rng.randint(0, 3)
                    wx = origin_x + j * rng.randint(20, 110) + rng.choice([0, 0.5])
                    wy = origin_y + row * 40 + rng.randint(-4, 4)
                    ww = rng.randint(8, 90)
                    wh = rng.randint(8, 28)
                    conf = rng.choice([35.0, 72.5, 96.2, float("nan"), None])
                    entry: dict[str, Any] = {"text": rng.choice(vocab), "x": wx, "y": wy, "w": ww, "h": wh}
                    if conf is not None:
                        entry["conf"] = conf
                    words.append(entry)

            # Pick query: sometimes from the layout, sometimes multi-word/punctuation/empty/non-str
            q_kind = case_i % 5
            if q_kind == 0:
                query: Any = rng.choice(vocab)
            elif q_kind == 1:
                query = f"{rng.choice(vocab)} {rng.choice(vocab)}"
            elif q_kind == 2:
                query = f"{rng.choice(vocab)} {rng.choice(['>', '|', '-', '/'])} {rng.choice(vocab)}"
            elif q_kind == 3:
                query = rng.choice(["", "   ", "+++", "日本語", "Über Café", "🚀", "nonexistent_xyz"])
            else:
                query = rng.choice([None, 123, "Save Changes", "path/to/file.txt"])

            hit = fast_ocr.match_ocr_phrase(words, query)
            if hit is not None:
                self.assertIn(hit["match_type"], valid_match_types)
                self.assertIsInstance(hit["text"], str)
                self.assertTrue(hit["text"].strip())
                self.assertTrue(math.isfinite(hit["conf"]))
                bx, by, bw, bh = hit["bbox"]
                cx, cy = hit["center"]
                for coord in (bx, by, bw, bh, cx, cy):
                    self.assertIsInstance(coord, int)
                self.assertGreaterEqual(bw, 1)
                self.assertGreaterEqual(bh, 1)
                self.assertGreaterEqual(cx, bx)
                self.assertLessEqual(cx, bx + bw)
                self.assertGreaterEqual(cy, by)
                self.assertLessEqual(cy, by + bh)

            compact = fast_ocr.format_ocr_compact(words)
            self.assertIsInstance(compact, str)
            self.assertGreater(len(compact), 0)


class TestValidateActStepsFuzzInvariants(unittest.TestCase):
    """600+ randomly mutated valid & invalid step specs must never raise unexpected exceptions."""

    @staticmethod
    def _random_valid_step(rng: random.Random, *, background: bool, depth: int = 0) -> dict[str, Any]:
        ops = [
            "click", "click_and_type", "wait_and_click", "move", "hover", "drag",
            "scroll", "type", "key", "hotkey", "press", "keys", "launch", "wait", "screenshot",
        ]
        if not background:
            ops.extend(["open_url", "ax_action", "focus", "window"])
        if depth < 2:
            ops.append("repeat")
        op = rng.choice(ops)
        if op == "click":
            s: dict[str, Any] = {
                "op": "click",
                "x": rng.randint(-1920, 1920),
                "y": rng.randint(-1080, 1080),
                "button": rng.choice(["left", "right", "middle", None]),
                "count": rng.choice([1, 2, None]),
            }
            if rng.random() < 0.4:
                s["modifiers"] = rng.choice(["ctrl+shift", ["ctrl", "alt"], None])
            return s
        if op in ("move", "hover"):
            if rng.random() < 0.5:
                return {"op": op, "x": rng.uniform(-1920, 1920), "y": rng.uniform(-1080, 1080)}
            return {"op": op, "nx": rng.uniform(0, 1000), "ny": rng.uniform(0, 1000), "coord_scope": rng.choice(["screen", "active", "last_image"])}
        if op == "drag":
            return {
                "op": "drag",
                "from_x": rng.randint(-1920, 1000),
                "from_y": rng.randint(-1080, 1000),
                "to_nx": rng.randint(0, 1000),
                "to_ny": rng.randint(0, 1000),
                "steps": rng.randint(1, 20),
            }
        if op == "scroll":
            return {"op": "scroll", "direction": rng.choice(["up", "down", "left", "right"]), "clicks": rng.randint(1, 10)}
        if op == "type":
            return {"op": "type", "text": rng.choice(["hello", "", "日本語"]), "mode": rng.choice(["auto", "paste", "keys"])}
        if op == "click_and_type":
            return {"op": "click_and_type", "target": "Search", "value": "query", "mode": rng.choice(["auto", "paste", "keys"])}
        if op == "wait_and_click":
            return {"op": "wait_and_click", "text": "Continue", "timeout_ms": rng.randint(0, 5000), "poll_ms": rng.uniform(0, 100)}
        if op == "open_url":
            return {"op": "open_url", "url": "https://example.com"}
        if op in ("key", "hotkey", "press"):
            return {"op": op, "keys": rng.choice(["ctrl+s", "enter", " ", "ctrl+ ", ["ctrl", " "], "ctrl++"]), "count": rng.randint(1, 3)}
        if op == "keys":
            return {"op": "keys", "sequence": ["ctrl+a", " ", ["ctrl", "c"]], "delay_ms": rng.uniform(0, 20)}
        if op == "repeat":
            return {
                "op": "repeat",
                "count": rng.randint(1, 3),
                "steps": [TestValidateActStepsFuzzInvariants._random_valid_step(rng, background=background, depth=depth + 1)],
            }
        if op == "ax_action":
            return {"op": "ax_action", "ref": rng.randint(1, 50)}
        if op == "focus":
            return {"op": "focus", "app": "kate"}
        if op == "window":
            return {
                "op": "window",
                "window_action": rng.choice(["focus", "minimize", "maximize", "unmaximize", "close", "move_resize"]),
                "x": rng.randint(-1920, 1000),
                "y": rng.randint(-1080, 1000),
                "w": rng.randint(100, 1200),
                "h": rng.randint(100, 900),
            }
        if op == "launch":
            return {"op": "launch", "command": rng.choice(["kate", ["python3", "-V"]])}
        if op == "wait":
            return rng.choice([
                {"op": "wait", "ms": rng.randint(0, 500)},
                {"op": "wait", "change": True, "threshold_pct": 0.1, "area": [-500, -200, 200, 150]},
                {"op": "wait", "text": "Ready", "timeout_ms": 1000},
                {"op": "wait", "gone": "Loading", "timeout_ms": 1000},
            ])
        # screenshot
        if background:
            return {"op": "screenshot", "format": rng.choice(["jpeg", "png"]), "quality": rng.randint(1, 100), "area": [-100, -50, 200, 150]}
        return {"op": "screenshot", "scope": "area", "area": [-1920, -1080, 400, 300], "format": rng.choice(["jpeg", "png"]), "quality": rng.randint(1, 100)}

    def test_fuzz_validate_act_steps_600_cases(self) -> None:
        rng = random.Random(20261132)

        # 1. Explicit cyclic repeat list must raise StepValidationError, never RecursionError
        cyclic: dict[str, Any] = {"op": "repeat", "count": 2, "steps": []}
        cyclic["steps"].append(cyclic)
        with self.assertRaises(mcp.StepValidationError):
            mcp.validate_act_steps([cyclic])

        # 2. Explicit adversarial invalid steps that previously crashed or slipped through
        explicit_bad: list[Any] = [
            None,
            [],
            "not-a-list",
            123,
            [{"op": "click", "x": 10, "y": 20, "area": [None, 0, 10, 10]}],
            [{"op": "click", "x": 10, "y": 20, "area": [True, 0, 10, 10]}],
            [{"op": "click", "x": 10, "y": 20, "area": [float("inf"), 0, 10, 10]}],
            [{"op": "click", "x": 10, "y": 20, "count": float("inf")}],
            [{"op": "click", "x": 10, "y": 20, "modifiers": 123}],
            [{"op": "click", "x": 10, "y": 20, "modifiers": [None]}],
            [{"op": "move", "text": "   "}],
            [{"op": "move", "text": 123}],
            [{"op": "key", "keys": "   "}],
            [{"op": "key", "keys": [None]}],
            [{"op": "key", "keys": [123]}],
            [{"op": "keys", "sequence": ["ctrl+a", "   "]}],
            [{"op": "keys", "sequence": [[None]]}],
            [{"op": "launch", "command": "   "}],
            [{"op": "launch", "command": '"unclosed'}],
            [{"op": "launch", "command": [None]}],
            [{"op": "launch", "command": [""]}],
            [{"op": "window", "window_action": "move_resize", "w": 0, "h": 500}],
            [{"op": "window", "window_action": "move_resize", "w": 500, "h": -10}],
            [{"op": "wait_and_click", "text": 123}],
            [{"op": "open_url", "url": ["https://example.com"]}],
            [{"op": "wait", "text": 123}],
            [{"op": "wait", "ms": float("inf")}],
            [{"op": "screenshot", "scope": "ref", "ref": 1, "pad": -1}],
        ]
        for bad in explicit_bad:
            with self.assertRaises(ValueError, msg=f"Expected ValueError/StepValidationError for {bad!r}"):
                mcp.validate_act_steps(bad)

        # 3. 200 randomly generated valid batches (foreground + background)
        for idx in range(200):
            bg = bool(idx % 2)
            batch = [self._random_valid_step(rng, background=bg) for _ in range(rng.randint(1, 5))]
            plan = mcp.validate_act_steps(batch, background=bg)
            self.assertTrue(plan["ok"])
            self.assertEqual(plan["step_count"], len(batch))
            self.assertGreaterEqual(plan["expanded_steps"], len(batch))
            self.assertLessEqual(plan["expanded_steps"], mcp._MAX_EXPANDED_ACT_STEPS)

        # 4. 450 randomly mutated adversarial batches: must only succeed cleanly or raise StepValidationError/ValueError
        poison_values: list[Any] = [
            None, True, False, 0, -1, -999, 10001, float("nan"), float("inf"), float("-inf"),
            "", "   ", "bad_val", '"unclosed', [], [None], [123], [True, False, True, True],
            [0, 0, 0, 10], [None, 0, 10, 10], [float("inf"), 0, 10, 10], {}, {"nested": [1]},
        ]
        all_keys = [
            "op", "action", "x", "y", "nx", "ny", "from_x", "from_y", "to_x", "to_y",
            "from_nx", "from_ny", "to_nx", "to_ny", "ref", "text", "text_target", "target",
            "value", "button", "count", "double", "modifiers", "duration_ms", "steps",
            "direction", "clicks", "mode", "key_delay_ms", "timeout_ms", "poll_ms",
            "area", "offset_x", "offset_y", "coord_scope", "url", "keys", "key",
            "sequence", "delay_ms", "window_action", "w", "h", "command", "wait_ms",
            "change", "threshold_pct", "ms", "app", "gone", "format", "max_width",
            "quality", "scope", "pad", "continue_on_error",
        ]
        for idx in range(450):
            bg = bool(idx % 2)
            skip_coe = bool((idx // 2) % 2)
            if rng.random() < 0.08:
                batch_any: Any = rng.choice([None, 0, {}, "click", [], [None], [123]])
            else:
                batch_any = [self._random_valid_step(rng, background=bg) for _ in range(rng.randint(1, 3))]
                target_step = batch_any[rng.randrange(len(batch_any))]
                # Apply 1..3 adversarial mutations
                for _ in range(rng.randint(1, 3)):
                    mut = rng.randint(0, 3)
                    if mut == 0 and target_step:
                        del target_step[rng.choice(list(target_step.keys()))]
                    elif mut == 1:
                        target_step[rng.choice(all_keys)] = rng.choice(poison_values)
                    elif mut == 2:
                        target_step["op"] = rng.choice(["bogus", "", None, 42, ["click"], "focus", "repeat"])
                    else:
                        # Deep repeat nesting
                        nested: dict[str, Any] = {"op": "wait", "ms": 0}
                        for _ in range(rng.randint(3, 5)):
                            nested = {"op": "repeat", "count": rng.choice([0, 1, 2, 250]), "steps": [nested]}
                        batch_any[rng.randrange(len(batch_any))] = nested
            try:
                res = mcp.validate_act_steps(batch_any, background=bg, skip_continue_on_error=skip_coe)
            except (mcp.StepValidationError, ValueError):
                continue
            self.assertTrue(res["ok"])
            self.assertLessEqual(res["expanded_steps"], mcp._MAX_EXPANDED_ACT_STEPS)


class TestDiffAndCropFuzzInvariants(unittest.TestCase):
    """Randomized HiDPI, multi-monitor negative-origin, ignore-rect, and crop invariants across all 3 OS backends."""

    def test_fuzz_diff_frames_and_crop_frame_logical_300_cases(self) -> None:
        rng = random.Random(20261133)
        backends = [_stub_linux_capture(), _stub_win_capture(), _stub_mac_capture()]
        scales = [1.0, 1.25, 1.5, 2.0, 2.5]

        for idx in range(300):
            cap = backends[idx % len(backends)]
            sc = rng.choice(scales)
            ox = rng.choice([-3840, -1920, -640, 0, 1920])
            oy = rng.choice([-1080, -300, 0, 720])
            w = rng.choice([1, 2, 5, 11, 12, 17, 64, 180, 240, 360])
            h = rng.choice([1, 2, 5, 11, 12, 19, 64, 180, 200, 300])

            f_before = _make_frame(w, h, (30, 30, 30, 255), ox=ox, oy=oy, scale=sc)
            f_after = _make_frame(w, h, (30, 30, 30, 255), ox=ox, oy=oy, scale=sc)

            # Mutate a random rectangular patch in f_after
            px0 = rng.randint(0, w - 1)
            py0 = rng.randint(0, h - 1)
            px1 = rng.randint(px0 + 1, w)
            py1 = rng.randint(py0 + 1, h)
            f_after.rgba[py0:py1, px0:px1, :3] = (230, 230, 230)

            d_plain = cap.diff_frames(f_before, f_after)
            self.assertGreaterEqual(d_plain["changed_pct"], 0.0)
            self.assertLessEqual(d_plain["changed_pct"], 100.0)

            if d_plain["changed_bbox"] is not None:
                bx, by, bw, bh = d_plain["changed_bbox"]
                self.assertGreaterEqual(bx, ox, msg=f"idx={idx} w={w} h={h} sc={sc}")
                self.assertGreaterEqual(by, oy, msg=f"idx={idx} w={w} h={h} sc={sc}")
                self.assertGreaterEqual(bw, 1)
                self.assertGreaterEqual(bh, 1)
                self.assertLessEqual(bx + bw, ox + f_after.logical_width, msg=f"idx={idx} w={w} h={h} sc={sc} bbox={d_plain['changed_bbox']}")
                self.assertLessEqual(by + bh, oy + f_after.logical_height, msg=f"idx={idx} w={w} h={h} sc={sc} bbox={d_plain['changed_bbox']}")

                # Feeding diff changed_bbox straight back to crop_frame_logical(pad=0) must ALWAYS succeed
                cropped = capture.crop_frame_logical(f_after, (bx, by, bw, bh), pad=0)
                self.assertEqual(cropped.rgba.shape[:2], (cropped.height, cropped.width))
                self.assertTrue(cropped.rgba.flags["C_CONTIGUOUS"])
                self.assertGreaterEqual(cropped.width, 1)
                self.assertGreaterEqual(cropped.height, 1)
                self.assertEqual(cropped.scale, sc)

            # Full-frame ignore rect covering all physical pixels MUST mask 100% of changes
            cov_w = math.ceil(w / sc)
            cov_h = math.ceil(h / sc)
            d_full_mask = cap.diff_frames(
                f_before,
                f_after,
                ignore_rects=[(ox, oy, cov_w, cov_h)],
            )
            self.assertEqual(d_full_mask, {"changed_pct": 0.0, "changed_bbox": None})

            # Completely disjoint ignore rects (all 4 sides + degenerate rects) must NOT alter diff result
            disjoint_rects = [
                (ox - 500, oy, 500, cov_h),
                (ox - 505, oy, 500, cov_h),
                (ox + cov_w, oy, 200, cov_h),
                (ox, oy - 300, cov_w, 300),
                (ox, oy + cov_h, cov_w, 200),
                (ox, oy, 0, 50),
                (ox, oy, 50, -10),
            ]
            d_disjoint = cap.diff_frames(f_before, f_after, ignore_rects=disjoint_rects)
            self.assertEqual(d_disjoint, d_plain, msg=f"Disjoint ignore rect altered diff at idx={idx}")

            # Random crop (sometimes valid/partial, sometimes disjoint/degenerate)
            cx = ox + rng.randint(-50, f_after.logical_width + 50)
            cy = oy + rng.randint(-50, f_after.logical_height + 50)
            cw = rng.randint(-10, f_after.logical_width + 40)
            ch = rng.randint(-10, f_after.logical_height + 40)
            pad = rng.choice([-2, 0, 5, 16])
            try:
                c_fr = capture.crop_frame_logical(f_after, (cx, cy, cw, ch), pad=pad)
            except ValueError:
                # Must only reject when degenerate, negative pad, or physically disjoint
                is_bad = (
                    cw <= 0
                    or ch <= 0
                    or pad < 0
                    or math.ceil((cx - ox + cw + pad) * sc) <= 0
                    or math.ceil((cy - oy + ch + pad) * sc) <= 0
                    or math.floor((cx - ox - pad) * sc) >= w
                    or math.floor((cy - oy - pad) * sc) >= h
                )
                self.assertTrue(is_bad, msg=f"Valid crop rejected unexpectedly: {(cx, cy, cw, ch)} pad={pad} frame=({ox},{oy},{w},{h},{sc})")
            else:
                self.assertGreater(cw, 0)
                self.assertGreater(ch, 0)
                self.assertGreaterEqual(pad, 0)
                self.assertEqual(c_fr.rgba.shape[:2], (c_fr.height, c_fr.width))
                self.assertTrue(c_fr.rgba.flags["C_CONTIGUOUS"])
                self.assertGreaterEqual(c_fr.width, 1)
                self.assertGreaterEqual(c_fr.height, 1)
                self.assertLessEqual(c_fr.width, w)
                self.assertLessEqual(c_fr.height, h)


if __name__ == "__main__":
    unittest.main()
