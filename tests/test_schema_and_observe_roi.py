"""Deterministic tests for desktop_observe window/area ROI cropping and --schema MCP export.

Runs headless across Linux, macOS, and Windows without requiring live displays,
Pillow, or native libtesseract libraries.
"""

from __future__ import annotations

import ctypes
import json
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import numpy as np

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import computer_use_mcp as mcp  # noqa: E402
import fast_ocr  # noqa: E402
from capture import Frame  # noqa: E402


class _MockWindows:
    backend = "mock-wm"

    def __init__(
        self,
        *,
        screen_rect: tuple[int, int, int, int] = (0, 0, 1920, 1080),
        windows: list[dict[str, Any]] | None = None,
    ) -> None:
        self._rect = screen_rect
        self._windows = list(windows) if windows is not None else [
            {
                "id": "w-firefox",
                "app": "firefox",
                "title": "Home - Mozilla Firefox",
                "x": 0,
                "y": 0,
                "w": 1200,
                "h": 800,
                "active": True,
                "minimized": False,
                "fullscreen": False,
            },
            {
                "id": "w-kate",
                "app": "kate",
                "title": "notes.md",
                "x": 300,
                "y": 180,
                "w": 600,
                "h": 400,
                "active": False,
                "minimized": False,
                "fullscreen": False,
            },
            {
                "id": "w-zero",
                "app": "minimized-app",
                "title": "Hidden",
                "x": 0,
                "y": 0,
                "w": 0,
                "h": 0,
                "active": False,
                "minimized": True,
                "fullscreen": False,
            },
        ]

    def screen_size(self) -> tuple[int, int]:
        return self._rect[2], self._rect[3]

    def virtual_bounds(self) -> tuple[int, int, int, int]:
        return self._rect

    def cursor_pos(self) -> tuple[int, int]:
        return self._rect[0] + 100, self._rect[1] + 100

    def state(self) -> dict[str, Any]:
        active = next((w for w in self._windows if w.get("active")), None)
        return {
            "screen": {"x": self._rect[0], "y": self._rect[1], "w": self._rect[2], "h": self._rect[3]},
            "cursor": {"x": self._rect[0] + 100, "y": self._rect[1] + 100},
            "active": active,
            "windows": list(self._windows),
        }

    def find_window(self, *, window_id=None, app=None, title=None) -> dict[str, Any] | None:
        if window_id is not None:
            for w in self._windows:
                if str(w["id"]) == str(window_id):
                    return dict(w)
            return None
        for w in self._windows:
            if app and str(app).lower() not in w["app"].lower():
                continue
            if title and str(title).lower() not in w["title"].lower():
                continue
            if app or title:
                return dict(w)
        return None

    def control(self, action: str, **kw: Any) -> dict[str, Any]:
        return {"action": action, **kw}

    def launch(self, cmd: Any, **kw: Any) -> dict[str, Any]:
        return {"pid": 1234, "command": cmd}


class _FullScreenCapture:
    """Mock capture that always returns a full-screen frame so ROI cropping via crop_frame_logical is exercised."""

    backend = "mock-cap"

    def __init__(self, frame: Frame) -> None:
        self._frame = frame
        self.calls: list[dict[str, Any]] = []
        self.encoded_frames: list[Frame] = []

    def capture(self, **kw: Any) -> Frame:
        self.calls.append(dict(kw))
        return self._frame

    def encode(self, frame: Frame, **kw: Any) -> dict[str, Any]:
        self.encoded_frames.append(frame)
        return {
            "data_b64": "/9j/2Q==",
            "mime_type": "image/jpeg",
            "image_w": frame.logical_width,
            "image_h": frame.logical_height,
            "bytes": 4,
            "capture_ms": frame.capture_ms,
            "encode_ms": 0.1,
            "total_ms": 0.2,
        }

    def diff_from_last(self, frame: Frame, **kw: Any) -> dict[str, Any]:
        return {"changed_pct": 0.0, "changed_bbox": None}

    def diff_frames(self, a: Frame, b: Frame, **kw: Any) -> dict[str, Any]:
        return {"changed_pct": 0.0, "changed_bbox": None}

    def close(self) -> None:
        pass


