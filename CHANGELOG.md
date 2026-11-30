# Changelog

All notable changes to `computer-use` are documented here.

## [2.10.0] - 2026-11-30

### Audit log rotation, pre-execution validation, and dry-run plans (#17)

- Added size-based rotation for `COMPUTER_USE_AUDIT_LOG` controlled by `COMPUTER_USE_AUDIT_MAX_BYTES` (default 5 MiB; `0` disables rotation) and `COMPUTER_USE_AUDIT_BACKUPS` (default `3`), enforcing `0o600` permissions and symlink refusal via `os.lstat` and `O_NOFOLLOW`.
- Added pre-execution `validate_act_steps()` and `StepValidationError` on `desktop_act` (foreground and background) to catch malformed ops, out-of-range coordinates, invalid repeat nesting/counts, and bad field types before step 0 runs.
- Added `dry_run: true` to `desktop_act` to return the validated execution plan without mutating desktop state.

### Multi-monitor negative-origin clipping, HiDPI diffs, and fuzz invariants (#18)

- Fixed `_apply_ignore_rects()` masking column/row 0 on disjoint negative-origin rects and removed the extra `+1` step over-mask; unified Linux, Windows, and macOS `diff_frames()` and `diff_from_last()` on clamped floor/ceil `_diff_bbox_logical()` so HiDPI edge pixels stay inside logical frame bounds.
- Extracted shared `crop_frame_logical()` across MCP, Windows, and macOS background capture (plus `scrot`/`spectacle` CLI crops and `MacScreenCapture.capture()`) to preserve negative monitor origins and reject degenerate, negative-pad, or completely disjoint crops instead of returning 1px slivers.
- Hardened `_opt_int()`, `_parse_area()`, `resolve_point()`, `tool_screenshot(scope="ref")`, `validate_act_steps()`, `_split_combo_tokens()`, `parse_key_combo()`, `match_ocr_phrase()`, `format_ocr_compact()`, and `A11yTree._wayland_coord_offset()` against `OverflowError`, boolean/null entries, duplicate shifted keycodes, `NaN` OCR confidence poisoning, and non-positive dimensions.
- Added `tests/test_fuzz_invariants.py` with fixed-seed adversarial coverage across key combos, OCR layouts, mutated step batches, HiDPI/negative-origin diff and crop frames, and left/above monitor setups.

### Unified cross-OS window matching and clipboard safety guards (#19)

- Extracted deterministic `match_window()` in `scripts/windows.py` shared across Linux, Windows, and macOS `find_window()`: exact `window_id` wins immediately without falling through, case-insensitive `app`/`title` intersection ranks exact > prefix > word-boundary > substring, ties break by visible non-minimized positive-area window, active window, larger area, and original order, and empty or whitespace-only filters return `None`.
- Added `validate_clipboard_text()` and `COMPUTER_USE_MAX_CLIPBOARD_BYTES` (default 4 MiB UTF-8) enforced across Linux, Windows, and macOS `set_text()`, `desktop_clipboard(action="set")`, and paste-mode `type`, rejecting embedded NUL (`\x00`) bytes and oversized writes before touching OS APIs.
- Added `max_chars` (default `200000`) to `desktop_clipboard(action="get")`, returning plain text unchanged when within bounds and a second JSON metadata block (`truncated`, `returned_chars`, `total_chars`, `max_chars`) when truncated.

### Sanitized action trace export, replay dry-run validator, and status telemetry (#20)

- Added `COMPUTER_USE_TRACE_FILE` and `desktop_act(trace=true)` to append lock-serialized, `0o600`, symlink-safe JSONL action traces with typed text and secret/clipboard fields redacted to `<redacted:N chars>`.
- Added CLI `--replay-dry-run <trace.jsonl>` (and `--json`) via `validate_trace_file()` to check trace schema integrity and recorded step arguments without executing desktop actions, reporting record/step counts, op breakdown, elapsed ms, and error rate.
- Added thread-safe session telemetry counters (`total_act_calls`, `total_steps_executed`, `total_captures`, `ocr_cache_hits`, `ocr_cache_misses`, `avg_capture_ms`) exposed under `telemetry` in `desktop_status`.
- Expanded the cross-platform test suite to 146 tests passing with zero warnings under `python3 -W error`.

