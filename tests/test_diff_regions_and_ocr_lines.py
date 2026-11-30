"""Deterministic unit tests for multi-region visual diff clustering and spatial OCR line grouping."""

from __future__ import annotations

import json
import sys
import threading
import unittest
from pathlib import Path
from typing import Any

import numpy as np

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import capture
import computer_use_mcp as mcp
import fast_ocr
import macos_backend
import win32_backend


def _make_frame(
    w: int,
    h: int,
    fill: tuple[int, int, int, int] = (20, 20, 20, 255),
    *,
    ox: int = 0,
    oy: int = 0,
    scale: float = 1.0,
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
        backend="synthetic",
        capture_ms=0.5,
    )


def _all_capture_backends() -> list[tuple[str, Any]]:
    lin = capture.ScreenCapture.__new__(capture.ScreenCapture)
    lin._last_thumb = None
    lin._last_frame_rect = None
    win = win32_backend.WinScreenCapture.__new__(win32_backend.WinScreenCapture)
    win._last_thumb = None
    win._last_frame_rect = None
    mac = macos_backend.MacScreenCapture.__new__(macos_backend.MacScreenCapture)
    mac._last_thumb = None
    mac._last_frame_rect = None
    return [("linux", lin), ("win32", win), ("macos", mac)]


class _MockCaptureSeq:
    backend = "mock"

    def __init__(self, frames: list[capture.Frame]) -> None:
        self._frames = list(frames)
        self._idx = 0
        self._diff = capture.ScreenCapture.__new__(capture.ScreenCapture)
        self._diff._last_thumb = None
        self._diff._last_frame_rect = None

    def capture(self, **kwargs: Any) -> capture.Frame:
        fr = self._frames[min(self._idx, len(self._frames) - 1)]
        self._idx += 1
        return fr

    def diff_frames(self, before: capture.Frame, after: capture.Frame, **kwargs: Any) -> dict[str, Any]:
        return self._diff.diff_frames(before, after, **kwargs)

    def diff_from_last(self, frame: capture.Frame, **kwargs: Any) -> dict[str, Any] | None:
        return self._diff.diff_from_last(frame, **kwargs)

    def encode(self, frame: capture.Frame, **kwargs: Any) -> dict[str, Any]:
        return {
            "data_b64": "",
            "mime_type": "image/jpeg",
            "bytes": 1024,
            "image_w": frame.width,
            "image_h": frame.height,
            "capture_ms": frame.capture_ms,
            "encode_ms": 0.2,
            "total_ms": frame.capture_ms + 0.2,
        }


class _MockWM:
    backend = "mock"

    def virtual_bounds(self) -> tuple[int, int, int, int]:
        return (0, 0, 400, 300)

    def screen_size(self) -> tuple[int, int]:
        return (400, 300)

    def state(self) -> dict[str, Any]:
        win = {"id": "w1", "app": "kate", "title": "Editor", "x": 0, "y": 0, "w": 400, "h": 300, "active": True}
        return {"screen": {"x": 0, "y": 0, "w": 400, "h": 300}, "cursor": {"x": 50, "y": 50}, "windows": [win], "active": win}


class _MockA11y:
    available = False
    _ref_map: dict[int, Any] = {}

    def snapshot(self, **kwargs: Any) -> dict[str, Any]:
        return {"available": False, "elements": [], "text_lines": [], "formatted": "(unavailable)", "is_diff": False, "elapsed_ms": 0.0}


class _MockOCR:
    available = True

    def __init__(self, words: list[dict[str, Any]]) -> None:
        self._words = list(words)

    def scan_frame(self, frame: capture.Frame, **kwargs: Any) -> list[dict[str, Any]]:
        return list(self._words)

    def find_text(self, frame: capture.Frame, query: str) -> dict[str, Any] | None:
        return fast_ocr.match_ocr_phrase(self._words, query)


class _DummyStub:
    backend = "mock"
    active = False

    def active_dirty_rect(self) -> None:
        return None

    def status(self) -> dict[str, Any]:
        return {"active": False}

    def hotkey(self, keys: Any, count: int = 1) -> None:
        return None

    def close(self) -> None:
        return None