class _RecordingA11y:
    available = True

    def __init__(self) -> None:
        self._ref_map: dict[int, Any] = {}
        self.snapshot_calls: list[dict[str, Any]] = []

    def snapshot(self, **kw: Any) -> dict[str, Any]:
        self.snapshot_calls.append(dict(kw))
        return {"elements": [], "is_diff": False, "formatted": "(none)", "elapsed_ms": 0.1}

    def close(self) -> None:
        pass


class _FakeClipboard:
    backend = "mock-clip"

    def get_text(self) -> str:
        return "sample"

    def set_text(self, s: str) -> None:
        pass


class _RecordingInput:
    backend = "mock-input"
    layout = "us"

    def __init__(self) -> None:
        self.clicks: list[tuple[int | None, int | None, str, int]] = []

    def move(self, x: int, y: int) -> None:
        pass

    def click(self, x=None, y=None, button: str = "left", count: int = 1, modifiers=None) -> tuple[int, int]:
        self.clicks.append((x, y, button, count))
        return (x or 0, y or 0)

    def hotkey(self, keys: Any, count: int = 1) -> None:
        pass

    def type_keys(self, text: str, key_delay_ms: int = 0) -> None:
        pass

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


class _FakeBackground:
    active = False

    def __init__(self) -> None:
        self.capture_calls: list[dict[str, Any]] = []

    def status(self) -> dict[str, Any]:
        return {"backend": "mock-bg", "active": self.active}

    def capture(self, **kw: Any) -> Frame:
        self.capture_calls.append(dict(kw))
        area = kw.get("area") or (0, 0, 320, 200)
        return Frame(
            rgba=np.full((area[3], area[2], 4), 40, dtype=np.uint8),
            origin_x=area[0],
            origin_y=area[1],
            width=area[2],
            height=area[3],
            scale=1.0,
            backend="mock-bg",
            capture_ms=0.1,
        )

    def stop(self) -> dict[str, Any]:
        self.active = False
        return self.status()


class _FakeLibTesseract:
    """Minimal libtesseract ctypes mock that returns deterministic TSV rows for _scan_green_inprocess."""

    def __init__(self, tsv_rows: list[tuple[int, int, int, int, float, str]]) -> None:
        self._tsv_rows = tsv_rows
        self._bufs: list[ctypes.Array[ctypes.c_char]] = []
        self.seen_sizes: list[tuple[int, int]] = []

    def TessBaseAPISetImage(self, api: int, data: int, w: int, h: int, bpp: int, stride: int) -> None:
        self.seen_sizes.append((w, h))

    def TessBaseAPISetSourceResolution(self, api: int, dpi: int) -> None:
        pass

    def TessBaseAPIGetTsvText(self, api: int, page: int) -> int:
        lines = ["level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"]
        for i, (x, y, w, h, conf, word) in enumerate(self._tsv_rows, start=1):
            lines.append(f"5\t1\t1\t1\t1\t{i}\t{x}\t{y}\t{w}\t{h}\t{conf:.1f}\t{word}")
        raw = ("\n".join(lines) + "\n").encode("utf-8")
        buf = ctypes.create_string_buffer(raw)
        self._bufs.append(buf)
        return ctypes.addressof(buf)

    def TessDeleteText(self, ptr: int) -> None:
        pass


def _make_mock_real_ocr(tsv_rows: list[tuple[int, int, int, int, float, str]]) -> tuple[fast_ocr.FastOCR, _FakeLibTesseract]:
    """Build a real FastOCR instance wired to _FakeLibTesseract so real _scan_green_inprocess math runs."""
    ocr = fast_ocr.FastOCR(workers=1)
    fake_lib = _FakeLibTesseract(tsv_rows)
    ocr._init_done = True
    ocr._available = True
    ocr._lib = fake_lib
    ocr._apis = [1]
    ocr._pool = mock.MagicMock()
    return ocr, fake_lib


