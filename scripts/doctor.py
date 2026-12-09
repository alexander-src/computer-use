"""Non-destructive, dependency-injected host readiness diagnostics (--doctor).

Checks Python runtime and core dependencies, OCR libraries and tessdata,
platform-specific input/capture/accessibility readiness (Linux, macOS, Windows),
and audit/policy configuration status without leaking secrets or mutating host state.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import importlib
import importlib.util
import json
import ntpath
import os
import posixpath
import shutil
import sys
from typing import Any, Callable, Mapping

from policy import AppPolicy

MIN_PYTHON_VERSION = (3, 10)
_AUDIT_DEFAULT_MAX_BYTES = 5 * 1024 * 1024
_AUDIT_DEFAULT_BACKUPS = 3


def _env_int_safe(env: Mapping[str, str], name: str, default: int, *, min_val: int = 0) -> int:
    raw = str(env.get(name, "") or "").strip()
    if not raw:
        return default
    try:
        return max(min_val, int(raw))
    except ValueError:
        return default


def _default_get_module_version(name: str) -> str | None:
    try:
        mod = importlib.import_module(name)
        ver = getattr(mod, "__version__", None)
        return str(ver) if ver else None
    except Exception:
        return None


def _default_check_gi_atspi() -> bool:
    try:
        import gi

        repo = gi.Repository.get_default()
        versions = repo.enumerate_versions("Atspi")
        return bool(versions)
    except Exception:
        return False


def _default_check_macos() -> dict[str, Any]:
    """Read-only macOS Quartz/CoreGraphics and AXUIElement readiness probe."""
    out: dict[str, Any] = {
        "quartz_module": bool(importlib.util.find_spec("Quartz") is not None),
        "coregraphics": False,
        "application_services": False,
        "screen_recording": None,
        "accessibility": None,
    }
    cg_path = "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"
    as_path = "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
    if os.path.exists(cg_path) or ctypes.util.find_library("CoreGraphics"):
        out["coregraphics"] = True
    if os.path.exists(as_path) or ctypes.util.find_library("ApplicationServices"):
        out["application_services"] = True
    try:
        from macos_backend import _MacFrameworks

        fw = _MacFrameworks.get()
        out["coregraphics"] = True
        out["application_services"] = True
        out["screen_recording"] = bool(fw.screen_recording_granted())
        out["accessibility"] = bool(fw.accessibility_granted())
    except Exception:
        pass
    return out


def _default_check_windows() -> dict[str, Any]:
    """Read-only Windows user32 and DPI awareness API readiness probe."""
    out: dict[str, Any] = {
        "user32": False,
        "dpi_v2_api": False,
        "dpi_shcore_api": False,
        "system_dpi": None,
    }
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return out
    try:
        u32 = windll.user32
        if hasattr(u32, "GetSystemMetrics"):
            out["user32"] = True
        if hasattr(u32, "SetProcessDpiAwarenessContext") or hasattr(u32, "GetDpiForSystem"):
            out["dpi_v2_api"] = True
        if hasattr(u32, "GetDpiForSystem"):
            try:
                dpi_val = int(u32.GetDpiForSystem())
                if dpi_val > 0:
                    out["system_dpi"] = dpi_val
            except Exception:
                pass
    except Exception:
        pass
    try:
        shcore = windll.shcore
        if hasattr(shcore, "GetProcessDpiAwareness"):
            out["dpi_shcore_api"] = True
    except Exception:
        pass
    return out


def _find_libtesseract(
    platform_name: str,
    *,
    find_library: Callable[[str], str | None],
    is_file: Callable[[str], bool],
) -> str | None:
    lib = find_library("tesseract")
    if lib:
        return lib
    if platform_name == "win32":
        cands = [
            r"C:\Program Files\Tesseract-OCR\libtesseract-5.dll",
            r"C:\Program Files\Tesseract-OCR\tesseract54.dll",
            r"C:\Program Files\Tesseract-OCR\tesseract53.dll",
        ]
    elif platform_name == "darwin":
        cands = [
            "/opt/homebrew/lib/libtesseract.dylib",
            "/usr/local/lib/libtesseract.dylib",
        ]
    else:
        cands = [
            "/usr/lib/libtesseract.so.5",
            "/usr/lib/x86_64-linux-gnu/libtesseract.so.5",
            "/usr/lib/aarch64-linux-gnu/libtesseract.so.5",
            "/usr/lib64/libtesseract.so.5",
            "/usr/lib/libtesseract.so.4",
            "/usr/lib/x86_64-linux-gnu/libtesseract.so.4",
        ]
    for path in cands:
        if is_file(path):
            return path
    return None


def _find_tessdata(
    platform_name: str,
    env: Mapping[str, str],
    *,
    is_file: Callable[[str], bool],
    plugin_root: str,
) -> tuple[str | None, bool]:
    """Return (tessdata_dir_or_none, is_fast_dir)."""
    path_mod = ntpath if platform_name == "win32" else posixpath
    env_dir = str(env.get("COMPUTER_USE_TESSDATA_DIR", "") or "").strip()
    if platform_name == sys.platform:
        cache_dir = os.path.expanduser("~/.cache/computer-use/tessdata")
    elif platform_name == "win32":
        home = str(env.get("USERPROFILE", "") or "").strip()
        cache_dir = path_mod.join(home, ".cache", "computer-use", "tessdata") if home else ""
    else:
        home = str(env.get("HOME", "") or "").strip()
        cache_dir = path_mod.join(home, ".cache", "computer-use", "tessdata") if home else ""
    fast_cands = [
        env_dir,
        path_mod.join(plugin_root, "assets", "tessdata"),
        cache_dir,
    ]
    for d in fast_cands:
        if d and is_file(path_mod.join(d, "eng.traineddata")):
            return d, True

    prefix = str(env.get("TESSDATA_PREFIX", "") or "").strip()
    sys_cands: list[str] = []
    if prefix:
        sys_cands.append(prefix)
        sys_cands.append(path_mod.join(prefix, "tessdata"))
    if platform_name == "win32":
        sys_cands.append(r"C:\Program Files\Tesseract-OCR\tessdata")
    elif platform_name == "darwin":
        sys_cands.extend([
            "/opt/homebrew/share/tessdata",
            "/usr/local/share/tessdata",
        ])
    else:
        sys_cands.extend([
            "/usr/share/tesseract-ocr/5/tessdata",
            "/usr/share/tesseract-ocr/4.00/tessdata",
            "/usr/share/tessdata",
        ])
    for d in sys_cands:
        if d and is_file(path_mod.join(d, "eng.traineddata")):
            return d, False
    return None, False


def _redacted_path_tag(raw_path: str) -> str:
    """Return a safe non-sensitive filename tag (basename only) for status reporting."""
    norm = raw_path.strip().rstrip("/\\")
    if not norm:
        return ""
    base = norm.replace("\\", "/").rsplit("/", 1)[-1]
    return base or "<configured>"


def collect_doctor_report(
    *,
    server_name: str = "computer-use",
    server_version: str = "2.15.0",
    platform_name: str | None = None,
    python_version: tuple[int, int, int] | None = None,
    env: Mapping[str, str] | None = None,
    find_spec: Callable[[str], Any] | None = None,
    get_module_version: Callable[[str], str | None] | None = None,
    which: Callable[[str], str | None] | None = None,
    find_library: Callable[[str], str | None] | None = None,
    path_exists: Callable[[str], bool] | None = None,
    is_file: Callable[[str], bool] | None = None,
    is_dir: Callable[[str], bool] | None = None,
    is_symlink: Callable[[str], bool] | None = None,
    access: Callable[[str, int], bool] | None = None,
    check_gi_atspi: Callable[[], bool] | None = None,
    check_macos: Callable[[], Mapping[str, Any]] | None = None,
    check_windows: Callable[[], Mapping[str, Any]] | None = None,
    plugin_root: str | None = None,
) -> dict[str, Any]:
    """Run non-destructive host diagnostics and return a structured report dictionary."""
    plat = platform_name if platform_name is not None else sys.platform
    py_ver = python_version if python_version is not None else (
        sys.version_info.major,
        sys.version_info.minor,
        sys.version_info.micro,
    )
    env_map = os.environ if env is None else env
    _find_spec = find_spec if find_spec is not None else importlib.util.find_spec
    _get_ver = get_module_version if get_module_version is not None else _default_get_module_version
    _which = which if which is not None else shutil.which
    _find_lib = find_library if find_library is not None else ctypes.util.find_library
    _exists = path_exists if path_exists is not None else os.path.exists
    _is_file = is_file if is_file is not None else os.path.isfile
    _is_dir = is_dir if is_dir is not None else os.path.isdir
    _is_symlink = is_symlink if is_symlink is not None else os.path.islink
    _access = access if access is not None else os.access
    _check_gi_atspi = check_gi_atspi if check_gi_atspi is not None else _default_check_gi_atspi
    root_dir = plugin_root if plugin_root is not None else os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    checks: list[dict[str, Any]] = []

    def add_check(
        check_id: str,
        category: str,
        name: str,
        status: str,
        detail: str,
        *,
        critical: bool = False,
        remediation: str | None = None,
    ) -> None:
        checks.append({
            "id": check_id,
            "category": category,
            "name": name,
            "status": status,
            "ok": status == "pass",
            "critical": critical,
            "detail": detail,
            "remediation": remediation if status != "pass" else None,
        })

    # 1. Core runtime checks
    py_str = f"{py_ver[0]}.{py_ver[1]}.{py_ver[2]}"
    py_ok = (py_ver[0], py_ver[1]) >= MIN_PYTHON_VERSION
    add_check(
        "python_version",
        "runtime",
        "Python version",
        "pass" if py_ok else "fail",
        f"Python {py_str} (requires >= {MIN_PYTHON_VERSION[0]}.{MIN_PYTHON_VERSION[1]})",
        critical=True,
        remediation=f"Upgrade Python to {MIN_PYTHON_VERSION[0]}.{MIN_PYTHON_VERSION[1]} or newer.",
    )

    np_found = _find_spec("numpy") is not None
    np_ver = _get_ver("numpy") if np_found else None
    add_check(
        "dep_numpy",
        "runtime",
        "Core dependency: numpy",
        "pass" if np_found else "fail",
        f"numpy {np_ver}" if (np_found and np_ver) else ("numpy available" if np_found else "numpy not installed"),
        critical=True,
        remediation="Install numpy ('pip install numpy' or system package 'python3-numpy').",
    )

    ctypes_found = _find_spec("ctypes") is not None
    add_check(
        "dep_ctypes",
        "runtime",
        "Core dependency: ctypes",
        "pass" if ctypes_found else "fail",
        "ctypes available" if ctypes_found else "ctypes unavailable",
        critical=True,
        remediation="Install a Python build with libffi/ctypes support enabled.",
    )

    pil_found = _find_spec("PIL") is not None
    pil_ver = _get_ver("PIL") if pil_found else None
    add_check(
        "dep_pillow",
        "runtime",
        "Optional dependency: Pillow (PIL)",
        "pass" if pil_found else "warn",
        f"Pillow {pil_ver}" if (pil_found and pil_ver) else ("PIL available" if pil_found else "PIL not installed (optional)"),
        critical=False,
        remediation="Optional: install Pillow ('pip install pillow') if you need fallback PIL image utilities.",
    )

    # 2. OCR backend checks
    tess_bin = _which("tesseract")
    libtess = _find_libtesseract(plat, find_library=_find_lib, is_file=_is_file)
    if libtess:
        detail = f"libtesseract={libtess}" + (f", cli={tess_bin}" if tess_bin else ", cli=not found")
        ocr_status = "pass"
    elif tess_bin:
        detail = f"cli={tess_bin}, libtesseract shared library not found"
        ocr_status = "warn"
    else:
        detail = "neither libtesseract nor tesseract CLI found"
        ocr_status = "warn"
    if plat == "darwin":
        ocr_fix = "Install Tesseract via Homebrew: 'brew install tesseract'."
    elif plat == "win32":
        ocr_fix = "Install Tesseract OCR ('winget install UB-Mannheim.TesseractOCR') and ensure libtesseract-5.dll is on PATH."
    else:
        ocr_fix = "Install Tesseract OCR library (e.g. 'sudo apt install libtesseract-dev tesseract-ocr-eng' or 'sudo pacman -S tesseract tesseract-data-eng')."
    add_check(
        "ocr_libtesseract",
        "ocr",
        "OCR backend: libtesseract",
        ocr_status,
        detail,
        critical=False,
        remediation=ocr_fix,
    )

    tessdata_dir, is_fast_tessdata = _find_tessdata(plat, env_map, is_file=_is_file, plugin_root=root_dir)
    if tessdata_dir:
        tier = "tessdata_fast" if is_fast_tessdata else "system tessdata"
        add_check(
            "ocr_tessdata",
            "ocr",
            "OCR traineddata (eng.traineddata)",
            "pass",
            f"found {tier} at {tessdata_dir}",
            critical=False,
        )
    else:
        add_check(
            "ocr_tessdata",
            "ocr",
            "OCR traineddata (eng.traineddata)",
            "warn",
            "eng.traineddata not found in fast cache or system paths",
            critical=False,
            remediation="Place eng.traineddata in ~/.cache/computer-use/tessdata or set COMPUTER_USE_TESSDATA_DIR.",
        )

    # 3. Platform-specific readiness checks
    if plat.startswith("linux"):
        wayland_disp = str(env_map.get("WAYLAND_DISPLAY", "") or "").strip()
        x11_disp = str(env_map.get("DISPLAY", "") or "").strip()
        desktop_env = str(env_map.get("XDG_CURRENT_DESKTOP", "") or "").strip() or "unknown"
        if wayland_disp or x11_disp:
            sess_parts = []
            if wayland_disp:
                sess_parts.append("wayland")
            if x11_disp:
                sess_parts.append("x11")
            add_check(
                "linux_display",
                "platform",
                "Linux display session",
                "pass",
                f"session={'+'.join(sess_parts)}, desktop={desktop_env}",
                critical=False,
            )
        else:
            add_check(
                "linux_display",
                "platform",
                "Linux display session",
                "warn",
                "headless (neither DISPLAY nor WAYLAND_DISPLAY is set)",
                critical=False,
                remediation="Run inside a Wayland/X11 session for foreground capture, or use desktop_background(action='start') with Xvfb.",
            )

        uinput_path = "/dev/uinput"
        uinput_exists = _exists(uinput_path)
        uinput_rw = uinput_exists and _access(uinput_path, os.R_OK | os.W_OK)
        if uinput_rw:
            uinput_detail = "/dev/uinput readable and writable"
        elif uinput_exists:
            uinput_detail = "/dev/uinput exists but lacks read/write permission"
        else:
            uinput_detail = "/dev/uinput device not present"
        add_check(
            "linux_uinput",
            "platform",
            "Linux input device (/dev/uinput)",
            "pass" if uinput_rw else "warn",
            uinput_detail,
            critical=False,
            remediation="Load uinput and grant access: add your user to the 'input' group with udev rule KERNEL==\"uinput\", GROUP=\"input\", MODE=\"0660\" (or run './install.sh').",
        )

        xvfb_bin = _which("Xvfb")
        xdotool_bin = _which("xdotool")
        if xvfb_bin:
            xvfb_detail = f"Xvfb={xvfb_bin}" + (f", xdotool={xdotool_bin}" if xdotool_bin else ", xdotool=not found")
        else:
            xvfb_detail = "Xvfb not found on PATH"
        add_check(
            "linux_xvfb",
            "platform",
            "Linux background desktop (Xvfb)",
            "pass" if xvfb_bin else "warn",
            xvfb_detail,
            critical=False,
            remediation="Install Xvfb and xdotool for off-screen desktop_background mode (e.g. 'sudo apt install xvfb xdotool').",
        )

        if str(env_map.get("SWAYSOCK", "") or "").strip():
            swaymsg_bin = _which("swaymsg")
            wl_so = posixpath.join(root_dir, "scripts", "libagcu_wl.so")
            wl_c = posixpath.join(root_dir, "scripts", "wl_bg_native.c")
            has_so = _is_file(wl_so)
            has_src = _is_file(wl_c)
            gcc_bin = _which("gcc")
            wl_client = _find_lib("wayland-client")
            xkb_lib = _find_lib("xkbcommon")
            wl_ready = bool(swaymsg_bin and (has_so or (has_src and gcc_bin and wl_client and xkb_lib)))
            if has_so and swaymsg_bin:
                wl_detail = f"swaymsg={swaymsg_bin}, native bridge={wl_so}"
            elif wl_ready:
                wl_detail = f"swaymsg={swaymsg_bin}, gcc={gcc_bin}, wayland-client+xkbcommon ready (on-demand compile)"
            else:
                missing = []
                if not swaymsg_bin:
                    missing.append("swaymsg")
                if not has_so and not gcc_bin:
                    missing.append("gcc")
                if not has_so and not wl_client:
                    missing.append("libwayland-client")
                if not has_so and not xkb_lib:
                    missing.append("libxkbcommon")
                if not has_so and not has_src:
                    missing.append("wl_bg_native.c")
                wl_detail = "Sway Wayland background attach incomplete (missing: " + ", ".join(missing) + ")"
            add_check(
                "linux_wayland_bg",
                "platform",
                "Linux Wayland window-attach (Sway ext-image-copy-capture + transient seat)",
                "pass" if wl_ready else "warn",
                wl_detail,
                critical=False,
                remediation="Install gcc, wayland-client, and libxkbcommon development packages and re-run ./install.sh to build libagcu_wl.so.",
            )

        gi_found = _find_spec("gi") is not None
        atspi_lib = _find_lib("atspi")
        gi_atspi_ok = _check_gi_atspi() if gi_found else False
        atspi_ready = bool(gi_found and (gi_atspi_ok or atspi_lib))
        if atspi_ready:
            atspi_detail = f"PyGObject gi available, atspi={'typelib' if gi_atspi_ok else atspi_lib}"
        elif gi_found:
            atspi_detail = "PyGObject gi available, but libatspi / Atspi 2.0 typelib not found"
        elif atspi_lib:
            atspi_detail = f"libatspi={atspi_lib}, but PyGObject (gi) not installed"
        else:
            atspi_detail = "neither PyGObject (gi) nor libatspi found"
        add_check(
            "linux_atspi",
            "platform",
            "Linux accessibility (AT-SPI2 / libatspi)",
            "pass" if atspi_ready else "warn",
            atspi_detail,
            critical=False,
            remediation="Install AT-SPI2 bindings (e.g. 'sudo apt install python3-gi gir1.2-atspi-2.0').",
        )

    elif plat == "darwin":
        mac_info = dict(check_macos()) if check_macos is not None else _default_check_macos()
        cg_ok = bool(mac_info.get("coregraphics") or mac_info.get("quartz_module"))
        sr_perm = mac_info.get("screen_recording")
        if cg_ok and sr_perm is not False:
            q_status = "pass"
            q_detail = "CoreGraphics/Quartz ready" + (" (Screen Recording granted)" if sr_perm is True else "")
        elif cg_ok and sr_perm is False:
            q_status = "warn"
            q_detail = "CoreGraphics/Quartz loaded, but Screen Recording permission is not granted"
        else:
            q_status = "warn"
            q_detail = "Quartz/CoreGraphics framework unavailable"
        add_check(
            "macos_quartz",
            "platform",
            "macOS Quartz / CoreGraphics capture",
            q_status,
            q_detail,
            critical=False,
            remediation="Grant Screen Recording permission in System Settings > Privacy & Security > Screen Recording for your terminal or MCP host.",
        )

        as_ok = bool(mac_info.get("application_services"))
        ax_perm = mac_info.get("accessibility")
        if as_ok and ax_perm is not False:
            ax_status = "pass"
            ax_detail = "ApplicationServices/AXUIElement ready" + (" (Accessibility granted)" if ax_perm is True else "")
        elif as_ok and ax_perm is False:
            ax_status = "warn"
            ax_detail = "ApplicationServices/AXUIElement loaded, but Accessibility permission is not granted"
        else:
            ax_status = "warn"
            ax_detail = "ApplicationServices/AXUIElement framework unavailable"
        add_check(
            "macos_accessibility",
            "platform",
            "macOS Accessibility (AXUIElement)",
            ax_status,
            ax_detail,
            critical=False,
            remediation="Grant Accessibility permission in System Settings > Privacy & Security > Accessibility for your terminal or MCP host.",
        )

    elif plat == "win32":
        win_info = dict(check_windows()) if check_windows is not None else _default_check_windows()
        u32_ok = bool(win_info.get("user32"))
        add_check(
            "windows_user32",
            "platform",
            "Windows Win32 user32 API",
            "pass" if u32_ok else "fail",
            "user32.dll available" if u32_ok else "user32.dll unavailable via ctypes.windll",
            critical=True,
            remediation="Run with standard Windows desktop Python so ctypes.windll.user32 is accessible.",
        )

        dpi_v2 = bool(win_info.get("dpi_v2_api"))
        dpi_shcore = bool(win_info.get("dpi_shcore_api"))
        sys_dpi = win_info.get("system_dpi")
        if dpi_v2:
            dpi_detail = "Per-Monitor DPI v2 API available" + (f" (system DPI={sys_dpi})" if sys_dpi else "")
            dpi_status = "pass"
        elif dpi_shcore:
            dpi_detail = "Legacy shcore DPI API available (Per-Monitor DPI v2 unavailable)"
            dpi_status = "warn"
        else:
            dpi_detail = "Windows DPI awareness APIs unavailable"
            dpi_status = "warn"
        add_check(
            "windows_dpi_awareness",
            "platform",
            "Windows DPI awareness readiness",
            dpi_status,
            dpi_detail,
            critical=False,
            remediation="Use Windows 10 1703+ (Creators Update or newer) for Per-Monitor DPI v2 coordinate scaling.",
        )

    # 4. Audit & policy configuration checks (redacted summary, zero secret leaks)
    audit_raw = str(env_map.get("COMPUTER_USE_AUDIT_LOG", "") or "").strip()
    audit_max_bytes = _env_int_safe(env_map, "COMPUTER_USE_AUDIT_MAX_BYTES", _AUDIT_DEFAULT_MAX_BYTES, min_val=0)
    audit_backups = _env_int_safe(env_map, "COMPUTER_USE_AUDIT_BACKUPS", _AUDIT_DEFAULT_BACKUPS, min_val=0)
    trace_raw = str(env_map.get("COMPUTER_USE_TRACE_FILE", "") or "").strip()

    audit_is_symlink = bool(audit_raw and _is_symlink(audit_raw))
    trace_is_symlink = bool(trace_raw and _is_symlink(trace_raw))
    audit_parent_ok = True
    if audit_raw:
        path_mod = ntpath if plat == "win32" else posixpath
        parent = path_mod.dirname(audit_raw)
        audit_parent_ok = (not parent) or _is_dir(parent)

    audit_cfg: dict[str, Any] = {
        "enabled": bool(audit_raw),
        "filename": _redacted_path_tag(audit_raw) if audit_raw else None,
        "max_bytes": audit_max_bytes,
        "backups": audit_backups,
        "symlink_blocked": audit_is_symlink,
        "trace_enabled": bool(trace_raw),
        "trace_filename": _redacted_path_tag(trace_raw) if trace_raw else None,
        "trace_symlink_blocked": trace_is_symlink,
    }
    if audit_is_symlink or trace_is_symlink:
        audit_status = "warn"
        bad_vars = []
        if audit_is_symlink:
            bad_vars.append("COMPUTER_USE_AUDIT_LOG")
        if trace_is_symlink:
            bad_vars.append("COMPUTER_USE_TRACE_FILE")
        audit_detail = f"symlink detected for {', '.join(bad_vars)} (writes refused for safety)"
        audit_fix: str | None = f"Point {', '.join(bad_vars)} to a regular file path instead of a symlink."
    else:
        audit_status = "pass"
        audit_fix = None
        a_desc = f"enabled (file={audit_cfg['filename']}, max_bytes={audit_max_bytes}, backups={audit_backups})" if audit_raw else "disabled"
        if audit_raw and not audit_parent_ok:
            a_desc += " [parent dir will be created on first write]"
        t_desc = f"enabled (file={audit_cfg['trace_filename']})" if trace_raw else "disabled"
        audit_detail = f"audit_log={a_desc}, trace_file={t_desc}"
    add_check(
        "config_audit",
        "config",
        "Audit & trace configuration",
        audit_status,
        audit_detail,
        critical=False,
        remediation=audit_fix,
    )

    pol = AppPolicy.from_env(env=env_map)
    pol_summary = pol.summary(include_patterns=False)
    add_check(
        "config_policy",
        "config",
        "App policy configuration",
        "pass",
        f"mode={pol_summary['mode']}, allow_rules={pol_summary['allow_count']}, deny_rules={pol_summary['deny_count']}",
        critical=False,
    )

    passed = sum(1 for c in checks if c["status"] == "pass")
    warned = sum(1 for c in checks if c["status"] == "warn")
    failed = sum(1 for c in checks if c["status"] == "fail")
    critical_failed = sum(1 for c in checks if c["status"] == "fail" and c["critical"])
    remediations = [
        {"id": c["id"], "name": c["name"], "status": c["status"], "hint": c["remediation"]}
        for c in checks
        if c["remediation"]
    ]

    return {
        "server": server_name,
        "version": server_version,
        "platform": plat,
        "python": py_str,
        "ok": critical_failed == 0,
        "summary": {
            "passed": passed,
            "warned": warned,
            "failed": failed,
            "critical_failed": critical_failed,
        },
        "checks": checks,
        "config": {
            "audit": audit_cfg,
            "policy": pol_summary,
        },
        "remediations": remediations,
    }


def format_doctor_text(report: Mapping[str, Any]) -> str:
    """Format a doctor report dictionary into concise human-readable text."""
    lines = [
        f"{report['server']} v{report['version']} host doctor ({report['platform']}, Python {report['python']})"
    ]
    tag_map = {"pass": "PASS", "warn": "WARN", "fail": "FAIL"}
    for c in report["checks"]:
        tag = tag_map.get(c["status"], str(c["status"]).upper())
        lines.append(f"  [{tag}] {c['name']}: {c['detail']}")
        if c.get("remediation"):
            lines.append(f"         Fix: {c['remediation']}")
    s = report["summary"]
    verdict = "READY" if report["ok"] else "NOT READY"
    lines.append(
        f"Doctor result: {verdict} "
        f"(passed={s['passed']} warned={s['warned']} failed={s['failed']} critical_failed={s['critical_failed']})"
    )
    return "\n".join(lines)


def run_doctor(*, as_json: bool = False, **kwargs: Any) -> int:
    """Run host diagnostics, print report as text or JSON, and return exit code (0 if core runtime checks pass)."""
    report = collect_doctor_report(**kwargs)
    if as_json:
        print(json.dumps(report, indent=2))
    else:
        print(format_doctor_text(report))
    return 0 if report["ok"] else 1
