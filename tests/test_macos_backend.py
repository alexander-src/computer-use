"""OS-independent unit tests for scripts/macos_backend.py (runs on Linux, macOS, and Windows)."""

from __future__ import annotations

import base64
import ctypes
import sys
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
import macos_backend


class _FakeMacEventFW:
    """Minimal CoreGraphics/CoreFoundation event stub for MacInputDriver & MacBackgroundSession."""

    def __init__(self) -> None:
        self.has_post_to_pid = True
        self.has_scroll2 = True
        self._next_id = 100
        self.events: dict[int, dict[str, Any]] = {}
        self.posted: list[dict[str, Any]] = []
        self.released: list[int] = []
        self.cf = self
        self.cg = self
        self.ax = self

    def _alloc(self, kind: str, **fields: Any) -> int:
        eid = self._next_id
        self._next_id += 1
        self.events[eid] = {"id": eid, "kind": kind, "flags": 0, "int_fields": {}, **fields}
        return eid

    def accessibility_granted(self) -> bool:
        return False

    def CFRelease(self, ptr: int) -> None:
        self.released.append(int(ptr))

    def CGEventCreate(self, src: Any) -> int:
        return self._alloc("generic", type=0)

    def CGEventGetLocation(self, ev: int) -> macos_backend.CGPoint:
        return macos_backend.CGPoint(100.0, 200.0)

    def CGEventSetType(self, ev: int, etype: int) -> None:
        self.events[ev]["type"] = int(etype)

    def CGEventSetFlags(self, ev: int, flags: int) -> None:
        self.events[ev]["flags"] = int(flags)

    def CGEventSetLocation(self, ev: int, pt: macos_backend.CGPoint) -> None:
        self.events[ev]["loc"] = (float(pt.x), float(pt.y))

    def CGEventSetIntegerValueField(self, ev: int, field: int, val: int) -> None:
        self.events[ev]["int_fields"][int(field)] = int(val)

    def CGEventCreateMouseEvent(self, src: Any, etype: int, pt: macos_backend.CGPoint, btn: int) -> int:
        return self._alloc("mouse", type=int(etype), loc=(float(pt.x), float(pt.y)), button=int(btn))

    def CGEventCreateKeyboardEvent(self, src: Any, keycode: int, keydown: bool) -> int:
        return self._alloc("key", keycode=int(keycode), down=bool(keydown))

    def CGEventCreateScrollWheelEvent2(self, src: Any, unit: int, count: int, dy: int, dx: int, dz: int) -> int:
        return self._alloc("scroll", unit=int(unit), wheel_count=int(count), dy=int(dy), dx=int(dx), dz=int(dz))

    def CGEventPost(self, tap: int, ev: int) -> None:
        rec = dict(self.events[ev])
        rec["int_fields"] = dict(rec["int_fields"])
        rec["tap"] = int(tap)
        rec["pid"] = None
        self.posted.append(rec)

    def CGEventPostToPid(self, pid: int, ev: int) -> None:
        rec = dict(self.events[ev])
        rec["int_fields"] = dict(rec["int_fields"])
        rec["tap"] = None
        rec["pid"] = int(pid)
        self.posted.append(rec)


def _make_stub_mac_input(bounds=(0, 0, 1440, 900)) -> tuple[macos_backend.MacInputDriver, _FakeMacEventFW]:
    fw = _FakeMacEventFW()
    drv = macos_backend.MacInputDriver.__new__(macos_backend.MacInputDriver)
    drv._fw = fw
    drv._vbounds_fn = lambda: bounds
    drv._source = 1
    drv._last_pos = None
    return drv, fw


def _make_stub_mac_bg() -> tuple[macos_backend.MacBackgroundSession, _FakeMacEventFW]:
    drv, fw = _make_stub_mac_input()
    bg = macos_backend.MacBackgroundSession.__new__(macos_backend.MacBackgroundSession)
    bg._fw = fw
    bg._inp = drv
    bg._capture = None
    bg._wid = 777
    bg._pid = 4321
    bg._title = "Notes"
    bg._app = "Notes"

    class _FakeWM:
        @staticmethod
        def window_info_by_id(wid: int) -> dict[str, Any] | None:
            if wid == 777:
                return {"id": "777", "pid": 4321, "app": "Notes", "title": "Notes", "x": 100, "y": 80, "w": 600, "h": 400, "on_screen": True}
            return None

        @staticmethod
        def _ax_find_window(pid: int, title: str, rect: tuple[int, int, int, int]) -> int | None:
            return None

    bg._wm = _FakeWM()
    return bg, fw