## [2.9.0] - 2026-11-30

### OCR concurrency, worker timeouts, and HiDPI matching (#12)

- Added bounded IPC read timeouts to `_IsolatedOCRClient.start()` and `scan_gray()`, killing wedged OCR workers on timeout and restarting once cleanly before falling back to in-process `libtesseract`.
- Serialized `FastOCR.scan_frame()` and `FastOCR.close()` with `_scan_lock` so teardown never frees Tesseract handles while an OCR scan is active.
- Replaced sparse frame cache sampling with a `160x90` `blake2b` frame fingerprint including origin, dimensions, scale, and `min_conf`, and scaled strip overlap and source DPI by `frame.scale`.
- Made `match_ocr_phrase()` punctuation-safe when matching multi-word labels containing punctuation or symbols.

### Overlay diff masking and multi-monitor HiDPI framing (#13)

- Stopped `CursorOverlay.active_dirty_rect()` from reporting stale rects when the overlay backend is unavailable, headless, disabled, dead, or capture-excluded via Windows `WDA_EXCLUDEFROMCAPTURE`, preventing pixel diffs over clicked buttons from being masked out.
- Checked full rectangle containment of `active_after` inside `obs_frame` in `DesktopEngine.tool_act()`, recapturing the active window when focus moves outside `obs_frame`, and switched `_crop_frame_logical()` (and `observe="crop_changed"`) to `math.floor`/`math.ceil` for fractional HiDPI scales.
- Returned `changed_pct=100.0` on `(origin_x, origin_y)` or `scale` mismatches in `diff_frames()` across Linux, Windows, and macOS, and included `scale` in `diff_from_last()` rect keys.
- Derived HiDPI scale and scaled `spectacle`/`scrot` post-crops in `ScreenCapture._capture_cli()`, switched `WinScreenCapture.encode()` to `frame.logical_width`/`frame.logical_height` for overlay scaling and metadata, and computed unclamped right/bottom edges before clamping `x0`/`y0` in `WinBackgroundSession.capture()`.

### Lifecycle safety, hot-reload rollback, and resource hygiene (#14)

- Pre-validated changed `.py` files with `compile()` inside `MCPServer._maybe_hot_reload()` before calling `DesktopEngine.shutdown()` and preserved prior `mtimes` on failure so transient syntax errors during edits do not shut down the running server.
- Added idempotent `close()` methods to `ScreenCapture`, `WinScreenCapture`, and `MacScreenCapture` (releasing TurboJPEG and GDI+ handles) and wired `self.capture.close()` into `DesktopEngine.shutdown()`.
- Replaced strong `atexit.register(self.close/stop)` references with weakref callbacks that unregister on `close()`/`stop()` across `a11y`, `capture`, `cursor_overlay`, `fast_ocr`, `linux_bg`, `uinput_driver`, `win32_backend`, and `macos_backend`.
- Scoped quick-screenshot temp files by PID (`computer-use-last-{uid}-{pid}.jpg`) using `O_NOFOLLOW` where supported and unlinked the session file in `DesktopEngine.shutdown()`.
- Pruned expired TTL entries in `A11yTree._sparse_cache`, reaped exited child processes in `LinuxBackgroundSession.launch()` and `status()`, and populated `MacA11yTree._ref_map` and `_ref_to_elem` for all live elements before applying `find` filters.

### Key combo parsing, JSON null coercion, and benchmark JSON (#15)

- Fixed `_split_combo_tokens()` so literal space (`" "`, `"ctrl+ "`, `["ctrl", " "]`), spaced `"+"` (`"ctrl + +"`), and nested combo tokens inside lists parse consistently across Linux, X11, Windows, and macOS.
- Added `_opt_int()`, `_opt_float()`, `_opt_bool()`, and `_opt_str()` coercion helpers across MCP tool handlers and step executors so explicit JSON `null` falls back to defaults while invalid non-null values still raise clear errors.
- Added `FastOCR.tessdata_fast` and `FastOCR.clear_cache()`, exposed `keyboard_layout` and `ocr_tessdata_fast` in `desktop_status`, benchmarked both uncached and cached OCR in `run_bench()`, and added `--bench --json` CLI output.
- Expanded the cross-platform unit test suite to 116 tests passing with zero warnings under `python3 -W error`.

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
