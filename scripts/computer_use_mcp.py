#!/usr/bin/env python3
"""Fast cross-platform Computer Use MCP server for Linux (Wayland/X11), Windows 10/11, and macOS.

Highlights:
- Linux capture: Direct org.kde.KWin.ScreenShot2 Unix FD pipe (~3.5 ms) + Cairo bilinear scale
  + AVX2 libturbojpeg zero-copy encode (~1.5 ms -> ~5.2 ms full-screen JPEG). Fallbacks:
  GdkPixbuf (glycin-compatible), grim, spectacle, maim, scrot.
- Windows capture: Per-Monitor DPI v2 GDI BitBlt + PrintWindow (for occluded background windows)
  + TurboJPEG or built-in Windows GDI+ zero-dep JPEG/PNG encoder with crisp 5x7 bitmap labels.
- macOS capture: CoreGraphics CGWindowListCreateImage (with /usr/sbin/screencapture ScreenCaptureKit
  fallback for macOS 15+ Sequoia / 26+), CGBitmapContext bilinear scale, Homebrew libturbojpeg or
  built-in Apple ImageIO JPEG/PNG encoder, Retina HiDPI scale tracking, and 5x7 bitmap labels.
- Independent AI Cursor + Smooth Glide: Custom click-through cyan AI pointer & animated click
  ripples (Wayland zwlr_layer_shell_v1 / Win32 WS_EX_LAYERED+WDA_EXCLUDEFROMCAPTURE / macOS AppKit
  NSWindow+NSWindowSharingNone) that smoothly glides while preserving your physical mouse position.
- Background Computer Use: Sway/Wayland hybrid window-attach (ext-image-copy-capture-v1 +
  ext-transient-seat-v1 + HEADLESS proxy tab), X11 window-attach, and isolated Xvfb (Linux),
  child-HWND PrintWindow + PostMessageW (Windows), and occluded CGWindowList + AXPress /
  CGEventPostToPid (macOS).
- Semantic Accessibility: AT-SPI2 (Linux), native MTA IUIAutomation COM (Windows), and native
  ApplicationServices AXUIElement (macOS) with stable [ref] IDs, AX_DIFF, and mouse-free actions.
"""

from __future__ import annotations

import argparse
import base64
import copy
from datetime import datetime, timezone
import importlib
import json
import math
import os
import sys
# Must be set BEFORE importing numpy/libgomp/libtesseract to prevent 16-thread OpenMP thrashing across 8 OCR workers (~5-16x faster OCR)
if "numpy" not in sys.modules and "fast_ocr" not in sys.modules:
    os.environ.setdefault("OMP_THREAD_LIMIT", "1")
    if os.environ.get("OMP_THREAD_LIMIT") == "1":
        os.environ["_AGCU_OMP_CLEAN"] = "1"
import platform
import re
import shlex
import stat
import statistics
import tempfile
import threading
import time
from typing import Any

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from capture import Frame, crop_frame_logical
from clipboard import DEFAULT_CLIPBOARD_GET_MAX_CHARS, validate_clipboard_text
from cursor_overlay import CursorOverlay
from doctor import (
    collect_doctor_report as collect_doctor_report,
    format_doctor_text as format_doctor_text,
    run_doctor as _run_doctor_impl,
)
from fast_ocr import (
    FastOCR,
    format_ocr_compact,
    group_ocr_lines,
    match_all_ocr_phrases as match_all_ocr_phrases,
    match_ocr_phrase,
    normalize_near_spec as normalize_near_spec,
    select_ocr_match as select_ocr_match,
    select_spatial_match as select_spatial_match,
    validate_occurrence as validate_occurrence,
)
from policy import (
    ALLOW_APPS_ENV as ALLOW_APPS_ENV,
    DENY_APPS_ENV as DENY_APPS_ENV,
    VALID_POLICY_KINDS as VALID_POLICY_KINDS,
    AppPolicy,
    PolicyDecision,
    PolicyViolationError,
    check_app_policy as check_app_policy,
    detect_policy_target_kind as detect_policy_target_kind,
    enforce_app_policy as enforce_app_policy,
    evaluate_policy_target as evaluate_policy_target,
    extract_command_basename as extract_command_basename,
    format_policy_check_text as format_policy_check_text,
    parse_policy_patterns as parse_policy_patterns,
    run_check_policy as run_check_policy,
)
from trace_stats import (
    DEFAULT_LATENCY_THRESHOLD_PCT as DEFAULT_LATENCY_THRESHOLD_PCT,
    MAX_EXPORT_TRACE_BYTES as MAX_EXPORT_TRACE_BYTES,
    VALID_TIMELINE_FORMATS as VALID_TIMELINE_FORMATS,
    analyze_audit_log as analyze_audit_log,
    analyze_trace_file as analyze_trace_file,
    build_trace_timeline as build_trace_timeline,
    compute_percentile as compute_percentile,
    diff_trace_files as diff_trace_files,
    extract_steps_from_trace as extract_steps_from_trace,
    filter_trace_file as filter_trace_file,
    format_audit_summary_text as format_audit_summary_text,
    format_trace_diff_text as format_trace_diff_text,
    format_trace_stats_text as format_trace_stats_text,
    format_trace_timeline_html as format_trace_timeline_html,
    format_trace_timeline_text as format_trace_timeline_text,
    merge_trace_files as merge_trace_files,
    parse_op_filter as parse_op_filter,
    run_audit_summary as run_audit_summary,
    run_diff_traces as run_diff_traces,
    run_filter_trace as run_filter_trace,
    run_merge_traces as run_merge_traces,
    run_trace_stats as run_trace_stats,
    run_trace_timeline as run_trace_timeline,
    write_json_atomic as write_json_atomic,
    write_jsonl_atomic as write_jsonl_atomic,
)
from uinput_driver import _split_combo_tokens

SERVER_NAME = "computer-use"
SERVER_VERSION = "2.21.0"
PROTOCOL_VERSION = "2024-11-05"

_LINUX_SHIFT_V_TERMINALS = (
    "konsole", "kitty", "alacritty", "wezterm", "foot", "ghostty",
    "gnome-terminal", "tilix", "terminator", "xfce4-terminal", "xterm", "urxvt", "st", "mintty",
)
_WIN_SHIFT_V_TERMINALS = ("windowsterminal", "wezterm", "alacritty", "kitty", "mintty")

SERVER_INSTRUCTIONS = (
    "Fast native Linux, Windows, and macOS Computer Use MCP server. Minimize LLM turns: chain full "
    "workflows inside ONE desktop_act call using launch, focus, open_url, wait_and_click, click_and_type, "
    "click(text=...), keys, repeat, and wait(change=true, timeout_ms=800) with observe='none' on intermediate "
    "bursts. Text targets resolve locally via AX/UIA/AXUIElement + 8-thread parallel OCR, and sparse-AX apps "
    "(Discord, Brave, Electron, VS Code) return inline [x,y] OCR_TEXT without offloading screenshots to disk "
    "(pass mode='vision' or screenshot=true only for textless icons). Never insert blind 400-1000 ms sleeps "
    "between UI steps; use wait_and_click or wait(change=true). Moving your mouse does not abort by default."
)


def _init_session_bus():
    if sys.platform in ("win32", "darwin"):
        return None
    try:
        from dbus.mainloop.glib import DBusGMainLoop
        import dbus

        DBusGMainLoop(set_as_default=True)
        return dbus.SessionBus()
    except Exception:
        return None


def _clamp(val: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, val))


def _opt_int(val: Any, default: int) -> int:
    """Coerce an optional MCP integer parameter, falling back to default on JSON null."""
    if val is None:
        return default
    if isinstance(val, bool):
        raise ValueError(f"Expected integer, got boolean {val!r}")
    try:
        return int(val)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"Expected integer, got {val!r}") from exc


def _opt_float(val: Any, default: float) -> float:
    """Coerce an optional MCP numeric parameter, falling back to default on JSON null."""
    if val is None:
        return default
    if isinstance(val, bool):
        raise ValueError(f"Expected number, got boolean {val!r}")
    try:
        out = float(val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Expected number, got {val!r}") from exc
    if not math.isfinite(out):
        raise ValueError(f"Expected finite number, got {val!r}")
    return out


def _opt_bool(val: Any, default: bool) -> bool:
    """Coerce an optional MCP boolean parameter, falling back to default on JSON null."""
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
    return bool(val)


def _opt_str(val: Any, default: str) -> str:
    """Coerce an optional MCP string parameter, falling back to default on JSON null."""
    if val is None:
        return default
    return str(val)


def _env_int(name: str, default: int, *, min_val: int = 0) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
        return max(min_val, val)
    except ValueError:
        return default


_AUDIT_DEFAULT_MAX_BYTES = 5 * 1024 * 1024  # 5 MiB
_AUDIT_DEFAULT_BACKUPS = 3

_FOREGROUND_ACT_OPS = frozenset({
    "click", "click_and_type", "wait_and_click", "wait_any", "wait_window", "wait_stable", "wait_clipboard", "set_clipboard", "scroll_until", "assert_text", "assert_gone", "assert_window", "assert_clipboard", "open_url", "keys", "repeat",
    "move", "hover", "drag", "scroll", "type", "key", "hotkey", "press",
    "ax_action", "focus", "window", "launch", "wait", "screenshot",
})
_BACKGROUND_ACT_OPS = frozenset({
    "click", "click_and_type", "wait_and_click", "wait_any", "wait_window", "wait_stable", "wait_clipboard", "set_clipboard", "scroll_until", "assert_text", "assert_gone", "assert_window", "assert_clipboard", "keys", "repeat",
    "move", "hover", "drag", "scroll", "type", "key", "hotkey", "press",
    "launch", "wait", "screenshot",
})
_VALID_ASSERT_MATCH_MODES = frozenset({"substring", "exact", "regex"})
_VALID_MOUSE_BUTTONS = frozenset({"left", "right", "middle"})
_VALID_SCROLL_DIRECTIONS = frozenset({"up", "down", "left", "right"})
_VALID_TYPE_MODES = frozenset({"auto", "paste", "keys"})
_VALID_COORD_SCOPES = frozenset({"screen", "active", "last_image"})
_MAX_REPEAT_DEPTH = 2
_MAX_REPEAT_COUNT = 200
_MAX_EXPANDED_ACT_STEPS = 1000
_MAX_STEP_RETRY_ATTEMPTS = 5
_MAX_STEP_RETRY_DELAY_MS = 2000
_DEFAULT_STEP_RETRY_DELAY_MS = 100
_TRACE_SCHEMA_VERSION = 1
_TRACE_ALWAYS_REDACT_KEYS = frozenset({"value", "type_text", "clipboard", "password", "secret", "token"})
_TRACE_TEXT_REDACT_OPS = frozenset({"type", "click_and_type", "assert_clipboard", "wait_clipboard", "set_clipboard"})

_OPTIONAL_SKIP_SUBSTRINGS = (
    "not found",
    "did not appear",
    "timed out",
    "no ax or ocr element matched",
    "unknown or stale ref",
    "no candidate matched",
    "anchor text",
    "window not found",
    "no longer exists",
    "out of range",
)


class TargetNotFoundError(ValueError):
    """Raised at runtime when an AX/OCR text target, spatial anchor, occurrence, or ref is not found."""


def validate_optional_flag(raw: Any) -> bool:
    """Validate optional step flag (must be bool when provided)."""
    if raw is None:
        return False
    if isinstance(raw, bool):
        return raw
    raise ValueError(f"'optional' must be a boolean, got {type(raw).__name__}")


def normalize_assert_match_mode(step: dict[str, Any], *, pattern: str, case_sensitive: bool = False) -> str:
    """Validate and resolve match mode ('substring', 'exact', or 'regex') for assert_gone."""
    raw_match = step.get("match")
    raw_exact = step.get("exact")
    raw_regex = step.get("regex")

    if raw_exact is not None and not isinstance(raw_exact, bool):
        raise ValueError(f"'exact' must be a boolean, got {type(raw_exact).__name__}")
    if raw_regex is not None and not isinstance(raw_regex, bool):
        raise ValueError(f"'regex' must be a boolean, got {type(raw_regex).__name__}")
    if raw_exact is True and raw_regex is True:
        raise ValueError("Cannot combine 'exact=true' and 'regex=true'")

    match_str: str | None = None
    if raw_match is not None:
        if not isinstance(raw_match, str) or not raw_match.strip():
            raise ValueError("'match' must be one of: substring, exact, regex")
        match_str = raw_match.strip().lower()
        if match_str not in _VALID_ASSERT_MATCH_MODES:
            raise ValueError(f"Unsupported match mode: {raw_match!r} (expected substring, exact, or regex)")
        if raw_exact is True and match_str != "exact":
            raise ValueError(f"Cannot combine 'exact=true' with match={match_str!r}")
        if raw_regex is True and match_str != "regex":
            raise ValueError(f"Cannot combine 'regex=true' with match={match_str!r}")

    if raw_regex is True or match_str == "regex":
        mode = "regex"
    elif raw_exact is True or match_str == "exact":
        mode = "exact"
    else:
        mode = "substring"

    if mode == "regex":
        flags = 0 if case_sensitive else re.IGNORECASE
        try:
            re.compile(pattern, flags)
        except re.error as exc:
            raise ValueError(f"Invalid regex pattern {pattern!r}: {exc}") from exc
    return mode


def _normalize_window_match_spec(step: dict[str, Any], *, op_name: str) -> dict[str, Any]:
    """Validate shared window match fields (app/title, absent, case_sensitive, match)."""
    raw_app = step.get("app")
    raw_title = step.get("title")
    if raw_app is not None and (not isinstance(raw_app, str) or not raw_app.strip()):
        raise ValueError(f"{op_name} 'app' must be a non-empty string when provided")
    if raw_title is not None and (not isinstance(raw_title, str) or not raw_title.strip()):
        raise ValueError(f"{op_name} 'title' must be a non-empty string when provided")
    app_q = raw_app.strip() if isinstance(raw_app, str) else None
    title_q = raw_title.strip() if isinstance(raw_title, str) else None
    if app_q is None and title_q is None:
        raise ValueError(f"{op_name} requires at least one of 'app' or 'title'")

    raw_absent = step.get("absent")
    if raw_absent is not None and not isinstance(raw_absent, bool):
        raise ValueError(f"{op_name} 'absent' must be a boolean, got {type(raw_absent).__name__}")
    absent_flag = bool(raw_absent) if raw_absent is not None else False

    raw_cs = step.get("case_sensitive")
    if raw_cs is not None and not isinstance(raw_cs, bool):
        raise ValueError(f"{op_name} 'case_sensitive' must be a boolean, got {type(raw_cs).__name__}")
    cs_flag = bool(raw_cs) if raw_cs is not None else False

    # Validate match mode and compile any regex patterns upfront
    first_pat = app_q if app_q is not None else (title_q or "")
    match_mode = normalize_assert_match_mode(step, pattern=first_pat, case_sensitive=cs_flag)
    if match_mode == "regex" and app_q is not None and title_q is not None:
        flags = 0 if cs_flag else re.IGNORECASE
        try:
            re.compile(title_q, flags)
        except re.error as exc:
            raise ValueError(f"Invalid regex pattern {title_q!r}: {exc}") from exc

    return {
        "app": app_q,
        "title": title_q,
        "absent": absent_flag,
        "case_sensitive": cs_flag,
        "match": match_mode,
    }


def normalize_assert_window_spec(step: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize assert_window step parameters (app/title, absent, case_sensitive, match)."""
    return _normalize_window_match_spec(step, op_name="assert_window")


def _normalize_poll_timeout_params(
    step: dict[str, Any],
    *,
    op_name: str,
    default_timeout_ms: int,
    default_poll_ms: float = 25.0,
) -> tuple[int, float]:
    """Validate and normalize finite non-negative timeout_ms and poll_ms parameters."""
    raw_timeout = step.get("timeout_ms")
    if raw_timeout is None:
        timeout_ms = default_timeout_ms
    elif isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)):
        raise ValueError(f"{op_name} 'timeout_ms' must be a number >= 0, got {type(raw_timeout).__name__}")
    elif not math.isfinite(float(raw_timeout)) or float(raw_timeout) < 0:
        raise ValueError(f"{op_name} 'timeout_ms' must be finite and >= 0, got {raw_timeout!r}")
    else:
        timeout_ms = int(round(float(raw_timeout)))

    raw_poll = step.get("poll_ms")
    if raw_poll is None:
        poll_ms = default_poll_ms
    elif isinstance(raw_poll, bool) or not isinstance(raw_poll, (int, float)):
        raise ValueError(f"{op_name} 'poll_ms' must be a number >= 0, got {type(raw_poll).__name__}")
    elif not math.isfinite(float(raw_poll)) or float(raw_poll) < 0:
        raise ValueError(f"{op_name} 'poll_ms' must be finite and >= 0, got {raw_poll!r}")
    else:
        poll_ms = float(raw_poll)

    return timeout_ms, poll_ms


def normalize_wait_window_spec(step: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize wait_window parameters (app/title, absent, case_sensitive, match, timeout_ms, poll_ms)."""
    spec = _normalize_window_match_spec(step, op_name="wait_window")
    timeout_ms, poll_ms = _normalize_poll_timeout_params(
        step, op_name="wait_window", default_timeout_ms=3000, default_poll_ms=25.0,
    )
    spec["timeout_ms"] = timeout_ms
    spec["poll_ms"] = poll_ms
    return spec


def normalize_wait_stable_spec(step: dict[str, Any], *, background: bool = False) -> dict[str, Any]:
    """Validate and normalize wait_stable parameters (stable_ms, timeout_ms, poll_ms, threshold_pct, scope, area, window filters)."""
    raw_stable = step.get("stable_ms")
    if raw_stable is None:
        stable_ms = 350
    elif isinstance(raw_stable, bool) or not isinstance(raw_stable, (int, float)):
        raise ValueError(f"wait_stable 'stable_ms' must be a number >= 0, got {type(raw_stable).__name__}")
    elif not math.isfinite(float(raw_stable)) or float(raw_stable) < 0:
        raise ValueError(f"wait_stable 'stable_ms' must be finite and >= 0, got {raw_stable!r}")
    else:
        stable_ms = int(round(float(raw_stable)))

    raw_timeout = step.get("timeout_ms")
    if raw_timeout is None:
        timeout_ms = 5000
    elif isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)):
        raise ValueError(f"wait_stable 'timeout_ms' must be a number >= 0, got {type(raw_timeout).__name__}")
    elif not math.isfinite(float(raw_timeout)) or float(raw_timeout) < 0:
        raise ValueError(f"wait_stable 'timeout_ms' must be finite and >= 0, got {raw_timeout!r}")
    else:
        timeout_ms = int(round(float(raw_timeout)))

    raw_poll = step.get("poll_ms")
    if raw_poll is None:
        poll_ms = 40.0
    elif isinstance(raw_poll, bool) or not isinstance(raw_poll, (int, float)):
        raise ValueError(f"wait_stable 'poll_ms' must be a number >= 0, got {type(raw_poll).__name__}")
    elif not math.isfinite(float(raw_poll)) or float(raw_poll) < 0:
        raise ValueError(f"wait_stable 'poll_ms' must be finite and >= 0, got {raw_poll!r}")
    else:
        poll_ms = float(raw_poll)

    raw_thresh = step.get("threshold_pct")
    if raw_thresh is None:
        threshold_pct = 0.15
    elif isinstance(raw_thresh, bool) or not isinstance(raw_thresh, (int, float)):
        raise ValueError(f"wait_stable 'threshold_pct' must be a number in [0, 100], got {type(raw_thresh).__name__}")
    elif not math.isfinite(float(raw_thresh)) or not (0.0 <= float(raw_thresh) <= 100.0):
        raise ValueError(f"wait_stable 'threshold_pct' must be finite in [0, 100], got {raw_thresh!r}")
    else:
        threshold_pct = float(raw_thresh)

    for fk in ("window_id", "app", "title"):
        rv = step.get(fk)
        if rv is not None and not isinstance(rv, str):
            raise ValueError(f"wait_stable '{fk}' must be a string, got {type(rv).__name__}")
    win_id = _opt_str(step.get("window_id"), "") or None
    app_q = _opt_str(step.get("app"), "") or None
    title_q = _opt_str(step.get("title"), "") or None

    raw_scope = step.get("scope")
    if raw_scope is None:
        if step.get("area") is not None:
            scope = "area"
        elif not background and any(v is not None for v in (win_id, app_q, title_q)):
            scope = "window"
        else:
            scope = "screen"
    elif not isinstance(raw_scope, str):
        raise ValueError(f"wait_stable 'scope' must be a string, got {type(raw_scope).__name__}")
    else:
        scope = raw_scope.strip().lower() or "screen"

    valid_scopes = ("screen", "area") if background else ("screen", "active", "window", "area")
    if scope not in valid_scopes:
        raise ValueError(
            f"Unsupported wait_stable scope for {'background' if background else 'foreground'}: {scope!r}"
        )

    area = DesktopEngine._parse_area(step.get("area"), required=(scope == "area"))
    if scope == "window" and not any(v is not None for v in (win_id, app_q, title_q)):
        raise ValueError("wait_stable with scope='window' requires at least one of 'window_id', 'app', or 'title'")

    return {
        "stable_ms": stable_ms,
        "timeout_ms": timeout_ms,
        "poll_ms": poll_ms,
        "threshold_pct": threshold_pct,
        "scope": scope,
        "area": area,
        "window_id": win_id,
        "app": app_q,
        "title": title_q,
    }


def _normalize_clipboard_match_spec(step: dict[str, Any], *, op_name: str) -> dict[str, Any]:
    """Validate and normalize shared clipboard matching parameters for assert_clipboard and wait_clipboard."""
    raw_q = step.get("text")
    if not isinstance(raw_q, str) or not raw_q.strip():
        raise ValueError(f"{op_name} requires a non-empty 'text' string")

    raw_absent = step.get("absent")
    if raw_absent is not None and not isinstance(raw_absent, bool):
        raise ValueError(f"{op_name} 'absent' must be a boolean, got {type(raw_absent).__name__}")
    absent_flag = bool(raw_absent) if raw_absent is not None else False

    raw_cs = step.get("case_sensitive")
    if raw_cs is not None and not isinstance(raw_cs, bool):
        raise ValueError(f"{op_name} 'case_sensitive' must be a boolean, got {type(raw_cs).__name__}")
    cs_flag = bool(raw_cs) if raw_cs is not None else False

    match_mode = normalize_assert_match_mode(step, pattern=raw_q, case_sensitive=cs_flag)
    return {
        "text": raw_q,
        "absent": absent_flag,
        "case_sensitive": cs_flag,
        "match": match_mode,
    }


def normalize_assert_clipboard_spec(step: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize assert_clipboard parameters (text, match/exact/regex, case_sensitive, absent)."""
    return _normalize_clipboard_match_spec(step, op_name="assert_clipboard")


def normalize_wait_clipboard_spec(step: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize wait_clipboard parameters (text, match/exact/regex, case_sensitive, absent, timeout_ms, poll_ms)."""
    spec = _normalize_clipboard_match_spec(step, op_name="wait_clipboard")
    timeout_ms, poll_ms = _normalize_poll_timeout_params(
        step, op_name="wait_clipboard", default_timeout_ms=2500, default_poll_ms=25.0,
    )
    spec["timeout_ms"] = timeout_ms
    spec["poll_ms"] = poll_ms
    return spec


def normalize_set_clipboard_spec(step: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize set_clipboard parameters (action: 'set'|'clear', clear, text/value)."""
    raw_clear = step.get("clear")
    if raw_clear is not None and not isinstance(raw_clear, bool):
        raise ValueError(f"set_clipboard 'clear' must be a boolean, got {type(raw_clear).__name__}")

    raw_action = step.get("action")
    if raw_action is not None:
        if not isinstance(raw_action, str) or not raw_action.strip():
            raise ValueError("set_clipboard 'action' must be 'set' or 'clear'")
        action = raw_action.strip().lower()
        if action not in ("set", "clear"):
            raise ValueError(f"Unsupported set_clipboard action: {action!r} (expected 'set' or 'clear')")
        if raw_clear is True and action == "set":
            raise ValueError("set_clipboard cannot combine clear=True with action='set'")
    else:
        action = "clear" if raw_clear else "set"

    if action == "clear":
        return {"action": "clear", "text": ""}

    raw_text = step.get("text") if step.get("text") is not None else step.get("value")
    if raw_text is None:
        raise ValueError("set_clipboard requires 'text' when action='set'")
    if not isinstance(raw_text, str):
        raise ValueError(f"set_clipboard 'text' must be a string, got {type(raw_text).__name__}")
    validate_clipboard_text(raw_text)
    return {"action": "set", "text": raw_text}


def normalize_scroll_until_spec(step: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize scroll_until parameters (text/target, absent, direction, clicks, max_scrolls, delay_ms, click, area, near, occurrence)."""
    raw_q = step.get("text") if step.get("text") is not None else step.get("target")
    if not isinstance(raw_q, str) or not raw_q.strip():
        raise ValueError("scroll_until requires a non-empty 'text' string")
    q = raw_q.strip()

    raw_absent = step.get("absent")
    if raw_absent is not None and not isinstance(raw_absent, bool):
        raise ValueError(f"scroll_until 'absent' must be a boolean, got {type(raw_absent).__name__}")
    absent_flag = bool(raw_absent) if raw_absent is not None else False

    raw_cs = step.get("case_sensitive")
    if raw_cs is not None and not isinstance(raw_cs, bool):
        raise ValueError(f"scroll_until 'case_sensitive' must be a boolean, got {type(raw_cs).__name__}")
    cs_flag = bool(raw_cs) if raw_cs is not None else False

    match_mode = normalize_assert_match_mode(step, pattern=q, case_sensitive=cs_flag)
    if not absent_flag and match_mode != "substring":
        raise ValueError("scroll_until 'match'/'exact'/'regex' is only supported with absent=true")

    raw_dir = step.get("direction")
    if raw_dir is None:
        direction = "down"
    elif not isinstance(raw_dir, str) or not raw_dir.strip():
        raise ValueError(f"Invalid scroll_until direction: {raw_dir!r}")
    else:
        direction = raw_dir.strip().lower()
        if direction not in _VALID_SCROLL_DIRECTIONS:
            raise ValueError(f"Invalid scroll_until direction: {direction!r}")

    raw_clicks = step.get("clicks") if step.get("clicks") is not None else step.get("amount")
    if raw_clicks is None:
        clicks = 5
    elif isinstance(raw_clicks, bool) or not isinstance(raw_clicks, int):
        raise ValueError(f"scroll_until 'clicks' must be an integer >= 1, got {raw_clicks!r}")
    elif raw_clicks < 1:
        raise ValueError(f"scroll_until 'clicks' must be >= 1, got {raw_clicks}")
    else:
        clicks = raw_clicks

    raw_max = step.get("max_scrolls")
    if raw_max is None:
        max_scrolls = 15
    elif isinstance(raw_max, bool) or not isinstance(raw_max, int):
        raise ValueError(f"scroll_until 'max_scrolls' must be an integer in 1..200, got {raw_max!r}")
    elif not (1 <= raw_max <= 200):
        raise ValueError(f"scroll_until 'max_scrolls' must be in 1..200, got {raw_max}")
    else:
        max_scrolls = raw_max

    raw_delay = step.get("delay_ms")
    if raw_delay is None:
        delay_ms = 120.0
    elif isinstance(raw_delay, bool) or not isinstance(raw_delay, (int, float)):
        raise ValueError(f"scroll_until 'delay_ms' must be a finite number >= 0, got {type(raw_delay).__name__}")
    elif not math.isfinite(float(raw_delay)) or float(raw_delay) < 0:
        raise ValueError(f"scroll_until 'delay_ms' must be finite and >= 0, got {raw_delay!r}")
    else:
        delay_ms = float(raw_delay)

    raw_click = step.get("click")
    if raw_click is not None and not isinstance(raw_click, bool):
        raise ValueError(f"scroll_until 'click' must be a boolean, got {type(raw_click).__name__}")
    click_flag = bool(raw_click) if raw_click is not None else False
    if absent_flag and click_flag:
        raise ValueError("scroll_until cannot combine 'click=true' with 'absent=true'")

    raw_ocr = step.get("ocr")
    if raw_ocr is not None and not isinstance(raw_ocr, bool):
        raise ValueError(f"scroll_until 'ocr' must be a boolean, got {type(raw_ocr).__name__}")
    allow_ocr = bool(raw_ocr) if raw_ocr is not None else True

    area = DesktopEngine._parse_area(step.get("area"), required=False)
    occ = validate_occurrence(step.get("occurrence"))
    near_v = normalize_near_spec(step.get("near"))
    ox = _opt_int(step.get("offset_x"), 0)
    oy = _opt_int(step.get("offset_y"), 0)

    btn = _opt_str(step.get("button"), "left").lower()
    if btn not in _VALID_MOUSE_BUTTONS:
        raise ValueError(f"Unsupported button: {btn!r}")
    raw_double = step.get("double")
    if raw_double is not None and not isinstance(raw_double, bool):
        raise ValueError(f"scroll_until 'double' must be a boolean, got {type(raw_double).__name__}")
    cnt = 2 if bool(raw_double) else _opt_int(step.get("count"), 1)
    if cnt < 1:
        raise ValueError(f"click count must be >= 1, got {cnt}")

    return {
        "text": q,
        "absent": absent_flag,
        "case_sensitive": cs_flag,
        "match": match_mode,
        "direction": direction,
        "clicks": clicks,
        "max_scrolls": max_scrolls,
        "delay_ms": delay_ms,
        "click": click_flag,
        "ocr": allow_ocr,
        "area": area,
        "occurrence": occ,
        "near": near_v,
        "offset_x": ox,
        "offset_y": oy,
        "button": btn,
        "count": cnt,
    }


def normalize_retry_spec(raw: Any) -> dict[str, Any] | None:
    """Validate and normalize bounded step retry config: int 1..5 or {attempts: 1..5, delay_ms?: 0..2000}."""
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValueError(
            f"'retry' must be an integer (1..{_MAX_STEP_RETRY_ATTEMPTS}) or object {{attempts, delay_ms?}}"
        )
    if isinstance(raw, int):
        if raw <= 0 or raw > _MAX_STEP_RETRY_ATTEMPTS:
            raise ValueError(
                f"retry attempts must be between 1 and {_MAX_STEP_RETRY_ATTEMPTS}, got {raw}"
            )
        return {"attempts": raw, "delay_ms": _DEFAULT_STEP_RETRY_DELAY_MS}
    if isinstance(raw, dict):
        unknown = sorted(str(k) for k in raw.keys() if k not in ("attempts", "delay_ms"))
        if unknown:
            raise ValueError(f"Unsupported retry field(s): {', '.join(unknown)}")
        raw_attempts = raw.get("attempts")
        if raw_attempts is None or isinstance(raw_attempts, bool) or not isinstance(raw_attempts, int):
            raise ValueError(
                f"retry.attempts must be an integer between 1 and {_MAX_STEP_RETRY_ATTEMPTS}"
            )
        if raw_attempts <= 0 or raw_attempts > _MAX_STEP_RETRY_ATTEMPTS:
            raise ValueError(
                f"retry.attempts must be between 1 and {_MAX_STEP_RETRY_ATTEMPTS}, got {raw_attempts}"
            )
        raw_delay = raw.get("delay_ms")
        if raw_delay is None:
            delay_val: int | float = _DEFAULT_STEP_RETRY_DELAY_MS
        else:
            if isinstance(raw_delay, bool) or not isinstance(raw_delay, (int, float)):
                raise ValueError(
                    f"retry.delay_ms must be a number between 0 and {_MAX_STEP_RETRY_DELAY_MS}"
                )
            f_delay = float(raw_delay)
            if not math.isfinite(f_delay) or f_delay < 0.0 or f_delay > float(_MAX_STEP_RETRY_DELAY_MS):
                raise ValueError(
                    f"retry.delay_ms must be between 0 and {_MAX_STEP_RETRY_DELAY_MS}, got {raw_delay}"
                )
            delay_val = int(f_delay) if f_delay.is_integer() else round(f_delay, 2)
        return {"attempts": raw_attempts, "delay_ms": delay_val}
    raise ValueError(
        f"'retry' must be an integer (1..{_MAX_STEP_RETRY_ATTEMPTS}) or object {{attempts, delay_ms?}}, "
        f"got {type(raw).__name__}"
    )


def _is_optional_skippable_error(exc: BaseException) -> bool:
    """Return True if exc is a runtime target-not-found/timeout/assertion error eligible for optional: true."""
    if isinstance(exc, (PolicyViolationError, StepValidationError)):
        return False
    if isinstance(exc, (TargetNotFoundError, TimeoutError, LookupError, AssertionError)):
        return True
    if isinstance(exc, (ValueError, RuntimeError)):
        msg = str(exc).lower()
        return any(tok in msg for tok in _OPTIONAL_SKIP_SUBSTRINGS)
    return False


def _is_retryable_step_error(exc: BaseException) -> bool:
    """Return True if exc is a transient/runtime failure eligible for retry (NEVER policy or validation errors)."""
    if isinstance(exc, (PolicyViolationError, StepValidationError, TypeError)):
        return False
    if isinstance(exc, TargetNotFoundError):
        return True
    if isinstance(exc, ValueError):
        return _is_optional_skippable_error(exc)
    return isinstance(exc, (TimeoutError, AssertionError, LookupError, RuntimeError, OSError))


def _sanitize_trace_step(step: Any, *, _depth: int = 0) -> Any:
    """Sanitize a step dict for trace export, redacting all typed/clipboard/secret values."""
    if _depth > 16:
        return "<max-depth>"
    if isinstance(step, dict):
        op = str(step.get("op") or step.get("action") or "").lower()
        out: dict[str, Any] = {}
        for k, v in step.items():
            kl = str(k).lower()
            if v is not None and (
                kl in _TRACE_ALWAYS_REDACT_KEYS
                or (kl == "text" and op in _TRACE_TEXT_REDACT_OPS)
            ):
                out[k] = f"<redacted:{len(str(v))} chars>"
            elif k == "steps" and isinstance(v, list):
                out[k] = [_sanitize_trace_step(sub, _depth=_depth + 1) for sub in v]
            elif isinstance(v, dict):
                out[k] = _sanitize_trace_step(v, _depth=_depth + 1)
            elif isinstance(v, list):
                out[k] = [_sanitize_trace_step(item, _depth=_depth + 1) for item in v]
            else:
                out[k] = v
        return out
    if isinstance(step, list):
        return [_sanitize_trace_step(item, _depth=_depth + 1) for item in step]
    return step


def validate_trace_file(path: str) -> dict[str, Any]:
    """Parse and validate a JSONL action trace file without executing any desktop actions."""
    errors: list[str] = []
    op_counts: dict[str, int] = {}
    mode_counts: dict[str, int] = {}
    records = 0
    total_steps = 0
    ok_steps = 0
    failed_steps = 0
    skipped_optional_steps = 0
    retried_steps = 0
    total_elapsed_ms = 0.0

    try:
        st = os.stat(path)
        if not stat.S_ISREG(st.st_mode):
            return {
                "ok": False,
                "path": path,
                "records": 0,
                "total_steps": 0,
                "ok_steps": 0,
                "failed_steps": 0,
                "skipped_optional_steps": 0,
                "retried_steps": 0,
                "error_rate": 0.0,
                "ops": {},
                "modes": {},
                "total_elapsed_ms": 0.0,
                "avg_elapsed_ms": 0.0,
                "errors": [f"Trace path is not a regular file: {path}"],
            }
        with open(path, encoding="utf-8") as fh:
            raw_lines = fh.readlines()
    except OSError as exc:
        return {
            "ok": False,
            "path": path,
            "records": 0,
            "total_steps": 0,
            "ok_steps": 0,
            "failed_steps": 0,
            "skipped_optional_steps": 0,
            "retried_steps": 0,
            "error_rate": 0.0,
            "ops": {},
            "modes": {},
            "total_elapsed_ms": 0.0,
            "avg_elapsed_ms": 0.0,
            "errors": [f"Failed to read trace file: {exc}"],
        }

    for lineno, raw_line in enumerate(raw_lines, start=1):
        line = raw_line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError as exc:
            errors.append(f"line {lineno}: invalid JSON ({exc.msg})")
            continue
        if not isinstance(rec, dict):
            errors.append(f"line {lineno}: record must be a JSON object")
            continue

        line_ok = True
        ts = rec.get("ts")
        if not isinstance(ts, str) or not ts.strip():
            errors.append(f"line {lineno}: missing or invalid 'ts' string")
            line_ok = False
        mode = rec.get("mode")
        if mode not in ("foreground", "background"):
            errors.append(f"line {lineno}: invalid 'mode' {mode!r} (expected 'foreground' or 'background')")
            line_ok = False
        step_count = rec.get("step_count")
        if isinstance(step_count, bool) or not isinstance(step_count, int) or step_count < 1:
            errors.append(f"line {lineno}: 'step_count' must be an integer >= 1")
            line_ok = False
        rec_ok = rec.get("ok")
        if not isinstance(rec_ok, bool):
            errors.append(f"line {lineno}: 'ok' must be a boolean")
            line_ok = False
        elapsed = rec.get("elapsed_ms")
        if (
            isinstance(elapsed, bool)
            or not isinstance(elapsed, (int, float))
            or not math.isfinite(float(elapsed))
            or float(elapsed) < 0.0
        ):
            errors.append(f"line {lineno}: 'elapsed_ms' must be a finite number >= 0")
            line_ok = False
        changed_pct = rec.get("changed_pct")
        if changed_pct is not None:
            if (
                isinstance(changed_pct, bool)
                or not isinstance(changed_pct, (int, float))
                or not math.isfinite(float(changed_pct))
                or not (0.0 <= float(changed_pct) <= 100.0)
            ):
                errors.append(f"line {lineno}: 'changed_pct' must be within [0, 100]")
                line_ok = False
        steps = rec.get("steps")
        if not isinstance(steps, list) or not steps:
            errors.append(f"line {lineno}: 'steps' must be a non-empty list")
            line_ok = False
            continue

        is_bg = mode == "background"
        line_steps_ok = 0
        line_steps_fail = 0
        line_skipped_optional = 0
        line_retried = 0
        line_ops: list[str] = []
        for s_idx, st_entry in enumerate(steps):
            if not isinstance(st_entry, dict):
                errors.append(f"line {lineno} step[{s_idx}]: entry must be an object")
                line_ok = False
                continue
            s_num = st_entry.get("step")
            if isinstance(s_num, bool) or not isinstance(s_num, int) or s_num < 0:
                errors.append(f"line {lineno} step[{s_idx}]: 'step' must be an integer >= 0")
                line_ok = False
            s_op = st_entry.get("op")
            if not isinstance(s_op, str) or not s_op.strip():
                errors.append(f"line {lineno} step[{s_idx}]: missing 'op'")
                line_ok = False
            s_ok = st_entry.get("ok")
            if not isinstance(s_ok, bool):
                errors.append(f"line {lineno} step[{s_idx}]: 'ok' must be a boolean")
                line_ok = False
            s_elapsed = st_entry.get("elapsed_ms")
            if (
                isinstance(s_elapsed, bool)
                or not isinstance(s_elapsed, (int, float))
                or not math.isfinite(float(s_elapsed))
                or float(s_elapsed) < 0.0
            ):
                errors.append(f"line {lineno} step[{s_idx}]: 'elapsed_ms' must be a finite number >= 0")
                line_ok = False
            if "skipped_optional" in st_entry and not isinstance(st_entry.get("skipped_optional"), bool):
                errors.append(f"line {lineno} step[{s_idx}]: 'skipped_optional' must be a boolean")
                line_ok = False
            if "retried" in st_entry and not isinstance(st_entry.get("retried"), bool):
                errors.append(f"line {lineno} step[{s_idx}]: 'retried' must be a boolean")
                line_ok = False
            if "attempts_used" in st_entry:
                s_att = st_entry.get("attempts_used")
                if isinstance(s_att, bool) or not isinstance(s_att, int) or s_att < 1:
                    errors.append(f"line {lineno} step[{s_idx}]: 'attempts_used' must be an integer >= 1")
                    line_ok = False
            s_args = st_entry.get("args")
            if s_args is not None:
                if not isinstance(s_args, dict):
                    errors.append(f"line {lineno} step[{s_idx}]: 'args' must be an object")
                    line_ok = False
                elif s_ok is True and mode in ("foreground", "background"):
                    try:
                        validate_act_steps([s_args], background=is_bg, policy=AppPolicy())
                    except ValueError as exc:
                        errors.append(f"line {lineno} step[{s_idx}]: invalid step args ({exc})")
                        line_ok = False
            if isinstance(s_op, str) and s_op.strip():
                line_ops.append(s_op.strip().lower())
            if s_ok is True:
                line_steps_ok += 1
            elif s_ok is False:
                line_steps_fail += 1
            if st_entry.get("skipped_optional") is True:
                line_skipped_optional += 1
            s_att_val = st_entry.get("attempts_used")
            if st_entry.get("retried") is True or (
                isinstance(s_att_val, int) and not isinstance(s_att_val, bool) and s_att_val > 1
            ):
                line_retried += 1

        if line_ok:
            records += 1
            mode_counts[str(mode)] = mode_counts.get(str(mode), 0) + 1
            total_elapsed_ms += float(elapsed)
            total_steps += len(steps)
            ok_steps += line_steps_ok
            failed_steps += line_steps_fail
            skipped_optional_steps += line_skipped_optional
            retried_steps += line_retried
            for op_name in line_ops:
                op_counts[op_name] = op_counts.get(op_name, 0) + 1

    if records == 0 and not errors:
        errors.append("Trace file contains no records")

    return {
        "ok": len(errors) == 0 and records > 0,
        "path": path,
        "records": records,
        "total_steps": total_steps,
        "ok_steps": ok_steps,
        "failed_steps": failed_steps,
        "skipped_optional_steps": skipped_optional_steps,
        "retried_steps": retried_steps,
        "error_rate": round(failed_steps / total_steps, 4) if total_steps > 0 else 0.0,
        "ops": dict(sorted(op_counts.items())),
        "modes": dict(sorted(mode_counts.items())),
        "total_elapsed_ms": round(total_elapsed_ms, 2),
        "avg_elapsed_ms": round(total_elapsed_ms / records, 2) if records > 0 else 0.0,
        "errors": errors,
    }


class StepValidationError(ValueError):
    """Raised when pre-execution desktop_act step validation fails."""

    def __init__(
        self,
        step_index: int,
        op: str,
        detail: str,
        path: str | None = None,
        *,
        policy_violation: PolicyViolationError | None = None,
    ) -> None:
        self.step_index = step_index
        self.op = op
        self.detail = detail
        self.path = path or f"step[{step_index}]"
        self.policy_violation = policy_violation
        super().__init__(f"{self.path}: {detail}")


def _validate_point_fields(
    step: dict[str, Any],
    *,
    prefix: str,
    required: bool,
    allow_text: bool,
    step_idx: int,
    op: str,
    path: str,
) -> None:
    ref_k = f"{prefix}ref"
    x_k, y_k = f"{prefix}x", f"{prefix}y"
    nx_k, ny_k = f"{prefix}nx", f"{prefix}ny"
    try:
        has_ref = step.get(ref_k) is not None
        if has_ref:
            _opt_int(step[ref_k], 0)

        has_x = step.get(x_k) is not None
        has_y = step.get(y_k) is not None
        if has_x != has_y:
            raise ValueError(f"Both '{x_k}' and '{y_k}' must be provided together")
        if has_x and has_y:
            _opt_float(step[x_k], 0.0)
            _opt_float(step[y_k], 0.0)

        has_nx = step.get(nx_k) is not None
        has_ny = step.get(ny_k) is not None
        if has_nx != has_ny:
            raise ValueError(f"Both '{nx_k}' and '{ny_k}' must be provided together")
        if has_nx and has_ny:
            nx_v = _opt_float(step[nx_k], 0.0)
            ny_v = _opt_float(step[ny_k], 0.0)
            if not (0.0 <= nx_v <= 1000.0) or not (0.0 <= ny_v <= 1000.0):
                raise ValueError(f"{nx_k}/{ny_k} must be within [0, 1000], got ({nx_v}, {ny_v})")
        if prefix == "" and step.get("coord_scope") is not None:
            cs = _opt_str(step.get("coord_scope"), "screen").lower() or "screen"
            if cs not in _VALID_COORD_SCOPES:
                raise ValueError(f"Unsupported coord_scope: {cs!r}")

        if prefix == "":
            _opt_int(step.get("offset_x"), 0)
            _opt_int(step.get("offset_y"), 0)
            DesktopEngine._parse_area(step.get("area"), required=False)
            validate_occurrence(step.get("occurrence"))
            normalize_near_spec(step.get("near"))

        text_vals: list[str] = []
        if allow_text and step.get(f"{prefix}text") is not None:
            tv = step[f"{prefix}text"]
            if not isinstance(tv, str):
                raise ValueError(f"'{prefix}text' must be a string, got {type(tv).__name__}")
            if tv.strip():
                text_vals.append(tv)
        if prefix == "":
            for tk in ("text_target", "target"):
                if step.get(tk) is not None:
                    tv = step[tk]
                    if not isinstance(tv, str):
                        raise ValueError(f"'{tk}' must be a string, got {type(tv).__name__}")
                    if tv.strip():
                        text_vals.append(tv)
        has_text = bool(text_vals)
        if required and not (has_ref or (has_x and has_y) or (has_nx and has_ny) or has_text):
            raise ValueError(f"Missing target: provide {ref_k}, {x_k}/{y_k}, {nx_k}/{ny_k}, or text")
    except StepValidationError:
        raise
    except ValueError as exc:
        raise StepValidationError(step_idx, op, str(exc), path=path) from exc


def _validate_key_spec(keys: Any, label: str) -> None:
    if not keys or not isinstance(keys, (str, list)):
        raise ValueError(label)
    tokens = _split_combo_tokens(keys)
    if not tokens:
        raise ValueError(label)


def validate_act_steps(
    steps: Any,
    *,
    background: bool = False,
    max_expanded_steps: int = _MAX_EXPANDED_ACT_STEPS,
    skip_continue_on_error: bool = False,
    policy: AppPolicy | None = None,
) -> dict[str, Any]:
    """Validate a desktop_act step list before executing step 0 and return the normalized plan."""
    if not isinstance(steps, list) or not steps:
        raise ValueError("'steps' must be a non-empty list")
    active_policy = policy if policy is not None else AppPolicy.from_env()

    def _validate_list(
        step_list: list[Any],
        *,
        depth: int,
        path_prefix: str,
        top_idx: int | None,
    ) -> tuple[int, list[dict[str, Any]]]:
        total_expanded = 0
        plan: list[dict[str, Any]] = []
        for idx, raw_step in enumerate(step_list):
            t_idx = idx if top_idx is None else top_idx
            loc = f"{path_prefix}step[{idx}]"
            if not isinstance(raw_step, dict):
                msg = "Step must be an object" if depth == 0 else f"repeat step {idx} must be an object"
                raise StepValidationError(t_idx, "", msg, path=loc)

            raw_op = raw_step.get("op") if raw_step.get("op") is not None else raw_step.get("action")
            op = raw_op.lower() if isinstance(raw_op, str) else ""

            try:
                opt_flag = validate_optional_flag(raw_step.get("optional"))
                retry_spec = normalize_retry_spec(raw_step.get("retry"))
            except ValueError as exc:
                raise StepValidationError(t_idx, op or str(raw_op or ""), str(exc), path=loc) from exc

            if skip_continue_on_error and depth == 0 and _opt_bool(raw_step.get("continue_on_error"), False):
                total_expanded += 1
                if total_expanded > max_expanded_steps:
                    raise StepValidationError(
                        t_idx,
                        op or str(raw_op or ""),
                        f"Expanded step count ({total_expanded}) exceeds maximum ({max_expanded_steps})",
                        path=loc,
                    )
                coe_entry: dict[str, Any] = {"step": idx, "op": op or str(raw_op or ""), "continue_on_error": True}
                if opt_flag:
                    coe_entry["optional"] = True
                if retry_spec is not None:
                    coe_entry["retry"] = retry_spec
                plan.append(coe_entry)
                continue

            if not isinstance(raw_op, str) or not op:
                msg = f"Unsupported background op: {raw_op!r}" if background else f"Unknown desktop_act op: {raw_op!r}"
                raise StepValidationError(t_idx, str(raw_op or ""), msg, path=loc)
            if background and op not in _BACKGROUND_ACT_OPS:
                raise StepValidationError(t_idx, op, f"Unsupported background op: {op!r}", path=loc)
            if not background and op not in _FOREGROUND_ACT_OPS:
                raise StepValidationError(t_idx, op, f"Unknown desktop_act op: {op!r}", path=loc)

            entry: dict[str, Any] = {"step": idx, "op": op}
            if opt_flag:
                entry["optional"] = True
            if retry_spec is not None:
                entry["retry"] = retry_spec
            step_expanded = 1
            try:
                if op == "click":
                    _validate_point_fields(raw_step, prefix="", required=background, allow_text=True, step_idx=t_idx, op=op, path=loc)
                    btn = _opt_str(raw_step.get("button"), "left").lower()
                    if btn not in _VALID_MOUSE_BUTTONS:
                        raise ValueError(f"Unsupported button: {btn!r}")
                    cnt = 2 if _opt_bool(raw_step.get("double"), False) else _opt_int(raw_step.get("count"), 1)
                    if cnt < 1:
                        raise ValueError(f"click count must be >= 1, got {cnt}")
                    if raw_step.get("duration_ms") is not None and _opt_int(raw_step.get("duration_ms"), 0) < 0:
                        raise ValueError("duration_ms must be >= 0")
                    mods = raw_step.get("modifiers")
                    if mods is not None:
                        if isinstance(mods, str):
                            pass
                        elif isinstance(mods, list) and all(isinstance(m, str) for m in mods):
                            pass
                        else:
                            raise ValueError("'modifiers' must be a string or list of strings")
                    entry.update({"button": btn, "count": cnt})
                    if raw_step.get("occurrence") is not None:
                        entry["occurrence"] = validate_occurrence(raw_step.get("occurrence"))
                    if raw_step.get("near") is not None:
                        entry["near"] = normalize_near_spec(raw_step.get("near"))
                elif op in ("move", "hover"):
                    _validate_point_fields(raw_step, prefix="", required=True, allow_text=True, step_idx=t_idx, op=op, path=loc)
                    if raw_step.get("duration_ms") is not None and _opt_int(raw_step.get("duration_ms"), 0) < 0:
                        raise ValueError("duration_ms must be >= 0")
                    if raw_step.get("occurrence") is not None:
                        entry["occurrence"] = validate_occurrence(raw_step.get("occurrence"))
                    if raw_step.get("near") is not None:
                        entry["near"] = normalize_near_spec(raw_step.get("near"))
                elif op == "drag":
                    _validate_point_fields(raw_step, prefix="from_", required=True, allow_text=True, step_idx=t_idx, op=op, path=loc)
                    _validate_point_fields(raw_step, prefix="to_", required=True, allow_text=True, step_idx=t_idx, op=op, path=loc)
                    btn = _opt_str(raw_step.get("button"), "left").lower()
                    if btn not in _VALID_MOUSE_BUTTONS:
                        raise ValueError(f"Unsupported button: {btn!r}")
                    if _opt_int(raw_step.get("duration_ms"), 140) < 0:
                        raise ValueError("duration_ms must be >= 0")
                    d_steps = _opt_int(raw_step.get("steps"), 14)
                    if d_steps < 1:
                        raise ValueError(f"drag steps must be >= 1, got {d_steps}")
                    entry["button"] = btn
                elif op == "scroll":
                    _validate_point_fields(raw_step, prefix="", required=False, allow_text=True, step_idx=t_idx, op=op, path=loc)
                    direction = _opt_str(raw_step.get("direction"), "down").lower()
                    if direction not in _VALID_SCROLL_DIRECTIONS:
                        raise ValueError(f"Invalid scroll direction: {direction!r}")
                    raw_clicks = raw_step.get("clicks") if raw_step.get("clicks") is not None else raw_step.get("amount")
                    clicks = _opt_int(raw_clicks, 5)
                    if clicks < 1:
                        raise ValueError(f"scroll clicks must be >= 1, got {clicks}")
                    entry.update({"direction": direction, "clicks": clicks})
                elif op == "type":
                    if "text" not in raw_step:
                        raise ValueError("op='type' requires 'text'")
                    _validate_point_fields(raw_step, prefix="", required=False, allow_text=False, step_idx=t_idx, op=op, path=loc)
                    mode = _opt_str(raw_step.get("mode"), "auto").lower() or "auto"
                    if mode not in _VALID_TYPE_MODES:
                        raise ValueError(f"Unsupported type mode: {mode!r}")
                    if _opt_int(raw_step.get("key_delay_ms"), 0) < 0:
                        raise ValueError("key_delay_ms must be >= 0")
                    entry.update({"chars": len(_opt_str(raw_step.get("text"), "")), "mode": mode})
                    if raw_step.get("occurrence") is not None:
                        entry["occurrence"] = validate_occurrence(raw_step.get("occurrence"))
                    if raw_step.get("near") is not None:
                        entry["near"] = normalize_near_spec(raw_step.get("near"))
                elif op == "click_and_type":
                    if "text" not in raw_step and "value" not in raw_step:
                        raise ValueError("op='click_and_type' requires 'text' or 'value'")
                    _validate_point_fields(raw_step, prefix="", required=False, allow_text=False, step_idx=t_idx, op=op, path=loc)
                    mode = _opt_str(raw_step.get("mode"), "auto").lower() or "auto"
                    if mode not in _VALID_TYPE_MODES:
                        raise ValueError(f"Unsupported type mode: {mode!r}")
                    if _opt_int(raw_step.get("key_delay_ms"), 0) < 0:
                        raise ValueError("key_delay_ms must be >= 0")
                    val_txt = raw_step.get("text") if raw_step.get("text") is not None else raw_step.get("value")
                    entry.update({"chars": len(_opt_str(val_txt, "")), "mode": mode})
                    if raw_step.get("occurrence") is not None:
                        entry["occurrence"] = validate_occurrence(raw_step.get("occurrence"))
                    if raw_step.get("near") is not None:
                        entry["near"] = normalize_near_spec(raw_step.get("near"))
                elif op == "wait_and_click":
                    raw_q = raw_step.get("text") if raw_step.get("text") is not None else raw_step.get("target")
                    if not isinstance(raw_q, str) or not raw_q.strip():
                        raise ValueError("wait_and_click requires 'text'")
                    q = raw_q.strip()
                    if _opt_int(raw_step.get("timeout_ms"), 2500) < 0:
                        raise ValueError("timeout_ms must be >= 0")
                    if _opt_float(raw_step.get("poll_ms"), 20.0) < 0:
                        raise ValueError("poll_ms must be >= 0")
                    DesktopEngine._parse_area(raw_step.get("area"), required=False)
                    _opt_int(raw_step.get("offset_x"), 0)
                    _opt_int(raw_step.get("offset_y"), 0)
                    btn = _opt_str(raw_step.get("button"), "left").lower()
                    if btn not in _VALID_MOUSE_BUTTONS:
                        raise ValueError(f"Unsupported button: {btn!r}")
                    cnt = 2 if _opt_bool(raw_step.get("double"), False) else _opt_int(raw_step.get("count"), 1)
                    if cnt < 1:
                        raise ValueError(f"click count must be >= 1, got {cnt}")
                    mode = _opt_str(raw_step.get("mode"), "auto").lower() or "auto"
                    if mode not in _VALID_TYPE_MODES:
                        raise ValueError(f"Unsupported type mode: {mode!r}")
                    occ_v = validate_occurrence(raw_step.get("occurrence"))
                    near_v = normalize_near_spec(raw_step.get("near"))
                    entry.update({"text": q, "button": btn, "count": cnt})
                    if occ_v is not None:
                        entry["occurrence"] = occ_v
                    if near_v is not None:
                        entry["near"] = near_v
                elif op == "wait_any":
                    raw_texts = raw_step.get("texts")
                    if not isinstance(raw_texts, list) or not raw_texts:
                        raise ValueError("wait_any requires a non-empty 'texts' list of strings")
                    cleaned_texts: list[str] = []
                    for ti, item in enumerate(raw_texts):
                        if not isinstance(item, str) or not item.strip():
                            raise ValueError(f"wait_any texts[{ti}] must be a non-empty string")
                        cleaned_texts.append(item.strip())
                    if _opt_int(raw_step.get("timeout_ms"), 2500) < 0:
                        raise ValueError("timeout_ms must be >= 0")
                    if _opt_float(raw_step.get("poll_ms"), 20.0) < 0:
                        raise ValueError("poll_ms must be >= 0")
                    DesktopEngine._parse_area(raw_step.get("area"), required=False)
                    _opt_int(raw_step.get("offset_x"), 0)
                    _opt_int(raw_step.get("offset_y"), 0)
                    click_flag = _opt_bool(raw_step.get("click"), False)
                    _opt_bool(raw_step.get("case_sensitive"), False)
                    btn = _opt_str(raw_step.get("button"), "left").lower()
                    if btn not in _VALID_MOUSE_BUTTONS:
                        raise ValueError(f"Unsupported button: {btn!r}")
                    cnt = 2 if _opt_bool(raw_step.get("double"), False) else _opt_int(raw_step.get("count"), 1)
                    if cnt < 1:
                        raise ValueError(f"click count must be >= 1, got {cnt}")
                    occ_v = validate_occurrence(raw_step.get("occurrence"))
                    near_v = normalize_near_spec(raw_step.get("near"))
                    entry.update({"texts": cleaned_texts, "click": click_flag, "button": btn, "count": cnt})
                    if occ_v is not None:
                        entry["occurrence"] = occ_v
                    if near_v is not None:
                        entry["near"] = near_v
                elif op == "assert_text":
                    raw_q = raw_step.get("text")
                    if not isinstance(raw_q, str) or not raw_q.strip():
                        raise ValueError("assert_text requires a non-empty 'text' string")
                    q = raw_q.strip()
                    present_flag = _opt_bool(raw_step.get("present"), True)
                    if _opt_int(raw_step.get("timeout_ms"), 0) < 0:
                        raise ValueError("timeout_ms must be >= 0")
                    if _opt_float(raw_step.get("poll_ms"), 20.0) < 0:
                        raise ValueError("poll_ms must be >= 0")
                    DesktopEngine._parse_area(raw_step.get("area"), required=False)
                    _opt_bool(raw_step.get("case_sensitive"), False)
                    occ_v = validate_occurrence(raw_step.get("occurrence"))
                    near_v = normalize_near_spec(raw_step.get("near"))
                    entry.update({"text": q, "present": present_flag})
                    if occ_v is not None:
                        entry["occurrence"] = occ_v
                    if near_v is not None:
                        entry["near"] = near_v
                elif op == "assert_gone":
                    raw_q = raw_step.get("text")
                    if not isinstance(raw_q, str) or not raw_q.strip():
                        raise ValueError("assert_gone requires a non-empty 'text' string")
                    q = raw_q.strip()
                    if _opt_int(raw_step.get("timeout_ms"), 0) < 0:
                        raise ValueError("timeout_ms must be >= 0")
                    if _opt_float(raw_step.get("poll_ms"), 20.0) < 0:
                        raise ValueError("poll_ms must be >= 0")
                    DesktopEngine._parse_area(raw_step.get("area"), required=False)
                    cs_flag = _opt_bool(raw_step.get("case_sensitive"), False)
                    match_mode = normalize_assert_match_mode(raw_step, pattern=q, case_sensitive=cs_flag)
                    occ_v = validate_occurrence(raw_step.get("occurrence"))
                    near_v = normalize_near_spec(raw_step.get("near"))
                    entry.update({"text": q, "match": match_mode})
                    if occ_v is not None:
                        entry["occurrence"] = occ_v
                    if near_v is not None:
                        entry["near"] = near_v
                elif op == "assert_window":
                    wspec = normalize_assert_window_spec(raw_step)
                    entry.update({"absent": wspec["absent"], "match": wspec["match"]})
                    if wspec["app"] is not None:
                        entry["app"] = wspec["app"]
                    if wspec["title"] is not None:
                        entry["title"] = wspec["title"]
                elif op == "wait_window":
                    wspec = normalize_wait_window_spec(raw_step)
                    entry.update({
                        "absent": wspec["absent"],
                        "match": wspec["match"],
                        "timeout_ms": wspec["timeout_ms"],
                        "poll_ms": wspec["poll_ms"],
                    })
                    if wspec["app"] is not None:
                        entry["app"] = wspec["app"]
                    if wspec["title"] is not None:
                        entry["title"] = wspec["title"]
                elif op == "wait_stable":
                    sspec = normalize_wait_stable_spec(raw_step, background=background)
                    entry.update({
                        "scope": sspec["scope"],
                        "stable_ms": sspec["stable_ms"],
                        "timeout_ms": sspec["timeout_ms"],
                        "poll_ms": sspec["poll_ms"],
                        "threshold_pct": sspec["threshold_pct"],
                    })
                    if sspec["area"] is not None:
                        entry["area"] = list(sspec["area"])
                    if sspec["window_id"] is not None:
                        entry["window_id"] = sspec["window_id"]
                    if sspec["app"] is not None:
                        entry["app"] = sspec["app"]
                    if sspec["title"] is not None:
                        entry["title"] = sspec["title"]
                elif op == "assert_clipboard":
                    cspec = normalize_assert_clipboard_spec(raw_step)
                    entry.update({
                        "chars": len(cspec["text"]),
                        "absent": cspec["absent"],
                        "match": cspec["match"],
                    })
                elif op == "wait_clipboard":
                    cspec = normalize_wait_clipboard_spec(raw_step)
                    entry.update({
                        "chars": len(cspec["text"]),
                        "absent": cspec["absent"],
                        "match": cspec["match"],
                        "timeout_ms": cspec["timeout_ms"],
                        "poll_ms": cspec["poll_ms"],
                    })
                elif op == "set_clipboard":
                    cspec = normalize_set_clipboard_spec(raw_step)
                    entry.update({
                        "action": cspec["action"],
                        "chars": len(cspec["text"]),
                    })
                elif op == "scroll_until":
                    anchor_step = {
                        k: v for k, v in raw_step.items()
                        if k not in ("text", "target", "text_target")
                    }
                    _validate_point_fields(anchor_step, prefix="", required=False, allow_text=False, step_idx=t_idx, op=op, path=loc)
                    sspec = normalize_scroll_until_spec(raw_step)
                    entry.update({
                        "text": sspec["text"],
                        "absent": sspec["absent"],
                        "direction": sspec["direction"],
                        "clicks": sspec["clicks"],
                        "max_scrolls": sspec["max_scrolls"],
                        "delay_ms": sspec["delay_ms"],
                        "click": sspec["click"],
                    })
                    if sspec["absent"]:
                        entry["match"] = sspec["match"]
                    if sspec["area"] is not None:
                        entry["area"] = list(sspec["area"])
                    if sspec["occurrence"] is not None:
                        entry["occurrence"] = sspec["occurrence"]
                    if sspec["near"] is not None:
                        entry["near"] = sspec["near"]
                elif op == "open_url":
                    raw_url = raw_step.get("url")
                    if not isinstance(raw_url, str) or not raw_url.strip():
                        raise ValueError("open_url requires 'url'")
                    url = raw_url.strip()
                    if _opt_int(raw_step.get("timeout_ms"), 4000) < 0:
                        raise ValueError("timeout_ms must be >= 0")
                    mode = _opt_str(raw_step.get("mode"), "auto").lower() or "auto"
                    if mode not in _VALID_TYPE_MODES:
                        raise ValueError(f"Unsupported type mode: {mode!r}")
                    raw_open_app = raw_step.get("app")
                    if active_policy.active and raw_open_app is not None and str(raw_open_app).strip():
                        active_policy.enforce(
                            app=str(raw_open_app),
                            command=str(raw_open_app),
                            action="open_url",
                        )
                    entry["url"] = url
                elif op in ("key", "hotkey", "press"):
                    keys = raw_step.get("keys") if raw_step.get("keys") is not None else raw_step.get("key")
                    _validate_key_spec(keys, "Missing 'keys' (e.g. 'ctrl+s' or 'enter')")
                    cnt = _opt_int(raw_step.get("count"), 1)
                    if cnt < 1:
                        raise ValueError(f"key count must be >= 1, got {cnt}")
                    entry.update({"keys": keys, "count": cnt})
                elif op == "keys":
                    seq = raw_step.get("sequence") or raw_step.get("keys")
                    if not isinstance(seq, list) or not seq:
                        raise ValueError("op='keys' requires a non-empty 'sequence' list")
                    for ci, combo in enumerate(seq):
                        _validate_key_spec(combo, f"op='keys' sequence[{ci}] must be a non-empty key combo")
                    if _opt_float(raw_step.get("delay_ms"), 10.0) < 0:
                        raise ValueError("delay_ms must be >= 0")
                    entry["sequence_len"] = len(seq)
                elif op == "repeat":
                    if depth >= _MAX_REPEAT_DEPTH:
                        raise ValueError("repeat nesting limit exceeded")
                    inner = raw_step.get("steps")
                    if not isinstance(inner, list) or not inner:
                        raise ValueError("op='repeat' requires non-empty 'steps'")
                    cnt = _opt_int(raw_step.get("count"), 1)
                    if cnt < 1:
                        raise ValueError(f"repeat count must be >= 1, got {cnt}")
                    if cnt > _MAX_REPEAT_COUNT:
                        raise ValueError(f"repeat count exceeds maximum ({_MAX_REPEAT_COUNT}), got {cnt}")
                    if _opt_float(raw_step.get("delay_ms"), 8.0) < 0:
                        raise ValueError("delay_ms must be >= 0")
                    inner_expanded, inner_plan = _validate_list(
                        inner,
                        depth=depth + 1,
                        path_prefix=f"{loc}.repeat.",
                        top_idx=t_idx,
                    )
                    step_expanded = cnt * inner_expanded
                    entry.update({"count": cnt, "expanded_steps": step_expanded, "steps": inner_plan})
                elif op == "ax_action":
                    rid = raw_step.get("ref")
                    if rid is None:
                        raise ValueError("ax_action requires 'ref'")
                    entry["ref"] = _opt_int(rid, 0)
                elif op == "focus":
                    if active_policy.active and (raw_step.get("app") is not None or raw_step.get("title") is not None):
                        active_policy.enforce(
                            app=_opt_str(raw_step.get("app"), "") or None,
                            title=_opt_str(raw_step.get("title"), "") or None,
                            action="focus",
                        )
                elif op == "window":
                    raw_wact = raw_step.get("window_action") if raw_step.get("window_action") is not None else raw_step.get("subaction")
                    if raw_wact is not None and not isinstance(raw_wact, str):
                        raise ValueError(f"Unsupported window action: {raw_wact!r}")
                    wact = (raw_wact or "focus").lower()
                    if wact not in DesktopEngine._WINDOW_CONTROL_ACTIONS:
                        raise ValueError(f"Unsupported window action: {wact!r}")
                    for k in ("x", "y", "w", "h"):
                        if raw_step.get(k) is not None:
                            val_i = _opt_int(raw_step[k], 0)
                            if k in ("w", "h") and val_i <= 0:
                                raise ValueError(f"window {k} must be > 0, got {val_i}")
                    if active_policy.active and (raw_step.get("app") is not None or raw_step.get("title") is not None):
                        active_policy.enforce(
                            app=_opt_str(raw_step.get("app"), "") or None,
                            title=_opt_str(raw_step.get("title"), "") or None,
                            action=f"window:{wact}",
                        )
                    entry["window_action"] = wact
                elif op == "launch":
                    cmd = raw_step.get("command")
                    if isinstance(cmd, str):
                        if not cmd.strip() or not shlex.split(cmd):
                            raise ValueError("Missing 'command' for launch")
                    elif isinstance(cmd, list):
                        if not cmd or not all(isinstance(a, str) for a in cmd) or not cmd[0].strip():
                            raise ValueError("Missing 'command' for launch")
                    else:
                        raise ValueError("Missing 'command' for launch")
                    if _opt_int(raw_step.get("timeout_ms"), 4000) < 0:
                        raise ValueError("timeout_ms must be >= 0")
                    if _opt_int(raw_step.get("wait_ms"), 500) < 0:
                        raise ValueError("wait_ms must be >= 0")
                    if active_policy.active:
                        active_policy.enforce(
                            command=cmd,
                            wait_app=_opt_str(raw_step.get("wait_app"), "") or None,
                            action="launch",
                        )
                elif op == "wait":
                    if _opt_int(raw_step.get("timeout_ms"), 4000) < 0:
                        raise ValueError("timeout_ms must be >= 0")
                    if _opt_float(raw_step.get("poll_ms"), 20.0) < 0:
                        raise ValueError("poll_ms must be >= 0")
                    DesktopEngine._parse_area(raw_step.get("area"), required=False)
                    for wk in ("app", "gone", "text"):
                        if raw_step.get(wk) is not None and not isinstance(raw_step[wk], str):
                            raise ValueError(f"wait '{wk}' must be a string, got {type(raw_step[wk]).__name__}")
                    occ_v = validate_occurrence(raw_step.get("occurrence"))
                    near_v = normalize_near_spec(raw_step.get("near"))
                    if occ_v is not None:
                        entry["occurrence"] = occ_v
                    if near_v is not None:
                        entry["near"] = near_v
                    if _opt_bool(raw_step.get("change"), False):
                        if _opt_float(raw_step.get("threshold_pct"), 0.15) < 0.0:
                            raise ValueError("threshold_pct must be >= 0")
                    elif not (raw_step.get("app") or raw_step.get("gone") or raw_step.get("text")):
                        if _opt_int(raw_step.get("ms"), 150) < 0:
                            raise ValueError("ms must be >= 0")
                elif op == "screenshot":
                    fmt = _opt_str(raw_step.get("format"), "jpeg").lower()
                    if fmt not in ("jpeg", "png"):
                        raise ValueError(f"Unsupported screenshot format: {fmt!r}")
                    if _opt_int(raw_step.get("max_width"), 1280) <= 0:
                        raise ValueError("max_width must be > 0")
                    q_val = _opt_int(raw_step.get("quality"), 75)
                    if not (1 <= q_val <= 100):
                        raise ValueError(f"quality must be between 1 and 100, got {q_val}")
                    if not background:
                        scope = _opt_str(raw_step.get("scope"), "screen").lower() or "screen"
                        if scope not in ("screen", "active", "window", "area", "ref"):
                            raise ValueError(f"Unsupported screenshot scope: {scope!r}")
                        if scope == "area":
                            DesktopEngine._parse_area(raw_step.get("area"), required=True)
                        elif scope == "ref":
                            if raw_step.get("ref") is None:
                                raise ValueError("scope='ref' requires ref=<int>")
                            _opt_int(raw_step["ref"], 0)
                            if _opt_int(raw_step.get("pad"), 40) < 0:
                                raise ValueError("pad must be >= 0")
                    else:
                        DesktopEngine._parse_area(raw_step.get("area"), required=False)
            except StepValidationError:
                raise
            except PolicyViolationError as exc:
                raise StepValidationError(t_idx, op, str(exc), path=loc, policy_violation=exc) from exc
            except ValueError as exc:
                raise StepValidationError(t_idx, op, str(exc), path=loc) from exc

            total_expanded += step_expanded
            if total_expanded > max_expanded_steps:
                raise StepValidationError(
                    t_idx,
                    op,
                    f"Expanded step count ({total_expanded}) exceeds maximum ({max_expanded_steps})",
                    path=loc,
                )
            plan.append(entry)
        return total_expanded, plan

    expanded_steps, plan = _validate_list(steps, depth=0, path_prefix="", top_idx=None)
    return {
        "ok": True,
        "background": bool(background),
        "step_count": len(steps),
        "expanded_steps": expanded_steps,
        "ops": [p["op"] for p in plan],
        "plan": plan,
    }


def normalized_to_screen(
    nx: float,
    ny: float,
    rect: tuple[int, int, int, int],
) -> tuple[int, int]:
    """Map normalized 0..1000 coordinates onto a screen rectangle (ox, oy, w, h)."""
    ox, oy, w, h = rect
    fx = max(0.0, min(1000.0, float(nx))) / 1000.0
    fy = max(0.0, min(1000.0, float(ny))) / 1000.0
    px = ox + int(round(fx * max(0, w - 1)))
    py = oy + int(round(fy * max(0, h - 1)))
    return px, py


def _format_diff_regions(diff_info: dict[str, Any] | None) -> str:
    """Format clustered changed_regions into a compact readable summary, or '' if none."""
    if not diff_info:
        return ""
    regs = diff_info.get("changed_regions")
    if not regs:
        return ""
    return ", ".join(
        f"[{r['x']},{r['y']},{r['w']}x{r['h']} {r['changed_pct']}%]"
        for r in regs
    )


def format_windows_compact(windows: list[dict[str, Any]], max_windows: int = 20) -> str:
    if not windows:
        return "(none)"
    lines: list[str] = []
    for w in windows[:max_windows]:
        flags: list[str] = []
        if w.get("active"):
            flags.append("ACTIVE")
        if w.get("minimized"):
            flags.append("min")
        if w.get("fullscreen"):
            flags.append("fs")
        fstr = (" [" + ",".join(flags) + "]") if flags else ""
        title = (w.get("title") or "")[:72]
        app = w.get("app") or "?"
        lines.append(
            f"  - {app} | {title!r} | rect=({w['x']},{w['y']},{w['w']}x{w['h']}) | id={w['id']}{fstr}"
        )
    if len(windows) > max_windows:
        lines.append(f"  ... (+{len(windows) - max_windows} more)")
    return "\n".join(lines)


class DesktopEngine:
    """Cross-platform orchestrator uniting capture, input, windows, a11y, clipboard, cursor overlay, and background mode."""

    def __init__(
        self,
        *,
        bus=None,
        windows=None,
        capture=None,
        a11y=None,
        clipboard=None,
        input_driver=None,
        overlay: CursorOverlay | None = None,
        background=None,
        ocr: FastOCR | None = None,
        policy: AppPolicy | None = None,
    ):
        self._is_windows = sys.platform == "win32"
        self._is_macos = sys.platform == "darwin"
        self._bus = bus if bus is not None else _init_session_bus()

        if self._is_windows:
            from win32_backend import (
                WinA11yTree,
                WinBackgroundSession,
                WinClipboard,
                WinInputDriver,
                WinScreenCapture,
                WinWindowManager,
            )
            self.windows = windows or WinWindowManager()
            self.capture = capture or WinScreenCapture(virtual_bounds_fn=self.windows.virtual_bounds)
            self.a11y = a11y or WinA11yTree()
            self.clipboard = clipboard or WinClipboard()
            self.input = input_driver or WinInputDriver(virtual_bounds_fn=self.windows.virtual_bounds)
            self.background = background or WinBackgroundSession(self.windows, self.capture)
        elif self._is_macos:
            from macos_backend import (
                MacA11yTree,
                MacBackgroundSession,
                MacClipboard,
                MacInputDriver,
                MacScreenCapture,
                MacWindowManager,
            )
            self.windows = windows or MacWindowManager()
            self.capture = capture or MacScreenCapture(virtual_bounds_fn=self.windows.virtual_bounds)
            self.a11y = a11y or MacA11yTree()
            self.clipboard = clipboard or MacClipboard()
            self.input = input_driver or MacInputDriver(virtual_bounds_fn=self.windows.virtual_bounds)
            self.background = background or MacBackgroundSession(self.windows, self.capture, self.input)
        else:
            from a11y import A11yTree
            from capture import ScreenCapture
            from clipboard import Clipboard
            from linux_bg import LinuxBackgroundSession
            from uinput_driver import InputDriver
            from windows import WindowManager

            self.windows = windows or WindowManager(session_bus=self._bus)
            self.capture = capture or ScreenCapture(session_bus=self._bus, virtual_bounds_fn=self.windows.virtual_bounds)
            self.a11y = a11y or A11yTree(session_bus=self._bus)
            self.clipboard = clipboard or Clipboard(session_bus=self._bus)
            self.input = input_driver or InputDriver(
                screen_size_fn=self.windows.screen_size,
                virtual_bounds_fn=self.windows.virtual_bounds,
            )
            self.background = background or LinuxBackgroundSession(win_mgr=self.windows)

        self.overlay = overlay if overlay is not None else CursorOverlay()
        self.ocr = ocr if ocr is not None else FastOCR()
        self.last_image_rect: tuple[int, int, int, int] | None = None
        self.last_bg_image_rect: tuple[int, int, int, int] | None = None
        self._pre_step_frame: Frame | None = None
        self._last_wait_frame: Frame | None = None
        self._prev_click: tuple[int, int, str] | None = None
        self._last_match_meta: dict[str, Any] | None = None
        self._ai_cursor_pos: tuple[float, float] | None = None
        self._clip_restore_gen = 0
        self._clip_restore_timer: threading.Timer | None = None
        self._clip_saved_orig: str | None = None
        self._clip_restore_lock = threading.Lock()
        self._smooth_default = os.environ.get("COMPUTER_USE_SMOOTH_CURSOR", "1").strip().lower() not in ("0", "false", "off")
        self._independent_cursor_default = os.environ.get("COMPUTER_USE_INDEPENDENT_CURSOR", "1").strip().lower() not in ("0", "false", "off")
        self._audit_path = os.environ.get("COMPUTER_USE_AUDIT_LOG", "").strip() or None
        self._audit_max_bytes = _env_int("COMPUTER_USE_AUDIT_MAX_BYTES", _AUDIT_DEFAULT_MAX_BYTES, min_val=0)
        self._audit_backups = _env_int("COMPUTER_USE_AUDIT_BACKUPS", _AUDIT_DEFAULT_BACKUPS, min_val=0)
        self._audit_lock = threading.Lock()
        self._explicit_policy: AppPolicy | None = policy
        self._tool_audit_state = threading.local()
        self._trace_path = os.environ.get("COMPUTER_USE_TRACE_FILE", "").strip() or None
        self._trace_lock = threading.Lock()
        self._telemetry_lock = threading.Lock()
        self._total_act_calls = 0
        self._total_steps_executed = 0
        self._total_captures = 0
        self._total_capture_ms = 0.0
        self._quick_screenshot_path: str | None = None

    def shutdown(self) -> None:
        self._flush_clip_restore()
        for fn in (
            getattr(self.overlay, "close", None),
            getattr(self.ocr, "close", None),
            getattr(self.input, "close", None),
            getattr(self.capture, "close", None),
            getattr(self.a11y, "close", None),
            (self.background.stop if (self.background and self.background.active) else None),
        ):
            if fn is not None:
                try:
                    fn()
                except Exception:
                    pass
        ss_path = self._quick_screenshot_path
        if ss_path:
            self._quick_screenshot_path = None
            try:
                os.unlink(ss_path)
            except OSError:
                pass

    def _virtual_bounds(self) -> tuple[int, int, int, int]:
        if hasattr(self.windows, "virtual_bounds"):
            return self.windows.virtual_bounds()
        sw, sh = self.windows.screen_size()
        return 0, 0, sw, sh

    def _clamp_screen(self, x: int, y: int) -> tuple[int, int]:
        vx, vy, vw, vh = self._virtual_bounds()
        return _clamp(x, vx, vx + max(1, vw) - 1), _clamp(y, vy, vy + max(1, vh) - 1)

    def _overlay_ignore_rects(self) -> list[tuple[int, int, int, int]]:
        if hasattr(self.overlay, "active_dirty_rect"):
            r = self.overlay.active_dirty_rect()
            if r is not None:
                return [r]
        return []

    def _is_ffm_compositor(self) -> bool:
        return getattr(self.windows, "backend", "") in ("hyprland", "sway")

    def _glide_ai_cursor(
        self,
        tx: int,
        ty: int,
        *,
        label: str = "AI",
        smooth: bool | None = None,
        duration_ms: int | None = None,
        move_os_cursor: bool = False,
    ) -> None:
        """Glide the custom cyan AI cursor to (tx, ty); 0 ms non-blocking on overlay thread when independent."""
        use_smooth = self._smooth_default if smooth is None else bool(smooth)
        start = self._ai_cursor_pos
        if start is None:
            cur = self._safe_user_cursor()
            start = (float(cur[0]), float(cur[1])) if cur is not None else (float(tx), float(ty))

        sx, sy = start
        dx, dy = float(tx) - sx, float(ty) - sy
        dist = math.hypot(dx, dy)

        if not use_smooth or dist < 6.0:
            self._ai_cursor_pos = (float(tx), float(ty))
            self.overlay.show_move(tx, ty, label=label)
            if move_os_cursor:
                self.input.move(tx, ty)
            return

        dur_ms = _opt_int(duration_ms, int(max(24.0, min(65.0, 20.0 + dist * 0.035))))
        # Non-blocking 120Hz glide on the overlay thread: zero sleep on the action critical path!
        if not move_os_cursor and hasattr(self.overlay, "glide_to"):
            self.overlay.glide_to(tx, ty, label=label, duration_ms=dur_ms, from_pos=(sx, sy))
            self._ai_cursor_pos = (float(tx), float(ty))
            return

        steps = max(4, min(10, dur_ms // 6))
        dt = (dur_ms / 1000.0) / steps
        arc = min(10.0, dist * 0.028)
        nx_perp = -dy / dist
        ny_perp = dx / dist

        for i in range(1, steps + 1):
            t = i / steps
            e = t * t * (3.0 - 2.0 * t)
            bend = math.sin(math.pi * t) * arc
            ix = sx + dx * e + nx_perp * bend
            iy = sy + dy * e + ny_perp * bend
            if i == steps:
                ix, iy = float(tx), float(ty)
            self.overlay.show_move(ix, iy, label=label)
            if move_os_cursor:
                self.input.move(int(round(ix)), int(round(iy)))
            if i < steps:
                time.sleep(dt)
        self._ai_cursor_pos = (float(tx), float(ty))

    def _safe_user_cursor(self) -> tuple[int, int] | None:
        try:
            if hasattr(self.windows, "cursor_pos"):
                return self.windows.cursor_pos()
            st = self.windows.state()
            return int(st["cursor"]["x"]), int(st["cursor"]["y"])
        except Exception:
            return None

    def _a11y_snapshot(self, active: dict[str, Any] | None, *, find: str | None = None, max_elements: int = 100, diff: str | bool = "auto") -> dict[str, Any]:
        win_rect = (int(active["x"]), int(active["y"]), int(active["w"]), int(active["h"])) if active else None
        return self.a11y.snapshot(
            app_hint=active.get("app") if active else None,
            title_hint=active.get("title") if active else None,
            pid_hint=active.get("pid") if active else None,
            window_id=active.get("id", "") if active else "",
            window_rect=win_rect,
            find=find,
            max_elements=max_elements,
            diff=diff,
        )

    _AUDIT_REDACT_KEYS = frozenset({"text", "value", "type_text"})
    _WINDOW_CONTROL_ACTIONS = frozenset({"focus", "minimize", "maximize", "unmaximize", "close", "move_resize"})

    @staticmethod
    def _parse_area(raw_area: Any, *, required: bool = False) -> tuple[int, int, int, int] | None:
        if raw_area is None:
            if required:
                raise ValueError("scope='area' requires area=[x, y, w, h]")
            return None
        if not isinstance(raw_area, (list, tuple)) or len(raw_area) != 4:
            raise ValueError("area must be a 4-element list [x, y, w, h]")
        vals: list[int] = []
        for item in raw_area:
            if item is None:
                raise ValueError("area elements must be integers, got None")
            vals.append(_opt_int(item, 0))
        x, y, w, h = vals
        if w <= 0 or h <= 0:
            raise ValueError("area width and height must be positive")
        return (x, y, w, h)

    @classmethod
    def _sanitize_audit_args(cls, obj: Any, _depth: int = 0) -> Any:
        """Recursively redact long text/value/type_text strings in audit payloads without mutating inputs."""
        if _depth > 16:
            return "<max-depth>"
        if isinstance(obj, dict):
            step_op = str(obj.get("op") or obj.get("action") or "").strip().lower()
            out: dict[str, Any] = {}
            for k, v in obj.items():
                if (
                    k in cls._AUDIT_REDACT_KEYS
                    and isinstance(v, str)
                    and (len(v) > 40 or (k == "text" and step_op in ("assert_clipboard", "wait_clipboard", "set_clipboard")))
                ):
                    out[k] = f"<{len(v)} chars>"
                else:
                    out[k] = cls._sanitize_audit_args(v, _depth + 1)
            return out
        if isinstance(obj, (list, tuple)):
            return [cls._sanitize_audit_args(item, _depth + 1) for item in obj]
        return obj

    def _rotate_audit_locked(self, path: str, incoming_bytes: int) -> None:
        max_bytes = int(self._audit_max_bytes)
        if max_bytes <= 0:
            return
        try:
            st = os.lstat(path)
        except OSError:
            return
        if not stat.S_ISREG(st.st_mode):
            return
        cur_size = st.st_size
        if cur_size <= 0 or (cur_size + incoming_bytes) <= max_bytes:
            return
        backups = max(0, int(self._audit_backups))
        if backups == 0:
            try:
                os.unlink(path)
            except OSError:
                pass
            return
        for idx in range(backups - 1, 0, -1):
            src = f"{path}.{idx}"
            dst = f"{path}.{idx + 1}"
            if os.path.exists(src):
                os.replace(src, dst)
        os.replace(path, f"{path}.1")

    def audit(
        self,
        tool: str,
        args: dict[str, Any],
        ok: bool,
        elapsed_ms: float,
        error: str | None = None,
        *,
        extra: dict[str, Any] | None = None,
    ) -> None:
        path = self._audit_path
        if not path:
            return
        try:
            safe_args = self._sanitize_audit_args(args)
            rec = {
                "ts": round(time.time(), 3),
                "tool": tool,
                "args": safe_args,
                "ok": ok,
                "elapsed_ms": round(elapsed_ms, 1),
            }
            if error:
                rec["error"] = error
            if extra:
                for ek, ev in extra.items():
                    if ek not in rec:
                        rec[ek] = ev
            payload = (json.dumps(rec, separators=(",", ":")) + "\n").encode("utf-8")
            parent = os.path.dirname(path)
            with self._audit_lock:
                try:
                    existing = os.lstat(path)
                    if not stat.S_ISREG(existing.st_mode):
                        return
                except FileNotFoundError:
                    pass
                if parent and not os.path.isdir(parent):
                    os.makedirs(parent, exist_ok=True)
                self._rotate_audit_locked(path, len(payload))
                flags = (
                    os.O_WRONLY
                    | os.O_CREAT
                    | os.O_APPEND
                    | getattr(os, "O_BINARY", 0)
                    | getattr(os, "O_NOFOLLOW", 0)
                )
                fd = os.open(path, flags, 0o600)
                try:
                    if hasattr(os, "fchmod"):
                        try:
                            st = os.fstat(fd)
                            if (st.st_mode & 0o777) != 0o600:
                                os.fchmod(fd, 0o600)
                        except OSError:
                            pass
                    with os.fdopen(fd, "wb") as f:
                        fd = -1
                        f.write(payload)
                finally:
                    if fd >= 0:
                        try:
                            os.close(fd)
                        except OSError:
                            pass
        except Exception:
            pass

    @property
    def policy(self) -> AppPolicy:
        if self._explicit_policy is not None:
            return self._explicit_policy
        return AppPolicy.from_env()

    def _begin_tool_audit_scope(self) -> None:
        self._tool_audit_state.audited = False

    def _mark_tool_audited(self) -> None:
        self._tool_audit_state.audited = True

    def _consume_tool_audited(self) -> bool:
        was = bool(getattr(self._tool_audit_state, "audited", False))
        self._tool_audit_state.audited = False
        return was

    def _audit_policy_denial(
        self,
        tool: str,
        args: dict[str, Any],
        exc: PolicyViolationError,
        *,
        elapsed_ms: float = 0.0,
    ) -> None:
        self.audit(
            tool,
            args,
            False,
            elapsed_ms,
            str(exc),
            extra={
                "policy_denied": True,
                "policy_mode": exc.mode,
                "policy_rule": exc.rule,
            },
        )
        exc._audited = True
        self._mark_tool_audited()

    def _lookup_window_for_policy(
        self,
        *,
        window_id: Any = None,
        app: Any = None,
        title: Any = None,
    ) -> dict[str, Any] | None:
        if not hasattr(self.windows, "find_window"):
            return None
        try:
            win = self.windows.find_window(window_id=window_id, app=app, title=title)
            return win if isinstance(win, dict) else None
        except Exception:
            return None

    def _enforce_app_policy(
        self,
        tool: str,
        args: dict[str, Any],
        *,
        app: str | None = None,
        title: str | None = None,
        command: Any = None,
        wait_app: str | None = None,
        window: dict[str, Any] | None = None,
        action: str | None = None,
        elapsed_ms: float = 0.0,
    ) -> PolicyDecision:
        pol = self.policy
        if not pol.active:
            return PolicyDecision(allowed=True, mode="permissive", rule=None, reason="permissive")
        try:
            return pol.enforce(
                app=app,
                title=title,
                command=command,
                wait_app=wait_app,
                window=window,
                action=action,
            )
        except PolicyViolationError as exc:
            self._audit_policy_denial(tool, args, exc, elapsed_ms=elapsed_ms)
            raise

    def _enforce_window_target_policy(
        self,
        tool: str,
        args: dict[str, Any],
        *,
        window_id: Any = None,
        app: Any = None,
        title: Any = None,
        action: str | None = None,
        elapsed_ms: float = 0.0,
    ) -> PolicyDecision:
        pol = self.policy
        if not pol.active:
            return PolicyDecision(allowed=True, mode="permissive", rule=None, reason="permissive")
        win = self._lookup_window_for_policy(window_id=window_id, app=app, title=title)
        app_s = str(app) if app is not None else None
        title_s = str(title) if title is not None else None
        return self._enforce_app_policy(
            tool,
            args,
            app=app_s,
            title=title_s,
            window=win,
            action=action,
            elapsed_ms=elapsed_ms,
        )

    @staticmethod
    def _default_trace_path() -> str:
        uid_tag = str(os.getuid()) if hasattr(os, "getuid") else "user"
        return os.path.join(tempfile.gettempdir(), f"computer-use-trace-{uid_tag}.jsonl")

    def _write_trace_record(self, path: str, record: dict[str, Any]) -> bool:
        """Append one sanitized JSONL trace record with lock serialization, 0o600 permissions, and O_NOFOLLOW."""
        try:
            payload = (json.dumps(record, separators=(",", ":")) + "\n").encode("utf-8")
            parent = os.path.dirname(path)
            with self._trace_lock:
                try:
                    existing = os.lstat(path)
                    if not stat.S_ISREG(existing.st_mode):
                        return False
                except FileNotFoundError:
                    pass
                if parent and not os.path.isdir(parent):
                    os.makedirs(parent, exist_ok=True)
                flags = (
                    os.O_WRONLY
                    | os.O_CREAT
                    | os.O_APPEND
                    | getattr(os, "O_BINARY", 0)
                    | getattr(os, "O_NOFOLLOW", 0)
                )
                fd = os.open(path, flags, 0o600)
                try:
                    if hasattr(os, "fchmod"):
                        try:
                            st = os.fstat(fd)
                            if (st.st_mode & 0o777) != 0o600:
                                os.fchmod(fd, 0o600)
                        except OSError:
                            pass
                    with os.fdopen(fd, "wb") as f:
                        fd = -1
                        f.write(payload)
                finally:
                    if fd >= 0:
                        try:
                            os.close(fd)
                        except OSError:
                            pass
            return True
        except Exception:
            return False

    def _record_capture_telemetry(self, frame: Frame | None, fallback_ms: float = 0.0) -> Frame | None:
        if frame is not None:
            raw_ms = getattr(frame, "capture_ms", fallback_ms)
            try:
                ms = float(raw_ms) if raw_ms is not None else float(fallback_ms)
            except (TypeError, ValueError):
                ms = float(fallback_ms)
            if not math.isfinite(ms) or ms < 0.0:
                ms = max(0.0, float(fallback_ms))
            with self._telemetry_lock:
                self._total_captures += 1
                self._total_capture_ms += ms
        return frame

    def _capture_screen(self, **kwargs: Any) -> Frame:
        t0 = time.perf_counter()
        frame = self.capture.capture(**kwargs)
        elapsed = (time.perf_counter() - t0) * 1000.0
        self._record_capture_telemetry(frame, fallback_ms=elapsed)
        return frame

    def _capture_background(self, **kwargs: Any) -> Frame:
        t0 = time.perf_counter()
        frame = self.background.capture(**kwargs)
        elapsed = (time.perf_counter() - t0) * 1000.0
        self._record_capture_telemetry(frame, fallback_ms=elapsed)
        return frame

    def get_telemetry(self) -> dict[str, Any]:
        """Return lightweight in-process session telemetry counters."""
        with self._telemetry_lock:
            act_calls = self._total_act_calls
            steps_exec = self._total_steps_executed
            captures = self._total_captures
            cap_ms_sum = self._total_capture_ms
        ocr_hits = 0
        ocr_misses = 0
        stats_fn = getattr(self.ocr, "cache_stats", None)
        if callable(stats_fn):
            try:
                h_v, m_v = stats_fn()
                ocr_hits, ocr_misses = int(h_v), int(m_v)
            except Exception:
                pass
        else:
            ocr_hits = int(getattr(self.ocr, "cache_hits", 0) or 0)
            ocr_misses = int(getattr(self.ocr, "cache_misses", 0) or 0)
        return {
            "total_act_calls": act_calls,
            "total_steps_executed": steps_exec,
            "total_captures": captures,
            "ocr_cache_hits": ocr_hits,
            "ocr_cache_misses": ocr_misses,
            "avg_capture_ms": round(cap_ms_sum / captures, 2) if captures > 0 else 0.0,
        }

    def _scope_rect(self, coord_scope: str, active_win: dict[str, Any] | None, *, background: bool = False) -> tuple[int, int, int, int]:
        scope = (coord_scope or "screen").lower()
        if background:
            if self.last_bg_image_rect is not None:
                return self.last_bg_image_rect
            if self.background.active and hasattr(self.background, "window_rect"):
                return self.background.window_rect()
            if not (self._is_windows or self._is_macos) and self.background.active:
                bw, bh = self.background.size
                return (0, 0, bw, bh)
            return self._virtual_bounds()
        if scope == "last_image" and self.last_image_rect is not None:
            return self.last_image_rect
        if scope == "active" and active_win is not None:
            return (int(active_win["x"]), int(active_win["y"]), int(active_win["w"]), int(active_win["h"]))
        return self._virtual_bounds()

    @staticmethod
    def _extract_match_meta(hit: dict[str, Any] | None) -> dict[str, Any]:
        if not hit:
            return {}
        out: dict[str, Any] = {}
        for k in ("occurrence_count", "selected_index", "anchor_pos", "anchor_text", "near_direction", "distance_px"):
            if hit.get(k) is not None:
                out[k] = hit[k]
        return out

    def _find_ocr_hit(self, frame: Frame, query: str, *, case_sensitive: bool = False) -> dict[str, Any] | None:
        if not case_sensitive:
            return self.ocr.find_text(frame, query)
        try:
            return self.ocr.find_text(frame, query, case_sensitive=True)
        except TypeError:
            scan_fn = getattr(self.ocr, "scan_frame", None)
            if callable(scan_fn):
                return match_ocr_phrase(scan_fn(frame), query, case_sensitive=True)
            hit = self.ocr.find_text(frame, query)
            if hit is not None and query.strip() in str(hit.get("text") or ""):
                return hit
            return None

    def _find_ocr_match_with_meta(
        self,
        frame: Frame,
        query: str,
        *,
        case_sensitive: bool = False,
        occurrence: int | None = None,
        near: str | dict[str, Any] | None = None,
        fallback_anchors: list[dict[str, Any]] | None = None,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        occ = validate_occurrence(occurrence)
        near_spec = normalize_near_spec(near)
        if occ is None and near_spec is None:
            hit = self._find_ocr_hit(frame, query, case_sensitive=case_sensitive)
            if hit is None:
                return None, {"reason": f"No match found for {query!r}", "occurrence_count": 0}
            return hit, None
        scan_fn = getattr(self.ocr, "scan_frame", None)
        if callable(scan_fn):
            words = scan_fn(frame)
            cands = match_all_ocr_phrases(words, query, case_sensitive=case_sensitive)
            anchors = (
                match_all_ocr_phrases(words, near_spec["text"], case_sensitive=case_sensitive)
                if near_spec is not None
                else None
            )
            if near_spec is not None and not anchors and fallback_anchors:
                anchors = list(fallback_anchors)
            return select_spatial_match(cands, query, occurrence=occ, near=near_spec, anchor_candidates=anchors)
        hit = self._find_ocr_hit(frame, query, case_sensitive=case_sensitive)
        cands = [hit] if hit is not None else []
        anchors = None
        if near_spec is not None:
            a_hit = self._find_ocr_hit(frame, near_spec["text"], case_sensitive=case_sensitive)
            anchors = [a_hit] if a_hit is not None else (list(fallback_anchors) if fallback_anchors else [])
        return select_spatial_match(cands, query, occurrence=occ, near=near_spec, anchor_candidates=anchors)

    def _find_any_ocr_hit(
        self,
        frame: Frame,
        queries: list[str],
        *,
        case_sensitive: bool = False,
    ) -> tuple[int, str, dict[str, Any]] | None:
        if len(queries) == 1:
            hit = self._find_ocr_hit(frame, queries[0], case_sensitive=case_sensitive)
            return (0, queries[0], hit) if hit is not None else None
        scan_fn = getattr(self.ocr, "scan_frame", None)
        if callable(scan_fn):
            words = scan_fn(frame)
            for idx, q in enumerate(queries):
                hit = match_ocr_phrase(words, q, case_sensitive=case_sensitive)
                if hit is not None:
                    return idx, q, hit
            return None
        for idx, q in enumerate(queries):
            hit = self._find_ocr_hit(frame, q, case_sensitive=case_sensitive)
            if hit is not None:
                return idx, q, hit
        return None

    def _find_any_ocr_match_with_meta(
        self,
        frame: Frame,
        queries: list[str],
        *,
        case_sensitive: bool = False,
        occurrence: int | None = None,
        near: str | dict[str, Any] | None = None,
        fallback_anchors: list[dict[str, Any]] | None = None,
    ) -> tuple[tuple[int, str, dict[str, Any]] | None, dict[str, Any] | None]:
        occ = validate_occurrence(occurrence)
        near_spec = normalize_near_spec(near)
        if occ is None and near_spec is None:
            hit = self._find_any_ocr_hit(frame, queries, case_sensitive=case_sensitive)
            return hit, None
        scan_fn = getattr(self.ocr, "scan_frame", None)
        last_miss: dict[str, Any] | None = None
        if callable(scan_fn):
            words = scan_fn(frame)
            anchors = (
                match_all_ocr_phrases(words, near_spec["text"], case_sensitive=case_sensitive)
                if near_spec is not None
                else None
            )
            if near_spec is not None and not anchors and fallback_anchors:
                anchors = list(fallback_anchors)
            for idx, q in enumerate(queries):
                cands = match_all_ocr_phrases(words, q, case_sensitive=case_sensitive)
                chosen, miss = select_spatial_match(
                    cands, q, occurrence=occ, near=near_spec, anchor_candidates=anchors,
                )
                if chosen is not None:
                    return (idx, q, chosen), None
                if miss is not None:
                    last_miss = miss
            return None, last_miss
        for idx, q in enumerate(queries):
            chosen, miss = self._find_ocr_match_with_meta(
                frame, q, case_sensitive=case_sensitive, occurrence=occ, near=near_spec, fallback_anchors=fallback_anchors,
            )
            if chosen is not None:
                return (idx, q, chosen), None
            if miss is not None:
                last_miss = miss
        return None, last_miss

    def _find_all_a11y_matches(
        self,
        query: str,
        *,
        case_sensitive: bool = False,
        area: tuple[int, int, int, int] | None = None,
        match_mode: str = "substring",
    ) -> list[dict[str, Any]]:
        def _in_area(el: dict[str, Any]) -> bool:
            if area is None:
                return True
            center = el.get("center")
            if not center or len(center) < 2:
                return False
            cx, cy = int(center[0]), int(center[1])
            ax, ay, aw, ah = area
            return ax <= cx < ax + aw and ay <= cy < ay + ah

        raw_q = query.strip()
        if not raw_q:
            return []
        q = raw_q if case_sensitive else raw_q.lower()
        rx = re.compile(raw_q, 0 if case_sensitive else re.IGNORECASE) if match_mode == "regex" else None
        ref_map = getattr(self.a11y, "_ref_map", None)
        exact: list[dict[str, Any]] = []
        sub: list[dict[str, Any]] = []
        if isinstance(ref_map, dict) and ref_map:
            for el in ref_map.values():
                if not isinstance(el, dict) or not _in_area(el):
                    continue
                raw_label = str(el.get("name") or el.get("text") or "").strip()
                if not raw_label:
                    continue
                if match_mode == "regex":
                    assert rx is not None
                    m_rx = rx.search(raw_label)
                    if not m_rx:
                        continue
                    kind = "regex"
                    matched_txt = m_rx.group(0) or raw_label
                else:
                    cmp_label = raw_label if case_sensitive else raw_label.lower()
                    if cmp_label == q:
                        kind = "exact"
                        matched_txt = raw_label
                    elif match_mode == "substring" and q in cmp_label:
                        kind = "substring"
                        matched_txt = raw_label
                    else:
                        continue
                center = el.get("center")
                bbox = el.get("bbox")
                if bbox and len(bbox) == 4:
                    bx, by, bw, bh = int(bbox[0]), int(bbox[1]), max(1, int(bbox[2])), max(1, int(bbox[3]))
                    cx = int(center[0]) if (center and len(center) >= 2) else (bx + bw // 2)
                    cy = int(center[1]) if (center and len(center) >= 2) else (by + bh // 2)
                elif center and len(center) >= 2:
                    cx, cy = int(center[0]), int(center[1])
                    bx, by, bw, bh = cx, cy, 1, 1
                else:
                    continue
                entry = {
                    "text": matched_txt,
                    "bbox": [bx, by, bw, bh],
                    "center": [cx, cy],
                    "conf": 100.0,
                    "match_type": kind,
                    "source": "ax-cache",
                }
                if kind in ("exact", "regex"):
                    exact.append(entry)
                else:
                    sub.append(entry)
            chosen = exact if exact else sub
            if chosen:
                chosen.sort(key=lambda m: (m["center"][1] // 16, m["bbox"][0], m["bbox"][1]))
                return chosen
            if match_mode in ("exact", "regex"):
                return []
        if match_mode == "regex":
            return []
        el = self._match_a11y_text(query, case_sensitive=case_sensitive, area=area)
        if el is None:
            return []
        el_label = str(el.get("name") or el.get("text") or "").strip()
        if match_mode == "exact":
            cmp_el = el_label if case_sensitive else el_label.lower()
            if cmp_el != q:
                return []
        center = el.get("center") or [0, 0]
        bbox = el.get("bbox") or [int(center[0]), int(center[1]), 1, 1]
        return [{
            "text": el_label or query,
            "bbox": [int(bbox[0]), int(bbox[1]), max(1, int(bbox[2])), max(1, int(bbox[3]))],
            "center": [int(center[0]), int(center[1])],
            "conf": 100.0,
            "match_type": "exact" if match_mode == "exact" else "ax",
            "source": "ax-cache",
        }]

    @staticmethod
    def _filter_words_to_area(
        words: list[dict[str, Any]],
        area: tuple[int, int, int, int] | None,
    ) -> list[dict[str, Any]]:
        if area is None:
            return words
        ax, ay, aw, ah = area
        out: list[dict[str, Any]] = []
        for w in words:
            if not isinstance(w, dict):
                continue
            if "cx" in w and "cy" in w:
                cx, cy = float(w["cx"]), float(w["cy"])
            elif "center" in w and isinstance(w["center"], (list, tuple)) and len(w["center"]) >= 2:
                cx, cy = float(w["center"][0]), float(w["center"][1])
            elif "x" in w and "y" in w:
                cx = float(w["x"]) + float(w.get("w", 0)) * 0.5
                cy = float(w["y"]) + float(w.get("h", 0)) * 0.5
            else:
                continue
            if ax <= cx < ax + aw and ay <= cy < ay + ah:
                out.append(w)
        return out

    @staticmethod
    def _match_ocr_regex_candidates(
        words: list[dict[str, Any]],
        pattern: str,
        *,
        case_sensitive: bool = False,
    ) -> list[dict[str, Any]]:
        """Find reading-order OCR candidates matching a regex across grouped lines and individual words."""
        if not words:
            return []
        rx = re.compile(pattern, 0 if case_sensitive else re.IGNORECASE)
        candidates: list[dict[str, Any]] = []
        seen_boxes: set[tuple[int, int, int, int]] = set()

        for ln in group_ocr_lines(words):
            ltxt = str(ln.get("text") or "")
            m = rx.search(ltxt)
            if not m:
                continue
            bbox = ln.get("bbox") or [0, 0, 1, 1]
            center = ln.get("center") or [int(bbox[0]) + int(bbox[2]) // 2, int(bbox[1]) + int(bbox[3]) // 2]
            bkey = (int(bbox[0]), int(bbox[1]), int(bbox[2]), int(bbox[3]))
            if bkey in seen_boxes:
                continue
            seen_boxes.add(bkey)
            candidates.append({
                "text": m.group(0) or ltxt,
                "bbox": [bkey[0], bkey[1], max(1, bkey[2]), max(1, bkey[3])],
                "center": [int(center[0]), int(center[1])],
                "conf": float(ln.get("conf", 90.0)),
                "match_type": "regex",
            })

        # Also check individual words in case line joining separated or altered punctuation
        for w in words:
            wtxt = str(w.get("text") or "")
            m = rx.search(wtxt)
            if not m:
                continue
            bx = int(w.get("x", 0))
            by = int(w.get("y", 0))
            bw = max(1, int(w.get("w", 1)))
            bh = max(1, int(w.get("h", 1)))
            cx = int(w.get("cx", bx + bw // 2))
            cy = int(w.get("cy", by + bh // 2))
            already_covered = any(
                c["bbox"][0] <= cx <= c["bbox"][0] + c["bbox"][2]
                and c["bbox"][1] <= cy <= c["bbox"][1] + c["bbox"][3]
                for c in candidates
            )
            if already_covered:
                continue
            bkey = (bx, by, bw, bh)
            if bkey in seen_boxes:
                continue
            seen_boxes.add(bkey)
            candidates.append({
                "text": m.group(0) or wtxt,
                "bbox": [bx, by, bw, bh],
                "center": [cx, cy],
                "conf": float(w.get("conf", 90.0)),
                "match_type": "regex",
            })

        candidates.sort(key=lambda c: (c["center"][1] // 16, c["bbox"][0], c["bbox"][1]))
        return candidates

    def _find_assert_gone_hit(
        self,
        query: str,
        active_win: dict[str, Any] | None,
        *,
        match_mode: str,
        case_sensitive: bool,
        area: tuple[int, int, int, int] | None,
        allow_ocr: bool,
        background: bool,
        occurrence: int | None,
        near: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        """Check AX and OCR once for unwanted text; return hit dict if present, else None."""
        ax_anchors: list[dict[str, Any]] | None = None
        if not background and self.a11y.available:
            if not getattr(self.a11y, "_ref_map", None):
                try:
                    self._a11y_snapshot(active_win, diff=False)
                except Exception:
                    pass
            ax_cands = self._find_all_a11y_matches(
                query, case_sensitive=case_sensitive, area=area, match_mode=match_mode,
            )
            if near is not None:
                ax_anchors = self._find_all_a11y_matches(
                    near["text"], case_sensitive=case_sensitive, area=area, match_mode="substring",
                )
            if ax_cands:
                if occurrence is not None or near is not None:
                    ax_hit, _ = select_spatial_match(
                        ax_cands, query, occurrence=occurrence, near=near, anchor_candidates=ax_anchors,
                    )
                else:
                    ax_hit = ax_cands[0]
                if ax_hit is not None:
                    return {
                        "text": str(ax_hit.get("text") or query),
                        "pos": [int(ax_hit["center"][0]), int(ax_hit["center"][1])],
                        "source": f"ax({match_mode})",
                    }

        if allow_ocr and self.ocr.available:
            frame: Frame | None = None
            if background:
                frame = self._capture_background(area=area)
            elif self.capture.backend != "unavailable":
                frame = self._capture_screen(
                    scope="area" if area is not None else "screen",
                    area=area,
                    include_cursor=False,
                )
            if frame is not None:
                raw_words = self.ocr.scan_frame(frame)
                words = self._filter_words_to_area(raw_words, area)
                anchors: list[dict[str, Any]] | None = None
                if near is not None:
                    anchors = match_all_ocr_phrases(words, near["text"], case_sensitive=case_sensitive)
                    if not anchors and ax_anchors:
                        anchors = ax_anchors
                if match_mode == "regex":
                    cands = self._match_ocr_regex_candidates(words, query, case_sensitive=case_sensitive)
                elif match_mode == "exact":
                    cands = [
                        c for c in match_all_ocr_phrases(words, query, case_sensitive=case_sensitive)
                        if c.get("match_type") == "exact"
                    ]
                else:
                    cands = match_all_ocr_phrases(words, query, case_sensitive=case_sensitive)

                if cands:
                    if occurrence is not None or near is not None:
                        ocr_hit, _ = select_spatial_match(
                            cands, query, occurrence=occurrence, near=near, anchor_candidates=anchors,
                        )
                    else:
                        ocr_hit = cands[0]
                    if ocr_hit is not None:
                        return {
                            "text": str(ocr_hit.get("text") or query),
                            "pos": [int(ocr_hit["center"][0]), int(ocr_hit["center"][1])],
                            "source": f"ocr({ocr_hit.get('match_type') or match_mode})",
                        }
        return None

    def _run_assert_gone(
        self,
        step: dict[str, Any],
        active_win: dict[str, Any] | None,
        *,
        background: bool,
    ) -> dict[str, Any]:
        """Instant non-destructive check verifying target text is absent (AX + OCR); raises AssertionError if found."""
        q = str(step.get("text") or "").strip()
        if not q:
            raise ValueError("assert_gone requires a non-empty 'text' string")
        timeout_ms = max(0, min(15000, _opt_int(step.get("timeout_ms"), 0)))
        poll_s = max(0.01, min(0.5, _opt_float(step.get("poll_ms"), 20.0) / 1000.0))
        area = self._parse_area(step.get("area"), required=False)
        allow_ocr = _opt_bool(step.get("ocr"), True)
        case_sensitive = _opt_bool(step.get("case_sensitive"), False)
        match_mode = normalize_assert_match_mode(step, pattern=q, case_sensitive=case_sensitive)
        occ = validate_occurrence(step.get("occurrence"))
        near_spec = normalize_near_spec(step.get("near"))

        t_start = time.monotonic()
        deadline = t_start + timeout_ms / 1000.0
        last_hit: dict[str, Any] | None = None
        while True:
            last_hit = self._find_assert_gone_hit(
                q,
                active_win,
                match_mode=match_mode,
                case_sensitive=case_sensitive,
                area=area,
                allow_ocr=allow_ocr,
                background=background,
                occurrence=occ,
                near=near_spec,
            )
            if last_hit is None:
                return {
                    "text": q,
                    "absent": True,
                    "match": match_mode,
                    "elapsed_ms": round((time.monotonic() - t_start) * 1000.0, 1),
                }
            if timeout_ms <= 0 or time.monotonic() >= deadline:
                break
            time.sleep(poll_s)

        matched_txt = last_hit.get("text") or q
        pos = last_hit.get("pos")
        src = last_hit.get("source") or "ocr"
        raise AssertionError(
            f"assert_gone failed: unwanted text {matched_txt!r} (query={q!r}, match={match_mode!r}) "
            f"found at {pos} via {src} (area={list(area) if area else None}, case_sensitive={case_sensitive})"
        )

    @staticmethod
    def _window_field_matches(
        candidate: str,
        pattern: str,
        *,
        match_mode: str,
        case_sensitive: bool,
        compiled_rx: re.Pattern[str] | None = None,
    ) -> bool:
        if match_mode == "regex":
            assert compiled_rx is not None
            return bool(compiled_rx.search(candidate))
        if match_mode == "exact":
            return (candidate == pattern) if case_sensitive else (candidate.lower() == pattern.lower())
        return (pattern in candidate) if case_sensitive else (pattern.lower() in candidate.lower())

    @staticmethod
    def _compact_window_info(w: dict[str, Any]) -> dict[str, Any]:
        return {
            k: w[k]
            for k in ("id", "app", "title", "x", "y", "w", "h", "active", "minimized", "fullscreen")
            if k in w
        }

    def _find_matching_windows(
        self,
        *,
        app_q: str | None,
        title_q: str | None,
        match_mode: str,
        case_sensitive: bool,
        app_rx: re.Pattern[str] | None,
        title_rx: re.Pattern[str] | None,
    ) -> tuple[list[dict[str, Any]], int]:
        st = self.windows.state()
        raw_windows = st.get("windows") if isinstance(st, dict) else []
        all_windows = [w for w in (raw_windows or []) if isinstance(w, dict)]
        matches: list[dict[str, Any]] = []
        for w in all_windows:
            if app_q is not None:
                w_app = str(w.get("app") or "")
                if not self._window_field_matches(w_app, app_q, match_mode=match_mode, case_sensitive=case_sensitive, compiled_rx=app_rx):
                    continue
            if title_q is not None:
                w_title = str(w.get("title") or "")
                if not self._window_field_matches(w_title, title_q, match_mode=match_mode, case_sensitive=case_sensitive, compiled_rx=title_rx):
                    continue
            matches.append(w)
        return matches, len(all_windows)

    def _run_assert_window(self, step: dict[str, Any]) -> dict[str, Any]:
        """Instant non-destructive window presence/absence assertion (zero sleep, works foreground & background)."""
        spec = normalize_assert_window_spec(step)
        app_q: str | None = spec["app"]
        title_q: str | None = spec["title"]
        expect_absent: bool = spec["absent"]
        cs: bool = spec["case_sensitive"]
        match_mode: str = spec["match"]

        flags = 0 if cs else re.IGNORECASE
        app_rx = re.compile(app_q, flags) if (match_mode == "regex" and app_q is not None) else None
        title_rx = re.compile(title_q, flags) if (match_mode == "regex" and title_q is not None) else None

        matches, total_windows = self._find_matching_windows(
            app_q=app_q,
            title_q=title_q,
            match_mode=match_mode,
            case_sensitive=cs,
            app_rx=app_rx,
            title_rx=title_rx,
        )

        criteria_parts: list[str] = []
        if app_q is not None:
            criteria_parts.append(f"app={app_q!r}")
        if title_q is not None:
            criteria_parts.append(f"title={title_q!r}")
        criteria = ", ".join(criteria_parts)

        if expect_absent:
            if not matches:
                return {"absent": True, "count": 0, "match": match_mode}
            ranked = sorted(matches, key=lambda w: (0 if w.get("active") else 1, 1 if w.get("minimized") else 0))
            best = self._compact_window_info(ranked[0])
            raise AssertionError(
                f"assert_window failed: expected window matching {criteria} (match={match_mode!r}, case_sensitive={cs}) "
                f"to be absent, but found {len(matches)} matching window(s) "
                f"(first: app={best.get('app')!r}, title={best.get('title')!r}, id={best.get('id')!r})"
            )

        if matches:
            ranked = sorted(matches, key=lambda w: (0 if w.get("active") else 1, 1 if w.get("minimized") else 0))
            best = self._compact_window_info(ranked[0])
            return {"matched": True, "count": len(matches), "match": match_mode, "window": best}

        raise AssertionError(
            f"assert_window failed: expected window matching {criteria} (match={match_mode!r}, case_sensitive={cs}) "
            f"to be present, but found 0 matching windows among {total_windows} open window(s)"
        )

    def _run_wait_window(self, step: dict[str, Any]) -> dict[str, Any]:
        """Poll window list until a matching window appears or disappears (zero sleep when already satisfied)."""
        spec = normalize_wait_window_spec(step)
        app_q: str | None = spec["app"]
        title_q: str | None = spec["title"]
        expect_absent: bool = spec["absent"]
        cs: bool = spec["case_sensitive"]
        match_mode: str = spec["match"]
        timeout_ms: int = spec["timeout_ms"]
        poll_s: float = float(spec["poll_ms"]) / 1000.0

        flags = 0 if cs else re.IGNORECASE
        app_rx = re.compile(app_q, flags) if (match_mode == "regex" and app_q is not None) else None
        title_rx = re.compile(title_q, flags) if (match_mode == "regex" and title_q is not None) else None

        criteria_parts: list[str] = []
        if app_q is not None:
            criteria_parts.append(f"app={app_q!r}")
        if title_q is not None:
            criteria_parts.append(f"title={title_q!r}")
        criteria = ", ".join(criteria_parts)

        t_start = time.monotonic()
        deadline = t_start + (timeout_ms / 1000.0)
        polls = 0
        last_matches: list[dict[str, Any]] = []
        last_total = 0

        while True:
            polls += 1
            matches, total_windows = self._find_matching_windows(
                app_q=app_q,
                title_q=title_q,
                match_mode=match_mode,
                case_sensitive=cs,
                app_rx=app_rx,
                title_rx=title_rx,
            )
            last_matches = matches
            last_total = total_windows
            waited_ms = round((time.monotonic() - t_start) * 1000.0, 1)

            if expect_absent:
                if not matches:
                    return {
                        "absent": True,
                        "count": 0,
                        "match": match_mode,
                        "waited_ms": waited_ms,
                        "polls": polls,
                    }
            else:
                if matches:
                    ranked = sorted(matches, key=lambda w: (0 if w.get("active") else 1, 1 if w.get("minimized") else 0))
                    best = self._compact_window_info(ranked[0])
                    return {
                        "matched": True,
                        "count": len(matches),
                        "match": match_mode,
                        "window": best,
                        "waited_ms": waited_ms,
                        "polls": polls,
                    }

            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                break
            if poll_s > 0.0:
                time.sleep(min(poll_s, remaining))

        if expect_absent:
            ranked = sorted(last_matches, key=lambda w: (0 if w.get("active") else 1, 1 if w.get("minimized") else 0))
            best = self._compact_window_info(ranked[0])
            raise TargetNotFoundError(
                f"wait_window timed out after {timeout_ms}ms: window matching {criteria} "
                f"(match={match_mode!r}, case_sensitive={cs}) is still present "
                f"({len(last_matches)} matching; first: app={best.get('app')!r}, title={best.get('title')!r}, id={best.get('id')!r})"
            )

        raise TargetNotFoundError(
            f"wait_window timed out after {timeout_ms}ms: no window matching {criteria} "
            f"(match={match_mode!r}, case_sensitive={cs}) appeared among {last_total} open window(s)"
        )

    def _run_wait_stable(
        self,
        step: dict[str, Any],
        active_win: dict[str, Any] | None = None,
        *,
        background: bool = False,
    ) -> dict[str, Any]:
        """Poll screen, active/named window, area, or background frame until consecutive diffs stay <= threshold_pct for stable_ms."""
        spec = normalize_wait_stable_spec(step, background=background)
        stable_ms: int = max(0, min(15000, spec["stable_ms"]))
        timeout_ms: int = max(0, min(30000, spec["timeout_ms"]))
        poll_s: float = max(0.0, min(1.0, float(spec["poll_ms"]) / 1000.0))
        threshold_pct: float = float(spec["threshold_pct"])
        scope: str = spec["scope"]
        area: tuple[int, int, int, int] | None = spec["area"]

        wid: str | None = None
        active_rect: tuple[int, int, int, int] | None = None
        ignore_rects: list[tuple[int, int, int, int]] = []
        if not background:
            ignore_rects = self._overlay_ignore_rects()
            if scope == "active":
                if active_win and all(k in active_win for k in ("x", "y", "w", "h")):
                    active_rect = (
                        int(active_win["x"]),
                        int(active_win["y"]),
                        int(active_win["w"]),
                        int(active_win["h"]),
                    )
            elif scope == "window":
                win = self.windows.find_window(
                    window_id=spec["window_id"],
                    app=spec["app"],
                    title=spec["title"],
                )
                if win is None:
                    raise TargetNotFoundError(
                        f"wait_stable: target window not found (window_id={spec['window_id']!r}, "
                        f"app={spec['app']!r}, title={spec['title']!r})"
                    )
                wid = win.get("id")
                if all(k in win for k in ("x", "y", "w", "h")):
                    active_rect = (int(win["x"]), int(win["y"]), int(win["w"]), int(win["h"]))

        def _cap() -> Frame:
            if background:
                return self._capture_background(area=area)
            return self._capture_screen(
                scope=scope,
                area=area,
                window_id=wid,
                active_rect=active_rect,
                include_cursor=False,
            )

        t_start = time.monotonic()
        deadline = t_start + (timeout_ms / 1000.0)
        stable_req_s = stable_ms / 1000.0

        prev_frame = _cap()
        settled_since = time.monotonic()
        captures = 1
        resets = 0
        last_changed_pct = 0.0
        max_changed_pct = 0.0

        while True:
            remaining = deadline - time.monotonic()
            if captures >= 2 and remaining <= 0.0:
                break
            if poll_s > 0.0 and remaining > 0.0:
                time.sleep(min(poll_s, remaining))

            cur_frame = _cap()
            captures += 1
            now = time.monotonic()
            d = self.capture.diff_frames(prev_frame, cur_frame, ignore_rects=ignore_rects)
            changed_pct = float(d.get("changed_pct", 0.0))
            last_changed_pct = changed_pct
            if changed_pct > max_changed_pct:
                max_changed_pct = changed_pct

            if changed_pct > threshold_pct:
                settled_since = now
                resets += 1
            else:
                stable_elapsed_s = now - settled_since
                if stable_elapsed_s >= stable_req_s:
                    return {
                        "stable": True,
                        "scope": scope,
                        "stable_ms": round(stable_elapsed_s * 1000.0, 1),
                        "waited_ms": round((now - t_start) * 1000.0, 1),
                        "captures": captures,
                        "resets": resets,
                        "changed_pct": round(last_changed_pct, 3),
                        "max_changed_pct": round(max_changed_pct, 3),
                        "threshold_pct": threshold_pct,
                    }

            prev_frame = cur_frame
            if time.monotonic() >= deadline:
                break

        raise TargetNotFoundError(
            f"wait_stable timed out after {timeout_ms}ms: display did not stay within "
            f"threshold_pct={threshold_pct}% for {stable_ms}ms "
            f"(scope={scope!r}, captures={captures}, resets={resets}, last_changed_pct={last_changed_pct:.2f})"
        )

    def _eval_clipboard_spec(
        self,
        spec: dict[str, Any],
        compiled_rx: re.Pattern[str] | None,
    ) -> tuple[bool, int]:
        """Evaluate clipboard text against a normalized clipboard spec without exposing content."""
        raw_clip = self.clipboard.get_text()
        clip_text = "" if raw_clip is None else str(raw_clip)
        matched = self._window_field_matches(
            clip_text,
            spec["text"],
            match_mode=spec["match"],
            case_sensitive=spec["case_sensitive"],
            compiled_rx=compiled_rx,
        )
        ok = (not matched) if spec["absent"] else matched
        return ok, len(clip_text)

    def _run_assert_clipboard(self, step: dict[str, Any]) -> dict[str, Any]:
        """Instant non-destructive clipboard content assertion (zero sleep, never leaks clipboard text)."""
        spec = normalize_assert_clipboard_spec(step)
        match_mode: str = spec["match"]
        cs: bool = spec["case_sensitive"]
        expect_absent: bool = spec["absent"]
        rx = re.compile(spec["text"], 0 if cs else re.IGNORECASE) if match_mode == "regex" else None
        ok, clip_len = self._eval_clipboard_spec(spec, rx)

        if expect_absent:
            if ok:
                return {"absent": True, "match": match_mode, "length": clip_len}
            raise AssertionError(
                f"assert_clipboard failed: clipboard (length={clip_len}) unexpectedly matched forbidden pattern "
                f"(match={match_mode!r}, case_sensitive={cs})"
            )

        if ok:
            return {"matched": True, "match": match_mode, "length": clip_len}
        raise AssertionError(
            f"assert_clipboard failed: clipboard (length={clip_len}) did not match expected pattern "
            f"(match={match_mode!r}, case_sensitive={cs})"
        )

    def _run_wait_clipboard(self, step: dict[str, Any]) -> dict[str, Any]:
        """Poll clipboard until expected text appears or clears (zero sleep when already satisfied)."""
        spec = normalize_wait_clipboard_spec(step)
        match_mode: str = spec["match"]
        cs: bool = spec["case_sensitive"]
        expect_absent: bool = spec["absent"]
        timeout_ms: int = spec["timeout_ms"]
        poll_s: float = float(spec["poll_ms"]) / 1000.0
        rx = re.compile(spec["text"], 0 if cs else re.IGNORECASE) if match_mode == "regex" else None

        t_start = time.monotonic()
        deadline = t_start + (timeout_ms / 1000.0)
        polls = 0
        last_len = 0

        while True:
            polls += 1
            ok, last_len = self._eval_clipboard_spec(spec, rx)
            waited_ms = round((time.monotonic() - t_start) * 1000.0, 1)
            if ok:
                key = "absent" if expect_absent else "matched"
                return {
                    key: True,
                    "match": match_mode,
                    "length": last_len,
                    "waited_ms": waited_ms,
                    "polls": polls,
                }

            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                break
            if poll_s > 0.0:
                time.sleep(min(poll_s, remaining))

        state_desc = "matched forbidden pattern" if expect_absent else "did not match expected pattern"
        raise TargetNotFoundError(
            f"wait_clipboard timed out after {timeout_ms}ms: clipboard (length={last_len}) "
            f"{state_desc} (match={match_mode!r}, case_sensitive={cs}, polls={polls})"
        )

    def _run_set_clipboard(self, step: dict[str, Any]) -> dict[str, Any]:
        """Set or clear the system clipboard cleanly inside a desktop_act sequence."""
        spec = normalize_set_clipboard_spec(step)
        self._cancel_clip_restore()
        self.clipboard.set_text(spec["text"])
        return {
            "action": spec["action"],
            "length": len(spec["text"]),
            "backend": getattr(self.clipboard, "backend", "clipboard"),
        }

    def _run_scroll_until(
        self,
        step: dict[str, Any],
        active_win: dict[str, Any] | None = None,
        *,
        background: bool = False,
        smooth: bool = True,
        independent_cursor: bool = True,
        _depth: int = 0,
    ) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any] | None]:
        """Repeatedly scroll until target text appears (or disappears when absent=True), optionally clicking it."""
        spec = normalize_scroll_until_spec(step)
        q: str = spec["text"]
        expect_absent: bool = spec["absent"]
        cs: bool = spec["case_sensitive"]
        match_mode: str = spec["match"]
        direction: str = spec["direction"]
        clicks: int = spec["clicks"]
        max_scrolls: int = spec["max_scrolls"]
        delay_s = max(0.0, min(2.0, float(spec["delay_ms"]) / 1000.0))
        do_click: bool = spec["click"]
        allow_ocr: bool = spec["ocr"]
        area = spec["area"]
        occ = spec["occurrence"]
        near_spec = spec["near"]
        ox: int = spec["offset_x"]
        oy: int = spec["offset_y"]
        btn: str = spec["button"]
        cnt: int = spec["count"]

        anchor_step = {
            k: v for k, v in step.items()
            if k in ("ref", "x", "y", "nx", "ny", "coord_scope")
        }
        pt = (
            self.resolve_point(anchor_step, active_win=active_win, required=False, background=background)
            if anchor_step
            else None
        )

        ffm = False if background else (bool(getattr(self, "_focus_follows_mouse", lambda: False)()) if hasattr(self, "_focus_follows_mouse") else False)
        extra_images: list[dict[str, Any]] = []
        t_start = time.monotonic()
        last_miss: dict[str, Any] | None = None
        last_gone_hit: dict[str, Any] | None = None

        for scroll_idx in range(max_scrolls + 1):
            if expect_absent:
                last_gone_hit = self._find_assert_gone_hit(
                    q,
                    active_win,
                    match_mode=match_mode,
                    case_sensitive=cs,
                    area=area,
                    allow_ocr=allow_ocr,
                    background=background,
                    occurrence=occ,
                    near=near_spec,
                )
                if last_gone_hit is None:
                    return {
                        "absent": True,
                        "text": q,
                        "match": match_mode,
                        "scrolls": scroll_idx,
                        "direction": direction,
                        "clicks_per_scroll": clicks,
                        "waited_ms": round((time.monotonic() - t_start) * 1000.0, 1),
                    }, extra_images, active_win
            else:
                hit, miss = self._find_text_match(
                    q,
                    active_win,
                    area=area,
                    allow_ocr=allow_ocr,
                    background=background,
                    case_sensitive=cs,
                    occurrence=occ,
                    near=near_spec,
                )
                if miss is not None:
                    last_miss = miss
                if hit is not None:
                    src = str(hit.get("source") or "ocr")
                    cx, cy = int(hit["center"][0]), int(hit["center"][1])
                    if background:
                        px, py = cx + ox, cy + oy
                    else:
                        px, py = self._clamp_screen(cx + ox, cy + oy)
                    match_meta = self._extract_match_meta(hit) if (occ is not None or near_spec is not None) else {}
                    out: dict[str, Any] = {
                        "found": True,
                        "text": q,
                        "pos": [px, py],
                        "source": src,
                        "scrolls": scroll_idx,
                        "direction": direction,
                        "clicks_per_scroll": clicks,
                        "clicked": False,
                        "waited_ms": round((time.monotonic() - t_start) * 1000.0, 1),
                        **match_meta,
                    }
                    if do_click:
                        if background:
                            cpos = self.background.click(px, py, button=btn, count=cnt)
                            out.update({"clicked": True, "pos": list(cpos), "button": btn, "count": cnt})
                        else:
                            click_res, c_imgs, active_win = self._exec_step(
                                "click",
                                {"op": "click", "x": px, "y": py, "button": btn, "count": cnt},
                                active_win,
                                smooth=smooth,
                                independent_cursor=independent_cursor,
                                _depth=_depth,
                            )
                            extra_images.extend(c_imgs)
                            out.update({**click_res, "clicked": True})
                    return out, extra_images, active_win

            if scroll_idx == max_scrolls:
                break

            if background:
                self.background.scroll(
                    direction=direction,
                    clicks=clicks,
                    x=pt[0] if pt else None,
                    y=pt[1] if pt else None,
                )
            else:
                saved_user_pos = None
                if pt is not None:
                    if scroll_idx == 0:
                        self._glide_ai_cursor(pt[0], pt[1], label="Scroll", smooth=smooth, move_os_cursor=False)
                    if independent_cursor and not ffm:
                        saved_user_pos = self._safe_user_cursor()
                try:
                    self.input.scroll(
                        direction=direction,
                        clicks=clicks,
                        x=pt[0] if pt else None,
                        y=pt[1] if pt else None,
                    )
                finally:
                    if saved_user_pos is not None:
                        time.sleep(0.005)
                        try:
                            self._restore_user_cursor(saved_user_pos[0], saved_user_pos[1])
                        except Exception:
                            pass
            if delay_s > 0.0:
                time.sleep(delay_s)

        if expect_absent:
            matched_txt = (last_gone_hit or {}).get("text") or q
            raise TargetNotFoundError(
                f"scroll_until timed out after {max_scrolls} scroll(s) ({direction}): "
                f"{matched_txt!r} remained present (match={match_mode!r}, case_sensitive={cs})"
            )
        detail = (
            f" ({last_miss['reason']})"
            if (last_miss and (occ is not None or near_spec is not None) and last_miss.get("reason"))
            else ""
        )
        raise TargetNotFoundError(
            f"scroll_until did not find {q!r} after {max_scrolls} scroll(s) ({direction}){detail}"
        )

    def _find_text_match(
        self,
        query: str,
        active_win: dict[str, Any] | None = None,
        *,
        area: tuple[int, int, int, int] | None = None,
        allow_ocr: bool = True,
        background: bool = False,
        case_sensitive: bool = False,
        occurrence: int | None = None,
        near: str | dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Resolve visible text with optional occurrence/near filtering, returning (hit_dict, miss_info)."""
        occ = validate_occurrence(occurrence)
        near_spec = normalize_near_spec(near)
        if occ is None and near_spec is None:
            pt = self._find_text_point(
                query,
                active_win,
                area=area,
                allow_ocr=allow_ocr,
                background=background,
                case_sensitive=case_sensitive,
            )
            if pt is None:
                return None, {"reason": f"No AX or OCR element matched text {query!r}.", "occurrence_count": 0}
            return {"text": query, "center": [pt[0], pt[1]], "source": pt[2]}, None

        last_miss: dict[str, Any] | None = None
        ax_anchors: list[dict[str, Any]] = []
        if not background:
            ref_map = getattr(self.a11y, "_ref_map", None)
            if (not ref_map) and active_win is not None and self.a11y.available:
                self._a11y_snapshot(active_win, diff=False)
            ax_cands = self._find_all_a11y_matches(query, case_sensitive=case_sensitive, area=area)
            if near_spec is not None:
                ax_anchors = self._find_all_a11y_matches(near_spec["text"], case_sensitive=case_sensitive, area=area)
            if ax_cands or ax_anchors:
                ax_hit, ax_miss = select_spatial_match(
                    ax_cands, query, occurrence=occ, near=near_spec, anchor_candidates=ax_anchors,
                )
                if ax_hit is not None:
                    ax_hit.setdefault("source", "ax")
                    return ax_hit, None
                last_miss = ax_miss

        if allow_ocr and self.ocr.available:
            try:
                if background:
                    frame = self._capture_background(area=area)
                    hit, miss = self._find_ocr_match_with_meta(
                        frame, query, case_sensitive=case_sensitive, occurrence=occ, near=near_spec,
                    )
                    if hit is not None:
                        hit["source"] = f"ocr({hit['match_type']})"
                        return hit, None
                    return None, miss or last_miss
                if self.capture.backend == "unavailable":
                    return None, last_miss
                if area is not None:
                    frame = self._capture_screen(scope="area", area=area, include_cursor=False)
                    hit, miss = self._find_ocr_match_with_meta(
                        frame, query, case_sensitive=case_sensitive, occurrence=occ, near=near_spec, fallback_anchors=ax_anchors,
                    )
                    if hit is not None:
                        hit["source"] = f"ocr({hit['match_type']})"
                        return hit, None
                    return None, miss or last_miss
                vx, vy, vw, vh = self._virtual_bounds()
                if (
                    active_win is not None
                    and int(active_win.get("w", 0)) >= 120
                    and int(active_win.get("h", 0)) >= 100
                ):
                    aw_rect = (
                        int(active_win["x"]), int(active_win["y"]),
                        int(active_win["w"]), int(active_win["h"]),
                    )
                    if aw_rect[2] < vw * 0.92 or aw_rect[3] < vh * 0.92:
                        frame = self._capture_screen(scope="area", area=aw_rect, include_cursor=False)
                        hit, miss = self._find_ocr_match_with_meta(
                            frame, query, case_sensitive=case_sensitive, occurrence=occ, near=near_spec, fallback_anchors=ax_anchors,
                        )
                        if hit is not None:
                            hit["source"] = f"ocr-win({hit['match_type']})"
                            return hit, None
                        if miss is not None:
                            last_miss = miss
                frame = self._capture_screen(scope="screen", include_cursor=False)
                hit, miss = self._find_ocr_match_with_meta(
                    frame, query, case_sensitive=case_sensitive, occurrence=occ, near=near_spec, fallback_anchors=ax_anchors,
                )
                if hit is not None:
                    hit["source"] = f"ocr({hit['match_type']})"
                    return hit, None
                if miss is not None:
                    last_miss = miss
            except ValueError:
                raise
            except Exception:
                return None, last_miss
        return None, last_miss

    def _match_a11y_text(
        self,
        query: str,
        *,
        case_sensitive: bool = False,
        area: tuple[int, int, int, int] | None = None,
    ) -> dict[str, Any] | None:
        def _in_area(el: dict[str, Any]) -> bool:
            if area is None:
                return True
            center = el.get("center")
            if not center or len(center) < 2:
                return False
            cx, cy = int(center[0]), int(center[1])
            ax, ay, aw, ah = area
            return ax <= cx < ax + aw and ay <= cy < ay + ah

        q = query.strip()
        if not q:
            return None
        if not case_sensitive:
            el = self.a11y.find_by_text(query)
            if el is not None and _in_area(el):
                return el
            return None
        ref_map = getattr(self.a11y, "_ref_map", None)
        if isinstance(ref_map, dict) and ref_map:
            sub = None
            for el in ref_map.values():
                if not isinstance(el, dict) or not _in_area(el):
                    continue
                label = str(el.get("name") or el.get("text") or "").strip()
                if not label:
                    continue
                if label == q:
                    return el
                if sub is None and q in label:
                    sub = el
            if sub is not None:
                return sub
        el = self.a11y.find_by_text(query)
        if el is not None and _in_area(el):
            label = str(el.get("name") or el.get("text") or "")
            if q in label:
                return el
        return None

    def _find_text_point(
        self,
        query: str,
        active_win: dict[str, Any] | None = None,
        *,
        area: tuple[int, int, int, int] | None = None,
        allow_ocr: bool = True,
        background: bool = False,
        case_sensitive: bool = False,
    ) -> tuple[int, int, str] | None:
        """Resolve visible text to (x, y, source) locally: AX cache -> fresh AX -> parallel local OCR."""
        if not background:
            el = self._match_a11y_text(query, case_sensitive=case_sensitive, area=area)
            if el is not None:
                cx, cy = el["center"]
                return int(cx), int(cy), "ax-cache"
            if active_win is not None and self.a11y.available:
                self._a11y_snapshot(active_win, diff=False)
                el = self._match_a11y_text(query, case_sensitive=case_sensitive, area=area)
                if el is not None:
                    cx, cy = el["center"]
                    return int(cx), int(cy), "ax"

        if allow_ocr and self.ocr.available:
            try:
                if background:
                    frame = self._capture_background(area=area)
                    hit = self._find_ocr_hit(frame, query, case_sensitive=case_sensitive)
                    if hit is not None:
                        return int(hit["center"][0]), int(hit["center"][1]), f"ocr({hit['match_type']})"
                    return None
                if self.capture.backend == "unavailable":
                    return None
                if area is not None:
                    frame = self._capture_screen(scope="area", area=area, include_cursor=False)
                    hit = self._find_ocr_hit(frame, query, case_sensitive=case_sensitive)
                    if hit is not None:
                        return int(hit["center"][0]), int(hit["center"][1]), f"ocr({hit['match_type']})"
                    return None
                # Search active window crop first (~3x faster than full screen), then fall back to full screen
                vx, vy, vw, vh = self._virtual_bounds()
                tried_full = False
                if (
                    active_win is not None
                    and int(active_win.get("w", 0)) >= 120
                    and int(active_win.get("h", 0)) >= 100
                ):
                    aw_rect = (
                        int(active_win["x"]), int(active_win["y"]),
                        int(active_win["w"]), int(active_win["h"]),
                    )
                    if aw_rect[2] < vw * 0.92 or aw_rect[3] < vh * 0.92:
                        frame = self._capture_screen(scope="area", area=aw_rect, include_cursor=False)
                        hit = self._find_ocr_hit(frame, query, case_sensitive=case_sensitive)
                        if hit is not None:
                            return int(hit["center"][0]), int(hit["center"][1]), f"ocr-win({hit['match_type']})"
                    else:
                        tried_full = False
                if not tried_full:
                    frame = self._capture_screen(scope="screen", include_cursor=False)
                    hit = self._find_ocr_hit(frame, query, case_sensitive=case_sensitive)
                    if hit is not None:
                        return int(hit["center"][0]), int(hit["center"][1]), f"ocr({hit['match_type']})"
            except Exception:
                return None
        return None

    @staticmethod
    def _steps_need_active_win(steps: list[Any]) -> bool:
        for st in steps:
            if not isinstance(st, dict):
                continue
            op = str(st.get("op") or st.get("action") or "").lower()
            if str(st.get("coord_scope") or "").lower() == "active":
                return True
            if op in ("type", "click_and_type", "wait_and_click", "wait_any", "assert_text", "assert_gone", "screenshot"):
                return True
            if op == "wait" and (st.get("text") or st.get("gone")):
                return True
            if st.get("text_target") or st.get("target") or (op != "type" and st.get("text")):
                return True
            if op == "repeat" and DesktopEngine._steps_need_active_win(st.get("steps") or []):
                return True
        return False

    def resolve_point(
        self,
        step: dict[str, Any],
        *,
        active_win: dict[str, Any] | None = None,
        prefix: str = "",
        required: bool = True,
        background: bool = False,
    ) -> tuple[int, int] | None:
        if prefix == "":
            self._last_match_meta = None
        ref_k = f"{prefix}ref"
        text_k = f"{prefix}text_target" if prefix == "" and step.get("text_target") is not None else f"{prefix}text"
        x_k, y_k = f"{prefix}x", f"{prefix}y"
        nx_k, ny_k = f"{prefix}nx", f"{prefix}ny"

        if step.get(ref_k) is not None:
            rid = _opt_int(step[ref_k], 0)
            el = self.a11y.get_ref(rid)
            if el is None:
                raise TargetNotFoundError(f"Unknown or stale ref [{rid}]. Call desktop_observe first.")
            cx, cy = el["center"]
            ox = _opt_int(step.get("offset_x"), 0) if prefix == "" else 0
            oy = _opt_int(step.get("offset_y"), 0) if prefix == "" else 0
            return (int(cx) + ox, int(cy) + oy) if background else self._clamp_screen(int(cx) + ox, int(cy) + oy)

        if step.get(x_k) is not None and step.get(y_k) is not None:
            ox = _opt_int(step.get("offset_x"), 0) if prefix == "" else 0
            oy = _opt_int(step.get("offset_y"), 0) if prefix == "" else 0
            px = int(round(_opt_float(step[x_k], 0.0))) + ox
            py = int(round(_opt_float(step[y_k], 0.0))) + oy
            return (px, py) if background else self._clamp_screen(px, py)

        if step.get(nx_k) is not None and step.get(ny_k) is not None:
            rect = self._scope_rect(_opt_str(step.get("coord_scope"), "screen"), active_win, background=background)
            ox = _opt_int(step.get("offset_x"), 0) if prefix == "" else 0
            oy = _opt_int(step.get("offset_y"), 0) if prefix == "" else 0
            px, py = normalized_to_screen(_opt_float(step[nx_k], 0.0), _opt_float(step[ny_k], 0.0), rect)
            return (px + ox, py + oy) if background else self._clamp_screen(px + ox, py + oy)

        step_area = self._parse_area(step.get("area"), required=False)
        allow_ocr = _opt_bool(step.get("ocr"), True)
        ox = _opt_int(step.get("offset_x"), 0) if prefix == "" else 0
        oy = _opt_int(step.get("offset_y"), 0) if prefix == "" else 0
        occ = validate_occurrence(step.get("occurrence")) if prefix == "" else None
        near_spec = normalize_near_spec(step.get("near")) if prefix == "" else None
        case_sensitive = _opt_bool(step.get("case_sensitive"), False) if prefix == "" else False
        step_op = str(step.get("op") or step.get("action") or "").lower()

        if step.get(text_k) and step_op not in ("type", "click_and_type"):
            q = str(step[text_k]).strip()
            if q:
                hit, miss = self._find_text_match(
                    q,
                    active_win,
                    area=step_area,
                    allow_ocr=allow_ocr,
                    background=background,
                    case_sensitive=case_sensitive,
                    occurrence=occ,
                    near=near_spec,
                )
                if hit is None:
                    if miss and (occ is not None or near_spec is not None) and miss.get("reason"):
                        raise TargetNotFoundError(miss["reason"])
                    raise TargetNotFoundError(f"No AX or OCR element matched text {q!r}. Use desktop_observe or coordinates.")
                if prefix == "" and (occ is not None or near_spec is not None):
                    self._last_match_meta = self._extract_match_meta(hit)
                px, py = int(hit["center"][0]) + ox, int(hit["center"][1]) + oy
                return (px, py) if background else self._clamp_screen(px, py)
        if prefix == "":
            raw_target = step.get("text_target") if step.get("text_target") is not None else step.get("target")
            if raw_target is not None:
                q = str(raw_target).strip()
                if q:
                    hit, miss = self._find_text_match(
                        q,
                        active_win,
                        area=step_area,
                        allow_ocr=allow_ocr,
                        background=background,
                        case_sensitive=case_sensitive,
                        occurrence=occ,
                        near=near_spec,
                    )
                    if hit is None:
                        if miss and (occ is not None or near_spec is not None) and miss.get("reason"):
                            raise TargetNotFoundError(miss["reason"])
                        raise TargetNotFoundError(f"No AX or OCR element matched text_target {q!r}.")
                    if occ is not None or near_spec is not None:
                        self._last_match_meta = self._extract_match_meta(hit)
                    px, py = int(hit["center"][0]) + ox, int(hit["center"][1]) + oy
                    return (px, py) if background else self._clamp_screen(px, py)

        if required:
            raise ValueError(f"Missing target: provide {ref_k}, {x_k}/{y_k}, {nx_k}/{ny_k}, or text")
        return None

    def _needs_ctrl_shift_v(self, active_win: dict[str, Any] | None) -> bool:
        if not active_win:
            return False
        app = (active_win.get("app") or "").lower()
        terms = _WIN_SHIFT_V_TERMINALS if self._is_windows else _LINUX_SHIFT_V_TERMINALS
        return any(tc in app for tc in terms)

    def _cancel_clip_restore(self) -> None:
        with self._clip_restore_lock:
            self._clip_restore_gen += 1
            if self._clip_restore_timer is not None:
                self._clip_restore_timer.cancel()
                self._clip_restore_timer = None
            self._clip_saved_orig = None

    def _flush_clip_restore(self) -> None:
        with self._clip_restore_lock:
            self._clip_restore_gen += 1
            timer = self._clip_restore_timer
            self._clip_restore_timer = None
            saved = self._clip_saved_orig
            self._clip_saved_orig = None
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass
        if saved is not None:
            try:
                self.clipboard.set_text(saved)
            except Exception:
                pass

    def _restore_user_cursor(self, x: int, y: int) -> None:
        if hasattr(self.input, "restore_cursor"):
            self.input.restore_cursor(x, y)
        else:
            self.input.move(x, y)

    def _type_with_atomic_paste(self, text: str, active_win: dict[str, Any] | None) -> str:
        """Paste text via clipboard while preserving and restoring prior non-empty text clipboard."""
        validate_clipboard_text(text)
        with self._clip_restore_lock:
            saved_orig = self._clip_saved_orig
        if saved_orig is not None:
            prev_clip: str | None = saved_orig
        else:
            try:
                prev_clip = self.clipboard.get_text()
            except Exception:
                prev_clip = None
            if prev_clip:
                try:
                    validate_clipboard_text(prev_clip)
                except ValueError:
                    prev_clip = None

        self.clipboard.set_text(text)
        time.sleep(0.008)
        if self._is_macos:
            paste_combo = "cmd+v"
        else:
            paste_combo = "ctrl+shift+v" if self._needs_ctrl_shift_v(active_win) else "ctrl+v"
        self.input.hotkey(paste_combo)
        if prev_clip:
            if self.clipboard.backend == "mock":
                try:
                    self.clipboard.set_text(prev_clip)
                except Exception:
                    pass
            else:
                # Non-blocking async clipboard restore saves ~110 ms per paste while preserving original user clip across chained pastes
                with self._clip_restore_lock:
                    self._clip_restore_gen += 1
                    gen = self._clip_restore_gen
                    self._clip_saved_orig = prev_clip
                    if self._clip_restore_timer is not None:
                        self._clip_restore_timer.cancel()

                    def _restore_clip(expected_gen: int = gen, saved: str = prev_clip) -> None:
                        with self._clip_restore_lock:
                            if self._clip_restore_gen != expected_gen:
                                return
                            self._clip_saved_orig = None
                            self._clip_restore_timer = None
                        try:
                            self.clipboard.set_text(saved)
                        except Exception:
                            pass

                    timer = threading.Timer(0.11, _restore_clip)
                    timer.daemon = True
                    self._clip_restore_timer = timer
                    timer.start()
        return f"paste({paste_combo})"

    def _check_user_takeover(self) -> tuple[bool, tuple[int, int] | None]:
        expected = self.input._last_pos
        if expected is None:
            return False, None
        cur = self._safe_user_cursor()
        if cur is None:
            return False, None
        if math.hypot(cur[0] - expected[0], cur[1] - expected[1]) > 180.0:
            return True, cur
        return False, cur

    def _encode_frame_block(
        self,
        frame: Frame,
        *,
        max_width: int = 1280,
        quality: int = 75,
        fmt: str = "jpeg",
        annotations: list[dict[str, Any]] | None = None,
        grid: bool = False,
        cursor: tuple[int, int] | None = None,
        background: bool = False,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        enc = self.capture.encode(
            frame,
            max_width=max_width,
            fmt=fmt,
            quality=quality,
            annotations=annotations,
            grid=grid,
            cursor=cursor,
        )
        rect = (frame.origin_x, frame.origin_y, frame.logical_width, frame.logical_height)
        if background:
            self.last_bg_image_rect = rect
        else:
            self.last_image_rect = rect
        img_block = {
            "type": "image",
            "data": enc["data_b64"],
            "mimeType": enc["mime_type"],
        }
        meta = {k: v for k, v in enc.items() if k != "data_b64"}
        return img_block, meta

    @staticmethod
    def _crop_frame_logical(frame: Frame, bbox: tuple[int, int, int, int], pad: int = 32) -> Frame:
        return crop_frame_logical(frame, bbox, pad=pad)

    def _save_quick_screenshot(
        self,
        frame: Frame,
        *,
        cursor_pos: tuple[int, int] | None,
        max_width: int = 896,
        quality: int = 62,
    ) -> tuple[str, str] | None:
        """Save a ~1 ms grid JPEG to a private temp file so icon lookups skip an extra observe='vision' turn."""
        try:
            enc = self.capture.encode(
                frame, max_width=max_width, fmt="jpeg", quality=quality, grid=True, cursor=cursor_pos,
            )
            raw = base64.b64decode(enc["data_b64"])
            uid_tag = str(os.getuid()) if hasattr(os, "getuid") else "user"
            dst = os.path.join(tempfile.gettempdir(), f"computer-use-last-{uid_tag}-{os.getpid()}.jpg")
            tmp = f"{dst}.tmp"
            flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(tmp, flags, 0o600)
            try:
                try:
                    f = os.fdopen(fd, "wb")
                except Exception:
                    os.close(fd)
                    raise
                with f:
                    f.write(raw)
                os.replace(tmp, dst)
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            self._quick_screenshot_path = dst
            self.last_image_rect = (frame.origin_x, frame.origin_y, frame.logical_width, frame.logical_height)
            vx, vy, vw, vh = self._virtual_bounds()
            is_full = (frame.origin_x == vx and frame.origin_y == vy and frame.logical_width == vw and frame.logical_height == vh)
            return dst, ("screen" if is_full else "last_image")
        except Exception:
            return None

    # -----------------------------------------------------------------------
    # Tool implementations
    # -----------------------------------------------------------------------

    def tool_status(self, args: dict[str, Any]) -> list[dict[str, Any]]:
        vx, vy, vw, vh = self._virtual_bounds()
        mac_perms: dict[str, bool] | None = None
        if self._is_windows:
            session = "windows-win32"
            desktop = "Windows"
            uinput_writable = None
            a11y_label = "uia-com"
        elif self._is_macos:
            session = "macos-aqua"
            ver = platform.mac_ver()[0]
            desktop = f"macOS {ver}".strip()
            uinput_writable = None
            a11y_label = "axuielement"
            try:
                from macos_backend import _MacFrameworks
                fw = _MacFrameworks.get()
                mac_perms = {
                    "accessibility": fw.accessibility_granted(),
                    "screen_recording": fw.screen_recording_granted(),
                }
            except Exception:
                mac_perms = None
        else:
            session = "wayland" if os.environ.get("WAYLAND_DISPLAY") else ("x11" if os.environ.get("DISPLAY") else "headless")
            desktop = os.environ.get("XDG_CURRENT_DESKTOP", "unknown")
            uinput_writable = os.access("/dev/uinput", os.W_OK)
            a11y_label = "atspi2"

        ocr_tessdata_fast = bool(getattr(self.ocr, "tessdata_fast", getattr(self.ocr, "_tessdata_fast", False)))
        info: dict[str, Any] = {
            "server": f"{SERVER_NAME} {SERVER_VERSION}",
            "platform": sys.platform,
            "session": session,
            "desktop": desktop,
            "screen": {"x": vx, "y": vy, "w": vw, "h": vh},
            "backends": {
                "capture": self.capture.backend,
                "input": self.input.backend,
                "windows": self.windows.backend,
                "clipboard": self.clipboard.backend,
                "a11y": a11y_label if self.a11y.available else "unavailable",
                "ocr": getattr(self.ocr, "backend_name", "libtesseract-parallel" if self.ocr.available else "unavailable"),
                "cursor_overlay": self.overlay.backend,
                "background": self.background.status(),
            },
            "keyboard_layout": getattr(self.input, "layout", None),
            "ocr_tessdata_fast": ocr_tessdata_fast,
            "independent_cursor": self._independent_cursor_default,
            "smooth_cursor": self._smooth_default,
            "uinput_writable": uinput_writable,
            "cached_refs": len(self.a11y._ref_map),
            "last_image_rect": list(self.last_image_rect) if self.last_image_rect else None,
            "policy": self.policy.summary(),
            "telemetry": self.get_telemetry(),
        }
        if mac_perms is not None:
            info["macos_permissions"] = mac_perms
        return [{"type": "text", "text": json.dumps(info, indent=2)}]

    def tool_background(self, args: dict[str, Any]) -> list[dict[str, Any]]:
        action = str(args.get("action") or "status").lower()
        if action == "status":
            return [{"type": "text", "text": json.dumps(self.background.status(), indent=2)}]
        if action == "stop":
            self.last_bg_image_rect = None
            return [{"type": "text", "text": json.dumps(self.background.stop(), indent=2)}]
        if self._is_windows or self._is_macos:
            launch_kw: dict[str, Any] = {"wait_app": args.get("wait_app"), "timeout_ms": _opt_int(args.get("timeout_ms"), 4000)}
            if self._is_macos:
                launch_kw["background"] = True
            if action in ("start", "attach"):
                if args.get("command"):
                    self._enforce_app_policy(
                        "desktop_background",
                        args,
                        command=args["command"],
                        wait_app=_opt_str(args.get("wait_app"), "") or None,
                        action=f"background:{action}",
                    )
                    launched = self.windows.launch(args["command"], **launch_kw)
                    win = launched.get("window")
                    if win:
                        self.last_bg_image_rect = None
                    res = self.background.attach(window_id=win["id"]) if win else {"launched": launched, **self.background.status()}
                    return [{"type": "text", "text": json.dumps(res, indent=2)}]
                self._enforce_window_target_policy(
                    "desktop_background",
                    args,
                    window_id=args.get("window_id"),
                    app=args.get("app"),
                    title=args.get("title"),
                    action=f"background:{action}",
                )
                self.last_bg_image_rect = None
                res = self.background.attach(window_id=args.get("window_id"), app=args.get("app"), title=args.get("title"))
                return [{"type": "text", "text": json.dumps(res, indent=2)}]
            if action == "launch":
                cmd = args.get("command")
                if not cmd:
                    raise ValueError("Missing 'command' for desktop_background(action='launch')")
                self._enforce_app_policy(
                    "desktop_background",
                    args,
                    command=cmd,
                    wait_app=_opt_str(args.get("wait_app"), "") or None,
                    action="background:launch",
                )
                launched = self.windows.launch(cmd, **launch_kw)
                win = launched.get("window")
                if win:
                    self.last_bg_image_rect = None
                    self.background.attach(window_id=win["id"])
                return [{"type": "text", "text": json.dumps({"launched": launched, "background": self.background.status()}, indent=2)}]
            os_name = "macOS" if self._is_macos else "Windows"
            raise ValueError(f"Unsupported {os_name} background action: {action!r}")
        else:
            if action == "attach":
                self._enforce_window_target_policy(
                    "desktop_background",
                    args,
                    window_id=args.get("window_id"),
                    app=args.get("app"),
                    title=args.get("title"),
                    action="background:attach",
                )
                self.last_bg_image_rect = None
                attach_kw: dict[str, Any] = {
                    "window_id": args.get("window_id"),
                    "app": args.get("app"),
                    "title": args.get("title"),
                }
                if args.get("width") is not None:
                    attach_kw["width"] = _opt_int(args.get("width"), 1920)
                if args.get("height") is not None:
                    attach_kw["height"] = _opt_int(args.get("height"), 1080)
                res = self.background.attach(**attach_kw)
                return [{"type": "text", "text": json.dumps(res, indent=2)}]
            if action == "start":
                if args.get("command"):
                    self._enforce_app_policy(
                        "desktop_background",
                        args,
                        command=args["command"],
                        wait_app=_opt_str(args.get("wait_app"), "") or None,
                        action="background:start",
                    )
                self.last_bg_image_rect = None
                res = self.background.start(width=_opt_int(args.get("width"), 1920), height=_opt_int(args.get("height"), 1080))
                if args.get("command"):
                    res["launched"] = self.background.launch(args["command"], wait_ms=_opt_int(args.get("wait_ms"), 500))
                return [{"type": "text", "text": json.dumps(res, indent=2)}]
            if action == "launch":
                cmd = args.get("command")
                if not cmd:
                    raise ValueError("Missing 'command' for desktop_background(action='launch')")
                self._enforce_app_policy(
                    "desktop_background",
                    args,
                    command=cmd,
                    wait_app=_opt_str(args.get("wait_app"), "") or None,
                    action="background:launch",
                )
                launch_kw_linux: dict[str, Any] = {"wait_ms": _opt_int(args.get("wait_ms"), 500)}
                if args.get("wait_app") is not None:
                    launch_kw_linux["wait_app"] = args.get("wait_app")
                if args.get("timeout_ms") is not None:
                    launch_kw_linux["timeout_ms"] = _opt_int(args.get("timeout_ms"), 5000)
                res = self.background.launch(cmd, **launch_kw_linux)
                return [{"type": "text", "text": json.dumps(res, indent=2)}]
            raise ValueError(f"Unsupported Linux background action: {action!r} (use start, attach, launch, status, stop)")

    def tool_windows(self, args: dict[str, Any]) -> list[dict[str, Any]]:
        action = str(args.get("action") or "list").lower()
        t0 = time.perf_counter()
        if action == "list":
            st = self.windows.state()
            ms = (time.perf_counter() - t0) * 1000.0
            active = st.get("active")
            active_str = f"{active['app']} ({active['title'][:72]!r})" if active else "none"
            txt = (
                f"SCREEN: {st['screen']['w']}x{st['screen']['h']} | "
                f"CURSOR: ({st['cursor']['x']},{st['cursor']['y']}) | "
                f"ACTIVE: {active_str} | {ms:.1f} ms\n"
                f"WINDOWS ({len(st['windows'])}):\n"
                f"{format_windows_compact(st['windows'])}"
            )
            return [{"type": "text", "text": txt}]
        if action == "launch":
            cmd = args.get("command")
            if not cmd:
                raise ValueError("Missing 'command' for launch")
            self._enforce_app_policy(
                "desktop_windows",
                args,
                command=cmd,
                wait_app=_opt_str(args.get("wait_app"), "") or None,
                action="launch",
            )
            if _opt_bool(args.get("background"), False) and not (self._is_windows or self._is_macos):
                return [{"type": "text", "text": json.dumps(self.background.launch(cmd, wait_ms=_opt_int(args.get("wait_ms"), 500)), indent=2)}]
            launch_kw: dict[str, Any] = {"wait_app": args.get("wait_app"), "timeout_ms": _opt_int(args.get("timeout_ms"), 4000)}
            if self._is_macos and _opt_bool(args.get("background"), False):
                launch_kw["background"] = True
            res = self.windows.launch(cmd, **launch_kw)
            if _opt_bool(args.get("background"), False) and (self._is_windows or self._is_macos) and res.get("window"):
                self.last_bg_image_rect = None
                self.background.attach(window_id=res["window"]["id"])
            return [{"type": "text", "text": json.dumps(res, indent=2)}]
        if action not in self._WINDOW_CONTROL_ACTIONS:
            raise ValueError(f"Unsupported window action: {action!r}")
        self._enforce_window_target_policy(
            "desktop_windows",
            args,
            window_id=args.get("window_id"),
            app=args.get("app"),
            title=args.get("title"),
            action=action,
        )
        res = self.windows.control(
            action,
            window_id=args.get("window_id"),
            app=args.get("app"),
            title=args.get("title"),
            x=args.get("x"), y=args.get("y"), w=args.get("w"), h=args.get("h"),
        )
        return [{"type": "text", "text": json.dumps(res, indent=2)}]

    def tool_clipboard(self, args: dict[str, Any]) -> list[dict[str, Any]]:
        action = _opt_str(args.get("action"), "get").lower() or "get"
        if action == "get":
            max_chars = _opt_int(args.get("max_chars"), DEFAULT_CLIPBOARD_GET_MAX_CHARS)
            if max_chars <= 0:
                raise ValueError(f"max_chars must be > 0, got {max_chars}")
            raw = self.clipboard.get_text()
            total_chars = len(raw)
            if total_chars > max_chars:
                meta = {
                    "truncated": True,
                    "returned_chars": max_chars,
                    "total_chars": total_chars,
                    "max_chars": max_chars,
                }
                return [
                    {"type": "text", "text": raw[:max_chars]},
                    {"type": "text", "text": json.dumps(meta, separators=(",", ":"))},
                ]
            return [{"type": "text", "text": raw}]
        if action == "set":
            val = _opt_str(args.get("text"), "")
            validate_clipboard_text(val)
            self._cancel_clip_restore()
            self.clipboard.set_text(val)
            return [{"type": "text", "text": f"Clipboard set ({len(val)} chars) via {self.clipboard.backend}"}]
        if action == "clear":
            self._cancel_clip_restore()
            self.clipboard.set_text("")
            return [{"type": "text", "text": f"Clipboard cleared via {self.clipboard.backend}"}]
        raise ValueError(f"Unsupported clipboard action: {action!r}")

    def tool_screenshot(self, args: dict[str, Any]) -> list[dict[str, Any]]:
        bg = _opt_bool(args.get("background"), False)
        scope = _opt_str(args.get("scope"), "screen").lower() or "screen"
        annotate = _opt_bool(args.get("annotate"), False)
        grid = _opt_bool(args.get("grid"), False)
        include_cursor = _opt_bool(args.get("cursor"), True)
        do_diff = _opt_bool(args.get("diff_from_last"), True)
        max_width = _opt_int(args.get("max_width"), 1280)
        quality = _opt_int(args.get("quality"), 75)
        fmt = _opt_str(args.get("format"), "jpeg").lower()
        if fmt not in ("jpeg", "png"):
            raise ValueError(f"Unsupported screenshot format: {fmt!r}")

        if bg:
            area = self._parse_area(args.get("area"), required=False)
            frame = self._capture_background(area=area)
            diff_info = self.capture.diff_from_last(frame) if do_diff else None
            img_block, meta = self._encode_frame_block(
                frame, max_width=max_width, quality=quality, fmt=fmt, grid=grid, background=True,
            )
            header = (
                f"BG_SCREENSHOT ({frame.backend}): {meta['image_w']}x{meta['image_h']} {meta['mime_type']} "
                f"({meta['bytes'] // 1024} KB) | RECT: origin=({frame.origin_x},{frame.origin_y}) size={frame.logical_width}x{frame.logical_height} | "
                f"TIMING: capture={meta['capture_ms']}ms encode={meta['encode_ms']}ms total={meta['total_ms']}ms"
            )
            if grid:
                header += " | GRID: 0..1000 (use nx/ny with background=true, coord_scope='last_image')"
            if diff_info is not None:
                reg_s = _format_diff_regions(diff_info)
                header += f" | DIFF: changed={diff_info['changed_pct']}% bbox={diff_info['changed_bbox']}"
                if reg_s:
                    header += f" regions={reg_s}"
            return [{"type": "text", "text": header}, img_block]

        if scope not in ("screen", "active", "window", "area", "ref"):
            raise ValueError(f"Unsupported screenshot scope: {scope!r}")

        st = self.windows.state()
        active = st.get("active")
        cursor_pos = (int(st["cursor"]["x"]), int(st["cursor"]["y"])) if include_cursor else None
        area = None
        active_rect = None
        wid = None

        if scope == "area":
            area = self._parse_area(args.get("area"), required=True)
        elif scope == "ref":
            rid = args.get("ref")
            if rid is None:
                raise ValueError("scope='ref' requires ref=<int>")
            el = self.a11y.get_ref(_opt_int(rid, 0))
            if el is None:
                raise ValueError(f"Unknown ref [{rid}]. Call desktop_observe first.")
            pad = _opt_int(args.get("pad"), 40)
            if pad < 0:
                raise ValueError(f"pad must be >= 0, got {pad}")
            vx, vy, vw, vh = self._virtual_bounds()
            bx, by, bw, bh = el["bbox"]
            if bw <= 0 or bh <= 0:
                raise ValueError(f"Ref [{rid}] has degenerate bbox {el['bbox']!r}")
            raw_x0, raw_y0 = bx - pad, by - pad
            raw_x1, raw_y1 = bx + bw + pad, by + bh + pad
            if raw_x1 <= vx or raw_y1 <= vy or raw_x0 >= vx + vw or raw_y0 >= vy + vh:
                raise ValueError(
                    f"Ref [{rid}] bbox {el['bbox']!r} (pad={pad}) lies outside virtual bounds {(vx, vy, vw, vh)}"
                )
            x0 = max(vx, raw_x0)
            y0 = max(vy, raw_y0)
            x1 = min(vx + vw, max(x0 + 1, raw_x1))
            y1 = min(vy + vh, max(y0 + 1, raw_y1))
            area = (x0, y0, x1 - x0, y1 - y0)
            scope = "area"
        elif scope == "active":
            if active:
                active_rect = (int(active["x"]), int(active["y"]), int(active["w"]), int(active["h"]))
        elif scope == "window":
            w = self.windows.find_window(
                window_id=args.get("window_id"),
                app=args.get("app"),
                title=args.get("title"),
            )
            if w is None:
                raise ValueError("Target window not found for scope='window'")
            wid = w["id"]
            active_rect = (int(w["x"]), int(w["y"]), int(w["w"]), int(w["h"]))

        frame = self._capture_screen(
            scope=scope, area=area, window_id=wid, active_rect=active_rect, include_cursor=include_cursor,
        )
        diff_info = self.capture.diff_from_last(frame, ignore_rects=self._overlay_ignore_rects()) if do_diff else None
        anns = list(self.a11y._ref_map.values()) if annotate else None
        img_block, meta = self._encode_frame_block(
            frame, max_width=max_width, quality=quality, fmt=fmt, annotations=anns, grid=grid, cursor=cursor_pos,
        )

        vx, vy, vw, vh = self._virtual_bounds()
        header_parts = [
            f"SCREENSHOT ({frame.backend}): {meta['image_w']}x{meta['image_h']} {meta['mime_type']} ({meta['bytes'] // 1024} KB)",
            f"RECT: origin=({frame.origin_x},{frame.origin_y}) size={frame.logical_width}x{frame.logical_height}",
            f"TIMING: capture={meta['capture_ms']}ms encode={meta['encode_ms']}ms total={meta['total_ms']}ms",
        ]
        if cursor_pos:
            header_parts.append(f"CURSOR: ({cursor_pos[0]},{cursor_pos[1]})")
        if diff_info is not None:
            reg_s = _format_diff_regions(diff_info)
            diff_part = f"DIFF: changed={diff_info['changed_pct']}% bbox={diff_info['changed_bbox']}"
            if reg_s:
                diff_part += f" regions={reg_s}"
            header_parts.append(diff_part)
        if grid:
            is_full = (frame.origin_x == vx and frame.origin_y == vy and frame.logical_width == vw and frame.logical_height == vh)
            scope_hint = "screen" if is_full else "last_image"
            header_parts.append(f"GRID: 0..1000 (use nx/ny with coord_scope={scope_hint!r})")

        return [{"type": "text", "text": " | ".join(header_parts)}, img_block]

    def tool_observe(self, args: dict[str, Any]) -> list[dict[str, Any]]:
        obs_occ = validate_occurrence(args.get("occurrence"))
        obs_near = normalize_near_spec(args.get("near"))
        if _opt_bool(args.get("background"), False):
            ss_args: dict[str, Any] = {
                "background": True,
                "grid": _opt_bool(args.get("grid"), True),
                "max_width": _opt_int(args.get("max_width"), 896),
                "quality": _opt_int(args.get("quality"), 62),
            }
            if args.get("area") is not None:
                ss_args["area"] = args.get("area")
            return self.tool_screenshot(ss_args)

        t0 = time.perf_counter()
        mode = _opt_str(args.get("mode"), "hybrid").lower() or "hybrid"
        if mode not in ("hybrid", "ax", "ocr", "vision", "windows"):
            raise ValueError(f"Unsupported observe mode: {mode!r}")
        find_q = args.get("find")
        diff_opt = args.get("diff") if args.get("diff") is not None else "auto"
        ss_opt = args.get("screenshot") if args.get("screenshot") is not None else "auto"
        scope = _opt_str(args.get("scope"), "screen").lower() or "screen"
        if scope not in ("screen", "active", "window", "area"):
            raise ValueError(f"Unsupported observe scope: {scope!r}")
        area = self._parse_area(args.get("area"), required=(scope == "area"))
        max_elements = _opt_int(args.get("max_elements"), 100)
        max_width = _opt_int(args.get("max_width"), 896)
        quality = _opt_int(args.get("quality"), 62)
        want_ocr_lines = _opt_bool(args.get("ocr_lines"), False)
        want_ocr = _opt_bool(args.get("ocr"), False) or want_ocr_lines or (mode == "ocr")

        # Window observation is read-only (consistent with desktop_windows(list) and desktop_screenshot(window)).
        target_win: dict[str, Any] | None = None
        win_rect: tuple[int, int, int, int] | None = None
        if scope == "window":
            target_win = self.windows.find_window(
                window_id=args.get("window_id"),
                app=args.get("app"),
                title=args.get("title"),
            )
            if target_win is None:
                raise ValueError("Target window not found for scope='window'")
            win_rect = (int(target_win["x"]), int(target_win["y"]), int(target_win["w"]), int(target_win["h"]))
            if win_rect[2] <= 0 or win_rect[3] <= 0:
                raise ValueError(f"Target window {target_win.get('app')!r} has degenerate bounds {win_rect!r}")

        st = self.windows.state()
        win_ms = (time.perf_counter() - t0) * 1000.0
        active = st.get("active")
        sw, sh = int(st["screen"]["w"]), int(st["screen"]["h"])
        vx, vy = int(st["screen"].get("x", 0)), int(st["screen"].get("y", 0))
        cursor_pos = (int(st["cursor"]["x"]), int(st["cursor"]["y"]))

        lines = [
            f"SCREEN: {sw}x{sh} | CURSOR: ({cursor_pos[0]},{cursor_pos[1]}) | "
            f"ACTIVE: {(active['app'] + ' ' + repr(active['title'][:60])) if active else 'none'} | "
            f"WIN_MS: {win_ms:.1f}"
        ]

        if mode == "windows":
            lines.append(f"WINDOWS ({len(st['windows'])}):")
            lines.append(format_windows_compact(st["windows"]))
            return [{"type": "text", "text": "\n".join(lines)}]

        if st["windows"]:
            summary = ", ".join(f"{w['app']}{'*' if w.get('active') else ''}" for w in st["windows"][:10])
            lines.append(f"OPEN_APPS ({len(st['windows'])}): {summary}")

        ax_res: dict[str, Any] | None = None
        a11y_target = target_win if target_win is not None else active
        if mode in ("hybrid", "ax"):
            ax_res = self._a11y_snapshot(a11y_target, find=find_q, max_elements=max_elements, diff=diff_opt)
            kind = "AX_DIFF (prior [ref] IDs still valid)" if ax_res["is_diff"] else f"AX_REFS ({len(ax_res['elements'])})"
            lines.append(f"{kind} | AX_MS: {ax_res['elapsed_ms']}")
            lines.append(ax_res["formatted"])

        n_ax = len(ax_res["elements"]) if ax_res else 0
        explicit_ss: bool | None = None
        if ss_opt is True or str(ss_opt).lower() == "true":
            explicit_ss = True
        elif ss_opt is False or str(ss_opt).lower() == "false":
            explicit_ss = False

        # In hybrid mode on sparse-AX apps (Discord, Brave, Electron, VS Code), prefer inline OCR_TEXT
        # so MCP hosts that offload images to disk don't force an extra read_file turn!
        auto_ocr = (mode == "hybrid") and (n_ax < 5) and (explicit_ss is not True) and self.ocr.available
        want_ocr = want_ocr or auto_ocr
        if explicit_ss is True:
            want_ss = True
        elif explicit_ss is False:
            want_ss = False
        else:
            want_ss = (mode == "vision") or (mode == "hybrid" and n_ax < 5 and not auto_ocr)

        has_roi = (area is not None) or (scope in ("window", "area"))
        content: list[dict[str, Any]] = []
        frame: Frame | None = None
        if want_ss or want_ocr:
            if self.capture.backend != "unavailable":
                if scope == "window":
                    assert target_win is not None and win_rect is not None
                    frame = self._capture_screen(
                        scope="window",
                        window_id=target_win["id"],
                        active_rect=win_rect,
                        include_cursor=want_ss,
                    )
                    if (frame.origin_x, frame.origin_y, frame.logical_width, frame.logical_height) != win_rect:
                        frame = crop_frame_logical(frame, win_rect, pad=0)
                    if area is not None and (frame.origin_x, frame.origin_y, frame.logical_width, frame.logical_height) != area:
                        frame = crop_frame_logical(frame, area, pad=0)
                elif area is not None:
                    frame = self._capture_screen(scope="area", area=area, include_cursor=want_ss)
                    if (frame.origin_x, frame.origin_y, frame.logical_width, frame.logical_height) != area:
                        frame = crop_frame_logical(frame, area, pad=0)
                else:
                    active_rect = (int(active["x"]), int(active["y"]), int(active["w"]), int(active["h"])) if (scope == "active" and active) else None
                    frame = self._capture_screen(scope=scope, active_rect=active_rect, include_cursor=want_ss)

        if has_roi:
            if frame is not None:
                rx, ry, rw, rh = frame.origin_x, frame.origin_y, frame.logical_width, frame.logical_height
            elif area is not None:
                rx, ry, rw, rh = area
            elif win_rect is not None:
                rx, ry, rw, rh = win_rect
            else:
                rx, ry, rw, rh = vx, vy, sw, sh
            roi_line = f"ROI: [{rx},{ry},{rw}x{rh}]"
            if target_win is not None:
                roi_line += f" | TARGET_WINDOW: {target_win['app']} {target_win['title'][:60]!r} (id={target_win['id']})"
            lines.append(roi_line)

        ocr_word_count = 0
        spatial_match_reported = False
        if want_ocr and frame is not None:
            t_ocr = time.perf_counter()
            raw_words = self.ocr.scan_frame(frame)
            words = raw_words
            if find_q and (obs_occ is not None or obs_near is not None):
                s_hit, s_miss = select_ocr_match(raw_words, str(find_q), occurrence=obs_occ, near=obs_near)
                if s_hit is not None:
                    lines.append("MATCH: " + json.dumps({"found": True, **s_hit}, separators=(",", ":")))
                else:
                    lines.append("MATCH: " + json.dumps({"found": False, **(s_miss or {})}, separators=(",", ":")))
                spatial_match_reported = True
            if find_q:
                fq = str(find_q).lower()
                words = [w for w in raw_words if fq in w["text"].lower()]
            ocr_word_count = len(words)
            ocr_ms = (time.perf_counter() - t_ocr) * 1000.0
            lines.append(f"OCR_TEXT ({ocr_word_count} words, {ocr_ms:.1f}ms):")
            lines.append(format_ocr_compact(words))
            if want_ocr_lines:
                grouped_lines = group_ocr_lines(words)
                compact_lines = [
                    {
                        "text": ln["text"],
                        "bbox": ln["bbox"],
                        "center": ln["center"],
                        "conf": ln["conf"],
                        "line_index": ln["line_index"],
                        "column": ln["column"],
                        "row_columns": ln["row_columns"],
                    }
                    for ln in grouped_lines
                ]
                lines.append(f"OCR_LINES ({len(compact_lines)}): " + json.dumps(compact_lines, separators=(",", ":")))
            if auto_ocr and explicit_ss is None:
                if ocr_word_count >= 5:
                    saved = self._save_quick_screenshot(frame, cursor_pos=cursor_pos, max_width=max_width, quality=quality)
                    if saved is not None:
                        lines.append(
                            f"SCREENSHOT_PATH: {saved[0]} (grid 0..1000, coord_scope={saved[1]!r}; "
                            f"ONLY read_file if you need a textless icon not in OCR_TEXT)"
                        )
                    else:
                        lines.append("OCR_INLINE: exact [x,y] labels above (pass mode='vision' or screenshot=true only for textless icons).")
                else:
                    # Pure icon/canvas screen (<5 OCR words): fall back to grid screenshot automatically
                    want_ss = True

        if find_q and (obs_occ is not None or obs_near is not None) and not spatial_match_reported:
            ax_cands = self._find_all_a11y_matches(str(find_q), area=area)
            ax_anchors = self._find_all_a11y_matches(obs_near["text"], area=area) if obs_near is not None else None
            s_hit, s_miss = select_spatial_match(
                ax_cands, str(find_q), occurrence=obs_occ, near=obs_near, anchor_candidates=ax_anchors,
            )
            if s_hit is not None:
                lines.append("MATCH: " + json.dumps({"found": True, **s_hit}, separators=(",", ":")))
            else:
                lines.append("MATCH: " + json.dumps({"found": False, **(s_miss or {})}, separators=(",", ":")))

        if want_ss and frame is not None:
            diff_px = self.capture.diff_from_last(frame, ignore_rects=self._overlay_ignore_rects())
            annotate = _opt_bool(args.get("annotate"), n_ax > 0)
            grid = _opt_bool(args.get("grid"), n_ax < 5)
            anns = (ax_res["elements"] if ax_res else []) if annotate else None
            img_block, meta = self._encode_frame_block(
                frame, max_width=max_width, quality=quality, annotations=anns, grid=grid, cursor=cursor_pos,
            )
            is_full = (frame.origin_x == vx and frame.origin_y == vy and frame.logical_width == sw and frame.logical_height == sh)
            scope_hint = "screen" if is_full else "last_image"
            lines.append(
                f"VISUAL: {meta['image_w']}x{meta['image_h']} ({meta['bytes'] // 1024} KB, "
                f"{meta['total_ms']}ms, annotate={annotate}, grid={grid}"
                + (f", grid_scope={scope_hint}" if grid else "")
                + (f", changed={diff_px['changed_pct']}%" if diff_px else "")
                + ")"
            )
            reg_s = _format_diff_regions(diff_px)
            if reg_s:
                lines.append(f"DIFF_REGIONS ({len(diff_px['changed_regions'])}): {reg_s}")
            content.append({"type": "text", "text": "\n".join(lines)})
            content.append(img_block)
        else:
            content.append({"type": "text", "text": "\n".join(lines)})
        return content

    def _snapshot_pre_step(self, active_win: dict[str, Any] | None) -> None:
        """Snapshot the active window (~2 ms) before a click/key so follow-up wait ops diff-crop only the new popup."""
        if self.capture.backend == "unavailable":
            self._pre_step_frame = None
            return
        try:
            if active_win and int(active_win.get("w", 0)) >= 120 and int(active_win.get("h", 0)) >= 100:
                self._pre_step_frame = self._capture_screen(
                    scope="area",
                    area=(int(active_win["x"]), int(active_win["y"]), int(active_win["w"]), int(active_win["h"])),
                    include_cursor=False,
                )
            else:
                self._pre_step_frame = self._capture_screen(scope="screen", include_cursor=False)
        except Exception:
            self._pre_step_frame = None

    def _capture_wait_frame(
        self,
        active_win: dict[str, Any] | None,
        *,
        area: tuple[int, int, int, int] | None = None,
        pre_frame: Frame | None = None,
    ) -> Frame:
        if area is not None:
            return self._capture_screen(scope="area", area=area, include_cursor=False)
        if pre_frame is not None:
            return self._capture_screen(
                scope="area",
                area=(pre_frame.origin_x, pre_frame.origin_y, pre_frame.logical_width, pre_frame.logical_height),
                include_cursor=False,
            )
        if active_win and int(active_win.get("w", 0)) >= 120 and int(active_win.get("h", 0)) >= 100:
            return self._capture_screen(
                scope="area",
                area=(int(active_win["x"]), int(active_win["y"]), int(active_win["w"]), int(active_win["h"])),
                include_cursor=False,
            )
        return self._capture_screen(scope="screen", include_cursor=False)

    def _wait_for_any_text_fast(
        self,
        queries: list[str],
        active_win: dict[str, Any] | None,
        *,
        area: tuple[int, int, int, int] | None = None,
        timeout_ms: int = 2500,
        poll_s: float = 0.020,
        allow_ocr: bool = True,
        case_sensitive: bool = False,
        occurrence: int | None = None,
        near: str | dict[str, Any] | None = None,
        retry_prev_ok: bool = False,
        independent_cursor: bool = True,
        _depth: int = 0,
    ) -> tuple[tuple[int, int, str, str, int] | None, Frame | None]:
        """Shared diff-cropped + unchanged-frame-gated multi-text waiter for wait_and_click, wait_any, assert_text, and wait(text=...).

        Returns ((x, y, source, matched_text, matched_index) | None, last_cur_frame).
        """
        occ = validate_occurrence(occurrence)
        near_spec = normalize_near_spec(near)
        use_spatial = (occ is not None) or (near_spec is not None)
        self._last_match_meta = None
        self._last_match_miss: dict[str, Any] | None = None

        t_start = time.monotonic()
        deadline = t_start + timeout_ms / 1000.0
        pre_frame = self._pre_step_frame
        last_cur_frame: Frame | None = None
        last_crop_frame: Frame | None = None
        last_full_frame: Frame | None = None
        retried_prev = False
        found: tuple[int, int, str, str, int] | None = None
        paint_wait_s = min(0.24, (timeout_ms / 1000.0) * 0.35)

        while True:
            # Fast path 1: AX cache/tree (instant on native apps)
            ax_anchors: list[dict[str, Any]] = []
            if use_spatial and near_spec is not None:
                ax_anchors = self._find_all_a11y_matches(near_spec["text"], case_sensitive=case_sensitive, area=area)
            for idx, q in enumerate(queries):
                if use_spatial:
                    ax_cands = self._find_all_a11y_matches(q, case_sensitive=case_sensitive, area=area)
                    if ax_cands or ax_anchors:
                        ax_hit, ax_miss = select_spatial_match(
                            ax_cands, q, occurrence=occ, near=near_spec, anchor_candidates=ax_anchors,
                        )
                        if ax_hit is not None:
                            self._last_match_meta = self._extract_match_meta(ax_hit)
                            found = (int(ax_hit["center"][0]), int(ax_hit["center"][1]), ax_hit.get("source", "ax-cache"), q, idx)
                            break
                        if ax_miss is not None:
                            self._last_match_miss = ax_miss
                else:
                    ax_hit_pt = self._find_text_point(
                        q, active_win, area=area, allow_ocr=False, case_sensitive=case_sensitive,
                    )
                    if ax_hit_pt is not None:
                        found = (ax_hit_pt[0], ax_hit_pt[1], ax_hit_pt[2], q, idx)
                        break
            if found is not None:
                break

            if allow_ocr and self.ocr.available and self.capture.backend != "unavailable":
                cur_frame = self._capture_wait_frame(active_win, area=area, pre_frame=pre_frame)
                last_cur_frame = cur_frame
                elapsed = time.monotonic() - t_start
                is_mock = (cur_frame.backend == "mock")
                has_pre = (
                    pre_frame is not None
                    and area is None
                    and not is_mock
                    and not use_spatial
                    and cur_frame.width == pre_frame.width
                    and cur_frame.height == pre_frame.height
                )

                used_crop = False
                waiting_for_paint = False
                if has_pre:
                    assert pre_frame is not None
                    d = self.capture.diff_frames(pre_frame, cur_frame, ignore_rects=self._overlay_ignore_rects())
                    bbox = d.get("changed_bbox")
                    if d["changed_pct"] >= 0.18 and bbox:
                        bw, bh = bbox[2], bbox[3]
                        if (bw * bh) < (cur_frame.logical_width * cur_frame.logical_height * 0.72):
                            used_crop = True
                            crop_changed = True
                            if last_crop_frame is not None and last_crop_frame.width == cur_frame.width and last_crop_frame.height == cur_frame.height:
                                dc = self.capture.diff_frames(last_crop_frame, cur_frame, ignore_rects=self._overlay_ignore_rects())
                                crop_changed = dc["changed_pct"] >= 0.08
                            if crop_changed:
                                last_crop_frame = cur_frame
                                crop = self._crop_frame_logical(cur_frame, bbox, pad=36)
                                matched, miss = self._find_any_ocr_match_with_meta(
                                    crop, queries, case_sensitive=case_sensitive, occurrence=occ, near=near_spec, fallback_anchors=ax_anchors,
                                )
                                if matched is not None:
                                    m_idx, m_q, hit = matched
                                    if use_spatial:
                                        self._last_match_meta = self._extract_match_meta(hit)
                                    found = (int(hit["center"][0]), int(hit["center"][1]), f"ocr-popup({hit['match_type']})", m_q, m_idx)
                                    break
                                if miss is not None:
                                    self._last_match_miss = miss
                    elif elapsed < paint_wait_s:
                        # Screen hasn't painted the post-click transition yet; skip OCR completely
                        waiting_for_paint = True
                    elif (
                        retry_prev_ok
                        and not retried_prev
                        and self._prev_click is not None
                        and elapsed >= 0.42
                    ):
                        # Preceding click was likely swallowed by a closing modal animation; retry it ONCE
                        rx, ry, rbtn = self._prev_click
                        retried_prev = True
                        self._exec_step(
                            "click", {"op": "click", "x": rx, "y": ry, "button": rbtn}, active_win,
                            smooth=False, independent_cursor=independent_cursor, _depth=_depth + 1,
                        )
                        waiting_for_paint = True

                # Full active-window scan only when not waiting for paint, and gated by frame-change diff
                allow_full = (not waiting_for_paint) and (not used_crop or elapsed >= paint_wait_s)
                if allow_full:
                    need_scan = True
                    if (
                        not is_mock
                        and last_full_frame is not None
                        and last_full_frame.width == cur_frame.width
                        and last_full_frame.height == cur_frame.height
                    ):
                        df = self.capture.diff_frames(last_full_frame, cur_frame, ignore_rects=self._overlay_ignore_rects())
                        need_scan = df["changed_pct"] >= 0.10
                    if need_scan:
                        last_full_frame = cur_frame
                        matched, miss = self._find_any_ocr_match_with_meta(
                            cur_frame, queries, case_sensitive=case_sensitive, occurrence=occ, near=near_spec, fallback_anchors=ax_anchors,
                        )
                        if matched is not None:
                            m_idx, m_q, hit = matched
                            if use_spatial:
                                self._last_match_meta = self._extract_match_meta(hit)
                            found = (int(hit["center"][0]), int(hit["center"][1]), f"ocr({hit['match_type']})", m_q, m_idx)
                            break
                        if miss is not None:
                            self._last_match_miss = miss

            if time.monotonic() >= deadline:
                break
            time.sleep(poll_s)

        if found is None and area is None and allow_ocr and self.ocr.available and self.capture.backend != "unavailable":
            # Final full-screen fallback in case a dialog opened outside active_win bounds
            vx, vy, vw, vh = self._virtual_bounds()
            was_smaller = last_cur_frame is None or (last_cur_frame.logical_width < vw * 0.95 or last_cur_frame.logical_height < vh * 0.95)
            if was_smaller:
                full_f = self._capture_screen(scope="screen", include_cursor=False)
                matched, miss = self._find_any_ocr_match_with_meta(
                    full_f, queries, case_sensitive=case_sensitive, occurrence=occ, near=near_spec,
                )
                if matched is not None:
                    m_idx, m_q, hit = matched
                    if use_spatial:
                        self._last_match_meta = self._extract_match_meta(hit)
                    found = (int(hit["center"][0]), int(hit["center"][1]), f"ocr-screen({hit['match_type']})", m_q, m_idx)
                    last_cur_frame = full_f
                elif miss is not None:
                    self._last_match_miss = miss

        return found, last_cur_frame

    def _wait_for_text_fast(
        self,
        query: str,
        active_win: dict[str, Any] | None,
        *,
        area: tuple[int, int, int, int] | None = None,
        timeout_ms: int = 2500,
        poll_s: float = 0.020,
        allow_ocr: bool = True,
        case_sensitive: bool = False,
        occurrence: int | None = None,
        near: str | dict[str, Any] | None = None,
        retry_prev_ok: bool = False,
        independent_cursor: bool = True,
        _depth: int = 0,
    ) -> tuple[tuple[int, int, str] | None, Frame | None]:
        """Single-query wrapper around _wait_for_any_text_fast for wait_and_click and wait(text=...)."""
        res, frame = self._wait_for_any_text_fast(
            [query],
            active_win,
            area=area,
            timeout_ms=timeout_ms,
            poll_s=poll_s,
            allow_ocr=allow_ocr,
            case_sensitive=case_sensitive,
            occurrence=occurrence,
            near=near,
            retry_prev_ok=retry_prev_ok,
            independent_cursor=independent_cursor,
            _depth=_depth,
        )
        if res is None:
            return None, frame
        return (res[0], res[1], res[2]), frame

    def _wait_until_text_gone_fast(
        self,
        query: str,
        active_win: dict[str, Any] | None,
        *,
        area: tuple[int, int, int, int] | None = None,
        timeout_ms: int = 4000,
        poll_s: float = 0.018,
        allow_ocr: bool = True,
        case_sensitive: bool = False,
        occurrence: int | None = None,
        near: str | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Bbox-locked pixel-diff waiter for wait(gone=...) and assert_text(present=False)."""
        occ = validate_occurrence(occurrence)
        near_spec = normalize_near_spec(near)
        use_spatial = (occ is not None) or (near_spec is not None)
        t_start = time.monotonic()
        deadline = t_start + timeout_ms / 1000.0
        step_sleep = max(0.005, min(0.5, float(poll_s)))

        if use_spatial:
            while True:
                hit, _ = self._find_text_match(
                    query,
                    active_win,
                    area=area,
                    allow_ocr=allow_ocr,
                    background=False,
                    case_sensitive=case_sensitive,
                    occurrence=occ,
                    near=near_spec,
                )
                if hit is None:
                    self._pre_step_frame = None
                    return {"gone": True, "text": query, "waited_ms": round((time.monotonic() - t_start) * 1000.0, 1)}
                if time.monotonic() >= deadline:
                    return {
                        "gone": False,
                        "text": query,
                        "pos": [int(hit["center"][0]), int(hit["center"][1])],
                        "source": str(hit.get("source", "ocr")),
                        **self._extract_match_meta(hit),
                    }
                time.sleep(step_sleep)

        # Native AX fast path: if AX currently sees it, wait until AX no longer sees it
        ax_pt = self._find_text_point(query, active_win, area=area, allow_ocr=False, case_sensitive=case_sensitive)
        if ax_pt is not None:
            while time.monotonic() < deadline:
                if self._find_text_point(query, active_win, area=area, allow_ocr=False, case_sensitive=case_sensitive) is None:
                    self._pre_step_frame = None
                    return {"gone": True, "text": query, "waited_ms": round((time.monotonic() - t_start) * 1000.0, 1)}
                time.sleep(step_sleep)
            return {"gone": False, "text": query, "pos": [ax_pt[0], ax_pt[1]], "source": ax_pt[2]}

        if not (allow_ocr and self.ocr.available and self.capture.backend != "unavailable"):
            self._pre_step_frame = None
            return {"gone": True, "text": query, "waited_ms": round((time.monotonic() - t_start) * 1000.0, 1)}

        # Locate query ONCE in area or active_win (never fall back to full screen behind active_win!)
        scan_frame = self._capture_wait_frame(active_win, area=area, pre_frame=None)
        hit = self._find_ocr_hit(scan_frame, query, case_sensitive=case_sensitive)
        if hit is None:
            self._pre_step_frame = None
            return {"gone": True, "text": query, "waited_ms": round((time.monotonic() - t_start) * 1000.0, 1)}

        if timeout_ms <= 0:
            return {
                "gone": False,
                "text": query,
                "pos": [int(hit["center"][0]), int(hit["center"][1])],
                "source": f"ocr({hit['match_type']})",
            }

        # Lock onto the text's tight padded bounding box (~220x60 px -> 0.2 ms capture + 4.5 ms OCR!)
        # Crop base_crop directly from scan_frame (t=0) so if the dialog already closed during the
        # initial OCR scan, the very first diff detects the closure immediately instead of missing it!
        bx, by, bw, bh = hit["bbox"]
        base_crop = self._crop_frame_logical(scan_frame, (bx, by, bw, bh), pad=24)
        watch_area = (base_crop.origin_x, base_crop.origin_y, base_crop.logical_width, base_crop.logical_height)
        is_mock = (scan_frame.backend == "mock")
        first_poll = True

        while time.monotonic() < deadline:
            if not first_poll:
                time.sleep(step_sleep)
            first_poll = False
            cur_crop = self._capture_screen(scope="area", area=watch_area, include_cursor=False)
            if not is_mock and cur_crop.width == base_crop.width and cur_crop.height == base_crop.height:
                d = self.capture.diff_frames(base_crop, cur_crop, ignore_rects=self._overlay_ignore_rects())
                if d["changed_pct"] < 0.8:
                    continue
            still = self._find_ocr_hit(cur_crop, query, case_sensitive=case_sensitive)
            if still is None:
                self._pre_step_frame = None
                return {"gone": True, "text": query, "waited_ms": round((time.monotonic() - t_start) * 1000.0, 1)}
            base_crop = cur_crop

        return {"gone": False, "text": query}

    def tool_act(self, args: dict[str, Any]) -> list[dict[str, Any]]:
        t0 = time.perf_counter()
        raw_steps = args.get("steps")
        if raw_steps is None:
            if args.get("op") is not None or args.get("action") is not None:
                raw_steps = [args]
            else:
                raise ValueError("Provide 'steps': [{op, ...}, ...] or single-step shorthand {op: ...}")
        if not isinstance(raw_steps, list) or not raw_steps:
            raise ValueError("'steps' must be a non-empty list")

        bg = _opt_bool(args.get("background"), False)
        fast = _opt_bool(args.get("fast"), False)
        observe_opt = _opt_str(args.get("observe"), "auto").lower() or "auto"
        if observe_opt not in ("auto", "ax", "ocr", "vision", "crop_changed", "none"):
            raise ValueError(f"Unsupported observe mode: {observe_opt!r}")
        verify_change = _opt_bool(args.get("verify_change"), observe_opt == "crop_changed")
        detect_takeover = _opt_bool(args.get("detect_takeover"), False)
        # If caller explicitly opted into detect_takeover=True without setting independent_cursor, honor takeover mode
        default_ind = False if detect_takeover else self._independent_cursor_default
        independent_cursor = _opt_bool(args.get("independent_cursor"), default_ind)
        smooth = False if fast else _opt_bool(args.get("smooth"), self._smooth_default)
        if args.get("settle") is not None:
            settle_opt: Any = args["settle"]
        elif fast or (observe_opt == "none" and not verify_change):
            settle_opt = "none"
        else:
            settle_opt = "fast_flip"
        max_width = _opt_int(args.get("max_width"), 896)
        quality = _opt_int(args.get("quality"), 62)
        dry_run = _opt_bool(args.get("dry_run"), False)
        explicit_trace = args.get("trace") is not None and _opt_bool(args.get("trace"), False)
        want_trace = bool(self._trace_path) if args.get("trace") is None else _opt_bool(args.get("trace"), False)
        trace_target_path = self._trace_path or (self._default_trace_path() if want_trace else None)

        if dry_run:
            try:
                plan = validate_act_steps(raw_steps, background=bg, policy=self.policy)
            except StepValidationError as exc:
                if exc.policy_violation is not None:
                    self._audit_policy_denial(
                        "desktop_act",
                        args,
                        exc.policy_violation,
                        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                    )
                    exc._audited = True  # type: ignore[attr-defined]
                raise
            return [{"type": "text", "text": json.dumps({"dry_run": True, **plan}, indent=2)}]

        try:
            validate_act_steps(raw_steps, background=bg, skip_continue_on_error=True, policy=self.policy)
        except StepValidationError as exc:
            total_ms = (time.perf_counter() - t0) * 1000.0
            with self._telemetry_lock:
                self._total_act_calls += 1
            err_rec: dict[str, Any] = {
                "step": exc.step_index,
                "op": exc.op,
                "ok": False,
                "validation_error": True,
                "error": str(exc),
            }
            if exc.policy_violation is not None:
                self._audit_policy_denial("desktop_act", args, exc.policy_violation, elapsed_ms=total_ms)
                err_rec["policy_denied"] = True
                err_rec["policy_mode"] = exc.policy_violation.mode
                err_rec["policy_rule"] = exc.policy_violation.rule
            if want_trace and trace_target_path:
                val_trace_steps = [
                    {
                        "step": exc.step_index,
                        "op": exc.op or "invalid",
                        "ok": False,
                        "elapsed_ms": round(total_ms, 2),
                        "args": _sanitize_trace_step(raw_steps[exc.step_index]) if 0 <= exc.step_index < len(raw_steps) else {},
                        "error": str(exc),
                    }
                ]
                self._write_trace_record(
                    trace_target_path,
                    {
                        "schema_version": _TRACE_SCHEMA_VERSION,
                        "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
                        "mode": "background" if bg else "foreground",
                        "step_count": len(raw_steps),
                        "ok": False,
                        "elapsed_ms": round(total_ms, 2),
                        "steps": val_trace_steps,
                    },
                )
            prefix = "BG_ACT" if bg else "ACT"
            tag = "VALIDATION_FAILED | POLICY_DENIED" if exc.policy_violation is not None else "VALIDATION_FAILED"
            lines = [
                f"{prefix}: 0/{len(raw_steps)} ok | {total_ms:.1f} ms | {tag}",
                "STEPS: " + json.dumps([err_rec], separators=(",", ":")),
            ]
            return [{"type": "text", "text": "\n".join(lines)}]

        need_pre_state = (not bg) and self._steps_need_active_win(raw_steps)
        st_before = self.windows.state() if need_pre_state else {"active": None, "cursor": {"x": 0, "y": 0}}
        active_win = st_before.get("active")
        before_frame: Frame | None = None
        before_ig: list[tuple[int, int, int, int]] = []
        if verify_change:
            try:
                if bg:
                    before_frame = self._capture_background()
                elif self.capture.backend != "unavailable":
                    before_ig = self._overlay_ignore_rects()
                    before_frame = self._capture_screen(scope="screen", include_cursor=False)
            except Exception:
                before_frame = None

        step_results: list[dict[str, Any]] = []
        trace_steps: list[dict[str, Any]] = []
        executed_steps = 0
        extra_images: list[dict[str, Any]] = []
        aborted_takeover = False
        had_mutation = False
        self._pre_step_frame = None
        self._last_wait_frame = None
        self._prev_click = None
        last_ok_op = ""
        last_ok_submitted = False

        for idx, raw_step in enumerate(raw_steps):
            if not isinstance(raw_step, dict):
                step_results.append({"step": idx, "ok": False, "error": "Step must be an object"})
                trace_steps.append({
                    "step": idx, "op": "invalid", "ok": False, "elapsed_ms": 0.0,
                    "args": {}, "error": "Step must be an object",
                })
                break
            if idx > 0 and detect_takeover and not bg and not independent_cursor:
                taken, cur_p = self._check_user_takeover()
                if taken:
                    aborted_takeover = True
                    t_err = "User moved the mouse >180px (detect_takeover=true); aborting remaining steps."
                    step_results.append({
                        "step": idx,
                        "ok": False,
                        "takeover_detected": True,
                        "cursor": list(cur_p) if cur_p else None,
                        "error": t_err,
                    })
                    trace_steps.append({
                        "step": idx,
                        "op": str(raw_step.get("op") or raw_step.get("action") or "unknown").lower(),
                        "ok": False,
                        "elapsed_ms": 0.0,
                        "args": _sanitize_trace_step(raw_step),
                        "error": t_err,
                    })
                    break

            op = str(raw_step.get("op") or raw_step.get("action") or "").lower()
            if op not in ("wait", "wait_window", "wait_stable", "wait_clipboard", "assert_text", "assert_gone", "assert_window", "assert_clipboard", "screenshot") and not (
                op == "wait_any" and not _opt_bool(raw_step.get("click"), False)
            ):
                had_mutation = True
            # If next step is wait_and_click / wait_any / assert_text / wait(text=...), snapshot baseline before this click/key (~2 ms)
            # so follow-up waits diff-crop ONLY the newly opened popup/pane (~15-45 ms) and never match stale text!
            if (
                not bg
                and op in ("click", "key", "hotkey", "press", "keys", "type", "click_and_type", "ax_action")
            ):
                if idx + 1 < len(raw_steps) and isinstance(raw_steps[idx + 1], dict):
                    nxt_op = str(raw_steps[idx + 1].get("op") or raw_steps[idx + 1].get("action") or "").lower()
                    if nxt_op in ("wait_and_click", "wait_any", "assert_text") or (
                        nxt_op == "wait" and raw_steps[idx + 1].get("text")
                    ):
                        self._snapshot_pre_step(active_win)
                elif idx == len(raw_steps) - 1 and raw_step.get("submit") and observe_opt != "none":
                    self._snapshot_pre_step(active_win)
            t_step = time.perf_counter()
            executed_steps += 1
            step_ok, res_or_err, imgs, active_win, step_exc, res_meta = self._exec_step_resilient(
                op,
                raw_step,
                active_win,
                bg=bg,
                smooth=smooth,
                independent_cursor=independent_cursor,
            )
            step_ms = round((time.perf_counter() - t_step) * 1000.0, 2)
            if step_ok:
                step_results.append({"step": idx, "op": op, "ok": True, **res_or_err})
                t_entry: dict[str, Any] = {
                    "step": idx,
                    "op": op,
                    "ok": True,
                    "elapsed_ms": step_ms,
                    "args": _sanitize_trace_step(raw_step),
                }
                if res_meta.get("skipped_optional"):
                    t_entry["skipped_optional"] = True
                    t_entry["skipped_error"] = res_meta.get("skipped_error", "")
                if res_meta.get("retry_configured"):
                    t_entry["attempts_used"] = res_meta["attempts_used"]
                    if res_meta.get("retried"):
                        t_entry["retried"] = True
                trace_steps.append(t_entry)
                extra_images.extend(imgs)
                if not res_meta.get("skipped_optional"):
                    last_ok_op = op
                    last_ok_submitted = bool(raw_step.get("submit"))
                    if op == "click" and isinstance(res_or_err.get("pos"), list) and len(res_or_err["pos"]) == 2:
                        self._prev_click = (int(res_or_err["pos"][0]), int(res_or_err["pos"][1]), str(res_or_err.get("button", "left")))
                    elif op != "wait_and_click":
                        self._prev_click = None
            else:
                step_results.append({"step": idx, "op": op, "ok": False, **res_or_err})
                t_err_entry: dict[str, Any] = {
                    "step": idx,
                    "op": op,
                    "ok": False,
                    "elapsed_ms": step_ms,
                    "args": _sanitize_trace_step(raw_step),
                    "error": res_or_err.get("error", ""),
                }
                if res_meta.get("retry_configured"):
                    t_err_entry["attempts_used"] = res_meta["attempts_used"]
                    if res_meta.get("retried"):
                        t_err_entry["retried"] = True
                trace_steps.append(t_err_entry)
                if isinstance(step_exc, PolicyViolationError) or not raw_step.get("continue_on_error"):
                    break

        with self._telemetry_lock:
            self._total_act_calls += 1
            self._total_steps_executed += executed_steps

        after_frame: Frame | None = None
        if not aborted_takeover:
            if bg:
                if isinstance(settle_opt, (int, float)) and settle_opt > 0:
                    time.sleep(min(5.0, float(settle_opt) / 1000.0))
                elif settle_opt == "smart":
                    time.sleep(0.030)
                elif settle_opt == "fast_flip" and had_mutation:
                    time.sleep(0.020)
                if observe_opt != "none" or before_frame is not None:
                    try:
                        after_frame = self._capture_background()
                    except Exception:
                        after_frame = None
            else:
                if settle_opt == "smart" and self.capture.backend != "unavailable":
                    try:
                        t_settle = time.perf_counter()
                        after_frame = self.capture.wait_until_settled(
                            scope="screen", max_wait_ms=55, poll_ms=16,
                            include_cursor=False, ignore_rects_fn=self._overlay_ignore_rects,
                        )
                        self._record_capture_telemetry(after_frame, fallback_ms=(time.perf_counter() - t_settle) * 1000.0)
                    except Exception:
                        after_frame = None
                elif settle_opt == "fast_flip" and had_mutation and self.capture.backend != "unavailable":
                    if last_ok_op == "wait":
                        # Batch ended with an explicit wait(text/gone/change); transition is already complete
                        if self._last_wait_frame is not None:
                            after_frame = self._last_wait_frame
                    elif (last_ok_op == "wait_and_click" or last_ok_submitted) and self._pre_step_frame is not None:
                        # After wait_and_click or submit=True at end of batch, briefly wait (<=280 ms) for dialog/view swap
                        # so post-action OCR sees the NEW screen instead of the closing modal!
                        base_f = self._pre_step_frame
                        t_end = time.monotonic() + 0.28
                        while time.monotonic() < t_end:
                            time.sleep(0.022)
                            try:
                                cur_f = self._capture_screen(
                                    scope="area",
                                    area=(base_f.origin_x, base_f.origin_y, base_f.logical_width, base_f.logical_height),
                                    include_cursor=False,
                                )
                                if cur_f.width == base_f.width and cur_f.height == base_f.height:
                                    d = self.capture.diff_frames(base_f, cur_f, ignore_rects=self._overlay_ignore_rects())
                                    if d["changed_pct"] >= 1.2:
                                        after_frame = cur_f
                                        break
                            except Exception:
                                break
                    else:
                        # Single 60Hz compositor frame beat (~14 ms) instead of multi-frame settle polling
                        time.sleep(0.014)
                elif isinstance(settle_opt, (int, float)) and settle_opt > 0:
                    time.sleep(min(5.0, float(settle_opt) / 1000.0))

        diff_info: dict[str, Any] | None = None
        if before_frame is not None:
            if after_frame is None and not bg and self.capture.backend != "unavailable":
                try:
                    after_frame = self._capture_screen(scope="screen", include_cursor=False)
                except Exception:
                    after_frame = None
            if after_frame is not None:
                ig = [] if bg else (before_ig + self._overlay_ignore_rects())
                diff_info = self.capture.diff_frames(before_frame, after_frame, ignore_rects=ig)

        total_ms = (time.perf_counter() - t0) * 1000.0
        trace_written_path: str | None = None
        if want_trace and trace_target_path:
            all_ok = (len(step_results) == len(raw_steps)) and all(bool(r.get("ok")) for r in step_results)
            trace_rec: dict[str, Any] = {
                "schema_version": _TRACE_SCHEMA_VERSION,
                "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
                "mode": "background" if bg else "foreground",
                "step_count": len(raw_steps),
                "ok": all_ok,
                "elapsed_ms": round(total_ms, 2),
                "steps": trace_steps,
            }
            if diff_info is not None:
                trace_rec["changed_pct"] = diff_info["changed_pct"]
            if self._write_trace_record(trace_target_path, trace_rec):
                trace_written_path = trace_target_path

        if bg:
            lines = [f"BG_ACT: {sum(1 for r in step_results if r.get('ok'))}/{len(raw_steps)} ok | {total_ms:.1f} ms"]
            if diff_info is not None:
                reg_s = _format_diff_regions(diff_info)
                pdiff = f"PIXEL_DIFF: changed={diff_info['changed_pct']}% bbox={diff_info['changed_bbox']}"
                if reg_s:
                    pdiff += f" regions={reg_s}"
                lines.append(pdiff)
            if explicit_trace and trace_written_path:
                lines.append(f"TRACE: {trace_written_path}")
            lines.append("STEPS: " + json.dumps(step_results, separators=(",", ":")))
            out_blocks: list[dict[str, Any]] = []
            if observe_opt != "none" and after_frame is not None:
                img_block, meta = self._encode_frame_block(
                    after_frame, max_width=max_width, quality=quality, grid=_opt_bool(args.get("grid"), True), background=True,
                )
                lines.append(f"VISUAL: {meta['image_w']}x{meta['image_h']} ({meta['bytes'] // 1024} KB, {meta['total_ms']}ms)")
                out_blocks.append({"type": "text", "text": "\n".join(lines)})
                out_blocks.extend(extra_images)
                out_blocks.append(img_block)
            else:
                out_blocks.append({"type": "text", "text": "\n".join(lines)})
                out_blocks.extend(extra_images)
            return out_blocks

        # Skip extra windows.state() roundtrip when observe="none" and no screenshot is requested
        need_post_state = (observe_opt != "none") or (args.get("screenshot") is True)
        st_after = self.windows.state() if need_post_state else st_before
        active_after = st_after.get("active")
        lines = [
            f"ACT: {sum(1 for r in step_results if r.get('ok'))}/{len(raw_steps)} ok | {total_ms:.1f} ms | "
            f"ACTIVE: {(active_after['app'] + ' ' + repr(active_after['title'][:55])) if active_after else 'none'}"
        ]
        if diff_info is not None:
            reg_s = _format_diff_regions(diff_info)
            pdiff = f"PIXEL_DIFF: changed={diff_info['changed_pct']}% bbox={diff_info['changed_bbox']}"
            if reg_s:
                pdiff += f" regions={reg_s}"
            lines.append(pdiff)
        if explicit_trace and trace_written_path:
            lines.append(f"TRACE: {trace_written_path}")
        lines.append("STEPS: " + json.dumps(step_results, separators=(",", ":")))

        out_blocks = []
        ax_res: dict[str, Any] | None = None
        if observe_opt in ("auto", "ax") and not aborted_takeover:
            ax_res = self._a11y_snapshot(active_after, diff="auto")
            hdr = "AX_DIFF" if ax_res["is_diff"] else f"AX_REFS ({len(ax_res['elements'])})"
            lines.append(f"{hdr} ({ax_res['elapsed_ms']}ms):\n{ax_res['formatted']}")

        want_img = False
        want_inline_ocr = False
        crop_to_diff = False
        if observe_opt == "vision" or args.get("screenshot") is True:
            want_img = True
        elif observe_opt == "crop_changed":
            want_img = True
            crop_to_diff = True
        elif observe_opt == "ocr" and not aborted_takeover:
            want_inline_ocr = True
        elif observe_opt == "auto" and not aborted_takeover:
            n_ax = len(ax_res["elements"]) if ax_res else 0
            if n_ax < 5:
                if self.ocr.available:
                    want_inline_ocr = True
                else:
                    want_img = True

        obs_frame: Frame | None = after_frame
        if want_inline_ocr and self.capture.backend != "unavailable":
            aw_valid = bool(active_after and int(active_after.get("w", 0)) >= 120 and int(active_after.get("h", 0)) >= 100)
            if obs_frame is None:
                if aw_valid:
                    assert active_after is not None
                    aw_r = (
                        int(active_after["x"]), int(active_after["y"]),
                        int(active_after["w"]), int(active_after["h"]),
                    )
                    obs_frame = self._capture_screen(scope="area", area=aw_r, include_cursor=False)
                else:
                    obs_frame = self._capture_screen(scope="screen", include_cursor=False)
            elif aw_valid and obs_frame.backend != "mock":
                assert active_after is not None
                aw_x, aw_y = int(active_after["x"]), int(active_after["y"])
                aw_w, aw_h = int(active_after["w"]), int(active_after["h"])
                fx0, fy0 = obs_frame.origin_x, obs_frame.origin_y
                fx1, fy1 = fx0 + obs_frame.logical_width, fy0 + obs_frame.logical_height
                aw_contained = (
                    aw_x >= fx0 - 4
                    and aw_y >= fy0 - 4
                    and (aw_x + aw_w) <= fx1 + 4
                    and (aw_y + aw_h) <= fy1 + 4
                )
                if not aw_contained:
                    obs_frame = self._capture_screen(
                        scope="area", area=(aw_x, aw_y, aw_w, aw_h), include_cursor=False,
                    )
                elif obs_frame.logical_width > aw_w + 40 or obs_frame.logical_height > aw_h + 40:
                    obs_frame = self._crop_frame_logical(
                        obs_frame,
                        (aw_x, aw_y, aw_w, aw_h),
                        pad=0,
                    )
            t_ocr = time.perf_counter()
            words = self.ocr.scan_frame(obs_frame)
            ocr_ms = (time.perf_counter() - t_ocr) * 1000.0
            lines.append(f"OCR_TEXT ({len(words)} words, {ocr_ms:.1f}ms):")
            lines.append(format_ocr_compact(words))
            if observe_opt == "auto":
                if len(words) >= 5:
                    cursor_pos = (int(st_after["cursor"]["x"]), int(st_after["cursor"]["y"]))
                    saved = self._save_quick_screenshot(obs_frame, cursor_pos=cursor_pos, max_width=max_width, quality=quality)
                    if saved is not None:
                        lines.append(
                            f"SCREENSHOT_PATH: {saved[0]} (grid 0..1000, coord_scope={saved[1]!r}; "
                            f"ONLY read_file if you need a textless icon not in OCR_TEXT)"
                        )
                    else:
                        lines.append("OCR_INLINE: exact [x,y] labels above (pass observe='vision' or screenshot=true only for textless icons).")
                else:
                    want_img = True

        if want_img and self.capture.backend != "unavailable":
            frame = obs_frame or self._capture_screen(scope="screen", include_cursor=False)
            if crop_to_diff and diff_info and diff_info.get("changed_bbox"):
                bx, by, bw, bh = diff_info["changed_bbox"]
                frame = self._crop_frame_logical(frame, (int(bx), int(by), int(bw), int(bh)), pad=64)
            cursor_pos = (int(st_after["cursor"]["x"]), int(st_after["cursor"]["y"]))
            n_ax = len(ax_res["elements"]) if ax_res else 0
            anns = (ax_res["elements"] if ax_res else []) if _opt_bool(args.get("annotate"), n_ax > 0) else None
            grid = _opt_bool(args.get("grid"), n_ax < 5)
            img_block, meta = self._encode_frame_block(
                frame, max_width=max_width, quality=quality, annotations=anns, grid=grid, cursor=cursor_pos
            )
            lines.append(f"VISUAL: {meta['image_w']}x{meta['image_h']} ({meta['bytes'] // 1024} KB, {meta['total_ms']}ms)")
            out_blocks.append({"type": "text", "text": "\n".join(lines)})
            out_blocks.extend(extra_images)
            out_blocks.append(img_block)
        else:
            out_blocks.append({"type": "text", "text": "\n".join(lines)})
            out_blocks.extend(extra_images)
        return out_blocks

    def _exec_step_resilient(
        self,
        op: str,
        step: dict[str, Any],
        active_win: dict[str, Any] | None,
        *,
        bg: bool,
        smooth: bool,
        independent_cursor: bool,
        _depth: int = 0,
    ) -> tuple[bool, dict[str, Any], list[dict[str, Any]], dict[str, Any] | None, BaseException | None, dict[str, Any]]:
        """Execute one step with bounded retry and optional skip semantics (never bypassing policy/validation)."""
        is_optional = validate_optional_flag(step.get("optional"))
        retry_spec = normalize_retry_spec(step.get("retry"))
        max_attempts = retry_spec["attempts"] if retry_spec is not None else 1
        delay_s = (float(retry_spec["delay_ms"]) / 1000.0) if retry_spec is not None else 0.0

        attempts_used = 0
        last_exc: BaseException | None = None
        while attempts_used < max_attempts:
            attempts_used += 1
            try:
                if bg:
                    res, imgs = self._exec_bg_step(op, step, _depth=_depth)
                    out_aw = active_win
                else:
                    res, imgs, out_aw = self._exec_step(
                        op,
                        step,
                        active_win,
                        smooth=_opt_bool(step.get("smooth"), smooth),
                        independent_cursor=_opt_bool(step.get("independent_cursor"), independent_cursor),
                        _depth=_depth,
                    )
                res_out = dict(res)
                if retry_spec is not None:
                    res_out["attempts_used"] = attempts_used
                meta = {
                    "attempts_used": attempts_used,
                    "retry_configured": retry_spec is not None,
                    "retried": attempts_used > 1,
                    "skipped_optional": False,
                }
                return True, res_out, imgs, out_aw, None, meta
            except Exception as exc:
                last_exc = exc
                # Policy blocks and validation errors NEVER retry and NEVER get swallowed by optional: true.
                if isinstance(exc, (PolicyViolationError, StepValidationError)):
                    break
                if attempts_used < max_attempts and _is_retryable_step_error(exc):
                    if delay_s > 0.0:
                        time.sleep(delay_s)
                    continue
                break

        assert last_exc is not None
        meta = {
            "attempts_used": attempts_used,
            "retry_configured": retry_spec is not None,
            "retried": attempts_used > 1,
            "skipped_optional": False,
        }
        if is_optional and _is_optional_skippable_error(last_exc):
            skip_res: dict[str, Any] = {
                "skipped_optional": True,
                "skipped_error": str(last_exc),
            }
            if retry_spec is not None:
                skip_res["attempts_used"] = attempts_used
            meta["skipped_optional"] = True
            meta["skipped_error"] = str(last_exc)
            return True, skip_res, [], active_win, None, meta

        err_res: dict[str, Any] = {"error": str(last_exc)}
        if retry_spec is not None:
            err_res["attempts_used"] = attempts_used
        if isinstance(last_exc, PolicyViolationError):
            err_res["policy_denied"] = True
            err_res["policy_mode"] = last_exc.mode
            err_res["policy_rule"] = last_exc.rule
        elif isinstance(last_exc, AssertionError):
            err_res["assertion_failed"] = True
        return False, err_res, [], active_win, last_exc, meta

    def _exec_bg_step(self, op: str, step: dict[str, Any], *, _depth: int = 0) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        extra_images: list[dict[str, Any]] = []
        if op == "click":
            pt = self.resolve_point(step, required=True, background=True)
            match_meta = dict(self._last_match_meta or {})
            assert pt is not None
            button = _opt_str(step.get("button"), "left")
            count = 2 if _opt_bool(step.get("double"), False) else _opt_int(step.get("count"), 1)
            pos = self.background.click(pt[0], pt[1], button=button, count=count)
            return {"pos": list(pos), "button": button, "count": count, **match_meta}, extra_images
        if op == "click_and_type":
            t_step = dict(step)
            t_step["op"] = "type"
            if t_step.get("target") is not None and t_step.get("text_target") is None:
                t_step["text_target"] = t_step.pop("target")
            if t_step.get("value") is not None and t_step.get("text") is None:
                t_step["text"] = t_step.pop("value")
            return self._exec_bg_step("type", t_step, _depth=_depth)
        if op == "wait_and_click":
            q = str(step.get("text") or step.get("target") or "").strip()
            if not q:
                raise ValueError("wait_and_click requires 'text'")
            timeout_ms = max(50, min(15000, _opt_int(step.get("timeout_ms"), 2500)))
            poll_s = max(0.02, min(0.5, _opt_float(step.get("poll_ms"), 50.0) / 1000.0))
            area = self._parse_area(step.get("area"), required=False)
            case_sensitive = _opt_bool(step.get("case_sensitive"), False)
            occ = validate_occurrence(step.get("occurrence"))
            near_spec = normalize_near_spec(step.get("near"))
            ox = _opt_int(step.get("offset_x"), 0)
            oy = _opt_int(step.get("offset_y"), 0)
            t_start = time.monotonic()
            deadline = t_start + timeout_ms / 1000.0
            hit: dict[str, Any] | None = None
            last_miss: dict[str, Any] | None = None
            while True:
                hit, miss = self._find_text_match(
                    q, area=area, allow_ocr=True, background=True,
                    case_sensitive=case_sensitive, occurrence=occ, near=near_spec,
                )
                if miss is not None:
                    last_miss = miss
                if hit is not None or time.monotonic() >= deadline:
                    break
                time.sleep(poll_s)
            if hit is None:
                detail = f" ({last_miss['reason']})" if (last_miss and (occ is not None or near_spec is not None) and last_miss.get("reason")) else ""
                raise TimeoutError(f"wait_and_click timed out after {timeout_ms}ms waiting for {q!r}{detail}")
            px, py = int(hit["center"][0]) + ox, int(hit["center"][1]) + oy
            src = str(hit.get("source", "ocr"))
            match_meta = self._extract_match_meta(hit) if (occ is not None or near_spec is not None) else {}
            button = _opt_str(step.get("button"), "left")
            count = 2 if _opt_bool(step.get("double"), False) else _opt_int(step.get("count"), 1)
            self.background.click(px, py, button=button, count=count)
            out: dict[str, Any] = {
                "pos": [px, py], "source": src, "waited_ms": round((time.monotonic() - t_start) * 1000.0, 1),
                **match_meta,
            }
            type_val = step.get("type_text") if step.get("type_text") is not None else step.get("value")
            if type_val is not None:
                time.sleep(0.02)
                if _opt_bool(step.get("clear"), False):
                    self.background.hotkey("cmd+a" if self._is_macos else "ctrl+a")
                    self.background.hotkey("backspace")
                self.background.type_text(str(type_val))
                if _opt_bool(step.get("submit"), False):
                    self.background.hotkey("enter")
                out["typed"] = len(str(type_val))
            return out, extra_images
        if op == "wait_any":
            raw_texts = step.get("texts")
            if not isinstance(raw_texts, list) or not raw_texts:
                raise ValueError("wait_any requires a non-empty 'texts' list of strings")
            queries = [str(t).strip() for t in raw_texts if isinstance(t, str) and t.strip()]
            if len(queries) != len(raw_texts):
                raise ValueError("wait_any 'texts' must contain only non-empty strings")
            timeout_ms = max(0, min(15000, _opt_int(step.get("timeout_ms"), 2500)))
            poll_s = max(0.01, min(0.5, _opt_float(step.get("poll_ms"), 20.0) / 1000.0))
            area = self._parse_area(step.get("area"), required=False)
            case_sensitive = _opt_bool(step.get("case_sensitive"), False)
            occ = validate_occurrence(step.get("occurrence"))
            near_spec = normalize_near_spec(step.get("near"))
            do_click = _opt_bool(step.get("click"), False)
            ox = _opt_int(step.get("offset_x"), 0)
            oy = _opt_int(step.get("offset_y"), 0)
            t_start = time.monotonic()
            deadline = t_start + timeout_ms / 1000.0
            matched: tuple[int, str, dict[str, Any]] | None = None
            last_miss = None
            while True:
                if self.ocr.available:
                    frame = self._capture_background(area=area)
                    matched, miss = self._find_any_ocr_match_with_meta(
                        frame, queries, case_sensitive=case_sensitive, occurrence=occ, near=near_spec,
                    )
                    if miss is not None:
                        last_miss = miss
                    if matched is not None:
                        break
                if time.monotonic() >= deadline:
                    break
                time.sleep(poll_s)
            if matched is None:
                detail = f" ({last_miss['reason']})" if (last_miss and (occ is not None or near_spec is not None) and last_miss.get("reason")) else ""
                raise TimeoutError(f"wait_any timed out after {timeout_ms}ms waiting for any of {queries!r}{detail}")
            m_idx, m_text, hit = matched
            px = int(hit["center"][0]) + ox
            py = int(hit["center"][1]) + oy
            match_meta = self._extract_match_meta(hit) if (occ is not None or near_spec is not None) else {}
            out = {
                "found": True,
                "matched_text": m_text,
                "matched_index": m_idx,
                "pos": [px, py],
                "source": f"ocr({hit['match_type']})",
                "waited_ms": round((time.monotonic() - t_start) * 1000.0, 1),
                "clicked": False,
                **match_meta,
            }
            if do_click:
                button = _opt_str(step.get("button"), "left")
                count = 2 if _opt_bool(step.get("double"), False) else _opt_int(step.get("count"), 1)
                cpos = self.background.click(px, py, button=button, count=count)
                out.update({"clicked": True, "pos": list(cpos), "button": button, "count": count})
            return out, extra_images
        if op == "assert_text":
            q = str(step.get("text") or "").strip()
            if not q:
                raise ValueError("assert_text requires a non-empty 'text' string")
            expect_present = _opt_bool(step.get("present"), True)
            timeout_ms = max(0, min(15000, _opt_int(step.get("timeout_ms"), 0)))
            poll_s = max(0.01, min(0.5, _opt_float(step.get("poll_ms"), 20.0) / 1000.0))
            area = self._parse_area(step.get("area"), required=False)
            case_sensitive = _opt_bool(step.get("case_sensitive"), False)
            occ = validate_occurrence(step.get("occurrence"))
            near_spec = normalize_near_spec(step.get("near"))
            allow_ocr = _opt_bool(step.get("ocr"), True)
            t_start = time.monotonic()
            deadline = t_start + timeout_ms / 1000.0
            if expect_present:
                hit = None
                last_miss = None
                while True:
                    if allow_ocr and self.ocr.available:
                        frame = self._capture_background(area=area)
                        hit, miss = self._find_ocr_match_with_meta(
                            frame, q, case_sensitive=case_sensitive, occurrence=occ, near=near_spec,
                        )
                        if miss is not None:
                            last_miss = miss
                        if hit is not None:
                            break
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(poll_s)
                if hit is None:
                    detail = f"; {last_miss['reason']}" if (last_miss and (occ is not None or near_spec is not None) and last_miss.get("reason")) else ""
                    raise AssertionError(
                        f"assert_text failed: expected {q!r} to be present{detail} "
                        f"(timeout_ms={timeout_ms}, area={list(area) if area else None}, case_sensitive={case_sensitive})"
                    )
                match_meta = self._extract_match_meta(hit) if (occ is not None or near_spec is not None) else {}
                return {
                    "text": q,
                    "expected_present": True,
                    "observed_present": True,
                    "pos": [int(hit["center"][0]), int(hit["center"][1])],
                    "source": f"ocr({hit['match_type']})",
                    "waited_ms": round((time.monotonic() - t_start) * 1000.0, 1),
                    **match_meta,
                }, extra_images
            last_hit = None
            while True:
                if not (allow_ocr and self.ocr.available):
                    last_hit = None
                    break
                frame = self._capture_background(area=area)
                last_hit, _ = self._find_ocr_match_with_meta(
                    frame, q, case_sensitive=case_sensitive, occurrence=occ, near=near_spec,
                )
                if last_hit is None:
                    break
                if time.monotonic() >= deadline:
                    break
                time.sleep(poll_s)
            if last_hit is not None:
                pos_s = [int(last_hit["center"][0]), int(last_hit["center"][1])]
                raise AssertionError(
                    f"assert_text failed: expected {q!r} to be absent, but found at {pos_s} via ocr({last_hit['match_type']}) "
                    f"(timeout_ms={timeout_ms}, area={list(area) if area else None}, case_sensitive={case_sensitive})"
                )
            return {
                "text": q,
                "expected_present": False,
                "observed_present": False,
                "waited_ms": round((time.monotonic() - t_start) * 1000.0, 1),
            }, extra_images
        if op == "assert_gone":
            return self._run_assert_gone(step, None, background=True), extra_images
        if op == "assert_window":
            return self._run_assert_window(step), extra_images
        if op == "wait_window":
            return self._run_wait_window(step), extra_images
        if op == "wait_stable":
            return self._run_wait_stable(step, None, background=True), extra_images
        if op == "assert_clipboard":
            return self._run_assert_clipboard(step), extra_images
        if op == "wait_clipboard":
            return self._run_wait_clipboard(step), extra_images
        if op == "set_clipboard":
            return self._run_set_clipboard(step), extra_images
        if op == "scroll_until":
            res_su, su_imgs, _ = self._run_scroll_until(step, None, background=True, _depth=_depth)
            extra_images.extend(su_imgs)
            return res_su, extra_images
        if op in ("move", "hover"):
            pt = self.resolve_point(step, required=True, background=True)
            match_meta = dict(self._last_match_meta or {})
            assert pt is not None
            pos = self.background.move(pt[0], pt[1])
            return {"pos": list(pos), **match_meta}, extra_images
        if op == "drag":
            p1 = self.resolve_point(step, prefix="from_", required=True, background=True)
            p2 = self.resolve_point(step, prefix="to_", required=True, background=True)
            assert p1 is not None and p2 is not None
            start, end = self.background.drag(
                p1[0], p1[1], p2[0], p2[1],
                button=_opt_str(step.get("button"), "left"),
                duration_ms=_opt_int(step.get("duration_ms"), 120),
                steps=_opt_int(step.get("steps"), 10),
            )
            return {"from": list(start), "to": list(end)}, extra_images
        if op == "scroll":
            pt = self.resolve_point(step, required=False, background=True)
            direction = _opt_str(step.get("direction"), "down")
            raw_clicks = step.get("clicks") if step.get("clicks") is not None else step.get("amount")
            clicks = _opt_int(raw_clicks, 5)
            self.background.scroll(direction=direction, clicks=clicks, x=pt[0] if pt else None, y=pt[1] if pt else None)
            return {"direction": direction, "clicks": clicks}, extra_images
        if op == "type":
            pt = self.resolve_point(step, required=False, background=True)
            match_meta = dict(self._last_match_meta or {})
            if pt is not None:
                self.background.click(pt[0], pt[1])
                time.sleep(0.03)
            if _opt_bool(step.get("clear"), False):
                self.background.hotkey("cmd+a" if self._is_macos else "ctrl+a")
                time.sleep(0.008)
                self.background.hotkey("backspace")
                time.sleep(0.008)
            text = _opt_str(step.get("text"), "")
            self.background.type_text(text)
            submit_flag = _opt_bool(step.get("submit"), False)
            if submit_flag:
                self.background.hotkey("enter")
            return {"chars": len(text), "submitted": submit_flag, **match_meta}, extra_images
        if op in ("key", "hotkey", "press"):
            keys = step.get("keys") if step.get("keys") is not None else step.get("key")
            if not keys:
                raise ValueError("Missing 'keys'")
            count = _opt_int(step.get("count"), 1)
            self.background.hotkey(keys, count=count)
            return {"keys": keys, "count": count}, extra_images
        if op == "keys":
            seq = step.get("sequence") or step.get("keys")
            if not isinstance(seq, list) or not seq:
                raise ValueError("op='keys' requires a non-empty 'sequence' list")
            delay_s = max(0.0, min(0.5, _opt_float(step.get("delay_ms"), 10.0) / 1000.0))
            for i, combo in enumerate(seq):
                self.background.hotkey(combo)
                if delay_s > 0 and i < len(seq) - 1:
                    time.sleep(delay_s)
            return {"sequence": len(seq)}, extra_images
        if op == "repeat":
            if _depth >= 2:
                raise ValueError("repeat nesting limit exceeded")
            inner = step.get("steps")
            if not isinstance(inner, list) or not inner:
                raise ValueError("op='repeat' requires non-empty 'steps'")
            for s_idx, sub in enumerate(inner):
                if not isinstance(sub, dict):
                    raise ValueError(f"repeat step {s_idx} must be an object")
            count = max(1, min(200, _opt_int(step.get("count"), 1)))
            delay_s = max(0.0, min(1.0, _opt_float(step.get("delay_ms"), 8.0) / 1000.0))
            for r_i in range(count):
                for sub in inner:
                    sub_op = str(sub.get("op") or sub.get("action") or "").lower()
                    sub_ok, _, sub_imgs, _, sub_exc, _ = self._exec_step_resilient(
                        sub_op,
                        sub,
                        None,
                        bg=True,
                        smooth=False,
                        independent_cursor=False,
                        _depth=_depth + 1,
                    )
                    if not sub_ok:
                        assert sub_exc is not None
                        raise sub_exc
                    extra_images.extend(sub_imgs)
                if delay_s > 0 and r_i < count - 1:
                    time.sleep(delay_s)
            return {"repeated": count, "steps_each": len(inner)}, extra_images
        if op == "launch":
            cmd = step.get("command")
            if not cmd:
                raise ValueError("Missing 'command' for launch")
            self._enforce_app_policy(
                "desktop_act",
                step,
                command=cmd,
                wait_app=_opt_str(step.get("wait_app"), "") or None,
                action="background:launch",
            )
            if self._is_windows or self._is_macos:
                launch_kw: dict[str, Any] = {"wait_app": step.get("wait_app"), "timeout_ms": _opt_int(step.get("timeout_ms"), 4000)}
                if self._is_macos:
                    launch_kw["background"] = True
                launched = self.windows.launch(cmd, **launch_kw)
                if launched.get("window"):
                    self.last_bg_image_rect = None
                    self.background.attach(window_id=launched["window"]["id"])
                return launched, extra_images
            return self.background.launch(cmd, wait_ms=_opt_int(step.get("wait_ms"), 500)), extra_images
        if op == "wait":
            timeout_ms = max(0, min(15000, _opt_int(step.get("timeout_ms"), 4000)))
            area = self._parse_area(step.get("area"), required=False)
            poll_s = max(0.018, min(0.5, _opt_float(step.get("poll_ms"), 25.0) / 1000.0))
            if _opt_bool(step.get("change"), False):
                threshold_pct = _opt_float(step.get("threshold_pct"), 0.15)
                t_start = time.monotonic()
                deadline = t_start + timeout_ms / 1000.0
                base = self._capture_background(area=area)
                while time.monotonic() < deadline:
                    time.sleep(poll_s)
                    cur = self._capture_background(area=area)
                    d = self.capture.diff_frames(base, cur)
                    if d["changed_pct"] >= threshold_pct:
                        return {
                            "changed": True,
                            "elapsed_ms": round((time.monotonic() - t_start) * 1000.0, 1),
                            **d,
                        }, extra_images
                return {
                    "changed": False,
                    "elapsed_ms": round((time.monotonic() - t_start) * 1000.0, 1),
                    "changed_pct": 0.0,
                }, extra_images
            if step.get("gone"):
                q = str(step["gone"])
                occ = validate_occurrence(step.get("occurrence"))
                near_spec = normalize_near_spec(step.get("near"))
                case_sensitive = _opt_bool(step.get("case_sensitive"), False)
                t_start = time.monotonic()
                deadline = t_start + timeout_ms / 1000.0
                allow_ocr = _opt_bool(step.get("ocr"), True)
                if not (allow_ocr and self.ocr.available):
                    return {"gone": True, "text": q, "waited_ms": round((time.monotonic() - t_start) * 1000.0, 1)}, extra_images
                while True:
                    frame = self._capture_background(area=area)
                    hit, _ = self._find_ocr_match_with_meta(
                        frame, q, case_sensitive=case_sensitive, occurrence=occ, near=near_spec,
                    )
                    if hit is None:
                        return {
                            "gone": True,
                            "text": q,
                            "waited_ms": round((time.monotonic() - t_start) * 1000.0, 1),
                        }, extra_images
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(poll_s)
                return {"gone": False, "text": q}, extra_images
            if step.get("text"):
                q = str(step["text"])
                occ = validate_occurrence(step.get("occurrence"))
                near_spec = normalize_near_spec(step.get("near"))
                case_sensitive = _opt_bool(step.get("case_sensitive"), False)
                t_start = time.monotonic()
                deadline = t_start + timeout_ms / 1000.0
                allow_ocr = _opt_bool(step.get("ocr"), True)
                if not (allow_ocr and self.ocr.available):
                    return {"found": False, "text": q}, extra_images
                while True:
                    frame = self._capture_background(area=area)
                    hit, _ = self._find_ocr_match_with_meta(
                        frame, q, case_sensitive=case_sensitive, occurrence=occ, near=near_spec,
                    )
                    if hit is not None:
                        match_meta = self._extract_match_meta(hit) if (occ is not None or near_spec is not None) else {}
                        return {
                            "found": True,
                            "pos": [int(hit["center"][0]), int(hit["center"][1])],
                            "source": f"ocr({hit['match_type']})",
                            "waited_ms": round((time.monotonic() - t_start) * 1000.0, 1),
                            **match_meta,
                        }, extra_images
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(poll_s)
                return {"found": False, "text": q}, extra_images
            ms = max(0, min(10000, _opt_int(step.get("ms"), 150)))
            time.sleep(ms / 1000.0)
            return {"slept_ms": ms}, extra_images
        if op == "screenshot":
            blocks = self.tool_screenshot({**step, "background": True})
            extra_images.extend(b for b in blocks if b.get("type") == "image")
            return {"info": blocks[0]["text"] if blocks else ""}, extra_images
        raise ValueError(f"Unsupported background op: {op!r}")

    def _exec_step(
        self,
        op: str,
        step: dict[str, Any],
        active_win: dict[str, Any] | None,
        *,
        smooth: bool = True,
        independent_cursor: bool = True,
        _depth: int = 0,
    ) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any] | None]:
        extra_images: list[dict[str, Any]] = []
        ffm = self._is_ffm_compositor()

        if op == "click_and_type":
            t_step = dict(step)
            t_step["op"] = "type"
            if t_step.get("target") is not None and t_step.get("text_target") is None:
                t_step["text_target"] = t_step.pop("target")
            if t_step.get("value") is not None and t_step.get("text") is None:
                t_step["text"] = t_step.pop("value")
            return self._exec_step(
                "type", t_step, active_win, smooth=smooth, independent_cursor=independent_cursor, _depth=_depth,
            )

        if op == "wait_and_click":
            q = str(step.get("text") or step.get("target") or "").strip()
            if not q:
                raise ValueError("wait_and_click requires 'text'")
            timeout_ms = max(50, min(15000, _opt_int(step.get("timeout_ms"), 2500)))
            poll_s = max(0.018, min(0.5, _opt_float(step.get("poll_ms"), 20.0) / 1000.0))
            area = self._parse_area(step.get("area"), required=False)
            allow_ocr = _opt_bool(step.get("ocr"), True)
            case_sensitive = _opt_bool(step.get("case_sensitive"), False)
            occ = validate_occurrence(step.get("occurrence"))
            near_spec = normalize_near_spec(step.get("near"))
            ox = _opt_int(step.get("offset_x"), 0)
            oy = _opt_int(step.get("offset_y"), 0)
            t_start = time.monotonic()
            found, last_cur_frame = self._wait_for_text_fast(
                q,
                active_win,
                area=area,
                timeout_ms=timeout_ms,
                poll_s=poll_s,
                allow_ocr=allow_ocr,
                case_sensitive=case_sensitive,
                occurrence=occ,
                near=near_spec,
                retry_prev_ok=_opt_bool(step.get("retry_prev"), True),
                independent_cursor=independent_cursor,
                _depth=_depth,
            )
            if found is None:
                miss_info = getattr(self, "_last_match_miss", None)
                detail = f" ({miss_info['reason']})" if (miss_info and (occ is not None or near_spec is not None) and miss_info.get("reason")) else ""
                raise TimeoutError(f"wait_and_click timed out after {timeout_ms}ms waiting for {q!r}{detail}")

            match_meta = dict(self._last_match_meta or {}) if (occ is not None or near_spec is not None) else {}
            # Store frame right before clicking so the NEXT chained wait_and_click / wait(text=...) diffs against this state!
            self._pre_step_frame = last_cur_frame
            self._last_wait_frame = None
            px, py = self._clamp_screen(found[0] + ox, found[1] + oy)
            src = found[2]
            click_step = {
                k: v for k, v in step.items()
                if k not in ("text", "target", "text_target", "type_text", "value", "clear", "submit", "offset_x", "offset_y", "occurrence", "near", "case_sensitive")
            }
            click_step.update({"op": "click", "x": px, "y": py})
            click_res, c_imgs, active_win = self._exec_step(
                "click", click_step, active_win, smooth=smooth, independent_cursor=independent_cursor, _depth=_depth,
            )
            extra_images.extend(c_imgs)
            out: dict[str, Any] = {
                **click_res,
                "source": src,
                "waited_ms": round((time.monotonic() - t_start) * 1000.0, 1),
                **match_meta,
            }
            type_val = step.get("type_text") if step.get("type_text") is not None else step.get("value")
            if type_val is not None:
                time.sleep(0.015)
                t_res, t_imgs, active_win = self._exec_step(
                    "type",
                    {
                        "op": "type",
                        "text": str(type_val),
                        "clear": _opt_bool(step.get("clear"), False),
                        "submit": _opt_bool(step.get("submit"), False),
                        "mode": _opt_str(step.get("mode"), "auto"),
                    },
                    active_win,
                    smooth=smooth,
                    independent_cursor=independent_cursor,
                    _depth=_depth,
                )
                extra_images.extend(t_imgs)
                out["typed"] = t_res
            return out, extra_images, active_win

        if op == "wait_any":
            raw_texts = step.get("texts")
            if not isinstance(raw_texts, list) or not raw_texts:
                raise ValueError("wait_any requires a non-empty 'texts' list of strings")
            queries = [str(t).strip() for t in raw_texts if isinstance(t, str) and t.strip()]
            if len(queries) != len(raw_texts):
                raise ValueError("wait_any 'texts' must contain only non-empty strings")
            timeout_ms = max(0, min(15000, _opt_int(step.get("timeout_ms"), 2500)))
            poll_s = max(0.01, min(0.5, _opt_float(step.get("poll_ms"), 20.0) / 1000.0))
            area = self._parse_area(step.get("area"), required=False)
            allow_ocr = _opt_bool(step.get("ocr"), True)
            case_sensitive = _opt_bool(step.get("case_sensitive"), False)
            occ = validate_occurrence(step.get("occurrence"))
            near_spec = normalize_near_spec(step.get("near"))
            do_click = _opt_bool(step.get("click"), False)
            ox = _opt_int(step.get("offset_x"), 0)
            oy = _opt_int(step.get("offset_y"), 0)
            t_start = time.monotonic()
            found_any, last_cur_frame = self._wait_for_any_text_fast(
                queries,
                active_win,
                area=area,
                timeout_ms=timeout_ms,
                poll_s=poll_s,
                allow_ocr=allow_ocr,
                case_sensitive=case_sensitive,
                occurrence=occ,
                near=near_spec,
                retry_prev_ok=_opt_bool(step.get("retry_prev"), False),
                independent_cursor=independent_cursor,
                _depth=_depth,
            )
            if found_any is None:
                miss_info = getattr(self, "_last_match_miss", None)
                detail = f" ({miss_info['reason']})" if (miss_info and (occ is not None or near_spec is not None) and miss_info.get("reason")) else ""
                raise TimeoutError(f"wait_any timed out after {timeout_ms}ms waiting for any of {queries!r}{detail}")
            match_meta = dict(self._last_match_meta or {}) if (occ is not None or near_spec is not None) else {}
            fx, fy, src, m_text, m_idx = found_any
            self._pre_step_frame = last_cur_frame
            self._last_wait_frame = last_cur_frame if area is None else None
            px, py = self._clamp_screen(fx + ox, fy + oy)
            out = {
                "found": True,
                "matched_text": m_text,
                "matched_index": m_idx,
                "pos": [px, py],
                "source": src,
                "waited_ms": round((time.monotonic() - t_start) * 1000.0, 1),
                "clicked": False,
                **match_meta,
            }
            if do_click:
                click_step = {
                    k: v for k, v in step.items()
                    if k not in ("texts", "click", "offset_x", "offset_y", "timeout_ms", "poll_ms", "area", "case_sensitive", "ocr", "retry_prev", "occurrence", "near")
                }
                click_step.update({"op": "click", "x": px, "y": py})
                click_res, c_imgs, active_win = self._exec_step(
                    "click", click_step, active_win, smooth=smooth, independent_cursor=independent_cursor, _depth=_depth,
                )
                extra_images.extend(c_imgs)
                out.update({**click_res, "clicked": True})
            return out, extra_images, active_win

        if op == "assert_text":
            q = str(step.get("text") or "").strip()
            if not q:
                raise ValueError("assert_text requires a non-empty 'text' string")
            expect_present = _opt_bool(step.get("present"), True)
            timeout_ms = max(0, min(15000, _opt_int(step.get("timeout_ms"), 0)))
            poll_s = max(0.01, min(0.5, _opt_float(step.get("poll_ms"), 20.0) / 1000.0))
            area = self._parse_area(step.get("area"), required=False)
            allow_ocr = _opt_bool(step.get("ocr"), True)
            case_sensitive = _opt_bool(step.get("case_sensitive"), False)
            occ = validate_occurrence(step.get("occurrence"))
            near_spec = normalize_near_spec(step.get("near"))
            t_start = time.monotonic()
            if expect_present:
                found_a, last_cur_frame = self._wait_for_text_fast(
                    q,
                    active_win,
                    area=area,
                    timeout_ms=timeout_ms,
                    poll_s=poll_s,
                    allow_ocr=allow_ocr,
                    case_sensitive=case_sensitive,
                    occurrence=occ,
                    near=near_spec,
                    retry_prev_ok=False,
                    independent_cursor=independent_cursor,
                    _depth=_depth,
                )
                if found_a is None:
                    miss_info = getattr(self, "_last_match_miss", None)
                    detail = f"; {miss_info['reason']}" if (miss_info and (occ is not None or near_spec is not None) and miss_info.get("reason")) else ""
                    raise AssertionError(
                        f"assert_text failed: expected {q!r} to be present{detail} "
                        f"(timeout_ms={timeout_ms}, area={list(area) if area else None}, case_sensitive={case_sensitive})"
                    )
                match_meta = dict(self._last_match_meta or {}) if (occ is not None or near_spec is not None) else {}
                self._pre_step_frame = last_cur_frame
                self._last_wait_frame = last_cur_frame if area is None else None
                return {
                    "text": q,
                    "expected_present": True,
                    "observed_present": True,
                    "pos": [found_a[0], found_a[1]],
                    "source": found_a[2],
                    "waited_ms": round((time.monotonic() - t_start) * 1000.0, 1),
                    **match_meta,
                }, extra_images, active_win
            self._last_wait_frame = None
            res_gone = self._wait_until_text_gone_fast(
                q,
                active_win,
                area=area,
                timeout_ms=timeout_ms,
                poll_s=poll_s,
                allow_ocr=allow_ocr,
                case_sensitive=case_sensitive,
                occurrence=occ,
                near=near_spec,
            )
            if not res_gone.get("gone"):
                pos_hint = f" at {res_gone['pos']}" if res_gone.get("pos") else ""
                src_hint = f" via {res_gone['source']}" if res_gone.get("source") else ""
                raise AssertionError(
                    f"assert_text failed: expected {q!r} to be absent, but found{pos_hint}{src_hint} "
                    f"(timeout_ms={timeout_ms}, area={list(area) if area else None}, case_sensitive={case_sensitive})"
                )
            return {
                "text": q,
                "expected_present": False,
                "observed_present": False,
                "waited_ms": res_gone.get("waited_ms", round((time.monotonic() - t_start) * 1000.0, 1)),
            }, extra_images, active_win

        if op == "assert_gone":
            self._last_wait_frame = None
            return self._run_assert_gone(step, active_win, background=False), extra_images, active_win

        if op == "assert_window":
            return self._run_assert_window(step), extra_images, active_win

        if op == "wait_window":
            return self._run_wait_window(step), extra_images, active_win

        if op == "wait_stable":
            return self._run_wait_stable(step, active_win, background=False), extra_images, active_win

        if op == "assert_clipboard":
            return self._run_assert_clipboard(step), extra_images, active_win

        if op == "wait_clipboard":
            return self._run_wait_clipboard(step), extra_images, active_win

        if op == "set_clipboard":
            return self._run_set_clipboard(step), extra_images, active_win

        if op == "scroll_until":
            self._last_wait_frame = None
            return self._run_scroll_until(
                step,
                active_win,
                background=False,
                smooth=smooth,
                independent_cursor=independent_cursor,
                _depth=_depth,
            )

        if op == "open_url":
            url = str(step.get("url") or "").strip()
            if not url:
                raise ValueError("open_url requires 'url'")
            app_name = step.get("app")
            if app_name:
                self._enforce_app_policy(
                    "desktop_act",
                    step,
                    app=str(app_name),
                    command=str(app_name),
                    action="open_url",
                )
                try:
                    self.windows.control("focus", app=str(app_name))
                    time.sleep(0.03)
                except Exception:
                    self.windows.launch(str(app_name), wait_app=str(app_name), timeout_ms=_opt_int(step.get("timeout_ms"), 4000))
                    time.sleep(0.08)
                active_win = self.windows.state().get("active")
            mod = "cmd" if self._is_macos else "ctrl"
            new_tab = _opt_bool(step.get("new_tab"), False)
            if new_tab:
                self.input.hotkey(f"{mod}+t")
                time.sleep(0.035)
            else:
                self.input.hotkey(f"{mod}+l")
                time.sleep(0.022)
            t_res, t_imgs, active_win = self._exec_step(
                "type",
                {
                    "op": "type",
                    "text": url,
                    "submit": _opt_bool(step.get("submit"), True),
                    "mode": _opt_str(step.get("mode"), "auto"),
                },
                active_win,
                smooth=smooth,
                independent_cursor=independent_cursor,
                _depth=_depth,
            )
            extra_images.extend(t_imgs)
            return {"url": url, "app": app_name, "new_tab": new_tab, **t_res}, extra_images, active_win

        if op == "keys":
            self._cancel_clip_restore()
            seq = step.get("sequence") or step.get("keys")
            if not isinstance(seq, list) or not seq:
                raise ValueError("op='keys' requires a non-empty 'sequence' list")
            delay_s = max(0.0, min(0.5, _opt_float(step.get("delay_ms"), 10.0) / 1000.0))
            for i, combo in enumerate(seq):
                self.input.hotkey(combo)
                if delay_s > 0 and i < len(seq) - 1:
                    time.sleep(delay_s)
            return {"sequence": len(seq)}, extra_images, active_win

        if op == "repeat":
            if _depth >= 2:
                raise ValueError("repeat nesting limit exceeded")
            inner = step.get("steps")
            if not isinstance(inner, list) or not inner:
                raise ValueError("op='repeat' requires non-empty 'steps'")
            for s_idx, sub in enumerate(inner):
                if not isinstance(sub, dict):
                    raise ValueError(f"repeat step {s_idx} must be an object")
            count = max(1, min(200, _opt_int(step.get("count"), 1)))
            delay_s = max(0.0, min(1.0, _opt_float(step.get("delay_ms"), 8.0) / 1000.0))
            for r_i in range(count):
                for s_idx, sub in enumerate(inner):
                    sub_op = str(sub.get("op") or sub.get("action") or "").lower()
                    if (
                        sub_op in ("click", "key", "hotkey", "press", "keys", "type", "click_and_type", "ax_action")
                        and s_idx + 1 < len(inner)
                        and isinstance(inner[s_idx + 1], dict)
                    ):
                        nxt_op = str(inner[s_idx + 1].get("op") or inner[s_idx + 1].get("action") or "").lower()
                        if nxt_op in ("wait_and_click", "wait_any", "assert_text") or (
                            nxt_op == "wait" and inner[s_idx + 1].get("text")
                        ):
                            self._snapshot_pre_step(active_win)
                    sub_ok, sub_res, sub_imgs, active_win, sub_exc, sub_meta = self._exec_step_resilient(
                        sub_op,
                        sub,
                        active_win,
                        bg=False,
                        smooth=smooth,
                        independent_cursor=independent_cursor,
                        _depth=_depth + 1,
                    )
                    if not sub_ok:
                        assert sub_exc is not None
                        raise sub_exc
                    if not sub_meta.get("skipped_optional"):
                        if sub_op == "click" and isinstance(sub_res.get("pos"), list) and len(sub_res["pos"]) == 2:
                            self._prev_click = (int(sub_res["pos"][0]), int(sub_res["pos"][1]), str(sub_res.get("button", "left")))
                        elif sub_op != "wait_and_click":
                            self._prev_click = None
                    extra_images.extend(sub_imgs)
                if delay_s > 0 and r_i < count - 1:
                    time.sleep(delay_s)
            return {"repeated": count, "steps_each": len(inner)}, extra_images, active_win

        if op == "click":
            pt = self.resolve_point(step, active_win=active_win, required=False)
            match_meta = dict(self._last_match_meta or {})
            button = _opt_str(step.get("button"), "left")
            count = 2 if _opt_bool(step.get("double"), False) else _opt_int(step.get("count"), 1)
            mods = step.get("modifiers")
            if isinstance(mods, str):
                mods = [m.strip() for m in mods.split("+") if m.strip()]

            saved_user_pos: tuple[int, int] | None = None
            already_moved = False
            if pt is not None:
                lbl = "Double-click" if count >= 2 else ("Right-click" if button == "right" else "Click")
                if independent_cursor:
                    self._glide_ai_cursor(pt[0], pt[1], label=lbl, smooth=smooth, duration_ms=step.get("duration_ms"), move_os_cursor=False)
                    if not ffm:
                        saved_user_pos = self._safe_user_cursor()
                else:
                    self._glide_ai_cursor(pt[0], pt[1], label=lbl, smooth=smooth, duration_ms=step.get("duration_ms"), move_os_cursor=True)
                    already_moved = True

            click_pt_x = pt[0] if (pt is not None and (not already_moved or self._is_macos)) else None
            click_pt_y = pt[1] if (pt is not None and (not already_moved or self._is_macos)) else None
            try:
                pos = self.input.click(
                    click_pt_x,
                    click_pt_y,
                    button=button,
                    count=count,
                    modifiers=mods,
                )
                if already_moved and pt is not None:
                    pos = pt
                if pt is not None:
                    self.overlay.show_click(pt[0], pt[1], button=button, double=(count >= 2))
            finally:
                if saved_user_pos is not None:
                    # Brief compositor settle before restoring user's physical cursor
                    time.sleep(0.006)
                    try:
                        self._restore_user_cursor(saved_user_pos[0], saved_user_pos[1])
                    except Exception:
                        pass
            return {"pos": list(pos) if pos else None, "button": button, "count": count, **match_meta}, extra_images, active_win

        if op in ("move", "hover"):
            pt = self.resolve_point(step, active_win=active_win, required=True)
            match_meta = dict(self._last_match_meta or {})
            assert pt is not None
            self._glide_ai_cursor(pt[0], pt[1], label="Hover", smooth=smooth, duration_ms=step.get("duration_ms"), move_os_cursor=True)
            return {"pos": [pt[0], pt[1]], **match_meta}, extra_images, active_win

        if op == "drag":
            p1 = self.resolve_point(step, active_win=active_win, prefix="from_", required=True)
            p2 = self.resolve_point(step, active_win=active_win, prefix="to_", required=True)
            assert p1 is not None and p2 is not None
            self._glide_ai_cursor(p1[0], p1[1], label="Drag", smooth=smooth, move_os_cursor=False)
            saved_user_pos = self._safe_user_cursor() if (independent_cursor and not ffm) else None
            try:
                start, end = self.input.drag(
                    p1[0], p1[1], p2[0], p2[1],
                    button=_opt_str(step.get("button"), "left"),
                    duration_ms=_opt_int(step.get("duration_ms"), 140),
                    steps=_opt_int(step.get("steps"), 14),
                    on_step=lambda x, y: self.overlay.show_move(x, y, label="Drag"),
                )
                self._ai_cursor_pos = (float(end[0]), float(end[1]))
            finally:
                if saved_user_pos is not None:
                    time.sleep(0.010)
                    try:
                        self._restore_user_cursor(saved_user_pos[0], saved_user_pos[1])
                    except Exception:
                        pass
            return {"from": list(start), "to": list(end)}, extra_images, active_win

        if op == "scroll":
            pt = self.resolve_point(step, active_win=active_win, required=False)
            direction = _opt_str(step.get("direction"), "down")
            raw_clicks = step.get("clicks") if step.get("clicks") is not None else step.get("amount")
            clicks = _opt_int(raw_clicks, 5)
            saved_user_pos = None
            if pt is not None:
                self._glide_ai_cursor(pt[0], pt[1], label="Scroll", smooth=smooth, move_os_cursor=False)
                if independent_cursor and not ffm:
                    saved_user_pos = self._safe_user_cursor()
            try:
                self.input.scroll(direction=direction, clicks=clicks, x=pt[0] if pt else None, y=pt[1] if pt else None)
            finally:
                if saved_user_pos is not None:
                    time.sleep(0.005)
                    try:
                        self._restore_user_cursor(saved_user_pos[0], saved_user_pos[1])
                    except Exception:
                        pass
            return {"direction": direction, "clicks": clicks, "pos": list(pt) if pt else None}, extra_images, active_win

        if op == "type":
            text = _opt_str(step.get("text"), "")
            pt = self.resolve_point(step, active_win=active_win, required=False)
            match_meta = dict(self._last_match_meta or {})
            saved_user_pos: tuple[int, int] | None = None
            if pt is not None:
                self._glide_ai_cursor(pt[0], pt[1], label="Type", smooth=smooth, move_os_cursor=False)
                if independent_cursor and not ffm:
                    saved_user_pos = self._safe_user_cursor()
            try:
                if pt is not None:
                    self.input.click(pt[0], pt[1])
                    self.overlay.show_click(pt[0], pt[1], button="left")
                    time.sleep(0.010)
                    if active_win is None or not (
                        active_win["x"] <= pt[0] < active_win["x"] + active_win["w"]
                        and active_win["y"] <= pt[1] < active_win["y"] + active_win["h"]
                    ):
                        active_win = self.windows.state().get("active")
                if _opt_bool(step.get("clear"), False):
                    self.input.hotkey("cmd+a" if self._is_macos else "ctrl+a")
                    time.sleep(0.006)
                    self.input.hotkey("backspace")
                    time.sleep(0.006)

                mode = _opt_str(step.get("mode"), "auto").lower() or "auto"
                # Windows (KEYEVENTF_UNICODE) handles up to 500 chars; macOS 1-char Unicode events handle up to 120 chars cleanly
                key_len_limit = 500 if self._is_windows else (120 if self._is_macos else 24)
                use_paste = (mode == "paste") or (
                    mode == "auto" and (len(text) > key_len_limit or not self.input.is_pure_ascii_typable(text))
                )
                if use_paste and self.clipboard.backend != "unavailable":
                    method = self._type_with_atomic_paste(text, active_win)
                else:
                    self.input.type_keys(text, key_delay_ms=_opt_int(step.get("key_delay_ms"), 0))
                    if self._is_windows:
                        method = "win32-unicode"
                    elif self._is_macos:
                        method = "macos-unicode"
                    else:
                        method = f"uinput({getattr(self.input, 'layout', 'us')})"

                submit_flag = _opt_bool(step.get("submit"), False)
                if submit_flag:
                    time.sleep(0.035 if method.startswith("paste") else 0.008)
                    self.input.hotkey("enter")
            finally:
                if saved_user_pos is not None:
                    time.sleep(0.006)
                    try:
                        self._restore_user_cursor(saved_user_pos[0], saved_user_pos[1])
                    except Exception:
                        pass
            return {"chars": len(text), "method": method, "submitted": submit_flag, **match_meta}, extra_images, active_win

        if op in ("key", "hotkey", "press"):
            self._cancel_clip_restore()
            keys = step.get("keys") if step.get("keys") is not None else step.get("key")
            if not keys:
                raise ValueError("Missing 'keys' (e.g. 'ctrl+s' or 'enter')")
            count = _opt_int(step.get("count"), 1)
            self.input.hotkey(keys, count=count)
            return {"keys": keys, "count": count}, extra_images, active_win

        if op == "ax_action":
            rid = step.get("ref")
            if rid is None:
                raise ValueError("ax_action requires 'ref'")
            rid_i = _opt_int(rid, 0)
            meta = self.a11y.get_ref(rid_i)
            if meta is not None:
                cx, cy = meta["center"]
                self._glide_ai_cursor(cx, cy, label="Click", smooth=smooth, move_os_cursor=False)
                self.overlay.show_click(cx, cy, button="left")
            res = self.a11y.do_action(rid_i, action_name=step.get("action_name"))
            return res, extra_images, active_win

        if op == "focus":
            self._enforce_window_target_policy(
                "desktop_act",
                step,
                window_id=step.get("window_id"),
                app=step.get("app"),
                title=step.get("title"),
                action="focus",
            )
            res = self.windows.control("focus", window_id=step.get("window_id"), app=step.get("app"), title=step.get("title"))
            time.sleep(0.04)
            active_win = self.windows.state().get("active")
            return {"focused": res.get("app"), "title": res.get("title")}, extra_images, active_win

        if op == "window":
            wact = str(step.get("window_action") or step.get("subaction") or "focus").lower()
            if wact not in self._WINDOW_CONTROL_ACTIONS:
                raise ValueError(f"Unsupported window action: {wact!r}")
            self._enforce_window_target_policy(
                "desktop_act",
                step,
                window_id=step.get("window_id"),
                app=step.get("app"),
                title=step.get("title"),
                action=f"window:{wact}",
            )
            res = self.windows.control(
                wact,
                window_id=step.get("window_id"), app=step.get("app"), title=step.get("title"),
                x=step.get("x"), y=step.get("y"), w=step.get("w"), h=step.get("h"),
            )
            time.sleep(0.04)
            active_win = self.windows.state().get("active")
            return res, extra_images, active_win

        if op == "launch":
            cmd = step.get("command")
            if not cmd:
                raise ValueError("Missing 'command' for launch")
            self._enforce_app_policy(
                "desktop_act",
                step,
                command=cmd,
                wait_app=_opt_str(step.get("wait_app"), "") or None,
                action="launch",
            )
            res = self.windows.launch(cmd, wait_app=step.get("wait_app"), timeout_ms=_opt_int(step.get("timeout_ms"), 4000))
            active_win = self.windows.state().get("active")
            return res, extra_images, active_win

        if op == "wait":
            timeout_ms = _opt_int(step.get("timeout_ms"), 4000)
            if _opt_bool(step.get("change"), False):
                area = self._parse_area(step.get("area"), required=False)
                res = self.capture.wait_for_change(
                    area=area,
                    timeout_ms=timeout_ms,
                    threshold_pct=_opt_float(step.get("threshold_pct"), 0.15),
                    ignore_rects_fn=self._overlay_ignore_rects,
                )
                return res, extra_images, active_win
            if step.get("app"):
                q = str(step["app"]).lower()
                deadline = time.monotonic() + timeout_ms / 1000.0
                while True:
                    w = self.windows.find_window(app=q) or self.windows.find_window(title=q)
                    if w is not None:
                        return {"found": True, "window": w}, extra_images, active_win
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.05)
                return {"found": False, "app": q}, extra_images, active_win
            if step.get("gone"):
                q = str(step["gone"])
                area = self._parse_area(step.get("area"), required=False)
                occ = validate_occurrence(step.get("occurrence"))
                near_spec = normalize_near_spec(step.get("near"))
                case_sensitive = _opt_bool(step.get("case_sensitive"), False)
                self._last_wait_frame = None
                res_gone = self._wait_until_text_gone_fast(
                    q,
                    active_win,
                    area=area,
                    timeout_ms=timeout_ms,
                    allow_ocr=_opt_bool(step.get("ocr"), True),
                    case_sensitive=case_sensitive,
                    occurrence=occ,
                    near=near_spec,
                )
                return res_gone, extra_images, active_win
            if step.get("text"):
                q = str(step["text"])
                area = self._parse_area(step.get("area"), required=False)
                occ = validate_occurrence(step.get("occurrence"))
                near_spec = normalize_near_spec(step.get("near"))
                case_sensitive = _opt_bool(step.get("case_sensitive"), False)
                t_start = time.monotonic()
                poll_s = max(0.018, min(0.5, _opt_float(step.get("poll_ms"), 20.0) / 1000.0))
                found, last_cur_frame = self._wait_for_text_fast(
                    q,
                    active_win,
                    area=area,
                    timeout_ms=timeout_ms,
                    poll_s=poll_s,
                    allow_ocr=_opt_bool(step.get("ocr"), True),
                    retry_prev_ok=_opt_bool(step.get("retry_prev"), False),
                    independent_cursor=independent_cursor,
                    _depth=_depth,
                    case_sensitive=case_sensitive,
                    occurrence=occ,
                    near=near_spec,
                )
                if found is not None:
                    self._pre_step_frame = last_cur_frame
                    self._last_wait_frame = last_cur_frame if area is None else None
                    match_meta = dict(self._last_match_meta or {}) if (occ is not None or near_spec is not None) else {}
                    return {
                        "found": True,
                        "pos": [found[0], found[1]],
                        "source": found[2],
                        "waited_ms": round((time.monotonic() - t_start) * 1000.0, 1),
                        **match_meta,
                    }, extra_images, active_win
                self._last_wait_frame = None
                return {"found": False, "text": q}, extra_images, active_win
            ms = max(0, min(10000, _opt_int(step.get("ms"), 150)))
            time.sleep(ms / 1000.0)
            return {"slept_ms": ms}, extra_images, active_win

        if op == "screenshot":
            blocks = self.tool_screenshot(step)
            meta_txt = blocks[0]["text"] if blocks else ""
            extra_images.extend(b for b in blocks if b.get("type") == "image")
            return {"info": meta_txt}, extra_images, active_win

        raise ValueError(f"Unknown desktop_act op: {op!r}")


# ---------------------------------------------------------------------------
# MCP Tool Schemas (7 focused tools)
# ---------------------------------------------------------------------------

TOOLS: list[dict[str, Any]] = [
    {
        "name": "desktop_observe",
        "description": (
            "Observe the Linux, Windows, or macOS desktop in 1 call: window list + active window + cursor (~1.2 ms) "
            "+ semantic accessibility [ref] tree (AT-SPI2 / UIA / AXUIElement with incremental AX_DIFF) "
            "+ inline 8-thread parallel local OCR [x,y] labels on sparse-AX apps (zero screenshot offload) "
            "+ compact 896px JPEG fallback when OCR has <5 words or mode='vision' / screenshot=true is requested."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "mode": {"type": "string", "enum": ["hybrid", "ax", "ocr", "vision", "windows"], "default": "hybrid"},
                "background": {"type": "boolean", "default": False},
                "ocr": {"type": "boolean", "default": False, "description": "Run local parallel OCR and return clickable [x,y] text lines."},
                "ocr_lines": {"type": "boolean", "default": False, "description": "Include structured JSON OCR_LINES with union bboxes and multi-column splits."},
                "find": {"type": "string", "description": "Filter AX/OCR elements and text by substring."},
                "occurrence": {
                    "type": "integer",
                    "description": "Optional non-zero 1-based match index in reading order (or negative from end) when resolving 'find'.",
                },
                "near": {
                    "oneOf": [
                        {"type": "string"},
                        {
                            "type": "object",
                            "properties": {
                                "text": {"type": "string"},
                                "direction": {"type": "string", "enum": ["any", "right", "left", "below", "above"], "default": "any"},
                                "max_dist": {"type": "number", "default": 400},
                                "occurrence": {"type": "integer"},
                            },
                            "required": ["text"],
                        },
                    ],
                    "description": "Optional spatial anchor (anchor text string or {text, direction?, max_dist?, occurrence?}) to disambiguate 'find' matches.",
                },
                "diff": {"oneOf": [{"type": "string", "enum": ["auto"]}, {"type": "boolean"}], "default": "auto"},
                "screenshot": {"oneOf": [{"type": "string", "enum": ["auto"]}, {"type": "boolean"}], "default": "auto"},
                "scope": {"type": "string", "enum": ["screen", "active", "window", "area"], "default": "screen"},
                "area": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "minItems": 4,
                    "maxItems": 4,
                    "description": "Optional logical screen ROI [x, y, w, h] to crop before OCR/screenshot; OCR coordinates remain in full logical screen space.",
                },
                "window_id": {"type": "string", "description": "Target window ID when scope='window' (read-only observation)."},
                "app": {"type": "string", "description": "Target application name substring when scope='window' (read-only observation)."},
                "title": {"type": "string", "description": "Target window title substring when scope='window' (read-only observation)."},
                "annotate": {"type": "boolean", "description": "Draw Set-of-Marks [ref] badges on screenshot."},
                "grid": {"type": "boolean", "description": "Draw 0..1000 normalized coordinate grid on screenshot."},
                "max_elements": {"type": "integer", "default": 100},
                "max_width": {"type": "integer", "default": 896},
                "quality": {"type": "integer", "default": 62},
            },
        },
    },
    {
        "name": "desktop_act",
        "description": (
            "Execute batched desktop actions with a non-blocking 120Hz cyan AI cursor + click ripples (preserving "
            "your physical mouse). Chain full workflows in ONE call using launch, focus, open_url, wait_and_click, "
            "wait_any, wait_window, wait_stable, wait_clipboard, set_clipboard, scroll_until, assert_text, assert_gone, assert_window, assert_clipboard, click_and_type, click(text=...), keys, repeat, and wait(change=true, timeout_ms=800). "
            "Text targets resolve locally via AX + 8-thread parallel OCR; pass observe='none' on intermediate bursts."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "steps": {
                    "type": "array",
                    "description": (
                        "Ordered steps. Ops: click, click_and_type, wait_and_click, wait_any, wait_window, wait_stable, wait_clipboard, set_clipboard, scroll_until, assert_text, assert_gone, assert_window, assert_clipboard, open_url, "
                        "keys, repeat, move/hover, drag, scroll, type, key/hotkey, ax_action, focus, window, launch, "
                        "wait, screenshot. Text targets support optional 'occurrence' (non-zero 1-based or negative index) "
                        "and 'near' (anchor string or {text, direction?: 'any'|'right'|'left'|'below'|'above', max_dist?}). "
                        "assert_gone verifies target text is absent (supports match: 'substring'|'exact'|'regex', exact, regex, case_sensitive, area, near, occurrence). "
                        "assert_window verifies window presence or absence by app and/or title (supports absent, match: 'substring'|'exact'|'regex', case_sensitive). "
                        "wait_window polls until a window matching app and/or title appears or disappears (supports absent, match: 'substring'|'exact'|'regex', case_sensitive, timeout_ms, poll_ms). "
                        "wait_stable polls until consecutive captures stay within threshold_pct (default 0.15%) for stable_ms (default 350ms, supports scope: 'screen'|'active'|'window'|'area', area, app/title/window_id, timeout_ms, poll_ms). "
                        "assert_clipboard verifies clipboard content without leaking text (supports match: 'substring'|'exact'|'regex', exact, regex, case_sensitive, absent). "
                        "wait_clipboard polls clipboard content without leaking text until matched or cleared (supports match: 'substring'|'exact'|'regex', exact, regex, case_sensitive, absent, timeout_ms, poll_ms). "
                        "set_clipboard writes or clears the system clipboard with NUL-byte and size guards without leaking text (supports action: 'set'|'clear', clear, text). "
                        "scroll_until scrolls a target area or window up to max_scrolls (default 15) until text appears or disappears (supports direction: 'down'|'up'|'left'|'right', clicks, max_scrolls, delay_ms, absent, click, area, near, occurrence)."
                        "Any step also supports 'optional': true (skip target-not-found/timeout without bypassing policy) "
                        "and 'retry': 1..5 or {attempts: 1..5, delay_ms?: 0..2000}."
                    ),
                    "items": {"type": "object"},
                },
                "op": {"type": "string", "description": "Single-step shorthand op when 'steps' is omitted."},
                "background": {"type": "boolean", "default": False},
                "dry_run": {"type": "boolean", "default": False, "description": "Validate all steps and return the normalized execution plan without mutating desktop state."},
                "trace": {"type": "boolean", "default": False, "description": "Append a sanitized JSONL action trace record (typed text and secrets redacted) to COMPUTER_USE_TRACE_FILE or default trace file."},
                "fast": {"type": "boolean", "default": False, "description": "Instant 0ms cursor snap and skip settle/diff for maximum speed."},
                "smooth": {"type": "boolean", "default": True},
                "independent_cursor": {"type": "boolean", "default": True},
                "settle": {"oneOf": [{"type": "string", "enum": ["fast_flip", "smart", "none"]}, {"type": "integer"}], "default": "fast_flip"},
                "observe": {"type": "string", "enum": ["auto", "ax", "ocr", "vision", "crop_changed", "none"], "default": "auto"},
                "verify_change": {"type": "boolean", "default": False},
                "detect_takeover": {"type": "boolean", "default": False},
                "screenshot": {"type": "boolean"},
                "annotate": {"type": "boolean"},
                "grid": {"type": "boolean"},
                "max_width": {"type": "integer", "default": 896},
                "quality": {"type": "integer", "default": 62},
            },
        },
    },
    {
        "name": "desktop_screenshot",
        "description": (
            "Capture a ~5 ms JPEG/PNG screenshot of the full screen, active window, named window, "
            "area [x,y,w,h], [ref] element, or background session, with optional Set-of-Marks badges, "
            "0..1000 coordinate grid, and pixel diff."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "background": {"type": "boolean", "default": False},
                "scope": {"type": "string", "enum": ["screen", "active", "window", "area", "ref"], "default": "screen"},
                "area": {"type": "array", "items": {"type": "integer"}, "minItems": 4, "maxItems": 4},
                "window_id": {"type": "string"},
                "app": {"type": "string"},
                "title": {"type": "string"},
                "ref": {"type": "integer"},
                "pad": {"type": "integer", "default": 40},
                "annotate": {"type": "boolean", "default": False},
                "grid": {"type": "boolean", "default": False},
                "cursor": {"type": "boolean", "default": True},
                "diff_from_last": {"type": "boolean", "default": True},
                "max_width": {"type": "integer", "default": 1280},
                "quality": {"type": "integer", "default": 75},
                "format": {"type": "string", "enum": ["jpeg", "png"], "default": "jpeg"},
            },
        },
    },
    {
        "name": "desktop_windows",
        "description": "List, focus, minimize, maximize, unmaximize, move/resize, close, or launch desktop windows (Linux, Windows, & macOS).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "focus", "minimize", "maximize", "unmaximize", "close", "move_resize", "launch"],
                    "default": "list",
                },
                "background": {"type": "boolean", "default": False},
                "window_id": {"type": "string"},
                "app": {"type": "string"},
                "title": {"type": "string"},
                "x": {"type": "integer"},
                "y": {"type": "integer"},
                "w": {"type": "integer"},
                "h": {"type": "integer"},
                "command": {"oneOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}]},
                "wait_app": {"type": "string"},
                "wait_ms": {"type": "integer", "default": 500},
                "timeout_ms": {"type": "integer", "default": 4000},
            },
        },
    },
    {
        "name": "desktop_background",
        "description": (
            "Manage zero-touch background computer use: Sway/Wayland hybrid window-attach (ext-image-copy-capture-v1 + "
            "ext-transient-seat-v1 + HEADLESS live swap-back proxy tab), X11 window-attach, or isolated Xvfb on Linux; "
            "child-HWND PrintWindow + PostMessageW on Windows; or occluded CGWindowList + AXPress / "
            "CGEventPostToPid on macOS without moving your mouse or stealing focus."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["status", "start", "attach", "launch", "stop"], "default": "status"},
                "width": {"type": "integer", "default": 1920},
                "height": {"type": "integer", "default": 1080},
                "command": {"oneOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}]},
                "window_id": {"type": "string"},
                "app": {"type": "string"},
                "title": {"type": "string"},
                "wait_app": {"type": "string"},
                "wait_ms": {"type": "integer", "default": 500},
                "timeout_ms": {"type": "integer", "default": 4000},
            },
        },
    },
    {
        "name": "desktop_clipboard",
        "description": "Read, write, or clear the system clipboard (Klipper/wl-clipboard/xclip on Linux, Win32 CF_UNICODETEXT on Windows, pbcopy/pbpaste on macOS). Rejects embedded NUL bytes and writes exceeding COMPUTER_USE_MAX_CLIPBOARD_BYTES (default 4 MiB); truncates reads beyond max_chars with metadata.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["get", "set", "clear"], "default": "get"},
                "text": {"type": "string"},
                "max_chars": {"type": "integer", "default": 200000},
            },
        },
    },
    {
        "name": "desktop_status",
        "description": "Report OS, active backends (capture, input, windows, clipboard, a11y, ocr, cursor_overlay, background), keyboard_layout, ocr_tessdata_fast, and screen geometry.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


class MCPServer:
    """Newline-delimited JSON-RPC 2.0 MCP server (serialized on main thread for GLib/DBus/COM safety)."""

    def __init__(self, engine: DesktopEngine | None = None):
        self.engine = engine or DesktopEngine()
        self.handlers = {
            "desktop_observe": self.engine.tool_observe,
            "desktop_act": self.engine.tool_act,
            "desktop_screenshot": self.engine.tool_screenshot,
            "desktop_windows": self.engine.tool_windows,
            "desktop_background": self.engine.tool_background,
            "desktop_clipboard": self.engine.tool_clipboard,
            "desktop_status": self.engine.tool_status,
        }

    def handle_request(self, req: Any) -> dict[str, Any] | None:
        if not isinstance(req, dict):
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request: expected JSON object"}}
        method = req.get("method")
        req_id = req.get("id")
        if not isinstance(method, str) or not method:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32600, "message": "Invalid Request: missing or invalid method"},
            }
        raw_params = req.get("params")
        if raw_params is not None and not isinstance(raw_params, dict):
            if req_id is None and method.startswith("notifications/"):
                return None
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": "Invalid params: expected JSON object"},
            }
        params: dict[str, Any] = raw_params or {}

        if method == "notifications/initialized":
            return None
        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}
        if method == "initialize":
            client_ver = params.get("protocolVersion") or PROTOCOL_VERSION
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": client_ver,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                    "instructions": SERVER_INSTRUCTIONS,
                },
            }
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
        if method == "tools/call":
            name = params.get("name")
            if not isinstance(name, str) or not name:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": "Invalid params: 'name' must be a non-empty string"},
                }
            raw_arguments = params.get("arguments")
            if raw_arguments is not None and not isinstance(raw_arguments, dict):
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": "Invalid params: 'arguments' must be a JSON object"},
                }
            arguments: dict[str, Any] = raw_arguments or {}
            handler = self.handlers.get(name)
            if not handler:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Unknown tool: {name}"},
                }
            t0 = time.perf_counter()
            self.engine._begin_tool_audit_scope()
            try:
                content = handler(arguments)
                if not self.engine._consume_tool_audited():
                    self.engine.audit(name, arguments, True, (time.perf_counter() - t0) * 1000.0)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": content, "isError": False},
                }
            except Exception as exc:
                if not getattr(exc, "_audited", False) and not self.engine._consume_tool_audited():
                    self.engine.audit(name, arguments, False, (time.perf_counter() - t0) * 1000.0, str(exc))
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"Error: {exc}"}],
                        "isError": True,
                    },
                }

        if req_id is None:
            return None
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    @staticmethod
    def _script_mtimes() -> dict[str, int]:
        out: dict[str, int] = {}
        try:
            for entry in os.scandir(_SCRIPT_DIR):
                if entry.name.endswith(".py"):
                    out[entry.name] = entry.stat().st_mtime_ns
        except OSError:
            pass
        return out

    def _maybe_hot_reload(self, mtimes: dict[str, int]) -> tuple["MCPServer", dict[str, int]]:
        """Reload scripts in-process if updated on disk so plugin upgrades apply without restarting the host."""
        cur = self._script_mtimes()
        if not cur or cur == mtimes:
            return self, mtimes
        # Pre-validate changed .py files BEFORE shutting down the live engine so transient
        # mid-save syntax errors never kill the running server or advance mtimes.
        changed_files = [name for name, mt in cur.items() if mtimes.get(name) != mt]
        for name in changed_files:
            path = os.path.join(_SCRIPT_DIR, name)
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    src = fh.read()
                compile(src, path, "exec")
            except Exception:
                return self, mtimes
        try:
            self.engine.shutdown()
            import importlib.util

            for mod_name in (
                "policy", "doctor", "trace_stats", "capture", "fast_ocr", "cursor_overlay", "windows", "a11y",
                "clipboard", "uinput_driver", "win32_backend", "macos_backend", "linux_bg",
            ):
                if mod_name in sys.modules:
                    importlib.reload(sys.modules[mod_name])
            spec = importlib.util.spec_from_file_location("computer_use_mcp_live", os.path.abspath(__file__))
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                return mod.MCPServer(), cur
        except Exception:
            pass
        return self, mtimes

    def serve_stdio(self) -> None:
        try:
            sys.stdin.reconfigure(encoding="utf-8")
            sys.stdout.reconfigure(encoding="utf-8", newline="\n")
        except Exception:
            pass
        hot_reload = os.environ.get("COMPUTER_USE_HOT_RELOAD", "1").strip().lower() not in ("0", "false", "off")
        mtimes = self._script_mtimes() if hot_reload else {}
        active_srv: MCPServer = self
        active_srv.engine.ocr.prewarm()
        if hasattr(active_srv.engine.input, "prewarm"):
            active_srv.engine.input.prewarm()
        try:
            for line in sys.stdin:
                line = line.strip()
                if not line:
                    continue
                try:
                    req = json.loads(line)
                except json.JSONDecodeError as exc:
                    sys.stdout.write(
                        json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}})
                        + "\n"
                    )
                    sys.stdout.flush()
                    continue
                if hot_reload and isinstance(req, dict) and req.get("method") in ("tools/call", "tools/list"):
                    prev_srv = active_srv
                    active_srv, mtimes = active_srv._maybe_hot_reload(mtimes)
                    if active_srv is not prev_srv:
                        active_srv.engine.ocr.prewarm()
                        if hasattr(active_srv.engine.input, "prewarm"):
                            active_srv.engine.input.prewarm()
                try:
                    resp = active_srv.handle_request(req)
                except Exception as exc:
                    req_id = req.get("id") if isinstance(req, dict) else None
                    resp = {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32603, "message": f"Internal error: {exc}"},
                    }
                if resp is not None:
                    sys.stdout.write(json.dumps(resp, separators=(",", ":")) + "\n")
                    sys.stdout.flush()
        finally:
            active_srv.engine.shutdown()


# ---------------------------------------------------------------------------
# Non-destructive --selftest, --bench, and --demo-cursor CLI helpers
# ---------------------------------------------------------------------------


def run_selftest(server: MCPServer, *, as_json: bool = False) -> int:
    failures: list[str] = []
    checks: list[dict[str, Any]] = []
    backends: dict[str, Any] = {}

    def check(label: str, cond: bool, detail: str = "") -> None:
        status = "pass" if cond else "fail"
        checks.append({"name": label, "status": status, "ok": bool(cond), "detail": detail})
        if not as_json:
            tag = "PASS" if cond else "FAIL"
            print(f"  [{tag}] {label}" + (f": {detail}" if detail else ""))
        if not cond:
            failures.append(label)

    def skip(label: str, detail: str = "") -> None:
        checks.append({"name": label, "status": "skip", "ok": True, "detail": detail})
        if not as_json:
            print(f"  [SKIP] {label}" + (f": {detail}" if detail else ""))

    if not as_json:
        print(f"Running {SERVER_NAME} v{SERVER_VERSION} non-destructive selftest ({sys.platform})...")

    r_init = server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": PROTOCOL_VERSION}})
    srv_info = (r_init or {}).get("result", {}).get("serverInfo", {})
    check(
        "MCP initialize",
        bool(srv_info.get("name") == SERVER_NAME and srv_info.get("version") == SERVER_VERSION),
        f"{srv_info.get('name')} {srv_info.get('version')}",
    )

    r_ping = server.handle_request({"jsonrpc": "2.0", "id": 2, "method": "ping"})
    check("MCP ping", bool(r_ping and r_ping.get("result") == {}))

    r_list = server.handle_request({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
    tools = (r_list or {}).get("result", {}).get("tools", [])
    check("MCP tools/list", len(tools) == 7, f"{len(tools)} tools")

    r_stat = server.handle_request({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "desktop_status", "arguments": {}}})
    st_ok = not r_stat["result"]["isError"]
    if st_ok:
        st_json = json.loads(r_stat["result"]["content"][0]["text"])
        backends = st_json.get("backends", {})
        check("desktop_status", True, json.dumps(backends))
    else:
        check("desktop_status", False, r_stat["result"]["content"][0]["text"])

    r_bg = server.handle_request({
        "jsonrpc": "2.0", "id": 5, "method": "tools/call",
        "params": {"name": "desktop_background", "arguments": {"action": "status"}},
    })
    bg_ok = not r_bg["result"]["isError"]
    bg_detail = ""
    if bg_ok:
        bg_json = json.loads(r_bg["result"]["content"][0]["text"])
        bg_ok = isinstance(bg_json, dict) and "active" in bg_json and "backend" in bg_json
        bg_detail = f"backend={bg_json.get('backend')} active={bg_json.get('active')}"
    else:
        bg_detail = r_bg["result"]["content"][0]["text"]
    check("desktop_background(status)", bg_ok, bg_detail)

    r_win = server.handle_request({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "desktop_windows", "arguments": {"action": "list"}}})
    check("desktop_windows(list)", not r_win["result"]["isError"], r_win["result"]["content"][0]["text"].splitlines()[0])

    if server.engine.clipboard.backend != "unavailable":
        r_clip = server.handle_request({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "desktop_clipboard", "arguments": {"action": "get"}}})
        check("desktop_clipboard(get)", not r_clip["result"]["isError"], f"backend={server.engine.clipboard.backend}")
    else:
        skip("desktop_clipboard(get)", "backend=unavailable")

    if server.engine.capture.backend != "unavailable":
        run_live_ss = True
        skip_reason = ""
        if sys.platform == "darwin":
            try:
                from macos_backend import _MacFrameworks
                fw = _MacFrameworks.get()
                run_live_ss = bool(fw.screen_recording_granted() and int(fw.cg.CGMainDisplayID()) != 0)
            except Exception:
                run_live_ss = False
            if not run_live_ss:
                skip_reason = "macOS Screen Recording permission not granted or headless display"
        elif sys.platform.startswith("linux"):
            if not (os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY")) and not server.engine.capture.backend.startswith("kwin-screenshot2"):
                run_live_ss = False
                skip_reason = "headless Linux session (no DISPLAY or WAYLAND_DISPLAY)"
        if run_live_ss:
            vx, vy, vw, vh = server.engine._virtual_bounds()
            r_ss = server.handle_request({
                "jsonrpc": "2.0", "id": 8, "method": "tools/call",
                "params": {"name": "desktop_screenshot", "arguments": {"scope": "area", "area": [vx, vy, min(400, vw), min(300, vh)], "grid": True}},
            })
            ok_ss = (not r_ss["result"]["isError"]) and len(r_ss["result"]["content"]) == 2 and r_ss["result"]["content"][1]["type"] == "image"
            check("desktop_screenshot(area+grid)", ok_ss, r_ss["result"]["content"][0]["text"])
        else:
            import numpy as np
            skip("desktop_screenshot(live)", skip_reason)
            syn = Frame(rgba=np.full((120, 200, 4), 120, dtype=np.uint8), origin_x=0, origin_y=0, width=200, height=120, scale=1.0, backend="synthetic", capture_ms=0.1)
            enc = server.engine.capture.encode(syn, max_width=160, fmt="jpeg", quality=75, grid=True)
            check("desktop_screenshot(synthetic encode+grid)", enc["bytes"] > 200, f"{enc['image_w']}x{enc['image_h']} {enc['bytes']} B")
    else:
        skip("desktop_screenshot(live)", "capture backend unavailable")

    r_obs = server.handle_request({
        "jsonrpc": "2.0", "id": 9, "method": "tools/call",
        "params": {"name": "desktop_observe", "arguments": {"mode": "hybrid", "screenshot": False}},
    })
    check("desktop_observe(hybrid)", not r_obs["result"]["isError"], r_obs["result"]["content"][0]["text"].splitlines()[0])

    if as_json:
        report = {
            "server": SERVER_NAME,
            "version": SERVER_VERSION,
            "platform": sys.platform,
            "ok": len(failures) == 0,
            "passed": sum(1 for c in checks if c["status"] == "pass"),
            "failed": len(failures),
            "skipped": sum(1 for c in checks if c["status"] == "skip"),
            "checks": checks,
            "backends": backends,
        }
        print(json.dumps(report, indent=2))
    else:
        print(f"Selftest result: {'ALL PASSED' if not failures else f'{len(failures)} FAILED: {failures}'}")
    return 0 if not failures else 1


def run_bench(server: MCPServer, runs: int = 5, *, as_json: bool = False) -> int:
    eng = server.engine
    results: list[dict[str, Any]] = []
    if not as_json:
        print(f"\nBenchmarking computer-use v{SERVER_VERSION} backends (median of {runs} runs)...")

    def bench(name: str, fn, *, before_each=None) -> None:
        times: list[float] = []
        if before_each is not None:
            before_each()
        res = fn()  # warmup
        for _ in range(runs):
            if before_each is not None:
                before_each()
            t0 = time.perf_counter()
            res = fn()
            times.append((time.perf_counter() - t0) * 1000.0)
        med = round(statistics.median(times), 2)
        mn = round(min(times), 2)
        mx = round(max(times), 2)
        detail = res if isinstance(res, str) else ""
        results.append({
            "name": name,
            "median_ms": med,
            "min_ms": mn,
            "max_ms": mx,
            "runs": runs,
            "detail": detail,
        })
        if not as_json:
            extra = f"  ({detail})" if detail else ""
            print(f"  {name:<42} median={med:6.2f} ms   min={mn:6.2f} ms{extra}")

    bench(f"windows.state [{eng.windows.backend}]", lambda: f"{len(eng.windows.state()['windows'])} windows")
    if eng.clipboard.backend != "unavailable":
        bench(f"clipboard.get [{eng.clipboard.backend}]", lambda: f"{len(eng.clipboard.get_text())} chars")
    if eng.capture.backend != "unavailable":
        f_full: list[Frame] = []
        vx, vy, vw, vh = eng._virtual_bounds()

        def cap_full():
            f = eng.capture.capture(scope="screen", include_cursor=True)
            f_full[:] = [f]
            return f"{f.width}x{f.height}"

        bench(f"capture full screen [{eng.capture.backend}]", cap_full)
        bench("capture 400x300 area", lambda: (lambda f: f"{f.width}x{f.height}")(eng.capture.capture(scope="area", area=(vx, vy, min(400, vw), min(300, vh)))))
        bench("encode 896w JPEG q=62", lambda: f"{eng.capture.encode(f_full[0], max_width=896, quality=62)['bytes']//1024} KB")
        bench("encode 896w JPEG + grid + cursor", lambda: f"{eng.capture.encode(f_full[0], max_width=896, quality=62, grid=True, cursor=(vx + 400, vy + 300))['bytes']//1024} KB")
        f2 = eng.capture.capture(scope="screen", include_cursor=True)
        bench("numpy diff_frames", lambda: f"changed={eng.capture.diff_frames(f_full[0], f2)['changed_pct']}%")
        if eng.ocr.available:
            clear_ocr = getattr(eng.ocr, "clear_cache", None)
            bench(
                "fast_ocr scan_frame (uncached)",
                lambda: f"{len(eng.ocr.scan_frame(f_full[0]))} words",
                before_each=clear_ocr,
            )
            bench("fast_ocr scan_frame (cached)", lambda: f"{len(eng.ocr.scan_frame(f_full[0]))} words")
    if eng.a11y.available:
        st = eng.windows.state()
        aw = st.get("active")
        bench(
            "a11y.snapshot (active window)",
            lambda: f"{len(eng._a11y_snapshot(aw, diff=False)['elements'])} refs",
        )
    if as_json:
        report = {
            "server": SERVER_NAME,
            "version": SERVER_VERSION,
            "platform": sys.platform,
            "runs": runs,
            "ok": True,
            "keyboard_layout": getattr(eng.input, "layout", None),
            "ocr_tessdata_fast": bool(getattr(eng.ocr, "tessdata_fast", getattr(eng.ocr, "_tessdata_fast", False))),
            "backends": {
                "capture": eng.capture.backend,
                "input": eng.input.backend,
                "windows": eng.windows.backend,
                "clipboard": eng.clipboard.backend,
                "a11y": "available" if eng.a11y.available else "unavailable",
                "ocr": getattr(eng.ocr, "backend_name", "libtesseract-parallel" if eng.ocr.available else "unavailable"),
                "cursor_overlay": eng.overlay.backend,
            },
            "benchmarks": results,
        }
        print(json.dumps(report, indent=2))
    return 0


def run_demo_cursor(server: MCPServer) -> int:
    eng = server.engine
    vx, vy, vw, vh = eng._virtual_bounds()
    pts = [
        (vx + int(vw * 0.30), vy + int(vh * 0.35)),
        (vx + int(vw * 0.65), vy + int(vh * 0.45)),
        (vx + int(vw * 0.48), vy + int(vh * 0.62)),
    ]
    print(f"Demonstrating smooth custom AI cursor overlay across {len(pts)} points (non-destructive)...")
    eng._ai_cursor_pos = (float(pts[0][0] - 120), float(pts[0][1] - 80))
    for i, (px, py) in enumerate(pts):
        eng._glide_ai_cursor(px, py, label="AI", smooth=True, duration_ms=160, move_os_cursor=False)
        time.sleep(0.17)
        eng.overlay.show_click(px, py, button="right" if i == 1 else "left", double=(i == 2))
        time.sleep(0.32)
    time.sleep(0.35)
    print(f"Overlay backend: {eng.overlay.backend}")
    return 0


def run_replay_dry_run(path: str, *, as_json: bool = False) -> int:
    """Validate a recorded JSONL action trace file and emit summary metrics without executing actions."""
    report = validate_trace_file(path)
    if as_json:
        print(json.dumps(report, indent=2))
    else:
        status = "VALID" if report["ok"] else "INVALID"
        print(f"Trace replay dry-run [{status}]: {report['path']}")
        print(
            f"  records={report['records']} steps={report['total_steps']} "
            f"(ok={report['ok_steps']} failed={report['failed_steps']} "
            f"error_rate={report['error_rate'] * 100:.1f}%) "
            f"total_elapsed_ms={report['total_elapsed_ms']:.2f}"
        )
        if report["ops"]:
            op_str = ", ".join(f"{k}={v}" for k, v in report["ops"].items())
            print(f"  ops: {op_str}")
        if report["errors"]:
            for err in report["errors"]:
                print(f"  ERROR: {err}", file=sys.stderr)
    return 0 if report["ok"] else 1


_MAX_VALIDATE_STEPS_BYTES = 4 * 1024 * 1024  # 4 MiB


def validate_steps_source(
    source: str,
    *,
    max_bytes: int = _MAX_VALIDATE_STEPS_BYTES,
    policy: AppPolicy | None = None,
    env: dict[str, str] | None = None,
    stdin_stream: Any = None,
) -> tuple[dict[str, Any], int]:
    """Read a JSON step runbook (file path or '-' for stdin), validate schema + active app policy, and return (report, exit_code)."""
    active_policy = policy if policy is not None else AppPolicy.from_env(env=env)
    src_label = "<stdin>" if source == "-" else source

    def _make_report(
        *,
        valid: bool,
        background: bool = False,
        step_count: int = 0,
        expanded_steps: int = 0,
        ops_summary: dict[str, int] | None = None,
        errors: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        return {
            "valid": valid,
            "source": src_label,
            "background": background,
            "step_count": step_count,
            "expanded_steps": expanded_steps,
            "policy_active": active_policy.active,
            "policy_mode": active_policy.mode,
            "ops_summary": dict(sorted((ops_summary or {}).items())),
            "errors": list(errors or []),
        }

    # 1. Read bounded UTF-8 text from stdin or regular file
    try:
        if source == "-":
            stream = sys.stdin if stdin_stream is None else stdin_stream
            buf = getattr(stream, "buffer", None)
            if buf is not None:
                raw_bytes = buf.read(max_bytes + 1)
            else:
                raw_txt = stream.read(max_bytes + 1)
                raw_bytes = raw_txt.encode("utf-8") if isinstance(raw_txt, str) else bytes(raw_txt)
            if len(raw_bytes) > max_bytes:
                return _make_report(
                    valid=False,
                    errors=[{
                        "step_index": None,
                        "kind": "input",
                        "message": f"Input exceeds maximum allowed size of {max_bytes} bytes",
                    }],
                ), 1
            text = raw_bytes.decode("utf-8")
        else:
            st = os.stat(source)
            if not stat.S_ISREG(st.st_mode):
                return _make_report(
                    valid=False,
                    errors=[{
                        "step_index": None,
                        "kind": "input",
                        "message": f"Steps path is not a regular file: {source}",
                    }],
                ), 1
            if st.st_size > max_bytes:
                return _make_report(
                    valid=False,
                    errors=[{
                        "step_index": None,
                        "kind": "input",
                        "message": f"Steps file exceeds maximum allowed size of {max_bytes} bytes ({st.st_size} bytes)",
                    }],
                ), 1
            with open(source, "rb") as fh:
                raw_bytes = fh.read(max_bytes + 1)
            if len(raw_bytes) > max_bytes:
                return _make_report(
                    valid=False,
                    errors=[{
                        "step_index": None,
                        "kind": "input",
                        "message": f"Steps file exceeds maximum allowed size of {max_bytes} bytes",
                    }],
                ), 1
            text = raw_bytes.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return _make_report(
            valid=False,
            errors=[{
                "step_index": None,
                "kind": "input",
                "message": f"Failed to read steps input: {exc}",
            }],
        ), 1

    # 2. Parse JSON
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        return _make_report(
            valid=False,
            errors=[{
                "step_index": None,
                "kind": "json",
                "message": f"Invalid JSON: {exc.msg} (line {exc.lineno}, col {exc.colno})",
            }],
        ), 1

    # 3. Extract step list + optional background flag
    background = False
    if isinstance(payload, list):
        raw_steps = payload
    elif isinstance(payload, dict):
        raw_bg = payload.get("background")
        if raw_bg is not None and not isinstance(raw_bg, bool):
            return _make_report(
                valid=False,
                errors=[{
                    "step_index": None,
                    "kind": "schema",
                    "message": f"'background' must be a boolean, got {type(raw_bg).__name__}",
                }],
            ), 2
        background = bool(raw_bg) if raw_bg is not None else False
        raw_steps = payload.get("steps")
        if not isinstance(raw_steps, list):
            return _make_report(
                valid=False,
                background=background,
                errors=[{
                    "step_index": None,
                    "kind": "schema",
                    "message": "Top-level object must contain a 'steps' list",
                }],
            ), 2
    else:
        return _make_report(
            valid=False,
            errors=[{
                "step_index": None,
                "kind": "schema",
                "message": f"Expected JSON array of steps or object with 'steps' list, got {type(payload).__name__}",
            }],
        ), 2

    if not raw_steps:
        return _make_report(
            valid=False,
            background=background,
            step_count=0,
            errors=[{
                "step_index": None,
                "kind": "schema",
                "message": "'steps' must be a non-empty list",
            }],
        ), 2

    # 4. Validate every step independently so all schema & policy errors are surfaced together
    ops_summary: dict[str, int] = {}
    errors: list[dict[str, Any]] = []
    expanded_total = 0

    for idx, step in enumerate(raw_steps):
        op_name = ""
        if isinstance(step, dict):
            raw_op = step.get("op") if step.get("op") is not None else step.get("action")
            if isinstance(raw_op, str) and raw_op.strip():
                op_name = raw_op.strip().lower()
                ops_summary[op_name] = ops_summary.get(op_name, 0) + 1
        try:
            one_plan = validate_act_steps([step], background=background, policy=active_policy)
            expanded_total += int(one_plan.get("expanded_steps", 1))
        except StepValidationError as exc:
            kind = "policy" if exc.policy_violation is not None else "schema"
            msg = str(exc)
            if msg.startswith("step[0]"):
                msg = f"step[{idx}]" + msg[len("step[0]"):]
            err_entry: dict[str, Any] = {
                "step_index": idx,
                "kind": kind,
                "message": msg,
            }
            if op_name or exc.op:
                err_entry["op"] = op_name or exc.op
            if exc.policy_violation is not None:
                err_entry["policy_mode"] = exc.policy_violation.mode
                err_entry["policy_rule"] = exc.policy_violation.rule
            errors.append(err_entry)
        except ValueError as exc:
            errors.append({
                "step_index": idx,
                "kind": "schema",
                "message": f"step[{idx}]: {exc}",
            })

    # 5. Enforce batch-wide limits (e.g. combined expanded step cap across repeat blocks)
    if not errors:
        try:
            full_plan = validate_act_steps(raw_steps, background=background, policy=active_policy)
            expanded_total = int(full_plan.get("expanded_steps", expanded_total))
        except StepValidationError as exc:
            errors.append({
                "step_index": exc.step_index,
                "kind": "policy" if exc.policy_violation is not None else "schema",
                "message": str(exc),
            })

    valid = len(errors) == 0
    return _make_report(
        valid=valid,
        background=background,
        step_count=len(raw_steps),
        expanded_steps=expanded_total,
        ops_summary=ops_summary,
        errors=errors,
    ), (0 if valid else 2)


def format_validate_steps_text(report: dict[str, Any]) -> str:
    """Format a validate_steps_source report into concise human-readable lines."""
    status = "VALID" if report.get("valid") else "INVALID"
    mode_tag = "background" if report.get("background") else "foreground"
    lines = [
        f"Validate steps [{status}]: {report.get('source')} "
        f"(mode={mode_tag} steps={report.get('step_count', 0)} "
        f"expanded={report.get('expanded_steps', 0)} "
        f"policy={report.get('policy_mode', 'permissive')})"
    ]
    if report.get("ops_summary"):
        lines.append("  ops: " + ", ".join(f"{k}={v}" for k, v in report["ops_summary"].items()))
    for err in report.get("errors", []):
        idx_tag = f"step[{err['step_index']}]" if err.get("step_index") is not None else "input"
        lines.append(f"  ERROR [{err.get('kind')}] {idx_tag}: {err.get('message')}")
    return "\n".join(lines)


def run_validate_steps(source: str, *, as_json: bool = False) -> int:
    """Validate a JSON step runbook from path or stdin '-', print text or JSON, and return 0, 1, or 2."""
    report, rc = validate_steps_source(source)
    if as_json:
        print(json.dumps(report, indent=2))
    else:
        print(format_validate_steps_text(report))
        if rc == 1 and report["errors"]:
            for err in report["errors"]:
                print(f"Error: {err['message']}", file=sys.stderr)
    return rc


def export_steps_from_trace(
    trace_path: str,
    *,
    max_bytes: int = MAX_EXPORT_TRACE_BYTES,
) -> tuple[dict[str, Any], int]:
    """Extract, clean, and validate a replayable desktop_act workflow from a JSONL trace file."""
    extracted = extract_steps_from_trace(trace_path, max_bytes=max_bytes)
    if not extracted.get("ok"):
        return {
            "ok": False,
            "trace_path": trace_path,
            "errors": list(extracted.get("errors") or ["Failed to extract steps from trace"]),
        }, 1

    steps = extracted["steps"]
    export_bg = bool(extracted.get("background", False))
    try:
        plan = validate_act_steps(steps, background=export_bg, policy=AppPolicy())
    except (StepValidationError, ValueError) as exc:
        return {
            "ok": False,
            "trace_path": trace_path,
            "errors": [f"Exported steps failed validation: {exc}"],
        }, 1

    workflow: dict[str, Any] = {"steps": steps}
    if export_bg:
        workflow = {"background": True, "steps": steps}
    return {
        "ok": True,
        "trace_path": trace_path,
        "background": export_bg,
        "step_count": len(steps),
        "expanded_steps": int(plan.get("expanded_steps", len(steps))),
        "workflow": workflow,
        "errors": [],
    }, 0


def run_export_steps(
    trace_path: str,
    *,
    out_path: str | None = None,
    as_json: bool = False,
) -> int:
    """Export clean replayable JSON workflow from a trace file to --out (atomic) or stdout (exit 0 or 1)."""
    result, rc = export_steps_from_trace(trace_path)
    if rc != 0:
        if as_json:
            print(json.dumps(result, indent=2))
        else:
            for err in result.get("errors", []):
                print(f"Error: {err}", file=sys.stderr)
        return 1

    workflow = result["workflow"]
    if out_path is not None:
        try:
            write_json_atomic(out_path, workflow)
        except OSError as exc:
            err_msg = f"Failed to write exported steps to {out_path}: {exc}"
            if as_json:
                print(json.dumps({"ok": False, "trace_path": trace_path, "out_path": out_path, "errors": [err_msg]}, indent=2))
            else:
                print(f"Error: {err_msg}", file=sys.stderr)
            return 1
        if as_json:
            print(json.dumps({
                "ok": True,
                "trace_path": trace_path,
                "out_path": out_path,
                "background": result["background"],
                "step_count": result["step_count"],
                "expanded_steps": result["expanded_steps"],
            }, indent=2))
        else:
            print(f"Exported {result['step_count']} step(s) from {trace_path} to {out_path}")
        return 0

    print(json.dumps(workflow, indent=2))
    return 0


def export_mcp_schema() -> dict[str, Any]:
    """Return the machine-readable MCP server and tool schema payload matching tools/list."""
    return {
        "server": SERVER_NAME,
        "version": SERVER_VERSION,
        "protocol_version": PROTOCOL_VERSION,
        "tool_count": len(TOOLS),
        "tools": copy.deepcopy(TOOLS),
    }


def run_schema() -> int:
    """Print the MCP tool schema JSON non-destructively without initializing desktop backends."""
    print(json.dumps(export_mcp_schema(), indent=2))
    return 0


VALID_CONFIG_CLIENTS = (
    "gemini",
    "claude",
    "claude-desktop",
    "codex",
    "cursor",
    "windsurf",
    "cline",
    "antigravity",
)


def build_client_config(
    client: str,
    *,
    python_exe: str | None = None,
    server_script: str | None = None,
    launcher_path: str | None = None,
    platform_name: str | None = None,
) -> dict[str, Any]:
    """Build client-specific MCP registration command and JSON config snippet."""
    key = str(client).strip().lower()
    if key not in VALID_CONFIG_CLIENTS:
        raise ValueError(f"Unsupported client: {client!r} (choose from {', '.join(VALID_CONFIG_CLIENTS)})")
    plat = platform_name or sys.platform
    py_bin = python_exe or sys.executable
    script = server_script or os.path.abspath(__file__)
    if launcher_path:
        launcher = launcher_path
    elif plat == "win32":
        launcher = r"%USERPROFILE%\.local\bin\computer-use-mcp.cmd"
    else:
        launcher = "~/.local/bin/computer-use-mcp"

    mcp_entry = {
        "command": py_bin,
        "args": [script],
        "env": {"OMP_THREAD_LIMIT": "1"},
    }
    config_json: dict[str, Any] = {"mcpServers": {SERVER_NAME: mcp_entry}}

    cli_command: str | None = None
    config_path: str
    notes: str
    if key == "gemini":
        cli_command = f"gemini mcp add -s user {SERVER_NAME} {launcher}"
        config_path = r"%USERPROFILE%\.gemini\settings.json" if plat == "win32" else "~/.gemini/settings.json"
        notes = f"Registers computer-use globally in Gemini CLI ({config_path})."
    elif key == "claude":
        cli_command = f"claude mcp add {SERVER_NAME} -- {launcher}"
        config_path = r"%USERPROFILE%\.claude.json" if plat == "win32" else "~/.claude.json"
        notes = "Registers computer-use in Claude Code via stdio."
    elif key == "claude-desktop":
        if plat == "darwin":
            config_path = "~/Library/Application Support/Claude/claude_desktop_config.json"
        elif plat == "win32":
            config_path = r"%APPDATA%\Claude\claude_desktop_config.json"
        else:
            config_path = "~/.config/Claude/claude_desktop_config.json"
        notes = f"Merge the mcpServers entry into {config_path} and restart Claude Desktop."
    elif key == "codex":
        cli_command = f"codex mcp add {SERVER_NAME} -- {launcher}"
        config_path = r"%USERPROFILE%\.codex\config.toml" if plat == "win32" else "~/.codex/config.toml"
        notes = "Registers computer-use in Codex CLI via stdio."
    elif key == "cursor":
        config_path = r"%USERPROFILE%\.cursor\mcp.json" if plat == "win32" else "~/.cursor/mcp.json"
        notes = f"Add the mcpServers entry to {config_path} (or .cursor/mcp.json per project)."
    elif key == "windsurf":
        config_path = r"%USERPROFILE%\.codeium\windsurf\mcp_config.json" if plat == "win32" else "~/.codeium/windsurf/mcp_config.json"
        notes = f"Add the mcpServers entry to {config_path} and reload Windsurf MCP servers."
    elif key == "cline":
        if plat == "darwin":
            config_path = "~/Library/Application Support/Code/User/globalStorage/saoudrizwan.claude-dev/settings/cline_mcp_settings.json"
        elif plat == "win32":
            config_path = r"%APPDATA%\Code\User\globalStorage\saoudrizwan.claude-dev\settings\cline_mcp_settings.json"
        else:
            config_path = "~/.config/Code/User/globalStorage/saoudrizwan.claude-dev/settings/cline_mcp_settings.json"
        notes = f"Add the mcpServers entry to {config_path} and refresh MCP servers in Cline."
    else:
        config_path = (
            r"%USERPROFILE%\.gemini\config\plugins\computer-use\mcp_config.json"
            if plat == "win32"
            else "~/.gemini/config/plugins/computer-use/mcp_config.json"
        )
        notes = "Run ./install.sh (or install.ps1 on Windows) and restart Antigravity."

    return {
        "client": key,
        "server": SERVER_NAME,
        "version": SERVER_VERSION,
        "cli_command": cli_command,
        "config_path": config_path,
        "config": config_json,
        "notes": notes,
    }


def build_all_client_configs(
    *,
    python_exe: str | None = None,
    server_script: str | None = None,
    launcher_path: str | None = None,
    platform_name: str | None = None,
) -> dict[str, Any]:
    """Build MCP registration configs for every supported client."""
    return {
        "server": SERVER_NAME,
        "version": SERVER_VERSION,
        "platform": platform_name or sys.platform,
        "clients": [
            build_client_config(
                client,
                python_exe=python_exe,
                server_script=server_script,
                launcher_path=launcher_path,
                platform_name=platform_name,
            )
            for client in VALID_CONFIG_CLIENTS
        ],
    }


def format_client_config_text(payload: dict[str, Any]) -> str:
    """Format build_client_config() output as a concise terminal setup block."""
    lines = [
        f"Client: {payload['client']} ({payload['server']} {payload['version']})",
        f"Config path: {payload['config_path']}",
    ]
    if payload.get("cli_command"):
        lines.append(f"CLI command: {payload['cli_command']}")
    lines.append("")
    lines.append(json.dumps(payload["config"], indent=2))
    lines.append("")
    lines.append(payload["notes"])
    return "\n".join(lines)


def format_all_client_configs_text(payload: dict[str, Any]) -> str:
    """Format build_all_client_configs() output for terminal display."""
    blocks = [format_client_config_text(item) for item in payload["clients"]]
    return "\n\n---\n\n".join(blocks)


def run_print_config(
    client: str,
    *,
    as_json: bool = False,
    python_exe: str | None = None,
    server_script: str | None = None,
    launcher_path: str | None = None,
    platform_name: str | None = None,
) -> int:
    """Print ready-to-use MCP client registration config without booting desktop backends."""
    key = str(client).strip().lower()
    if key == "all":
        payload = build_all_client_configs(
            python_exe=python_exe,
            server_script=server_script,
            launcher_path=launcher_path,
            platform_name=platform_name,
        )
        if as_json:
            print(json.dumps(payload, indent=2))
        else:
            print(format_all_client_configs_text(payload))
        return 0
    payload = build_client_config(
        client,
        python_exe=python_exe,
        server_script=server_script,
        launcher_path=launcher_path,
        platform_name=platform_name,
    )
    if as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(format_client_config_text(payload))
    return 0


def run_doctor(*, as_json: bool = False, **kwargs: Any) -> int:
    """Run non-destructive host diagnostics and return 0 when core runtime checks pass."""
    return _run_doctor_impl(
        server_name=SERVER_NAME,
        server_version=SERVER_VERSION,
        as_json=as_json,
        **kwargs,
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="computer-use-mcp",
        description="Linux, Windows, and macOS Computer Use MCP server",
    )
    parser.add_argument("-V", "--version", action="version", version=f"{SERVER_NAME} {SERVER_VERSION}")
    parser.add_argument("--selftest", action="store_true", help="Run non-destructive protocol and backend checks")
    parser.add_argument("--doctor", action="store_true", help="Run non-destructive host environment and dependency diagnostics")
    parser.add_argument("--schema", action="store_true", help="Export MCP server and tool JSON Schema matching tools/list")
    parser.add_argument("--print-config", choices=(*VALID_CONFIG_CLIENTS, "all"), default=None, metavar="CLIENT", help="Print ready-to-use MCP registration command and JSON config for gemini, claude, claude-desktop, codex, cursor, windsurf, cline, antigravity, or all")
    parser.add_argument("--check-policy", metavar="TARGET", default=None, help="Evaluate active COMPUTER_USE_ALLOW_APPS/DENY_APPS policy against an app, command, or URL without launching anything (exit 0=allowed, 2=denied)")
    parser.add_argument("--kind", choices=VALID_POLICY_KINDS, default=None, help="Target kind for --check-policy (app, command, or url; auto-detected if omitted)")
    parser.add_argument("--validate-steps", metavar="STEPS_JSON", default=None, help="Preflight-validate a JSON step runbook (file path or '-' for stdin) against schema and active app policy (exit 0=valid, 2=invalid, 1=read/JSON error)")
    parser.add_argument("--audit-summary", metavar="AUDIT_JSONL", default=None, help="Summarize active and rotated JSONL audit logs with tool/op counts, policy denials, apps/windows touched, timestamp range, and redaction checks")
    parser.add_argument("--export-steps", metavar="TRACE_JSONL", default=None, help="Extract a validated replayable JSON workflow ({steps: [...]}) from a recorded JSONL trace without booting MCPServer")
    parser.add_argument("--filter-trace", metavar="TRACE_JSONL", default=None, help="Filter a JSONL trace file by op/tool, errors, or latency without booting MCPServer")
    parser.add_argument("--op", action="append", default=None, metavar="OP", help="Filter --filter-trace records by op or tool name (repeatable or comma-separated)")
    parser.add_argument("--errors-only", action="store_true", help="Keep only failed/error records in --filter-trace")
    parser.add_argument("--min-ms", type=float, default=None, metavar="MS", help="Keep only records with elapsed_ms >= MS in --filter-trace")
    parser.add_argument("--trace-timeline", metavar="TRACE_JSONL", default=None, help="Render a deterministic waterfall timeline for a JSONL trace (text, html, or json) without booting MCPServer")
    parser.add_argument("--format", choices=VALID_TIMELINE_FORMATS, default=None, help="Output format for --trace-timeline (text, html, or json; default: text)")
    parser.add_argument("--merge-traces", nargs="+", metavar="TRACE_JSONL", default=None, help="Merge two or more JSONL trace files in chronological order without booting MCPServer")
    parser.add_argument("--dedupe", action="store_true", help="Drop exact duplicate (ts, op, step, status, elapsed_ms) records in --merge-traces")
    parser.add_argument("--out", "--output", dest="out", metavar="PATH", default=None, help="Output file path for --export-steps, --filter-trace, --trace-timeline, or --merge-traces (atomic write; defaults to stdout)")
    parser.add_argument("--json", action="store_true", help="Emit structured JSON output for --selftest, --bench, --doctor, --print-config, --check-policy, --validate-steps, --audit-summary, --export-steps, --filter-trace, --trace-timeline, --merge-traces, --replay-dry-run, --trace-stats, or --diff-traces")
    parser.add_argument("--bench", action="store_true", help="Run non-destructive latency benchmarks")
    parser.add_argument("--replay-dry-run", metavar="TRACE_JSONL", default=None, help="Validate a recorded JSONL action trace file without executing actions")
    parser.add_argument("--trace-stats", metavar="TRACE_JSONL", default=None, help="Analyze a JSONL trace file for per-op counts, error rate, p50/p95/max duration_ms, malformed lines, and redaction integrity")
    parser.add_argument("--diff-traces", nargs=2, metavar=("BEFORE_JSONL", "AFTER_JSONL"), default=None, help="Compare two JSONL trace files for failure, latency, and redaction regressions")
    parser.add_argument("--fail-on-regression", action="store_true", help="Exit with code 2 when --diff-traces detects a failure, latency, or redaction regression")
    parser.add_argument("--latency-threshold-pct", type=float, default=None, metavar="PCT", help=f"p95 latency regression threshold percent for --diff-traces (default: {DEFAULT_LATENCY_THRESHOLD_PCT})")
    parser.add_argument("--demo-cursor", action="store_true", help="Preview the smooth custom AI cursor and click ripples (no real clicks)")
    parser.add_argument("--runs", type=int, default=5, help="Iterations per benchmark")
    args = parser.parse_args()

    if args.kind is not None and args.check_policy is None:
        parser.error("--kind requires --check-policy")
    if args.out is not None and args.export_steps is None and args.filter_trace is None and args.trace_timeline is None and args.merge_traces is None:
        parser.error("--out requires --export-steps, --filter-trace, --trace-timeline, or --merge-traces")
    if args.format is not None and args.trace_timeline is None:
        parser.error("--format requires --trace-timeline")
    if args.trace_timeline is not None and args.json and args.format is not None and args.format != "json":
        parser.error("--json conflicts with --format " + args.format)
    if args.merge_traces is not None and len(args.merge_traces) < 2:
        parser.error("--merge-traces requires at least 2 trace files")
    if args.dedupe and args.merge_traces is None:
        parser.error("--dedupe requires --merge-traces")
    if args.op is not None:
        if args.filter_trace is None:
            parser.error("--op requires --filter-trace")
        if not parse_op_filter(args.op):
            parser.error("--op must specify at least one non-empty op or tool name")
    if args.errors_only and args.filter_trace is None:
        parser.error("--errors-only requires --filter-trace")
    if args.min_ms is not None:
        if args.filter_trace is None:
            parser.error("--min-ms requires --filter-trace")
        if not math.isfinite(args.min_ms) or args.min_ms < 0.0:
            parser.error("--min-ms must be a finite number >= 0")
    if args.fail_on_regression and args.diff_traces is None:
        parser.error("--fail-on-regression requires --diff-traces")
    if args.latency_threshold_pct is not None:
        if args.diff_traces is None:
            parser.error("--latency-threshold-pct requires --diff-traces")
        if not math.isfinite(args.latency_threshold_pct) or args.latency_threshold_pct < 0.0:
            parser.error("--latency-threshold-pct must be a finite number >= 0")

    json_modes = sum(
        bool(x)
        for x in (
            args.selftest,
            args.bench,
            args.doctor,
            args.print_config is not None,
            args.check_policy is not None,
            args.validate_steps is not None,
            args.audit_summary is not None,
            args.export_steps is not None,
            args.filter_trace is not None,
            args.trace_timeline is not None,
            args.merge_traces is not None,
            args.replay_dry_run is not None,
            args.trace_stats is not None,
            args.diff_traces is not None,
        )
    )
    if args.json and json_modes == 0 and not args.schema:
        parser.error("--json requires --selftest, --bench, --doctor, --print-config, --check-policy, --validate-steps, --audit-summary, --export-steps, --filter-trace, --trace-timeline, --merge-traces, --replay-dry-run, --trace-stats, or --diff-traces")
    if args.json and (json_modes + (1 if args.schema else 0)) > 1:
        parser.error("--json cannot combine --selftest, --bench, --doctor, --print-config, --check-policy, --validate-steps, --audit-summary, --export-steps, --filter-trace, --trace-timeline, --merge-traces, --replay-dry-run, --trace-stats, and --diff-traces")

    diff_threshold = DEFAULT_LATENCY_THRESHOLD_PCT if args.latency_threshold_pct is None else args.latency_threshold_pct
    timeline_fmt = "json" if (args.json and args.format is None) else (args.format or "text")

    has_fast_cli = (
        args.schema
        or args.doctor
        or args.print_config is not None
        or args.check_policy is not None
        or args.validate_steps is not None
        or args.audit_summary is not None
        or args.export_steps is not None
        or args.filter_trace is not None
        or args.trace_timeline is not None
        or args.merge_traces is not None
        or args.replay_dry_run is not None
        or args.trace_stats is not None
        or args.diff_traces is not None
    )
    if has_fast_cli and not (args.selftest or args.bench or args.demo_cursor):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
        rc = 0
        if args.schema:
            rc |= run_schema()
        if args.doctor:
            rc |= run_doctor(as_json=args.json)
        if args.print_config is not None:
            rc |= run_print_config(args.print_config, as_json=args.json)
        if args.check_policy is not None:
            rc |= run_check_policy(args.check_policy, kind=args.kind, as_json=args.json)
        if args.validate_steps is not None:
            rc |= run_validate_steps(args.validate_steps, as_json=args.json)
        if args.audit_summary is not None:
            rc |= run_audit_summary(args.audit_summary, as_json=args.json)
        if args.export_steps is not None:
            rc |= run_export_steps(args.export_steps, out_path=args.out, as_json=args.json)
        if args.filter_trace is not None:
            rc |= run_filter_trace(
                args.filter_trace,
                ops=args.op,
                errors_only=args.errors_only,
                min_ms=args.min_ms,
                out_path=args.out,
                as_json=args.json,
            )
        if args.trace_timeline is not None:
            rc |= run_trace_timeline(args.trace_timeline, fmt=timeline_fmt, out_path=args.out)
        if args.merge_traces is not None:
            rc |= run_merge_traces(args.merge_traces, dedupe=args.dedupe, out_path=args.out, as_json=args.json)
        if args.replay_dry_run is not None:
            rc |= run_replay_dry_run(args.replay_dry_run, as_json=args.json)
        if args.trace_stats is not None:
            rc |= run_trace_stats(args.trace_stats, as_json=args.json)
        if args.diff_traces is not None:
            rc |= run_diff_traces(
                args.diff_traces[0],
                args.diff_traces[1],
                fail_on_regression=args.fail_on_regression,
                latency_threshold_pct=diff_threshold,
                as_json=args.json,
            )
        sys.exit(rc)

    if args.selftest or args.bench or args.demo_cursor or has_fast_cli:
        # Prevent Windows cp1252 UnicodeEncodeError when printing non-ASCII window titles
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
        rc = 0
        if args.schema:
            rc |= run_schema()
        if args.doctor:
            rc |= run_doctor(as_json=args.json)
        if args.print_config is not None:
            rc |= run_print_config(args.print_config, as_json=args.json)
        if args.check_policy is not None:
            rc |= run_check_policy(args.check_policy, kind=args.kind, as_json=args.json)
        if args.validate_steps is not None:
            rc |= run_validate_steps(args.validate_steps, as_json=args.json)
        if args.audit_summary is not None:
            rc |= run_audit_summary(args.audit_summary, as_json=args.json)
        if args.export_steps is not None:
            rc |= run_export_steps(args.export_steps, out_path=args.out, as_json=args.json)
        if args.filter_trace is not None:
            rc |= run_filter_trace(
                args.filter_trace,
                ops=args.op,
                errors_only=args.errors_only,
                min_ms=args.min_ms,
                out_path=args.out,
                as_json=args.json,
            )
        if args.trace_timeline is not None:
            rc |= run_trace_timeline(args.trace_timeline, fmt=timeline_fmt, out_path=args.out)
        if args.merge_traces is not None:
            rc |= run_merge_traces(args.merge_traces, dedupe=args.dedupe, out_path=args.out, as_json=args.json)
        if args.replay_dry_run is not None:
            rc |= run_replay_dry_run(args.replay_dry_run, as_json=args.json)
        if args.trace_stats is not None:
            rc |= run_trace_stats(args.trace_stats, as_json=args.json)
        if args.diff_traces is not None:
            rc |= run_diff_traces(
                args.diff_traces[0],
                args.diff_traces[1],
                fail_on_regression=args.fail_on_regression,
                latency_threshold_pct=diff_threshold,
                as_json=args.json,
            )
        if args.selftest or args.bench or args.demo_cursor:
            server = MCPServer()
            try:
                if args.selftest:
                    rc |= run_selftest(server, as_json=args.json)
                if args.bench:
                    rc |= run_bench(server, runs=max(1, args.runs), as_json=args.json)
                if args.demo_cursor:
                    rc |= run_demo_cursor(server)
            finally:
                server.engine.shutdown()
        sys.exit(rc)

    server = MCPServer()
    server.serve_stdio()


if __name__ == "__main__":
    main()