class TestParseMacKeyCombo(unittest.TestCase):
    def test_edge_cases_and_deduplication(self):
        self.assertEqual(
            macos_backend.parse_mac_key_combo("cmd+shift+s"),
            ([0x37, 0x38, 0x01], macos_backend.MAC_FLAG_CMD | macos_backend.MAC_FLAG_SHIFT),
        )
        # Duplicate aliases and repeated keys deduplicate while preserving order
        self.assertEqual(
            macos_backend.parse_mac_key_combo("cmd+command+shift+shift+s"),
            ([0x37, 0x38, 0x01], macos_backend.MAC_FLAG_CMD | macos_backend.MAC_FLAG_SHIFT),
        )
        # Distinct left/right modifier codes stay distinct while combining modifier flags
        self.assertEqual(
            macos_backend.parse_mac_key_combo("lcmd+rcmd+a"),
            ([0x37, 0x36, 0x00], macos_backend.MAC_FLAG_CMD),
        )
        # Bare '+', leading '+', trailing '++', space, and list forms
        self.assertEqual(macos_backend.parse_mac_key_combo("+"), ([0x18], 0))
        self.assertEqual(macos_backend.parse_mac_key_combo("+ "), ([0x18], 0))
        self.assertEqual(macos_backend.parse_mac_key_combo("+a"), ([0x18, 0x00], 0))
        self.assertEqual(macos_backend.parse_mac_key_combo("cmd++"), ([0x37, 0x18], macos_backend.MAC_FLAG_CMD))
        self.assertEqual(macos_backend.parse_mac_key_combo("cmd + +"), ([0x37, 0x18], macos_backend.MAC_FLAG_CMD))
        self.assertEqual(macos_backend.parse_mac_key_combo("cmd+shift++"), ([0x37, 0x38, 0x18], macos_backend.MAC_FLAG_CMD | macos_backend.MAC_FLAG_SHIFT))
        self.assertEqual(macos_backend.parse_mac_key_combo(" "), ([0x31], 0))
        self.assertEqual(macos_backend.parse_mac_key_combo("cmd+ "), ([0x37, 0x31], macos_backend.MAC_FLAG_CMD))
        self.assertEqual(macos_backend.parse_mac_key_combo("cmd+shift+ "), ([0x37, 0x38, 0x31], macos_backend.MAC_FLAG_CMD | macos_backend.MAC_FLAG_SHIFT))
        self.assertEqual(macos_backend.parse_mac_key_combo(["cmd", " "]), ([0x37, 0x31], macos_backend.MAC_FLAG_CMD))
        self.assertEqual(macos_backend.parse_mac_key_combo(["cmd", "+"]), ([0x37, 0x18], macos_backend.MAC_FLAG_CMD))
        self.assertEqual(macos_backend.parse_mac_key_combo(["cmd+shift", "s"]), ([0x37, 0x38, 0x01], macos_backend.MAC_FLAG_CMD | macos_backend.MAC_FLAG_SHIFT))

        for bad in ("", "   ", []):
            with self.assertRaisesRegex(ValueError, "Empty key"):
                macos_backend.parse_mac_key_combo(bad)
        with self.assertRaisesRegex(ValueError, "Unknown macOS key"):
            macos_backend.parse_mac_key_combo("cmd+not_a_real_key")


class _FakeMacA11yFW:
    """Simulated ApplicationServices AX tree with strict CFRetain/CFRelease balance tracking."""

    tid_array = 999

    def __init__(self) -> None:
        self.cf = self
        self.ax = self
        self.refcounts: dict[int, int] = {}
        self.arrays: dict[int, list[int]] = {}
        self.nodes: dict[int, dict[str, Any]] = {}
        self.app_windows: dict[int, int] = {}
        self.set_bool_calls: list[tuple[int, str, bool]] = []
        self.on_enhanced_ui: Any = None
        self._next_array_id = 50000

    def register_node(self, node_id: int, attrs: dict[str, Any], children: list[int] | None = None) -> None:
        self.nodes[node_id] = {"attrs": dict(attrs), "children": list(children or [])}

    def _retain_new(self, obj_id: int) -> int:
        self.refcounts[obj_id] = self.refcounts.get(obj_id, 0) + 1
        return obj_id

    def accessibility_granted(self) -> bool:
        return True

    def frontmost_pid(self) -> int:
        return 100

    def AXUIElementCreateApplication(self, pid: int) -> int:
        app_id = 10000 + int(pid)
        self.nodes.setdefault(app_id, {"attrs": {"AXRole": "AXApplication"}, "children": []})
        return self._retain_new(app_id)

    def AXUIElementSetMessagingTimeout(self, elem: int, timeout: float) -> int:
        return 0

    def CFRetain(self, ptr: int) -> int:
        self.refcounts[int(ptr)] = self.refcounts.get(int(ptr), 0) + 1
        return int(ptr)

    def CFRelease(self, ptr: int) -> None:
        p = int(ptr)
        self.refcounts[p] = self.refcounts.get(p, 0) - 1
        if self.refcounts[p] == 0:
            self.arrays.pop(p, None)

    def CFGetTypeID(self, ptr: int) -> int:
        return self.tid_array if int(ptr) in self.arrays else 1

    def CFArrayGetCount(self, ptr: int) -> int:
        return len(self.arrays.get(int(ptr), []))

    def CFArrayGetValueAtIndex(self, ptr: int, idx: int) -> int:
        return self.arrays[int(ptr)][int(idx)]

    def ax_set_bool(self, elem: int, attr_name: str, val: bool) -> bool:
        self.set_bool_calls.append((int(elem), attr_name, bool(val)))
        if attr_name == "AXEnhancedUserInterface" and val and self.on_enhanced_ui is not None:
            self.on_enhanced_ui(int(elem))
        return True

    def ax_copy_attr(self, elem: int, attr_name: str) -> int | None:
        eid = int(elem)
        if attr_name == "AXFocusedWindow" and eid in self.app_windows:
            return self._retain_new(self.app_windows[eid])
        if attr_name == "AXChildren":
            ch = self.nodes.get(eid, {}).get("children", [])
            if not ch:
                return None
            aid = self._next_array_id
            self._next_array_id += 1
            self.arrays[aid] = list(ch)
            return self._retain_new(aid)
        return None

    def ax_attr_str(self, elem: int, attr_name: str) -> str:
        return str(self.nodes.get(int(elem), {}).get("attrs", {}).get(attr_name, ""))

    def ax_attr_size(self, elem: int, attr_name: str) -> tuple[float, float] | None:
        return self.nodes.get(int(elem), {}).get("attrs", {}).get(attr_name)

    def ax_attr_point(self, elem: int, attr_name: str) -> tuple[float, float] | None:
        return self.nodes.get(int(elem), {}).get("attrs", {}).get(attr_name)


