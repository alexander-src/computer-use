"""Unit tests for Linux Wayland/X11 window-attach background mode and --print-config CLI."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from unittest import mock

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = os.path.join(REPO_DIR, "scripts")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import computer_use_mcp as mcp  # noqa: E402
import doctor  # noqa: E402
import linux_bg  # noqa: E402


class _FakeWlLib:
    def __init__(self) -> None:
        self.events: list[tuple] = []
        self.closed = 0

    def agcu_wl_open(self, layout, out_name, tl_id, prefer_tl):
        self.events.append(("open", layout.decode(), out_name.decode(), tl_id.decode(), int(prefer_tl)))
        return 0xCAFE

    def agcu_wl_close(self, ctx):
        self.closed += 1
        self.events.append(("close", ctx))

    def agcu_wl_seat_name(self, ctx):
        return b"seat-agcu-1"

    def agcu_wl_move(self, ctx, ox, oy, ew, eh):
        self.events.append(("move", int(ox), int(oy), int(ew), int(eh)))

    def agcu_wl_button(self, ctx, btn, state):
        self.events.append(("button", int(btn), int(state)))

    def agcu_wl_scroll(self, ctx, axis, val):
        self.events.append(("scroll", int(axis), int(val)))

    def agcu_wl_key(self, ctx, kc, state):
        self.events.append(("key", int(kc), int(state)))

    def agcu_wl_lookup_keysym(self, ctx, name, kc_ptr, mod_ptr):
        kc_ptr._obj.value = 29
        mod_ptr._obj.value = 0
        return 0


class TestLinuxWaylandAndX11Attach(unittest.TestCase):
    def _sway_tree(self, *, visible: bool, output: str = "DP-1", ws: str = "2") -> dict:
        return {
            "type": "root",
            "nodes": [
                {
                    "type": "output",
                    "name": output,
                    "rect": {"x": 0, "y": 0, "width": 1920, "height": 1080},
                    "nodes": [
                        {
                            "type": "workspace",
                            "name": ws,
                            "nodes": [
                                {
                                    "type": "con",
                                    "id": 777,
                                    "pid": 4242,
                                    "app_id": "org.kde.kate",
                                    "name": "notes.md - Kate",
                                    "focused": False,
                                    "visible": visible,
                                    "rect": {"x": 100, "y": 50, "width": 900, "height": 600},
                                    "foreign_toplevel_identifier": "tl-777",
                                    "border": "pixel",
                                    "current_border_width": 2,
                                    "nodes": [],
                                    "floating_nodes": [],
                                }
                            ],
                            "floating_nodes": [],
                        }
                    ],
                    "floating_nodes": [],
                }
            ],
            "floating_nodes": [],
        }

    def test_sway_hybrid_inplace_attach_input_and_stop(self) -> None:
        bg = linux_bg.LinuxBackgroundSession()
        wl = _FakeWlLib()
        sway_cmds: list[list[str]] = []

        def _fake_check_output(cmd, **kwargs):
            if cmd == ["swaymsg", "-t", "get_tree"]:
                return json.dumps(self._sway_tree(visible=True))
            if cmd == ["swaymsg", "-t", "get_seats"]:
                return json.dumps([{"name": "seat-agcu-1", "focus": 777}])
            raise AssertionError(f"unexpected check_output: {cmd}")

        def _fake_run(cmd, **kwargs):
            sway_cmds.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        with (
            mock.patch.dict(os.environ, {"SWAYSOCK": "/tmp/sway-test.sock"}, clear=False),
            mock.patch.object(linux_bg.shutil, "which", side_effect=lambda n: "/usr/bin/swaymsg" if n == "swaymsg" else None),
            mock.patch.object(linux_bg, "_load_wl_native_lib", return_value=wl),
            mock.patch.object(linux_bg, "detect_keyboard_layout", return_value="us"),
            mock.patch.object(linux_bg.subprocess, "check_output", side_effect=_fake_check_output),
            mock.patch.object(linux_bg.subprocess, "run", side_effect=_fake_run),
            mock.patch.object(linux_bg.time, "sleep", return_value=None),
        ):
            st = bg.attach(app="kate")
            self.assertTrue(st["active"])
            self.assertEqual(st["backend"], "sway-inplace+transient-seat")
            self.assertEqual(st["placement"], "in-place")
            self.assertEqual(st["seat"], "seat-agcu-1")
            self.assertEqual(bg.window_rect(), (0, 0, 900, 600))

            # Window-local (20, 30) translates into DP-1 output coords (120, 80)
            pos = bg.click(20, 30, button="left", modifiers=["ctrl"])
            self.assertEqual(pos, (20, 30))
            self.assertIn(("move", 120, 80, 1920, 1080), wl.events)
            self.assertIn(("key", 29, 1), wl.events)
            self.assertIn(("key", 29, 0), wl.events)
            self.assertIn(("button", 272, 1), wl.events)
            self.assertIn(("button", 272, 0), wl.events)

            bg.scroll(direction="down", clicks=3, x=40, y=50)
            self.assertIn(("scroll", 0, 3), wl.events)

            stopped = bg.stop()
            self.assertFalse(stopped["active"])
            self.assertEqual(wl.closed, 1)

    def test_sway_occluded_transitions_to_headless_and_proxy(self) -> None:
        bg = linux_bg.LinuxBackgroundSession()
        wl = _FakeWlLib()
        sway_runs: list[str] = []
        proxy_proc = mock.MagicMock()
        proxy_proc.poll.return_value = None

        tree_state = {"visible": False, "output": "DP-1", "ws": "2"}

        def _fake_check_output(cmd, **kwargs):
            if cmd == ["swaymsg", "-t", "get_tree"]:
                return json.dumps(self._sway_tree(**tree_state))
            if cmd == ["swaymsg", "-t", "get_outputs"]:
                return json.dumps([{"name": "HEADLESS-1", "current_workspace": "9"}])
            if cmd == ["swaymsg", "-t", "get_seats"]:
                return json.dumps([{"name": "seat-agcu-1", "focus": 777}])
            raise AssertionError(f"unexpected check_output: {cmd}")

        def _fake_run(cmd, **kwargs):
            joined = " ".join(cmd)
            sway_runs.append(joined)
            if "move container to workspace" in joined and "__agcu_bg_" in joined:
                tree_state["output"] = "HEADLESS-1"
                tree_state["ws"] = f"__agcu_bg_{os.getpid()}"
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        with (
            mock.patch.dict(os.environ, {"SWAYSOCK": "/tmp/sway-test.sock"}, clear=False),
            mock.patch.object(linux_bg.shutil, "which", side_effect=lambda n: "/usr/bin/swaymsg" if n == "swaymsg" else None),
            mock.patch.object(linux_bg, "_load_wl_native_lib", return_value=wl),
            mock.patch.object(linux_bg, "detect_keyboard_layout", return_value="us"),
            mock.patch.object(linux_bg.subprocess, "check_output", side_effect=_fake_check_output),
            mock.patch.object(linux_bg.subprocess, "run", side_effect=_fake_run),
            mock.patch.object(linux_bg.subprocess, "Popen", return_value=proxy_proc),
            mock.patch.object(linux_bg.time, "sleep", return_value=None),
        ):
            st = bg.attach(app="kate", width=1600, height=900)
            self.assertTrue(st["active"])
            self.assertEqual(st["placement"], "headless+proxy-tab")
            self.assertEqual(st["headless_output"], "HEADLESS-1")
            self.assertTrue(st["proxy_alive"])
            self.assertEqual(st["size"], [1600, 900])

            bg.stop()
            proxy_proc.terminate.assert_called_once()
            self.assertTrue(any("output HEADLESS-1 unplug" in c for c in sway_runs))

    def test_load_wl_native_lib_graceful_fallback_on_compile_failure(self) -> None:
        with (
            mock.patch.object(linux_bg.os.path, "exists", side_effect=lambda p: not str(p).endswith("libagcu_wl.so")),
            mock.patch.object(linux_bg.os.path, "isdir", return_value=True),
            mock.patch.object(linux_bg.shutil, "which", return_value="/usr/bin/gcc"),
            mock.patch.object(linux_bg.subprocess, "run", side_effect=subprocess.CalledProcessError(1, "gcc")),
        ):
            self.assertIsNone(linux_bg._load_wl_native_lib())

    def test_x11_window_attach_and_input(self) -> None:
        fake_wm = mock.MagicMock()
        fake_wm.find_window.return_value = {"id": "0x02a00007", "app": "xterm", "title": "Terminal"}
        bg = linux_bg.LinuxBackgroundSession(win_mgr=fake_wm)
        sent: list[int] = []

        class _FakeHostX11:
            @staticmethod
            def XGetWindowAttributes(dpy, wid, wa_ptr):
                wa_ptr._obj.x = 10
                wa_ptr._obj.y = 20
                wa_ptr._obj.width = 800
                wa_ptr._obj.height = 500
                return 1

            @staticmethod
            def XTranslateCoordinates(dpy, src, dst, x, y, rx, ry, child):
                child._obj.value = 0
                return 1

            @staticmethod
            def XDefaultRootWindow(dpy):
                return 1

            @staticmethod
            def XSendEvent(dpy, tgt, prop, mask, ev_ptr):
                sent.append(int(ev_ptr._obj.type))
                return 1

            @staticmethod
            def XFlush(dpy):
                return 1

            @staticmethod
            def XCloseDisplay(dpy):
                return 0

        with (
            mock.patch.dict(os.environ, {"DISPLAY": ":0"}, clear=False),
            mock.patch.object(bg, "_is_sway", return_value=False),
            mock.patch.object(bg, "_ensure_host_x11", return_value=(_FakeHostX11(), 999)),
        ):
            st = bg.attach(app="xterm")
            self.assertTrue(st["active"])
            self.assertEqual(st["backend"], "x11-xgetimage+xsendevent")
            self.assertEqual(st["window_id"], "0x2a00007")
            self.assertEqual(bg.window_rect(), (10, 20, 800, 500))
            bg.click(50, 60)
            self.assertIn(4, sent)  # ButtonPress
            self.assertIn(5, sent)  # ButtonRelease
            bg.stop()
            self.assertFalse(bg.active)


class TestPrintConfigAndDoctorWayland(unittest.TestCase):
    def test_build_and_print_config_all_clients(self) -> None:
        for client in mcp.VALID_CONFIG_CLIENTS:
            payload = mcp.build_client_config(
                client,
                python_exe="/usr/bin/python3",
                server_script="/opt/computer-use/scripts/computer_use_mcp.py",
                platform_name="linux",
            )
            self.assertEqual(payload["client"], client)
            self.assertEqual(payload["version"], mcp.SERVER_VERSION)
            srv = payload["config"]["mcpServers"]["computer-use"]
            self.assertEqual(srv["command"], "/usr/bin/python3")
            self.assertEqual(srv["env"]["OMP_THREAD_LIMIT"], "1")

        gem = mcp.build_client_config("gemini", platform_name="linux")
        self.assertIn("gemini mcp add -s user computer-use", gem["cli_command"])
        gem_win = mcp.build_client_config("gemini", platform_name="win32")
        self.assertIn("computer-use-mcp.cmd", gem_win["cli_command"])

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = mcp.run_print_config("gemini", as_json=True)
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["client"], "gemini")

        buf_txt = io.StringIO()
        with redirect_stdout(buf_txt):
            rc_txt = mcp.run_print_config("gemini", as_json=False)
        self.assertEqual(rc_txt, 0)
        self.assertIn("gemini mcp add -s user computer-use", buf_txt.getvalue())

        with self.assertRaisesRegex(ValueError, "Unsupported client"):
            mcp.build_client_config("unknown-client")

    def test_cli_print_config_subprocess(self) -> None:
        out = subprocess.check_output(
            [sys.executable, os.path.join(SCRIPTS_DIR, "computer_use_mcp.py"), "--print-config", "gemini", "--json"],
            text=True,
        )
        data = json.loads(out)
        self.assertEqual(data["client"], "gemini")
        self.assertEqual(data["server"], "computer-use")
        self.assertIn("gemini mcp add -s user computer-use", data["cli_command"])

    def test_doctor_reports_sway_wayland_bg_when_swaysock_set(self) -> None:
        rep_ready = doctor.collect_doctor_report(
            platform_name="linux",
            python_version=(3, 12, 4),
            env={"WAYLAND_DISPLAY": "wayland-1", "SWAYSOCK": "/run/user/1000/sway.sock"},
            find_spec=lambda name: object(),
            get_module_version=lambda name: "2.0.0",
            which=lambda cmd: f"/usr/bin/{cmd}",
            find_library=lambda lib: f"lib{lib}.so",
            path_exists=lambda p: True,
            is_file=lambda p: True,
            is_dir=lambda p: True,
            is_symlink=lambda p: False,
            access=lambda p, m: True,
            check_gi_atspi=lambda: True,
            plugin_root="/opt/computer-use",
        )
        by_id = {c["id"]: c for c in rep_ready["checks"]}
        self.assertIn("linux_wayland_bg", by_id)
        self.assertEqual(by_id["linux_wayland_bg"]["status"], "pass")

        rep_missing = doctor.collect_doctor_report(
            platform_name="linux",
            python_version=(3, 12, 4),
            env={"WAYLAND_DISPLAY": "wayland-1", "SWAYSOCK": "/run/user/1000/sway.sock"},
            find_spec=lambda name: object() if name in ("numpy", "ctypes") else None,
            get_module_version=lambda name: "2.0.0" if name == "numpy" else None,
            which=lambda cmd: None,
            find_library=lambda lib: None,
            path_exists=lambda p: False,
            is_file=lambda p: False,
            is_dir=lambda p: False,
            is_symlink=lambda p: False,
            access=lambda p, m: False,
            check_gi_atspi=lambda: False,
            plugin_root="/opt/computer-use",
        )
        by_id_m = {c["id"]: c for c in rep_missing["checks"]}
        self.assertEqual(by_id_m["linux_wayland_bg"]["status"], "warn")
        self.assertIn("swaymsg", by_id_m["linux_wayland_bg"]["detail"])


if __name__ == "__main__":
    unittest.main()
