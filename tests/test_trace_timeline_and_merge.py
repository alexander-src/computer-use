"""Headless cross-platform unit and CLI tests for --trace-timeline and --merge-traces."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import trace_stats  # noqa: E402


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPTS / "computer_use_mcp.py"), *args],
        capture_output=True,
        text=True,
        timeout=15,
    )


def _write_jsonl(path: str, records: list[dict[str, Any]]) -> None:
    Path(path).write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")


def _sample_trace() -> list[dict[str, Any]]:
    return [
        {
            "schema_version": 1,
            "ts": "2026-11-30T08:00:01.000Z",
            "mode": "foreground",
            "step_count": 4,
            "ok": False,
            "elapsed_ms": 150.0,
            "steps": [
                {"step": 0, "op": "click", "ok": True, "elapsed_ms": 10.0, "args": {"op": "click", "text": "File"}},
                {"step": 1, "op": "click", "ok": True, "elapsed_ms": 20.0, "skipped_optional": True, "skipped_error": "not found", "args": {"op": "click", "text": "Dismiss", "optional": True}},
                {"step": 2, "op": "wait_and_click", "ok": False, "elapsed_ms": 80.0, "error": "timed out waiting for Save", "args": {"op": "wait_and_click", "text": "Save"}},
                {"step": 3, "op": "launch", "ok": False, "elapsed_ms": 40.0, "policy_denied": True, "error": "App policy denied launch", "args": {"op": "launch", "command": "1password"}},
            ],
        }
    ]


class TestTraceTimelineCLI(unittest.TestCase):
    def test_timeline_text_waterfall_statuses_offsets_and_slowest(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tf = os.path.join(td, "trace.jsonl")
            _write_jsonl(tf, _sample_trace())

            r = _run_cli("--trace-timeline", tf)
            self.assertEqual(r.returncode, 0, msg=r.stderr)
            out = r.stdout
            self.assertIn("Trace timeline:", out)
            self.assertIn("steps=4 (OK=1 FAIL=1 SKIP=1 DENY=1)", out)
            self.assertIn("total=150.0ms", out)
            self.assertIn("slowest: #2 wait_and_click (Save) 80.0ms (53.3%)", out)
            self.assertIn("2*", out)
            self.assertIn("SKIP", out)
            self.assertIn("DENY", out)
            self.assertIn("|", out)
            self.assertNotIn("\u2014", out)
            self.assertNotIn("\u2013", out)

    def test_timeline_json_schema_offsets_percentages_and_flat_records(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tf = os.path.join(td, "trace.jsonl")
            _write_jsonl(tf, _sample_trace())

            r_fmt = _run_cli("--trace-timeline", tf, "--format", "json")
            self.assertEqual(r_fmt.returncode, 0, msg=r_fmt.stderr)
            rep = json.loads(r_fmt.stdout)
            self.assertTrue(rep["ok"])
            sm = rep["summary"]
            self.assertEqual(sm["total_steps"], 4)
            self.assertEqual((sm["ok_count"], sm["fail_count"], sm["skip_count"], sm["deny_count"]), (1, 1, 1, 1))
            self.assertEqual(sm["total_ms"], 150.0)
            self.assertEqual(sm["max_ms"], 80.0)
            self.assertEqual(sm["slowest_step"]["index"], 2)

            steps = rep["steps"]
            self.assertEqual([s["offset_ms"] for s in steps], [0.0, 10.0, 30.0, 110.0])
            self.assertEqual([s["status"] for s in steps], ["OK", "SKIP", "FAIL", "DENY"])
            self.assertEqual([s["is_slowest"] for s in steps], [False, False, True, False])
            self.assertAlmostEqual(steps[2]["pct_of_total"], 53.33, places=2)

            # --json shorthand produces the exact same JSON payload
            r_json = _run_cli("--trace-timeline", tf, "--json")
            self.assertEqual(r_json.returncode, 0, msg=r_json.stderr)
            self.assertEqual(json.loads(r_json.stdout), rep)

            # Flat single-step trace records also render cleanly
            flat_tf = os.path.join(td, "flat.jsonl")
            _write_jsonl(flat_tf, [
                {"ts": 1732940001.0, "op": "click", "ok": True, "elapsed_ms": 15.0, "x": 10, "y": 20},
                {"ts": 1732940002.0, "op": "wait", "ok": True, "elapsed_ms": 35.0, "ms": 35},
            ])
            r_flat = _run_cli("--trace-timeline", flat_tf, "--format", "json")
            self.assertEqual(r_flat.returncode, 0, msg=r_flat.stderr)
            rep_flat = json.loads(r_flat.stdout)
            self.assertEqual(rep_flat["summary"]["total_steps"], 2)
            self.assertEqual(rep_flat["steps"][1]["offset_ms"], 15.0)
            self.assertTrue(rep_flat["steps"][1]["is_slowest"])

    def test_timeline_html_csp_dark_light_and_strict_xss_escaping(self) -> None:
        xss_target = '<script>alert("xss")</script>'
        xss_error = '<img src=x onerror="evil()"> & "quote"'
        with tempfile.TemporaryDirectory() as td:
            tf = os.path.join(td, "xss.jsonl")
            _write_jsonl(tf, [
                {
                    "ts": "2026-11-30T08:00:00Z",
                    "mode": "foreground",
                    "step_count": 1,
                    "ok": False,
                    "elapsed_ms": 25.0,
                    "steps": [
                        {
                            "step": 0,
                            "op": "click",
                            "ok": False,
                            "elapsed_ms": 25.0,
                            "error": xss_error,
                            "args": {"op": "click", "text": xss_target},
                        }
                    ],
                }
            ])

            r = _run_cli("--trace-timeline", tf, "--format", "html")
            self.assertEqual(r.returncode, 0, msg=r.stderr)
            doc = r.stdout
            self.assertIn("<!DOCTYPE html>", doc)
            self.assertIn("Content-Security-Policy", doc)
            self.assertIn("prefers-color-scheme: dark", doc)
            self.assertNotIn("<script>", doc)
            self.assertNotIn("<img src=x", doc)
            self.assertIn("&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;", doc)
            self.assertIn("&lt;img src=x onerror=&quot;evil()&quot;&gt;", doc)
            self.assertNotIn("\u2014", doc)

    def test_timeline_output_atomic_file_write_and_redaction(self) -> None:
        raw_secret = "TIMELINE_UNREDACTED_SECRET_42"
        with tempfile.TemporaryDirectory() as td:
            tf = os.path.join(td, "sec.jsonl")
            out_dir = os.path.join(td, "reports")
            out_html = os.path.join(out_dir, "timeline.html")
            out_json = os.path.join(out_dir, "timeline.json")
            _write_jsonl(tf, [
                {
                    "ts": "2026-11-30T08:00:00Z",
                    "mode": "foreground",
                    "step_count": 1,
                    "ok": True,
                    "elapsed_ms": 18.0,
                    "steps": [{"step": 0, "op": "type", "ok": True, "elapsed_ms": 18.0, "args": {"op": "type", "text": raw_secret}}],
                }
            ])

            r_html = _run_cli("--trace-timeline", tf, "--format", "html", "--output", out_html)
            self.assertEqual(r_html.returncode, 0, msg=r_html.stderr)
            html_content = Path(out_html).read_text(encoding="utf-8")
            self.assertNotIn(raw_secret, html_content)
            self.assertIn(f"&lt;redacted:{len(raw_secret)} chars&gt;", html_content)

            r_json = _run_cli("--trace-timeline", tf, "--format", "json", "--output", out_json)
            self.assertEqual(r_json.returncode, 0, msg=r_json.stderr)
            summary = json.loads(r_json.stdout)
            self.assertTrue(summary["ok"])
            self.assertEqual(summary["out_path"], out_json)
            json_content = Path(out_json).read_text(encoding="utf-8")
            self.assertNotIn(raw_secret, json_content)
            self.assertEqual(sorted(os.listdir(out_dir)), ["timeline.html", "timeline.json"])

    def test_timeline_errors_missing_empty_malformed_and_flag_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            good_tf = os.path.join(td, "good.jsonl")
            _write_jsonl(good_tf, _sample_trace())
            empty_tf = os.path.join(td, "empty.jsonl")
            Path(empty_tf).write_text("\n", encoding="utf-8")
            bad_tf = os.path.join(td, "bad.jsonl")
            Path(bad_tf).write_text("{not valid json\n", encoding="utf-8")

            self.assertEqual(_run_cli("--trace-timeline", os.path.join(td, "missing.jsonl")).returncode, 1)
            self.assertEqual(_run_cli("--trace-timeline", td).returncode, 1)
            self.assertEqual(_run_cli("--trace-timeline", empty_tf).returncode, 1)
            self.assertEqual(_run_cli("--trace-timeline", bad_tf).returncode, 1)
            self.assertEqual(_run_cli("--trace-timeline", good_tf, "--output", td).returncode, 1)

            # Flag guards exit 2
            self.assertEqual(_run_cli("--format", "html").returncode, 2)
            self.assertEqual(_run_cli("--trace-timeline", good_tf, "--format", "html", "--json").returncode, 2)


class TestMergeTracesCLI(unittest.TestCase):
    def test_merge_traces_chronological_sort_tie_break_and_source_trace_tagging(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            f1 = os.path.join(td, "run_b.jsonl")
            f2 = os.path.join(td, "run_a.jsonl")
            f3 = os.path.join(td, "run_c.jsonl")

            # Deliberately out-of-order across files, with tie at 08:00:02Z and pre-existing source_trace
            _write_jsonl(f1, [
                {"ts": "2026-11-30T08:00:05.000Z", "op": "click", "step": 0, "ok": True, "elapsed_ms": 10.0},
                {"ts": "2026-11-30T08:00:02.000Z", "op": "type", "step": 1, "ok": True, "elapsed_ms": 20.0},
            ])
            _write_jsonl(f2, [
                {"ts": "2026-11-30T08:00:01.000Z", "op": "launch", "step": 0, "ok": True, "elapsed_ms": 30.0},
                {"ts": "2026-11-30T08:00:02.000Z", "op": "wait", "step": 1, "ok": True, "elapsed_ms": 15.0},
            ])
            _write_jsonl(f3, [
                {"ts": "2026-11-30T08:00:03.000Z", "op": "assert_text", "step": 0, "ok": True, "elapsed_ms": 5.0, "source_trace": "custom-origin.jsonl"},
            ])

            r = _run_cli("--merge-traces", f1, f2, f3)
            self.assertEqual(r.returncode, 0, msg=r.stderr)
            recs = [json.loads(ln) for ln in r.stdout.splitlines() if ln.strip()]
            self.assertEqual(len(recs), 5)
            # Chronological order; at 08:00:02Z tie breaks by input file order (f1 before f2)
            self.assertEqual([x["op"] for x in recs], ["launch", "type", "wait", "assert_text", "click"])
            self.assertEqual(
                [x["source_trace"] for x in recs],
                ["run_a.jsonl", "run_b.jsonl", "run_a.jsonl", "custom-origin.jsonl", "run_b.jsonl"],
            )

    def test_merge_traces_dedupe_drops_exact_duplicates_keeps_distinct(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            f1 = os.path.join(td, "t1.jsonl")
            f2 = os.path.join(td, "t2.jsonl")
            dup_flat = {"ts": "2026-11-30T08:00:01.000Z", "op": "click", "step": 0, "ok": True, "elapsed_ms": 12.0}
            dup_nested = {
                "ts": "2026-11-30T08:00:02.000Z",
                "mode": "foreground",
                "step_count": 1,
                "ok": True,
                "elapsed_ms": 25.0,
                "steps": [{"step": 0, "op": "wait_any", "ok": True, "elapsed_ms": 25.0, "args": {"op": "wait_any", "texts": ["OK"]}}],
            }
            distinct_same_ts = {"ts": "2026-11-30T08:00:01.000Z", "op": "click", "step": 0, "ok": False, "elapsed_ms": 12.0}

            _write_jsonl(f1, [dup_flat, dup_nested])
            _write_jsonl(f2, [dup_flat, dup_nested, distinct_same_ts])

            # Without --dedupe: all 5 kept
            r_all = _run_cli("--merge-traces", f1, f2, "--json")
            self.assertEqual(r_all.returncode, 0, msg=r_all.stderr)
            d_all = json.loads(r_all.stdout)
            self.assertEqual(d_all["emitted_records"], 5)
            self.assertEqual(d_all["duplicates_dropped"], 0)

            # With --dedupe: 2 exact duplicates dropped, distinct status record preserved
            r_dedup = _run_cli("--merge-traces", f1, f2, "--dedupe", "--json")
            self.assertEqual(r_dedup.returncode, 0, msg=r_dedup.stderr)
            d_dedup = json.loads(r_dedup.stdout)
            self.assertEqual(d_dedup["emitted_records"], 3)
            self.assertEqual(d_dedup["duplicates_dropped"], 2)

    def test_merge_traces_output_atomic_and_roundtrip_into_timeline_and_stats(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            f1 = os.path.join(td, "part1.jsonl")
            f2 = os.path.join(td, "part2.jsonl")
            out_dir = os.path.join(td, "merged_out")
            out_p = os.path.join(out_dir, "combined.jsonl")

            _write_jsonl(f1, [
                {
                    "schema_version": 1,
                    "ts": "2026-11-30T08:00:01.000Z",
                    "mode": "foreground",
                    "step_count": 1,
                    "ok": True,
                    "elapsed_ms": 15.0,
                    "steps": [{"step": 0, "op": "click", "ok": True, "elapsed_ms": 15.0, "args": {"op": "click", "text": "Open"}}],
                }
            ])
            _write_jsonl(f2, [
                {
                    "schema_version": 1,
                    "ts": "2026-11-30T08:00:02.000Z",
                    "mode": "foreground",
                    "step_count": 1,
                    "ok": True,
                    "elapsed_ms": 45.0,
                    "steps": [{"step": 0, "op": "assert_text", "ok": True, "elapsed_ms": 45.0, "args": {"op": "assert_text", "text": "Done"}}],
                }
            ])

            r = _run_cli("--merge-traces", f1, f2, "--output", out_p, "--json")
            self.assertEqual(r.returncode, 0, msg=r.stderr)
            summary = json.loads(r.stdout)
            self.assertTrue(summary["ok"])
            self.assertEqual(summary["emitted_records"], 2)
            self.assertEqual(os.listdir(out_dir), ["combined.jsonl"])

            # Merged file works seamlessly with --trace-stats and --trace-timeline
            r_stats = _run_cli("--trace-stats", out_p, "--json")
            self.assertEqual(r_stats.returncode, 0, msg=r_stats.stderr)
            self.assertEqual(json.loads(r_stats.stdout)["total_events"], 2)

            r_tl = _run_cli("--trace-timeline", out_p, "--format", "json")
            self.assertEqual(r_tl.returncode, 0, msg=r_tl.stderr)
            tl = json.loads(r_tl.stdout)
            self.assertEqual(tl["summary"]["total_steps"], 2)
            self.assertEqual(tl["summary"]["total_ms"], 60.0)

    def test_merge_traces_redacts_secrets_and_handles_missing_timestamps(self) -> None:
        secret = "MERGE_LEAK_SECRET_77"
        with tempfile.TemporaryDirectory() as td:
            f1 = os.path.join(td, "a.jsonl")
            f2 = os.path.join(td, "b.jsonl")
            _write_jsonl(f1, [{"op": "wait", "step": 0, "ok": True, "elapsed_ms": 5.0}])
            _write_jsonl(f2, [{"ts": "2026-11-30T08:00:01.000Z", "op": "type", "step": 0, "ok": True, "elapsed_ms": 10.0, "text": secret}])

            r = _run_cli("--merge-traces", f1, f2)
            self.assertEqual(r.returncode, 0, msg=r.stderr)
            self.assertNotIn(secret, r.stdout)
            recs = [json.loads(ln) for ln in r.stdout.splitlines() if ln.strip()]
            # Timestamped record sorts before record without ts
            self.assertEqual([x["op"] for x in recs], ["type", "wait"])
            self.assertEqual(recs[0]["text"], f"<redacted:{len(secret)} chars>")

    def test_merge_traces_errors_lt_2_files_missing_malformed_and_dangling_dedupe(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            f1 = os.path.join(td, "ok.jsonl")
            bad = os.path.join(td, "bad.jsonl")
            out_p = os.path.join(td, "never_written.jsonl")
            _write_jsonl(f1, [{"ts": "2026-11-30T08:00:01Z", "op": "click", "ok": True, "elapsed_ms": 5.0}])
            Path(bad).write_text("{broken json\n", encoding="utf-8")

            # <2 files and dangling --dedupe -> exit 2
            self.assertEqual(_run_cli("--merge-traces", f1).returncode, 2)
            self.assertEqual(_run_cli("--dedupe").returncode, 2)

            # Missing file, malformed file, directory --output -> exit 1 (and --output not created on failure)
            self.assertEqual(_run_cli("--merge-traces", f1, os.path.join(td, "missing.jsonl"), "--output", out_p).returncode, 1)
            self.assertFalse(os.path.exists(out_p))
            self.assertEqual(_run_cli("--merge-traces", f1, bad, "--output", out_p).returncode, 1)
            self.assertFalse(os.path.exists(out_p))
            self.assertEqual(_run_cli("--merge-traces", f1, f1, "--output", td).returncode, 1)


if __name__ == "__main__":
    unittest.main()