class TestMacA11yTree(unittest.TestCase):
    def _make_a11y(self, fw: _FakeMacA11yFW) -> macos_backend.MacA11yTree:
        ax = macos_backend.MacA11yTree.__new__(macos_backend.MacA11yTree)
        ax._fw = fw
        ax._next_ref = 1
        ax._key_to_ref = {}
        ax._ref_map = {}
        ax._ref_to_elem = {}
        ax._last_snapshot = {}
        ax._last_window_key = None
        ax._ax_enabled_pids = set()
        ax._ax_enhanced_pids = set()
        return ax

    def test_snapshot_retries_walk_after_enabling_ax_enhanced_ui(self):
        fw = _FakeMacA11yFW()
        pid = 4242
        app_id = 10000 + pid
        win_id = 2001
        fw.app_windows[app_id] = win_id
        # Initial sparse Chromium tree: only 1 button
        fw.register_node(3001, {"AXRole": "AXButton", "AXTitle": "Back", "AXSize": (40, 24), "AXPosition": (10, 10)})
        fw.register_node(win_id, {"AXRole": "AXWindow"}, children=[3001])

        def _populate_rich_tree(_app_el: int) -> None:
            rich_ids = []
            for i in range(6):
                nid = 3100 + i
                fw.register_node(
                    nid,
                    {
                        "AXRole": "AXButton",
                        "AXTitle": f"Action {i}",
                        "AXSize": (80, 28),
                        "AXPosition": (10 + i * 90, 50),
                    },
                )
                rich_ids.append(nid)
            fw.register_node(win_id, {"AXRole": "AXWindow"}, children=rich_ids)

        fw.on_enhanced_ui = _populate_rich_tree
        ax = self._make_a11y(fw)

        with mock.patch.object(macos_backend.time, "sleep", return_value=None):
            snap = ax.snapshot(app_hint="Google Chrome", pid_hint=pid, window_id="w_chrome", diff=False)

        self.assertTrue(snap["available"])
        self.assertEqual(snap["window_key"], f"{pid}:w_chrome")
        self.assertEqual(len(snap["elements"]), 6)
        self.assertEqual([e["ref"] for e in snap["elements"]], [1, 2, 3, 4, 5, 6])
        self.assertEqual([e["name"] for e in snap["elements"]], [f"Action {i}" for i in range(6)])
        self.assertIn((app_id, "AXEnhancedUserInterface", True), fw.set_bool_calls)

        # Sparse pass element (3001) was released before retry; only pass-2 elements remain retained until close()
        self.assertEqual(fw.refcounts.get(3001, 0), 0)
        self.assertEqual(fw.refcounts.get(app_id, 0), 0)
        self.assertEqual(fw.refcounts.get(win_id, 0), 0)
        for i in range(6):
            self.assertEqual(fw.refcounts.get(3100 + i, 0), 1)

        # Idempotent close() drops all remaining retained AXUIElement refcounts to zero
        ax.close()
        ax.close()
        for ptr, rc in fw.refcounts.items():
            self.assertEqual(rc, 0, f"CF refcount leak on ptr {ptr}: {rc}")

    def test_snapshot_resets_next_ref_on_window_switch(self):
        fw = _FakeMacA11yFW()
        # Window 1 (pid 100)
        fw.app_windows[10100] = 2100
        fw.register_node(4001, {"AXRole": "AXButton", "AXTitle": "Save", "AXSize": (60, 24), "AXPosition": (10, 10)})
        fw.register_node(4002, {"AXRole": "AXButton", "AXTitle": "Cancel", "AXSize": (60, 24), "AXPosition": (80, 10)})
        fw.register_node(2100, {"AXRole": "AXWindow"}, children=[4001, 4002])

        # Window 2 (pid 200)
        fw.app_windows[10200] = 2200
        fw.register_node(4101, {"AXRole": "AXButton", "AXTitle": "Open", "AXSize": (60, 24), "AXPosition": (20, 20)})
        fw.register_node(2200, {"AXRole": "AXWindow"}, children=[4101])

        ax = self._make_a11y(fw)
        s1 = ax.snapshot(app_hint="TextEdit", pid_hint=100, window_id="w1")
        self.assertEqual([e["ref"] for e in s1["elements"]], [1, 2])
        self.assertFalse(s1["is_diff"])

        # Same window keeps stable refs and produces diff
        s2 = ax.snapshot(app_hint="TextEdit", pid_hint=100, window_id="w1")
        self.assertEqual([e["ref"] for e in s2["elements"]], [1, 2])
        self.assertTrue(s2["is_diff"])

        # Switching windows resets _next_ref back to 1
        s3 = ax.snapshot(app_hint="Finder", pid_hint=200, window_id="w2")
        self.assertEqual([e["ref"] for e in s3["elements"]], [1])
        self.assertFalse(s3["is_diff"])
        self.assertEqual(s3["window_key"], "200:w2")
        ax.close()

    def test_snapshot_with_find_preserves_other_live_refs_in_ref_map(self):
        fw = _FakeMacA11yFW()
        fw.app_windows[10100] = 2300
        fw.register_node(5001, {"AXRole": "AXButton", "AXTitle": "Save", "AXSize": (60, 24), "AXPosition": (10, 10)})
        fw.register_node(5002, {"AXRole": "AXButton", "AXTitle": "Cancel", "AXSize": (60, 24), "AXPosition": (80, 10)})
        fw.register_node(5003, {"AXRole": "AXButton", "AXTitle": "Export", "AXSize": (60, 24), "AXPosition": (150, 10)})
        fw.register_node(2300, {"AXRole": "AXWindow"}, children=[5001, 5002, 5003])

        ax = self._make_a11y(fw)
        full = ax.snapshot(app_hint="TextEdit", pid_hint=100, window_id="w1")
        self.assertEqual(len(full["elements"]), 3)
        by_name = {e["name"]: e["ref"] for e in full["elements"]}

        # Filtered snapshot returns only "Save" in elements, yet preserves all 3 live refs in _ref_map and _ref_to_elem
        filtered = ax.snapshot(app_hint="TextEdit", pid_hint=100, window_id="w1", find="Save")
        self.assertEqual([e["name"] for e in filtered["elements"]], ["Save"])
        self.assertEqual(len(ax._ref_map), 3)
        self.assertIsNotNone(ax.get_ref(by_name["Cancel"]))
        self.assertIsNotNone(ax.get_ref(by_name["Export"]))
        self.assertIn(by_name["Cancel"], ax._ref_to_elem)
        self.assertIn(by_name["Export"], ax._ref_to_elem)

        # Closing releases every retained CF reference cleanly with zero leaks
        ax.close()
        for ptr, rc in fw.refcounts.items():
            self.assertEqual(rc, 0, f"CF refcount leak on ptr {ptr}: {rc}")


