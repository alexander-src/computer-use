# Changelog

All notable changes to `computer-use` are documented here.

## [2.21.0] - 2027-01-01

### Bounded `scroll_until` step op across foreground and background modes
- Added `scroll_until` to `desktop_act` (`normalize_scroll_until_spec()` and `DesktopEngine._run_scroll_until()` in `scripts/computer_use_mcp.py`), repeatedly scrolling (`direction`: `down`, `up`, `left`, `right`, `clicks`, `max_scrolls` 1..200, `delay_ms`) until target `text` appears via AX/OCR (or disappears when `absent: true` with `substring`/`exact`/`regex` matching). Checks the initial frame before scrolling, supports `click: true` with `offset_x`/`offset_y`/`button`/`count`, `area`, `near`, `occurrence`, and raises `TargetNotFoundError` when exhausted so `optional: true` and bounded `retry` work consistently.
- Wired `scroll_until` into `validate_act_steps()`, `dry_run`, `--validate-steps`, `--export-steps`, `--trace-timeline`, `scripts/trace_stats.py` (`_summarize_step_target`), and `--schema`.
- Bumped `SERVER_VERSION` and `plugin.json` to `2.21.0` and added unit, mock-engine, schema, and timeline tests in `tests/test_scroll_until.py`.

## [2.20.0] - 2026-12-30

### In-sequence `set_clipboard` step op across foreground and background modes

- Added `set_clipboard` to `desktop_act` (`normalize_set_clipboard_spec()` and `DesktopEngine._run_set_clipboard()`), enabling atomic clipboard writes (`action: "set"`, `text`) and clearing (`action: "clear"` or `clear: true`) inside batched foreground and background step sequences without breaking out to `desktop_clipboard`. Enforces `validate_clipboard_text()` NUL-byte and size caps, cancels pending clipboard auto-restore timers, and returns `{action, length, backend}` without echoing clipboard text.
- Wired `set_clipboard` trace and audit text redaction across `computer_use_mcp.py` (`_TRACE_TEXT_REDACT_OPS`, `_sanitize_audit_args`) and `scripts/trace_stats.py` (`_TEXT_REDACT_OPS`, `--trace-timeline`), plus `validate_act_steps()`, `dry_run`, `--validate-steps`, `--export-steps`, and `--schema`.
- Bumped `SERVER_VERSION` and `plugin.json` to `2.20.0` and added cross-platform unit, mock-clipboard, redaction, and CLI tests in `tests/test_set_clipboard.py`.

## [2.19.0] - 2026-12-25

### Polling `wait_clipboard` step op across foreground and background modes

- Added `wait_clipboard` to `desktop_act` (`normalize_wait_clipboard_spec()` and `DesktopEngine._run_wait_clipboard()`, sharing `_normalize_clipboard_match_spec()` and `_normalize_poll_timeout_params()` with `assert_clipboard` and `wait_window`). Polls clipboard content for appearance (`absent: false`) or removal (`absent: true`) across `substring`, `exact`, and `regex` modes with `case_sensitive`, `timeout_ms` (default `2500ms`), and `poll_ms` (default `25ms`), returning immediately with zero sleep when already satisfied and raising `TargetNotFoundError` on timeout without leaking clipboard content.
- Wired `wait_clipboard` trace and audit text redaction across `computer_use_mcp.py` (`_TRACE_TEXT_REDACT_OPS`, `_sanitize_audit_args`) and `scripts/trace_stats.py` (`_TEXT_REDACT_OPS`, `--trace-timeline`), plus `validate_act_steps()`, `dry_run`, `--validate-steps`, `--export-steps`, and `--schema`.
- Bumped `SERVER_VERSION` and `plugin.json` to `2.19.0` and added cross-platform unit, mock-clipboard, optional/retry, redaction, and CLI tests in `tests/test_wait_clipboard.py`.

## [2.18.0] - 2026-12-22

### Visual settle `wait_stable` step op across foreground and background modes

- Added `wait_stable` to `desktop_act` (`normalize_wait_stable_spec()` and `DesktopEngine._run_wait_stable()`), polling consecutive captures via `capture.diff_frames()` until frame deltas remain at or below `threshold_pct` (default `0.15%`) for `stable_ms` (default `350ms`). Supports foreground `scope` (`screen`, `active`, `window`, `area`), background capture (`screen`, `area`), `window_id`/`app`/`title` filtering, `timeout_ms`, and `poll_ms`, raising `TargetNotFoundError` on timeout or missing target window so `optional: true` and `retry` work consistently.
- Wired `wait_stable` into `validate_act_steps()`, `dry_run`, `--validate-steps`, `--export-steps`, `--trace-timeline`, `scripts/trace_stats.py`, and `--schema`, and bumped `SERVER_VERSION` and `plugin.json` to `2.18.0`.
- Added cross-platform unit, mock-capture, trace, and CLI tests in `tests/test_wait_stable.py`.

