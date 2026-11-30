<div align="center">

# computer-use

**Drive native Linux (Wayland/X11), Windows, and macOS desktop apps in the background without stealing your mouse.**

[Quick start](#quick-start) · [How it compares](#how-it-compares) · [Benchmarks](#reducing-both-local-overhead-and-llm-round-trips) · [Background mode](#independent-ai-cursor-and-background-mode) · [Architecture](#cross-platform-architecture) · [MCP tools](#mcp-tools-7) · [Limitations](#limitations)

<img alt="Animated computer-use demo showing independent user mouse, 120Hz cyan AI cursor, 4.5 ms capture, and background automation across Linux, Windows, and macOS" src="assets/demo-animated.svg" width="880">

</div>

`computer-use` is a standalone stdio MCP server for Claude Code, Codex CLI, Cursor, Gemini CLI, Antigravity, and any MCP client. It delivers 4.5 ms full-screen capture + JPEG, a non-blocking 120Hz cyan AI cursor that leaves your physical mouse free, off-screen background automation (`Xvfb` on Linux, `PrintWindow` + `PostMessageW` on Windows, `CGWindowList` + `CGEventPostToPid` on macOS), 8-thread parallel local OCR returning inline `[x,y]` labels in 14 to 45 ms, closed-loop compound ops, and semantic AT-SPI2 / Windows UIA / macOS `AXUIElement` `[ref]` diffs.

## Quick start

### Linux (Arch, CachyOS, Ubuntu, Fedora) and macOS (Apple Silicon / Intel)

```bash
git clone https://github.com/alexander-src/computer-use.git
cd computer-use
./install.sh --standalone
```

This installs `~/.local/bin/computer-use-mcp` (pass `--prefix <DIR>` or `--bin-dir <DIR>` to customize install paths) and runs `--selftest`. Connect it to any MCP client in one line:

```bash
# Claude Code
claude mcp add computer-use -- ~/.local/bin/computer-use-mcp

# Codex CLI
codex mcp add computer-use -- ~/.local/bin/computer-use-mcp
```

### Windows 10 / 11 (PowerShell, zero external binaries required)

```powershell
git clone https://github.com/alexander-src/computer-use.git
cd computer-use
powershell -ExecutionPolicy Bypass -File .\install.ps1 -Standalone
```

This installs `%USERPROFILE%\.local\bin\computer-use-mcp.cmd` (plus `.ps1`; pass `-Prefix <DIR>` or `-BinDir <DIR>` to customize install paths) and runs `--selftest`.

Or paste this into Claude Code, Codex, Cursor, or Antigravity to install and verify automatically:

```text
Install https://github.com/alexander-src/computer-use by following https://raw.githubusercontent.com/alexander-src/computer-use/main/INSTALL.md and verify with --selftest.
```

See [INSTALL.md](INSTALL.md) for distro packages, macOS Accessibility / Screen Recording permissions, and Cursor / Gemini CLI / Antigravity config snippets.

## How it compares

| Capability | `computer-use` | macOS-only background tools | Full-screen screenshot MCP loops |
| --- | :---: | :---: | :---: |
| Linux (Wayland + X11), Windows 10/11, and macOS | Yes (all 3) | macOS only | Varies |
| Background mode without stealing focus or mouse | Yes (`Xvfb` / `PrintWindow` / `CGEventPostToPid`) | macOS only | No |
| Non-blocking 120Hz AI cursor preserving physical mouse | Yes | No | No |
| Native `1920x1080` capture + JPEG latency | 4.54 ms (1.91 ms background) | 20 to 80 ms | 150 to 600 ms |
| Diff-cropped local OCR (`wait_and_click` / `wait`) | 14 to 45 ms (8-thread `tessdata_fast`) | Cloud vision turn | Cloud vision turn |
| Native accessibility `[ref]` diffs (AT-SPI2 / UIA / AX) | Yes | AX only | Rarely |
| Zero cloud dependencies or VM overhead | Yes (local Python + OS APIs) | Yes | Often requires Docker/VM |

## Reducing Both Local Overhead and LLM Round-Trips

End-to-end speed in a desktop agent depends on both local action overhead and cloud LLM turns. `computer-use` cuts both:

- Inline pre-warmed `tessdata_fast` OCR (`OMP_THREAD_LIMIT=1` in-process, or an automatic `memfd` + `mmap` isolated `OMP_THREAD_LIMIT=1` helper when hot-reloading an existing Linux host process) replaces double-turn image offloads: on apps with empty accessibility trees (Discord, Brave, Chrome, Electron, VS Code, Spotify), `desktop_observe()` and `desktop_act(observe="auto")` run 8-thread `libtesseract` (`load_system_dawg=0`, blank-strip skip, silenced Leptonica stderr, 4x local dark/white/colored-button polarity normalization) and return clickable `[x,y] "Label"` coordinates inline plus a 1 ms `SCREENSHOT_PATH` grid JPEG for textless icons.
- Diff-cropped `wait_and_click` and `wait(text=...)` plus bbox-locked `wait(gone=...)` collapse multi-dialog flows into one call: `launch` (focuses an already-open window in ~1.5 ms or waits for the matching window), `open_url`, `wait_and_click` and `wait(text=...)` (wait for post-click pixels to paint so they never match stale text on the previous screen, OCR only the newly changed popup/pane in ~14 to 45 ms, skip OCR on unchanged frames, auto-retry a swallowed click once after 420 ms, support `offset_x`/`offset_y`), `click_and_type`, `keys`, `repeat`, `wait(gone="...")` (locks onto the target text's bounding box, polls pixel diff at ~0.25 ms, and confirms disappearance with a ~4.5 ms tiny crop instead of re-scanning the full screen), and `wait(change=true)`.
- Pre-warmed `/dev/uinput` + non-blocking 120Hz cursor glide + smart post-submit settle: eliminates the 200 ms first-input uinput setup delay and 400 ms first-OCR init delay at server boot, animates the cyan AI cursor on a background thread (`0.008 ms` on the action path), and waits for dialog transitions after `wait_and_click`/`submit` so post-action OCR sees the updated screen instead of a stale closing modal.

Measured live on Arch Linux with KDE Plasma 6 (Wayland, `1920x1080`) via `python3 scripts/computer_use_mcp.py --bench` and tool profiling:

| Operation | Backend | Measured | Notes |
| --- | --- | ---: | --- |
| `desktop_act(observe="none")` overhead | Direct `/dev/uinput` | 0.05 ms | Zero capture, zero settle |
| Smooth cyan AI cursor glide (`55 ms` curve) | 120Hz async overlay thread (`glide_to`) | 0.008 ms | Animates off the action path |
| `desktop_act(observe="auto")` (visual) | `KWin.ScreenShot2` + `896px` `libturbojpeg` | 7.37 ms | 43 KB base64 payload |
| `desktop_observe(mode="hybrid")` (visual) | KWin DBus + sparse AX cache + `896px` grid | 8.45 ms | 47 KB base64 payload |
| `400x300` region capture | `org.kde.KWin.ScreenShot2` FD pipe | 0.25 ms | Sub-millisecond crop |
| Full `1920x1080` capture + `896px` JPEG (`q=62`) | `KWin.ScreenShot2` + Cairo + AVX2 `libturbojpeg` | 4.54 ms | 41 KB (50 KB with grid) |
| Tiny `220x60` `wait(gone)` bbox verify | Pre-warmed `tessdata_fast` + pixel-diff gate | 4.5 ms | 0.25 ms/poll while unchanged |
| Modal popup `440x520` local OCR (`wait_and_click` / `wait`) | Pre-warmed 8-thread `tessdata_fast` + diff crop | 14 to 45 ms | Mixed dark/light/button normalization |
| Full `1920x1080` local OCR | Pre-warmed 8-thread `tessdata_fast` (`no_dawg`) | 108 to 161 ms | Was 790 ms (`tessdata_best`) or 1,800 ms without OMP limit |
| Window list + active window + cursor | `org.kde.KWin /Scripting` DBus | 1.23 ms | 1.15 ms min |
| Clipboard read | `org.kde.klipper` DBus | 0.03 ms | Async restore saves ~110 ms/paste |
| Private background capture (`800x600`) | Authenticated `Xvfb` + direct `libX11` | 1.91 ms | Zero interference with live session |

## Independent AI Cursor and Background Mode

### Non-Blocking 120Hz Custom AI Cursor (Keep Your Own Mouse)

While the agent clicks a target, a click-through cyan AI pointer glides along an ease-in-out curve at 120Hz on the overlay thread (`0.008 ms` call time, no blocking sleep on the action path) and plays expanding click ripples using `zwlr_layer_shell_v1` on Linux Wayland, `WS_EX_LAYERED` + `WDA_EXCLUDEFROMCAPTURE` on Windows, or a dedicated main-thread AppKit `NSWindow` (`NSWindowSharingNone`) on macOS. Moving your physical mouse never aborts active batches by default; your physical cursor is restored immediately after each click. Preview it non-destructively with `python3 scripts/computer_use_mcp.py --demo-cursor`.

### Background Computer Use (Linux, Windows, and macOS)

Pass `background: true` (after `desktop_background`) to automate apps without moving your mouse, stealing focus, or touching your clipboard:

- Linux: `desktop_background(action="start")` launches a private `MIT-MAGIC-COOKIE-1` authenticated `Xvfb` virtual display (`XGetImage` + `XTest`) with its own screen buffer and cursor.
- Windows: `desktop_background(action="attach", app="...")` captures the target window with `PrintWindow(PW_RENDERFULLCONTENT)` and sends child-HWND `PostMessageW` mouse and keyboard events directly to it while it stays behind your active windows.
- macOS: `desktop_background(action="attach", app="...")` (or `action="launch"` via `open -g -a`) captures the target window even while occluded (`CGWindowListCreateImage` / `screencapture -l`), activates native controls via `AXPress`, and delivers pointer/scroll/Unicode keyboard events directly via `CGEventPostToPid`.

## Cross-Platform Architecture

| Subsystem | Linux (Wayland / X11) | Windows 10 / 11 | macOS 13+ (arm64 / x86_64) |
| --- | --- | --- | --- |
| Screen capture | `KWin.ScreenShot2` FD pipe, `grim`, `maim`, `scrot`, `spectacle` | Per-Monitor DPI v2 `BitBlt`, `PrintWindow` | CoreGraphics `CGWindowListCreateImage` + `/usr/sbin/screencapture` (ScreenCaptureKit) fallback, Retina HiDPI |
| Image encode & overlays | Cairo + AVX2 `libturbojpeg`, `GdkPixbuf` (`glycin` compatible) | Built-in GDI+ exact-length `IStream`, `turbojpeg.dll`, 5x7 bitmap badges | `CGBitmapContext` bilinear scale + Apple `ImageIO` or Homebrew `libturbojpeg`, 5x7 bitmap badges |
| Pointer & keyboard | Persistent `/dev/uinput` (US/UK layout aware + async atomic paste), `ydotool`, `xdotool`, `wtype` | `SendInput` (`MOUSEEVENTF_VIRTUALDESK`, `KEYEVENTF_EXTENDEDKEY`, `KEYEVENTF_UNICODE` UTF-16) | `CGEvent` (`kCGMouseEventClickState`, `CGEventCreateScrollWheelEvent2`, `CGEventKeyboardSetUnicodeString` UTF-16) |
| Window management | KWin Scripting DBus, Hyprland, Sway, X11 (`wmctrl`/`xdotool`) | `EnumWindows` (`DWMWA_CLOAKED` filtered), `DWMWA_EXTENDED_FRAME_BOUNDS`, `AttachThreadInput` focus | `CGWindowListCopyWindowInfo`, `CGGetActiveDisplayList`, `NSWorkspace`/`NSRunningApplication`, `AXUIElement` |
| Accessibility & local OCR | AT-SPI2 (Wayland calibrated, 4s sparse cache) + 8-thread `libtesseract` OCR | Native MTA `IUIAutomation` COM (`[ref]` diffs, `Invoke`) + optional `libtesseract` OCR | Native `AXUIElement` (`0.35s` timeout, `[ref]` diffs, `AXPress`) + optional Homebrew `libtesseract` OCR |
| Clipboard | Klipper DBus, `wl-clipboard`, `xclip`, `xsel` | Win32 `CF_UNICODETEXT` with lock retry | UTF-8 `pbcopy` / `pbpaste` |
| Custom AI cursor | 120Hz Wayland `zwlr_layer_shell_v1` + `wl_shm` + Cairo | 120Hz Win32 `WS_EX_LAYERED` + `WS_EX_TRANSPARENT` + `WDA_EXCLUDEFROMCAPTURE` | 120Hz main-thread AppKit `NSWindow` helper (`NSWindowSharingNone`) |
| Background mode | Authenticated private `Xvfb` + `libX11`/`libXtst` | `PrintWindow` + child-HWND `PostMessageW` | Occluded `CGWindowList`/`screencapture -l` + `AXPress` + `CGEventPostToPid` |

## MCP Tools (7)

| Tool | Purpose |
| --- | --- |
| `desktop_observe` | 1-call window list + active or targeted window AT-SPI2/UIA/`AXUIElement` `[ref]` tree (`AX_DIFF` on repeat calls) + inline `[x,y]` `OCR_TEXT` (with opt-in `ocr_lines: true` multi-column line JSON, `find` + `occurrence` / `near` spatial disambiguation) + `scope: "window" | "area"` and `area: [x, y, w, h]` ROI cropping (reporting `ROI: [x,y,wxh]` with full-screen OCR coordinates) + `DIFF_REGIONS` (`changed_regions`) and `896px` JPEG fallback when OCR has <5 words or `mode: "vision"` is requested. |
| `desktop_act` | Execute batched steps (`launch`, `open_url`, `wait_and_click`, `wait_any`, `assert_text`, `assert_gone`, `assert_window`, `assert_clipboard`, `click_and_type`, `keys`, `repeat`, `click`, `move`/`hover`, `drag`, `scroll`, `type`, `key`/`hotkey`, `ax_action`, `focus`, `window`, `wait`, `screenshot`) with pre-execution validation, `dry_run: true` plan inspection, app policy enforcement, per-step `optional: true` and bounded `retry` (up to 5 attempts, never bypassing policy), optional sanitized JSONL `trace: true` export, clustered `changed_regions` in `PIXEL_DIFF`, non-blocking 120Hz cyan cursor glide, local AX+OCR text targeting (with `occurrence` and directional `near` spatial anchors), and `observe: "none"` fast bursts. Supports `background: true`. |
| `desktop_background` | Start, attach, launch into, inspect, or stop a background session (`Xvfb` on Linux, `PrintWindow` + `PostMessageW` on Windows, `CGWindowList` + `AXPress`/`CGEventPostToPid` on macOS). |
| `desktop_screenshot` | Capture `screen`, `active`, `window`, `area`, `ref`, or `background` with optional Set-of-Marks `[ref]` badges, `0..1000` coordinate grid, and `diff_from_last` (including clustered `changed_regions`). |
| `desktop_windows` | List, focus, minimize, maximize, unmaximize, move/resize, close, or launch desktop windows with unified cross-OS matching and ranking (`window_id`, exact > prefix > word-boundary > substring, visible/active/area tie-breakers) and app policy enforcement. |
| `desktop_clipboard` | Read (with `max_chars` truncation metadata), write (rejecting embedded NUL bytes and writes over `COMPUTER_USE_MAX_CLIPBOARD_BYTES`), or clear the system clipboard. |
| `desktop_status` | Report OS, active backends (including OCR), `keyboard_layout`, `ocr_tessdata_fast`, active `policy` summary, session `telemetry` counters (`total_act_calls`, `total_steps_executed`, `total_captures`, `ocr_cache_hits`, `ocr_cache_misses`, `avg_capture_ms`), macOS TCC permission status, overlay status, background status, and multi-monitor geometry. |

## Testing and Diagnostics

```bash
# Print server name and version (e.g. computer-use 2.15.0)
python3 scripts/computer_use_mcp.py --version

# Non-destructive host dependency, OCR, permission, and config diagnostics (text or JSON)
python3 scripts/computer_use_mcp.py --doctor
python3 scripts/computer_use_mcp.py --doctor --json

# Export machine-readable MCP tool JSON Schema matching tools/list
python3 scripts/computer_use_mcp.py --schema

# Evaluate COMPUTER_USE_ALLOW_APPS / DENY_APPS against an app, command, or URL (exit 0=allowed, 2=denied)
python3 scripts/computer_use_mcp.py --check-policy 'bash -c "1password"' --kind command --json

# Preflight-validate a JSON step runbook (file path or '-' for stdin) against schema and active app policy
python3 scripts/computer_use_mcp.py --validate-steps runbook.json --json

# Summarize active and rotated JSONL audit logs (tools, ops, policy denials, apps/windows, redaction)
python3 scripts/computer_use_mcp.py --audit-summary /path/to/audit.jsonl --json

# Export a validated replayable JSON workflow from a recorded trace (stdout or atomic --out)
python3 scripts/computer_use_mcp.py --export-steps /path/to/trace.jsonl --out workflow.json

# Filter a recorded JSONL trace by op/tool, errors, or latency (JSONL stdout, --json summary, or atomic --out)
python3 scripts/computer_use_mcp.py --filter-trace /path/to/trace.jsonl --op click,type --errors-only --min-ms 25 --out filtered.jsonl

# Render a step-by-step execution waterfall timeline (text, self-contained HTML, or JSON)
python3 scripts/computer_use_mcp.py --trace-timeline /path/to/trace.jsonl --format html --output timeline.html

# Merge multiple JSONL trace files in chronological order with source tagging and optional dedupe
python3 scripts/computer_use_mcp.py --merge-traces run1.jsonl run2.jsonl --dedupe --output merged.jsonl

# Non-destructive MCP protocol and live desktop backend check (human-readable or JSON)
python3 scripts/computer_use_mcp.py --selftest
python3 scripts/computer_use_mcp.py --selftest --json

# Live subsystem latency benchmark including uncached and cached OCR (human-readable or JSON)
python3 scripts/computer_use_mcp.py --bench
python3 scripts/computer_use_mcp.py --bench --json

# Validate a recorded JSONL action trace without executing actions (human-readable or JSON)
python3 scripts/computer_use_mcp.py --replay-dry-run /path/to/trace.jsonl
python3 scripts/computer_use_mcp.py --replay-dry-run /path/to/trace.jsonl --json

# Compute per-op counts, error rate, p50/p95/max latency, and redaction checks on a JSONL trace
python3 scripts/computer_use_mcp.py --trace-stats /path/to/trace.jsonl
python3 scripts/computer_use_mcp.py --trace-stats /path/to/trace.jsonl --json

# Compare two JSONL traces for failure, latency, and redaction regressions (exit 2 with --fail-on-regression)
python3 scripts/computer_use_mcp.py --diff-traces before.jsonl after.jsonl --fail-on-regression --latency-threshold-pct 25 --json

# Visual non-destructive preview of the smooth cyan AI cursor + click ripples
python3 scripts/computer_use_mcp.py --demo-cursor

# Full Linux, Windows, and macOS unit + integration test suite
python3 -m unittest discover -s tests -v
```

See [CHANGELOG.md](CHANGELOG.md) for release history (current release: `v2.15.0`). Set `COMPUTER_USE_ALLOW_APPS` and `COMPUTER_USE_DENY_APPS` (comma-separated case-insensitive glob or substring patterns; deny rules always take precedence over allow rules) to restrict which apps and commands can be launched, focused, attached, or controlled. Set `COMPUTER_USE_AUDIT_LOG=/path/to/audit.jsonl` to log tool calls, policy denials, and latency (bounded by `COMPUTER_USE_AUDIT_MAX_BYTES`, default 5 MiB, and `COMPUTER_USE_AUDIT_BACKUPS`, default 3). Set `COMPUTER_USE_TRACE_FILE=/path/to/trace.jsonl` (or pass `trace: true` on `desktop_act`) to append redacted JSONL action traces. Set `COMPUTER_USE_MAX_CLIPBOARD_BYTES` (default 4 MiB) to adjust the clipboard write cap. Set `COMPUTER_USE_OVERLAY=0` or `COMPUTER_USE_SMOOTH_CURSOR=0` to disable the custom cursor overlay or smooth glide. Set `COMPUTER_USE_HOT_RELOAD=0` to disable automatic in-process script reload on disk updates. Set `COMPUTER_USE_ENABLE_SCREENREADER=1` on Linux only if you want `org.a11y.Status.ScreenReaderEnabled` toggled on for Chromium/Electron AT-SPI2 trees (restored on exit).

## Limitations

- Total wall-clock time on multi-step tasks still depends on cloud LLM latency (typically 1 to 3 seconds per model turn). Inline local OCR and compound ops reduce the number of turns, but a task that needs 3 model turns will still spend most of its wall-clock time waiting on the model rather than local input/capture.
- On macOS, clicking, typing, and `AXUIElement` trees require Accessibility permission, and capturing other apps' windows requires Screen Recording permission (System Settings -> Privacy & Security).
- Local OCR text targeting uses system `libtesseract` when installed (`tesseract` + `tesseract-data-eng` on Linux, `brew install tesseract` on macOS, or Tesseract-OCR on Windows). Without it, accessibility trees and `0..1000` grid coordinates still work normally.
- Windows (`PrintWindow` + `PostMessageW`) and macOS (`CGWindowList` + `CGEventPostToPid`) background modes require the target window to be unminimized (it can sit behind other windows); some GPU-composited or raw-input apps ignore background posted events unless focused.
- On Linux Wayland, the click-through AI cursor overlay requires compositor support for `zwlr_layer_shell_v1` (supported on KDE Plasma 6, Hyprland, Sway, River, and COSMIC; GNOME Mutter does not expose `wlr-layer-shell`, so actions still work without the floating cyan cursor).
- On Windows, clicking inside elevated (Administrator / UAC) windows requires running the MCP server with matching elevation due to Windows UIPI isolation.