class TestVisualDiffRegions(unittest.TestCase):
    def test_zero_one_and_multiple_regions_sorted_by_area_and_capped(self) -> None:
        base = _make_frame(320, 240)
        # 0 regions: identical frames, empty frames, and fully ignored diff
        self.assertEqual(capture.diff_frame_regions(base, _make_frame(320, 240)), [])
        self.assertEqual(capture.diff_frame_regions(_make_frame(0, 0), _make_frame(0, 0)), [])
        self.assertEqual(capture.diff_frame_regions(base, base, max_regions=0), [])

        # 1 region across all 3 OS backends
        one = _make_frame(320, 240)
        one.rgba[40:80, 50:130, :3] = (240, 240, 240)
        for os_name, cap in _all_capture_backends():
            d = cap.diff_frames(base, one)
            self.assertIn("changed_regions", d, msg=os_name)
            regs = d["changed_regions"]
            self.assertEqual(len(regs), 1, msg=os_name)
            r0 = regs[0]
            self.assertEqual((r0["x"], r0["y"], r0["w"], r0["h"]), (50, 40, 80, 40), msg=os_name)
            self.assertAlmostEqual(r0["changed_pct"], d["changed_pct"], delta=0.05, msg=os_name)

        # 3 well-separated regions of distinct sizes: sorted strictly by area descending
        multi = _make_frame(320, 240)
        multi.rgba[10:30, 10:30, :3] = (230, 50, 50)      # small: 20x20 = 400
        multi.rgba[150:190, 20:70, :3] = (50, 230, 50)    # medium: 50x40 = 2000
        multi.rgba[40:120, 180:300, :3] = (50, 50, 230)   # large: 120x80 = 9600
        regs_all = capture.diff_frame_regions(base, multi, merge_gap=8, max_regions=8)
        self.assertEqual(len(regs_all), 3)
        self.assertEqual([(r["x"], r["y"], r["w"], r["h"]) for r in regs_all], [
            (180, 40, 120, 80),
            (20, 150, 50, 40),
            (10, 10, 20, 20),
        ])
        areas = [r["w"] * r["h"] for r in regs_all]
        self.assertEqual(areas, sorted(areas, reverse=True))

        # max_regions cap keeps only top 2 largest regions
        regs_top2 = capture.diff_frame_regions(base, multi, merge_gap=8, max_regions=2)
        self.assertEqual(len(regs_top2), 2)
        self.assertEqual([(r["w"], r["h"]) for r in regs_top2], [(120, 80), (50, 40)])

    def test_merge_gap_coalescing_transitive_chains_and_noise_threshold(self) -> None:
        base = _make_frame(300, 200)
        # Three 20x20 boxes in a horizontal chain separated by 10px each: [20..40], [50..70], [80..100]
        chain = _make_frame(300, 200)
        chain.rgba[60:80, 20:40, :3] = (250, 250, 250)
        chain.rgba[60:80, 50:70, :3] = (250, 250, 250)
        chain.rgba[60:80, 80:100, :3] = (250, 250, 250)

        # merge_gap=4 keeps all 3 distinct
        sep = capture.diff_frame_regions(base, chain, merge_gap=4)
        self.assertEqual(len(sep), 3)

        # merge_gap=12 transitively merges all 3 into one 80x20 region with exact summed changed_pct
        merged = capture.diff_frame_regions(base, chain, merge_gap=12)
        self.assertEqual(len(merged), 1)
        self.assertEqual((merged[0]["x"], merged[0]["y"], merged[0]["w"], merged[0]["h"]), (20, 60, 80, 20))
        # Exact 3 * 400 = 1200 changed pixels out of 60,000 = 2.0%
        self.assertAlmostEqual(merged[0]["changed_pct"], 2.0, delta=0.02)

        # Noise threshold (min_tile_pixels): filters isolated 1px speckles while preserving real widget change
        noisy = _make_frame(300, 200)
        noisy.rgba[5, 5, :3] = (255, 255, 255)      # 1px speckle
        noisy.rgba[190, 290, :3] = (255, 255, 255)  # 1px speckle
        noisy.rgba[80:110, 120:170, :3] = (255, 255, 255)  # real 50x30 button

        raw_regs = capture.diff_frame_regions(base, noisy, min_tile_pixels=1, merge_gap=8)
        self.assertEqual(len(raw_regs), 3)
        clean_regs = capture.diff_frame_regions(base, noisy, min_tile_pixels=4, merge_gap=8)
        self.assertEqual(len(clean_regs), 1)
        self.assertEqual((clean_regs[0]["x"], clean_regs[0]["y"], clean_regs[0]["w"], clean_regs[0]["h"]), (120, 80, 50, 30))

        # Pure speckle noise under min_tile_pixels=4 produces []
        speckle_only = _make_frame(300, 200)
        speckle_only.rgba[12, 12, :3] = (255, 255, 255)
        self.assertEqual(capture.diff_frame_regions(base, speckle_only, min_tile_pixels=4), [])

    def test_edge_clipped_negative_origin_hidpi_and_mismatch_regions(self) -> None:
        # Left+above monitor at (-1920, -1080) with 1.5x fractional HiDPI scale (physical 300x210 -> logical 200x140)
        b_hi = _make_frame(300, 210, ox=-1920, oy=-1080, scale=1.5)
        a_hi = _make_frame(300, 210, ox=-1920, oy=-1080, scale=1.5)
        # Touch top-left corner AND bottom-right corner
        a_hi.rgba[0:15, 0:30, :3] = (220, 220, 220)
        a_hi.rgba[195:210, 270:300, :3] = (220, 220, 220)

        regs = capture.diff_frame_regions(b_hi, a_hi, merge_gap=8)
        self.assertEqual(len(regs), 2)
        for r in regs:
            self.assertGreaterEqual(r["x"], -1920)
            self.assertGreaterEqual(r["y"], -1080)
            self.assertLessEqual(r["x"] + r["w"], -1920 + a_hi.logical_width)
            self.assertLessEqual(r["y"] + r["h"], -1080 + a_hi.logical_height)
            cropped = capture.crop_frame_logical(a_hi, (r["x"], r["y"], r["w"], r["h"]), pad=0)
            self.assertGreaterEqual(cropped.width, 1)
            self.assertGreaterEqual(cropped.height, 1)

        # Geometry mismatch returns single 100% region covering destination logical rect
        shifted = _make_frame(300, 210, ox=-1800, oy=-1080, scale=1.5)
        self.assertEqual(
            capture.diff_frame_regions(b_hi, shifted),
            [{"x": -1800, "y": -1080, "w": 200, "h": 140, "changed_pct": 100.0}],
        )

    def test_mcp_observe_screenshot_and_act_surface_changed_regions(self) -> None:
        f1 = _make_frame(320, 240)
        f2 = _make_frame(320, 240)
        f2.rgba[20:60, 20:80, :3] = (240, 240, 240)
        f2.rgba[150:210, 200:290, :3] = (240, 240, 240)

        cap = _MockCaptureSeq([f1, f2, f1, f2])
        eng = mcp.DesktopEngine(
            windows=_MockWM(),
            capture=cap,
            a11y=_MockA11y(),
            clipboard=_DummyStub(),
            input_driver=_DummyStub(),
            overlay=_DummyStub(),
            background=_DummyStub(),
            ocr=_MockOCR([]),
        )
        # First observe establishes baseline (no DIFF_REGIONS yet)
        obs1 = eng.tool_observe({"mode": "vision"})
        self.assertNotIn("DIFF_REGIONS", obs1[0]["text"])
        # Second observe detects 2 changed regions cleanly
        obs2 = eng.tool_observe({"mode": "vision"})
        self.assertIn("DIFF_REGIONS (2):", obs2[0]["text"])
        self.assertIn("[200,150,90x60", obs2[0]["text"])
        self.assertIn("[20,20,60x40", obs2[0]["text"])

        # desktop_act(verify_change=True) surfaces regions in PIXEL_DIFF
        act_res = eng.tool_act({
            "observe": "none",
            "settle": "none",
            "verify_change": True,
            "steps": [{"op": "key", "keys": "enter"}],
        })
        self.assertIn("PIXEL_DIFF: changed=", act_res[0]["text"])
        self.assertIn("regions=[200,150,90x60", act_res[0]["text"])