def _make_nonblank_rgba(width: int, height: int) -> np.ndarray:
    """Create a non-blank RGBA image (dark strokes on light bg) so FastOCR does not skip blank strips."""
    rgba = np.full((height, width, 4), 240, dtype=np.uint8)
    rgba[10 : max(20, height - 10) : 4, 10 : max(20, width - 10) : 4, :3] = 20
    rgba[:, :, 3] = 255
    return rgba


def _build_engine(
    *,
    frame: Frame | None = None,
    screen_rect: tuple[int, int, int, int] = (0, 0, 1920, 1080),
    windows: list[dict[str, Any]] | None = None,
    ocr: Any = None,
) -> tuple[mcp.DesktopEngine, _MockWindows, _FullScreenCapture, _RecordingA11y, _RecordingInput, _FakeBackground]:
    if frame is None:
        frame = Frame(
            rgba=_make_nonblank_rgba(screen_rect[2], screen_rect[3]),
            origin_x=screen_rect[0],
            origin_y=screen_rect[1],
            width=screen_rect[2],
            height=screen_rect[3],
            scale=1.0,
            backend="mock-cap",
            capture_ms=0.2,
        )
    wm = _MockWindows(screen_rect=screen_rect, windows=windows)
    cap = _FullScreenCapture(frame)
    ax = _RecordingA11y()
    inp = _RecordingInput()
    bg = _FakeBackground()
    if ocr is None:
        ocr, _ = _make_mock_real_ocr([])
    eng = mcp.DesktopEngine(
        bus=False,
        windows=wm,
        capture=cap,
        a11y=ax,
        clipboard=_FakeClipboard(),
        input_driver=inp,
        overlay=_FakeOverlay(),
        background=bg,
        ocr=ocr,
    )
    return eng, wm, cap, ax, inp, bg


