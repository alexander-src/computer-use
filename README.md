# computer-use

`computer-use` provides a stdio MCP server which can be run locally, to drive most native applications on Linux (Wayland or X11), Windows 10 and 11, and macOS, from Gemini CLI, Claude Code, Codex CLI, Cursor, and Antigravity. It can take a screenshot of the entire screen in as little as 4.5 ms. It can perform OCR using up to 8 threads and read accessibility information. It displays its own 120Hz cyan-coloured cursor, meaning you don't need to move or give up your own mouse pointer. It can drive other windows, in the background, without taking focus.

<img alt="Live Wayland multi-seat recording of computer-use driving an unfocused KDE KCalc window via ext-transient-seat-v1 and ext-image-copy-capture-v1 while the user workspace stays focused with zero focus steals" src="assets/demo.gif" width="880">

## Quick start

### Linux and macOS

```bash
git clone https://github.com/alexander-src/computer-use.git
cd computer-use
./install.sh --standalone
```

This installs `~/.local/bin/computer-use-mcp`, builds the optional Wayland native background bridge (`libagcu_wl.so`) on Linux when headers are present, and runs `--selftest`. Connect it to your MCP client:

```bash
# Gemini CLI
gemini mcp add -s user computer-use ~/.local/bin/computer-use-mcp

# Claude Code
claude mcp add computer-use -- ~/.local/bin/computer-use-mcp

# Codex CLI
codex mcp add computer-use -- ~/.local/bin/computer-use-mcp
```

Or print the resolved setup command and JSON block for any client (`gemini`, `claude`, `claude-desktop`, `codex`, `cursor`, `windsurf`, `cline`, `antigravity`, or `all`):

```bash
~/.local/bin/computer-use-mcp --print-config gemini
```

### Windows 10 / 11 (PowerShell, no compiler needed)

```powershell
git clone https://github.com/alexander-src/computer-use.git
cd computer-use
powershell -ExecutionPolicy Bypass -File .\install.ps1 -Standalone
```

```powershell
# Gemini CLI
gemini mcp add -s user computer-use "$env:USERPROFILE\.local\bin\computer-use-mcp.cmd"

# Claude Code
claude mcp add computer-use -- "$env:USERPROFILE\.local\bin\computer-use-mcp.cmd"
```

See [INSTALL.md](INSTALL.md) for Linux package lists, `/dev/uinput` setup, and macOS Accessibility / Screen Recording permissions.

## How it works

As much as possible it avoids the expense of screenshotting the whole screen at each action. It reads information from the relevant accessibility API: AT-SPI2, UIAutomation and `AXUIElement` for Linux, Windows and macOS respectively. Where there is little or no information available, such as most web browsers, Electron and Discord, it runs local OCR with a pre-warmed 8-thread instance of Tesseract (`tessdata_fast`, `OMP_THREAD_LIMIT=1`). Multi-step sequences combine into one call with `wait_and_click`, `wait_any`, `click_and_type`, and bbox-locked `wait(gone=...)`, cutting both local overhead and LLM turns.

### Background mode (`background: true`)

With `background: true`, all actions occur without moving your mouse pointer, changing the currently focused window, or clobbering the contents of your clipboard. On Wayland (Sway / wlroots), it captures from and sends events directly to the window with `ext-image-copy-capture-v1`, and uses a separate, private `ext-transient-seat-v1` seat. If the window is obscured or on another workspace, it moves it to a `HEADLESS` output, leaving a clickable `[AI Background]` proxy tab that restores the window to its original workspace when clicked. On X11 it uses `XGetImage` and `XSendEvent` (or spins up a private authenticated `Xvfb` screen). On Windows it uses `PrintWindow` and `PostMessageW` to a child HWND. On macOS it captures obscured windows via `CGWindowListCreateImage` (with `screencapture -l` fallback) and sends input via `AXPress` and `CGEventPostToPid`.

### Measured latency

Measured live on Arch Linux (KDE Plasma 6 Wayland, `1920x1080`) with `python3 scripts/computer_use_mcp.py --bench`:

| Operation | Backend | Measured |
| --- | --- | ---: |
| `desktop_act(observe="none")` input | Persistent `/dev/uinput` | 0.05 ms |
| 120Hz cyan AI cursor glide | Async `zwlr_layer_shell_v1` thread | 0.008 ms |
| `400x300` region capture | `KWin.ScreenShot2` FD pipe | 0.25 ms |
| `1920x1080` capture + `896px` JPEG (`q=62`) | `KWin.ScreenShot2` + Cairo + `libturbojpeg` | 4.54 ms |
| `800x600` background capture | Authenticated `Xvfb` + `libX11` | 1.91 ms |
| Modal `440x520` local OCR (`wait_and_click`) | 8-thread `tessdata_fast` diff crop | 14 to 45 ms |
| `220x60` `wait(gone)` verification | Pixel-diff gate + tiny OCR crop | 4.5 ms |
| Window list + active window + cursor | `KWin /Scripting` DBus | 1.23 ms |
| Clipboard read | `org.kde.klipper` DBus | 0.03 ms |