class TestSpatialOcrLineGrouping(unittest.TestCase):
    def test_jittered_baselines_reading_order_and_sequence_input(self) -> None:
        # Unsorted boxes in both [x, y, w, h, text] sequence form and dict form, with baseline jitter
        raw_words: list[Any] = [
            [120, 102, 50, 18, "World"],                  # row 1, col 0, 2nd word (+2px jitter)
            {"x": 40, "y": 148, "w": 60, "h": 18, "text": "Second", "conf": 94.0},
            [40, 99, 70, 18, "Hello"],                    # row 1, col 0, 1st word (-1px jitter)
            {"x": 110, "y": 152, "w": 45, "h": 18, "text": "Line", "conf": 92.0},
            [40, 42, 80, 22, "Title", 98.0],              # row 0 (top)
        ]
        lines = fast_ocr.group_ocr_lines(raw_words)
        self.assertEqual([ln["text"] for ln in lines], ["Title", "Hello World", "Second Line"])
        self.assertEqual([ln["line_index"] for ln in lines], [0, 1, 2])

        # Verify union bbox and center for "Hello World": x=[40..170], y=[99..120]
        hw = lines[1]
        self.assertEqual(hw["bbox"], [40, 99, 130, 21])
        self.assertEqual(hw["center"], [105, 109])
        self.assertEqual(hw["column"], 0)
        self.assertEqual(hw["row_columns"], 1)

    def test_multicolumn_table_split_and_compact_formatting(self) -> None:
        # 2-row x 3-column table with 120px horizontal gaps between columns
        table_words = [
            {"text": "Service", "x": 20, "y": 40, "w": 60, "h": 16, "conf": 95.0},
            {"text": "Status", "x": 220, "y": 41, "w": 55, "h": 16, "conf": 95.0},
            {"text": "Latency", "x": 420, "y": 39, "w": 65, "h": 16, "conf": 95.0},
            {"text": "Auth", "x": 20, "y": 72, "w": 40, "h": 16, "conf": 92.0},
            {"text": "API", "x": 66, "y": 73, "w": 30, "h": 16, "conf": 93.0},
            {"text": "Healthy", "x": 220, "y": 72, "w": 65, "h": 16, "conf": 96.0},
            {"text": "4.2", "x": 420, "y": 71, "w": 25, "h": 16, "conf": 90.0},
            {"text": "ms", "x": 450, "y": 72, "w": 24, "h": 16, "conf": 91.0},
        ]
        lines = fast_ocr.group_ocr_lines(table_words)
        self.assertEqual(len(lines), 6)
        self.assertEqual(
            [(ln["line_index"], ln["column"], ln["row_columns"], ln["text"]) for ln in lines],
            [
                (0, 0, 3, "Service"),
                (0, 1, 3, "Status"),
                (0, 2, 3, "Latency"),
                (1, 0, 3, "Auth API"),
                (1, 1, 3, "Healthy"),
                (1, 2, 3, "4.2 ms"),
            ],
        )

        # format_ocr_compact preserves " | " column separator per visual row
        compact = fast_ocr.format_ocr_compact(table_words)
        rows = compact.splitlines()
        self.assertEqual(len(rows), 2)
        self.assertIn('"Service"', rows[0])
        self.assertIn(' | ', rows[0])
        self.assertIn('"Auth API"', rows[1])
        self.assertIn('"4.2 ms"', rows[1])

        # format_ocr_lines renders [x,y,w,h] "Line text"
        formatted = fast_ocr.format_ocr_lines(lines)
        self.assertIn('[20,72,76,17] "Auth API"', formatted)

    def test_empty_unicode_negative_origin_and_zero_height_resilience(self) -> None:
        self.assertEqual(fast_ocr.group_ocr_lines([]), [])
        self.assertEqual(fast_ocr.group_ocr_lines(None), [])  # type: ignore[arg-type]
        self.assertEqual(fast_ocr.format_ocr_lines([]), "(no text detected)")
        self.assertIsNone(fast_ocr.find_ocr_line([], "Settings"))

        mixed: list[Any] = [
            None,
            [10, 10, 0, 18, "ZeroWidth"],
            [10, 10, 50, 0, "ZeroHeight"],
            {"x": -1800, "y": -900, "w": 60, "h": 20, "text": "Über", "conf": 95.0},
            {"x": -1732, "y": -898, "w": 65, "h": 20, "text": "Café", "conf": 93.0},
            [-1800, -860, 80, 22, "日本語"],
            {"x": 10, "y": 10, "w": 40, "h": -5, "text": "NegHeight"},
            {"x": float("nan"), "y": 10, "w": 40, "h": 16, "text": "NaNBox"},
        ]
        lines = fast_ocr.group_ocr_lines(mixed)
        self.assertEqual([ln["text"] for ln in lines], ["Über Café", "日本語"])
        self.assertEqual(lines[0]["bbox"], [-1800, -900, 133, 22])
        self.assertEqual(lines[1]["bbox"], [-1800, -860, 80, 22])

    def test_find_ocr_line_exact_prefix_substring_fuzzy_and_fast_ocr_wrapper(self) -> None:
        words = [
            {"text": "Open", "x": 20, "y": 20, "w": 40, "h": 18, "conf": 94.0},
            {"text": "Account", "x": 68, "y": 20, "w": 65, "h": 18, "conf": 95.0},
            {"text": "Settings", "x": 140, "y": 20, "w": 70, "h": 18, "conf": 96.0},
            {"text": "Settings", "x": 20, "y": 60, "w": 70, "h": 18, "conf": 95.0},
            {"text": "Submit", "x": 20, "y": 100, "w": 60, "h": 18, "conf": 93.0},
            {"text": "Form", "x": 88, "y": 100, "w": 45, "h": 18, "conf": 92.0},
        ]
        lines = fast_ocr.group_ocr_lines(words)

        # Exact beats substring ("Settings" line beats "Open Account Settings")
        hit_exact = fast_ocr.find_ocr_line(lines, "settings")
        self.assertIsNotNone(hit_exact)
        assert hit_exact is not None
        self.assertEqual(hit_exact["match_type"], "exact")
        self.assertEqual(hit_exact["text"], "Settings")

        # Prefix match
        hit_pref = fast_ocr.find_ocr_line(lines, "open account")
        self.assertIsNotNone(hit_pref)
        assert hit_pref is not None
        self.assertEqual(hit_pref["match_type"], "prefix")
        self.assertEqual(hit_pref["text"], "Open Account Settings")

        # Substring match directly from raw words
        hit_sub = fast_ocr.find_ocr_line(words, "Account Settings")
        self.assertIsNotNone(hit_sub)
        assert hit_sub is not None
        self.assertEqual(hit_sub["match_type"], "substring")
        self.assertEqual(hit_sub["text"], "Open Account Settings")

        # Fuzzy match tolerates common OCR character swaps ("Subrnit Form" -> "Submit Form")
        hit_fuzzy = fast_ocr.find_ocr_line(lines, "Subrnit Form")
        self.assertIsNotNone(hit_fuzzy)
        assert hit_fuzzy is not None
        self.assertEqual(hit_fuzzy["match_type"], "fuzzy")
        self.assertEqual(hit_fuzzy["text"], "Submit Form")

        # Unrelated query returns None
        self.assertIsNone(fast_ocr.find_ocr_line(lines, "Completely Unrelated XYZ"))

        # FastOCR.scan_lines() / find_line() delegate cleanly
        ocr = fast_ocr.FastOCR.__new__(fast_ocr.FastOCR)
        ocr._scan_lock = threading.Lock()
        ocr.scan_frame = lambda frame, min_conf=35.0: list(words)  # type: ignore[method-assign]
        fr = _make_frame(300, 200)
        self.assertEqual(len(ocr.scan_lines(fr)), 3)
        fl = ocr.find_line(fr, "Subrnit Form")
        self.assertIsNotNone(fl)
        assert fl is not None
        self.assertEqual(fl["text"], "Submit Form")

    def test_desktop_observe_opt_in_ocr_lines_preserves_default_ocr_text(self) -> None:
        obs_schema = next(t for t in mcp.TOOLS if t["name"] == "desktop_observe")
        self.assertIn("ocr_lines", obs_schema["inputSchema"]["properties"])

        words = [
            {"text": "File", "x": 10, "y": 10, "w": 35, "h": 16, "conf": 96.0},
            {"text": "Edit", "x": 52, "y": 10, "w": 35, "h": 16, "conf": 95.0},
            {"text": "Help", "x": 220, "y": 10, "w": 40, "h": 16, "conf": 95.0},
        ]
        eng = mcp.DesktopEngine(
            windows=_MockWM(),
            capture=_MockCaptureSeq([_make_frame(320, 240)]),
            a11y=_MockA11y(),
            clipboard=_DummyStub(),
            input_driver=_DummyStub(),
            overlay=_DummyStub(),
            background=_DummyStub(),
            ocr=_MockOCR(words),
        )
        # Default mode="ocr" emits OCR_TEXT without OCR_LINES (100% backwards-compatible)
        r_default = eng.tool_observe({"mode": "ocr", "screenshot": False})[0]["text"]
        self.assertIn("OCR_TEXT (3 words", r_default)
        self.assertNotIn("OCR_LINES", r_default)

        # Opt-in ocr_lines=True emits structured JSON OCR_LINES alongside OCR_TEXT
        r_lines = eng.tool_observe({"ocr_lines": True, "screenshot": False})[0]["text"]
        self.assertIn("OCR_TEXT (3 words", r_lines)
        self.assertIn("OCR_LINES (2): ", r_lines)
        json_part = r_lines.split("OCR_LINES (2): ", 1)[1].splitlines()[0]
        parsed = json.loads(json_part)
        self.assertEqual([item["text"] for item in parsed], ["File Edit", "Help"])
        self.assertEqual([item["column"] for item in parsed], [0, 1])
        self.assertEqual(parsed[0]["row_columns"], 2)


if __name__ == "__main__":
    unittest.main()
