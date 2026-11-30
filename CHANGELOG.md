# Changelog

All notable changes to `computer-use` are documented here.

## v2.8.0

### CLI and diagnostics

- Added `--version` / `-V` to `scripts/computer_use_mcp.py`, printing `computer-use 2.8.0` and exiting `0` without starting desktop backends.
- Added `--selftest --json` emitting structured JSON with `server`, `version`, `platform`, `ok`, pass/fail/skip counts, per-check details, and detected backends.
- Extended `--selftest` to verify MCP `ping` and `desktop_background(action="status")` alongside `initialize`, `tools/list`, `desktop_status`, `desktop_windows`, `desktop_clipboard`, `desktop_screenshot`, and `desktop_observe`.
- Guarded headless Linux `A11yTree` and `ScreenCapture` detection so `--selftest --json` runs cleanly without `DISPLAY` or `WAYLAND_DISPLAY`.
- Added `--version` and `--selftest --json` smoke checks across Linux, Windows, and macOS CI jobs.

### Concurrency, lifecycle, and protocol safety

- Fixed a deadlock in `FastOCR._ensure_init()` where initialization errors re-acquired the non-reentrant lock via `close()`, and freed partially allocated Tesseract handles before shutdown.
- Included `min_conf` in `FastOCR.scan_frame()` cache keys so threshold changes never return stale words.
- Serialized `InputDriver.prewarm()` and `close()` to prevent file descriptor leaks, and flushed pending async clipboard restores on server shutdown.
- Eliminated the lost-wakeup race in `CursorOverlay._run_loop()`, synchronized overlay thread startup/teardown, and hardened Wayland SHM cleanup and wire event parsing.
- Validated JSON-RPC `params` and `arguments` objects in `MCPServer.handle_request()` (returning `-32602`), wrapped `serve_stdio()` request dispatch with a `-32603` handler, and recursively redacted long text fields in audit logs without mutating caller arguments.
- Restored the physical cursor when input errors occur, fixed `resolve_point()` handling of `action="type"` and `drag` prefixes, and completed background `wait` and click offset paths.

### Cross-platform backend parity

- Windows (`scripts/win32_backend.py`): validated `scroll()`, `click()`, and `drag()` inputs before moving or sending events, released modifiers and buttons inside `try/finally`, deduplicated `parse_win_key_combo()`, added right and middle button support to `WinBackgroundSession.drag()`, checked GDI handles for null with `try/finally` release, aligned `diff_frames()` scaling, registered weakref-based `atexit` COM cleanup, and made `WinWindowManager.find_window()` intersect `app` and `title` filters with exact-over-substring ranking.
- macOS (`scripts/macos_backend.py`): retried `MacA11yTree.snapshot()` after enabling `AXEnhancedUserInterface` on sparse Chromium/Electron trees, reset `_next_ref` on window switches, unioned previous and current ignore rects in `wait_until_settled()` and `wait_for_change()`, aligned `wait_for_change()` and `encode()` return keys (`elapsed_ms`, `screen_origin`, `screen_size`, `scale_to_screen`), validated and wrapped `MacInputDriver`/`MacBackgroundSession` teardown in `try/finally`, deduplicated `parse_mac_key_combo()`, cached `all_display_bounds()` per `state()` call, and aligned `MacWindowManager.find_window()` ranking.
- Linux (`scripts/capture.py`, `scripts/windows.py`, `scripts/linux_bg.py`, `scripts/clipboard.py`): fixed `maim` negative multi-monitor geometry formatting, unpacked rowstrided buffers safely in `_load_png_rgba()`, `_strip_alpha()`, and `_overlay_cairo()`, stripped ANSI codes from `kscreen-doctor` output, skipped malformed `wmctrl` rows, aligned `WindowManager.find_window()` ranking, added `LinuxBackgroundSession` input validation and `xdotool` drag fallback with `try/finally` release, added Klipper DBus runtime failover, and used `wl-copy --clear` on Wayland.

### Installers and tests

- Hardened `install.sh` with `--prefix`, `--bin-dir`, unknown-flag rejection, and standalone launcher smoke checks.
- Brought `install.ps1` to standalone launcher parity (`computer-use-mcp.cmd` and `.ps1`) with `-Prefix` and `-BinDir` options.
- Expanded the OS-independent unit test suite to 90+ tests covering engine tools, installers, cursor overlay, Win32, macOS, and Linux backends across Linux, macOS, and Windows CI.

## v2.7.0

- Added standalone MCP installation scripts (`install.sh` and `install.ps1`), `INSTALL.md`, `glama.json`, animated demo SVG, and GitHub release archive automation.
- Shipped pre-warmed `/dev/uinput` input, `OMP_THREAD_LIMIT=1` isolated `tessdata_fast` local OCR (`14 to 45 ms` modal crops and bbox-locked `wait(gone)`), diff-cropped `wait_and_click` / `wait(text)`, non-blocking 120Hz cyan AI cursor overlay, and background automation across Linux (`Xvfb`), Windows (`PrintWindow` + `PostMessageW`), and macOS (`CGWindowList` + `CGEventPostToPid`).
