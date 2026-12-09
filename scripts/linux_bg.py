"""Linux background desktop & window-attach automation.

Supports three zero-interference modes:
1. Sway/Wayland hybrid window-attach (`attach` / `launch` on Sway):
   - In-place mode (when the target window is visible on a physical monitor): leaves the window right
     where it is so you can watch or interact anytime, binds an isolated `ext_transient_seat_v1` seat
     with `zwlr_virtual_pointer_v1` + `zwp_virtual_keyboard_v1` directly to that monitor, and captures
     the exact toplevel via `ext_foreign_toplevel_image_capture_source_manager_v1`.
   - Off-screen + live proxy tab mode (automatically engaged only when you cover the window with
     another tab or switch workspaces): moves the target window onto a hidden `HEADLESS-*` output
     (`pos 10000 10000`, unreachable by `seat0`) while spawning a silent `no_focus` proxy tab in its
     original workspace. Clicking that proxy tab immediately snaps the real window right back into
     its original workspace and transitions seamlessly back to in-place mode.
   - Restores the window's original workspace, border, and floating state and cleans up on `stop()`.
2. Isolated Xvfb virtual desktop (`start` / `launch` without Sway attach):
   Spins up a private invisible virtual X11 display using Xvfb -displayfd and a 0600 MIT-MAGIC-COOKIE-1
   Xauthority file with libX11 capture and XTest/xdotool input.
3. Pure X11 window-attach fallback (non-Wayland X11 sessions):
   Captures window via XGetImage and dispatches child-window XSendEvent input.
"""

from __future__ import annotations

import atexit
import ctypes
import ctypes.util
import json
import math
import os
import secrets
import select
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
import weakref
from typing import Any, Callable

import numpy as np

from capture import Frame
from uinput_driver import KEY_CODES, _split_combo_tokens, detect_keyboard_layout, to_x11_combo



def _register_weak_atexit(obj: Any, method_name: str) -> Callable[[], None]:
    """Register an atexit cleanup callback via weakref so instances are never pinned in memory."""
    ref = weakref.ref(obj)

    def _cleanup() -> None:
        inst = ref()
        if inst is not None:
            try:
                getattr(inst, method_name)()
            except Exception:
                pass

    atexit.register(_cleanup)
    return _cleanup


class _XImage(ctypes.Structure):
    _fields_ = [
        ("width", ctypes.c_int),
        ("height", ctypes.c_int),
        ("xoffset", ctypes.c_int),
        ("format", ctypes.c_int),
        ("data", ctypes.c_void_p),
        ("byte_order", ctypes.c_int),
        ("bitmap_unit", ctypes.c_int),
        ("bitmap_bit_order", ctypes.c_int),
        ("bitmap_pad", ctypes.c_int),
        ("depth", ctypes.c_int),
        ("bytes_per_line", ctypes.c_int),
        ("bits_per_pixel", ctypes.c_int),
        ("red_mask", ctypes.c_ulong),
        ("green_mask", ctypes.c_ulong),
        ("blue_mask", ctypes.c_ulong),
    ]


class _XWindowAttributes(ctypes.Structure):
    _fields_ = [
        ("x", ctypes.c_int), ("y", ctypes.c_int), ("width", ctypes.c_int), ("height", ctypes.c_int),
        ("border_width", ctypes.c_int), ("depth", ctypes.c_int), ("visual", ctypes.c_void_p),
        ("root", ctypes.c_ulong), ("c_class", ctypes.c_int), ("bit_gravity", ctypes.c_int),
        ("win_gravity", ctypes.c_int), ("backing_store", ctypes.c_int), ("backing_planes", ctypes.c_ulong),
        ("backing_pixel", ctypes.c_ulong), ("save_under", ctypes.c_int), ("colormap", ctypes.c_ulong),
        ("map_installed", ctypes.c_int), ("map_state", ctypes.c_int), ("all_event_masks", ctypes.c_long),
        ("your_event_masks", ctypes.c_long), ("do_not_propagate_mask", ctypes.c_long), ("override_redirect", ctypes.c_int),
        ("screen", ctypes.c_void_p),
    ]


class _XButtonEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int), ("serial", ctypes.c_ulong), ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p), ("window", ctypes.c_ulong), ("root", ctypes.c_ulong),
        ("subwindow", ctypes.c_ulong), ("time", ctypes.c_ulong),
        ("x", ctypes.c_int), ("y", ctypes.c_int), ("x_root", ctypes.c_int), ("y_root", ctypes.c_int),
        ("state", ctypes.c_uint), ("button", ctypes.c_uint), ("same_screen", ctypes.c_int),
    ]


class _XMotionEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int), ("serial", ctypes.c_ulong), ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p), ("window", ctypes.c_ulong), ("root", ctypes.c_ulong),
        ("subwindow", ctypes.c_ulong), ("time", ctypes.c_ulong),
        ("x", ctypes.c_int), ("y", ctypes.c_int), ("x_root", ctypes.c_int), ("y_root", ctypes.c_int),
        ("state", ctypes.c_uint), ("is_hint", ctypes.c_char), ("same_screen", ctypes.c_int),
    ]


class _XKeyEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int), ("serial", ctypes.c_ulong), ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p), ("window", ctypes.c_ulong), ("root", ctypes.c_ulong),
        ("subwindow", ctypes.c_ulong), ("time", ctypes.c_ulong),
        ("x", ctypes.c_int), ("y", ctypes.c_int), ("x_root", ctypes.c_int), ("y_root", ctypes.c_int),
        ("state", ctypes.c_uint), ("keycode", ctypes.c_uint), ("same_screen", ctypes.c_int),
    ]


class _XEvent(ctypes.Union):
    _fields_ = [
        ("type", ctypes.c_int),
        ("xbutton", _XButtonEvent),
        ("xmotion", _XMotionEvent),
        ("xkey", _XKeyEvent),
        ("pad", ctypes.c_long * 24),
    ]


_X_ERR_HANDLER_TYPE = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)
_NONFATAL_X_ERR_HANDLER = _X_ERR_HANDLER_TYPE(lambda _dpy, _ev: 0)

_KEY_TO_XKB: dict[str, str] = {
    "ctrl": "Control_L", "control": "Control_L", "lctrl": "Control_L", "leftctrl": "Control_L",
    "rctrl": "Control_R", "rightctrl": "Control_R",
    "shift": "Shift_L", "lshift": "Shift_L", "leftshift": "Shift_L",
    "rshift": "Shift_R", "rightshift": "Shift_R",
    "alt": "Alt_L", "lalt": "Alt_L", "leftalt": "Alt_L",
    "ralt": "ISO_Level3_Shift", "rightalt": "ISO_Level3_Shift", "altgr": "ISO_Level3_Shift",
    "super": "Super_L", "meta": "Super_L", "win": "Super_L", "cmd": "Super_L",
    "lmeta": "Super_L", "leftmeta": "Super_L", "rmeta": "Super_R", "rightmeta": "Super_R",
    "enter": "Return", "return": "Return", "esc": "Escape", "escape": "Escape",
    "tab": "Tab", "backspace": "BackSpace", "bs": "BackSpace",
    "delete": "Delete", "del": "Delete", "insert": "Insert",
    "space": "space", " ": "space", "capslock": "Caps_Lock", "menu": "Menu",
    "pause": "Pause", "print": "Print", "printscreen": "Print",
    "up": "Up", "down": "Down", "left": "Left", "right": "Right",
    "home": "Home", "end": "End", "pageup": "Prior", "pgup": "Prior",
    "pagedown": "Next", "pgdn": "Next",
    "-": "minus", "minus": "minus", "=": "equal", "equal": "equal", "+": "plus",
    "[": "bracketleft", "leftbrace": "bracketleft", "]": "bracketright", "rightbrace": "bracketright",
    ";": "semicolon", "semicolon": "semicolon", "'": "apostrophe", "apostrophe": "apostrophe",
    "`": "grave", "grave": "grave", "\\": "backslash", "backslash": "backslash",
    ",": "comma", "comma": "comma", ".": "period", "dot": "period", "period": "period",
    "/": "slash", "slash": "slash",
}


def _write_xauth_file(path: str, display_num: str, cookie: bytes) -> None:
    """Write a pure-Python 0600 MIT-MAGIC-COOKIE-1 .Xauthority file (FamilyLocal=256 + FamilyWild=65535)."""
    def _rec(family: int, addr: bytes, num: bytes, name: bytes, data: bytes) -> bytes:
        return b"".join([
            struct.pack(">H", family),
            struct.pack(">H", len(addr)), addr,
            struct.pack(">H", len(num)), num,
            struct.pack(">H", len(name)), name,
            struct.pack(">H", len(data)), data,
        ])

    host = os.uname().nodename.encode("utf-8", "ignore")
    num_b = display_num.encode("ascii")
    proto = b"MIT-MAGIC-COOKIE-1"
    blob = _rec(256, host, num_b, proto, cookie) + _rec(65535, b"", num_b, proto, cookie)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, blob)
    finally:
        os.close(fd)