class TestMacScreenCapture(unittest.TestCase):
    def _make_cap(self) -> macos_backend.MacScreenCapture:
        cap = macos_backend.MacScreenCapture.__new__(macos_backend.MacScreenCapture)
        cap._fw = None
        cap._vbounds_fn = lambda: (0, 0, 200, 100)
        cap._last_thumb = None
        cap._last_frame_rect = None
        cap._cg_null_streak = 0
        cap._use_screencapture_only = False
        cap._turbo = mock.MagicMock(available=False)
        return cap

    def test_wait_until_settled_and_wait_for_change_union_ignore_rects_and_schema(self):
        cap = self._make_cap()
        base_arr = np.full((100, 200, 4), 40, dtype=np.uint8)
        f_a = base_arr.copy()
        f_a[10:40, 10:40, :3] = 250  # overlay at rect A
        f_b = base_arr.copy()
        f_b[10:40, 80:110, :3] = 250  # overlay moved to rect B (no other screen change)
        f_real = f_b.copy()
        f_real[60:90, 120:180, :3] = 220  # real UI change outside both overlays

        frame_a = capture.Frame(f_a, 0, 0, 200, 100, 1.0, "synthetic", 0.2)
        frame_b = capture.Frame(f_b, 0, 0, 200, 100, 1.0, "synthetic", 0.2)
        frame_real = capture.Frame(f_real, 0, 0, 200, 100, 1.0, "synthetic", 0.2)

        # 1. wait_until_settled unions prev_ig + cur_ig so moving overlay settles on 1st poll
        seq_frames = iter([frame_a, frame_b, frame_real])
        seq_ig = iter([[(10, 10, 30, 30)], [(80, 10, 30, 30)], [(80, 10, 30, 30)]])
        cap_calls = 0

        def _fake_capture(**kwargs):
            nonlocal cap_calls
            cap_calls += 1
            return next(seq_frames)

        cap.capture = _fake_capture
        with mock.patch.object(macos_backend.time, "sleep", return_value=None):
            settled = cap.wait_until_settled(max_wait_ms=500, poll_ms=10, ignore_rects_fn=lambda: next(seq_ig))
        self.assertIs(settled, frame_b)
        self.assertEqual(cap_calls, 2)

        # 2. wait_for_change ignores moving overlay between base & cur and returns elapsed_ms on change
        wfc_frames = iter([frame_a, frame_b, frame_real])
        wfc_ig = iter([[(10, 10, 30, 30)], [(80, 10, 30, 30)], [(80, 10, 30, 30)]])
        cap.capture = lambda **kwargs: next(wfc_frames)
        with mock.patch.object(macos_backend.time, "sleep", return_value=None):
            res = cap.wait_for_change(timeout_ms=500, threshold_pct=0.5, ignore_rects_fn=lambda: next(wfc_ig))
        self.assertTrue(res["changed"])
        self.assertIn("elapsed_ms", res)
        self.assertNotIn("waited_ms", res)
        self.assertIsNotNone(res["changed_bbox"])
        self.assertGreaterEqual(res["changed_bbox"][0], 118)

        # 3. wait_for_change timeout returns elapsed_ms schema cleanly
        cap.capture = lambda **kwargs: frame_a
        res_to = cap.wait_for_change(timeout_ms=0, threshold_pct=0.5)
        self.assertFalse(res_to["changed"])
        self.assertIn("elapsed_ms", res_to)
        self.assertNotIn("waited_ms", res_to)
        self.assertEqual(res_to["changed_pct"], 0.0)
        self.assertIsNone(res_to["changed_bbox"])

    def test_encode_return_schema_and_diff_scale_mismatch_parity(self):
        cap = self._make_cap()
        arr1 = np.full((200, 400, 4), 30, dtype=np.uint8)
        arr2 = arr1.copy()
        arr2[100:160, 200:320, :3] = 240  # physical [200..320, 100..160] -> scale=2.0 logical [100..160, 50..80]
        f1 = capture.Frame(arr1, origin_x=10, origin_y=20, width=400, height=200, scale=2.0, backend="synthetic", capture_ms=1.25)
        f2 = capture.Frame(arr2, origin_x=10, origin_y=20, width=400, height=200, scale=2.0, backend="synthetic", capture_ms=1.25)
        f_1x = capture.Frame(arr1.copy(), origin_x=10, origin_y=20, width=400, height=200, scale=1.0, backend="synthetic", capture_ms=1.0)

        # encode() matches Linux/Win32 return keys and Retina scale_to_screen math
        cap._resize_rgba_cg = lambda rgba, w, h: np.zeros((h, w, 4), dtype=np.uint8)
        cap._encode_imageio = lambda rgba, fmt, quality: b"FAKEJPG"
        meta = cap.encode(f1, max_width=200, fmt="jpeg", quality=75)
        self.assertEqual(base64.b64decode(meta["data_b64"]), b"FAKEJPG")
        self.assertEqual(meta["mime_type"], "image/jpeg")
        self.assertEqual(meta["image_w"], 200)
        self.assertEqual(meta["image_h"], 100)
        self.assertEqual(meta["screen_origin"], [10, 20])
        self.assertEqual(meta["screen_size"], [200, 100])
        self.assertEqual(meta["scale_to_screen"], 1.0)
        self.assertIn("capture_ms", meta)
        self.assertIn("encode_ms", meta)
        self.assertIn("total_ms", meta)

        # diff_frames() handles identical, origin/scale mismatch, and Retina logical bbox + ignore_rects
        self.assertEqual(cap.diff_frames(f1, f1), {"changed_pct": 0.0, "changed_bbox": None})
        self.assertEqual(cap.diff_frames(f1, f_1x), {"changed_pct": 100.0, "changed_bbox": [10, 20, 400, 200]})
        f_shifted = capture.Frame(arr1.copy(), origin_x=99, origin_y=20, width=400, height=200, scale=2.0, backend="synthetic", capture_ms=1.0)
        self.assertEqual(cap.diff_frames(f1, f_shifted), {"changed_pct": 100.0, "changed_bbox": [99, 20, 200, 100]})
        d_sc = cap.diff_frames(f1, f2)
        self.assertGreater(d_sc["changed_pct"], 5.0)
        self.assertAlmostEqual(d_sc["changed_bbox"][0], 110, delta=2)
        self.assertAlmostEqual(d_sc["changed_bbox"][1], 70, delta=2)
        self.assertEqual(cap.diff_frames(f1, f2, ignore_rects=[(105, 65, 70, 40)]), {"changed_pct": 0.0, "changed_bbox": None})

        # diff_from_last() tracks scale and resets cleanly on scale change
        self.assertIsNone(cap.diff_from_last(f1))
        d_last = cap.diff_from_last(f2)
        self.assertIsNotNone(d_last)
        self.assertAlmostEqual(d_last["changed_bbox"][0], 110, delta=2)
        self.assertIsNone(cap.diff_from_last(f_1x))


