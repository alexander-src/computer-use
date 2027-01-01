"""Headless cross-platform unit and CLI tests for the scroll_until step op."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from typing import Any

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
SCRIPTS_DIR = os.path.join(os.path.dirname(TESTS_DIR), "scripts")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import computer_use_mcp as mcp  # noqa: E402
import trace_stats  # noqa: E402


class _MockInput:
    def __init__(self) -> None:
        self.scrolls: list[dict[str, Any]] = []
        self.clicks: list[dict[str, Any]] = []

    def scroll(self, *, direction: str, clicks: int, x: int | None = None, y: int | None = None) -> None:
        self.scrolls.append({"direction": direction, "clicks": clicks, "x": x, "y": y})

    def click(self, x: int, y: int, *, button: str = "left", count: int = 1) -> tuple[int, int]:
        self.clicks.append({"x": x, "y": y, "button": button, "count": count})
        return (x, y)


class _MockBackground:
    def __init__(self) -> None:
        self.scrolls: list[dict[str, Any]] = []
        self.clicks: list[dict[str, Any]] = []

    def scroll(self, *, direction: str, clicks: int, x: int | None = None, y: int | None = None) -> None:
        self.scrolls.append({"direction": direction, "clicks": clicks, "x": x, "y": y})

    def click(self, x: int, y: int, *, button: str = "left", count: int = 1) -> tuple[int, int]:
        self.clicks.append({"x": x, "y": y, "button": button, "count": count})
        return (x, y)


class _DummyWindows:
    def state(self) -> dict[str, Any]:
        return {"active": None, "windows": []}


class TestScrollUntil(unittest.TestCase):
    def _make_engine(self) -> mcp.DesktopEngine:
        eng = mcp.DesktopEngine.__new__(mcp.DesktopEngine)
        eng.input = _MockInput()
        eng.background = _MockBackground()
        eng.windows = _DummyWindows()
        eng._policy = mcp.AppPolicy()
        eng.overlay = None
        eng._is_macos = False
        eng._last_match_meta = None
        eng._last_match_miss = None
        eng._last_wait_frame = None
        eng._pre_step_frame = None
        eng._clip_restore_timer = None
        eng._independent_cursor_default = False
        eng._smooth_default = False
        eng._cancel_clip_restore = lambda: None
        eng._virtual_bounds = lambda: (0, 0, 1920, 1080)
        eng._clamp_screen = lambda x, y: (max(0, min(1919, int(x))), max(0, min(1079, int(y))))
        eng._glide_ai_cursor = lambda *a, **kw: None
        eng._safe_user_cursor = lambda: None
        eng._restore_user_cursor = lambda *a, **kw: None
        return eng

    def test_normalize_spec_validates_defaults_and_rejects_bad_inputs(self) -> None:
        spec = mcp.normalize_scroll_until_spec({"op": "scroll_until", "text": "Privacy"})
        self.assertEqual(spec["text"], "Privacy")
        self.assertFalse(spec["absent"])
        self.assertEqual(spec["direction"], "down")
        self.assertEqual(spec["clicks"], 5)
        self.assertEqual(spec["max_scrolls"], 15)
        self.assertEqual(spec["delay_ms"], 120.0)
        self.assertFalse(spec["click"])

        spec_abs = mcp.normalize_scroll_until_spec({
            "op": "scroll_until",
            "text": r"Loading\.\.\.",
            "absent": True,
            "regex": True,
            "direction": "UP",
            "amount": 3,
            "max_scrolls": 4,
            "delay_ms": 0,
        })
        self.assertTrue(spec_abs["absent"])
        self.assertEqual(spec_abs["match"], "regex")
        self.assertEqual(spec_abs["direction"], "up")
        self.assertEqual(spec_abs["clicks"], 3)
        self.assertEqual(spec_abs["max_scrolls"], 4)

        for bad in (
            {"op": "scroll_until"},
            {"op": "scroll_until", "text": "   "},
            {"op": "scroll_until", "text": "Save", "direction": "diagonal"},
            {"op": "scroll_until", "text": "Save", "clicks": 0},
            {"op": "scroll_until", "text": "Save", "max_scrolls": 0},
            {"op": "scroll_until", "text": "Save", "max_scrolls": 201},
            {"op": "scroll_until", "text": "Save", "delay_ms": -1},
            {"op": "scroll_until", "text": "Save", "delay_ms": float("nan")},
            {"op": "scroll_until", "text": "Save", "absent": True, "click": True},
            {"op": "scroll_until", "text": "Save", "regex": True},
            {"op": "scroll_until", "text": "[", "absent": True, "regex": True},
            {"op": "scroll_until", "text": "Save", "button": "extra"},
        ):
            with self.assertRaises(ValueError):
                mcp.normalize_scroll_until_spec(bad)

    def test_validate_act_steps_foreground_and_background_plus_schema(self) -> None:
        steps = [
            {"op": "scroll_until", "text": "Advanced", "x": 500, "y": 400, "direction": "down", "clicks": 4, "max_scrolls": 8, "click": True},
            {"op": "scroll_until", "text": "Loading", "absent": True, "match": "exact", "max_scrolls": 5},
        ]
        for bg in (False, True):
            plan = mcp.validate_act_steps(steps, background=bg, policy=mcp.AppPolicy())
            self.assertTrue(plan["ok"])
            self.assertEqual(plan["step_count"], 2)
            self.assertEqual(plan["plan"][0]["op"], "scroll_until")
            self.assertTrue(plan["plan"][0]["click"])
            self.assertTrue(plan["plan"][1]["absent"])
            self.assertEqual(plan["plan"][1]["match"], "exact")

        with self.assertRaises(mcp.StepValidationError):
            mcp.validate_act_steps([{"op": "scroll_until", "text": "Advanced", "x": 500}], background=False)

        act_tool = next(t for t in mcp.TOOLS if t["name"] == "desktop_act")
        self.assertIn("scroll_until", act_tool["description"])
        self.assertIn("scroll_until", act_tool["inputSchema"]["properties"]["steps"]["description"])

    def test_scroll_until_immediate_match_and_bounded_scroll_then_click(self) -> None:
        eng_now = self._make_engine()
        eng_now._find_text_match = lambda q, *a, **kw: ({"text": q, "center": [120, 240], "source": "ax"}, None)
        res_now, _, _ = eng_now._run_scroll_until({
            "op": "scroll_until",
            "text": "Apply",
            "delay_ms": 0,
        })
        self.assertTrue(res_now["found"])
        self.assertEqual(res_now["scrolls"], 0)
        self.assertFalse(res_now["clicked"])
        self.assertEqual(len(eng_now.input.scrolls), 0)

        # Background mode: matches on 3rd check (after 2 scrolls) and clicks with offset
        eng_bg = self._make_engine()
        checks = {"n": 0}

        def _bg_find(q: str, *a: Any, **kw: Any) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
            checks["n"] += 1
            if checks["n"] >= 3:
                return {"text": q, "center": [300, 450], "source": "ocr(exact)"}, None
            return None, {"reason": "not visible"}

        eng_bg._find_text_match = _bg_find
        res_bg, _ = eng_bg._exec_bg_step(
            "scroll_until",
            {
                "op": "scroll_until",
                "text": "Save Changes",
                "x": 400,
                "y": 300,
                "direction": "down",
                "clicks": 6,
                "max_scrolls": 5,
                "delay_ms": 0,
                "click": True,
                "offset_x": 10,
                "offset_y": -5,
                "double": True,
            },
        )
        self.assertTrue(res_bg["found"])
        self.assertEqual(res_bg["scrolls"], 2)
        self.assertTrue(res_bg["clicked"])
        self.assertEqual(res_bg["pos"], [310, 445])
        self.assertEqual(len(eng_bg.background.scrolls), 2)
        self.assertEqual(eng_bg.background.scrolls[0], {"direction": "down", "clicks": 6, "x": 400, "y": 300})
        self.assertEqual(eng_bg.background.clicks, [{"x": 310, "y": 445, "button": "left", "count": 2}])

    def test_scroll_until_absent_timeout_and_resilient_optional(self) -> None:
        eng = self._make_engine()
        gone_calls = {"n": 0}

        def _gone_hit(*a: Any, **kw: Any) -> dict[str, Any] | None:
            gone_calls["n"] += 1
            if gone_calls["n"] < 2:
                return {"text": "Loading...", "pos": [100, 100], "source": "ocr(regex)"}
            return None

        eng._find_assert_gone_hit = _gone_hit
        res_abs, _, _ = eng._run_scroll_until({
            "op": "scroll_until",
            "text": r"Loading\.\.\.",
            "absent": True,
            "regex": True,
            "direction": "up",
            "clicks": 3,
            "max_scrolls": 4,
            "delay_ms": 0,
        })
        self.assertTrue(res_abs["absent"])
        self.assertEqual(res_abs["scrolls"], 1)
        self.assertEqual(eng.input.scrolls, [{"direction": "up", "clicks": 3, "x": None, "y": None}])

        # Timeout raises TargetNotFoundError, which optional=True skips cleanly
        eng_miss = self._make_engine()
        eng_miss._find_text_match = lambda *a, **kw: (None, {"reason": "no match"})
        with self.assertRaises(mcp.TargetNotFoundError):
            eng_miss._run_scroll_until({
                "op": "scroll_until",
                "text": "MissingItem",
                "max_scrolls": 2,
                "delay_ms": 0,
            })
        self.assertEqual(len(eng_miss.input.scrolls), 2)

        ok, opt_res, _, _, _, _ = eng_miss._exec_step_resilient(
            "scroll_until",
            {"op": "scroll_until", "text": "MissingItem", "max_scrolls": 1, "delay_ms": 0, "optional": True},
            None,
            bg=False,
            smooth=False,
            independent_cursor=False,
        )
        self.assertTrue(ok)
        self.assertTrue(opt_res["skipped_optional"])

    def test_trace_timeline_summarizes_scroll_until_targets(self) -> None:
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False, encoding="utf-8") as tmp:
            rec = {
                "schema_version": 1,
                "ts": "2027-01-01T10:00:00Z",
                "mode": "foreground",
                "ok": True,
                "elapsed_ms": 42.0,
                "steps": [
                    {
                        "op": "scroll_until",
                        "ok": True,
                        "duration_ms": 20.0,
                        "args": {"op": "scroll_until", "text": "Save", "direction": "down"},
                    },
                    {
                        "op": "scroll_until",
                        "ok": True,
                        "duration_ms": 22.0,
                        "args": {"op": "scroll_until", "text": "Loading", "absent": True, "direction": "up"},
                    },
                ],
            }
            tmp.write(json.dumps(rec) + "\n")
            path = tmp.name
        try:
            tl = trace_stats.build_trace_timeline(path)
            self.assertTrue(tl["ok"])
            self.assertEqual(tl["steps"][0]["target"], "scroll(down):Save")
            self.assertEqual(tl["steps"][1]["target"], "scroll(up):gone:Loading")
        finally:
            os.unlink(path)


if __name__ == "__main__":
    unittest.main()
