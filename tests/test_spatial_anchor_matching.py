"""Deterministic headless unit tests for multi-occurrence and spatial-anchor (near) matching.

Covers pure OCR geometry, AX/OCR integration across click/hover/click_and_type/
wait_and_click/wait_any/assert_text/desktop_observe, validation, dry_run, replay, and --schema.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import numpy as np
import sys

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import computer_use_mcp as mcp  # noqa: E402
import fast_ocr  # noqa: E402
import trace_stats  # noqa: E402
from capture import Frame  # noqa: E402


def _word(text: str, x: int, y: int, w: int = 50, h: int = 20, conf: float = 95.0) -> dict[str, Any]:
    return {"text": text, "x": x, "y": y, "w": w, "h": h, "conf": conf}


def _three_row_table_words() -> list[dict[str, Any]]:
    """3-row user table with Alice, Bob, Carol and per-row Edit + Delete buttons plus a header 'User Editor'."""
    return [
        _word("User", 40, 30, 45, 20),
        _word("Editor", 92, 30, 58, 20),  # substring of Edit; exact Edit matches must win
        # Row 1: Alice (y=100)
        _word("Alice", 40, 100, 50, 20),
        _word("Edit", 320, 100, 44, 20),
        _word("Delete", 400, 100, 60, 20),
        # Row 2: Bob (y=160)
        _word("Bob", 40, 160, 40, 20),
        _word("Edit", 320, 160, 44, 20),
        _word("Delete", 400, 160, 60, 20),
        # Row 3: Carol (y=220)
        _word("Carol", 40, 220, 50, 20),
        _word("Edit", 320, 220, 44, 20),
        _word("Delete", 400, 220, 60, 20),
    ]


class _MockWindows:
    backend = "mock-wm"

    def screen_size(self) -> tuple[int, int]:
        return 1920, 1080

    def virtual_bounds(self) -> tuple[int, int, int, int]:
        return 0, 0, 1920, 1080

    def cursor_pos(self) -> tuple[int, int]:
        return 200, 200

    def state(self) -> dict[str, Any]:
        active = {
            "id": "w-1",
            "app": "app",
            "title": "Users",
            "x": 0,
            "y": 0,
            "w": 1200,
            "h": 800,
            "active": True,
            "minimized": False,
            "fullscreen": False,
        }
        return {
            "screen": {"x": 0, "y": 0, "w": 1920, "h": 1080},
            "cursor": {"x": 200, "y": 200},
            "active": active,
            "windows": [active],
        }


class _MockCapture:
    backend = "mock"

    def capture(self, scope: str = "screen", area=None, include_cursor: bool = False, **kw: Any) -> Frame:
        w, h = (area[2], area[3]) if area else (1200, 800)
        ox, oy = (area[0], area[1]) if area else (0, 0)
        return Frame(
            rgba=np.full((h, w, 4), 128, dtype=np.uint8),
            origin_x=ox,
            origin_y=oy,
            width=w,
            height=h,
            scale=1.0,
            backend="mock",
            capture_ms=0.1,
        )

    def diff_frames(self, a: Frame, b: Frame, **kw: Any) -> dict[str, Any]:
        return {"changed_pct": 10.0, "changed_bbox": [0, 0, b.logical_width, b.logical_height]}

    def diff_from_last(self, frame: Frame, **kw: Any) -> dict[str, Any]:
        return {"changed_pct": 0.0, "changed_bbox": None}

    def encode(self, frame: Frame, **kw: Any) -> dict[str, Any]:
        return {
            "data_b64": "/9j/2Q==",
            "mime_type": "image/jpeg",
            "image_w": frame.logical_width,
            "image_h": frame.logical_height,
            "bytes": 4,
            "capture_ms": 0.1,
            "encode_ms": 0.1,
            "total_ms": 0.2,
        }

    def close(self) -> None:
        pass


class _ScriptedOCR:
    available = True
    backend_name = "mock-ocr"
    tessdata_fast = True

    def __init__(self, seq: list[list[dict[str, Any]]]) -> None:
        self._seq = list(seq)
        self.calls = 0

    def scan_frame(self, frame: Frame, *, min_conf: float = 35.0) -> list[dict[str, Any]]:
        idx = min(self.calls, len(self._seq) - 1) if self._seq else 0
        self.calls += 1
        return list(self._seq[idx]) if self._seq else []

    def find_all_text(self, frame: Frame, query: str, *, case_sensitive: bool = False) -> list[dict[str, Any]]:
        return fast_ocr.match_all_ocr_phrases(self.scan_frame(frame), query, case_sensitive=case_sensitive)

    def find_text(
        self,
        frame: Frame,
        query: str,
        *,
        case_sensitive: bool = False,
        occurrence: int | None = None,
        near: str | dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        words = self.scan_frame(frame)
        if occurrence is None and near is None:
            return fast_ocr.match_ocr_phrase(words, query, case_sensitive=case_sensitive)
        hit, _ = fast_ocr.select_ocr_match(words, query, case_sensitive=case_sensitive, occurrence=occurrence, near=near)
        return hit

    def prewarm(self) -> None:
        pass

    def close(self) -> None:
        pass


class _MockA11y:
    def __init__(self, elements: list[dict[str, Any]] | None = None) -> None:
        self.available = bool(elements)
        self._ref_map: dict[int, dict[str, Any]] = {
            i: dict(el) for i, el in enumerate(elements or [], start=1)
        }

    def snapshot(self, **kw: Any) -> dict[str, Any]:
        return {"elements": list(self._ref_map.values()), "is_diff": False, "formatted": "(none)", "elapsed_ms": 0.1}

    def find_by_text(self, query: str) -> dict[str, Any] | None:
        q = query.strip().lower()
        for el in self._ref_map.values():
            if q and q in str(el.get("name") or "").lower():
                return dict(el)
        return None

    def close(self) -> None:
        pass


class _FakeClipboard:
    backend = "mock-clip"

    def get_text(self) -> str:
        return ""

    def set_text(self, s: str) -> None:
        pass


class _RecordingInput:
    backend = "mock-input"
    layout = "us"

    def __init__(self) -> None:
        self.moves: list[tuple[int, int]] = []
        self.clicks: list[tuple[int | None, int | None, str, int]] = []
        self.typed: list[str] = []

    def move(self, x: int, y: int) -> None:
        self.moves.append((x, y))

    def click(self, x=None, y=None, button: str = "left", count: int = 1, modifiers=None) -> tuple[int, int]:
        self.clicks.append((x, y, button, count))
        return (x or 0, y or 0)

    def hotkey(self, keys: Any, count: int = 1) -> None:
        pass

    def type_keys(self, text: str, key_delay_ms: int = 0) -> None:
        self.typed.append(text)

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


class _MockBackground:
    active = True

    def __init__(self) -> None:
        self.clicks: list[tuple[int, int, str, int]] = []
        self._cap = _MockCapture()

    def status(self) -> dict[str, Any]:
        return {"backend": "mock-bg", "active": self.active}

    def capture(self, area=None, **kw: Any) -> Frame:
        return self._cap.capture(area=area)

    def click(self, x: int, y: int, button: str = "left", count: int = 1) -> tuple[int, int]:
        self.clicks.append((x, y, button, count))
        return (x, y)

    def stop(self) -> dict[str, Any]:
        self.active = False
        return self.status()


def _build_engine(
    *,
    ocr_seq: list[list[dict[str, Any]]] | None = None,
    a11y_elements: list[dict[str, Any]] | None = None,
) -> tuple[mcp.DesktopEngine, _ScriptedOCR, _RecordingInput, _MockBackground]:
    ocr = _ScriptedOCR(ocr_seq if ocr_seq is not None else [_three_row_table_words()])
    inp = _RecordingInput()
    bg = _MockBackground()
    eng = mcp.DesktopEngine(
        bus=False,
        windows=_MockWindows(),
        capture=_MockCapture(),
        a11y=_MockA11y(a11y_elements),
        clipboard=_FakeClipboard(),
        input_driver=inp,
        overlay=_FakeOverlay(),
        background=bg,
        ocr=ocr,
    )
    return eng, ocr, inp, bg


def _parse_steps(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    line = next(ln for ln in blocks[0]["text"].splitlines() if ln.startswith("STEPS: "))
    return json.loads(line[len("STEPS: "):])


class TestFastOCROccurrenceAndSpatialPrimitives(unittest.TestCase):
    def test_match_all_reading_order_exact_preference_and_occurrence_indexing(self) -> None:
        # Shuffled input with minor 2px baseline jitter on same row
        words = [
            _word("Edit", 320, 220, 44, 20),
            _word("Editor", 92, 30, 58, 20),
            _word("Edit", 460, 102, 44, 20),  # same row as (320, 100), to the right
            _word("Edit", 320, 100, 44, 20),
            _word("Edit", 320, 160, 44, 20),
        ]
        all_hits = fast_ocr.match_all_ocr_phrases(words, "Edit")
        # Exact matches only (Editor excluded), ordered top-to-bottom, left-to-right
        self.assertEqual(len(all_hits), 4)
        self.assertEqual([h["center"] for h in all_hits], [
            [342, 110],
            [482, 112],
            [342, 170],
            [342, 230],
        ])

        # 2nd match and last (-1) match
        hit2, err2 = fast_ocr.select_ocr_match(words, "Edit", occurrence=2)
        self.assertIsNone(err2)
        assert hit2 is not None
        self.assertEqual(hit2["center"], [482, 112])
        self.assertEqual(hit2["occurrence_count"], 4)
        self.assertEqual(hit2["selected_index"], 2)

        hit_last, err_last = fast_ocr.select_ocr_match(words, "Edit", occurrence=-1)
        self.assertIsNone(err_last)
        assert hit_last is not None
        self.assertEqual(hit_last["center"], [342, 230])
        self.assertEqual(hit_last["selected_index"], 4)

        # Out of range reports exact found count
        hit_oob, err_oob = fast_ocr.select_ocr_match(words, "Edit", occurrence=5)
        self.assertIsNone(hit_oob)
        assert err_oob is not None
        self.assertIn("found 4 match(es)", err_oob["reason"])

        hit_neg_oob, err_neg_oob = fast_ocr.select_ocr_match(words, "Edit", occurrence=-5)
        self.assertIsNone(hit_neg_oob)
        assert err_neg_oob is not None
        self.assertIn("found 4 match(es)", err_neg_oob["reason"])

    def test_directional_near_all_five_directions_max_dist_and_missing_anchor(self) -> None:
        table = _three_row_table_words()

        # 1. Three-row form disambiguation (right of Alice / Bob / Carol)
        for name, expected_y in (("Alice", 110), ("Bob", 170), ("Carol", 230)):
            hit, err = fast_ocr.select_ocr_match(table, "Edit", near={"text": name, "direction": "right"})
            self.assertIsNone(err, msg=f"name={name}")
            assert hit is not None
            self.assertEqual(hit["center"], [342, expected_y])
            self.assertEqual(hit["anchor_text"], name)
            self.assertEqual(hit["near_direction"], "right")
            self.assertEqual(hit["occurrence_count"], 1)
            self.assertEqual(hit["selected_index"], 1)

        # 2. direction="left": find "Bob" to the left of the 2nd "Edit" button
        hit_left, err_left = fast_ocr.select_ocr_match(
            table, "Bob", near={"text": "Edit", "occurrence": 2, "direction": "left"},
        )
        self.assertIsNone(err_left)
        assert hit_left is not None
        self.assertEqual(hit_left["center"], [60, 170])
        self.assertEqual(hit_left["anchor_pos"], [342, 170])

        # 3. direction="below" and "above" on a 2-column form
        form_words = [
            _word("First", 50, 80, 40, 20),
            _word("Name", 95, 80, 45, 20),
            _word("Enter", 50, 120, 220, 24),  # wide input directly below First Name
            _word("Last", 380, 80, 38, 20),
            _word("Name", 424, 80, 45, 20),
            _word("Enter", 380, 120, 220, 24),  # column 2 input
            _word("Valid", 50, 200, 50, 20),
            _word("Submit", 50, 250, 60, 22),
            _word("Valid", 50, 300, 50, 20),  # below Submit
        ]
        hit_below, err_below = fast_ocr.select_ocr_match(
            form_words, "Enter", near={"text": "First Name", "direction": "below"},
        )
        self.assertIsNone(err_below)
        assert hit_below is not None
        self.assertEqual(hit_below["center"], [160, 132])

        hit_above, err_above = fast_ocr.select_ocr_match(
            form_words, "Valid", near={"text": "Submit", "direction": "above"},
        )
        self.assertIsNone(err_above)
        assert hit_above is not None
        self.assertEqual(hit_above["center"], [75, 210])

        # 4. Shorthand near="Bob" (direction="any") picks closest Edit (Bob's)
        hit_any, err_any = fast_ocr.select_ocr_match(table, "Edit", near="Bob")
        self.assertIsNone(err_any)
        assert hit_any is not None
        self.assertEqual(hit_any["center"], [342, 170])

        # 5. max_dist exclusion (Bob at x=60, Edit at x=342 -> dist=282 > max_dist=150)
        hit_far, err_far = fast_ocr.select_ocr_match(
            table, "Edit", near={"text": "Bob", "direction": "right", "max_dist": 150},
        )
        self.assertIsNone(hit_far)
        assert err_far is not None
        self.assertIn("within 150px", err_far["reason"])

        # 6. Missing anchor error
        hit_ghost, err_ghost = fast_ocr.select_ocr_match(table, "Edit", near="GhostAnchor")
        self.assertIsNone(hit_ghost)
        assert err_ghost is not None
        self.assertIn("Anchor text 'GhostAnchor' not found", err_ghost["reason"])

        # 7. near + occurrence=2 picks 2nd closest matching candidate in the cone
        multi_row = [
            _word("Options", 40, 100, 60, 20),
            _word("Select", 160, 100, 50, 20),
            _word("Select", 280, 100, 50, 20),
        ]
        hit_2nd_near, err_2nd_near = fast_ocr.select_ocr_match(
            multi_row, "Select", occurrence=2, near={"text": "Options", "direction": "right"},
        )
        self.assertIsNone(err_2nd_near)
        assert hit_2nd_near is not None
        self.assertEqual(hit_2nd_near["center"], [305, 110])
        self.assertEqual(hit_2nd_near["occurrence_count"], 2)
        self.assertEqual(hit_2nd_near["selected_index"], 2)


class TestDesktopEngineSpatialAndOccurrenceOps(unittest.TestCase):
    def test_click_hover_and_click_and_type_with_occurrence_and_near(self) -> None:
        eng, _, inp, _ = _build_engine(ocr_seq=[_three_row_table_words()])

        # 1. click occurrence=2 and occurrence=-1
        res = _parse_steps(eng.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [
                {"op": "click", "text": "Edit", "occurrence": 2},
                {"op": "click", "text": "Edit", "occurrence": -1},
                {"op": "hover", "text": "Delete", "near": {"text": "Carol", "direction": "right"}},
            ],
        }))
        self.assertEqual([r["ok"] for r in res], [True, True, True])
        self.assertEqual(res[0]["pos"], [342, 170])
        self.assertEqual(res[0]["occurrence_count"], 3)
        self.assertEqual(res[0]["selected_index"], 2)
        self.assertEqual(res[1]["pos"], [342, 230])
        self.assertEqual(res[1]["selected_index"], 3)
        self.assertEqual(res[2]["pos"], [430, 230])
        self.assertEqual(res[2]["anchor_pos"], [65, 230])
        self.assertEqual(inp.clicks[:2], [(342, 170, "left", 1), (342, 230, "left", 1)])
        self.assertEqual(inp.moves[-1], (430, 230))

        # 2. click_and_type disambiguates duplicate inputs by anchor above
        form_words = [
            _word("Name", 60, 80, 50, 20),
            _word("Placeholder", 60, 120, 120, 22),
            _word("Email", 60, 200, 50, 20),
            _word("Placeholder", 60, 240, 120, 22),
        ]
        eng_form, _, inp_form, _ = _build_engine(ocr_seq=[form_words])
        res_ct = _parse_steps(eng_form.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [{
                "op": "click_and_type",
                "target": "Placeholder",
                "near": {"text": "Email", "direction": "below", "max_dist": 120},
                "value": "bob@example.com",
                "mode": "keys",
            }],
        }))
        self.assertTrue(res_ct[0]["ok"])
        self.assertEqual(res_ct[0]["anchor_pos"], [85, 210])
        self.assertEqual(inp_form.clicks[-1][:2], (120, 251))
        self.assertEqual(inp_form.typed, ["bob@example.com"])

        # 3. Out-of-range occurrence and missing anchor raise clear step errors
        res_oob = _parse_steps(eng.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [{"op": "click", "text": "Edit", "occurrence": 9}],
        }))
        self.assertFalse(res_oob[0]["ok"])
        self.assertIn("found 3 match(es)", res_oob[0]["error"])

        res_miss = _parse_steps(eng.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [{"op": "click", "text": "Edit", "near": "Nobody"}],
        }))
        self.assertFalse(res_miss[0]["ok"])
        self.assertIn("Anchor text 'Nobody' not found", res_miss[0]["error"])

    def test_wait_and_click_wait_any_assert_text_and_background(self) -> None:
        # 1. wait_and_click polls until row renders, then clicks Bob's Edit
        eng_w, _, inp_w, _ = _build_engine(ocr_seq=[
            [_word("Loading", 100, 100)],
            _three_row_table_words(),
        ])
        res_w = _parse_steps(eng_w.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [{
                "op": "wait_and_click",
                "text": "Edit",
                "near": {"text": "Bob", "direction": "right"},
                "timeout_ms": 300,
                "poll_ms": 10,
            }],
        }))
        self.assertTrue(res_w[0]["ok"])
        self.assertEqual(res_w[0]["pos"], [342, 170])
        self.assertEqual(res_w[0]["anchor_pos"], [60, 170])
        self.assertEqual(inp_w.clicks[-1][:2], (342, 170))

        # 2. wait_any with near clicks Carol's Edit
        eng_any, _, inp_any, _ = _build_engine(ocr_seq=[_three_row_table_words()])
        res_any = _parse_steps(eng_any.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [{
                "op": "wait_any",
                "texts": ["Approve", "Edit"],
                "near": {"text": "Carol", "direction": "right"},
                "click": True,
                "timeout_ms": 200,
            }],
        }))
        self.assertTrue(res_any[0]["ok"])
        self.assertEqual(res_any[0]["matched_text"], "Edit")
        self.assertEqual(res_any[0]["pos"], [342, 230])
        self.assertEqual(res_any[0]["anchor_pos"], [65, 230])
        self.assertEqual(inp_any.clicks[-1][:2], (342, 230))

        # 3. assert_text present=True and present=False scoped by near anchor
        form_err = [
            _word("Email", 60, 80, 50, 20),
            _word("Password", 60, 200, 80, 20),
            _word("Invalid", 60, 240, 60, 20),  # only below Password, NOT below Email
        ]
        eng_assert, _, _, _ = _build_engine(ocr_seq=[form_err])
        res_assert = _parse_steps(eng_assert.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [
                {"op": "assert_text", "text": "Invalid", "present": True, "near": {"text": "Password", "direction": "below", "max_dist": 100}},
                {"op": "assert_text", "text": "Invalid", "present": False, "near": {"text": "Email", "direction": "below", "max_dist": 100}},
            ],
        }))
        self.assertEqual([r["ok"] for r in res_assert], [True, True])
        self.assertEqual(res_assert[0]["anchor_pos"], [100, 210])

        # 4. AX multi-occurrence & near resolution (0ms native AX path)
        ax_elems = [
            {"name": "Alice", "bbox": [40, 100, 50, 20], "center": [65, 110]},
            {"name": "Edit", "bbox": [300, 100, 44, 20], "center": [322, 110]},
            {"name": "Bob", "bbox": [40, 160, 40, 20], "center": [60, 170]},
            {"name": "Edit", "bbox": [300, 160, 44, 20], "center": [322, 170]},
        ]
        eng_ax, ocr_ax, inp_ax, _ = _build_engine(ocr_seq=[[]], a11y_elements=ax_elems)
        res_ax = _parse_steps(eng_ax.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [{"op": "click", "text": "Edit", "near": {"text": "Bob", "direction": "right"}}],
        }))
        self.assertTrue(res_ax[0]["ok"])
        self.assertEqual(res_ax[0]["pos"], [322, 170])
        self.assertEqual(inp_ax.clicks[-1][:2], (322, 170))
        self.assertEqual(ocr_ax.calls, 0)  # resolved purely via AX

        # 5. Background wait_any and wait(text) with near + click
        eng_bg, _, _, bg = _build_engine(ocr_seq=[_three_row_table_words()])
        res_bg = _parse_steps(eng_bg.tool_act({
            "background": True,
            "observe": "none",
            "settle": "none",
            "steps": [
                {"op": "wait_any", "texts": ["Save", "Edit"], "near": {"text": "Bob", "direction": "right"}, "click": True, "timeout_ms": 200},
                {"op": "wait", "text": "Edit", "near": {"text": "Carol", "direction": "right"}, "timeout_ms": 200},
            ],
        }))
        self.assertTrue(res_bg[0]["ok"])
        self.assertEqual(bg.clicks[-1][:2], (342, 170))
        self.assertEqual(res_bg[0]["anchor_pos"], [60, 170])
        self.assertTrue(res_bg[1]["ok"])
        self.assertTrue(res_bg[1]["found"])
        self.assertEqual(res_bg[1]["pos"], [342, 230])
        self.assertEqual(res_bg[1]["anchor_pos"], [65, 230])

        # 6. Foreground wait(text) with occurrence and near
        eng_wt, _, _, _ = _build_engine(ocr_seq=[_three_row_table_words()])
        res_wt = _parse_steps(eng_wt.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [{"op": "wait", "text": "Edit", "near": {"text": "Bob", "direction": "right"}, "timeout_ms": 200}],
        }))
        self.assertTrue(res_wt[0]["ok"])
        self.assertTrue(res_wt[0]["found"])
        self.assertEqual(res_wt[0]["pos"], [342, 170])
        self.assertEqual(res_wt[0]["anchor_pos"], [60, 170])

    def test_desktop_observe_spatial_match_output(self) -> None:
        eng, _, _, _ = _build_engine(ocr_seq=[_three_row_table_words()])
        blocks = eng.tool_observe({
            "mode": "ocr",
            "find": "Edit",
            "near": {"text": "Bob", "direction": "right"},
        })
        txt = blocks[0]["text"]
        match_line = next(ln for ln in txt.splitlines() if ln.startswith("MATCH: "))
        payload = json.loads(match_line[len("MATCH: "):])
        self.assertTrue(payload["found"])
        self.assertEqual(payload["center"], [342, 170])
        self.assertEqual(payload["anchor_pos"], [60, 170])
        self.assertEqual(payload["selected_index"], 1)

        # Invalid occurrence/near on desktop_observe raises ValueError
        with self.assertRaises(ValueError):
            eng.tool_observe({"mode": "ocr", "find": "Edit", "occurrence": 0})
        with self.assertRaises(ValueError):
            eng.tool_observe({"mode": "ocr", "find": "Edit", "near": {"text": "Bob", "direction": "diagonal"}})


class TestValidationDryRunReplayAndSchemaContract(unittest.TestCase):
    def test_validation_rejects_bad_occurrence_and_near_across_ops(self) -> None:
        bad_steps = [
            {"op": "click", "text": "Edit", "occurrence": 0},
            {"op": "click", "text": "Edit", "occurrence": True},
            {"op": "click", "text": "Edit", "occurrence": "2"},
            {"op": "click", "text": "Edit", "near": ""},
            {"op": "click", "text": "Edit", "near": 123},
            {"op": "click", "text": "Edit", "near": {}},
            {"op": "click", "text": "Edit", "near": {"text": "   "}},
            {"op": "click", "text": "Edit", "near": {"text": "Bob", "direction": "diagonal"}},
            {"op": "click", "text": "Edit", "near": {"text": "Bob", "max_dist": 0}},
            {"op": "click", "text": "Edit", "near": {"text": "Bob", "max_dist": -50}},
            {"op": "click", "text": "Edit", "near": {"text": "Bob", "max_dist": True}},
            {"op": "click", "text": "Edit", "near": {"text": "Bob", "occurrence": 0}},
            {"op": "wait_and_click", "text": "Edit", "occurrence": 0},
            {"op": "wait_any", "texts": ["Edit"], "near": {"text": "Bob", "direction": "north"}},
            {"op": "assert_text", "text": "Edit", "near": {"text": "Bob", "max_dist": -1}},
            {"op": "wait", "text": "Edit", "occurrence": 0},
            {"op": "wait", "text": "Edit", "near": {"text": "Bob", "direction": "diagonal"}},
            {"op": "type", "text_target": "Email", "occurrence": 0, "text": "a@b.com"},
        ]
        for step in bad_steps:
            with self.assertRaises(mcp.StepValidationError, msg=f"step={step!r}"):
                mcp.validate_act_steps([step])

    def test_dry_run_trace_replay_and_schema_contract(self) -> None:
        steps = [
            {"op": "click", "text": "Edit", "occurrence": 2},
            {"op": "hover", "text": "Delete", "near": {"text": "Bob", "direction": "right", "max_dist": 450}},
            {"op": "wait_any", "texts": ["Save", "Edit"], "near": "Carol", "click": True},
            {"op": "assert_text", "text": "Edit", "near": {"text": "Alice", "direction": "right"}},
        ]
        plan = mcp.validate_act_steps(steps)
        self.assertTrue(plan["ok"])
        self.assertEqual(plan["plan"][0]["occurrence"], 2)
        self.assertEqual(plan["plan"][1]["near"]["direction"], "right")
        self.assertEqual(plan["plan"][1]["near"]["max_dist"], 450.0)
        self.assertEqual(plan["plan"][2]["near"]["direction"], "any")

        # Schema contract exposes occurrence and near cleanly
        schema = mcp.export_mcp_schema()
        obs_props = next(t for t in schema["tools"] if t["name"] == "desktop_observe")["inputSchema"]["properties"]
        self.assertIn("occurrence", obs_props)
        self.assertIn("near", obs_props)
        act_steps_desc = next(t for t in schema["tools"] if t["name"] == "desktop_act")["inputSchema"]["properties"]["steps"]["description"]
        self.assertIn("occurrence", act_steps_desc)
        self.assertIn("near", act_steps_desc)

        # Trace roundtrip validates under --replay-dry-run and --trace-stats
        with tempfile.TemporaryDirectory() as td:
            tf = os.path.join(td, "spatial.jsonl")
            with mock.patch.dict(os.environ, {"COMPUTER_USE_TRACE_FILE": tf}):
                eng, _, _, _ = _build_engine(ocr_seq=[_three_row_table_words()])
                eng.tool_act({"observe": "none", "settle": "none", "fast": True, "steps": steps})
            self.assertTrue(mcp.validate_trace_file(tf)["ok"])
            st = trace_stats.analyze_trace_file(tf)
            self.assertTrue(st["ok"])
            self.assertEqual(st["total_events"], 4)


if __name__ == "__main__":
    unittest.main()
