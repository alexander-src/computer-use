"""Trace analytics and redaction integrity CLI helpers (--trace-stats).

Inspects JSONL action trace files line-by-line without crashing on malformed
records, computes per-op counts, ok/error totals, error rate, and p50/p95/max
latency statistics, and verifies that sensitive fields remain redacted.
"""

from __future__ import annotations

import html
import json
import math
import os
import re
import stat
import sys
import tempfile
from datetime import datetime, timezone
from typing import Any, Mapping

from policy import extract_command_basename

_ALWAYS_REDACT_KEYS = frozenset({"value", "type_text", "clipboard", "password", "secret", "token"})
_TEXT_REDACT_OPS = frozenset({"type", "click_and_type", "assert_clipboard", "wait_clipboard", "set_clipboard"})
_REDACTED_MARKER_RE = re.compile(r"^<redacted:\d+ chars>$")
_AUDIT_REDACTED_MARKER_RE = re.compile(r"^<(?:redacted:)?\d+ chars>$")
_AUDIT_LONG_TEXT_LIMIT = 40
_MAX_ROTATED_AUDIT_BACKUPS = 50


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


DEFAULT_LATENCY_THRESHOLD_PCT = 25.0


def _delta_int(before: int, after: int) -> dict[str, int]:
    return {"before": int(before), "after": int(after), "delta": int(after) - int(before)}


def _delta_float(before: float, after: float, digits: int = 4) -> dict[str, float]:
    return {
        "before": round(float(before), digits),
        "after": round(float(after), digits),
        "delta": round(float(after) - float(before), digits),
    }


def _delta_latency(before: float | None, after: float | None) -> dict[str, float | None]:
    if before is None or after is None:
        return {"before": before, "after": after, "delta_ms": None, "delta_pct": None}
    b = float(before)
    a = float(after)
    delta_ms = round(a - b, 3)
    delta_pct = round(((a - b) / b) * 100.0, 2) if b > 0.0 else None
    return {
        "before": round(b, 3),
        "after": round(a, 3),
        "delta_ms": delta_ms,
        "delta_pct": delta_pct,
    }


def diff_trace_files(
    before_path: str,
    after_path: str,
    *,
    latency_threshold_pct: float = DEFAULT_LATENCY_THRESHOLD_PCT,
) -> dict[str, Any]:
    """Compare two JSONL action trace files and report overall/per-op deltas and regressions."""
    if (
        isinstance(latency_threshold_pct, bool)
        or not isinstance(latency_threshold_pct, (int, float))
        or not math.isfinite(float(latency_threshold_pct))
        or float(latency_threshold_pct) < 0.0
    ):
        raise ValueError(f"latency_threshold_pct must be a finite number >= 0, got {latency_threshold_pct!r}")
    threshold_pct = float(latency_threshold_pct)

    before_rep = analyze_trace_file(before_path)
    after_rep = analyze_trace_file(after_path)

    errors: list[str] = []
    for label, rep in (("before", before_rep), ("after", after_rep)):
        for err in rep.get("errors", []):
            errors.append(f"{label}: {err}")
        for bad in rep.get("malformed_lines", []):
            errors.append(f"{label} line {bad['line']}: {bad['error']}")

    before_dur = before_rep["duration_ms"]
    after_dur = after_rep["duration_ms"]
    latency_deltas = {
        metric: _delta_latency(before_dur.get(metric), after_dur.get(metric))
        for metric in ("p50", "p95", "max", "mean")
    }

    before_red = before_rep["redaction"]
    after_red = after_rep["redaction"]
    redaction_diff = {
        "before_ok": bool(before_red["ok"]),
        "after_ok": bool(after_red["ok"]),
        "before_unredacted": int(before_red["unredacted_count"]),
        "after_unredacted": int(after_red["unredacted_count"]),
        "delta_unredacted": int(after_red["unredacted_count"]) - int(before_red["unredacted_count"]),
    }

    overall = {
        "total_events": _delta_int(before_rep["total_events"], after_rep["total_events"]),
        "ok_count": _delta_int(before_rep["ok_count"], after_rep["ok_count"]),
        "error_count": _delta_int(before_rep["error_count"], after_rep["error_count"]),
        "error_rate": _delta_float(before_rep["error_rate"], after_rep["error_rate"], digits=4),
        "retried_steps": _delta_int(before_rep["retried_steps"], after_rep["retried_steps"]),
        "skipped_optional_steps": _delta_int(
            before_rep["skipped_optional_steps"], after_rep["skipped_optional_steps"]
        ),
        "latency_ms": latency_deltas,
        "redaction": redaction_diff,
    }

    before_ops = before_rep["per_op"]
    after_ops = after_rep["per_op"]
    all_ops = sorted(set(before_ops) | set(after_ops))
    added_ops: list[str] = []
    removed_ops: list[str] = []
    regressed_ops: list[str] = []
    per_op: dict[str, dict[str, Any]] = {}

    for op_name in all_ops:
        b_op = before_ops.get(op_name)
        a_op = after_ops.get(op_name)
        if b_op is None and a_op is not None:
            added_ops.append(op_name)
            status = "added"
        elif a_op is None and b_op is not None:
            removed_ops.append(op_name)
            status = "removed"
        else:
            status = "common"

        b_cnt = int(b_op["count"]) if b_op else 0
        a_cnt = int(a_op["count"]) if a_op else 0
        b_err = int(b_op["errors"]) if b_op else 0
        a_err = int(a_op["errors"]) if a_op else 0
        b_ret = int(b_op.get("retried", 0)) if b_op else 0
        a_ret = int(a_op.get("retried", 0)) if a_op else 0
        b_skp = int(b_op.get("skipped_optional", 0)) if b_op else 0
        a_skp = int(a_op.get("skipped_optional", 0)) if a_op else 0

        p50_d = _delta_latency(b_op["p50_ms"] if b_op else None, a_op["p50_ms"] if a_op else None)
        p95_d = _delta_latency(b_op["p95_ms"] if b_op else None, a_op["p95_ms"] if a_op else None)
        max_d = _delta_latency(b_op["max_ms"] if b_op else None, a_op["max_ms"] if a_op else None)

        op_reasons: list[str] = []
        if a_err > b_err:
            op_reasons.append(f"errors increased {b_err}->{a_err} (+{a_err - b_err})")
        if p95_d["delta_pct"] is not None and p95_d["delta_pct"] > threshold_pct:
            op_reasons.append(
                f"p95 latency regressed {p95_d['before']}ms->{p95_d['after']}ms "
                f"(+{p95_d['delta_pct']}%, threshold {threshold_pct}%)"
            )
        op_regressed = len(op_reasons) > 0
        if op_regressed:
            regressed_ops.append(op_name)

        per_op[op_name] = {
            "status": status,
            "count": _delta_int(b_cnt, a_cnt),
            "errors": _delta_int(b_err, a_err),
            "retried": _delta_int(b_ret, a_ret),
            "skipped_optional": _delta_int(b_skp, a_skp),
            "p50_ms": p50_d,
            "p95_ms": p95_d,
            "max_ms": max_d,
            "regressed": op_regressed,
            "regression_reasons": op_reasons,
        }

    regressions: list[dict[str, Any]] = []
    if overall["error_count"]["delta"] > 0:
        b_e = overall["error_count"]["before"]
        a_e = overall["error_count"]["after"]
        d_e = overall["error_count"]["delta"]
        regressions.append({
            "kind": "failures",
            "before": b_e,
            "after": a_e,
            "delta": d_e,
            "message": f"Failed steps increased from {b_e} to {a_e} (+{d_e})",
        })
    if redaction_diff["delta_unredacted"] > 0:
        b_u = redaction_diff["before_unredacted"]
        a_u = redaction_diff["after_unredacted"]
        d_u = redaction_diff["delta_unredacted"]
        regressions.append({
            "kind": "redaction",
            "before": b_u,
            "after": a_u,
            "delta": d_u,
            "message": f"Unredacted sensitive fields increased from {b_u} to {a_u} (+{d_u})",
        })
    p95_overall = latency_deltas["p95"]
    if (
        p95_overall["before"] is not None
        and p95_overall["after"] is not None
        and p95_overall["before"] > 0.0
        and p95_overall["delta_pct"] is not None
        and p95_overall["delta_pct"] > threshold_pct
    ):
        regressions.append({
            "kind": "p95_latency",
            "before_ms": p95_overall["before"],
            "after_ms": p95_overall["after"],
            "delta_ms": p95_overall["delta_ms"],
            "delta_pct": p95_overall["delta_pct"],
            "threshold_pct": threshold_pct,
            "message": (
                f"Overall p95 latency regressed from {p95_overall['before']}ms to {p95_overall['after']}ms "
                f"(+{p95_overall['delta_pct']}%, threshold {threshold_pct}%)"
            ),
        })

    ok = len(errors) == 0
    has_regression = len(regressions) > 0
    if not ok:
        diff_status = "ERROR"
    elif has_regression:
        diff_status = "REGRESSION"
    elif overall["error_count"]["delta"] < 0 or (
        p95_overall["delta_pct"] is not None and p95_overall["delta_pct"] < 0.0
    ):
        diff_status = "IMPROVED"
    else:
        diff_status = "OK"

    return {
        "ok": ok,
        "status": diff_status,
        "before_path": before_path,
        "after_path": after_path,
        "latency_threshold_pct": threshold_pct,
        "has_regression": has_regression,
        "regressions": regressions,
        "overall": overall,
        "added_ops": added_ops,
        "removed_ops": removed_ops,
        "regressed_ops": regressed_ops,
        "per_op": per_op,
        "errors": errors,
    }