class TestMacInputAndBackground(unittest.TestCase):
    def test_input_driver_validation_and_finally_cleanup(self):
        drv, fw = _make_stub_mac_input()

        # 1. scroll() validates direction before moving or sending events, and clamps clicks to [1, 100]
        moves: list[tuple[int, int]] = []
        with mock.patch.object(drv, "move", side_effect=lambda x, y: moves.append((x, y)) or (x, y)):
            with self.assertRaisesRegex(ValueError, "Invalid scroll direction"):
                drv.scroll(direction="diagonal", clicks=3, x=200, y=300)
        self.assertEqual(moves, [])
        self.assertEqual(fw.posted, [])

        with mock.patch.object(macos_backend.time, "sleep", return_value=None):
            drv.scroll(direction="up", clicks=250, x=200, y=300)
            drv.scroll(direction="down", clicks=0)
            drv.scroll(direction="left", clicks=4)
            drv.scroll(direction="right", clicks=2)
        scroll_evs = [e for e in fw.posted if e["kind"] == "scroll"]
        self.assertEqual([(e["dy"], e["dx"]) for e in scroll_evs], [(100, 0), (-1, 0), (0, 4), (0, -2)])

        # 2. click() rejects invalid button before posting, deduplicates modifiers, and releases in finally on error
        drv2, fw2 = _make_stub_mac_input()
        with self.assertRaisesRegex(ValueError, "Unsupported button"):
            drv2.click(50, 50, button="side")
        self.assertEqual(fw2.posted, [])

        orig_post = fw2.CGEventPost

        def _fail_mouse_down(tap, ev):
            if fw2.events[ev].get("type") == macos_backend.kCGEventLeftMouseDown:
                raise RuntimeError("mouse down boom")
            return orig_post(tap, ev)

        fw2.CGEventPost = _fail_mouse_down
        with mock.patch.object(macos_backend.time, "sleep", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "mouse down boom"):
                drv2.click(50, 50, modifiers=["cmd", "command", "shift"])
        flag_evs = [
            (e["int_fields"][macos_backend.kCGKeyboardEventKeycode], e["flags"])
            for e in fw2.posted
            if e.get("type") == macos_backend.kCGEventFlagsChanged
        ]
        self.assertEqual(
            flag_evs,
            [
                (0x37, macos_backend.MAC_FLAG_CMD),
                (0x38, macos_backend.MAC_FLAG_CMD | macos_backend.MAC_FLAG_SHIFT),
                (0x38, macos_backend.MAC_FLAG_CMD),
                (0x37, 0),
            ],
        )

        # 3. drag() rejects invalid button and posts matching mouse-up in finally on mid-drag error
        drv3, fw3 = _make_stub_mac_input()
        with self.assertRaisesRegex(ValueError, "Unsupported button"):
            drv3.drag(10, 10, 90, 90, button="xbtn")
        self.assertEqual(fw3.posted, [])

        orig_post3 = fw3.CGEventPost

        def _fail_mid_drag(tap, ev):
            if fw3.events[ev].get("type") == macos_backend.kCGEventRightMouseDragged:
                raise RuntimeError("drag failed")
            return orig_post3(tap, ev)

        fw3.CGEventPost = _fail_mid_drag
        with mock.patch.object(macos_backend.time, "sleep", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "drag failed"):
                drv3.drag(10, 10, 90, 90, button="right", steps=4)
        mouse_types = [e["type"] for e in fw3.posted if e["kind"] == "mouse"]
        self.assertIn(macos_backend.kCGEventRightMouseDown, mouse_types)
        self.assertEqual(mouse_types[-1], macos_backend.kCGEventRightMouseUp)

        # 4. hotkey() posts KeyUp and releases pressed modifiers in finally when sleep between down/up raises
        drv4, fw4 = _make_stub_mac_input()
        with mock.patch.object(macos_backend.time, "sleep", side_effect=RuntimeError("sleep interrupted")):
            with self.assertRaisesRegex(RuntimeError, "sleep interrupted"):
                drv4.hotkey("cmd+shift+s")
        key_downs_ups = [(e["keycode"], e["down"]) for e in fw4.posted if e["kind"] == "key"]
        self.assertEqual(key_downs_ups, [(0x01, True), (0x01, False)])
        hk_flags = [
            (e["int_fields"][macos_backend.kCGKeyboardEventKeycode], e["flags"])
            for e in fw4.posted
            if e.get("type") == macos_backend.kCGEventFlagsChanged
        ]
        self.assertEqual(
            hk_flags,
            [
                (0x37, macos_backend.MAC_FLAG_CMD),
                (0x38, macos_backend.MAC_FLAG_CMD | macos_backend.MAC_FLAG_SHIFT),
                (0x38, macos_backend.MAC_FLAG_CMD),
                (0x37, 0),
            ],
        )

    def test_background_session_validation_and_finally_cleanup(self):
        bg, fw = _make_stub_mac_bg()

        # Invalid button/direction/hotkey fail fast BEFORE touching _require()
        with mock.patch.object(bg, "_require", side_effect=AssertionError("should not require on invalid arg")):
            with self.assertRaisesRegex(ValueError, "Unsupported button"):
                bg.click(120, 100, button="side")
            with self.assertRaisesRegex(ValueError, "Unsupported button"):
                bg.drag(120, 100, 200, 150, button="side")
            with self.assertRaisesRegex(ValueError, "Invalid scroll direction"):
                bg.scroll(direction="sideways", clicks=3, x=120, y=100)
            with self.assertRaisesRegex(ValueError, "Unknown macOS key"):
                bg.hotkey("cmd+bogus_key")
        self.assertEqual(fw.posted, [])

        # Valid scroll clamps clicks and posts to target PID
        bg.scroll(direction="up", clicks=500, x=150, y=120)
        scroll_evs = [e for e in fw.posted if e["kind"] == "scroll"]
        self.assertEqual(len(scroll_evs), 1)
        self.assertEqual((scroll_evs[0]["dy"], scroll_evs[0]["dx"], scroll_evs[0]["pid"]), (100, 0, 4321))

        # click() still posts MouseUp in finally if sleep fails after MouseDown
        bg2, fw2 = _make_stub_mac_bg()
        with mock.patch.object(macos_backend.time, "sleep", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                bg2.click(150, 120, button="middle")
        mtypes = [e["type"] for e in fw2.posted if e["kind"] == "mouse"]
        self.assertEqual(mtypes, [macos_backend.kCGEventOtherMouseDown, macos_backend.kCGEventOtherMouseUp])

        # drag() supports right/middle and posts matching MouseUp in finally on mid-drag error
        bg3, fw3 = _make_stub_mac_bg()
        orig_post_pid = fw3.CGEventPostToPid

        def _fail_bg_drag(pid, ev):
            if fw3.events[ev].get("type") == macos_backend.kCGEventOtherMouseDragged:
                raise RuntimeError("bg drag boom")
            return orig_post_pid(pid, ev)

        fw3.CGEventPostToPid = _fail_bg_drag
        with mock.patch.object(macos_backend.time, "sleep", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "bg drag boom"):
                bg3.drag(150, 120, 250, 220, button="middle", steps=3)
        bg_mtypes = [e["type"] for e in fw3.posted if e["kind"] == "mouse"]
        self.assertEqual(bg_mtypes[0], macos_backend.kCGEventOtherMouseDown)
        self.assertEqual(bg_mtypes[-1], macos_backend.kCGEventOtherMouseUp)


class TestMacWindowManager(unittest.TestCase):
    def test_state_caches_all_display_bounds_once_across_windows(self):
        raw_windows = [
            {"kCGWindowLayer": 0, "kCGWindowAlpha": 1.0, "kCGWindowNumber": 101, "kCGWindowOwnerPID": 11, "kCGWindowOwnerName": "Terminal", "kCGWindowName": "zsh", "kCGWindowBounds": (0, 0, 1440, 900)},
            {"kCGWindowLayer": 0, "kCGWindowAlpha": 1.0, "kCGWindowNumber": 102, "kCGWindowOwnerPID": 12, "kCGWindowOwnerName": "Safari", "kCGWindowName": "Docs", "kCGWindowBounds": (-1920, 0, 1920, 1080)},
            {"kCGWindowLayer": 0, "kCGWindowAlpha": 1.0, "kCGWindowNumber": 103, "kCGWindowOwnerPID": 13, "kCGWindowOwnerName": "Notes", "kCGWindowName": "Todo", "kCGWindowBounds": (100, 100, 600, 400)},
            {"kCGWindowLayer": 0, "kCGWindowAlpha": 1.0, "kCGWindowNumber": 104, "kCGWindowOwnerPID": 14, "kCGWindowOwnerName": "Finder", "kCGWindowName": "Desktop", "kCGWindowBounds": (-1500, 200, 800, 500)},
            {"kCGWindowLayer": 0, "kCGWindowAlpha": 1.0, "kCGWindowNumber": 105, "kCGWindowOwnerPID": 15, "kCGWindowOwnerName": "Code", "kCGWindowName": "main.py", "kCGWindowBounds": (50, 50, 900, 700)},
        ]

        class _FakeWinFW:
            def __init__(self) -> None:
                self.cf = self
                self.cg = self
                self.released: list[int] = []

            def frontmost_pid(self) -> int:
                return 12

            def CGEventCreate(self, src: Any) -> int:
                return 9001

            def CGEventGetLocation(self, ev: int) -> macos_backend.CGPoint:
                return macos_backend.CGPoint(320.0, 240.0)

            def CFRelease(self, ptr: int) -> None:
                self.released.append(int(ptr))

            def CGWindowListCopyWindowInfo(self, opts: int, wid: int) -> int:
                return 8001

            def CFArrayGetCount(self, arr: int) -> int:
                return len(raw_windows)

            def CFArrayGetValueAtIndex(self, arr: int, idx: int) -> int:
                return 1000 + int(idx)

            def cf_dict_get(self, d: int, key: str) -> Any:
                return raw_windows[int(d) - 1000].get(key)

            def cf_to_int(self, val: Any, default: int = 0) -> int:
                return int(val) if val is not None else default

            def cf_to_float(self, val: Any, default: float = 0.0) -> float:
                return float(val) if val is not None else default

            def cf_to_str(self, val: Any) -> str:
                return str(val) if val is not None else ""

            def CGRectMakeWithDictionaryRepresentation(self, bdict: Any, rect_ptr) -> bool:
                x, y, w, h = bdict
                rc = ctypes.cast(rect_ptr, ctypes.POINTER(macos_backend.CGRect)).contents
                rc.origin.x, rc.origin.y = float(x), float(y)
                rc.size.width, rc.size.height = float(w), float(h)
                return True

        fw = _FakeWinFW()
        wm = macos_backend.MacWindowManager.__new__(macos_backend.MacWindowManager)
        wm._fw = fw
        wm._saved_bounds = {}

        display_calls = 0

        def _fake_displays() -> list[tuple[int, int, int, int]]:
            nonlocal display_calls
            display_calls += 1
            return [(0, 0, 1440, 900), (-1920, 0, 1920, 1080)]

        wm.all_display_bounds = _fake_displays
        st = wm.state()

        # all_display_bounds() was queried ONCE for all 5 windows instead of 6+ times
        self.assertEqual(display_calls, 1)
        self.assertEqual(st["screen"], {"x": -1920, "y": 0, "w": 3360, "h": 1080})
        self.assertEqual(len(st["windows"]), 5)
        self.assertEqual(st["active"]["id"], "102")
        self.assertTrue(st["windows"][0]["fullscreen"])
        self.assertTrue(st["windows"][1]["fullscreen"])
        self.assertFalse(st["windows"][2]["fullscreen"])
        self.assertIn(8001, fw.released)

    def test_find_window_intersection_exact_precedence_and_offscreen(self):
        wins = [
            {"id": "10", "pid": 1, "app": "VSCode", "title": "Release Notes - VSCode", "x": 0, "y": 0, "w": 800, "h": 600},
            {"id": "11", "pid": 2, "app": "Chrome Helper", "title": "Notes - Draft", "x": 0, "y": 0, "w": 800, "h": 600},
            {"id": "12", "pid": 3, "app": "Chrome", "title": "Inbox - Gmail", "x": 0, "y": 0, "w": 800, "h": 600},
            {"id": "13", "pid": 3, "app": "Chrome", "title": "GitHub PR #8", "x": 0, "y": 0, "w": 800, "h": 600},
            {"id": "14", "pid": 4, "app": "Code", "title": "Notes", "x": 0, "y": 0, "w": 800, "h": 600},
            {"id": "15", "pid": 3, "app": "Chrome", "title": "Notes", "x": 0, "y": 0, "w": 800, "h": 600},
        ]
        wm = macos_backend.MacWindowManager.__new__(macos_backend.MacWindowManager)
        wm._saved_bounds = {}
        wm.window_info_by_id = lambda wid: next((w for w in wins if w["id"] == str(wid)), None)
        wm.state = lambda: {"windows": list(wins), "active": wins[0]}

        # Explicit window_id match, and missing window_id returns None (never falls through)
        self.assertEqual(wm.find_window(window_id="13")["id"], "13")
        self.assertIsNone(wm.find_window(window_id="999", app="Chrome"))
        self.assertIsNone(wm.find_window(window_id="999"))

        # Empty criteria returns None (never returns windows[0])
        self.assertIsNone(wm.find_window())

        # Intersection: app + title matches only windows satisfying both
        self.assertEqual(wm.find_window(app="Chrome", title="GitHub")["id"], "13")
        self.assertIsNone(wm.find_window(app="Chrome", title="Nonexistent"))

        # Exact match beats earlier substring match
        self.assertEqual(wm.find_window(app="Code")["id"], "14")
        self.assertEqual(wm.find_window(title="Notes")["id"], "14")
        self.assertEqual(wm.find_window(app="Chrome", title="Notes")["id"], "15")

        # Offscreen fallback also intersects app+title and prefers exact over substring
        offscreen = [
            {"kCGWindowLayer": 0, "kCGWindowNumber": 201, "kCGWindowOwnerPID": 20, "kCGWindowOwnerName": "Slack Helper", "kCGWindowName": "General - Slack", "kCGWindowBounds": (0, 0, 500, 400)},
            {"kCGWindowLayer": 0, "kCGWindowNumber": 202, "kCGWindowOwnerPID": 21, "kCGWindowOwnerName": "Slack", "kCGWindowName": "General", "kCGWindowBounds": (0, 0, 500, 400)},
        ]

        class _OffFW:
            def __init__(self) -> None:
                self.cf = self
                self.cg = self

            def CGWindowListCopyWindowInfo(self, opts: int, wid: int) -> int:
                return 7001

            def CFArrayGetCount(self, arr: int) -> int:
                return len(offscreen)

            def CFArrayGetValueAtIndex(self, arr: int, idx: int) -> int:
                return 2000 + int(idx)

            def cf_dict_get(self, d: int, key: str) -> Any:
                return offscreen[int(d) - 2000].get(key)

            def cf_to_int(self, val: Any, default: int = 0) -> int:
                return int(val) if val is not None else default

            def cf_to_str(self, val: Any) -> str:
                return str(val) if val is not None else ""

            def CGRectMakeWithDictionaryRepresentation(self, bdict: Any, rect_ptr) -> bool:
                x, y, w, h = bdict
                rc = ctypes.cast(rect_ptr, ctypes.POINTER(macos_backend.CGRect)).contents
                rc.origin.x, rc.origin.y = float(x), float(y)
                rc.size.width, rc.size.height = float(w), float(h)
                return True

            def CFRelease(self, ptr: int) -> None:
                pass

        wm._fw = _OffFW()
        found_off = wm.find_window(app="Slack", title="General", include_offscreen=True)
        self.assertIsNotNone(found_off)
        self.assertEqual(found_off["id"], "202")


if __name__ == "__main__":
    unittest.main()