class TestObserveROIAndWindowScoping(unittest.TestCase):
    def test_area_roi_negative_origin_hidpi_translates_ocr_coords_to_full_screen(self) -> None:
        # Left monitor at (-1920, -200), logical 1920x1080, 2x HiDPI => physical 3840x2160
        hi_frame = Frame(
            rgba=_make_nonblank_rgba(3840, 2160),
            origin_x=-1920,
            origin_y=-200,
            width=3840,
            height=2160,
            scale=2.0,
            backend="mock-hidpi",
            capture_ms=0.3,
        )
        # In the cropped 400x200 logical ROI (800x400 physical at 2x):
        # "Save" at physical (100, 60, 80, 32) -> logical offset (+50, +30, 40x16)
        # "Changes" at physical (196, 60, 120, 32) -> logical offset (+98, +30, 60x16)
        ocr, fake_lib = _make_mock_real_ocr([
            (100, 60, 80, 32, 95.0, "Save"),
            (196, 60, 120, 32, 92.0, "Changes"),
        ])
        eng, _, _, _, inp, _ = _build_engine(
            frame=hi_frame,
            screen_rect=(-1920, -200, 1920, 1080),
            ocr=ocr,
        )

        # Works both with explicit scope="area" and implicit area alongside default scope="screen"
        for call_args in (
            {"mode": "ocr", "ocr_lines": True, "area": [-1600, -100, 400, 200]},
            {"mode": "ocr", "ocr_lines": True, "scope": "area", "area": [-1600, -100, 400, 200]},
        ):
            ocr.clear_cache()
            fake_lib.seen_sizes.clear()
            blocks = eng.tool_observe(call_args)
            txt = blocks[0]["text"]
            self.assertIn("ROI: [-1600,-100,400x200]", txt)
            # FastOCR must have scanned ONLY the cropped 800x400 physical ROI (not full 3840x2160!)
            self.assertEqual(fake_lib.seen_sizes, [(800, 400)])

            # Parse OCR_LINES JSON and verify exact full logical screen coordinates:
            # Save: x=-1600+50=-1550, y=-100+30=-70, w=40, h=16
            # Changes: x=-1600+98=-1502, y=-70, w=60, h=16
            # Union bbox: [-1550, -70, 108, 16], center: [-1496, -62]
            ocr_lines_line = next(ln for ln in txt.splitlines() if ln.startswith("OCR_LINES ("))
            payload = json.loads(ocr_lines_line.split(": ", 1)[1])
            self.assertEqual(len(payload), 1)
            self.assertEqual(payload[0]["text"], "Save Changes")
            self.assertEqual(payload[0]["bbox"], [-1550, -70, 108, 16])
            self.assertEqual(payload[0]["center"], [-1496, -62])
            self.assertIn('[-1496,-62] "Save Changes"', txt)

        # Feed returned full-screen center directly into desktop_act(click)
        cx, cy = payload[0]["center"]
        eng.tool_act({
            "observe": "none",
            "settle": "none",
            "fast": True,
            "steps": [{"op": "click", "x": cx, "y": cy}],
        })
        self.assertEqual(inp.clicks[-1][:2], (-1496, -62))

    def test_scope_window_crops_target_window_routes_a11y_and_supports_sub_area(self) -> None:
        # Target window w-kate is at (300, 180, 600, 400) while w-firefox is active
        ocr, fake_lib = _make_mock_real_ocr([
            (40, 50, 60, 20, 96.0, "Export"),
        ])
        eng, _, _, ax, _, _ = _build_engine(ocr=ocr)

        blocks = eng.tool_observe({
            "mode": "hybrid",
            "scope": "window",
            "app": "kate",
            "ocr_lines": True,
            "screenshot": False,
        })
        txt = blocks[0]["text"]
        self.assertIn("ROI: [300,180,600x400] | TARGET_WINDOW: kate 'notes.md' (id=w-kate)", txt)
        # FastOCR scanned the cropped 600x400 window frame
        self.assertEqual(fake_lib.seen_sizes, [(600, 400)])
        # A11y targeted kate (not the active firefox window)
        self.assertEqual(len(ax.snapshot_calls), 1)
        self.assertEqual(ax.snapshot_calls[0]["app_hint"], "kate")
        self.assertEqual(ax.snapshot_calls[0]["window_id"], "w-kate")
        # Full-screen logical coords: x=300+40=340, y=180+50=230, w=60, h=20 -> center=(370, 240)
        self.assertIn('[370,240] "Export"', txt)

        # Combine scope="window" + sub-area inside the window
        ocr.clear_cache()
        fake_lib.seen_sizes.clear()
        blocks_sub = eng.tool_observe({
            "mode": "ocr",
            "scope": "window",
            "window_id": "w-kate",
            "area": [350, 220, 200, 120],
        })
        txt_sub = blocks_sub[0]["text"]
        self.assertIn("ROI: [350,220,200x120] | TARGET_WINDOW: kate 'notes.md' (id=w-kate)", txt_sub)
        self.assertEqual(fake_lib.seen_sizes, [(200, 120)])
        # Word at local (40, 50, 60, 20) inside sub-area origin (350, 220) -> center (420, 280)
        self.assertIn('[420,280] "Export"', txt_sub)

    def test_observe_roi_validation_errors_and_vision_background_support(self) -> None:
        eng, _, cap, _, _, bg = _build_engine()

        # Malformed area inputs rejected cleanly
        for bad_args in (
            {"mode": "ocr", "scope": "area"},
            {"mode": "ocr", "area": [1, 2, 3]},
            {"mode": "ocr", "area": [0, 0, 0, 100]},
            {"mode": "ocr", "area": [0, 0, 100, -10]},
            {"mode": "ocr", "area": ["bad", 0, 10, 10]},
            {"mode": "ocr", "area": [True, 0, 10, 10]},
            {"mode": "ocr", "area": [0, None, 10, 10]},
            {"mode": "ocr", "area": "10,20,30,40"},
            {"mode": "ocr", "scope": "monitor"},
            {"mode": "ocr", "area": [5000, 5000, 100, 100]},  # disjoint from 1920x1080 frame
        ):
            with self.assertRaises(ValueError, msg=f"Expected ValueError for {bad_args}"):
                eng.tool_observe(bad_args)

        # Missing or degenerate window targets for scope="window"
        with self.assertRaisesRegex(ValueError, "Target window not found"):
            eng.tool_observe({"mode": "ocr", "scope": "window", "app": "does-not-exist"})
        with self.assertRaisesRegex(ValueError, "Target window not found"):
            eng.tool_observe({"mode": "ocr", "scope": "window"})
        with self.assertRaisesRegex(ValueError, "degenerate bounds"):
            eng.tool_observe({"mode": "ocr", "scope": "window", "app": "minimized-app"})

        # Vision mode with area encodes cropped frame and sets grid_scope=last_image
        v_blocks = eng.tool_observe({"mode": "vision", "area": [100, 120, 300, 200], "grid": True})
        self.assertEqual(len(v_blocks), 2)
        self.assertIn("ROI: [100,120,300x200]", v_blocks[0]["text"])
        self.assertIn("grid_scope=last_image", v_blocks[0]["text"])
        self.assertEqual(cap.encoded_frames[-1].logical_width, 300)
        self.assertEqual(cap.encoded_frames[-1].logical_height, 200)
        self.assertEqual((cap.encoded_frames[-1].origin_x, cap.encoded_frames[-1].origin_y), (100, 120))

        # Background mode forwards area cleanly
        bg_blocks = eng.tool_observe({"background": True, "area": [10, 20, 100, 80]})
        self.assertEqual(len(bg_blocks), 2)
        self.assertEqual(bg.capture_calls[-1]["area"], (10, 20, 100, 80))