def _fmt_signed_int(val: int) -> str:
    return f"+{val}" if val > 0 else str(val)


def _fmt_latency_delta(entry: Mapping[str, Any]) -> str:
    b = entry.get("before")
    a = entry.get("after")
    dm = entry.get("delta_ms")
    dp = entry.get("delta_pct")
    if b is None and a is None:
        return "n/a"
    if b is None or a is None or dm is None:
        return f"{b}->{a}ms"
    sign = "+" if dm > 0 else ""
    pct_s = f" ({'+' if dp > 0 else ''}{dp}%)" if dp is not None else ""
    return f"{b}->{a}ms [{sign}{dm}ms{pct_s}]"


def format_trace_diff_text(report: Mapping[str, Any]) -> str:
    """Format a diff_trace_files report into concise human-readable summary lines."""
    lines = [
        f"Trace diff [{report.get('status')}]: {report.get('before_path')} -> {report.get('after_path')}"
    ]
    if report.get("errors"):
        for err in report["errors"]:
            lines.append(f"  ERROR: {err}")
        return "\n".join(lines)

    ov = report["overall"]
    ev = ov["total_events"]
    er = ov["error_count"]
    rt = ov["retried_steps"]
    sk = ov["skipped_optional_steps"]
    lines.append(
        f"  steps: {ev['before']}->{ev['after']} ({_fmt_signed_int(ev['delta'])}) | "
        f"errors: {er['before']}->{er['after']} ({_fmt_signed_int(er['delta'])}) | "
        f"retried: {rt['before']}->{rt['after']} ({_fmt_signed_int(rt['delta'])}) | "
        f"skipped_optional: {sk['before']}->{sk['after']} ({_fmt_signed_int(sk['delta'])})"
    )
    lat = ov["latency_ms"]
    lines.append(
        f"  latency: p50={_fmt_latency_delta(lat['p50'])} | "
        f"p95={_fmt_latency_delta(lat['p95'])} | "
        f"max={_fmt_latency_delta(lat['max'])}"
    )
    red = ov["redaction"]
    lines.append(
        f"  redaction: {'OK' if red['before_ok'] else 'FAILED'} -> {'OK' if red['after_ok'] else 'FAILED'} "
        f"(unredacted {red['before_unredacted']}->{red['after_unredacted']})"
    )
    if report["added_ops"]:
        lines.append("  added_ops: " + ", ".join(report["added_ops"]))
    if report["removed_ops"]:
        lines.append("  removed_ops: " + ", ".join(report["removed_ops"]))
    if report["per_op"]:
        lines.append("  per_op:")
        for op_name, info in report["per_op"].items():
            tag = " [REGRESSED]" if info["regressed"] else (f" [{info['status'].upper()}]" if info["status"] != "common" else "")
            lines.append(
                f"    - {op_name}{tag}: count {info['count']['before']}->{info['count']['after']}, "
                f"errors {info['errors']['before']}->{info['errors']['after']}, "
                f"p95 {_fmt_latency_delta(info['p95_ms'])}"
            )
    if report["regressions"]:
        lines.append(f"  REGRESSIONS ({len(report['regressions'])}):")
        for reg in report["regressions"]:
            lines.append(f"    - [{reg['kind']}] {reg['message']}")
    else:
        lines.append(f"  regressions: none (p95 threshold={report['latency_threshold_pct']}%)")
    return "\n".join(lines)


def run_diff_traces(
    before_path: str,
    after_path: str,
    *,
    fail_on_regression: bool = False,
    latency_threshold_pct: float = DEFAULT_LATENCY_THRESHOLD_PCT,
    as_json: bool = False,
) -> int:
    """Compare two JSONL trace files, print text or JSON diff, and return 0, 1 (parse error), or 2 (regression)."""
    report = diff_trace_files(before_path, after_path, latency_threshold_pct=latency_threshold_pct)
    if as_json:
        print(json.dumps(report, indent=2))
    else:
        print(format_trace_diff_text(report))
        if report["errors"]:
            for err in report["errors"]:
                print(f"Error: {err}", file=sys.stderr)
    if not report["ok"]:
        return 1
    if fail_on_regression and report["has_regression"]:
        return 2
    return 0


def _discover_audit_files(path: str) -> list[str]:
    """Return rotated backup files (oldest first) followed by the active audit log path."""
    backups: list[str] = []
    # Skip sibling discovery if caller explicitly targeted a rotated slice like audit.jsonl.1
    if not re.search(r"\.\d+$", path):
        for idx in range(1, _MAX_ROTATED_AUDIT_BACKUPS + 1):
            cand = f"{path}.{idx}"
            try:
                st = os.lstat(cand)
            except OSError:
                break
            if stat.S_ISREG(st.st_mode):
                backups.append(cand)
            else:
                break
    backups.reverse()
    backups.append(path)
    return backups


