"""Headless cross-platform unit and CLI tests for the wait_stable step op."""

from __future__ import annotations

import io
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
from capture import Frame  # noqa: E402


def _make_frame(tag: int, w: int = 100, h: int = 100) -> Frame:
    return Frame(
        rgba=bytes([tag % 256, tag % 256, tag % 256, 255]) * (w * h),
        origin_x=0,
        origin_y=0,
        width=w,
        height=h,
        scale=1.0,
        backend="mock",
        capture_ms=0.5,
    )


class _SequencedCapture:
    """Mock capture backend returning a scripted sequence of frames and byte-level diffs."""

    def __init__(self, tags: list[int]) -> None:
        self._tags = list(tags)
        self.calls: list[dict[str, Any]] = []

    def capture(self, **kwargs: Any) -> Frame:
        idx = min(len(self.calls), len(self._tags) - 1)
        self.calls.append(dict(kwargs))
        return _make_frame(self._tags[idx])

    @staticmethod
    def diff_frames(
        before: Frame,
        after: Frame,
        *,
        ignore_rects: list[tuple[int, int, int, int]] | None = None,
    ) -> dict[str, Any]:
        del ignore_rects
        if before.rgba == after.rgba:
            return {"changed_pct": 0.0, "changed_bbox": None}
        return {"changed_pct": 42.5, "changed_bbox": [0, 0, after.width, after.height]}


class _StubBackgroundCapture:
    def __init__(self, tags: list[int]) -> None:
        self.active = True
        self._tags = list(tags)
        self.calls: list[dict[str, Any]] = []

    def capture(self, **kwargs: Any) -> Frame:
        idx = min(len(self.calls), len(self._tags) - 1)
        self.calls.append(dict(kwargs))
        return _make_frame(self._tags[idx])


class _StubWindows:
    def __init__(self, windows: list[dict[str, Any]] | None = None) -> None:
        self._windows = list(windows or [])

    def state(self) -> dict[str, Any]:
        active = next((w for w in self._windows if w.get("active")), None)
        return {"windows": list(self._windows), "active": active, "backend": "mock"}

    def find_window(
        self,
        *,
        window_id: str | None = None,
        app: str | None = None,
        title: str | None = None,
    ) -> dict[str, Any] | None:
        for w in self._windows:
            if window_id and str(w.get("id")) != str(window_id):
                continue
            if app and app.lower() not in str(w.get("app", "")).lower():
                continue
            if title and title.lower() not in str(w.get("title", "")).lower():
                continue
            return dict(w)
        return None


class _StubOverlay:
    def move_to(self, *_args: Any, **_kwargs: Any) -> None:
        pass

    def pulse(self, *_args: Any, **_kwargs: Any) -> None:
        pass

    def active_dirty_rect(self) -> tuple[int, int, int, int] | None:
        return None


class _Lock:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *_args: Any) -> None:
        return None


def _make_stub_engine(
    fg_tags: list[int],
    *,
    bg_tags: list[int] | None = None,
    windows: list[dict[str, Any]] | None = None,
) -> mcp.DesktopEngine:
    eng = object.__new__(mcp.DesktopEngine)
    eng.capture = _SequencedCapture(fg_tags)
    eng.background = _StubBackgroundCapture(bg_tags or fg_tags)
    eng.windows = _StubWindows(windows)
    eng.overlay = _StubOverlay()
    eng._policy = mcp.AppPolicy()
    eng._is_macos = False
    eng._is_windows = False
    eng._last_wait_frame = None
    eng._last_match_meta = None
    eng._audit_logger = None
    eng._trace_logger = None
    eng._telemetry = {}
    eng._telemetry_lock = _Lock()
    eng._total_captures = 0
    eng._total_capture_ms = 0.0
    eng._total_act_calls = 0
    eng._total_steps_executed = 0
    return eng