## [2.17.0] - 2026-12-20

### Polling `wait_window` step op and expanded `--print-config` client coverage

- Added `wait_window` to `desktop_act` across foreground and background modes via `normalize_wait_window_spec()` and `_run_wait_window()`, sharing window-matching logic with `assert_window`. Polls for window appearance (`absent: false`) or closure (`absent: true`) by `app` and/or `title` (`match`: `substring`, `exact`, or `regex`, plus `case_sensitive`, `timeout_ms`, and `poll_ms`), returning `{matched, count, match, window, waited_ms, polls}` or `{absent, count: 0, match, waited_ms, polls}` with zero sleep when already satisfied, and raising `TargetNotFoundError` on timeout so `optional: true` and bounded `retry` work cleanly. Wired into `validate_act_steps()`, `dry_run`, `--validate-steps`, `--export-steps`, `--trace-timeline`, and `--schema`.
- Expanded `--print-config` (`VALID_CONFIG_CLIENTS`, `build_client_config()`, `build_all_client_configs()`, `format_all_client_configs_text()`, `run_print_config()`) to cover `claude-desktop`, `windsurf`, `cline`, and `all` alongside `gemini`, `claude`, `codex`, `cursor`, and `antigravity`, with platform-specific config paths on Linux, macOS, and Windows.
- Added cross-platform unit and CLI tests in `tests/test_wait_window_and_print_config.py`.

## [2.16.0] - 2026-12-09

### Native Linux Wayland/X11 window-attach background engine and Gemini CLI config helper

- Ported the native Linux Wayland and X11 window-attach engine into `scripts/linux_bg.py`, `scripts/wl_bg_native.c`, `scripts/bg_proxy.py`, and `scripts/wl_proto/`. On Sway/Wayland, `desktop_background(action="attach")` keeps visible windows in place using an isolated `ext-transient-seat-v1` seat (`zwlr_virtual_pointer_v1` + `zwp_virtual_keyboard_v1`) and `ext-image-copy-capture-v1`, automatically migrating occluded windows to a `HEADLESS-*` output with a clickable `[AI Background]` proxy tab that restores the window on click. Pure X11 sessions use `XGetImage` and child-window `XSendEvent`, alongside the existing authenticated `Xvfb` backend.
- Wired Linux `action="attach"` (with app policy enforcement) and optional `wait_app`/`timeout_ms` on Linux `launch` in `DesktopEngine.tool_background()`, preserving weakref `atexit` cleanup, upfront input validation, and guaranteed button release in `finally`.
- Added `--print-config <gemini|claude|codex|cursor|antigravity> [--json]` (`build_client_config()`, `format_client_config_text()`, `run_print_config()`) to emit ready-to-run MCP registration commands (including `gemini mcp add -s user computer-use ...`) and JSON snippets without booting desktop backends.
- Extended `install.sh` to copy `wl_bg_native.c`, `bg_proxy.py`, and `wl_proto/`, build `libagcu_wl.so` opportunistically when Wayland/xkbcommon headers are installed, and print Gemini CLI setup instructions in both `install.sh` and `install.ps1`.
- Extended `--doctor` (`scripts/doctor.py`) with `linux_wayland_bg` diagnostics when `SWAYSOCK` is present.
- Tightened `README.md` (moving the full diagnostic/trace CLI reference to `docs/CLI.md`) and expanded the cross-platform test suite to 250 tests passing with zero warnings under `python3 -W error`.

## [2.15.0] - 2026-11-30

### Waterfall `--trace-timeline` report and `--merge-traces` CLI (#36)