def _parse_audit_ts(raw_ts: Any) -> tuple[float | None, str | None]:
    """Parse numeric Unix epoch or ISO-8601 timestamp into (epoch_seconds, iso_utc)."""
    if isinstance(raw_ts, bool) or raw_ts is None:
        return None, None
    if isinstance(raw_ts, (int, float)):
        val = float(raw_ts)
        if not math.isfinite(val):
            return None, None
        try:
            iso = datetime.fromtimestamp(val, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        except (OverflowError, OSError, ValueError):
            iso = None
        return val, iso
    if isinstance(raw_ts, str):
        s = raw_ts.strip()
        if not s:
            return None, None
        try:
            iso_in = s[:-1] + "+00:00" if s.endswith("Z") else s
            dt = datetime.fromisoformat(iso_in)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            epoch = dt.timestamp()
            iso = dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
            return epoch, iso
        except ValueError:
            return None, None
    return None, None


def _is_audit_redacted_value(val: Any) -> bool:
    if val is None:
        return True
    if isinstance(val, str):
        return bool(_AUDIT_REDACTED_MARKER_RE.match(val))
    return False


def _audit_walk_args(
    obj: Any,
    *,
    filename: str,
    lineno: int,
    tool: str,
    inherited_op: str,
    prefix: str,
    by_op: dict[str, int],
    apps: set[str],
    windows: set[str],
    redaction_stats: dict[str, Any],
    _depth: int = 0,
) -> None:
    """Recursively inspect audit args for ops, apps/windows touched, and unredacted secrets."""
    if _depth > 16:
        return
    if isinstance(obj, dict):
        raw_op = obj.get("op") if obj.get("op") is not None else obj.get("action")
        cur_op = str(raw_op).strip().lower() if isinstance(raw_op, str) and raw_op.strip() else inherited_op
        if isinstance(obj.get("op"), str) and obj["op"].strip():
            op_key = obj["op"].strip().lower()
            by_op[op_key] = by_op.get(op_key, 0) + 1
        elif _depth == 0 and isinstance(obj.get("action"), str) and obj["action"].strip():
            act = obj["action"].strip().lower()
            op_key = f"{tool}:{act}" if tool and tool != "desktop_act" else act
            by_op[op_key] = by_op.get(op_key, 0) + 1

        for ak in ("app", "wait_app"):
            av = obj.get(ak)
            if isinstance(av, str) and av.strip():
                apps.add(av.strip())
        if "command" in obj and obj["command"] is not None:
            cmd_base = extract_command_basename(obj["command"])
            if cmd_base:
                apps.add(cmd_base)
        tv = obj.get("title")
        if isinstance(tv, str) and tv.strip():
            windows.add(tv.strip())
        elif obj.get("window_id") is not None and str(obj["window_id"]).strip():
            windows.add(f"id:{str(obj['window_id']).strip()}")

        for k, v in obj.items():
            kl = str(k).lower()
            field_path = f"{prefix}.{k}" if prefix else str(k)
            is_text_secret = (
                kl == "text"
                and isinstance(v, str)
                and bool(v)
                and (
                    cur_op in _TEXT_REDACT_OPS
                    or (tool == "desktop_clipboard" and cur_op == "set")
                    or len(v) > _AUDIT_LONG_TEXT_LIMIT
                )
            )
            is_sensitive = (v is not None) and (kl in _ALWAYS_REDACT_KEYS or is_text_secret)
            if is_sensitive:
                redaction_stats["checked_fields"] += 1
                if _is_audit_redacted_value(v):
                    redaction_stats["redacted_fields"] += 1
                else:
                    redaction_stats["unredacted_count"] += 1
                    redaction_stats["violations"].append({
                        "file": filename,
                        "line": lineno,
                        "tool": tool or "unknown",
                        "op": cur_op or "unknown",
                        "field": field_path,
                    })
            elif isinstance(v, (dict, list)):
                _audit_walk_args(
                    v,
                    filename=filename,
                    lineno=lineno,
                    tool=tool,
                    inherited_op=cur_op,
                    prefix=field_path,
                    by_op=by_op,
                    apps=apps,
                    windows=windows,
                    redaction_stats=redaction_stats,
                    _depth=_depth + 1,
                )
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            if isinstance(item, (dict, list)):
                _audit_walk_args(
                    item,
                    filename=filename,
                    lineno=lineno,
                    tool=tool,
                    inherited_op=inherited_op,
                    prefix=f"{prefix}[{i}]",
                    by_op=by_op,
                    apps=apps,
                    windows=windows,
                    redaction_stats=redaction_stats,
                    _depth=_depth + 1,
                )


def _audit_error_report(path: str, message: str) -> dict[str, Any]:
    return {
        "ok": False,
        "path": path,
        "files_read": [],
        "rotated_files_included": 0,
        "empty": True,
        "total_lines": 0,
        "total_events": 0,
        "ok_count": 0,
        "error_count": 0,
        "policy_denials": 0,
        "policy_denials_by_rule": {},
        "policy_denials_by_tool": {},
        "errors_by_tool": {},
        "by_tool": {},
        "by_op": {},
        "apps_touched": [],
        "windows_touched": [],
        "first_ts": None,
        "last_ts": None,
        "first_ts_iso": None,
        "last_ts_iso": None,
        "duration_ms": _summarize_durations([]),
        "malformed_count": 0,
        "malformed_lines": [],
        "redaction": {
            "ok": True,
            "checked_fields": 0,
            "redacted_fields": 0,
            "unredacted_count": 0,
            "violations": [],
        },
        "errors": [message],
    }


def analyze_audit_log(path: str, *, include_rotated: bool = True) -> dict[str, Any]:
    """Summarize active and rotated JSONL audit logs including policy denials and redaction integrity."""
    try:
        st = os.stat(path)
        if not stat.S_ISREG(st.st_mode):
            return _audit_error_report(path, f"Audit path is not a regular file: {path}")
    except OSError as exc:
        return _audit_error_report(path, f"Failed to read audit log: {exc}")

    files = _discover_audit_files(path) if include_rotated else [path]

    total_lines = 0
    total_events = 0
    ok_count = 0
    error_count = 0
    policy_denials = 0
    policy_denials_by_rule: dict[str, int] = {}
    policy_denials_by_tool: dict[str, int] = {}
    errors_by_tool: dict[str, int] = {}
    by_tool: dict[str, int] = {}
    by_op: dict[str, int] = {}
    apps: set[str] = set()
    windows: set[str] = set()
    durations: list[float] = []
    malformed_lines: list[dict[str, Any]] = []
    read_errors: list[str] = []
    files_read: list[str] = []

    min_epoch: float | None = None
    max_epoch: float | None = None
    first_ts: Any = None
    last_ts: Any = None
    first_ts_iso: str | None = None
    last_ts_iso: str | None = None

    redaction_stats: dict[str, Any] = {
        "checked_fields": 0,
        "redacted_fields": 0,
        "unredacted_count": 0,
        "violations": [],
    }

    for fpath in files:
        try:
            with open(fpath, encoding="utf-8") as fh:
                raw_lines = fh.readlines()
            files_read.append(fpath)
        except OSError as exc:
            read_errors.append(f"Failed to read {fpath}: {exc}")
            continue

        fname = os.path.basename(fpath)
        for lineno, raw_line in enumerate(raw_lines, start=1):
            line = raw_line.strip()
            if not line:
                continue
            total_lines += 1
            try:
                rec = json.loads(line)
            except json.JSONDecodeError as exc:
                malformed_lines.append({"file": fname, "line": lineno, "error": f"invalid JSON: {exc.msg}"})
                continue
            if not isinstance(rec, dict):
                malformed_lines.append({"file": fname, "line": lineno, "error": "record must be a JSON object"})
                continue

            total_events += 1
            tool_raw = rec.get("tool")
            tool = str(tool_raw).strip() if isinstance(tool_raw, str) and tool_raw.strip() else "unknown"
            by_tool[tool] = by_tool.get(tool, 0) + 1

            ev_ok = rec.get("ok")
            if ev_ok is True:
                ok_count += 1
            elif ev_ok is False:
                error_count += 1
                errors_by_tool[tool] = errors_by_tool.get(tool, 0) + 1

            err_str = str(rec.get("error") or "")
            is_denied = (rec.get("policy_denied") is True) or ("app policy denied" in err_str.lower())
            if is_denied:
                policy_denials += 1
                rule_key = str(rec.get("policy_rule") or "<allowlist>")
                policy_denials_by_rule[rule_key] = policy_denials_by_rule.get(rule_key, 0) + 1
                policy_denials_by_tool[tool] = policy_denials_by_tool.get(tool, 0) + 1

            dur = _extract_duration_ms(rec)
            if dur is not None:
                durations.append(dur)

            epoch, iso = _parse_audit_ts(rec.get("ts"))
            if epoch is not None:
                if min_epoch is None or epoch < min_epoch:
                    min_epoch = epoch
                    first_ts = rec.get("ts")
                    first_ts_iso = iso
                if max_epoch is None or epoch > max_epoch:
                    max_epoch = epoch
                    last_ts = rec.get("ts")
                    last_ts_iso = iso

            args_obj = rec.get("args")
            if isinstance(args_obj, dict):
                _audit_walk_args(
                    args_obj,
                    filename=fname,
                    lineno=lineno,
                    tool=tool,
                    inherited_op="",
                    prefix="args",
                    by_op=by_op,
                    apps=apps,
                    windows=windows,
                    redaction_stats=redaction_stats,
                )

    redaction_ok = redaction_stats["unredacted_count"] == 0
    report_ok = (len(read_errors) == 0) and (len(malformed_lines) == 0) and redaction_ok

    return {
        "ok": report_ok,
        "path": path,
        "files_read": files_read,
        "rotated_files_included": max(0, len(files_read) - 1),
        "empty": total_lines == 0,
        "total_lines": total_lines,
        "total_events": total_events,
        "ok_count": ok_count,
        "error_count": error_count,
        "policy_denials": policy_denials,
        "policy_denials_by_rule": dict(sorted(policy_denials_by_rule.items())),
        "policy_denials_by_tool": dict(sorted(policy_denials_by_tool.items())),
        "errors_by_tool": dict(sorted(errors_by_tool.items())),
        "by_tool": dict(sorted(by_tool.items())),
        "by_op": dict(sorted(by_op.items())),
        "apps_touched": sorted(apps),
        "windows_touched": sorted(windows),
        "first_ts": first_ts,
        "last_ts": last_ts,
        "first_ts_iso": first_ts_iso,
        "last_ts_iso": last_ts_iso,
        "duration_ms": _summarize_durations(durations),
        "malformed_count": len(malformed_lines),
        "malformed_lines": malformed_lines,
        "redaction": {
            "ok": redaction_ok,
            "checked_fields": redaction_stats["checked_fields"],
            "redacted_fields": redaction_stats["redacted_fields"],
            "unredacted_count": redaction_stats["unredacted_count"],
            "violations": redaction_stats["violations"],
        },
        "errors": read_errors,
    }


def format_audit_summary_text(report: Mapping[str, Any]) -> str:
    """Format an analyze_audit_log report into concise human-readable summary lines."""
    status = "OK" if report.get("ok") else "ISSUES"
    rot = int(report.get("rotated_files_included", 0))
    rot_part = f" (+{rot} rotated)" if rot > 0 else ""
    lines = [f"Audit summary [{status}]: {report.get('path')}{rot_part}"]
    if report.get("errors"):
        for err in report["errors"]:
            lines.append(f"  ERROR: {err}")
        return "\n".join(lines)

    lines.append(
        f"  events={report['total_events']} (ok={report['ok_count']} errors={report['error_count']} "
        f"policy_denials={report['policy_denials']}) malformed={report['malformed_count']}"
    )
    if report.get("first_ts_iso") or report.get("last_ts_iso"):
        lines.append(f"  time_range: {report.get('first_ts_iso')} .. {report.get('last_ts_iso')}")
    if report["by_tool"]:
        lines.append("  tools: " + ", ".join(f"{k}={v}" for k, v in report["by_tool"].items()))
    if report["by_op"]:
        lines.append("  ops: " + ", ".join(f"{k}={v}" for k, v in report["by_op"].items()))
    if report["policy_denials_by_rule"]:
        lines.append("  denied_rules: " + ", ".join(f"{k}={v}" for k, v in report["policy_denials_by_rule"].items()))
    if report["apps_touched"]:
        lines.append("  apps_touched: " + ", ".join(report["apps_touched"]))
    if report["windows_touched"]:
        lines.append("  windows_touched: " + ", ".join(report["windows_touched"][:12]))
    red = report["redaction"]
    lines.append(
        f"  redaction: {'OK' if red['ok'] else 'FAILED'} "
        f"(checked={red['checked_fields']} redacted={red['redacted_fields']} unredacted={red['unredacted_count']})"
    )
    for bad in report["malformed_lines"][:10]:
        lines.append(f"  MALFORMED {bad['file']}:{bad['line']}: {bad['error']}")
    for v in red["violations"][:10]:
        lines.append(f"  UNREDACTED {v['file']}:{v['line']} ({v['tool']}/{v['op']}): field {v['field']!r}")
    return "\n".join(lines)


def run_audit_summary(path: str, *, as_json: bool = False) -> int:
    """Analyze active + rotated audit log, print text or JSON summary, and return 0 if intact else 1."""
    report = analyze_audit_log(path)
    if as_json:
        print(json.dumps(report, indent=2))
    else:
        print(format_audit_summary_text(report))
        if report["errors"]:
            for err in report["errors"]:
                print(f"Error: {err}", file=sys.stderr)
    return 0 if report["ok"] else 1


MAX_EXPORT_TRACE_BYTES = 16 * 1024 * 1024  # 16 MiB

_EXPORT_STRIP_KEYS = frozenset({
    "ts",
    "timestamp",
    "ok",
    "elapsed_ms",
    "waited_ms",
    "pid",
    "error",
    "result",
    "attempt",
    "attempts_used",
    "retried",
    "skipped_optional",
    "skipped_error",
    "step",
    "step_index",
    "schema_version",
    "mode",
    "step_count",
    "changed_pct",
    "policy_denied",
    "policy_mode",
    "policy_rule",
    "validation_error",
    "assertion_failed",
    "takeover_detected",
    "source",
    "pos",
    "matched_text",
    "matched_index",
    "expected_present",
    "observed_present",
    "occurrence_count",
    "selected_index",
    "anchor_pos",
    "anchor_text",
    "near_direction",
    "distance_px",
    "tool",
    "args",
})
_DURATION_MS_ARG_OPS = frozenset({"click", "move", "hover", "drag"})


def _clean_exported_step(step_obj: Mapping[str, Any], *, inherited_op: str = "", _depth: int = 0) -> dict[str, Any]:
    """Strip runtime/telemetry fields from a trace step dict while preserving redacted placeholders safely."""
    if _depth > 16:
        return {}
    raw_op = step_obj.get("op") if step_obj.get("op") is not None else step_obj.get("action")
    cur_op = str(raw_op).strip().lower() if isinstance(raw_op, str) and raw_op.strip() else inherited_op
    cleaned: dict[str, Any] = {}
    if cur_op and "op" not in step_obj and "action" not in step_obj:
        cleaned["op"] = cur_op

    for k, v in step_obj.items():
        kl = str(k).lower()
        if kl in _EXPORT_STRIP_KEYS:
            continue
        if kl == "duration_ms" and cur_op not in _DURATION_MS_ARG_OPS:
            continue
        if k == "steps" and isinstance(v, list):
            cleaned["steps"] = [
                _clean_exported_step(sub, _depth=_depth + 1)
                for sub in v
                if isinstance(sub, Mapping)
            ]
            continue
        is_sensitive = (v is not None) and (
            kl in _ALWAYS_REDACT_KEYS
            or (kl == "text" and cur_op in _TEXT_REDACT_OPS)
        )
        if is_sensitive:
            if isinstance(v, str) and _AUDIT_REDACTED_MARKER_RE.match(v):
                cleaned[k] = v
            else:
                cleaned[k] = f"<redacted:{len(str(v))} chars>"
        elif isinstance(v, Mapping):
            cleaned[k] = dict(v)
        elif isinstance(v, list):
            cleaned[k] = [dict(x) if isinstance(x, Mapping) else x for x in v]
        else:
            cleaned[k] = v
    return cleaned


def extract_steps_from_trace(
    trace_path: str,
    *,
    max_bytes: int = MAX_EXPORT_TRACE_BYTES,
) -> dict[str, Any]:
    """Read a bounded JSONL trace file and extract clean chronological desktop_act steps."""
    try:
        st = os.stat(trace_path)
        if not stat.S_ISREG(st.st_mode):
            return {"ok": False, "path": trace_path, "steps": [], "background": False, "errors": [f"Trace path is not a regular file: {trace_path}"]}
        if st.st_size > max_bytes:
            return {
                "ok": False,
                "path": trace_path,
                "steps": [],
                "background": False,
                "errors": [f"Trace file exceeds maximum allowed size of {max_bytes} bytes ({st.st_size} bytes)"],
            }
        with open(trace_path, "rb") as fh:
            raw_bytes = fh.read(max_bytes + 1)
        if len(raw_bytes) > max_bytes:
            return {
                "ok": False,
                "path": trace_path,
                "steps": [],
                "background": False,
                "errors": [f"Trace file exceeds maximum allowed size of {max_bytes} bytes"],
            }
        text = raw_bytes.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return {"ok": False, "path": trace_path, "steps": [], "background": False, "errors": [f"Failed to read trace file: {exc}"]}

    steps: list[dict[str, Any]] = []
    errors: list[str] = []
    modes_seen: set[str] = set()
    records_read = 0

    for lineno, raw_line in enumerate(text.splitlines(), start=1):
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

        records_read += 1
        tool = rec.get("tool")
        if isinstance(tool, str) and tool.strip() and tool.strip().lower() != "desktop_act":
            continue

        mode = rec.get("mode")
        if isinstance(mode, str) and mode.strip().lower() in ("foreground", "background"):
            modes_seen.add(mode.strip().lower())

        rec_steps = rec.get("steps")
        if isinstance(rec_steps, list):
            for s_idx, step_entry in enumerate(rec_steps):
                if not isinstance(step_entry, dict):
                    errors.append(f"line {lineno} step[{s_idx}]: entry must be an object")
                    continue
                outer_op = step_entry.get("op")
                inh_op = str(outer_op).strip().lower() if isinstance(outer_op, str) and outer_op.strip() else ""
                s_args = step_entry.get("args")
                if isinstance(s_args, dict):
                    cleaned = _clean_exported_step(s_args, inherited_op=inh_op)
                else:
                    cleaned = _clean_exported_step(step_entry, inherited_op=inh_op)
                if cleaned:
                    steps.append(cleaned)
        else:
            outer_op = rec.get("op") if rec.get("op") is not None else rec.get("action")
            inh_op = str(outer_op).strip().lower() if isinstance(outer_op, str) and outer_op.strip() else ""
            s_args = rec.get("args")
            if isinstance(s_args, dict):
                cleaned = _clean_exported_step(s_args, inherited_op=inh_op)
            else:
                cleaned = _clean_exported_step(rec, inherited_op=inh_op)
            if cleaned:
                steps.append(cleaned)

    if errors:
        return {"ok": False, "path": trace_path, "steps": steps, "background": False, "records": records_read, "errors": errors}
    if not steps:
        return {
            "ok": False,
            "path": trace_path,
            "steps": [],
            "background": False,
            "records": records_read,
            "errors": ["Trace file contains no exportable desktop_act steps"],
        }

    all_bg = modes_seen == {"background"}
    return {
        "ok": True,
        "path": trace_path,
        "steps": steps,
        "background": all_bg,
        "records": records_read,
        "errors": [],
    }


def write_json_atomic(out_path: str, payload: Any) -> None:
    """Atomically write UTF-8 JSON to out_path via same-directory temp file + os.replace."""
    target = os.path.abspath(out_path)
    if os.path.isdir(target):
        raise IsADirectoryError(f"Output path is a directory: {out_path}")
    parent = os.path.dirname(target)
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)
    data = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=parent or ".",
            prefix=".computer-use-export-",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = tmp.name
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def write_jsonl_atomic(out_path: str, records: list[dict[str, Any]]) -> None:
    """Atomically write compact JSONL records to out_path via same-directory temp file + os.replace."""
    target = os.path.abspath(out_path)
    if os.path.isdir(target):
        raise IsADirectoryError(f"Output path is a directory: {out_path}")
    parent = os.path.dirname(target)
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)
    body = "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in records)
    data = body.encode("utf-8")
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=parent or ".",
            prefix=".computer-use-filter-",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = tmp.name
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def parse_op_filter(raw_ops: list[str] | tuple[str, ...] | str | None) -> tuple[str, ...]:
    """Parse repeatable or comma-separated --op filter strings into deduplicated lowercase names."""
    if raw_ops is None:
        return ()
    items = [raw_ops] if isinstance(raw_ops, str) else list(raw_ops)
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, str):
            continue
        for part in item.split(","):
            name = part.strip().lower()
            if name and name not in seen:
                seen.add(name)
                out.append(name)
    return tuple(out)


