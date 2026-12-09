#!/usr/bin/env python3
"""Silent Sway background proxy tab that keeps an off-screen window visible in its original workspace tab bar.

When the user switches to this tab, it immediately moves the real window back into the original
workspace, focuses it for the user, and exits so the user can inspect or take over at any time.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys

os.environ["GDK_BACKEND"] = "wayland"

import gi
gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, GLib, Gtk


def main() -> int:
    if len(sys.argv) < 8:
        return 2
    app_id = sys.argv[1]
    con_id = sys.argv[2]
    orig_ws = sys.argv[3]
    orig_border = sys.argv[4]
    orig_bw = int(sys.argv[5])
    orig_floating = sys.argv[6] == "1"
    title = sys.argv[7]

    GLib.set_prgname(app_id)
    win = Gtk.Window(title=f"{title} [AI Background]")
    win.set_default_size(800, 450)
    win.set_decorated(False)

    css = Gtk.CssProvider()
    css.load_from_data(b"window { background-color: #12151c; } label { color: #e5e7eb; font-size: 16px; }")
    Gtk.StyleContext.add_provider_for_screen(
        Gdk.Screen.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
    )
    lbl = Gtk.Label(label=f"Switching to {title}...")
    win.add(lbl)

    armed = [False]
    swapped = [False]

    def swap_back(*_args) -> bool:
        if not armed[0] or swapped[0]:
            return False
        swapped[0] = True
        cmds = [f"[con_id={con_id}] move container to workspace {json.dumps(orig_ws)}"]
        if orig_border == "pixel":
            cmds.append(f"[con_id={con_id}] border pixel {orig_bw}")
        elif orig_border in ("normal", "none", "csd"):
            cmds.append(f"[con_id={con_id}] border {orig_border}")
        if orig_floating:
            cmds.append(f"[con_id={con_id}] floating enable")
        cmds.append(f"[con_id={con_id}] focus")
        try:
            subprocess.run(["swaymsg", "; ".join(cmds)], capture_output=True, timeout=2)
        except Exception:
            pass
        Gtk.main_quit()
        return False

    def on_active(w, _pspec) -> None:
        if w.is_active():
            swap_back()

    def arm() -> bool:
        armed[0] = True
        if win.is_active():
            swap_back()
        return False

    win.connect("focus-in-event", swap_back)
    win.connect("notify::is-active", on_active)
    win.connect("destroy", lambda *_: Gtk.main_quit())
    signal.signal(signal.SIGTERM, lambda *_: GLib.idle_add(Gtk.main_quit))
    signal.signal(signal.SIGINT, lambda *_: GLib.idle_add(Gtk.main_quit))

    win.show_all()
    GLib.timeout_add(150, arm)
    Gtk.main()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