- Added fast non-destructive CLI `--trace-timeline <trace.jsonl> [--format text|html|json] [--output PATH]` via `build_trace_timeline()`, `format_trace_timeline_text()`, `format_trace_timeline_html()`, and `run_trace_timeline()` in `scripts/trace_stats.py` without booting `MCPServer`. Renders a deterministic step-by-step execution waterfall with `OK`/`FAIL`/`SKIP`/`DENY` status counts, cumulative offsets, `% of total`, p50/p95/max latencies, and slowest-step callout. HTML output is self-contained, CSP-clean (`default-src 'none'; style-src 'unsafe-inline'`), adapts to `prefers-color-scheme` dark/light mode with CSS-only status filter pills, strictly escapes all trace strings via `html.escape()`, and preserves secret redaction.
- Added fast non-destructive CLI `--merge-traces <t1.jsonl> <t2.jsonl> [...] [--dedupe] [--output PATH] [--json]` via `merge_trace_files()` and `run_merge_traces()`. Merges two or more JSONL trace files in chronological timestamp order with stable `(file_index, line_index)` tie-breaks, tags records with `source_trace` basename when absent, enforces secret redaction, optionally drops exact duplicate `(ts, op, step, status, elapsed_ms)` entries, and writes atomically to `--output` (aliased with `--out`) or emits JSONL to stdout.
- Expanded the cross-platform test suite to 243 tests passing with zero warnings under `python3 -W error`.

## [2.14.0] - 2026-11-30

### Instant `assert_window` step op and `--export-steps` trace CLI (#33)

- Added `assert_window` to `desktop_act` across foreground and background modes via `normalize_assert_window_spec()` and `_run_assert_window()`. Supports `app` and/or `title` filters (intersection when both are given), `absent`, `case_sensitive`, `match` (`substring`, `exact`, `regex` with upfront regex compilation), `optional: true`, bounded `retry`, `repeat`, `dry_run`, `--replay-dry-run`, `--validate-steps`, and `--schema`, returning `{matched: True, count, match, window}` or `{absent: True, count: 0, match}` with zero sleep, or raising `AssertionError` with matched/expected details.
- Added fast non-destructive CLI `--export-steps <trace.jsonl> [--out <steps.json>] [--json]` via `extract_steps_from_trace()`, `write_json_atomic()`, `export_steps_from_trace()`, and `run_export_steps()` without booting `MCPServer`. Reads bounded (16 MiB) JSONL traces, strips runtime/telemetry fields while preserving or re-redacting sensitive fields safely, validates the exported workflow via `validate_act_steps()`, and writes atomically to `--out` or emits JSON to stdout.

### Privacy-safe `assert_clipboard` step op and `--filter-trace` CLI (#34)

- Added `assert_clipboard` to `desktop_act` across foreground and background modes via `normalize_assert_clipboard_spec()` and `_run_assert_clipboard()`. Supports `match` (`substring`, `exact`, `regex`, plus `exact`/`regex` boolean flags), `case_sensitive`, `absent`, `optional: true`, bounded `retry`, `repeat`, `dry_run` (exposes `chars` only), `--replay-dry-run`, `--validate-steps`, `--export-steps`, and `--schema`. Returns `{matched: True, match, length}` or `{absent: True, match, length}` with zero sleep, redacts `text` in traces and audit logs, and never echoes clipboard content or expected secrets in error messages.
- Added fast non-destructive CLI `--filter-trace <trace.jsonl> [--op NAME] [--errors-only] [--min-ms N] [--out PATH] [--json]` via `parse_op_filter()`, `filter_trace_file()`, `write_jsonl_atomic()`, and `run_filter_trace()` without booting `MCPServer`. Enforces a 16 MiB size cap and redaction integrity across every emitted record, supports composable AND filtering and atomic `--out` writes, and exits with code 2 on negative/NaN `--min-ms`, empty `--op`, or dangling filter flags.
- Expanded the cross-platform test suite to 233 tests passing with zero warnings under `python3 -W error`.

## [2.13.0] - 2026-11-30

### Instant `assert_gone` step op and `--diff-traces` regression CLI (#30)

- Added `assert_gone` to `desktop_act` across foreground, background, AX, and OCR paths via `normalize_assert_match_mode()`, extended `_find_all_a11y_matches(..., match_mode=...)`, `_find_assert_gone_hit()`, and `_run_assert_gone()`. Supports `match` (`substring`, `exact`, `regex`), `exact`/`regex` boolean flags, `case_sensitive`, `area` ROI filtering, `near`/`occurrence` spatial anchors, `optional: true`, bounded `retry`, `repeat`, `dry_run`, `--replay-dry-run`, and `--schema`, returning `{text, absent: True, match, elapsed_ms}` with zero sleep when absent or raising `AssertionError` with matched text and `[x,y]` coordinates when present.
- Added fast non-destructive CLI `--diff-traces <before.jsonl> <after.jsonl> [--fail-on-regression] [--latency-threshold-pct N] [--json]` via `diff_trace_files()`, `format_trace_diff_text()`, and `run_diff_traces()` in `scripts/trace_stats.py` without booting `MCPServer`. Reports overall and per-op counts, failures, retries, skipped optional steps, p50/p95/max latency deltas, redaction status, and added/removed/regressed ops (exit 0 normally, exit 1 on unreadable/malformed input, exit 2 on regression when `--fail-on-regression` is set).