def _load_wl_native_lib():
    """Load (or compile if needed) libagcu_wl.so for native Wayland multi-seat & capture."""
    script_dir = os.path.dirname(os.path.abspath(__file__))
    so_path = os.path.join(script_dir, "libagcu_wl.so")
    c_path = os.path.join(script_dir, "wl_bg_native.c")
    proto_dir = os.path.join(script_dir, "wl_proto")
    if not os.path.exists(so_path) and os.path.exists(c_path) and os.path.isdir(proto_dir) and shutil.which("gcc"):
        proto_srcs = [
            os.path.join(proto_dir, fn)
            for fn in (
                "ext-transient-seat-v1-protocol.c",
                "wlr-virtual-pointer-v1-protocol.c",
                "virtual-keyboard-v1-protocol.c",
                "ext-foreign-toplevel-list-v1-protocol.c",
                "ext-image-capture-source-v1-protocol.c",
                "ext-image-copy-capture-v1-protocol.c",
            )
            if os.path.exists(os.path.join(proto_dir, fn))
        ]
        if len(proto_srcs) == 6:
            try:
                subprocess.run(
                    [
                        "gcc", "-O2", "-fPIC", "-shared", c_path, *proto_srcs,
                        f"-I{proto_dir}", "-lwayland-client", "-lxkbcommon", "-o", so_path,
                    ],
                    check=True, capture_output=True, timeout=30,
                )
            except Exception:
                try:
                    if os.path.exists(so_path):
                        os.unlink(so_path)
                except OSError:
                    pass
                return None
    if not os.path.exists(so_path):
        return None
    try:
        lib = ctypes.CDLL(so_path)
    except OSError:
        return None
    lib.agcu_wl_open.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
    lib.agcu_wl_open.restype = ctypes.c_void_p
    lib.agcu_wl_close.argtypes = [ctypes.c_void_p]
    lib.agcu_wl_seat_name.argtypes = [ctypes.c_void_p]
    lib.agcu_wl_seat_name.restype = ctypes.c_char_p
    lib.agcu_wl_has_capture.argtypes = [ctypes.c_void_p]
    lib.agcu_wl_has_capture.restype = ctypes.c_int
    lib.agcu_wl_capture_size.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(ctypes.c_uint32)]
    lib.agcu_wl_capture_size.restype = ctypes.c_int
    lib.agcu_wl_capture.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
        ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(ctypes.c_uint32),
    ]
    lib.agcu_wl_capture.restype = ctypes.c_int
    lib.agcu_wl_move.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32]
    lib.agcu_wl_button.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32]
    lib.agcu_wl_scroll.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int32]
    lib.agcu_wl_key.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32]
    lib.agcu_wl_type_char.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32]
    lib.agcu_wl_type_char.restype = ctypes.c_int
    lib.agcu_wl_lookup_keysym.argtypes = [
        ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(ctypes.c_uint32),
    ]
    lib.agcu_wl_lookup_keysym.restype = ctypes.c_int
    return lib