## Cross-platform backends

| Subsystem | Linux (Wayland / X11) | Windows 10 / 11 | macOS 13+ |
| --- | --- | --- | --- |
| Capture | `KWin.ScreenShot2`, `ext-image-copy-capture-v1`, `grim`, `maim`, `scrot`, `spectacle` | DPI v2 `BitBlt`, `PrintWindow` | `CGWindowListCreateImage`, `screencapture`, Retina HiDPI |
| Input | `/dev/uinput`, `zwlr_virtual_pointer_v1` + `zwp_virtual_keyboard_v1`, `ydotool`, `xdotool` | `SendInput` (`KEYEVENTF_UNICODE`), `PostMessageW` | `CGEvent`, `CGEventPostToPid` |
| Accessibility | AT-SPI2 (`[ref]` diffs) | MTA `IUIAutomation` COM | `AXUIElement` (`AXPress`) |
| AI cursor overlay | 120Hz `zwlr_layer_shell_v1` + Cairo | 120Hz `WS_EX_LAYERED` + `WDA_EXCLUDEFROMCAPTURE` | 120Hz AppKit `NSWindow` (`NSWindowSharingNone`) |
| Background mode | Sway hybrid Wayland attach, X11 attach, `Xvfb` | `PrintWindow` + child-HWND `PostMessageW` | Occluded `CGWindowList` + `AXPress` / `CGEventPostToPid` |

## MCP tools (7)

| Tool | What it does |
| --- | --- |
| `desktop_observe` | Returns windows, AT-SPI2/UIA/AX `[ref]` diff tree, inline `[x,y]` OCR text, optional window/area ROI crop, and JPEG fallback when OCR is sparse. |
| `desktop_act` | Runs batched steps (`launch`, `open_url`, `click`, `click_and_type`, `wait_and_click`, `wait_any`, `wait_window`, `wait_stable`, `wait_clipboard`, `set_clipboard`, `scroll_until`, `assert_text`, `assert_gone`, `assert_window`, `assert_clipboard`, `drag`, `scroll`, `type`, `keys`, `repeat`, `ax_action`, `window`, `wait`) with `dry_run`, `optional`/`retry`, policy checks, and `background: true`. |
| `desktop_background` | Starts, attaches to an existing window, launches into, inspects, or stops a background session without stealing focus or moving your mouse. |
| `desktop_screenshot` | Captures `screen`, `active`, `window`, `area`, `ref`, or `background` with optional `[ref]` badges, `0..1000` grid, and `diff_from_last`. |
| `desktop_windows` | Lists, focuses, resizes, minimizes/maximizes, closes, or launches windows with unified cross-OS matching and app policy guards. |
| `desktop_clipboard` | Reads, writes, or clears the system clipboard with NUL-byte and size guards. |
| `desktop_status` | Reports active backends, keyboard layout, OCR status, active policy, session telemetry, permissions, and monitor geometry. |

## CLI tools, policy, and tests

```bash
computer-use-mcp --doctor --json
computer-use-mcp --selftest --bench
computer-use-mcp --demo-cursor
python3 -m unittest discover -s tests -v
```

Full CLI reference (`--schema`, `--print-config`, `--check-policy`, `--validate-steps`, `--trace-stats`, `--trace-timeline`, `--diff-traces`, `--filter-trace`, `--export-steps`, `--merge-traces`, `--audit-summary`) and environment variables (`COMPUTER_USE_ALLOW_APPS`, `COMPUTER_USE_DENY_APPS`, `COMPUTER_USE_AUDIT_LOG`, `COMPUTER_USE_TRACE_FILE`) are documented in [docs/CLI.md](docs/CLI.md). See [CHANGELOG.md](CHANGELOG.md) for release notes (`v2.21.0`).

## Limitations

Various caveats: for most sequences involving several interactions with the model, overall time will be largely determined by the time to receive responses from the model. On macOS you will need to allow access for your terminal, or equivalent, running the MCP server, to both Accessibility and Screen Recording. If you wish to use OCR to identify locations to interact with, you need to have Tesseract installed, otherwise you can still use elements identified via the accessibility APIs, or positions specified as `x` and `y`, each `0..1000`. As mentioned, windows need to be unminimized for background operation on Windows and macOS; in addition, a small number of apps, typically those making heavy use of the GPU and direct mouse and keyboard access, will only respond to non-background events. The separate cursor is drawn to a `zwlr_layer_shell_v1` layer on Wayland (available on KDE Plasma 6, Hyprland, Sway, River, and COSMIC). On GNOME it is not available, but all other operations are unaffected. To control programs running as Administrator on Windows, you will need to run the server as Administrator.