### Preflight `--validate-steps` linter and `--audit-summary` CLI (#31)

- Added fast non-destructive CLI `--validate-steps <steps.json|-> [--json]` via `validate_steps_source()`, `format_validate_steps_text()`, and `run_validate_steps()` in `scripts/computer_use_mcp.py` (4 MiB size cap, reads JSON step arrays or `{steps, background?}` objects from file or stdin without booting `MCPServer`). Validates every step through `validate_act_steps()` (nested `repeat`, `wait_any`, `optional`/`retry` bounds, `assert_gone` regex compilation) plus active `COMPUTER_USE_ALLOW_APPS`/`DENY_APPS` policy rules, returning exit 0 when valid, exit 2 on schema/policy failure, and exit 1 on read/JSON/size errors.
- Added fast non-destructive CLI `--audit-summary <audit.jsonl> [--json]` via `analyze_audit_log()`, `format_audit_summary_text()`, and `run_audit_summary()` in `scripts/trace_stats.py` to scan active and rotated (`.1..N`) JSONL audit logs in chronological order, reporting total events, tool/op counts, errors, policy denials, distinct apps/windows touched, `first_ts`/`last_ts` timestamp range, latency stats, and redaction integrity checks without echoing secret values.
- Expanded the cross-platform test suite to 209 tests passing with zero warnings under `python3 -W error`.

## [2.12.0] - 2026-11-30

### Multi-branch `wait_any`, `assert_text`, and `--trace-stats` analytics (#26)

- Added `wait_any` (`texts`, `click`, `offset_x`/`offset_y`, `button`, `count`, `double`, `case_sensitive`, `area`, `timeout_ms`, `poll_ms`) and `assert_text` (`text`, `present`, `timeout_ms`, `poll_ms`, `case_sensitive`, `area`) step ops to `desktop_act` across foreground, background, AX, and diff-cropped OCR paths, wired into `validate_act_steps()`, `dry_run`, and `--schema`.
- Added `--trace-stats <trace.jsonl>` (and `--json`) via `scripts/trace_stats.py` (`analyze_trace_file()`, `compute_percentile()`, `format_trace_stats_text()`, `run_trace_stats()`) to compute per-op counts, error rates, p50/p95/max latencies, malformed line detection, and redaction checks without booting `MCPServer`.

### Multi-occurrence and spatial-anchor text matching (#27)

- Added `match_all_ocr_phrases()`, `filter_candidates_near()`, `select_spatial_match()`, `select_ocr_match()`, `validate_occurrence()`, `normalize_near_spec()`, and `FastOCR.find_all_text()` in `scripts/fast_ocr.py`, sorting candidates in reading order, preferring exact matches over substrings, supporting non-zero 1-based and negative `occurrence` indices, and enforcing directional `near` filters (`any`, `right`, `left`, `below`, `above`) with `max_dist` bounds and bounding-box row/column alignment.
- Wired `occurrence` and `near` through `click`, `hover`/`move`, `type`, `click_and_type`, `wait`, `wait_and_click`, `wait_any`, `assert_text` (foreground, background, AX, and OCR), and `desktop_observe` (`MATCH:` output line), returning match metadata (`occurrence_count`, `selected_index`, `anchor_pos`, `anchor_text`, `near_direction`, `distance_px`) and validating both fields in `validate_act_steps()`, `dry_run`, `--replay-dry-run`, and `--schema`.

### Optional/retry step resilience and `--check-policy` CLI (#28)