def _redact_trace_obj(
    obj: Any,
    *,
    inherited_op: str = "",
    inherited_tool: str = "",
    _depth: int = 0,
) -> tuple[Any, int]:
    """Recursively enforce redaction on any trace record/args object, returning (sanitized, fixed_count)."""
    if _depth > 16:
        return obj, 0
    if isinstance(obj, dict):
        raw_tool = obj.get("tool")
        cur_tool = str(raw_tool).strip().lower() if isinstance(raw_tool, str) and raw_tool.strip() else inherited_tool
        raw_op = obj.get("op") if obj.get("op") is not None else obj.get("action")
        cur_op = str(raw_op).strip().lower() if isinstance(raw_op, str) and raw_op.strip() else inherited_op
        out: dict[str, Any] = {}
        fixed = 0
        for k, v in obj.items():
            kl = str(k).lower()
            is_sensitive = (v is not None) and (
                kl in _ALWAYS_REDACT_KEYS
                or (
                    kl == "text"
                    and (
                        cur_op in _TEXT_REDACT_OPS
                        or (cur_tool == "desktop_clipboard" and cur_op == "set")
                    )
                )
            )
            if is_sensitive:
                if isinstance(v, str) and _AUDIT_REDACTED_MARKER_RE.match(v):
                    out[k] = v
                else:
                    out[k] = f"<redacted:{len(str(v))} chars>"
                    fixed += 1
            elif isinstance(v, (dict, list)):
                child, c_fixed = _redact_trace_obj(
                    v, inherited_op=cur_op, inherited_tool=cur_tool, _depth=_depth + 1,
                )
                out[k] = child
                fixed += c_fixed
            else:
                out[k] = v
        return out, fixed
    if isinstance(obj, list):
        out_list: list[Any] = []
        fixed = 0
        for item in obj:
            child, c_fixed = _redact_trace_obj(
                item, inherited_op=inherited_op, inherited_tool=inherited_tool, _depth=_depth + 1,
            )
            out_list.append(child)
            fixed += c_fixed
        return out_list, fixed
    return obj, 0