class LinuxBackgroundSession:
    """Unified Linux background session: Sway hybrid window-attach, X11 attach, or isolated Xvfb."""

    _wm: Any = None
    _mode: str = "xvfb"
    _wl_lib: Any = None
    _wl_ctx: int | None = None
    _wl_bound_output: str = ""
    _wl_bound_toplevel: bool = False
    _wl_seat_name: str = ""
    _headless_out: str | None = None
    _headless_ws: str | None = None
    _headless_w: int = 1920
    _headless_h: int = 1080
    _sway_inplace: bool = False
    _inplace_win_rect: tuple[int, int, int, int] = (0, 0, 1920, 1080)
    _inplace_out_rect: tuple[int, int, int, int] = (0, 0, 1920, 1080)
    _attached: dict[str, Any] | None = None
    _proxy_proc: subprocess.Popen | None = None
    _host_x11: Any = None
    _host_dpy: Any = None
    _cap_buf: np.ndarray | None = None
    _x11_target_wid: int = 0
    _x11_last_child: int = 0

    def __init__(self, win_mgr=None) -> None:
        self._wm = win_mgr
        self._mode: str = "none"  # "none" | "xvfb" | "sway-attach" | "x11-attach"

        # Xvfb state
        self._proc: subprocess.Popen | None = None
        self._display_str: str | None = None
        self._auth_path: str | None = None
        self._width = 1920
        self._height = 1080
        self._x11 = None
        self._xtst = None
        self._dpy = None
        self._root = 0
        self._apps: list[subprocess.Popen] = []
        self._cursor: tuple[int, int] = (0, 0)

        # Sway hybrid attach state
        self._wl_lib = None
        self._wl_ctx: int | None = None
        self._wl_bound_output: str = ""
        self._wl_bound_toplevel: bool = False
        self._wl_seat_name: str = ""
        self._headless_out: str | None = None
        self._headless_ws: str | None = None
        self._headless_w: int = 1920
        self._headless_h: int = 1080
        self._sway_inplace: bool = False
        self._inplace_win_rect: tuple[int, int, int, int] = (0, 0, 1920, 1080)
        self._inplace_out_rect: tuple[int, int, int, int] = (0, 0, 1920, 1080)
        self._attached: dict[str, Any] | None = None
        self._proxy_proc: subprocess.Popen | None = None
        self._host_x11 = None
        self._host_dpy = None
        self._cap_buf: np.ndarray | None = None

        # Pure X11 attach state
        self._x11_target_wid: int = 0
        self._x11_last_child: int = 0

        self._atexit_cb: Callable[[], None] | None = _register_weak_atexit(self, "stop")

    def _reap_apps(self) -> None:
        """Reap and drop exited child processes so zombies and Popen handles do not accumulate."""
        self._apps = [p for p in self._apps if p.poll() is None]

    @property
    def active(self) -> bool:
        if self._mode == "sway-attach":
            return self._attached is not None and self._wl_ctx is not None
        if self._mode == "x11-attach":
            return self._x11_target_wid != 0 and self._host_dpy is not None
        if self._mode == "xvfb":
            return self._proc is not None and self._proc.poll() is None and self._display_str is not None and self._dpy is not None
        return False

    @property
    def display(self) -> str | None:
        if self._mode == "xvfb" and self.active:
            return self._display_str
        if self._mode in ("sway-attach", "x11-attach") and self.active:
            return os.environ.get("DISPLAY")
        return None

    @property
    def size(self) -> tuple[int, int]:
        if self._mode == "x11-attach" and self.active:
            _, _, w, h = self._x11_win_rect()
            return w, h
        return self._width, self._height

    def window_rect(self) -> tuple[int, int, int, int]:
        if self._mode == "sway-attach" and self.active:
            return (0, 0, self._width, self._height)
        if self._mode == "x11-attach" and self.active:
            return self._x11_win_rect()
        return (0, 0, self._width, self._height)

    def _is_sway(self) -> bool:
        return bool(os.environ.get("SWAYSOCK") and shutil.which("swaymsg"))

    def status(self) -> dict[str, Any]:
        if self._mode == "sway-attach":
            return {
                "active": self.active,
                "backend": "sway-inplace+transient-seat" if self._sway_inplace else "sway-headless+proxy+transient-seat",
                "placement": "in-place" if self._sway_inplace else "headless+proxy-tab",
                "output": self._wl_bound_output,
                "headless_output": self._headless_out,
                "proxy_alive": bool(self._proxy_proc and self._proxy_proc.poll() is None),
                "seat": self._wl_seat_name,
                "window_id": self._attached.get("id") if self._attached else None,
                "app": self._attached.get("app") if self._attached else None,
                "title": self._attached.get("title") if self._attached else None,
                "xwin": self._attached.get("xwin") if self._attached else None,
                "size": [self._width, self._height],
                "cursor": list(self._cursor),
            }
        if self._mode == "x11-attach":
            return {
                "active": self.active,
                "backend": "x11-xgetimage+xsendevent",
                "window_id": hex(self._x11_target_wid) if self._x11_target_wid else None,
                "app": self._attached.get("app") if self._attached else None,
                "title": self._attached.get("title") if self._attached else None,
                "size": list(self.size),
                "cursor": list(self._cursor),
            }
        self._reap_apps()
        return {
            "active": self.active,
            "backend": "xvfb+x11",
            "xvfb_available": bool(shutil.which("Xvfb")),
            "sway_attach_available": self._is_sway(),
            "display": self.display,
            "size": [self._width, self._height],
            "cursor": list(self._cursor),
            "launched_pids": [p.pid for p in self._apps],
        }

    # ------------------------------------------------------------------
    # Host X11 helper (for XWayland focus guard & X11 window attach)
    # ------------------------------------------------------------------

    def _ensure_host_x11(self):
        if self._host_dpy is not None and self._host_x11 is not None:
            return self._host_x11, self._host_dpy
        disp = os.environ.get("DISPLAY")
        if not disp:
            return None, None
        x11_path = ctypes.util.find_library("X11") or "libX11.so.6"
        x11 = ctypes.CDLL(x11_path)
        x11.XSetErrorHandler.argtypes = [_X_ERR_HANDLER_TYPE]
        x11.XSetErrorHandler(_NONFATAL_X_ERR_HANDLER)
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        x11.XDefaultRootWindow.restype = ctypes.c_ulong
        x11.XGetInputFocus.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_int)]
        x11.XSetInputFocus.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        x11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        x11.XFlush.argtypes = [ctypes.c_void_p]
        x11.XGetWindowAttributes.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(_XWindowAttributes)]
        x11.XGetImage.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_int,
            ctypes.c_uint, ctypes.c_uint, ctypes.c_ulong, ctypes.c_int,
        ]
        x11.XGetImage.restype = ctypes.POINTER(_XImage)
        x11.XDestroyImage.argtypes = [ctypes.POINTER(_XImage)]
        x11.XTranslateCoordinates.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong,
            ctypes.c_int, ctypes.c_int,
            ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_ulong),
        ]
        x11.XSendEvent.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_long, ctypes.POINTER(_XEvent)]
        x11.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        x11.XKeysymToKeycode.restype = ctypes.c_uint
        x11.XStringToKeysym.argtypes = [ctypes.c_char_p]
        x11.XStringToKeysym.restype = ctypes.c_ulong

        dpy = x11.XOpenDisplay(disp.encode("ascii"))
        if not dpy:
            return None, None
        self._host_x11 = x11
        self._host_dpy = dpy
        return x11, dpy

    def _close_host_x11(self) -> None:
        if self._host_dpy and self._host_x11:
            try:
                self._host_x11.XCloseDisplay(self._host_dpy)
            except Exception:
                pass
        self._host_dpy = None

    # ------------------------------------------------------------------
    # Sway / Wayland Hybrid Window-Attach Implementation
    # ------------------------------------------------------------------

    def _sway_get_tree(self) -> dict[str, Any]:
        return json.loads(subprocess.check_output(["swaymsg", "-t", "get_tree"], text=True, timeout=2))

    def _sway_find_node(self, *, window_id: str | None = None, app: str | None = None, title: str | None = None) -> dict[str, Any] | None:
        tree = self._sway_get_tree()
        matches: list[dict[str, Any]] = []

        def walk(node: dict[str, Any], out_name: str = "", out_rect: tuple[int, int, int, int] = (0, 0, 1920, 1080), ws_name: str = "") -> None:
            if node.get("type") == "output" and node.get("name"):
                out_name = str(node["name"])
                orr = node.get("rect") or {}
                if orr.get("width", 0) > 0 and orr.get("height", 0) > 0:
                    out_rect = (int(orr["x"]), int(orr["y"]), int(orr["width"]), int(orr["height"]))
            if node.get("type") == "workspace" and node.get("name"):
                ws_name = str(node["name"])
            if node.get("type") in ("con", "floating_con") and node.get("pid"):
                r = node.get("rect") or {}
                if r.get("width", 0) > 1 and r.get("height", 0) > 1:
                    app_s = str(node.get("app_id") or (node.get("window_properties") or {}).get("class") or "window")
                    if app_s.startswith("agcu-bg-proxy-"):
                        return
                    matches.append({
                        "id": str(node["id"]),
                        "title": str(node.get("name") or ""),
                        "app": app_s,
                        "pid": int(node.get("pid") or 0),
                        "x": int(r["x"]), "y": int(r["y"]),
                        "w": int(r["width"]), "h": int(r["height"]),
                        "active": bool(node.get("focused")),
                        "visible": bool(node.get("visible")),
                        "output": out_name,
                        "out_rect": out_rect,
                        "workspace": ws_name,
                        "xwin": node.get("window"),
                        "toplevel_id": node.get("foreign_toplevel_identifier") or "",
                        "border": node.get("border") or "pixel",
                        "border_width": int(node.get("current_border_width") or 0),
                        "floating": node.get("type") == "floating_con",
                    })
            for ch in (node.get("nodes") or []) + (node.get("floating_nodes") or []):
                walk(ch, out_name, out_rect, ws_name)

        walk(tree)
        if window_id:
            for w in matches:
                if w["id"] == str(window_id) or str(window_id) in w["id"]:
                    return w
        if app:
            q = app.lower()
            for w in matches:
                if q in w["app"].lower():
                    return w
        if title:
            q = title.lower()
            for w in matches:
                if q in w["title"].lower():
                    return w
        return None

    def _sway_active_is_other_xwayland(self) -> bool:
        if not self._attached:
            return False
        try:
            tree = self._sway_get_tree()
            target_id = str(self._attached["id"])

            def walk(node: dict[str, Any]) -> dict[str, Any] | None:
                if node.get("focused"):
                    return node
                for ch in (node.get("nodes") or []) + (node.get("floating_nodes") or []):
                    r = walk(ch)
                    if r is not None:
                        return r
                return None

            foc = walk(tree)
            if foc and str(foc.get("id")) != target_id and foc.get("window"):
                return True
        except Exception:
            pass
        return False

    def _stop_proxy(self) -> None:
        p = self._proxy_proc
        self._proxy_proc = None
        if p is not None and p.poll() is None:
            try:
                p.terminate()
                p.wait(timeout=0.6)
            except Exception:
                try:
                    p.kill()
                    p.wait(timeout=0.3)
                except Exception:
                    pass

    def _ensure_proxy(self) -> None:
        if self._proxy_proc is not None and self._proxy_proc.poll() is None:
            return
        if not self._attached:
            return
        proxy_script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bg_proxy.py")
        if not os.path.isfile(proxy_script):
            return
        cid = self._attached["id"]
        orig_ws = self._attached.get("orig_workspace") or "1"
        orig_border = self._attached.get("orig_border") or "pixel"
        orig_bw = str(int(self._attached.get("orig_border_width") or 2))
        orig_floating = "1" if self._attached.get("orig_floating") else "0"
        title = self._attached.get("title") or self._attached.get("app") or "Window"
        app_id = f"agcu-bg-proxy-{cid}"
        try:
            subprocess.run(
                ["swaymsg", f"assign [app_id={json.dumps(app_id)}] workspace {json.dumps(orig_ws)}; no_focus [app_id={json.dumps(app_id)}]"],
                capture_output=True, timeout=2,
            )
            self._proxy_proc = subprocess.Popen(
                [sys.executable, proxy_script, app_id, cid, orig_ws, orig_border, orig_bw, orig_floating, title],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except Exception:
            self._proxy_proc = None

    def _ensure_headless_output(self) -> tuple[str, str]:
        if self._headless_out and self._headless_ws:
            return self._headless_out, self._headless_ws
        subprocess.run(["swaymsg", "create_output"], check=True, capture_output=True, timeout=2)
        outs = json.loads(subprocess.check_output(["swaymsg", "-t", "get_outputs"], text=True, timeout=2))
        headless = [o for o in outs if str(o.get("name", "")).startswith("HEADLESS-")]
        if not headless:
            raise RuntimeError("Sway create_output did not create a HEADLESS output")
        hl = headless[-1]
        out_name = str(hl["name"])
        cur_ws = str(hl.get("current_workspace") or "")
        ws_name = f"__agcu_bg_{os.getpid()}"
        subprocess.run(
            ["swaymsg", f"output {out_name} resolution {self._headless_w}x{self._headless_h} pos 10000 10000"],
            check=True, capture_output=True, timeout=2,
        )
        if cur_ws and cur_ws != ws_name:
            subprocess.run(
                ["swaymsg", f"rename workspace {json.dumps(cur_ws)} to {json.dumps(ws_name)}"],
                capture_output=True, timeout=2,
            )
        subprocess.run(
            ["swaymsg", f"workspace {json.dumps(ws_name)} output {out_name}"],
            capture_output=True, timeout=2,
        )
        self._headless_out = out_name
        self._headless_ws = ws_name
        return out_name, ws_name

    def _open_wl_bridge(self, output_name: str, prefer_toplevel: bool, *, force: bool = False) -> None:
        if not force and self._wl_ctx and self._wl_bound_output == output_name and self._wl_bound_toplevel == prefer_toplevel:
            return
        if self._wl_ctx and self._wl_lib:
            try:
                self._wl_lib.agcu_wl_close(self._wl_ctx)
            except Exception:
                pass
            self._wl_ctx = None
            self._cap_buf = None
        lib = self._wl_lib or _load_wl_native_lib()
        if lib is None:
            raise RuntimeError("Failed to load or compile libagcu_wl.so for Wayland background attach")
        self._wl_lib = lib
        layout = detect_keyboard_layout().split("-", 1)[0] or "us"
        tl_id = (self._attached.get("toplevel_id") or "") if self._attached else ""
        ctx = lib.agcu_wl_open(
            layout.encode("utf-8"),
            output_name.encode("utf-8"),
            tl_id.encode("utf-8"),
            1 if prefer_toplevel else 0,
        )
        if not ctx:
            raise RuntimeError(f"Failed to initialize Wayland transient seat on output {output_name!r}")
        self._wl_ctx = ctx
        self._wl_bound_output = output_name
        self._wl_bound_toplevel = prefer_toplevel
        self._wl_seat_name = (lib.agcu_wl_seat_name(ctx) or b"").decode("utf-8", "ignore")

    def _sync_sway_placement(self) -> dict[str, Any]:
        """Keep window in-place whenever visible on a physical monitor; seamlessly use HEADLESS + live proxy tab when occluded."""
        assert self._attached is not None
        cid = self._attached["id"]
        node = self._sway_find_node(window_id=cid)
        if node is None:
            raise RuntimeError(f"Attached window id={cid} was closed")

        self._attached["title"] = node["title"]
        self._attached["xwin"] = node.get("xwin")
        if node.get("toplevel_id"):
            self._attached["toplevel_id"] = node["toplevel_id"]

        on_headless = bool(self._headless_out and node.get("output") == self._headless_out)

        if on_headless:
            # Ensure proxy tab stays available in orig_workspace so user can switch back at any moment
            self._ensure_proxy()
            self._sway_inplace = False
            self._width = self._headless_w
            self._height = self._headless_h
            self._open_wl_bridge(self._headless_out, prefer_toplevel=False)
            return node

        # Window is currently on a physical monitor! Update remembered original workspace.
        if node.get("workspace") and not str(node["workspace"]).startswith("__agcu_bg_"):
            self._attached["orig_workspace"] = node["workspace"]

        if node.get("visible"):
            # IN-PLACE MODE: window is visible on a physical monitor — do NOT move it!
            self._stop_proxy()
            self._sway_inplace = True
            self._inplace_win_rect = (node["x"], node["y"], node["w"], node["h"])
            self._inplace_out_rect = node["out_rect"]
            self._width = node["w"]
            self._height = node["h"]
            self._open_wl_bridge(node["output"], prefer_toplevel=True)
            return node

        # OCCLUDED MODE: user switched to another tab/workspace on that monitor.
        # Move window onto HEADLESS + spawn silent [AI Background] tab in orig_workspace so it never disappears.
        hl_out, hl_ws = self._ensure_headless_output()
        cmds = [f"[con_id={cid}] move container to workspace {json.dumps(hl_ws)}"]
        if node.get("floating"):
            cmds.append(f"[con_id={cid}] floating disable")
        cmds.append(f"[con_id={cid}] border none")
        subprocess.run(["swaymsg", "; ".join(cmds)], check=True, capture_output=True, timeout=2)
        self._ensure_proxy()
        time.sleep(0.10)
        self._sway_inplace = False
        self._width = self._headless_w
        self._height = self._headless_h
        self._open_wl_bridge(hl_out, prefer_toplevel=False)
        return node

    def _window_to_output_xy(self, wx: int, wy: int) -> tuple[int, int, int, int]:
        """Convert window-local (wx, wy) to (out_x, out_y, extent_w, extent_h) for zwlr_virtual_pointer_v1."""
        if self._sway_inplace:
            win_x, win_y, win_w, win_h = self._inplace_win_rect
            out_x, out_y, out_w, out_h = self._inplace_out_rect
            lx = max(0, min(win_w - 1, int(round(wx))))
            ly = max(0, min(win_h - 1, int(round(wy))))
            ox = max(0, min(out_w - 1, (win_x - out_x) + lx))
            oy = max(0, min(out_h - 1, (win_y - out_y) + ly))
            return ox, oy, out_w, out_h
        cx = max(0, min(self._width - 1, int(round(wx))))
        cy = max(0, min(self._height - 1, int(round(wy))))
        return cx, cy, self._width, self._height

    def _sway_ensure_transient_focus(self) -> None:
        if not (self._wl_ctx and self._wl_lib and self._attached):
            return
        try:
            seats = json.loads(subprocess.check_output(["swaymsg", "-t", "get_seats"], text=True, timeout=1.5))
            cid = int(self._attached["id"])
            for s in seats:
                if s.get("name") == self._wl_seat_name:
                    if s.get("focus") == cid:
                        return
                    break
        except Exception:
            pass
        ox, oy, ew, eh = self._window_to_output_xy(self._width // 2, self._height // 2)
        self._wl_lib.agcu_wl_move(self._wl_ctx, ox, oy, ew, eh)
        self._cursor = (self._width // 2, self._height // 2)
        try:
            seats = json.loads(subprocess.check_output(["swaymsg", "-t", "get_seats"], text=True, timeout=1.5))
            cid = int(self._attached["id"])
            for s in seats:
                if s.get("name") == self._wl_seat_name and s.get("focus") == cid:
                    return
        except Exception:
            pass
        ox2, oy2, ew2, eh2 = self._window_to_output_xy(2, 2)
        self._wl_lib.agcu_wl_move(self._wl_ctx, ox2, oy2, ew2, eh2)
        self._wl_lib.agcu_wl_button(self._wl_ctx, 272, 1)
        time.sleep(0.008)
        self._wl_lib.agcu_wl_button(self._wl_ctx, 272, 0)
        self._cursor = (2, 2)

    def _xwayland_focus_enter(self, *, will_click: bool = False) -> int | None:
        """Ensure XWayland window has X11 input focus for pointer/keyboard delivery on transient seat."""
        xwin = self._attached.get("xwin") if self._attached else None
        if not xwin:
            return None
        x11, dpy = self._ensure_host_x11()
        if not (x11 and dpy):
            return None
        prev_w = ctypes.c_ulong(0)
        rev = ctypes.c_int(0)
        x11.XGetInputFocus(dpy, ctypes.byref(prev_w), ctypes.byref(rev))
        other_xway = self._sway_active_is_other_xwayland()
        restore_to = int(prev_w.value) if (prev_w.value and prev_w.value != xwin and other_xway) else None
        if int(prev_w.value) != int(xwin):
            x11.XSetInputFocus(dpy, int(xwin), 1, 0)
            x11.XSync(dpy, 0)
            x11.XGetInputFocus(dpy, ctypes.byref(prev_w), ctypes.byref(rev))
            # If seat0 moved from another XWayland app to Wayland, Sway cleared wlr_xwayland's active view
            # and ignores re-focus on our existing transient seat because old_focus == new_focus.
            # Re-opening the transient seat forces Sway to re-run wlr_xwayland_surface_activate cleanly
            # without ever touching seat0!
            if int(prev_w.value) != int(xwin) and not other_xway and self._wl_bound_output:
                self._open_wl_bridge(self._wl_bound_output, self._wl_bound_toplevel, force=True)
                if not will_click and self._wl_lib and self._wl_ctx:
                    ox, oy, ew, eh = self._window_to_output_xy(self._cursor[0], self._cursor[1])
                    self._wl_lib.agcu_wl_move(self._wl_ctx, ox, oy, ew, eh)
                    time.sleep(0.015)
                    x11.XGetInputFocus(dpy, ctypes.byref(prev_w), ctypes.byref(rev))
                    if int(prev_w.value) != int(xwin):
                        ox2, oy2, ew2, eh2 = self._window_to_output_xy(2, 2)
                        self._wl_lib.agcu_wl_move(self._wl_ctx, ox2, oy2, ew2, eh2)
                        self._wl_lib.agcu_wl_button(self._wl_ctx, 272, 1)
                        time.sleep(0.008)
                        self._wl_lib.agcu_wl_button(self._wl_ctx, 272, 0)
                        time.sleep(0.025)
        return restore_to

    def _xwayland_focus_exit(self, restore_to: int | None) -> None:
        if restore_to is None:
            return
        x11, dpy = self._ensure_host_x11()
        if x11 and dpy:
            x11.XSetInputFocus(dpy, int(restore_to), 1, 0)
            x11.XSync(dpy, 0)

    def _detach_sway_window(self) -> None:
        self._stop_proxy()
        att = self._attached
        self._attached = None
        if att is None:
            return
        cid = att["id"]
        # Only move back if window is currently on HEADLESS
        try:
            node = self._sway_find_node(window_id=cid)
            if node and self._headless_out and node.get("output") == self._headless_out:
                orig_ws = att.get("orig_workspace") or "1"
                orig_border = att.get("orig_border") or "pixel"
                orig_bw = int(att.get("orig_border_width") or 2)
                orig_floating = bool(att.get("orig_floating"))
                cmds = [f"[con_id={cid}] move container to workspace {json.dumps(orig_ws)}"]
                if orig_border == "pixel":
                    cmds.append(f"[con_id={cid}] border pixel {orig_bw}")
                elif orig_border in ("normal", "none", "csd"):
                    cmds.append(f"[con_id={cid}] border {orig_border}")
                if orig_floating:
                    cmds.append(f"[con_id={cid}] floating enable")
                subprocess.run(["swaymsg", "; ".join(cmds)], capture_output=True, timeout=2)
        except Exception:
            pass

    def _cleanup_sway(self) -> None:
        self._detach_sway_window()
        if self._wl_ctx and self._wl_lib:
            try:
                self._wl_lib.agcu_wl_close(self._wl_ctx)
            except Exception:
                pass
        self._wl_ctx = None
        self._wl_bound_output = ""
        self._wl_bound_toplevel = False
        self._wl_seat_name = ""
        if self._headless_out:
            try:
                subprocess.run(["swaymsg", f"output {self._headless_out} unplug"], capture_output=True, timeout=2)
            except Exception:
                pass
        self._headless_out = None
        self._headless_ws = None
        self._sway_inplace = False
        self._cap_buf = None

    def attach(
        self,
        *,
        window_id: str | None = None,
        app: str | None = None,
        title: str | None = None,
        width: int | None = None,
        height: int | None = None,
    ) -> dict[str, Any]:
        """Attach to an existing desktop window in zero-interference background mode."""
        if getattr(self, "_atexit_cb", None) is None:
            self._atexit_cb = _register_weak_atexit(self, "stop")
        if self._is_sway():
            return self._attach_sway(window_id=window_id, app=app, title=title, width=width, height=height)
        if os.environ.get("DISPLAY"):
            return self._attach_x11(window_id=window_id, app=app, title=title)
        raise RuntimeError("No supported Linux window-attach backend (requires Sway Wayland or X11 DISPLAY)")

    def _attach_sway(
        self,
        *,
        window_id: str | None = None,
        app: str | None = None,
        title: str | None = None,
        width: int | None = None,
        height: int | None = None,
    ) -> dict[str, Any]:
        target = self._sway_find_node(window_id=window_id, app=app, title=title)
        if target is None:
            raise ValueError(f"Background target window not found (window_id={window_id!r}, app={app!r}, title={title!r})")

        if self._mode == "sway-attach" and self.active and self._attached and self._attached["id"] == target["id"]:
            self._sync_sway_placement()
            return self.status()

        if self._mode == "xvfb":
            self.stop()
        elif self._mode == "sway-attach":
            self._detach_sway_window()

        self._headless_w = max(640, int(width)) if width else 1920
        self._headless_h = max(480, int(height)) if height else 1080
        self._attached = {
            "id": target["id"],
            "app": target["app"],
            "title": target["title"],
            "orig_workspace": target.get("workspace") or "1",
            "orig_border": target.get("border") or "pixel",
            "orig_border_width": int(target.get("border_width") or 2),
            "orig_floating": bool(target.get("floating")),
            "xwin": target.get("xwin"),
            "toplevel_id": target.get("toplevel_id") or "",
        }
        self._mode = "sway-attach"
        self._sync_sway_placement()
        self._cursor = (self._width // 2, self._height // 2)
        self._sway_ensure_transient_focus()
        return self.status()

    def _attach_x11(
        self,
        *,
        window_id: str | None = None,
        app: str | None = None,
        title: str | None = None,
    ) -> dict[str, Any]:
        if self._wm is None:
            from windows import WindowManager
            self._wm = WindowManager()
        target = self._wm.find_window(window_id=window_id, app=app, title=title)
        if target is None:
            raise ValueError(f"X11 background target window not found (window_id={window_id!r}, app={app!r}, title={title!r})")
        x11, dpy = self._ensure_host_x11()
        if not (x11 and dpy):
            raise RuntimeError("Failed to open X11 DISPLAY for background attach")
        wid_raw = str(target["id"])
        wid = int(wid_raw, 16) if wid_raw.startswith("0x") else int(wid_raw)
        if self._mode in ("xvfb", "sway-attach"):
            self.stop()
        self._host_x11 = x11
        self._host_dpy = dpy
        self._x11_target_wid = wid
        self._x11_last_child = wid
        self._attached = dict(target)
        self._mode = "x11-attach"
        _, _, w, h = self._x11_win_rect()
        self._width, self._height = w, h
        self._cursor = (w // 2, h // 2)
        return self.status()

    def _x11_win_rect(self) -> tuple[int, int, int, int]:
        x11, dpy = self._ensure_host_x11()
        if not (x11 and dpy and self._x11_target_wid):
            return 0, 0, self._width, self._height
        wa = _XWindowAttributes()
        if not x11.XGetWindowAttributes(dpy, self._x11_target_wid, ctypes.byref(wa)):
            return 0, 0, self._width, self._height
        return int(wa.x), int(wa.y), max(1, int(wa.width)), max(1, int(wa.height))

    def _x11_descend_child(self, lx: int, ly: int) -> tuple[int, int, int]:
        x11, dpy = self._ensure_host_x11()
        assert x11 and dpy
        cur = self._x11_target_wid
        cx, cy = int(lx), int(ly)
        for _ in range(12):
            rx, ry = ctypes.c_int(0), ctypes.c_int(0)
            child = ctypes.c_ulong(0)
            ok = x11.XTranslateCoordinates(dpy, cur, cur, cx, cy, ctypes.byref(rx), ctypes.byref(ry), ctypes.byref(child))
            if not ok or not child.value or child.value == cur:
                break
            nx, ny = ctypes.c_int(0), ctypes.c_int(0)
            sub = ctypes.c_ulong(0)
            x11.XTranslateCoordinates(dpy, cur, child.value, cx, cy, ctypes.byref(nx), ctypes.byref(ny), ctypes.byref(sub))
            cur = int(child.value)
            cx, cy = int(nx.value), int(ny.value)
        self._x11_last_child = cur
        return cur, cx, cy

    # ------------------------------------------------------------------
    # Xvfb Isolated Desktop Implementation
    # ------------------------------------------------------------------

    def _init_x11_libs(self, disp: str) -> None:
        x11_path = ctypes.util.find_library("X11") or "libX11.so.6"
        x11 = ctypes.CDLL(x11_path)
        x11.XSetErrorHandler.argtypes = [_X_ERR_HANDLER_TYPE]
        x11.XSetErrorHandler.restype = ctypes.c_void_p
        x11.XSetErrorHandler(_NONFATAL_X_ERR_HANDLER)

        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        x11.XDefaultRootWindow.restype = ctypes.c_ulong
        x11.XGetImage.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_int,
            ctypes.c_uint, ctypes.c_uint, ctypes.c_ulong, ctypes.c_int,
        ]
        x11.XGetImage.restype = ctypes.POINTER(_XImage)
        x11.XDestroyImage.argtypes = [ctypes.POINTER(_XImage)]
        x11.XDestroyImage.restype = ctypes.c_int
        x11.XFlush.argtypes = [ctypes.c_void_p]
        x11.XQueryPointer.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_uint),
        ]
        x11.XQueryPointer.restype = ctypes.c_int
        x11.XSetInputFocus.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        x11.XSetInputFocus.restype = ctypes.c_int

        old_auth = os.environ.get("XAUTHORITY")
        if self._auth_path:
            os.environ["XAUTHORITY"] = self._auth_path
        try:
            dpy = None
            for _ in range(15):
                dpy = x11.XOpenDisplay(disp.encode("ascii"))
                if dpy:
                    break
                time.sleep(0.02)
            if not dpy:
                raise RuntimeError(f"XOpenDisplay({disp!r}) failed")
        finally:
            if old_auth is None:
                os.environ.pop("XAUTHORITY", None)
            else:
                os.environ["XAUTHORITY"] = old_auth

        self._x11 = x11
        self._dpy = dpy
        self._root = int(x11.XDefaultRootWindow(dpy))

        self._xtst = None
        for cand in (ctypes.util.find_library("Xtst"), "libXtst.so.6", "libXtst.so"):
            if not cand:
                continue
            try:
                xtst = ctypes.CDLL(cand)
                xtst.XTestFakeMotionEvent.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_ulong]
                xtst.XTestFakeButtonEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]
                self._xtst = xtst
                break
            except Exception:
                continue

    def start(self, width: int = 1920, height: int = 1080) -> dict[str, Any]:
        if self._mode == "sway-attach" and self.active:
            return self.status()
        if self._mode == "xvfb" and self.active:
            return self.status()
        if getattr(self, "_atexit_cb", None) is None:
            self._atexit_cb = _register_weak_atexit(self, "stop")
        xvfb = shutil.which("Xvfb")
        if not xvfb:
            raise RuntimeError("Xvfb is not installed (install xorg-server-xvfb / xvfb for Linux background mode)")
        self._width = max(320, int(width))
        self._height = max(240, int(height))

        fd_tmp, auth_path = tempfile.mkstemp(prefix="agcu_xauth_", suffix=".auth")
        os.close(fd_tmp)
        os.chmod(auth_path, 0o600)
        cookie = secrets.token_bytes(16)
        self._auth_path = auth_path

        r_fd, w_fd = os.pipe()
        try:
            os.set_inheritable(w_fd, True)
            _write_xauth_file(auth_path, "0", cookie)
            self._proc = subprocess.Popen(
                [
                    xvfb, "-displayfd", str(w_fd),
                    "-screen", "0", f"{self._width}x{self._height}x24",
                    "-auth", auth_path, "-nolisten", "tcp",
                ],
                pass_fds=(w_fd,),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            os.close(w_fd)
            w_fd = -1

            ready, _, _ = select.select([r_fd], [], [], 3.0)
            if not ready:
                raise TimeoutError("Timed out waiting for Xvfb -displayfd")
            raw_num = os.read(r_fd, 64).decode("ascii", "ignore").strip()
            if not raw_num.isdigit():
                raise RuntimeError(f"Xvfb returned invalid display number: {raw_num!r}")
            disp = f":{raw_num}"
            _write_xauth_file(auth_path, raw_num, cookie)
            self._display_str = disp
            self._init_x11_libs(disp)
            self._mode = "xvfb"
            return self.status()
        except Exception:
            self.stop()
            raise
        finally:
            try:
                os.close(r_fd)
            except OSError:
                pass
            if w_fd >= 0:
                try:
                    os.close(w_fd)
                except OSError:
                    pass

    def stop(self) -> dict[str, Any]:
        cb = getattr(self, "_atexit_cb", None)
        if cb is not None:
            self._atexit_cb = None
            atexit.unregister(cb)
        if self._mode == "sway-attach":
            self._cleanup_sway()
        if self._mode == "x11-attach":
            self._x11_target_wid = 0
            self._x11_last_child = 0
            self._attached = None
        self._close_host_x11()

        for p in self._apps:
            if p.poll() is None:
                try:
                    os.killpg(os.getpgid(p.pid), signal.SIGTERM)
                except Exception:
                    try:
                        p.terminate()
                    except Exception:
                        pass
                try:
                    p.wait(timeout=0.5)
                except Exception:
                    try:
                        p.kill()
                        p.wait(timeout=0.5)
                    except Exception:
                        pass
        self._apps.clear()
        xvfb_alive = self._proc is not None and self._proc.poll() is None
        if self._dpy and self._x11 and xvfb_alive:
            try:
                self._x11.XCloseDisplay(self._dpy)
            except Exception:
                pass
        self._dpy = None
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=2.0)
            except Exception:
                try:
                    self._proc.kill()
                    self._proc.wait(timeout=1.0)
                except Exception:
                    pass
            self._proc = None
        self._display_str = None
        if self._auth_path and os.path.exists(self._auth_path):
            try:
                os.unlink(self._auth_path)
            except OSError:
                pass
        self._auth_path = None
        self._mode = "none"
        return {"active": False}

    def _env(self) -> dict[str, str]:
        if self._mode != "xvfb" or not self.active:
            self.start()
        env = dict(os.environ)
        assert self._display_str is not None
        env["DISPLAY"] = self._display_str
        if self._auth_path:
            env["XAUTHORITY"] = self._auth_path
        env.pop("WAYLAND_DISPLAY", None)
        env["XDG_SESSION_TYPE"] = "x11"
        env["QT_QPA_PLATFORM"] = "xcb"
        env["GDK_BACKEND"] = "x11"
        env["ELECTRON_OZONE_PLATFORM_HINT"] = "x11"
        env["MOZ_ENABLE_WAYLAND"] = "0"
        env["SDL_VIDEODRIVER"] = "x11"
        return env

    def _focus_window_under_cursor(self) -> None:
        if not (self._x11 and self._dpy):
            return
        try:
            root_ret = ctypes.c_ulong(0)
            child = ctypes.c_ulong(0)
            rx, ry, wx, wy = ctypes.c_int(0), ctypes.c_int(0), ctypes.c_int(0), ctypes.c_int(0)
            mask = ctypes.c_uint(0)
            self._x11.XQueryPointer(
                self._dpy, self._root, ctypes.byref(root_ret), ctypes.byref(child),
                ctypes.byref(rx), ctypes.byref(ry), ctypes.byref(wx), ctypes.byref(wy), ctypes.byref(mask),
            )
            if child.value:
                self._x11.XSetInputFocus(self._dpy, child.value, 2, 0)
                self._x11.XFlush(self._dpy)
        except Exception:
            pass

    def launch(self, command: str | list[str], *, wait_ms: int = 500, wait_app: str | None = None, timeout_ms: int = 5000) -> dict[str, Any]:
        self._reap_apps()
        argv = shlex.split(command) if isinstance(command, str) else [str(a) for a in command]
        if not argv:
            raise ValueError("Empty command")

        if self._mode != "xvfb" and self._is_sway():
            before_ids = set()
            try:
                tree0 = self._sway_get_tree()
                def collect(n):
                    if n.get("type") in ("con", "floating_con") and n.get("id"):
                        before_ids.add(str(n["id"]))
                    for c in (n.get("nodes") or []) + (n.get("floating_nodes") or []):
                        collect(c)
                collect(tree0)
            except Exception:
                pass
            q = (wait_app or os.path.splitext(os.path.basename(argv[0]))[0]).lower()
            proc = subprocess.Popen(
                argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            self._apps.append(proc)
            deadline = time.monotonic() + max(0.3, timeout_ms / 1000.0)
            appeared = None
            while time.monotonic() < deadline:
                time.sleep(0.06)
                win = self._sway_find_node(app=q) or self._sway_find_node(title=q)
                if win and win["id"] not in before_ids:
                    appeared = win
                    break
                try:
                    if self._wm is None:
                        from windows import WindowManager
                        self._wm = WindowManager()
                    for w in self._wm.state()["windows"]:
                        if w["id"] not in before_ids and not str(w.get("app", "")).startswith("agcu-bg-proxy-"):
                            appeared = w
                            break
                    if appeared:
                        break
                except Exception:
                    pass
            if appeared:
                bg_st = self._attach_sway(window_id=appeared["id"])
                return {"pid": proc.pid, "command": argv, "window": appeared, "background": bg_st}
            return {"pid": proc.pid, "command": argv, "window": None}

        env = self._env()
        proc = subprocess.Popen(
            argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        self._apps.append(proc)
        if wait_ms > 0:
            time.sleep(min(3.0, wait_ms / 1000.0))
            self._reap_apps()
        return {"pid": proc.pid, "display": self._display_str, "command": argv}

    # ------------------------------------------------------------------
    # Unified Capture & Input Dispatch
    # ------------------------------------------------------------------

    def capture(self, area: tuple[int, int, int, int] | None = None) -> Frame:
        if self._mode == "sway-attach" and self.active:
            return self._capture_sway(area=area)
        if self._mode == "x11-attach" and self.active:
            return self._capture_x11_win(area=area)
        if self._mode != "xvfb" or not self.active:
            self.start()
        assert self._x11 is not None and self._dpy is not None
        t0 = time.perf_counter()
        if area is not None:
            ox = max(0, min(self._width - 1, int(area[0])))
            oy = max(0, min(self._height - 1, int(area[1])))
            w = max(1, min(self._width - ox, int(area[2])))
            h = max(1, min(self._height - oy, int(area[3])))
        else:
            ox, oy, w, h = 0, 0, self._width, self._height
        ZPIXMAP = 2
        ALL_PLANES = ctypes.c_ulong(-1).value
        img_ptr = self._x11.XGetImage(self._dpy, self._root, ox, oy, w, h, ALL_PLANES, ZPIXMAP)
        if not img_ptr:
            raise RuntimeError("XGetImage failed on Xvfb display")
        try:
            img = img_ptr.contents
            stride = img.bytes_per_line
            if not img.data or stride < w * 4:
                raise RuntimeError(f"Unexpected XImage layout (stride={stride}, w={w})")
            buf = (ctypes.c_uint8 * (stride * h)).from_address(img.data)
            bgra = np.ctypeslib.as_array(buf).reshape((h, stride // 4, 4))[:, :w, :]
            rgba = np.empty((h, w, 4), dtype=np.uint8)
            rgba[:, :, 0] = bgra[:, :, 2]
            rgba[:, :, 1] = bgra[:, :, 1]
            rgba[:, :, 2] = bgra[:, :, 0]
            rgba[:, :, 3] = 255
        finally:
            self._x11.XDestroyImage(img_ptr)
        return Frame(
            rgba=rgba, origin_x=ox, origin_y=oy, width=w, height=h, scale=1.0,
            backend=f"xvfb({self._display_str})", capture_ms=(time.perf_counter() - t0) * 1000.0,
        )

    def _capture_sway(self, area: tuple[int, int, int, int] | None = None) -> Frame:
        t0 = time.perf_counter()
        self._sync_sway_placement()
        assert self._wl_lib and self._wl_ctx
        cw = ctypes.c_uint32(0)
        ch = ctypes.c_uint32(0)
        if self._wl_lib.agcu_wl_has_capture(self._wl_ctx) and self._wl_lib.agcu_wl_capture_size(self._wl_ctx, ctypes.byref(cw), ctypes.byref(ch)) == 0:
            w, h = int(cw.value), int(ch.value)
            if self._cap_buf is None or self._cap_buf.shape[:2] != (h, w):
                self._cap_buf = np.empty((h, w, 4), dtype=np.uint8)
            rc = self._wl_lib.agcu_wl_capture(self._wl_ctx, self._cap_buf.ctypes.data, self._cap_buf.nbytes, ctypes.byref(cw), ctypes.byref(ch))
            if rc == 0:
                w, h = int(cw.value), int(ch.value)
                rgba = self._cap_buf.copy()
                if self._sway_inplace:
                    log_w, log_h = self._inplace_win_rect[2], self._inplace_win_rect[3]
                    sc = float(w) / max(1, log_w)
                    self._width, self._height = log_w, log_h
                else:
                    sc = 1.0
                    self._width, self._height = w, h
                ox, oy = 0, 0
                if area is not None:
                    ax = max(0, min(self._width - 1, int(area[0])))
                    ay = max(0, min(self._height - 1, int(area[1])))
                    aw = max(1, min(self._width - ax, int(area[2])))
                    ah = max(1, min(self._height - ay, int(area[3])))
                    px0 = max(0, min(w - 1, int(round(ax * sc))))
                    py0 = max(0, min(h - 1, int(round(ay * sc))))
                    px1 = max(px0 + 1, min(w, int(round((ax + aw) * sc))))
                    py1 = max(py0 + 1, min(h, int(round((ay + ah) * sc))))
                    rgba = np.ascontiguousarray(rgba[py0:py1, px0:px1, :])
                    ox, oy, w, h = ax, ay, px1 - px0, py1 - py0
                tag = f"wl-inplace({self._wl_bound_output})" if self._sway_inplace else f"wl-bg({self._wl_bound_output})"
                return Frame(
                    rgba=rgba, origin_x=ox, origin_y=oy, width=w, height=h, scale=sc,
                    backend=tag, capture_ms=(time.perf_counter() - t0) * 1000.0,
                )

        if not shutil.which("grim"):
            raise RuntimeError("Sway background capture failed (no ext_image_copy_capture or grim)")
        from capture import ScreenCapture
        with tempfile.TemporaryDirectory(prefix="agcu_wl_") as td:
            p = os.path.join(td, "bg.png")
            if self._sway_inplace:
                wx, wy, ww, wh = self._inplace_win_rect
                subprocess.run(["grim", "-g", f"{wx},{wy} {ww}x{wh}", p], check=True, capture_output=True, timeout=5)
            else:
                subprocess.run(["grim", "-o", self._wl_bound_output, p], check=True, capture_output=True, timeout=5)
            rgba = ScreenCapture._load_png_rgba(p)
        h, w = rgba.shape[:2]
        sc = float(w) / max(1, self._inplace_win_rect[2]) if self._sway_inplace else 1.0
        ox, oy = 0, 0
        if area is not None:
            ax = max(0, min(self._width - 1, int(area[0])))
            ay = max(0, min(self._height - 1, int(area[1])))
            aw = max(1, min(self._width - ax, int(area[2])))
            ah = max(1, min(self._height - ay, int(area[3])))
            px0 = max(0, min(w - 1, int(round(ax * sc))))
            py0 = max(0, min(h - 1, int(round(ay * sc))))
            px1 = max(px0 + 1, min(w, int(round((ax + aw) * sc))))
            py1 = max(py0 + 1, min(h, int(round((ay + ah) * sc))))
            rgba = np.ascontiguousarray(rgba[py0:py1, px0:px1, :])
            ox, oy, w, h = ax, ay, px1 - px0, py1 - py0
        return Frame(
            rgba=rgba, origin_x=ox, origin_y=oy, width=w, height=h, scale=sc,
            backend=f"grim-bg({self._wl_bound_output})", capture_ms=(time.perf_counter() - t0) * 1000.0,
        )

    def _capture_x11_win(self, area: tuple[int, int, int, int] | None = None) -> Frame:
        t0 = time.perf_counter()
        x11, dpy = self._ensure_host_x11()
        assert x11 and dpy
        _, _, ww, wh = self._x11_win_rect()
        if area is not None:
            ox = max(0, min(ww - 1, int(area[0])))
            oy = max(0, min(wh - 1, int(area[1])))
            w = max(1, min(ww - ox, int(area[2])))
            h = max(1, min(wh - oy, int(area[3])))
        else:
            ox, oy, w, h = 0, 0, ww, wh
        ZPIXMAP = 2
        ALL_PLANES = ctypes.c_ulong(-1).value
        img_ptr = x11.XGetImage(dpy, self._x11_target_wid, ox, oy, w, h, ALL_PLANES, ZPIXMAP)
        if not img_ptr:
            raise RuntimeError(f"XGetImage failed on window {hex(self._x11_target_wid)}")
        try:
            img = img_ptr.contents
            stride = int(img.bytes_per_line)
            if not img.data or stride < w * 4:
                raise RuntimeError(f"Unexpected XImage layout (stride={stride}, w={w})")
            buf = (ctypes.c_uint8 * (stride * h)).from_address(img.data)
            bgra = np.ctypeslib.as_array(buf).reshape((h, stride // 4, 4))[:, :w, :]
            rgba = np.empty((h, w, 4), dtype=np.uint8)
            rgba[:, :, 0] = bgra[:, :, 2]
            rgba[:, :, 1] = bgra[:, :, 1]
            rgba[:, :, 2] = bgra[:, :, 0]
            rgba[:, :, 3] = 255
        finally:
            x11.XDestroyImage(img_ptr)
        return Frame(
            rgba=rgba, origin_x=ox, origin_y=oy, width=w, height=h, scale=1.0,
            backend=f"x11-win({hex(self._x11_target_wid)})", capture_ms=(time.perf_counter() - t0) * 1000.0,
        )

    def move(self, x: int, y: int, *, _synced: bool = False) -> tuple[int, int]:
        if self._mode == "sway-attach" and self.active:
            if not _synced:
                self._sync_sway_placement()
            assert self._wl_lib and self._wl_ctx
            cx = max(0, min(self._width - 1, int(round(x))))
            cy = max(0, min(self._height - 1, int(round(y))))
            ox, oy, ew, eh = self._window_to_output_xy(cx, cy)
            self._wl_lib.agcu_wl_move(self._wl_ctx, ox, oy, ew, eh)
            self._cursor = (cx, cy)
            return cx, cy
        if self._mode == "x11-attach" and self.active:
            x11, dpy = self._ensure_host_x11()
            assert x11 and dpy
            wx, wy, ww, wh = self._x11_win_rect()
            cx = max(0, min(ww - 1, int(round(x))))
            cy = max(0, min(wh - 1, int(round(y))))
            tgt, lx, ly = self._x11_descend_child(cx, cy)
            ev = _XEvent()
            ev.xmotion = _XMotionEvent(
                type=6, send_event=1, display=dpy, window=tgt, root=x11.XDefaultRootWindow(dpy),
                subwindow=0, time=0, x=lx, y=ly, x_root=wx + cx, y_root=wy + cy, state=0, is_hint=b"\x00", same_screen=1,
            )
            x11.XSendEvent(dpy, tgt, 1, 1 << 6, ctypes.byref(ev))
            x11.XFlush(dpy)
            self._cursor = (cx, cy)
            return cx, cy

        if self._mode != "xvfb" or not self.active:
            self.start()
        cx = max(0, min(self._width - 1, int(round(x))))
        cy = max(0, min(self._height - 1, int(round(y))))
        if self._xtst and self._dpy:
            self._xtst.XTestFakeMotionEvent(self._dpy, 0, cx, cy, 0)
            self._x11.XFlush(self._dpy)
        elif shutil.which("xdotool"):
            subprocess.run(["xdotool", "mousemove", str(cx), str(cy)], env=self._env(), check=True, capture_output=True, timeout=2)
        else:
            raise RuntimeError("Neither libXtst nor xdotool is available for Xvfb pointer input")
        self._cursor = (cx, cy)
        return cx, cy

    def _wl_resolve_key(self, token: str) -> tuple[int, int]:
        assert self._wl_lib and self._wl_ctx
        low = token.lower()
        xkb_name = _KEY_TO_XKB.get(low)
        if xkb_name is None and len(token) == 1:
            if "a" <= low <= "z" or "0" <= low <= "9":
                xkb_name = low
        if xkb_name is not None:
            kc = ctypes.c_uint32(0)
            mod = ctypes.c_uint32(0)
            if self._wl_lib.agcu_wl_lookup_keysym(self._wl_ctx, xkb_name.encode("utf-8"), ctypes.byref(kc), ctypes.byref(mod)) == 0:
                return int(kc.value), int(mod.value)
        if low in KEY_CODES:
            return int(KEY_CODES[low]), 0
        kc = ctypes.c_uint32(0)
        mod = ctypes.c_uint32(0)
        if self._wl_lib.agcu_wl_lookup_keysym(self._wl_ctx, token.encode("utf-8"), ctypes.byref(kc), ctypes.byref(mod)) == 0:
            return int(kc.value), int(mod.value)
        raise ValueError(f"Unknown background key name: {token!r}")

    def click(
        self,
        x: int | None = None,
        y: int | None = None,
        *,
        button: str = "left",
        count: int = 1,
        modifiers: list[str] | None = None,
    ) -> tuple[int, int]:
        btn_low = str(button).lower()
        x11_btn_map = {"left": 1, "middle": 2, "right": 3}
        wl_btn_map = {"left": 272, "right": 273, "middle": 274}
        if btn_low not in x11_btn_map:
            raise ValueError(f"Unsupported button: {button!r}")
        n_clicks = max(1, int(count))

        if self._mode == "sway-attach" and self.active:
            self._sync_sway_placement()
            assert self._wl_lib and self._wl_ctx
            restore_to = self._xwayland_focus_enter(will_click=True)
            pos = self.move(x, y, _synced=True) if (x is not None and y is not None) else self._cursor
            mod_codes = [self._wl_resolve_key(m)[0] for m in (modifiers or [])]
            for mc in mod_codes:
                self._wl_lib.agcu_wl_key(self._wl_ctx, mc, 1)
            b = wl_btn_map[btn_low]
            try:
                for i in range(n_clicks):
                    self._wl_lib.agcu_wl_button(self._wl_ctx, b, 1)
                    try:
                        time.sleep(0.012)
                    finally:
                        self._wl_lib.agcu_wl_button(self._wl_ctx, b, 0)
                    if i + 1 < n_clicks:
                        time.sleep(0.045)
            finally:
                for mc in reversed(mod_codes):
                    self._wl_lib.agcu_wl_key(self._wl_ctx, mc, 0)
                self._xwayland_focus_exit(restore_to)
            return pos

        if self._mode == "x11-attach" and self.active:
            x11, dpy = self._ensure_host_x11()
            assert x11 and dpy
            pos = self.move(x, y) if (x is not None and y is not None) else self._cursor
            wx, wy, _, _ = self._x11_win_rect()
            tgt, lx, ly = self._x11_descend_child(pos[0], pos[1])
            b = x11_btn_map[btn_low]
            mask = {1: 0x100, 2: 0x200, 3: 0x400}[b]
            root = x11.XDefaultRootWindow(dpy)
            for i in range(n_clicks):
                ev = _XEvent()
                ev.xbutton = _XButtonEvent(
                    type=4, send_event=1, display=dpy, window=tgt, root=root, subwindow=0,
                    time=0, x=lx, y=ly, x_root=wx + pos[0], y_root=wy + pos[1], state=0, button=b, same_screen=1,
                )
                x11.XSendEvent(dpy, tgt, 1, 1 << 2, ctypes.byref(ev))
                ev.xbutton.type = 5
                ev.xbutton.state = mask
                x11.XSendEvent(dpy, tgt, 1, 1 << 3, ctypes.byref(ev))
                x11.XFlush(dpy)
                if i + 1 < n_clicks:
                    time.sleep(0.04)
            return pos

        if self._mode != "xvfb" or not self.active:
            self.start()
        pos = self.move(x, y) if (x is not None and y is not None) else self._cursor
        self._focus_window_under_cursor()
        b = x11_btn_map[btn_low]
        if self._xtst and self._dpy:
            for i in range(n_clicks):
                self._xtst.XTestFakeButtonEvent(self._dpy, b, 1, 0)
                try:
                    self._x11.XFlush(self._dpy)
                    time.sleep(0.008)
                finally:
                    self._xtst.XTestFakeButtonEvent(self._dpy, b, 0, 0)
                    self._x11.XFlush(self._dpy)
                if i + 1 < n_clicks:
                    time.sleep(0.04)
        elif shutil.which("xdotool"):
            subprocess.run(["xdotool", "click", "--repeat", str(n_clicks), str(b)], env=self._env(), check=True, capture_output=True, timeout=2)
        else:
            raise RuntimeError("Neither libXtst nor xdotool is available for Xvfb click input")
        return pos

    def drag(self, x1: int, y1: int, x2: int, y2: int, *, button: str = "left", duration_ms: int = 120, steps: int = 12) -> tuple[tuple[int, int], tuple[int, int]]:
        btn_low = str(button).lower()
        x11_btn_map = {"left": 1, "middle": 2, "right": 3}
        wl_btn_map = {"left": 272, "right": 273, "middle": 274}
        if btn_low not in x11_btn_map:
            raise ValueError(f"Unsupported button: {button!r}")
        steps = max(2, min(40, int(steps)))
        dt = max(0.004, (duration_ms / 1000.0) / steps)

        if self._mode == "sway-attach" and self.active:
            self._sync_sway_placement()
            assert self._wl_lib and self._wl_ctx
            restore_to = self._xwayland_focus_enter(will_click=True)
            start = self.move(x1, y1, _synced=True)
            b = wl_btn_map[btn_low]
            self._wl_lib.agcu_wl_button(self._wl_ctx, b, 1)
            end = start
            try:
                for i in range(1, steps + 1):
                    t = 0.5 - 0.5 * math.cos(math.pi * i / steps)
                    end = self.move(int(round(x1 + (x2 - x1) * t)), int(round(y1 + (y2 - y1) * t)), _synced=True)
                    time.sleep(dt)
            finally:
                self._wl_lib.agcu_wl_button(self._wl_ctx, b, 0)
                self._xwayland_focus_exit(restore_to)
            return start, end

        if self._mode != "xvfb" or not self.active:
            self.start()
        start = self.move(x1, y1)
        self._focus_window_under_cursor()
        b = x11_btn_map[btn_low]
        if self._xtst and self._dpy:
            self._xtst.XTestFakeButtonEvent(self._dpy, b, 1, 0)
            end = start
            try:
                self._x11.XFlush(self._dpy)
                for i in range(1, steps + 1):
                    t = 0.5 - 0.5 * math.cos(math.pi * i / steps)
                    end = self.move(int(round(x1 + (x2 - x1) * t)), int(round(y1 + (y2 - y1) * t)))
                    time.sleep(dt)
            finally:
                self._xtst.XTestFakeButtonEvent(self._dpy, b, 0, 0)
                self._x11.XFlush(self._dpy)
            return start, end
        if shutil.which("xdotool"):
            env = self._env()
            subprocess.run(["xdotool", "mousedown", str(b)], env=env, check=True, capture_output=True, timeout=2)
            end = start
            try:
                for i in range(1, steps + 1):
                    t = 0.5 - 0.5 * math.cos(math.pi * i / steps)
                    end = self.move(int(round(x1 + (x2 - x1) * t)), int(round(y1 + (y2 - y1) * t)))
                    time.sleep(dt)
            finally:
                subprocess.run(["xdotool", "mouseup", str(b)], env=env, check=False, capture_output=True, timeout=2)
            return start, end
        raise RuntimeError("Neither libXtst nor xdotool is available for Xvfb drag input")

    def scroll(self, direction: str = "down", clicks: int = 5, *, x: int | None = None, y: int | None = None) -> None:
        d = str(direction).lower()
        bmap = {"up": 4, "down": 5, "left": 6, "right": 7}
        if d not in bmap:
            raise ValueError(f"Invalid scroll direction: {direction!r}")
        n = max(1, min(100, int(clicks)))
        if self._mode == "sway-attach" and self.active:
            self._sync_sway_placement()
            assert self._wl_lib and self._wl_ctx
            restore_to = self._xwayland_focus_enter(will_click=False)
            try:
                if x is not None and y is not None:
                    self.move(x, y, _synced=True)
                else:
                    self.move(self._cursor[0], self._cursor[1], _synced=True)
                if d == "down":
                    self._wl_lib.agcu_wl_scroll(self._wl_ctx, 0, n)
                elif d == "up":
                    self._wl_lib.agcu_wl_scroll(self._wl_ctx, 0, -n)
                elif d == "right":
                    self._wl_lib.agcu_wl_scroll(self._wl_ctx, 1, n)
                elif d == "left":
                    self._wl_lib.agcu_wl_scroll(self._wl_ctx, 1, -n)
                else:
                    raise ValueError(f"Invalid scroll direction: {direction!r}")
            finally:
                self._xwayland_focus_exit(restore_to)
            return

        if self._mode == "x11-attach" and self.active:
            b = {"up": 4, "down": 5, "left": 6, "right": 7}.get(d)
            if b is None:
                raise ValueError(f"Invalid scroll direction: {direction!r}")
            pos = self.move(x, y) if (x is not None and y is not None) else self._cursor
            x11, dpy = self._ensure_host_x11()
            assert x11 and dpy
            wx, wy, _, _ = self._x11_win_rect()
            tgt, lx, ly = self._x11_descend_child(pos[0], pos[1])
            root = x11.XDefaultRootWindow(dpy)
            for _ in range(n):
                ev = _XEvent()
                ev.xbutton = _XButtonEvent(
                    type=4, send_event=1, display=dpy, window=tgt, root=root, subwindow=0,
                    time=0, x=lx, y=ly, x_root=wx + pos[0], y_root=wy + pos[1], state=0, button=b, same_screen=1,
                )
                x11.XSendEvent(dpy, tgt, 1, 1 << 2, ctypes.byref(ev))
                ev.xbutton.type = 5
                x11.XSendEvent(dpy, tgt, 1, 1 << 3, ctypes.byref(ev))
            x11.XFlush(dpy)
            return

        if self._mode != "xvfb" or not self.active:
            self.start()
        if x is not None and y is not None:
            self.move(x, y)
        bmap = {"up": 4, "down": 5, "left": 6, "right": 7}
        b = bmap.get(d)
        if b is None:
            raise ValueError(f"Invalid scroll direction: {direction!r}")
        if self._xtst and self._dpy:
            for _ in range(n):
                self._xtst.XTestFakeButtonEvent(self._dpy, b, 1, 0)
                self._xtst.XTestFakeButtonEvent(self._dpy, b, 0, 0)
                self._x11.XFlush(self._dpy)
        elif shutil.which("xdotool"):
            subprocess.run(["xdotool", "click", "--repeat", str(n), str(b)], env=self._env(), check=True, capture_output=True, timeout=2)
        else:
            raise RuntimeError("Neither libXtst nor xdotool is available for Xvfb scroll input")

    def type_text(self, text: str) -> None:
        if not text:
            return
        if self._mode == "sway-attach" and self.active:
            self._sync_sway_placement()
            assert self._wl_lib and self._wl_ctx
            self._sway_ensure_transient_focus()
            restore_to = self._xwayland_focus_enter()
            try:
                for ch in text:
                    rc = self._wl_lib.agcu_wl_type_char(self._wl_ctx, ord(ch), 4500)
                    if rc != 0:
                        hx = f"{ord(ch):x}"
                        self.hotkey("ctrl+shift+u")
                        for hch in hx:
                            self._wl_lib.agcu_wl_type_char(self._wl_ctx, ord(hch), 1500)
                        self._wl_lib.agcu_wl_type_char(self._wl_ctx, 10, 1500)
            finally:
                self._xwayland_focus_exit(restore_to)
            return

        if self._mode == "x11-attach" and self.active:
            x11, dpy = self._ensure_host_x11()
            assert x11 and dpy
            tgt = self._x11_last_child or self._x11_target_wid
            root = x11.XDefaultRootWindow(dpy)
            for ch in text:
                if ch == "\n":
                    sym = 0xFF0D
                elif ch == "\t":
                    sym = 0xFF09
                else:
                    sym = x11.XStringToKeysym(ch.encode("utf-8")) or (0x01000000 | ord(ch))
                kc = x11.XKeysymToKeycode(dpy, sym)
                if not kc:
                    continue
                ev = _XEvent()
                ev.xkey = _XKeyEvent(
                    type=2, send_event=1, display=dpy, window=tgt, root=root, subwindow=0,
                    time=0, x=1, y=1, x_root=1, y_root=1, state=0, keycode=kc, same_screen=1,
                )
                x11.XSendEvent(dpy, tgt, 1, 1, ctypes.byref(ev))
                ev.xkey.type = 3
                x11.XSendEvent(dpy, tgt, 1, 2, ctypes.byref(ev))
            x11.XFlush(dpy)
            return

        if self._mode != "xvfb" or not self.active:
            self.start()
        if shutil.which("xdotool"):
            subprocess.run(["xdotool", "type", "--clearmodifiers", "--delay", "2", "--", text], env=self._env(), check=True, capture_output=True, timeout=10)
            return
        raise RuntimeError("xdotool is required for typing inside Xvfb background sessions")

    def hotkey(self, keys: str | list[str], *, count: int = 1) -> None:
        if self._mode == "sway-attach" and self.active:
            self._sync_sway_placement()
            assert self._wl_lib and self._wl_ctx
            self._sway_ensure_transient_focus()
            tokens = _split_combo_tokens(keys)
            if not tokens:
                raise ValueError("Empty key specification")
            seq: list[int] = []
            for tok in tokens:
                kc, extra_mod = self._wl_resolve_key(tok)
                if extra_mod and extra_mod not in seq:
                    seq.append(extra_mod)
                if kc not in seq:
                    seq.append(kc)
            restore_to = self._xwayland_focus_enter()
            try:
                for _ in range(max(1, int(count))):
                    for kc in seq:
                        self._wl_lib.agcu_wl_key(self._wl_ctx, kc, 1)
                        time.sleep(0.004)
                    time.sleep(0.008)
                    for kc in reversed(seq):
                        self._wl_lib.agcu_wl_key(self._wl_ctx, kc, 0)
                        time.sleep(0.004)
            finally:
                self._xwayland_focus_exit(restore_to)
            return

        if self._mode == "x11-attach" and self.active:
            x11, dpy = self._ensure_host_x11()
            assert x11 and dpy
            tgt = self._x11_last_child or self._x11_target_wid
            root = x11.XDefaultRootWindow(dpy)
            tokens = _split_combo_tokens(keys)
            mod_bits = {"ctrl": 4, "control": 4, "lctrl": 4, "rctrl": 4, "shift": 1, "lshift": 1, "rshift": 1, "alt": 8, "lalt": 8, "super": 64}
            state = 0
            main_toks: list[str] = []
            for t in tokens:
                low = t.lower()
                if low in mod_bits:
                    state |= mod_bits[low]
                else:
                    main_toks.append(t)
            for _ in range(max(1, int(count))):
                for mt in main_toks:
                    xs_name = _KEY_TO_XKB.get(mt.lower(), mt)
                    sym = x11.XStringToKeysym(xs_name.encode("utf-8"))
                    kc = x11.XKeysymToKeycode(dpy, sym) if sym else 0
                    if kc:
                        ev = _XEvent()
                        ev.xkey = _XKeyEvent(
                            type=2, send_event=1, display=dpy, window=tgt, root=root, subwindow=0,
                            time=0, x=1, y=1, x_root=1, y_root=1, state=state, keycode=kc, same_screen=1,
                        )
                        x11.XSendEvent(dpy, tgt, 1, 1, ctypes.byref(ev))
                        ev.xkey.type = 3
                        x11.XSendEvent(dpy, tgt, 1, 2, ctypes.byref(ev))
            x11.XFlush(dpy)
            return

        if self._mode != "xvfb" or not self.active:
            self.start()
        if not shutil.which("xdotool"):
            raise RuntimeError("xdotool is required for hotkeys inside Xvfb background sessions")
        combo = to_x11_combo(keys)
        for _ in range(max(1, int(count))):
            subprocess.run(["xdotool", "key", "--clearmodifiers", combo], env=self._env(), check=True, capture_output=True, timeout=3)