class TestWaitStable(unittest.TestCase):
    def test_immediate_settle_zero_stable_ms(self) -> None:
        eng = _make_stub_engine([10, 10])
        res = eng._run_wait_stable({"op": "wait_stable", "stable_ms": 0, "timeout_ms": 500, "poll_ms": 0})
        self.assertTrue(res["stable"])
        self.assertEqual(res["scope"], "screen")
        self.assertEqual(res["captures"], 2)
        self.assertEqual(res["resets"], 0)
        self.assertEqual(res["changed_pct"], 0.0)
        self.assertFalse(eng.capture.calls[0]["include_cursor"])

    def test_flicker_resets_then_settles_over_stable_window(self) -> None:
        # Frames change twice (10 -> 20 -> 30) and then remain constant (30 -> 30).
        eng = _make_stub_engine([10, 20, 30, 30, 30])
        res = eng._run_wait_stable({
            "op": "wait_stable",
            "stable_ms": 25,
            "timeout_ms": 1500,
            "poll_ms": 20,
        })
        self.assertTrue(res["stable"])
        self.assertGreaterEqual(res["resets"], 2)
        self.assertGreaterEqual(res["captures"], 4)
        self.assertEqual(res["changed_pct"], 0.0)
        self.assertEqual(res["max_changed_pct"], 42.5)
        self.assertGreaterEqual(res["stable_ms"], 25.0)

    def test_timeout_raises_target_not_found_and_supports_optional_and_retry(self) -> None:
        eng = _make_stub_engine([1, 2, 3, 4, 5, 6, 7, 8])
        with self.assertRaisesRegex(mcp.TargetNotFoundError, "wait_stable timed out"):
            eng._run_wait_stable({
                "op": "wait_stable",
                "stable_ms": 30,
                "timeout_ms": 40,
                "poll_ms": 10,
            })

        eng_opt = _make_stub_engine([1, 2, 3, 4])
        ok, out, _imgs, _aw, exc, meta = eng_opt._exec_step_resilient(
            "wait_stable",
            {"op": "wait_stable", "stable_ms": 25, "timeout_ms": 30, "poll_ms": 10, "optional": True},
            None,
            bg=False,
            smooth=False,
            independent_cursor=False,
        )
        self.assertTrue(ok)
        self.assertIsNone(exc)
        self.assertTrue(out["skipped_optional"])
        self.assertTrue(meta["skipped_optional"])

        # First attempt sees 10 -> 20 -> 30 and times out at 0ms; second attempt sees 40 -> 40 and succeeds.
        eng_retry = _make_stub_engine([10, 20, 40, 40])
        ok, out, _imgs, _aw, exc, meta = eng_retry._exec_step_resilient(
            "wait_stable",
            {"op": "wait_stable", "stable_ms": 0, "timeout_ms": 0, "poll_ms": 0, "retry": {"attempts": 3, "delay_ms": 0}},
            None,
            bg=False,
            smooth=False,
            independent_cursor=False,
        )
        self.assertTrue(ok)
        self.assertIsNone(exc)
        self.assertTrue(out["stable"])
        self.assertEqual(out["attempts_used"], 2)
        self.assertTrue(meta["retried"])

    def test_foreground_scopes_and_background_capture(self) -> None:
        wins = [{"id": "w9", "app": "Terminal", "title": "cargo build", "active": True, "x": 10, "y": 20, "w": 800, "h": 600}]
        eng = _make_stub_engine([5, 5], bg_tags=[7, 7], windows=wins)

        res_win = eng._run_wait_stable({"op": "wait_stable", "app": "Terminal", "stable_ms": 0, "timeout_ms": 200, "poll_ms": 0})
        self.assertTrue(res_win["stable"])
        self.assertEqual(res_win["scope"], "window")
        self.assertEqual(eng.capture.calls[-1]["scope"], "window")
        self.assertEqual(eng.capture.calls[-1]["window_id"], "w9")
        self.assertEqual(eng.capture.calls[-1]["active_rect"], (10, 20, 800, 600))

        with self.assertRaisesRegex(mcp.TargetNotFoundError, "target window not found"):
            eng._run_wait_stable({"op": "wait_stable", "scope": "window", "app": "Missing", "stable_ms": 0})

        res_bg = eng._run_wait_stable(
            {"op": "wait_stable", "area": [0, 0, 100, 100], "stable_ms": 0, "timeout_ms": 200, "poll_ms": 0},
            background=True,
        )
        self.assertTrue(res_bg["stable"])
        self.assertEqual(res_bg["scope"], "area")
        self.assertEqual(eng.background.calls[-1]["area"], (0, 0, 100, 100))

    def test_validation_schema_dry_run_validate_steps_and_trace_stats(self) -> None:
        bad_fg = [
            {"op": "wait_stable", "stable_ms": -1},
            {"op": "wait_stable", "stable_ms": True},
            {"op": "wait_stable", "stable_ms": float("nan")},
            {"op": "wait_stable", "timeout_ms": -1},
            {"op": "wait_stable", "poll_ms": -5},
            {"op": "wait_stable", "threshold_pct": -0.1},
            {"op": "wait_stable", "threshold_pct": 100.1},
            {"op": "wait_stable", "scope": "bogus"},
            {"op": "wait_stable", "scope": "area"},
            {"op": "wait_stable", "scope": "window"},
            {"op": "wait_stable", "app": 123},
        ]
        for bad in bad_fg:
            with self.assertRaises(mcp.StepValidationError):
                mcp.validate_act_steps([bad], background=False)

        with self.assertRaises(mcp.StepValidationError):
            mcp.validate_act_steps([{"op": "wait_stable", "scope": "window", "app": "Code"}], background=True)

        valid_step = {
            "op": "wait_stable",
            "scope": "area",
            "area": [10, 20, 300, 200],
            "stable_ms": 250,
            "timeout_ms": 4000,
            "poll_ms": 30,
            "threshold_pct": 0.2,
        }
        plan = mcp.validate_act_steps([valid_step], background=True)
        self.assertEqual(plan["plan"][0]["op"], "wait_stable")
        self.assertEqual(plan["plan"][0]["scope"], "area")
        self.assertEqual(plan["plan"][0]["area"], [10, 20, 300, 200])
        self.assertEqual(plan["plan"][0]["stable_ms"], 250)

        schema = mcp.export_mcp_schema()
        act_tool = next(t for t in schema["tools"] if t["name"] == "desktop_act")
        self.assertIn("wait_stable", act_tool["description"])
        self.assertIn("wait_stable", act_tool["inputSchema"]["properties"]["steps"]["description"])

        vrep, vrc = mcp.validate_steps_source("-", stdin_stream=io.StringIO(json.dumps([valid_step])))
        self.assertEqual(vrc, 0)
        self.assertTrue(vrep["valid"])

        with tempfile.TemporaryDirectory() as td:
            trace_path = os.path.join(td, "wait_stable.jsonl")
            rec = {
                "schema_version": 1,
                "ts": "2026-12-22T10:00:00Z",
                "tool": "desktop_act",
                "background": False,
                "ok": True,
                "elapsed_ms": 310.0,
                "steps": [
                    {
                        "step": 0,
                        "op": "wait_stable",
                        "ok": True,
                        "elapsed_ms": 310.0,
                        "args": valid_step,
                    }
                ],
            }
            with open(trace_path, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(rec) + "\n")

            tl = trace_stats.build_trace_timeline(trace_path)
            self.assertEqual(tl["steps"][0]["op"], "wait_stable")
            self.assertIn("stable=250ms", tl["steps"][0]["target"])

            exp = trace_stats.extract_steps_from_trace(trace_path)
            self.assertEqual([s["op"] for s in exp["steps"]], ["wait_stable"])


if __name__ == "__main__":
    unittest.main()