def _collect_record_ops(obj: Any, out: set[str], *, _depth: int = 0) -> None:
    if _depth > 16:
        return
    if isinstance(obj, dict):
        for k in ("tool", "op", "action"):
            val = obj.get(k)
            if isinstance(val, str) and val.strip():
                out.add(val.strip().lower())
        args_obj = obj.get("args")
        if isinstance(args_obj, dict):
            _collect_record_ops(args_obj, out, _depth=_depth + 1)
        steps_obj = obj.get("steps")
        if isinstance(steps_obj, list):
            for st in steps_obj:
                _collect_record_ops(st, out, _depth=_depth + 1)
    elif isinstance(obj, list):
        for item in obj:
            _collect_record_ops(item, out, _depth=_depth + 1)


def _record_is_error(rec: Mapping[str, Any]) -> bool:
    if rec.get("ok") is False or rec.get("policy_denied") is True or bool(rec.get("error")):
        return True
    steps = rec.get("steps")
    if isinstance(steps, list):
        for st in steps:
            if isinstance(st, Mapping) and (
                st.get("ok") is False or st.get("policy_denied") is True or bool(st.get("error"))
            ):
                return True
    return False


def _record_duration_ms(rec: Mapping[str, Any]) -> float | None:
    dur = _extract_duration_ms(rec)
    if dur is not None:
        return dur
    steps = rec.get("steps")
    if isinstance(steps, list):
        step_durs = [d for st in steps if isinstance(st, Mapping) and (d := _extract_duration_ms(st)) is not None]
        if step_durs:
            return max(step_durs)
    return None


def filter_trace_file(
    trace_path: str,
    *,
    ops: list[str] | tuple[str, ...] | str | None = None,
    errors_only: bool = False,
    min_ms: float | None = None,
    max_bytes: int = MAX_EXPORT_TRACE_BYTES,
) -> dict[str, Any]:
    """Filter a bounded JSONL trace file by op/tool, errors, and min latency while enforcing redaction."""
    if min_ms is not None:
        if isinstance(min_ms, bool) or not isinstance(min_ms, (int, float)) or not math.isfinite(float(min_ms)) or float(min_ms) < 0.0:
            raise ValueError(f"min_ms must be a finite number >= 0, got {min_ms!r}")
    op_list = parse_op_filter(ops)
    op_set = set(op_list)
    filters_meta = {
        "ops": list(op_list),
        "errors_only": bool(errors_only),
        "min_ms": float(min_ms) if min_ms is not None else None,
    }

    try:
        st = os.stat(trace_path)
        if not stat.S_ISREG(st.st_mode):
            return {
                "ok": False,
                "trace_path": trace_path,
                "total_records": 0,
                "matched_records": 0,
                "dropped_records": 0,
                "redacted_fields_fixed": 0,
                "filters": filters_meta,
                "records": [],
                "errors": [f"Trace path is not a regular file: {trace_path}"],
            }
        if st.st_size > max_bytes:
            return {
                "ok": False,
                "trace_path": trace_path,
                "total_records": 0,
                "matched_records": 0,
                "dropped_records": 0,
                "redacted_fields_fixed": 0,
                "filters": filters_meta,
                "records": [],
                "errors": [f"Trace file exceeds maximum allowed size of {max_bytes} bytes ({st.st_size} bytes)"],
            }
        with open(trace_path, "rb") as fh:
            raw_bytes = fh.read(max_bytes + 1)
        if len(raw_bytes) > max_bytes:
            return {
                "ok": False,
                "trace_path": trace_path,
                "total_records": 0,
                "matched_records": 0,
                "dropped_records": 0,
                "redacted_fields_fixed": 0,
                "filters": filters_meta,
                "records": [],
                "errors": [f"Trace file exceeds maximum allowed size of {max_bytes} bytes"],
            }
        text = raw_bytes.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return {
            "ok": False,
            "trace_path": trace_path,
            "total_records": 0,
            "matched_records": 0,
            "dropped_records": 0,
            "redacted_fields_fixed": 0,
            "filters": filters_meta,
            "records": [],
            "errors": [f"Failed to read trace file: {exc}"],
        }

    total_records = 0
    matched: list[dict[str, Any]] = []
    errors: list[str] = []
    fixed_total = 0

    for lineno, raw_line in enumerate(text.splitlines(), start=1):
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

        total_records += 1
        sanitized, fixed = _redact_trace_obj(rec)
        fixed_total += fixed

        if op_set:
            rec_ops: set[str] = set()
            _collect_record_ops(sanitized, rec_ops)
            if not (rec_ops & op_set):
                continue
        if errors_only and not _record_is_error(sanitized):
            continue
        if min_ms is not None:
            dur = _record_duration_ms(sanitized)
            if dur is None or dur < float(min_ms):
                continue
        matched.append(sanitized)

    if errors:
        return {
            "ok": False,
            "trace_path": trace_path,
            "total_records": total_records,
            "matched_records": len(matched),
            "dropped_records": total_records - len(matched),
            "redacted_fields_fixed": fixed_total,
            "filters": filters_meta,
            "records": [],
            "errors": errors,
        }

    return {
        "ok": True,
        "trace_path": trace_path,
        "total_records": total_records,
        "matched_records": len(matched),
        "dropped_records": total_records - len(matched),
        "redacted_fields_fixed": fixed_total,
        "filters": filters_meta,
        "records": matched,
        "errors": [],
    }


def run_filter_trace(
    trace_path: str,
    *,
    ops: list[str] | tuple[str, ...] | str | None = None,
    errors_only: bool = False,
    min_ms: float | None = None,
    out_path: str | None = None,
    as_json: bool = False,
) -> int:
    """Filter a JSONL trace file and emit JSONL or summary JSON (to stdout or atomic --out)."""
    report = filter_trace_file(trace_path, ops=ops, errors_only=errors_only, min_ms=min_ms)
    if not report["ok"]:
        if as_json:
            print(json.dumps(report, indent=2))
        else:
            for err in report["errors"]:
                print(f"Error: {err}", file=sys.stderr)
        return 1

    records = report["records"]
    if out_path is not None:
        try:
            write_jsonl_atomic(out_path, records)
        except OSError as exc:
            err_msg = f"Failed to write filtered trace to {out_path}: {exc}"
            if as_json:
                print(json.dumps({"ok": False, "trace_path": trace_path, "out_path": out_path, "errors": [err_msg]}, indent=2))
            else:
                print(f"Error: {err_msg}", file=sys.stderr)
            return 1
        if as_json:
            summary = {k: v for k, v in report.items() if k != "records"}
            summary["out_path"] = out_path
            print(json.dumps(summary, indent=2))
        else:
            print(f"Filtered {report['matched_records']}/{report['total_records']} record(s) from {trace_path} to {out_path}")
        return 0

    if as_json:
        print(json.dumps(report, indent=2))
    else:
        for r in records:
            print(json.dumps(r, separators=(",", ":")))
    return 0


VALID_TIMELINE_FORMATS = ("text", "html", "json")


def _derive_step_status(entry: Mapping[str, Any]) -> str:
    """Classify a trace step or record into OK, FAIL, SKIP, or DENY."""
    raw_status = entry.get("status")
    if isinstance(raw_status, str) and raw_status.strip().upper() in ("OK", "FAIL", "SKIP", "DENY"):
        return raw_status.strip().upper()
    err_str = str(entry.get("error") or "")
    if entry.get("policy_denied") is True or "app policy denied" in err_str.lower():
        return "DENY"
    if entry.get("skipped_optional") is True:
        return "SKIP"
    if entry.get("ok") is False or bool(err_str):
        return "FAIL"
    return "OK"