class TestMCPSchemaExportAndContract(unittest.TestCase):
    _VALID_JSON_TYPES = frozenset({"object", "array", "string", "integer", "number", "boolean", "null"})

    def _assert_valid_property_schema(self, prop_name: str, schema: Any, tool_name: str) -> None:
        self.assertIsInstance(schema, dict, msg=f"{tool_name}.{prop_name} schema must be a dict")
        if "oneOf" in schema:
            self.assertIsInstance(schema["oneOf"], list)
            self.assertGreater(len(schema["oneOf"]), 0)
            for idx, sub in enumerate(schema["oneOf"]):
                self._assert_valid_property_schema(f"{prop_name}.oneOf[{idx}]", sub, tool_name)
            return
        self.assertIn("type", schema, msg=f"{tool_name}.{prop_name} missing 'type'")
        ptype = schema["type"]
        self.assertIn(ptype, self._VALID_JSON_TYPES, msg=f"{tool_name}.{prop_name} invalid type {ptype!r}")
        if ptype == "array":
            self.assertIn("items", schema, msg=f"{tool_name}.{prop_name} array missing 'items'")
            self._assert_valid_property_schema(f"{prop_name}[]", schema["items"], tool_name)
        if "enum" in schema:
            self.assertIsInstance(schema["enum"], list)
            self.assertGreater(len(schema["enum"]), 0)
            if ptype == "string":
                self.assertTrue(all(isinstance(v, str) for v in schema["enum"]))
            if "default" in schema:
                self.assertIn(schema["default"], schema["enum"], msg=f"{tool_name}.{prop_name} default not in enum")
        if "default" in schema:
            dval = schema["default"]
            if ptype == "boolean":
                self.assertIsInstance(dval, bool, msg=f"{tool_name}.{prop_name}")
            elif ptype == "integer":
                self.assertTrue(isinstance(dval, int) and not isinstance(dval, bool), msg=f"{tool_name}.{prop_name}")
            elif ptype == "string":
                self.assertIsInstance(dval, str, msg=f"{tool_name}.{prop_name}")

    def test_all_tools_have_valid_json_schema_and_dispatch_cleanly(self) -> None:
        eng, _, _, _, _, _ = _build_engine()
        srv = mcp.MCPServer(engine=eng)

        self.assertGreater(len(mcp.TOOLS), 0)
        tool_names = [t["name"] for t in mcp.TOOLS]
        self.assertEqual(len(tool_names), len(set(tool_names)), msg="Duplicate tool names in TOOLS")
        self.assertEqual(set(tool_names), set(srv.handlers.keys()))

        for tool in mcp.TOOLS:
            name = tool["name"]
            self.assertIsInstance(name, str)
            self.assertTrue(name.strip())
            desc = tool.get("description")
            self.assertIsInstance(desc, str)
            self.assertGreater(len(desc.strip()), 10, msg=f"{name} description too short")

            schema = tool.get("inputSchema")
            self.assertIsInstance(schema, dict, msg=f"{name} missing inputSchema")
            self.assertEqual(schema.get("type"), "object", msg=f"{name} inputSchema.type must be 'object'")
            props = schema.get("properties")
            self.assertIsInstance(props, dict, msg=f"{name} inputSchema.properties must be a dict")

            if "required" in schema:
                req = schema["required"]
                self.assertIsInstance(req, list)
                self.assertEqual(len(req), len(set(req)))
                for rkey in req:
                    self.assertIn(rkey, props, msg=f"{name} required key {rkey!r} not in properties")

            for pname, pschema in props.items():
                self._assert_valid_property_schema(pname, pschema, name)

        # Verify every declared tool dispatches cleanly via MCP JSON-RPC tools/call
        smoke_args: dict[str, dict[str, Any]] = {
            "desktop_observe": {"mode": "windows"},
            "desktop_act": {"dry_run": True, "steps": [{"op": "wait", "ms": 0}]},
            "desktop_screenshot": {"scope": "area", "area": [0, 0, 100, 100], "diff_from_last": False},
            "desktop_windows": {"action": "list"},
            "desktop_background": {"action": "status"},
            "desktop_clipboard": {"action": "get"},
            "desktop_status": {},
        }
        self.assertEqual(set(smoke_args.keys()), set(tool_names))
        for idx, (tname, targs) in enumerate(smoke_args.items(), start=1):
            resp = srv.handle_request({
                "jsonrpc": "2.0",
                "id": idx,
                "method": "tools/call",
                "params": {"name": tname, "arguments": targs},
            })
            assert resp is not None
            self.assertIn("result", resp, msg=f"{tname} returned error envelope: {resp}")
            self.assertFalse(resp["result"]["isError"], msg=f"{tname} returned isError=True: {resp['result']}")
            self.assertGreater(len(resp["result"]["content"]), 0)

    def test_cli_schema_matches_tools_list_1_to_1_and_exposes_roi_fields(self) -> None:
        eng, _, _, _, _, _ = _build_engine()
        srv = mcp.MCPServer(engine=eng)
        r_list = srv.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert r_list is not None
        live_tools = r_list["result"]["tools"]

        # Python API helper returns exact match and deep copy (cannot mutate global TOOLS)
        exported = mcp.export_mcp_schema()
        self.assertEqual(exported["server"], mcp.SERVER_NAME)
        self.assertEqual(exported["version"], mcp.SERVER_VERSION)
        self.assertEqual(exported["protocol_version"], mcp.PROTOCOL_VERSION)
        self.assertEqual(exported["tool_count"], len(live_tools))
        self.assertEqual(exported["tools"], live_tools)
        exported["tools"][0]["name"] = "mutated"
        self.assertEqual(mcp.TOOLS[0]["name"], "desktop_observe")

        # CLI --schema and --schema --json match tools/list 1:1 without booting desktop backends
        script = str(SCRIPTS / "computer_use_mcp.py")
        for argv in ([sys.executable, script, "--schema"], [sys.executable, script, "--schema", "--json"]):
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=15)
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            cli_payload = json.loads(proc.stdout)
            self.assertEqual(cli_payload["server"], mcp.SERVER_NAME)
            self.assertEqual(cli_payload["version"], mcp.SERVER_VERSION)
            self.assertEqual(cli_payload["protocol_version"], mcp.PROTOCOL_VERSION)
            self.assertEqual(cli_payload["tool_count"], len(live_tools))
            self.assertEqual(cli_payload["tools"], live_tools)

        # Confirm desktop_observe schema exposes the new ROI/window fields
        obs_schema = next(t for t in cli_payload["tools"] if t["name"] == "desktop_observe")["inputSchema"]["properties"]
        self.assertEqual(obs_schema["scope"]["enum"], ["screen", "active", "window", "area"])
        for field in ("area", "window_id", "app", "title", "ocr_lines"):
            self.assertIn(field, obs_schema)


if __name__ == "__main__":
    unittest.main()
