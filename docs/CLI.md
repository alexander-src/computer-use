# CLI Diagnostics, Trace Tools, and Environment Variables

All diagnostic and trace subcommands run non-destructively without starting a desktop session (except `--selftest`, `--bench`, and `--demo-cursor`).

## Commands

```bash
# Version and MCP JSON Schema
computer-use-mcp --version
computer-use-mcp --schema

# Print client setup command and JSON config (gemini, claude, claude-desktop, codex, cursor, windsurf, cline, antigravity, or all)
computer-use-mcp --print-config gemini
computer-use-mcp --print-config claude-desktop --json
computer-use-mcp --print-config all

# Host dependency, OCR, permission, Wayland/Xvfb, and policy diagnostics
computer-use-mcp --doctor
computer-use-mcp --doctor --json

# Evaluate COMPUTER_USE_ALLOW_APPS / DENY_APPS against an app, command, or URL (exit 0=allowed, 2=denied)
computer-use-mcp --check-policy 'bash -c "1password"' --kind command --json

# Preflight-validate a JSON step runbook (file path or '-' for stdin)
computer-use-mcp --validate-steps runbook.json --json

# Live protocol check, latency benchmark, and cursor preview
computer-use-mcp --selftest --json
computer-use-mcp --bench --json
computer-use-mcp --demo-cursor

# Trace and audit tooling
computer-use-mcp --replay-dry-run trace.jsonl --json
computer-use-mcp --trace-stats trace.jsonl --json
computer-use-mcp --diff-traces before.jsonl after.jsonl --fail-on-regression --latency-threshold-pct 25 --json
computer-use-mcp --filter-trace trace.jsonl --op click,type --errors-only --min-ms 25 --out filtered.jsonl
computer-use-mcp --export-steps trace.jsonl --out workflow.json
computer-use-mcp --trace-timeline trace.jsonl --format html --output timeline.html
computer-use-mcp --merge-traces run1.jsonl run2.jsonl --dedupe --output merged.jsonl
computer-use-mcp --audit-summary audit.jsonl --json
```

## Environment Variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `COMPUTER_USE_ALLOW_APPS` | unset | Comma-separated case-insensitive glob/substring allowlist for apps, commands, and URLs |
| `COMPUTER_USE_DENY_APPS` | unset | Comma-separated denylist (takes precedence over allowlist) |
| `COMPUTER_USE_AUDIT_LOG` | unset | Path for `0600` JSONL audit logs (tool calls, policy denials, latency) |
| `COMPUTER_USE_AUDIT_MAX_BYTES` | `5242880` | Audit log rotation threshold (`0` disables rotation) |
| `COMPUTER_USE_AUDIT_BACKUPS` | `3` | Number of rotated audit log files kept |
| `COMPUTER_USE_TRACE_FILE` | unset | Path for redacted `0600` JSONL action traces (or pass `trace: true` on `desktop_act`) |
| `COMPUTER_USE_MAX_CLIPBOARD_BYTES` | `4194304` | UTF-8 clipboard write cap |
| `COMPUTER_USE_TESSDATA_DIR` | auto | Custom directory containing `eng.traineddata` |
| `COMPUTER_USE_OVERLAY` | `1` | Set `0` to disable the floating cyan AI cursor overlay |
| `COMPUTER_USE_SMOOTH_CURSOR` | `1` | Set `0` to disable ease-in-out cursor glide |
| `COMPUTER_USE_HOT_RELOAD` | `1` | Set `0` to disable automatic in-process script reload on disk edits |
| `COMPUTER_USE_ENABLE_SCREENREADER` | `0` | Set `1` on Linux to toggle `ScreenReaderEnabled` for Chromium/Electron AT-SPI2 trees (restored on exit) |
