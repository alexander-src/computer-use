"""Trace analytics and redaction integrity CLI helpers (--trace-stats).

Inspects JSONL action trace files line-by-line without crashing on malformed
records, computes per-op counts, ok/error totals, error rate, and p50/p95/max
latency statistics, and verifies that sensitive fields remain redacted.
"""

from __future__ import annotations

import json
import math
import os
import re
import stat
import sys
from typing import Any, Mapping

_ALWAYS_REDACT_KEYS = frozenset({"value", "type_text", "clipboard", "password", "secret", "token"})
_TEXT_REDACT_OPS = frozenset({"type", "click_and_type"})
_REDACTED_MARKER_RE = re.compile(r"^<redacted:\d+ chars>$")


def compute_percentile(sorted_vals: list[float], p: float) -> float | None:
    """Compute linear-interpolated percentile p in [0, 100] from a pre-sorted list."""
    if not sorted_vals:
        return None
    n = len(sorted_vals)
    if n == 1:
        return round(sorted_vals[0], 3)
    clamped = max(0.0, min(100.0, float(p)))
    pos = (clamped / 100.0) * (n - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return round(sorted_vals[lo], 3)
    frac = pos - lo
    return round(sorted_vals[lo] + frac * (sorted_vals[hi] - sorted_vals[lo]), 3)


def _summarize_durations(values: list[float]) -> dict[str, Any]:
    if not values:
        return {
            "count": 0,
            "min": None,
            "p50": None,
            "p95": None,
            "max": None,
            "mean": None,
        }
    s = sorted(values)
    return {
        "count": len(s),
        "min": round(s[0], 3),
        "p50": compute_percentile(s, 50.0),
        "p95": compute_percentile(s, 95.0),
        "max": round(s[-1], 3),
        "mean": round(sum(s) / len(s), 3),
    }


def _extract_duration_ms(obj: Mapping[str, Any]) -> float | None:
    for key in ("duration_ms", "elapsed_ms"):
        raw = obj.get(key)
        if raw is None or isinstance(raw, bool):
            continue
        if isinstance(raw, (int, float)):
            val = float(raw)
            if math.isfinite(val) and val >= 0.0:
                return val
    return None


def _is_redacted_value(val: Any) -> bool:
    if val is None:
        return True
    if isinstance(val, str):
        return bool(_REDACTED_MARKER_RE.match(val))
    return False


def _audit_redaction(
    obj: Any,
    *,
    lineno: int,
    step_idx: int | None,
    inherited_op: str,
    prefix: str,
    stats: dict[str, Any],
    _depth: int = 0,
) -> None:
    """Recursively verify that all sensitive fields in trace args remain redacted without echoing secrets."""
    if _depth > 16:
        return
    if isinstance(obj, dict):
        cur_op = str(obj.get("op") or obj.get("action") or inherited_op or "").strip().lower()
        for k, v in obj.items():
            kl = str(k).lower()
            field_path = f"{prefix}.{k}" if prefix else str(k)
            is_sensitive = (v is not None) and (
                kl in _ALWAYS_REDACT_KEYS
                or (kl == "text" and cur_op in _TEXT_REDACT_OPS)
            )
            if is_sensitive:
                stats["checked_fields"] += 1
                if _is_redacted_value(v):
                    stats["redacted_fields"] += 1
                else:
                    stats["unredacted_count"] += 1
                    stats["violations"].append({
                        "line": lineno,
                        "step": step_idx,
                        "op": cur_op or "unknown",
                        "field": field_path,
                    })
            elif isinstance(v, (dict, list)):
                _audit_redaction(
                    v,
                    lineno=lineno,
                    step_idx=step_idx,
                    inherited_op=cur_op,
                    prefix=field_path,
                    stats=stats,
                    _depth=_depth + 1,
                )
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            if isinstance(item, (dict, list)):
                _audit_redaction(
                    item,
                    lineno=lineno,
                    step_idx=step_idx,
                    inherited_op=inherited_op,
                    prefix=f"{prefix}[{i}]",
                    stats=stats,
                    _depth=_depth + 1,
                )


def _error_report(path: str, message: str) -> dict[str, Any]:
    return {
        "ok": False,
        "path": path,
        "empty": True,
        "total_lines": 0,
        "valid_records": 0,
        "malformed_count": 0,
        "malformed_lines": [],
        "total_events": 0,
        "ok_count": 0,
        "error_count": 0,
        "error_rate": 0.0,
        "skipped_optional_steps": 0,
        "retried_steps": 0,
        "op_counts": {},
        "per_op": {},
        "duration_ms": _summarize_durations([]),
        "record_duration_ms": _summarize_durations([]),
        "modes": {},
        "redaction": {
            "ok": True,
            "checked_fields": 0,
            "redacted_fields": 0,
            "unredacted_count": 0,
            "violations": [],
        },
        "errors": [message],
    }


def _is_skipped_optional(entry: Mapping[str, Any]) -> bool:
    return entry.get("skipped_optional") is True


def _is_retried_step(entry: Mapping[str, Any]) -> bool:
    if entry.get("retried") is True:
        return True
    attempts = entry.get("attempts_used")
    return isinstance(attempts, int) and not isinstance(attempts, bool) and attempts > 1


def analyze_trace_file(path: str) -> dict[str, Any]:
    """Analyze a JSONL action trace file for event stats, latency percentiles, and redaction integrity."""
    try:
        st = os.stat(path)
        if not stat.S_ISREG(st.st_mode):
            return _error_report(path, f"Trace path is not a regular file: {path}")
        with open(path, encoding="utf-8") as fh:
            raw_lines = fh.readlines()
    except OSError as exc:
        return _error_report(path, f"Failed to read trace file: {exc}")

    total_lines = 0
    valid_records = 0
    malformed_lines: list[dict[str, Any]] = []
    total_events = 0
    ok_count = 0
    error_count = 0
    skipped_optional_steps = 0
    retried_steps = 0
    modes: dict[str, int] = {}
    op_buckets: dict[str, dict[str, Any]] = {}
    event_durations: list[float] = []
    record_durations: list[float] = []
    redaction_stats: dict[str, Any] = {
        "checked_fields": 0,
        "redacted_fields": 0,
        "unredacted_count": 0,
        "violations": [],
    }

    def record_event(
        op_name: str,
        ev_ok: bool | None,
        dur: float | None,
        *,
        skipped_opt: bool = False,
        was_retried: bool = False,
    ) -> None:
        nonlocal total_events, ok_count, error_count, skipped_optional_steps, retried_steps
        total_events += 1
        bucket = op_buckets.setdefault(
            op_name,
            {"count": 0, "ok": 0, "errors": 0, "skipped_optional": 0, "retried": 0, "durations": []},
        )
        bucket["count"] += 1
        if ev_ok is True:
            ok_count += 1
            bucket["ok"] += 1
        elif ev_ok is False:
            error_count += 1
            bucket["errors"] += 1
        if skipped_opt:
            skipped_optional_steps += 1
            bucket["skipped_optional"] += 1
        if was_retried:
            retried_steps += 1
            bucket["retried"] += 1
        if dur is not None:
            event_durations.append(dur)
            bucket["durations"].append(dur)

    for lineno, raw_line in enumerate(raw_lines, start=1):
        line = raw_line.strip()
        if not line:
            continue
        total_lines += 1
        try:
            rec = json.loads(line)
        except json.JSONDecodeError as exc:
            malformed_lines.append({"line": lineno, "error": f"invalid JSON: {exc.msg}"})
            continue
        if not isinstance(rec, dict):
            malformed_lines.append({"line": lineno, "error": "record must be a JSON object"})
            continue

        valid_records += 1
        mode = rec.get("mode")
        if isinstance(mode, str) and mode.strip():
            mkey = mode.strip().lower()
            modes[mkey] = modes.get(mkey, 0) + 1

        rec_dur = _extract_duration_ms(rec)
        if rec_dur is not None:
            record_durations.append(rec_dur)

        steps = rec.get("steps")
        if isinstance(steps, list):
            for s_idx, step_entry in enumerate(steps):
                if not isinstance(step_entry, dict):
                    malformed_lines.append({"line": lineno, "error": f"step[{s_idx}] must be an object"})
                    continue
                op_raw = step_entry.get("op")
                if not isinstance(op_raw, str) or not op_raw.strip():
                    args_obj = step_entry.get("args")
                    if isinstance(args_obj, dict):
                        op_raw = args_obj.get("op") or args_obj.get("action")
                op_name = str(op_raw).strip().lower() if isinstance(op_raw, str) and op_raw.strip() else "unknown"
                ev_ok = step_entry.get("ok") if isinstance(step_entry.get("ok"), bool) else None
                dur = _extract_duration_ms(step_entry)
                record_event(
                    op_name,
                    ev_ok,
                    dur,
                    skipped_opt=_is_skipped_optional(step_entry),
                    was_retried=_is_retried_step(step_entry),
                )
                s_args = step_entry.get("args")
                if isinstance(s_args, dict):
                    _audit_redaction(
                        s_args,
                        lineno=lineno,
                        step_idx=s_idx,
                        inherited_op=op_name,
                        prefix="args",
                        stats=redaction_stats,
                    )
                else:
                    _audit_redaction(
                        step_entry,
                        lineno=lineno,
                        step_idx=s_idx,
                        inherited_op=op_name,
                        prefix="",
                        stats=redaction_stats,
                    )
        else:
            op_raw = rec.get("op") or rec.get("tool") or rec.get("action")
            op_name = str(op_raw).strip().lower() if isinstance(op_raw, str) and op_raw.strip() else "unknown"
            ev_ok = rec.get("ok") if isinstance(rec.get("ok"), bool) else None
            record_event(
                op_name,
                ev_ok,
                rec_dur,
                skipped_opt=_is_skipped_optional(rec),
                was_retried=_is_retried_step(rec),
            )
            args_obj = rec.get("args")
            if isinstance(args_obj, dict):
                _audit_redaction(
                    args_obj,
                    lineno=lineno,
                    step_idx=None,
                    inherited_op=op_name,
                    prefix="args",
                    stats=redaction_stats,
                )
            else:
                _audit_redaction(
                    rec,
                    lineno=lineno,
                    step_idx=None,
                    inherited_op=op_name,
                    prefix="",
                    stats=redaction_stats,
                )

    per_op: dict[str, dict[str, Any]] = {}
    op_counts: dict[str, int] = {}
    for op_name in sorted(op_buckets):
        b = op_buckets[op_name]
        cnt = int(b["count"])
        errs = int(b["errors"])
        d_sorted = sorted(b["durations"])
        op_counts[op_name] = cnt
        per_op[op_name] = {
            "count": cnt,
            "ok": int(b["ok"]),
            "errors": errs,
            "error_rate": round(errs / cnt, 4) if cnt > 0 else 0.0,
            "skipped_optional": int(b["skipped_optional"]),
            "retried": int(b["retried"]),
            "p50_ms": compute_percentile(d_sorted, 50.0),
            "p95_ms": compute_percentile(d_sorted, 95.0),
            "max_ms": round(d_sorted[-1], 3) if d_sorted else None,
        }

    primary_durations = event_durations if event_durations else record_durations
    redaction_ok = redaction_stats["unredacted_count"] == 0
    report_ok = (len(malformed_lines) == 0) and redaction_ok

    return {
        "ok": report_ok,
        "path": path,
        "empty": total_lines == 0,
        "total_lines": total_lines,
        "valid_records": valid_records,
        "malformed_count": len(malformed_lines),
        "malformed_lines": malformed_lines,
        "total_events": total_events,
        "ok_count": ok_count,
        "error_count": error_count,
        "error_rate": round(error_count / total_events, 4) if total_events > 0 else 0.0,
        "skipped_optional_steps": skipped_optional_steps,
        "retried_steps": retried_steps,
        "op_counts": op_counts,
        "per_op": per_op,
        "duration_ms": _summarize_durations(primary_durations),
        "record_duration_ms": _summarize_durations(record_durations),
        "modes": dict(sorted(modes.items())),
        "redaction": {
            "ok": redaction_ok,
            "checked_fields": redaction_stats["checked_fields"],
            "redacted_fields": redaction_stats["redacted_fields"],
            "unredacted_count": redaction_stats["unredacted_count"],
            "violations": redaction_stats["violations"],
        },
        "errors": [],
    }


def format_trace_stats_text(report: Mapping[str, Any]) -> str:
    """Format a trace stats report into human-readable summary lines."""
    status = "OK" if report.get("ok") else "ISSUES"
    lines = [f"Trace stats [{status}]: {report.get('path')}"]
    if report.get("errors"):
        for err in report["errors"]:
            lines.append(f"  ERROR: {err}")
        return "\n".join(lines)
    lines.append(
        f"  records={report['valid_records']} events={report['total_events']} "
        f"(ok={report['ok_count']} errors={report['error_count']} "
        f"error_rate={report['error_rate'] * 100:.1f}%) "
        f"skipped_optional={report.get('skipped_optional_steps', 0)} "
        f"retried={report.get('retried_steps', 0)} "
        f"malformed={report['malformed_count']}"
    )
    dur = report["duration_ms"]
    if dur["count"] > 0:
        lines.append(
            f"  duration_ms (n={dur['count']}): p50={dur['p50']}ms p95={dur['p95']}ms "
            f"max={dur['max']}ms mean={dur['mean']}ms"
        )
    if report["per_op"]:
        op_parts = [f"{op}={info['count']}" for op, info in report["per_op"].items()]
        lines.append("  ops: " + ", ".join(op_parts))
    red = report["redaction"]
    lines.append(
        f"  redaction: {'OK' if red['ok'] else 'FAILED'} "
        f"(checked={red['checked_fields']} redacted={red['redacted_fields']} unredacted={red['unredacted_count']})"
    )
    for bad in report["malformed_lines"][:10]:
        lines.append(f"  MALFORMED line {bad['line']}: {bad['error']}")
    for v in red["violations"][:10]:
        step_tag = f" step[{v['step']}]" if v["step"] is not None else ""
        lines.append(f"  UNREDACTED line {v['line']}{step_tag} ({v['op']}): field {v['field']!r}")
    return "\n".join(lines)


def run_trace_stats(path: str, *, as_json: bool = False) -> int:
    """Analyze a JSONL trace file, print text or JSON report, and return 0 if intact else 1."""
    report = analyze_trace_file(path)
    if as_json:
        print(json.dumps(report, indent=2))
    else:
        print(format_trace_stats_text(report))
        if report["errors"]:
            for err in report["errors"]:
                print(f"Error: {err}", file=sys.stderr)
    return 0 if report["ok"] else 1
