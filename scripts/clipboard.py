"""Sub-millisecond Linux clipboard backend (KDE Klipper DBus, wl-clipboard, xclip/xsel)."""

from __future__ import annotations

import os
import shutil
import subprocess

DEFAULT_MAX_CLIPBOARD_BYTES = 4 * 1024 * 1024  # 4 MiB
DEFAULT_CLIPBOARD_GET_MAX_CHARS = 200_000


def max_clipboard_bytes() -> int:
    """Return configured COMPUTER_USE_MAX_CLIPBOARD_BYTES limit (default 4 MiB; 0 disables cap)."""
    raw = os.environ.get("COMPUTER_USE_MAX_CLIPBOARD_BYTES", "").strip()
    if not raw:
        return DEFAULT_MAX_CLIPBOARD_BYTES
    try:
        val = int(raw)
    except ValueError:
        return DEFAULT_MAX_CLIPBOARD_BYTES
    if val < 0:
        return DEFAULT_MAX_CLIPBOARD_BYTES
    return val


def validate_clipboard_text(text: str, *, max_bytes: int | None = None) -> str:
    """Validate text before writing to the clipboard (rejects embedded NUL bytes and oversized payloads)."""
    if not isinstance(text, str):
        raise ValueError(f"Clipboard text must be a string, got {type(text).__name__}")
    if "\x00" in text:
        raise ValueError("Clipboard text must not contain embedded NUL (\\x00) bytes")
    limit = max_clipboard_bytes() if max_bytes is None else max(0, int(max_bytes))
    if limit > 0:
        encoded_len = len(text.encode("utf-8"))
        if encoded_len > limit:
            raise ValueError(
                f"Clipboard text exceeds maximum size ({encoded_len} bytes > {limit} bytes; "
                f"set COMPUTER_USE_MAX_CLIPBOARD_BYTES to adjust)"
            )
    return text


class Clipboard:
    """Fast clipboard read/write using Klipper DBus (~0.2 ms) with Wayland/X11 fallbacks."""

    def __init__(self, session_bus=None):
        self._bus = session_bus
        self._klipper = None
        self._backend = self._detect()

    def _detect(self) -> str:
        if self._try_klipper() is not None:
            return "klipper-dbus"
        if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-copy") and shutil.which("wl-paste"):
            return "wl-clipboard"
        if os.environ.get("DISPLAY") and shutil.which("xclip"):
            return "xclip"
        if os.environ.get("DISPLAY") and shutil.which("xsel"):
            return "xsel"
        return "unavailable"

    def _try_klipper(self):
        if self._klipper is not None:
            return self._klipper
        try:
            import dbus
            bus = self._bus or dbus.SessionBus()
            proxy = bus.get_object("org.kde.klipper", "/klipper")
            iface = dbus.Interface(proxy, "org.kde.klipper.klipper")
            iface.getClipboardContents()
            self._klipper = iface
            return iface
        except Exception:
            return None

    @property
    def backend(self) -> str:
        return self._backend

    def get_text(self) -> str:
        last_err: Exception | None = None
        if self._backend == "klipper-dbus":
            k = self._try_klipper()
            if k is not None:
                try:
                    return str(k.getClipboardContents())
                except Exception as exc:
                    self._klipper = None
                    last_err = exc
        if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-paste"):
            try:
                r = subprocess.run(["wl-paste", "--no-newline"], capture_output=True, text=True, timeout=2)
                if self._backend == "klipper-dbus":
                    self._backend = "wl-clipboard"
                return r.stdout if r.returncode == 0 else ""
            except (OSError, subprocess.SubprocessError) as exc:
                last_err = exc
        if os.environ.get("DISPLAY") and shutil.which("xclip"):
            try:
                r = subprocess.run(["xclip", "-selection", "clipboard", "-o"], capture_output=True, text=True, timeout=2)
                if self._backend == "klipper-dbus":
                    self._backend = "xclip"
                return r.stdout if r.returncode == 0 else ""
            except (OSError, subprocess.SubprocessError) as exc:
                last_err = exc
        if os.environ.get("DISPLAY") and shutil.which("xsel"):
            try:
                r = subprocess.run(["xsel", "--clipboard", "--output"], capture_output=True, text=True, timeout=2)
                if self._backend == "klipper-dbus":
                    self._backend = "xsel"
                return r.stdout if r.returncode == 0 else ""
            except (OSError, subprocess.SubprocessError) as exc:
                last_err = exc
        if last_err is not None:
            raise RuntimeError(f"No working clipboard backend available: {last_err}") from last_err
        raise RuntimeError("No clipboard backend available")

    def set_text(self, text: str) -> None:
        validate_clipboard_text(text)
        last_err: Exception | None = None
        if self._backend == "klipper-dbus":
            k = self._try_klipper()
            if k is not None:
                try:
                    k.setClipboardContents(text)
                    return
                except Exception as exc:
                    self._klipper = None
                    last_err = exc
        # Use DEVNULL for stdout/stderr: xclip/wl-copy fork a selection owner daemon that inherits open pipes!
        if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-copy"):
            try:
                if text == "":
                    subprocess.run(
                        ["wl-copy", "--clear"], check=True,
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2,
                    )
                else:
                    subprocess.run(
                        ["wl-copy"], input=text, text=True, check=True,
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2,
                    )
                if self._backend == "klipper-dbus":
                    self._backend = "wl-clipboard"
                return
            except (OSError, subprocess.SubprocessError) as exc:
                last_err = exc
        if os.environ.get("DISPLAY") and shutil.which("xclip"):
            try:
                subprocess.run(
                    ["xclip", "-selection", "clipboard", "-i"], input=text, text=True, check=True,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2,
                )
                if self._backend == "klipper-dbus":
                    self._backend = "xclip"
                return
            except (OSError, subprocess.SubprocessError) as exc:
                last_err = exc
        if os.environ.get("DISPLAY") and shutil.which("xsel"):
            try:
                subprocess.run(
                    ["xsel", "--clipboard", "--input"], input=text, text=True, check=True,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2,
                )
                if self._backend == "klipper-dbus":
                    self._backend = "xsel"
                return
            except (OSError, subprocess.SubprocessError) as exc:
                last_err = exc
        if last_err is not None:
            raise RuntimeError(f"No working clipboard backend available: {last_err}") from last_err
        raise RuntimeError("No clipboard backend available")

    def clear(self) -> None:
        self.set_text("")