def _summarize_step_target(op: str, args_obj: Mapping[str, Any] | None) -> str:
    """Build a concise, privacy-safe target label from sanitized step args."""
    if not isinstance(args_obj, Mapping):
        return ""
    if op == "launch" and args_obj.get("command") is not None:
        base = extract_command_basename(args_obj["command"])
        return (base or str(args_obj["command"]))[:48]
    if op in ("key", "hotkey", "press"):
        k = args_obj.get("keys") if args_obj.get("keys") is not None else args_obj.get("key")
        if isinstance(k, list):
            return "+".join(str(x) for x in k)[:48]
        if k is not None:
            return str(k)[:48]
    if op == "keys" and isinstance(args_obj.get("sequence"), list):
        seq = args_obj["sequence"]
        return f"{len(seq)} keys"
    if op == "wait_any" and isinstance(args_obj.get("texts"), list):
        return " | ".join(str(x) for x in args_obj["texts"][:3])[:48]
    if op in ("assert_window", "wait_window"):
        parts = [str(args_obj[k]) for k in ("app", "title") if args_obj.get(k)]
        prefix = "absent:" if args_obj.get("absent") else ""
        return (prefix + " / ".join(parts))[:48]
    if op == "wait_stable":
        parts = [f"stable={args_obj.get('stable_ms', 350)}ms"]
        if args_obj.get("scope"):
            parts.append(f"scope={args_obj['scope']}")
        for k in ("app", "title"):
            if args_obj.get(k):
                parts.append(f"{k}={args_obj[k]}")
        if args_obj.get("area"):
            parts.append(f"area={args_obj['area']}")
        return " ".join(parts)[:48]
    if op in ("assert_clipboard", "wait_clipboard"):
        m = str(args_obj.get("match") or ("regex" if args_obj.get("regex") else ("exact" if args_obj.get("exact") else "substring")))
        prefix = "absent:" if args_obj.get("absent") else ""
        return f"{prefix}clipboard({m})"[:48]
    if op == "set_clipboard":
        act = "clear" if (args_obj.get("clear") or str(args_obj.get("action") or "").lower() == "clear") else "set"
        return f"clipboard:{act}"
    if op == "scroll_until":
        direction = str(args_obj.get("direction") or "down").lower()
        prefix = "gone:" if args_obj.get("absent") else ""
        q = str(args_obj.get("text") or args_obj.get("target") or "").strip()
        return f"scroll({direction}):{prefix}{q}"[:48]
    if op == "open_url" and args_obj.get("url"):
        return str(args_obj["url"])[:48]
    if op == "repeat":
        cnt = args_obj.get("count", 1)
        sub = args_obj.get("steps")
        n_sub = len(sub) if isinstance(sub, list) else 0
        return f"{cnt}x ({n_sub} steps)"[:48]
    if op == "wait":
        if args_obj.get("text"):
            return f"text:{args_obj['text']}"[:48]
        if args_obj.get("gone"):
            return f"gone:{args_obj['gone']}"[:48]
        if args_obj.get("app"):
            return f"app:{args_obj['app']}"[:48]
        if args_obj.get("change"):
            return "change"
        if args_obj.get("ms") is not None:
            return f"{args_obj['ms']}ms"[:48]
    for key in ("text", "target", "text_target", "app", "title"):
        val = args_obj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()[:48]
    if args_obj.get("ref") is not None:
        return f"ref[{args_obj['ref']}]"
    if args_obj.get("x") is not None and args_obj.get("y") is not None:
        return f"({args_obj['x']},{args_obj['y']})"
    if args_obj.get("nx") is not None and args_obj.get("ny") is not None:
        return f"n({args_obj['nx']},{args_obj['ny']})"
    if args_obj.get("direction"):
        return str(args_obj["direction"])[:48]
    return ""


def _read_bounded_jsonl(
    path: str,
    *,
    max_bytes: int = MAX_EXPORT_TRACE_BYTES,
) -> tuple[list[tuple[int, dict[str, Any]]], list[str]]:
    """Read a bounded JSONL file strictly, returning ([(lineno, dict), ...], errors)."""
    try:
        st = os.stat(path)
        if not stat.S_ISREG(st.st_mode):
            return [], [f"Trace path is not a regular file: {path}"]
        if st.st_size > max_bytes:
            return [], [f"Trace file exceeds maximum allowed size of {max_bytes} bytes ({st.st_size} bytes)"]
        with open(path, "rb") as fh:
            raw_bytes = fh.read(max_bytes + 1)
        if len(raw_bytes) > max_bytes:
            return [], [f"Trace file exceeds maximum allowed size of {max_bytes} bytes"]
        text = raw_bytes.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return [], [f"Failed to read trace file {path}: {exc}"]

    records: list[tuple[int, dict[str, Any]]] = []
    errors: list[str] = []
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError as exc:
            errors.append(f"{os.path.basename(path)} line {lineno}: invalid JSON ({exc.msg})")
            continue
        if not isinstance(rec, dict):
            errors.append(f"{os.path.basename(path)} line {lineno}: record must be a JSON object")
            continue
        records.append((lineno, rec))
    return records, errors


def build_trace_timeline(
    trace_path: str,
    *,
    max_bytes: int = MAX_EXPORT_TRACE_BYTES,
) -> dict[str, Any]:
    """Parse a JSONL trace file and build a deterministic waterfall timeline payload."""
    records, errors = _read_bounded_jsonl(trace_path, max_bytes=max_bytes)
    if errors:
        return {"ok": False, "path": trace_path, "summary": {}, "steps": [], "errors": errors}

    steps: list[dict[str, Any]] = []
    offset_ms = 0.0

    for rec_idx, (lineno, raw_rec) in enumerate(records):
        rec, _ = _redact_trace_obj(raw_rec)
        rec_ts = rec.get("ts")
        rec_mode = rec.get("mode") if isinstance(rec.get("mode"), str) else None
        nested = rec.get("steps")
        if isinstance(nested, list):
            for s_idx, step_entry in enumerate(nested):
                if not isinstance(step_entry, dict):
                    return {
                        "ok": False,
                        "path": trace_path,
                        "summary": {},
                        "steps": [],
                        "errors": [f"{os.path.basename(trace_path)} line {lineno} step[{s_idx}]: entry must be an object"],
                    }
                op_raw = step_entry.get("op")
                s_args = step_entry.get("args") if isinstance(step_entry.get("args"), dict) else None
                if (not isinstance(op_raw, str) or not op_raw.strip()) and s_args is not None:
                    op_raw = s_args.get("op") or s_args.get("action")
                op_name = str(op_raw).strip().lower() if isinstance(op_raw, str) and op_raw.strip() else "unknown"
                status = _derive_step_status(step_entry)
                dur = _extract_duration_ms(step_entry)
                elapsed = round(dur if dur is not None else 0.0, 3)
                att = step_entry.get("attempts_used")
                attempts_used = att if (isinstance(att, int) and not isinstance(att, bool) and att >= 1) else 1
                err_val = step_entry.get("error") or step_entry.get("skipped_error")
                steps.append({
                    "index": len(steps),
                    "record_index": rec_idx,
                    "ts": rec_ts,
                    "mode": rec_mode,
                    "op": op_name,
                    "target": _summarize_step_target(op_name, s_args if s_args is not None else step_entry),
                    "status": status,
                    "elapsed_ms": elapsed,
                    "offset_ms": round(offset_ms, 3),
                    "pct_of_total": 0.0,
                    "is_slowest": False,
                    "attempts_used": attempts_used,
                    "error": str(err_val) if err_val else None,
                })
                offset_ms += elapsed
        else:
            op_raw = rec.get("op") or rec.get("tool") or rec.get("action")
            s_args = rec.get("args") if isinstance(rec.get("args"), dict) else None
            if (not isinstance(op_raw, str) or not op_raw.strip()) and s_args is not None:
                op_raw = s_args.get("op") or s_args.get("action")
            op_name = str(op_raw).strip().lower() if isinstance(op_raw, str) and op_raw.strip() else "unknown"
            status = _derive_step_status(rec)
            dur = _extract_duration_ms(rec)
            elapsed = round(dur if dur is not None else 0.0, 3)
            att = rec.get("attempts_used")
            attempts_used = att if (isinstance(att, int) and not isinstance(att, bool) and att >= 1) else 1
            err_val = rec.get("error") or rec.get("skipped_error")
            steps.append({
                "index": len(steps),
                "record_index": rec_idx,
                "ts": rec_ts,
                "mode": rec_mode,
                "op": op_name,
                "target": _summarize_step_target(op_name, s_args if s_args is not None else rec),
                "status": status,
                "elapsed_ms": elapsed,
                "offset_ms": round(offset_ms, 3),
                "pct_of_total": 0.0,
                "is_slowest": False,
                "attempts_used": attempts_used,
                "error": str(err_val) if err_val else None,
            })
            offset_ms += elapsed

    if not steps:
        return {
            "ok": False,
            "path": trace_path,
            "summary": {},
            "steps": [],
            "errors": ["Trace file contains no timeline steps"],
        }

    durs = [s["elapsed_ms"] for s in steps]
    sorted_durs = sorted(durs)
    total_ms = round(sum(durs), 3)
    max_ms = round(max(durs), 3)
    slowest_idx = next(i for i, d in enumerate(durs) if round(d, 3) == max_ms)

    ok_count = sum(1 for s in steps if s["status"] == "OK")
    fail_count = sum(1 for s in steps if s["status"] == "FAIL")
    skip_count = sum(1 for s in steps if s["status"] == "SKIP")
    deny_count = sum(1 for s in steps if s["status"] == "DENY")

    for s in steps:
        s["pct_of_total"] = round((s["elapsed_ms"] / total_ms) * 100.0, 2) if total_ms > 0.0 else 0.0
        s["is_slowest"] = s["index"] == slowest_idx

    slowest = steps[slowest_idx]
    summary = {
        "total_steps": len(steps),
        "ok_count": ok_count,
        "fail_count": fail_count,
        "skip_count": skip_count,
        "deny_count": deny_count,
        "total_ms": total_ms,
        "p50_ms": compute_percentile(sorted_durs, 50.0),
        "p95_ms": compute_percentile(sorted_durs, 95.0),
        "max_ms": max_ms,
        "slowest_step": {
            "index": slowest["index"],
            "op": slowest["op"],
            "target": slowest["target"],
            "elapsed_ms": slowest["elapsed_ms"],
            "pct_of_total": slowest["pct_of_total"],
        },
    }
    return {
        "ok": True,
        "path": trace_path,
        "summary": summary,
        "steps": steps,
        "errors": [],
    }