- Added per-step `optional: true` and bounded `retry` (`attempts` 1..5, `delay_ms` 0..2000) to `desktop_act` across foreground, background, and `repeat` substeps via `TargetNotFoundError` and `_exec_step_resilient()`: skipped optional steps report `ok: true` with `skipped_optional: true` and continue the batch, while retried steps record `attempts_used`. `PolicyViolationError` and validation errors never retry and never get swallowed by `optional: true`.
- Tracked `skipped_optional_steps` and `retried_steps` across `--trace-stats` and `--replay-dry-run`.
- Added fast non-destructive CLI `--check-policy <target> [--kind app|command|url] [--json]` in `scripts/policy.py` and `scripts/computer_use_mcp.py` (exit 0 allowed, exit 2 denied, without booting `MCPServer`), covering app names, launch commands (shell-wrapper spoofing, Windows paths, macOS `.app` bundles), and URLs (host-only allow matching, full-URL deny matching).
- Expanded the cross-platform test suite to 198 tests passing with zero warnings under `python3 -W error`.

## [2.11.0] - 2026-11-30

### Multi-region visual diff bounding boxes and spatial OCR line grouping (#22)

- Added `extract_changed_regions()` and `diff_frame_regions()` in `scripts/capture.py` to cluster changed pixels into 8-connected tiles, tighten bounds to changed pixels, project to clamped HiDPI and negative-origin logical coordinates, merge nearby boxes transitively within `merge_gap`, filter tile noise via `min_tile_pixels`, and return area-sorted `changed_regions` capped by `max_regions`.
- Wired `changed_regions` into `diff_frames()` and `diff_from_last()` across Linux, Windows, and macOS backends and surfaced region summaries in `desktop_observe` (`DIFF_REGIONS`), `desktop_screenshot` (`DIFF:`), and `desktop_act` (`PIXEL_DIFF:`) without altering unchanged or geometry-mismatch payloads.
- Added `group_ocr_lines()`, `find_ocr_line()`, `format_ocr_lines()`, `FastOCR.scan_lines()`, and `FastOCR.find_line()` in `scripts/fast_ocr.py` supporting dict and sequence word boxes, baseline jitter tolerance, multi-column gap splits, and exact, prefix, substring, and fuzzy (`difflib.SequenceMatcher`) line matching; refactored `format_ocr_compact()` onto `group_ocr_lines()` and added opt-in `ocr_lines: true` on `desktop_observe`.

### App allow/deny policy guard and `--doctor` host diagnostics (#23)

- Added `AppPolicy`, `check_app_policy()`, `enforce_app_policy()`, `extract_command_basename()`, and `PolicyViolationError` in `scripts/policy.py` controlled by comma-separated case-insensitive glob and substring rules in `COMPUTER_USE_ALLOW_APPS` and `COMPUTER_USE_DENY_APPS` (permissive when unset, deny precedence over allow, POSIX/Windows/macOS `.app`/launcher unwrapping, and shell-wrapper deny checks without allowing arguments or wrappers to bypass allowlists).
- Enforced policy across `desktop_windows` (`launch` and all window control actions, including runtime `window_id` resolution), `desktop_background` (`start` with command, `attach`, `launch`), and `desktop_act` (`launch`, `focus`, `window`, `open_url` with `app`, plus `validate_act_steps()` and `dry_run: true`), recording policy denials once in `COMPUTER_USE_AUDIT_LOG` with `policy_denied`, `policy_mode`, and `policy_rule`, and exposing the active policy summary in `desktop_status`.
- Added `--doctor` and `--doctor --json` via `scripts/doctor.py` to run read-only, target-platform-aware checks across Python version (`>= 3.10`), `numpy`, `ctypes`, optional `PIL`, `libtesseract`/`tessdata`, Linux (`DISPLAY`/`WAYLAND_DISPLAY`, `/dev/uinput` R/W, `Xvfb`, `libatspi`/AT-SPI2), macOS (Quartz/CoreGraphics and `AXUIElement` permissions), Windows (`user32` and DPI awareness APIs), and redacted audit/policy configuration status with actionable remediation hints.

### Window and area ROI scoping on `desktop_observe` and `--schema` CLI export (#24)

- Extended `desktop_observe` schema and implementation with `scope: "window" | "area"`, `area: [x, y, w, h]`, `window_id`, `app`, and `title` (read-only observation), routing accessibility snapshots to the targeted window, cropping via `crop_frame_logical()` before OCR or encoding so negative-origin and HiDPI OCR coordinates stay in full logical screen space, and printing `ROI: [x,y,wxh]` in output.
- Added `--schema` (`export_mcp_schema()`, `run_schema()`) to print machine-readable JSON (`server`, `version`, `protocol_version`, `tool_count`, `tools`) matching `tools/list` 1:1 without booting desktop backends.
- Expanded the cross-platform test suite to 175 tests passing with zero warnings under `python3 -W error`.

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