def format_trace_timeline_text(report: Mapping[str, Any], *, bar_width: int = 24) -> str:
    """Render a build_trace_timeline report as a compact terminal ASCII waterfall chart."""
    if not report.get("ok"):
        lines = [f"Trace timeline [ERROR]: {report.get('path')}"]
        for err in report.get("errors", []):
            lines.append(f"  ERROR: {err}")
        return "\n".join(lines)

    sm = report["summary"]
    steps = report["steps"]
    total_ms = float(sm["total_ms"])
    slow = sm["slowest_step"]
    slow_tgt = f" ({slow['target']})" if slow.get("target") else ""

    lines = [
        f"Trace timeline: {report['path']}",
        (
            f"  steps={sm['total_steps']} (OK={sm['ok_count']} FAIL={sm['fail_count']} "
            f"SKIP={sm['skip_count']} DENY={sm['deny_count']}) | "
            f"total={total_ms:.1f}ms p50={sm['p50_ms']}ms p95={sm['p95_ms']}ms max={sm['max_ms']}ms"
        ),
        f"  slowest: #{slow['index']} {slow['op']}{slow_tgt} {slow['elapsed_ms']:.1f}ms ({slow['pct_of_total']:.1f}%)",
        "",
        f"  {'#':<4} {'OP':<16} {'STATUS':<6} {'ELAPSED':>9} {'PCT':>6}  {'WATERFALL':<{bar_width + 2}} TARGET",
    ]
    w = max(8, int(bar_width))
    for s in steps:
        idx_s = f"{s['index']}{'*' if s['is_slowest'] else ''}"
        op_s = str(s["op"])[:16]
        st_s = str(s["status"])
        el_s = f"{s['elapsed_ms']:.1f}ms"
        pct_s = f"{s['pct_of_total']:.1f}%"
        if total_ms > 0.0:
            start_col = min(w - 1, int(round((s["offset_ms"] / total_ms) * w)))
            span = max(1, int(round((s["elapsed_ms"] / total_ms) * w)))
            end_col = min(w, start_col + span)
            if end_col <= start_col:
                start_col = max(0, w - 1)
                end_col = w
            fill_char = "#" if st_s == "OK" else ("!" if st_s in ("FAIL", "DENY") else "~")
            bar = "." * start_col + fill_char * (end_col - start_col) + "." * (w - end_col)
        else:
            bar = "#" + "." * (w - 1)
        tgt = s.get("target") or ""
        if s.get("error"):
            err_snip = str(s["error"])[:42]
            tgt = f"{tgt} [{err_snip}]" if tgt else f"[{err_snip}]"
        lines.append(f"  {idx_s:<4} {op_s:<16} {st_s:<6} {el_s:>9} {pct_s:>6}  |{bar}| {tgt}")
    return "\n".join(lines)


def format_trace_timeline_html(report: Mapping[str, Any]) -> str:
    """Render a self-contained, CSP-clean, XSS-escaped dark/light HTML waterfall timeline."""
    esc = lambda s: html.escape(str(s), quote=True)
    sm = report["summary"]
    steps = report["steps"]
    total_ms = float(sm["total_ms"])
    slow = sm["slowest_step"]

    rows_html: list[str] = []
    for s in steps:
        st_lower = str(s["status"]).lower()
        left_pct = (s["offset_ms"] / total_ms * 100.0) if total_ms > 0.0 else 0.0
        width_pct = (s["elapsed_ms"] / total_ms * 100.0) if total_ms > 0.0 else 100.0
        left_pct = max(0.0, min(99.0, left_pct))
        width_pct = max(1.0, min(100.0 - left_pct, width_pct))
        slow_badge = '<span class="badge badge-slow">SLOWEST</span>' if s["is_slowest"] else ""
        err_html = f'<div class="err-msg">{esc(s["error"])}</div>' if s.get("error") else ""
        target_html = esc(s.get("target") or "")
        rows_html.append(
            f'<tr class="row row-{esc(st_lower)}" data-status="{esc(st_lower)}">'
            f'<td class="num">{int(s["index"])}</td>'
            f'<td class="op"><code>{esc(s["op"])}</code> {slow_badge}</td>'
            f'<td><span class="pill pill-{esc(st_lower)}">{esc(s["status"])}</span></td>'
            f'<td class="num">{s["elapsed_ms"]:.1f} ms</td>'
            f'<td class="num">{s["pct_of_total"]:.1f}%</td>'
            f'<td class="bar-cell"><div class="track"><div class="bar bar-{esc(st_lower)}" '
            f'style="left:{left_pct:.2f}%;width:{width_pct:.2f}%"></div></div></td>'
            f'<td class="target">{target_html}{err_html}</td>'
            f'</tr>'
        )

    title_txt = f"Trace Timeline: {os.path.basename(str(report.get('path') or 'trace.jsonl'))}"
    return "\n".join([
        "<!DOCTYPE html>",
        '<html lang="en">',
        "<head>",
        '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\';">',
        f"<title>{esc(title_txt)}</title>",
        "<style>",
        ":root { --bg:#ffffff; --fg:#18181b; --muted:#52525b; --card:#f4f4f5; --border:#e4e4e7; --track:#e4e4e7; --ok:#16a34a; --fail:#dc2626; --skip:#d97706; --deny:#7c3aed; --accent:#0284c7; }",
        "@media (prefers-color-scheme: dark) { :root { --bg:#09090b; --fg:#f4f4f5; --muted:#a1a1aa; --card:#18181b; --border:#27272a; --track:#27272a; --ok:#22c55e; --fail:#ef4444; --skip:#f59e0b; --deny:#a855f7; --accent:#38bdf8; } }",
        "* { box-sizing: border-box; }",
        "body { margin:0; padding:24px; font:14px/1.45 system-ui,-apple-system,sans-serif; background:var(--bg); color:var(--fg); }",
        "h1 { margin:0 0 4px 0; font-size:20px; }",
        ".subtitle { color:var(--muted); margin:0 0 18px 0; font-family:ui-monospace,SFMono-Regular,monospace; font-size:12px; word-break:break-all; }",
        ".cards { display:grid; grid-template-columns:repeat(auto-fit,minmax(135px,1fr)); gap:10px; margin-bottom:18px; }",
        ".card { background:var(--card); border:1px solid var(--border); border-radius:8px; padding:10px 12px; }",
        ".card .k { font-size:11px; text-transform:uppercase; color:var(--muted); letter-spacing:.04em; }",
        ".card .v { font-size:18px; font-weight:600; margin-top:2px; }",
        ".filters { display:flex; flex-wrap:wrap; gap:8px; margin-bottom:14px; align-items:center; }",
        'input[name="status-filter"] { display:none; }',
        ".filters label { cursor:pointer; padding:4px 10px; border-radius:999px; border:1px solid var(--border); background:var(--card); font-size:12px; color:var(--fg); }",
        "#flt-all:checked ~ .filters label[for=flt-all], #flt-ok:checked ~ .filters label[for=flt-ok], #flt-fail:checked ~ .filters label[for=flt-fail], #flt-skip:checked ~ .filters label[for=flt-skip], #flt-deny:checked ~ .filters label[for=flt-deny] { border-color:var(--accent); color:var(--accent); font-weight:600; }",
        "#flt-ok:checked ~ .table-wrap tbody tr:not(.row-ok) { display:none; }",
        "#flt-fail:checked ~ .table-wrap tbody tr:not(.row-fail) { display:none; }",
        "#flt-skip:checked ~ .table-wrap tbody tr:not(.row-skip) { display:none; }",
        "#flt-deny:checked ~ .table-wrap tbody tr:not(.row-deny) { display:none; }",
        ".table-wrap { overflow-x:auto; border:1px solid var(--border); border-radius:8px; }",
        "table { width:100%; border-collapse:collapse; }",
        "th, td { padding:8px 10px; border-bottom:1px solid var(--border); text-align:left; vertical-align:middle; }",
        "th { background:var(--card); font-size:12px; color:var(--muted); font-weight:600; }",
        "td.num { text-align:right; font-variant-numeric:tabular-nums; white-space:nowrap; }",
        "td.op { white-space:nowrap; }",
        "td.bar-cell { min-width:180px; width:28%; }",
        ".track { position:relative; height:12px; background:var(--track); border-radius:4px; overflow:hidden; }",
        ".bar { position:absolute; top:0; bottom:0; border-radius:4px; }",
        ".bar-ok { background:var(--ok); } .bar-fail { background:var(--fail); } .bar-skip { background:var(--skip); } .bar-deny { background:var(--deny); }",
        ".pill { display:inline-block; padding:1px 7px; border-radius:999px; font-size:11px; font-weight:600; color:#fff; }",
        ".pill-ok { background:var(--ok); } .pill-fail { background:var(--fail); } .pill-skip { background:var(--skip); } .pill-deny { background:var(--deny); }",
        ".badge-slow { display:inline-block; margin-left:4px; padding:1px 5px; border-radius:4px; font-size:10px; font-weight:600; background:var(--accent); color:#fff; }",
        ".err-msg { color:var(--fail); font-size:12px; margin-top:2px; font-family:ui-monospace,SFMono-Regular,monospace; }",
        "</style>",
        "</head>",
        "<body>",
        f"<h1>{esc(title_txt)}</h1>",
        f'<p class="subtitle">{esc(report.get("path") or "")}</p>',
        '<div class="cards">',
        f'<div class="card"><div class="k">Total Steps</div><div class="v">{int(sm["total_steps"])}</div></div>',
        f'<div class="card"><div class="k">OK / FAIL / SKIP / DENY</div><div class="v">{int(sm["ok_count"])} / {int(sm["fail_count"])} / {int(sm["skip_count"])} / {int(sm["deny_count"])}</div></div>',
        f'<div class="card"><div class="k">Total Duration</div><div class="v">{total_ms:.1f} ms</div></div>',
        f'<div class="card"><div class="k">p50 / p95</div><div class="v">{esc(sm["p50_ms"])} / {esc(sm["p95_ms"])} ms</div></div>',
        f'<div class="card"><div class="k">Slowest Step</div><div class="v">#{int(slow["index"])} {esc(slow["op"])} ({slow["elapsed_ms"]:.1f} ms)</div></div>',
        "</div>",
        '<input type="radio" name="status-filter" id="flt-all" checked>',
        '<input type="radio" name="status-filter" id="flt-ok">',
        '<input type="radio" name="status-filter" id="flt-fail">',
        '<input type="radio" name="status-filter" id="flt-skip">',
        '<input type="radio" name="status-filter" id="flt-deny">',
        '<div class="filters">',
        f'<label for="flt-all">All ({int(sm["total_steps"])})</label>',
        f'<label for="flt-ok">OK ({int(sm["ok_count"])})</label>',
        f'<label for="flt-fail">FAIL ({int(sm["fail_count"])})</label>',
        f'<label for="flt-skip">SKIP ({int(sm["skip_count"])})</label>',
        f'<label for="flt-deny">DENY ({int(sm["deny_count"])})</label>',
        "</div>",
        '<div class="table-wrap">',
        "<table>",
        "<thead><tr><th>#</th><th>Op</th><th>Status</th><th>Elapsed</th><th>% Total</th><th>Waterfall</th><th>Target</th></tr></thead>",
        "<tbody>",
        *rows_html,
        "</tbody>",
        "</table>",
        "</div>",
        "</body>",
        "</html>",
        "",
    ])


def _write_text_atomic(out_path: str, content: str) -> None:
    target = os.path.abspath(out_path)
    if os.path.isdir(target):
        raise IsADirectoryError(f"Output path is a directory: {out_path}")
    parent = os.path.dirname(target)
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)
    data = content.encode("utf-8")
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=parent or ".",
            prefix=".computer-use-timeline-",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = tmp.name
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def run_trace_timeline(
    trace_path: str,
    *,
    fmt: str = "text",
    out_path: str | None = None,
) -> int:
    """Build and render a trace waterfall timeline in text, html, or json (stdout or atomic --output)."""
    fmt_l = (fmt or "text").strip().lower()
    if fmt_l not in VALID_TIMELINE_FORMATS:
        print(f"Error: unsupported timeline format {fmt!r}", file=sys.stderr)
        return 2

    report = build_trace_timeline(trace_path)
    if not report["ok"]:
        if fmt_l == "json":
            print(json.dumps(report, indent=2))
        else:
            for err in report.get("errors", []):
                print(f"Error: {err}", file=sys.stderr)
        return 1

    if fmt_l == "json":
        rendered = json.dumps(report, indent=2) + "\n"
    elif fmt_l == "html":
        rendered = format_trace_timeline_html(report)
    else:
        rendered = format_trace_timeline_text(report) + "\n"

    if out_path is not None:
        try:
            _write_text_atomic(out_path, rendered)
        except OSError as exc:
            err_msg = f"Failed to write timeline to {out_path}: {exc}"
            if fmt_l == "json":
                print(json.dumps({"ok": False, "path": trace_path, "out_path": out_path, "errors": [err_msg]}, indent=2))
            else:
                print(f"Error: {err_msg}", file=sys.stderr)
            return 1
        if fmt_l == "json":
            print(json.dumps({
                "ok": True,
                "path": trace_path,
                "out_path": out_path,
                "format": fmt_l,
                "summary": report["summary"],
            }, indent=2))
        else:
            print(f"Wrote {fmt_l} timeline ({report['summary']['total_steps']} steps) to {out_path}")
        return 0

    sys.stdout.write(rendered)
    return 0


def _merge_dedupe_key(rec: Mapping[str, Any]) -> tuple[Any, ...]:
    """Build a deterministic deduplication key for (ts, op, step, status, elapsed_ms)."""
    ts_val = rec.get("ts")
    ts_norm = str(ts_val) if ts_val is not None else ""
    status = _derive_step_status(rec)
    dur = _extract_duration_ms(rec)
    elapsed = round(dur, 3) if dur is not None else None
    steps = rec.get("steps")
    if isinstance(steps, list):
        step_sig = tuple(
            (
                st.get("step") if isinstance(st, Mapping) else None,
                str((st.get("op") or (st.get("args") or {}).get("op") or "") if isinstance(st, Mapping) else "").strip().lower(),
                _derive_step_status(st) if isinstance(st, Mapping) else "",
                round(_extract_duration_ms(st), 3) if (isinstance(st, Mapping) and _extract_duration_ms(st) is not None) else None,
            )
            for st in steps
        )
        return (ts_norm, step_sig, status, elapsed)
    op_raw = rec.get("op") or rec.get("tool") or rec.get("action") or ""
    op_norm = str(op_raw).strip().lower()
    step_num = rec.get("step")
    return (ts_norm, op_norm, step_num, status, elapsed)


def merge_trace_files(
    paths: list[str] | tuple[str, ...],
    *,
    dedupe: bool = False,
    max_bytes_per_file: int = MAX_EXPORT_TRACE_BYTES,
) -> dict[str, Any]:
    """Merge 2+ JSONL trace files in chronological order with stable tie-breaks and optional dedupe."""
    file_list = list(paths)
    if len(file_list) < 2:
        return {
            "ok": False,
            "input_files": file_list,
            "total_input_records": 0,
            "emitted_records": 0,
            "duplicates_dropped": 0,
            "records": [],
            "errors": ["--merge-traces requires at least 2 trace files"],
        }

    entries: list[tuple[tuple[int, float, int, int], dict[str, Any]]] = []
    errors: list[str] = []
    total_input = 0

    for file_idx, fpath in enumerate(file_list):
        recs, f_errs = _read_bounded_jsonl(fpath, max_bytes=max_bytes_per_file)
        if f_errs:
            errors.extend(f_errs)
            continue
        base_name = os.path.basename(fpath)
        for lineno, raw_rec in recs:
            total_input += 1
            sanitized, _ = _redact_trace_obj(raw_rec)
            if not sanitized.get("source_trace"):
                sanitized["source_trace"] = base_name
            epoch, _ = _parse_audit_ts(sanitized.get("ts"))
            sort_key = (0 if epoch is not None else 1, epoch if epoch is not None else 0.0, file_idx, lineno)
            entries.append((sort_key, sanitized))

    if errors:
        return {
            "ok": False,
            "input_files": file_list,
            "total_input_records": total_input,
            "emitted_records": 0,
            "duplicates_dropped": 0,
            "records": [],
            "errors": errors,
        }

    entries.sort(key=lambda item: item[0])

    merged: list[dict[str, Any]] = []
    seen_keys: set[tuple[Any, ...]] = set()
    duplicates_dropped = 0
    for _, rec in entries:
        if dedupe:
            dk = _merge_dedupe_key(rec)
            if dk in seen_keys:
                duplicates_dropped += 1
                continue
            seen_keys.add(dk)
        merged.append(rec)

    return {
        "ok": True,
        "input_files": file_list,
        "total_input_records": total_input,
        "emitted_records": len(merged),
        "duplicates_dropped": duplicates_dropped,
        "records": merged,
        "errors": [],
    }


def run_merge_traces(
    paths: list[str] | tuple[str, ...],
    *,
    dedupe: bool = False,
    out_path: str | None = None,
    as_json: bool = False,
) -> int:
    """Merge trace files and emit clean JSONL to stdout or atomic --output (or summary JSON with --json)."""
    report = merge_trace_files(paths, dedupe=dedupe)
    if not report["ok"]:
        if as_json:
            print(json.dumps(report, indent=2))
        else:
            for err in report["errors"]:
                print(f"Error: {err}", file=sys.stderr)
        return 1

    records = report["records"]
    if out_path is not None:
        try:
            write_jsonl_atomic(out_path, records)
        except OSError as exc:
            err_msg = f"Failed to write merged trace to {out_path}: {exc}"
            if as_json:
                print(json.dumps({"ok": False, "input_files": list(paths), "out_path": out_path, "errors": [err_msg]}, indent=2))
            else:
                print(f"Error: {err_msg}", file=sys.stderr)
            return 1
        if as_json:
            summary = {k: v for k, v in report.items() if k != "records"}
            summary["out_path"] = out_path
            print(json.dumps(summary, indent=2))
        else:
            dup_part = f" (dropped {report['duplicates_dropped']} duplicate(s))" if dedupe else ""
            print(f"Merged {report['emitted_records']} record(s) from {len(paths)} trace files to {out_path}{dup_part}")
        return 0

    if as_json:
        print(json.dumps(report, indent=2))
    else:
        for r in records:
            print(json.dumps(r, separators=(",", ":")))
    return 0
