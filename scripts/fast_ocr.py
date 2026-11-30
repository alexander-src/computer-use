"""In-process parallel local OCR engine (ctypes libtesseract) for zero-round-trip text clicking.

Why this exists:
Chromium, Electron, VS Code, Brave, Discord, Spotify, and games often expose 0 accessibility
elements on Linux/Windows/macOS. Without local OCR, clicking a button labeled "Settings" or
"Export" requires uploading a screenshot to a cloud LLM (2-4s), guessing grid coordinates, and
re-screenshotting. With 8-strip parallel libtesseract (~80-165 ms full 1080p, ~30-55 ms modal
crop, ~4-12 ms tiny bbox, 0.08 ms cached), `desktop_act` resolves exact word and multi-word
phrase bounding boxes locally and executes multi-step `click(text=...)` + `wait_and_click` +
`wait(text=...)` + `wait(gone=...)` chains in a fraction of a second with zero extra LLM turns.
"""

from __future__ import annotations

import atexit
import ctypes
import ctypes.util
import difflib
import hashlib
import io
import json
import math
import mmap
import os
import select
import subprocess
import sys
import threading
import time
import weakref
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

import numpy as np


def _normalize_token(s: str, *, case_sensitive: bool = False) -> str:
    src = s if case_sensitive else s.lower()
    return "".join(ch for ch in src if ch.isalnum() or ch in ("-", "_", ".", "/"))


def _has_alnum(s: str) -> bool:
    return any(ch.isalnum() for ch in s)


def _omp_is_clean() -> bool:
    """Return True if libgomp in this process initialized with OMP_THREAD_LIMIT=1 (no OpenMP thrashing)."""
    if sys.platform in ("win32", "darwin"):
        return True
    if os.environ.get("COMPUTER_USE_OCR_INPROCESS", "").strip() == "1":
        return True
    if os.environ.get("_AGCU_OMP_CLEAN") == "1":
        return True
    try:
        with open("/proc/self/environ", "rb") as f:
            raw = f.read()
        if b"OMP_THREAD_LIMIT=1\x00" in raw or raw.endswith(b"OMP_THREAD_LIMIT=1"):
            return True
    except OSError:
        return True
    return False


def _silence_leptonica() -> None:
    """Suppress noisy Leptonica C stderr messages (e.g. boxClipToRectangle on thin UI borders)."""
    if sys.platform == "win32":
        cands = [ctypes.util.find_library("leptonica"), "leptonica-1.84.1.dll", "liblept-5.dll"]
    elif sys.platform == "darwin":
        cands = [
            ctypes.util.find_library("leptonica"),
            "/opt/homebrew/lib/libleptonica.dylib",
            "/usr/local/lib/libleptonica.dylib",
        ]
    else:
        cands = [
            ctypes.util.find_library("leptonica"),
            ctypes.util.find_library("lept"),
            "libleptonica.so.6",
            "liblept.so.5",
        ]
    for name in cands:
        if not name:
            continue
        try:
            lept = ctypes.CDLL(name)
            if hasattr(lept, "setMsgSeverity"):
                lept.setMsgSeverity.argtypes = [ctypes.c_int]
                lept.setMsgSeverity.restype = ctypes.c_int
                lept.setMsgSeverity(6)  # L_SEVERITY_NONE
                return
        except OSError:
            continue


def _sanitize_ocr_words(words: Any) -> list[dict[str, Any]]:
    """Filter and normalize OCR word boxes (dict or [x, y, w, h, text[, conf]]), dropping degenerate entries."""
    if not isinstance(words, (list, tuple)) or not words:
        return []
    clean: list[dict[str, Any]] = []
    for item in words:
        if isinstance(item, dict):
            raw_text = item.get("text")
            rx, ry, rw, rh = item.get("x"), item.get("y"), item.get("w"), item.get("h")
            raw_conf = item.get("conf", 0.0)
        elif isinstance(item, (list, tuple)) and len(item) in (5, 6):
            rx, ry, rw, rh, raw_text = item[0], item[1], item[2], item[3], item[4]
            raw_conf = item[5] if len(item) == 6 else 0.0
        else:
            continue
        if not isinstance(raw_text, str):
            continue
        text = raw_text.strip()
        if not text:
            continue
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in (rx, ry, rw, rh)):
            continue
        fx, fy, fw, fh = float(rx), float(ry), float(rw), float(rh)
        if not (math.isfinite(fx) and math.isfinite(fy) and math.isfinite(fw) and math.isfinite(fh)):
            continue
        if fw <= 0.0 or fh <= 0.0:
            continue
        if isinstance(raw_conf, bool) or not isinstance(raw_conf, (int, float)):
            conf = 0.0
        else:
            fconf = float(raw_conf)
            conf = fconf if math.isfinite(fconf) else 0.0
        x_i = int(round(fx))
        y_i = int(round(fy))
        w_i = max(1, int(round(fw)))
        h_i = max(1, int(round(fh)))
        clean.append({"text": text, "x": x_i, "y": y_i, "w": w_i, "h": h_i, "conf": conf})
    return clean


VALID_NEAR_DIRECTIONS = frozenset({"any", "right", "left", "below", "above"})
DEFAULT_NEAR_MAX_DIST = 400.0


def validate_occurrence(occurrence: Any) -> int | None:
    """Validate optional 1-based (or negative-from-end) occurrence index, rejecting 0 and booleans."""
    if occurrence is None:
        return None
    if isinstance(occurrence, bool) or not isinstance(occurrence, int):
        raise ValueError(f"occurrence must be a non-zero integer, got {occurrence!r}")
    if occurrence == 0:
        raise ValueError("occurrence must be non-zero (1-based index, or negative from end)")
    return int(occurrence)


def normalize_near_spec(near: Any) -> dict[str, Any] | None:
    """Validate and normalize a spatial anchor spec (string shorthand or {text, direction?, max_dist?, occurrence?})."""
    if near is None:
        return None
    if isinstance(near, str):
        anchor_text = near.strip()
        if not anchor_text:
            raise ValueError("'near' anchor text must be a non-empty string")
        return {
            "text": anchor_text,
            "direction": "any",
            "max_dist": DEFAULT_NEAR_MAX_DIST,
            "occurrence": None,
        }
    if not isinstance(near, dict):
        raise ValueError("'near' must be a string or object {text, direction?, max_dist?}")
    raw_text = near.get("text")
    if not isinstance(raw_text, str) or not raw_text.strip():
        raise ValueError("near.text must be a non-empty string")
    raw_dir = near.get("direction")
    if raw_dir is None:
        direction = "any"
    elif isinstance(raw_dir, str):
        direction = raw_dir.strip().lower() or "any"
    else:
        raise ValueError(f"near.direction must be a string, got {type(raw_dir).__name__}")
    if direction not in VALID_NEAR_DIRECTIONS:
        raise ValueError(
            f"Unsupported near.direction: {direction!r} (expected one of: any, right, left, below, above)"
        )
    raw_dist = near.get("max_dist")
    if raw_dist is None:
        max_dist = DEFAULT_NEAR_MAX_DIST
    elif isinstance(raw_dist, bool) or not isinstance(raw_dist, (int, float)):
        raise ValueError(f"near.max_dist must be a positive number, got {raw_dist!r}")
    else:
        max_dist = float(raw_dist)
        if not math.isfinite(max_dist) or max_dist <= 0.0:
            raise ValueError(f"near.max_dist must be a positive finite number, got {raw_dist!r}")
    anchor_occ = validate_occurrence(near.get("occurrence"))
    return {
        "text": raw_text.strip(),
        "direction": direction,
        "max_dist": max_dist,
        "occurrence": anchor_occ,
    }


def _collect_ocr_phrase_matches(
    words: list[dict[str, Any]],
    query: str,
    *,
    case_sensitive: bool = False,
) -> list[tuple[float, int, int, dict[str, Any]]]:
    """Collect all phrase/word matches as (rank, line_idx, x0, match_dict) in reading order."""
    if not isinstance(query, str):
        return []
    q_raw = query.strip() if case_sensitive else query.strip().lower()
    if not q_raw or not words:
        return []
    clean_words = _sanitize_ocr_words(words)
    if not clean_words:
        return []
    q_norm = [t for t in (_normalize_token(p, case_sensitive=case_sensitive) for p in q_raw.split()) if _has_alnum(t)]
    use_raw = not q_norm
    q_tokens = q_raw.split() if use_raw else q_norm

    # Group words into visual lines (words whose vertical centers lie within ~0.7 * max height)
    sorted_w = sorted(clean_words, key=lambda w: (w["y"], w["x"]))
    lines: list[list[dict[str, Any]]] = []
    for w in sorted_w:
        wy_c = w["y"] + w["h"] * 0.5
        placed = False
        for ln in reversed(lines[-8:]):
            ly_c = ln[0]["y"] + ln[0]["h"] * 0.5
            tol = max(10.0, max(w["h"], ln[0]["h"]) * 0.7)
            if abs(wy_c - ly_c) <= tol:
                ln.append(w)
                placed = True
                break
        if not placed:
            lines.append([w])
    for ln in lines:
        ln.sort(key=lambda w: (w["x"], w["y"]))
    lines.sort(key=lambda ln: (sum(w["y"] + w["h"] * 0.5 for w in ln) / len(ln), ln[0]["x"]))

    def _is_isolated(ln: list[dict[str, Any]], start: int, end: int) -> bool:
        left_ok = (start == 0) or (ln[start]["x"] - (ln[start - 1]["x"] + ln[start - 1]["w"]) > 32)
        right_ok = (end >= len(ln)) or (ln[end]["x"] - (ln[end - 1]["x"] + ln[end - 1]["w"]) > 32)
        return left_ok and right_ok

    def _build_hit(score: float, matched_words: list[dict[str, Any]], kind: str) -> tuple[float, dict[str, Any]]:
        x0 = min(m["x"] for m in matched_words)
        y0 = min(m["y"] for m in matched_words)
        x1 = max(m["x"] + m["w"] for m in matched_words)
        y1 = max(m["y"] + m["h"] for m in matched_words)
        bw, bh = max(1, x1 - x0), max(1, y1 - y0)
        avg_conf = sum(m["conf"] for m in matched_words) / len(matched_words)
        rank = score + avg_conf * 0.01
        return (
            rank,
            {
                "text": " ".join(m["text"] for m in matched_words),
                "bbox": [x0, y0, bw, bh],
                "center": [x0 + bw // 2, y0 + bh // 2],
                "conf": round(avg_conf, 1),
                "match_type": kind,
            },
        )

    out: list[tuple[float, int, int, dict[str, Any]]] = []
    n_qt = len(q_tokens)
    for line_idx, ln in enumerate(lines):
        norm_ln = [_normalize_token(m["text"], case_sensitive=case_sensitive) for m in ln]
        raw_ln = [m["text"] if case_sensitive else m["text"].lower() for m in ln]
        n = len(ln)
        if n_qt == 1:
            qt = q_tokens[0]
            for i in range(n):
                iso_bonus = 5.0 if _is_isolated(ln, i, i + 1) else 0.0
                cand = raw_ln[i] if use_raw else norm_ln[i]
                if raw_ln[i] == q_raw or (cand and cand == qt):
                    rank, hit = _build_hit(100.0 + iso_bonus, [ln[i]], "exact")
                    out.append((rank, line_idx, hit["bbox"][0], hit))
                elif qt and cand and qt in cand:
                    ratio = len(qt) / max(1, len(cand))
                    rank, hit = _build_hit(60.0 + ratio * 25.0 + iso_bonus * 0.5, [ln[i]], "substring")
                    out.append((rank, line_idx, hit["bbox"][0], hit))
        else:
            if use_raw:
                filtered = [(i, raw_ln[i]) for i in range(n) if raw_ln[i]]
            else:
                filtered = [(i, norm_ln[i]) for i in range(n) if _has_alnum(norm_ln[i])]
            n_f = len(filtered)
            used_word_indices: set[int] = set()
            for i in range(0, n_f - n_qt + 1):
                matched_indices = [filtered[k][0] for k in range(i, i + n_qt)]
                orig_start = matched_indices[0]
                orig_end = matched_indices[-1] + 1
                if any(wi in used_word_indices for wi in range(orig_start, orig_end)):
                    continue
                span_words = ln[orig_start:orig_end]
                too_far = False
                for j in range(n_qt - 1):
                    w_a = ln[matched_indices[j]]
                    w_b = ln[matched_indices[j + 1]]
                    gap = w_b["x"] - (w_a["x"] + w_a["w"])
                    if gap > max(160, max(w_a["h"], w_b["h"]) * 8):
                        too_far = True
                        break
                if not too_far:
                    for j in range(len(span_words) - 1):
                        gap = span_words[j + 1]["x"] - (span_words[j]["x"] + span_words[j]["w"])
                        if gap > max(160, span_words[j]["h"] * 8):
                            too_far = True
                            break
                if too_far:
                    continue
                wn = [filtered[k][1] for k in range(i, i + n_qt)]
                iso_bonus = 5.0 if _is_isolated(ln, orig_start, orig_end) else 0.0
                if wn == q_tokens:
                    rank, hit = _build_hit(110.0 + iso_bonus, span_words, "phrase_exact")
                    out.append((rank, line_idx, hit["bbox"][0], hit))
                    used_word_indices.update(range(orig_start, orig_end))
                elif all(q_tokens[j] in wn[j] for j in range(n_qt)):
                    rank, hit = _build_hit(80.0 + iso_bonus * 0.5, span_words, "phrase_sub")
                    out.append((rank, line_idx, hit["bbox"][0], hit))
                    used_word_indices.update(range(orig_start, orig_end))

    return out


def match_ocr_phrase(
    words: list[dict[str, Any]],
    query: str,
    *,
    case_sensitive: bool = False,
) -> dict[str, Any] | None:
    """Find best exact or substring match (single word or multi-word phrase) in OCR word boxes.

    Each word dict has keys: text, x, y, w, h, conf.
    Returns {text, bbox: [x, y, w, h], center: [cx, cy], conf, match_type} or None.
    """
    matches = _collect_ocr_phrase_matches(words, query, case_sensitive=case_sensitive)
    if not matches:
        return None
    best = max(matches, key=lambda item: item[0])
    return dict(best[3])


def match_all_ocr_phrases(
    words: list[dict[str, Any]],
    query: str,
    *,
    case_sensitive: bool = False,
) -> list[dict[str, Any]]:
    """Find all non-overlapping matches for query in top-to-bottom, left-to-right reading order.

    When exact matches exist, incidental substring matches are filtered out so occurrence
    indices match the exact target labels predictably.
    """
    raw = _collect_ocr_phrase_matches(words, query, case_sensitive=case_sensitive)
    if not raw:
        return []
    exact = [item for item in raw if item[3]["match_type"] in ("exact", "phrase_exact")]
    chosen = exact if exact else raw
    chosen.sort(key=lambda item: (item[1], item[2], item[3]["bbox"][1]))
    return [dict(item[3]) for item in chosen]


def filter_candidates_near(
    candidates: list[dict[str, Any]],
    anchor: dict[str, Any],
    *,
    direction: str = "any",
    max_dist: float = DEFAULT_NEAR_MAX_DIST,
) -> list[tuple[float, dict[str, Any]]]:
    """Filter candidate matches by directional cone and distance relative to an anchor bbox/center.

    Returns [(distance_px, candidate_dict), ...] sorted by (distance_px, y, x).
    """
    ab = anchor.get("bbox")
    ac = anchor.get("center")
    if ab and len(ab) == 4:
        ax, ay, aw, ah = float(ab[0]), float(ab[1]), max(1.0, float(ab[2])), max(1.0, float(ab[3]))
    elif ac and len(ac) >= 2:
        ax, ay, aw, ah = float(ac[0]), float(ac[1]), 1.0, 1.0
    else:
        return []
    acx = float(ac[0]) if (ac and len(ac) >= 2) else (ax + aw * 0.5)
    acy = float(ac[1]) if (ac and len(ac) >= 2) else (ay + ah * 0.5)

    scored: list[tuple[float, int, int, dict[str, Any]]] = []
    for cand in candidates:
        tb = cand.get("bbox")
        tc = cand.get("center")
        if tb and len(tb) == 4:
            tx, ty, tw, th = float(tb[0]), float(tb[1]), max(1.0, float(tb[2])), max(1.0, float(tb[3]))
        elif tc and len(tc) >= 2:
            tx, ty, tw, th = float(tc[0]), float(tc[1]), 1.0, 1.0
        else:
            continue
        tcx = float(tc[0]) if (tc and len(tc) >= 2) else (tx + tw * 0.5)
        tcy = float(tc[1]) if (tc and len(tc) >= 2) else (ty + th * 0.5)

        dx = tcx - acx
        dy = tcy - acy
        dist = math.hypot(dx, dy)
        if dist > max_dist:
            continue

        if direction == "right":
            if dx <= 0.0:
                continue
            v_pad = max(20.0, max(ah, th) * 0.75)
            v_gap = max(0.0, max(ay - (ty + th), ty - (ay + ah)))
            if v_gap > v_pad:
                continue
        elif direction == "left":
            if dx >= 0.0:
                continue
            v_pad = max(20.0, max(ah, th) * 0.75)
            v_gap = max(0.0, max(ay - (ty + th), ty - (ay + ah)))
            if v_gap > v_pad:
                continue
        elif direction == "below":
            if dy <= 0.0:
                continue
            h_pad = max(48.0, max(aw, tw) * 0.5)
            h_gap = max(0.0, max(ax - (tx + tw), tx - (ax + aw)))
            if h_gap > h_pad and abs(dx) > max(60.0, abs(dy)):
                continue
        elif direction == "above":
            if dy >= 0.0:
                continue
            h_pad = max(48.0, max(aw, tw) * 0.5)
            h_gap = max(0.0, max(ax - (tx + tw), tx - (ax + aw)))
            if h_gap > h_pad and abs(dx) > max(60.0, abs(dy)):
                continue

        scored.append((dist, int(round(ty)), int(round(tx)), cand))

    scored.sort(key=lambda item: (item[0], item[1], item[2]))
    return [(item[0], item[3]) for item in scored]


def select_spatial_match(
    candidates: list[dict[str, Any]],
    query: str,
    *,
    occurrence: int | None = None,
    near: str | dict[str, Any] | None = None,
    anchor_candidates: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Select one match from reading-order candidates using optional near anchor and occurrence index.

    Returns (selected_match_dict, None) on success or (None, diagnostic_dict) on miss.
    """
    occ = validate_occurrence(occurrence)
    near_spec = normalize_near_spec(near)

    anchor_hit: dict[str, Any] | None = None
    pool = list(candidates)
    distances: list[float] | None = None

    if near_spec is not None:
        a_list = list(anchor_candidates or [])
        if not a_list:
            return None, {
                "reason": f"Anchor text {near_spec['text']!r} not found for near matching of {query!r}",
                "occurrence_count": len(candidates),
                "anchor_found": False,
            }
        a_occ = near_spec.get("occurrence")
        if a_occ is not None:
            a_idx = (a_occ - 1) if a_occ > 0 else (len(a_list) + a_occ)
            if not (0 <= a_idx < len(a_list)):
                return None, {
                    "reason": (
                        f"Anchor occurrence {a_occ} out of range for {near_spec['text']!r}: "
                        f"found {len(a_list)} anchor match(es)"
                    ),
                    "occurrence_count": len(candidates),
                    "anchor_found": False,
                }
            anchor_hit = a_list[a_idx]
        else:
            anchor_hit = a_list[0]

        filtered = filter_candidates_near(
            candidates,
            anchor_hit,
            direction=near_spec["direction"],
            max_dist=near_spec["max_dist"],
        )
        if not filtered:
            dir_desc = "near" if near_spec["direction"] == "any" else f"{near_spec['direction']} of"
            return None, {
                "reason": (
                    f"No match for {query!r} found {dir_desc} {near_spec['text']!r} within "
                    f"{int(round(near_spec['max_dist']))}px (found {len(candidates)} candidate(s) overall)"
                ),
                "occurrence_count": 0,
                "total_candidates": len(candidates),
                "anchor_found": True,
                "anchor_pos": list(anchor_hit["center"]),
            }
        distances = [d for d, _ in filtered]
        pool = [c for _, c in filtered]

    n_pool = len(pool)
    if n_pool == 0:
        return None, {
            "reason": f"No match found for {query!r}",
            "occurrence_count": 0,
            "anchor_found": anchor_hit is not None,
        }

    if occ is not None:
        idx = (occ - 1) if occ > 0 else (n_pool + occ)
        if not (0 <= idx < n_pool):
            scope_note = (
                f" matching near {near_spec['text']!r} ({near_spec['direction']})"
                if near_spec is not None
                else ""
            )
            return None, {
                "reason": (
                    f"Occurrence {occ} out of range for {query!r}{scope_note}: "
                    f"found {n_pool} match(es)"
                ),
                "occurrence_count": n_pool,
                "anchor_found": anchor_hit is not None,
                "anchor_pos": list(anchor_hit["center"]) if anchor_hit is not None else None,
            }
    else:
        idx = 0

    chosen = dict(pool[idx])
    chosen["occurrence_count"] = n_pool
    chosen["selected_index"] = idx + 1
    if anchor_hit is not None and near_spec is not None:
        chosen["anchor_pos"] = [int(anchor_hit["center"][0]), int(anchor_hit["center"][1])]
        chosen["anchor_text"] = near_spec["text"]
        chosen["near_direction"] = near_spec["direction"]
        if distances is not None:
            chosen["distance_px"] = round(distances[idx], 1)
    return chosen, None


def select_ocr_match(
    words: list[dict[str, Any]],
    query: str,
    *,
    case_sensitive: bool = False,
    occurrence: int | None = None,
    near: str | dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Match query against OCR words with optional near anchor and occurrence selection."""
    occ = validate_occurrence(occurrence)
    near_spec = normalize_near_spec(near)
    if occ is None and near_spec is None:
        hit = match_ocr_phrase(words, query, case_sensitive=case_sensitive)
        if hit is None:
            return None, {"reason": f"No match found for {query!r}", "occurrence_count": 0}
        return hit, None
    cands = match_all_ocr_phrases(words, query, case_sensitive=case_sensitive)
    anchors = (
        match_all_ocr_phrases(words, near_spec["text"], case_sensitive=case_sensitive)
        if near_spec is not None
        else None
    )
    return select_spatial_match(cands, query, occurrence=occ, near=near_spec, anchor_candidates=anchors)


def group_ocr_lines(
    words: list[Any],
    *,
    y_tolerance_ratio: float = 0.6,
    column_gap_ratio: float = 3.0,
    min_column_gap_px: int = 48,
) -> list[dict[str, Any]]:
    """Group OCR word boxes into reading-order visual lines with multi-column split detection.

    Accepts either word dicts ``{text, x, y, w, h[, conf]}`` or sequences ``[x, y, w, h, text[, conf]]``.
    Words whose vertical centers fall within a fraction of line height are clustered onto the same visual
    row, sorted left-to-right, and split into separate column entries when horizontal gaps exceed
    ``max(min_column_gap_px, round(row_median_height * column_gap_ratio))``.
    """
    clean = _sanitize_ocr_words(words)
    if not clean:
        return []

    tol_ratio = max(0.1, float(y_tolerance_ratio))
    col_ratio = max(0.5, float(column_gap_ratio))
    min_col_gap = max(1, int(min_column_gap_px))

    heights_sorted = sorted(w["h"] for w in clean)
    median_h = float(heights_sorted[len(heights_sorted) // 2])
    sorted_w = sorted(clean, key=lambda w: (w["y"] + w["h"] * 0.5, w["x"]))

    # Each row entry: [words_list, sum_cy, median_or_max_h]
    rows: list[list[dict[str, Any]]] = []
    row_cys: list[float] = []
    row_hs: list[float] = []

    for w in sorted_w:
        wy_c = w["y"] + w["h"] * 0.5
        best_idx = -1
        best_dist = float("inf")
        start_r = max(0, len(rows) - 12)
        for r_idx in range(len(rows) - 1, start_r - 1, -1):
            dist = abs(wy_c - row_cys[r_idx])
            ref_h = max(row_hs[r_idx], float(w["h"]), median_h * 0.5)
            tol = max(4.0, ref_h * tol_ratio)
            if dist <= tol and dist < best_dist:
                best_dist = dist
                best_idx = r_idx
        if best_idx >= 0:
            row = rows[best_idx]
            row.append(w)
            n = len(row)
            row_cys[best_idx] = (row_cys[best_idx] * (n - 1) + wy_c) / n
            if float(w["h"]) > row_hs[best_idx]:
                row_hs[best_idx] = float(w["h"])
        else:
            rows.append([w])
            row_cys.append(wy_c)
            row_hs.append(float(w["h"]))

    # Sort visual rows strictly top-to-bottom by union top edge (then left edge)
    row_entries: list[tuple[int, int, list[dict[str, Any]]]] = []
    for row in rows:
        row.sort(key=lambda w: (w["x"], w["y"]))
        row_entries.append((min(w["y"] for w in row), row[0]["x"], row))
    row_entries.sort(key=lambda item: (item[0], item[1]))

    out: list[dict[str, Any]] = []
    for line_idx, (_, _, row) in enumerate(row_entries):
        r_hs = sorted(m["h"] for m in row)
        row_med_h = float(r_hs[len(r_hs) // 2])
        col_thresh = max(min_col_gap, int(round(row_med_h * col_ratio)))

        segs: list[list[dict[str, Any]]] = [[row[0]]]
        for prev, cur in zip(row, row[1:]):
            gap = cur["x"] - (prev["x"] + prev["w"])
            if gap > col_thresh:
                segs.append([cur])
            else:
                segs[-1].append(cur)

        n_cols = len(segs)
        for col_idx, seg in enumerate(segs):
            x0 = min(m["x"] for m in seg)
            y0 = min(m["y"] for m in seg)
            x1 = max(m["x"] + m["w"] for m in seg)
            y1 = max(m["y"] + m["h"] for m in seg)
            bw, bh = max(1, x1 - x0), max(1, y1 - y0)
            avg_conf = round(sum(m["conf"] for m in seg) / len(seg), 1)
            out.append({
                "text": " ".join(m["text"] for m in seg),
                "bbox": [x0, y0, bw, bh],
                "x": x0,
                "y": y0,
                "w": bw,
                "h": bh,
                "center": [x0 + bw // 2, y0 + bh // 2],
                "conf": avg_conf,
                "line_index": line_idx,
                "column": col_idx,
                "row_columns": n_cols,
                "words": list(seg),
            })
    return out


def find_ocr_line(
    words_or_lines: list[Any],
    query: str,
    *,
    min_similarity: float = 0.65,
    y_tolerance_ratio: float = 0.6,
    column_gap_ratio: float = 3.0,
    min_column_gap_px: int = 48,
) -> dict[str, Any] | None:
    """Find the best matching OCR visual line via exact, prefix, substring, or fuzzy similarity lookup."""
    if not isinstance(query, str):
        return None
    q_low = " ".join(query.strip().lower().split())
    if not q_low or not words_or_lines:
        return None

    # Accept either pre-grouped ocr_lines dicts or raw word boxes
    first = words_or_lines[0]
    if (
        isinstance(first, dict)
        and "words" in first
        and "bbox" in first
        and isinstance(first.get("text"), str)
    ):
        lines = [ln for ln in words_or_lines if isinstance(ln, dict) and isinstance(ln.get("text"), str)]
    else:
        lines = group_ocr_lines(
            words_or_lines,
            y_tolerance_ratio=y_tolerance_ratio,
            column_gap_ratio=column_gap_ratio,
            min_column_gap_px=min_column_gap_px,
        )
    if not lines:
        return None

    q_norm = " ".join(_normalize_token(t) for t in q_low.split() if _normalize_token(t))
    q_tokens = q_low.split()
    n_qt = len(q_tokens)
    sim_floor = max(0.0, min(1.0, float(min_similarity)))

    best_rank = -1.0
    best_line: dict[str, Any] | None = None
    best_kind = ""

    for ln in lines:
        cand_low = " ".join(ln["text"].strip().lower().split())
        if not cand_low:
            continue
        cand_norm = " ".join(_normalize_token(t) for t in cand_low.split() if _normalize_token(t))
        score = -1.0
        kind = ""

        if cand_low == q_low or (q_norm and cand_norm == q_norm):
            score = 100.0
            kind = "exact"
        elif cand_low.startswith(q_low) or (q_norm and cand_norm.startswith(q_norm)):
            score = 90.0 + (len(q_low) / max(1, len(cand_low))) * 5.0
            kind = "prefix"
        elif q_low in cand_low or (q_norm and q_norm in cand_norm):
            score = 75.0 + (len(q_low) / max(1, len(cand_low))) * 10.0
            kind = "substring"
        else:
            sim = difflib.SequenceMatcher(None, q_low, cand_low).ratio()
            cand_tokens = cand_low.split()
            if n_qt < len(cand_tokens):
                for i in range(0, len(cand_tokens) - n_qt + 1):
                    span = " ".join(cand_tokens[i : i + n_qt])
                    s_span = difflib.SequenceMatcher(None, q_low, span).ratio()
                    if s_span > sim:
                        sim = s_span
            if sim >= sim_floor:
                score = sim * 70.0
                kind = "fuzzy"

        if score >= 0.0:
            conf = float(ln.get("conf", 0.0) or 0.0)
            rank = score + (conf * 0.01 if math.isfinite(conf) else 0.0)
            if rank > best_rank:
                best_rank = rank
                best_line = ln
                best_kind = kind

    if best_line is None:
        return None
    out = dict(best_line)
    out["match_type"] = best_kind
    out["score"] = round(best_rank, 2)
    return out


def format_ocr_lines(lines: list[dict[str, Any]], *, max_lines: int = 60) -> str:
    """Format grouped OCR lines as `[x,y,w,h] "Line text"` entries."""
    if not lines:
        return "(no text detected)"
    out_lines: list[str] = []
    for ln in lines[:max_lines]:
        bx, by, bw, bh = ln["bbox"]
        txt = ln["text"][:96]
        out_lines.append(f'[{bx},{by},{bw},{bh}] "{txt}"')
    if len(lines) > max_lines:
        out_lines.append(f"... (+{len(lines) - max_lines} more lines)")
    return "\n".join(out_lines)


def format_ocr_compact(words: list[dict[str, Any]], *, max_lines: int = 60) -> str:
    """Format OCR word boxes into compact clickable phrases: `[cx,cy] "Phrase"`."""
    grouped = group_ocr_lines(words, y_tolerance_ratio=0.7, column_gap_ratio=3.0, min_column_gap_px=48)
    if not grouped:
        return "(no text detected)"
    rows: list[list[dict[str, Any]]] = []
    last_row_idx = -1
    for seg in grouped:
        r_idx = seg["line_index"]
        if r_idx != last_row_idx:
            rows.append([seg])
            last_row_idx = r_idx
        else:
            rows[-1].append(seg)

    out_lines: list[str] = []
    for row in rows[:max_lines]:
        parts = [f'[{seg["center"][0]},{seg["center"][1]}] "{seg["text"][:64]}"' for seg in row]
        out_lines.append(" | ".join(parts))
    if len(rows) > max_lines:
        out_lines.append(f"... (+{len(rows) - max_lines} more lines)")
    return "\n".join(out_lines)


class _IsolatedOCRClient:
    """Persistent OMP_THREAD_LIMIT=1 helper subprocess over memfd+mmap (~0.5 ms zero-copy IPC).

    Used automatically only when a hot-reloaded Linux host process initialized libgomp without
    OMP_THREAD_LIMIT=1, restoring full 5-15x parallel OCR throughput without restarting the host.
    """

    def __init__(
        self,
        workers: int,
        *,
        start_timeout_s: float = 10.0,
        scan_timeout_s: float = 15.0,
    ) -> None:
        self._workers = workers
        self._start_timeout_s = max(0.05, float(start_timeout_s))
        self._scan_timeout_s = max(0.05, float(scan_timeout_s))
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._fd: int | None = None
        self._mm: mmap.mmap | None = None
        self._buf_size = 0
        self._rx_buf = bytearray()
        self.tessdata_fast = False

    def _readline_with_timeout_locked(self, stream: Any, timeout_s: float) -> str | None:
        """Read one newline-terminated UTF-8 line within timeout_s; returns '' on EOF or None on timeout."""
        deadline = time.monotonic() + max(0.01, float(timeout_s))
        nl = self._rx_buf.find(b"\n")
        if nl >= 0:
            raw = bytes(self._rx_buf[: nl + 1])
            del self._rx_buf[: nl + 1]
            return raw.decode("utf-8", errors="replace")

        fd: int | None = None
        if os.name == "posix" and hasattr(stream, "fileno"):
            try:
                cand_fd = stream.fileno()
                if isinstance(cand_fd, int) and cand_fd >= 0:
                    fd = cand_fd
            except (OSError, ValueError, io.UnsupportedOperation):
                fd = None

        if fd is not None:
            while True:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return None
                ready, _, _ = select.select([fd], [], [], rem)
                if not ready:
                    return None
                chunk = os.read(fd, 65536)
                if not chunk:
                    if self._rx_buf:
                        raw = bytes(self._rx_buf)
                        self._rx_buf.clear()
                        return raw.decode("utf-8", errors="replace")
                    return ""
                self._rx_buf.extend(chunk)
                nl = self._rx_buf.find(b"\n")
                if nl >= 0:
                    raw = bytes(self._rx_buf[: nl + 1])
                    del self._rx_buf[: nl + 1]
                    return raw.decode("utf-8", errors="replace")

        # Cross-platform fallback (Windows pipes or mocked streams without a selectable fd)
        box: list[Any] = []
        err_box: list[BaseException] = []

        def _reader() -> None:
            try:
                box.append(stream.readline())
            except BaseException as exc:
                err_box.append(exc)

        t = threading.Thread(target=_reader, daemon=True, name="agcu-ocr-ipc-read")
        t.start()
        t.join(timeout=max(0.01, float(timeout_s)))
        if t.is_alive():
            return None
        if err_box:
            raise err_box[0]
        if not box:
            return ""
        val = box[0]
        if isinstance(val, bytes):
            return val.decode("utf-8", errors="replace")
        return str(val)

    def start(self) -> bool:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return True
            self._close_locked()
            try:
                if not hasattr(os, "memfd_create"):
                    return False
                init_size = 1920 * 1080
                fd = os.memfd_create("agcu-ocr", 0)
                os.ftruncate(fd, init_size)
                mm = mmap.mmap(fd, init_size, access=mmap.ACCESS_WRITE)
                self._fd = fd
                self._mm = mm
                self._buf_size = init_size

                env = dict(os.environ)
                env["OMP_THREAD_LIMIT"] = "1"
                env["_AGCU_OMP_CLEAN"] = "1"
                env["COMPUTER_USE_OCR_INPROCESS"] = "1"
                env["PYTHONUNBUFFERED"] = "1"
                proc = subprocess.Popen(
                    [sys.executable, os.path.abspath(__file__), "--worker", str(self._workers), str(fd)],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    pass_fds=(fd,),
                    env=env,
                    bufsize=0,
                )
                self._proc = proc
                assert proc.stdout is not None
                line = self._readline_with_timeout_locked(proc.stdout, self._start_timeout_s)
                if not line:
                    self._close_locked(force_kill=(line is None))
                    return False
                meta = json.loads(line)
                if not meta.get("ready"):
                    self._close_locked(force_kill=True)
                    return False
                self.tessdata_fast = bool(meta.get("tessdata_fast"))
                return True
            except Exception:
                self._close_locked(force_kill=True)
                return False

    def _ensure_buf_locked(self, nbytes: int) -> int:
        assert self._fd is not None
        if self._mm is not None and self._buf_size >= nbytes:
            return self._buf_size
        if self._mm is not None:
            self._mm.close()
            self._mm = None
        alloc = max(nbytes, 1920 * 1080)
        os.ftruncate(self._fd, alloc)
        self._mm = mmap.mmap(self._fd, alloc, access=mmap.ACCESS_WRITE)
        self._buf_size = alloc
        return alloc

    def scan_gray(
        self,
        green_u8: np.ndarray,
        origin_x: int,
        origin_y: int,
        scale: float,
        min_conf: float,
    ) -> list[dict[str, Any]] | None:
        h, w = green_u8.shape
        nbytes = h * w
        with self._lock:
            if self._proc is None or self._proc.poll() is not None or self._fd is None:
                return None
            assert self._proc.stdin is not None and self._proc.stdout is not None
            try:
                buf_sz = self._ensure_buf_locked(nbytes)
                assert self._mm is not None
                view = np.ndarray((h, w), dtype=np.uint8, buffer=self._mm)
                view[:] = green_u8
                req = {
                    "sz": buf_sz,
                    "w": w,
                    "h": h,
                    "ox": origin_x,
                    "oy": origin_y,
                    "sc": scale,
                    "mc": min_conf,
                }
                payload = (json.dumps(req, separators=(",", ":")) + "\n").encode("utf-8")
                self._proc.stdin.write(payload)
                self._proc.stdin.flush()
                line = self._readline_with_timeout_locked(self._proc.stdout, self._scan_timeout_s)
                if not line:
                    self._close_locked(force_kill=(line is None))
                    return None
                resp = json.loads(line)
                if resp.get("ok"):
                    return resp.get("words", [])
                return None
            except Exception:
                self._close_locked(force_kill=True)
                return None

    def _close_locked(self, *, force_kill: bool = False) -> None:
        self._rx_buf.clear()
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except Exception:
                pass
            try:
                if proc.stdout:
                    proc.stdout.close()
            except Exception:
                pass
            if force_kill:
                try:
                    proc.kill()
                except Exception:
                    pass
                try:
                    proc.wait(timeout=0.5)
                except Exception:
                    pass
            else:
                try:
                    proc.wait(timeout=0.5)
                except Exception:
                    try:
                        proc.terminate()
                        proc.wait(timeout=0.3)
                    except Exception:
                        try:
                            proc.kill()
                            proc.wait(timeout=0.5)
                        except Exception:
                            pass
        mm = self._mm
        self._mm = None
        self._buf_size = 0
        if mm is not None:
            try:
                mm.close()
            except Exception:
                pass
        fd = self._fd
        self._fd = None
        if fd is not None:
            try:
                os.close(fd)
            except Exception:
                pass

    def close(self) -> None:
        with self._lock:
            self._close_locked()


class FastOCR:
    """Parallel libtesseract OCR engine with lazy pool init, OMP isolation fallback, and frame caching."""

    def __init__(self, workers: int | None = None) -> None:
        self._scan_lock = threading.Lock()
        self._lock = threading.Lock()
        self._workers = workers or max(2, min(8, os.cpu_count() or 4))
        self._lib = None
        self._apis: list[int] = []
        self._pool: ThreadPoolExecutor | None = None
        self._isolated: _IsolatedOCRClient | None = None
        self._init_done = False
        self._available = False
        self._tessdata_fast = False
        self._cache_fp: bytes | None = None
        self._cache_rect: tuple[int, int, int, int, float, float] | None = None
        self._cache_words: list[dict[str, Any]] = []
        self.cache_hits = 0
        self.cache_misses = 0
        ref = weakref.ref(self)

        def _cleanup() -> None:
            inst = ref()
            if inst is not None:
                try:
                    inst.close()
                except Exception:
                    pass

        atexit.register(_cleanup)
        self._atexit_cb: Callable[[], None] | None = _cleanup

    def _find_lib(self) -> str | None:
        if sys.platform == "win32":
            cands = [
                ctypes.util.find_library("tesseract"),
                "tesseract54.dll", "tesseract53.dll", "libtesseract-5.dll",
                r"C:\Program Files\Tesseract-OCR\libtesseract-5.dll",
            ]
        elif sys.platform == "darwin":
            cands = [
                ctypes.util.find_library("tesseract"),
                "/opt/homebrew/lib/libtesseract.dylib",
                "/usr/local/lib/libtesseract.dylib",
                "libtesseract.5.dylib",
            ]
        else:
            cands = [
                ctypes.util.find_library("tesseract"),
                "libtesseract.so.5",
                "libtesseract.so.4",
                "libtesseract.so",
            ]
        for c in cands:
            if not c:
                continue
            try:
                lib = ctypes.CDLL(c)
                if hasattr(lib, "TessBaseAPICreate") and hasattr(lib, "TessBaseAPIGetTsvText"):
                    return c
            except OSError:
                continue
        return None

    def _find_tessdata_dir(self) -> bytes | None:
        """Prefer fast 4MB tessdata_fast eng.traineddata (~5x faster than 23MB distro tessdata_best)."""
        plugin_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        cands = [
            os.environ.get("COMPUTER_USE_TESSDATA_DIR", "").strip(),
            os.path.join(plugin_root, "assets", "tessdata"),
            os.path.expanduser("~/.cache/computer-use/tessdata"),
        ]
        for d in cands:
            if d and os.path.isfile(os.path.join(d, "eng.traineddata")):
                return d.encode("utf-8")
        return None

    def prewarm(self) -> None:
        """Lazily initialize Tesseract handles on a background daemon thread so first OCR has 0 ms cold init."""
        if self._init_done:
            return
        t = threading.Thread(target=self._ensure_init, daemon=True, name="agcu-ocr-prewarm")
        t.start()

    def _init_inprocess_locked(
        self,
    ) -> tuple[bool, tuple[_IsolatedOCRClient | None, ThreadPoolExecutor | None, Any, list[int]] | None]:
        """Initialize in-process libtesseract handles while holding self._lock."""
        os.environ.setdefault("OMP_THREAD_LIMIT", "1")
        lib = None
        apis: list[int] = []
        try:
            _silence_leptonica()
            path = self._find_lib()
            if not path:
                self._available = False
                return False, None
            lib = ctypes.CDLL(path)
            lib.TessBaseAPICreate.argtypes = []
            lib.TessBaseAPICreate.restype = ctypes.c_void_p
            lib.TessBaseAPIInit3.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p]
            lib.TessBaseAPIInit3.restype = ctypes.c_int
            lib.TessBaseAPISetVariable.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p]
            lib.TessBaseAPISetVariable.restype = ctypes.c_bool
            lib.TessBaseAPISetPageSegMode.argtypes = [ctypes.c_void_p, ctypes.c_int]
            lib.TessBaseAPISetPageSegMode.restype = None
            lib.TessBaseAPISetImage.argtypes = [
                ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            ]
            lib.TessBaseAPISetImage.restype = None
            lib.TessBaseAPISetSourceResolution.argtypes = [ctypes.c_void_p, ctypes.c_int]
            lib.TessBaseAPISetSourceResolution.restype = None
            lib.TessBaseAPIGetTsvText.argtypes = [ctypes.c_void_p, ctypes.c_int]
            lib.TessBaseAPIGetTsvText.restype = ctypes.c_void_p
            lib.TessDeleteText.argtypes = [ctypes.c_void_p]
            lib.TessDeleteText.restype = None
            lib.TessBaseAPIDelete.argtypes = [ctypes.c_void_p]
            lib.TessBaseAPIDelete.restype = None

            tessdata_dir = self._find_tessdata_dir()
            used_fast = False
            for _ in range(self._workers):
                a = lib.TessBaseAPICreate()
                if not a:
                    continue
                a_int = int(a)
                apis.append(a_int)
                rc = int(lib.TessBaseAPIInit3(a, tessdata_dir, b"eng"))
                if rc == 0 and tessdata_dir is not None:
                    used_fast = True
                elif rc != 0 and tessdata_dir is not None:
                    rc = int(lib.TessBaseAPIInit3(a, None, b"eng"))
                if rc != 0:
                    apis.pop()
                    lib.TessBaseAPIDelete(a)
                    continue
                lib.TessBaseAPISetPageSegMode(a, 11)  # PSM_SPARSE_TEXT (ideal for UI labels & buttons)
                lib.TessBaseAPISetVariable(a, b"tessedit_do_invert", b"0")
                # Skip dictionary/DAWG beam search overhead on UI labels and reject photo texture noise
                lib.TessBaseAPISetVariable(a, b"load_system_dawg", b"0")
                lib.TessBaseAPISetVariable(a, b"load_freq_dawg", b"0")
                lib.TessBaseAPISetVariable(a, b"tessedit_enable_dict_correction", b"0")
                lib.TessBaseAPISetVariable(a, b"textord_heavy_nr", b"1")
                lib.TessBaseAPISetVariable(a, b"debug_file", b"NUL" if sys.platform == "win32" else b"/dev/null")
            if not apis:
                self._available = False
                return False, None
            pool = ThreadPoolExecutor(max_workers=len(apis), thread_name_prefix="agcu-ocr")
            self._lib = lib
            self._apis = apis
            self._tessdata_fast = used_fast
            self._pool = pool
            self._available = True
            return True, None
        except Exception:
            teardown = self._close_locked(extra_lib=lib, extra_apis=apis)
            return False, teardown

    def _ensure_init(self) -> bool:
        if self._init_done:
            return self._available
        teardown: tuple[_IsolatedOCRClient | None, ThreadPoolExecutor | None, Any, list[int]] | None = None
        result = False
        with self._lock:
            if self._init_done:
                return self._available
            # If parent Linux process initialized libgomp without OMP_THREAD_LIMIT=1 (hot-reloaded old host),
            # run Tesseract inside a single persistent OMP_THREAD_LIMIT=1 child process over SharedMemory!
            if not _omp_is_clean() and self._find_lib() is not None:
                iso = _IsolatedOCRClient(self._workers)
                if iso.start():
                    self._isolated = iso
                    self._tessdata_fast = iso.tessdata_fast
                    self._available = True
                    self._init_done = True
                    return True
            try:
                result, teardown = self._init_inprocess_locked()
            finally:
                self._init_done = True
        if teardown is not None:
            self._teardown_resources(*teardown)
        return result

    @property
    def available(self) -> bool:
        if self._init_done:
            return self._available
        return self._find_lib() is not None

    @property
    def backend_name(self) -> str:
        if not self.available:
            return "unavailable"
        if self._isolated is not None:
            return "libtesseract-parallel-isolated"
        return "libtesseract-parallel"

    @property
    def tessdata_fast(self) -> bool:
        if not self.available:
            return False
        if self._init_done:
            return bool(self._tessdata_fast)
        return self._find_tessdata_dir() is not None

    def clear_cache(self) -> None:
        """Clear the last-frame OCR fingerprint cache (used by uncached benchmarks and tests)."""
        with self._scan_lock:
            self._cache_fp = None
            self._cache_rect = None
            self._cache_words = []

    def cache_stats(self) -> tuple[int, int]:
        """Return thread-safe (cache_hits, cache_misses) counters for this OCR instance."""
        with self._scan_lock:
            return self.cache_hits, self.cache_misses

    def _close_locked(
        self,
        *,
        extra_lib: Any = None,
        extra_apis: list[int] | None = None,
    ) -> tuple[_IsolatedOCRClient | None, ThreadPoolExecutor | None, Any, list[int]]:
        """Detach OCR handles while holding self._lock; caller releases lock before teardown."""
        iso = self._isolated
        self._isolated = None
        pool = self._pool
        self._pool = None
        apis = list(self._apis)
        self._apis = []
        lib = self._lib
        self._lib = None
        self._available = False
        self._cache_fp = None
        self._cache_rect = None
        self._cache_words = []
        if extra_apis:
            seen = set(apis)
            for a in extra_apis:
                if a not in seen:
                    apis.append(a)
                    seen.add(a)
        if lib is None:
            lib = extra_lib
        return iso, pool, lib, apis

    @staticmethod
    def _teardown_resources(
        iso: _IsolatedOCRClient | None,
        pool: ThreadPoolExecutor | None,
        lib: Any,
        apis: list[int],
    ) -> None:
        if iso is not None:
            try:
                iso.close()
            except Exception:
                pass
        if pool is not None:
            try:
                pool.shutdown(wait=True)
            except Exception:
                pass
        if lib is not None:
            for a in apis:
                try:
                    lib.TessBaseAPIDelete(a)
                except Exception:
                    pass

    def close(self) -> None:
        cb = getattr(self, "_atexit_cb", None)
        if cb is not None:
            self._atexit_cb = None
            atexit.unregister(cb)
        with self._scan_lock:
            with self._lock:
                teardown = self._close_locked()
        self._teardown_resources(*teardown)

    @staticmethod
    def _normalize_dark_light_gray(gray: np.ndarray) -> np.ndarray:
        """Smooth O(1) 4x-downsampled local-background polarity normalizer (~6-9 ms on 1080p).

        Handles dark apps, bright white modals over dark apps, and colored buttons (blurple/green/red
        with white text) inside white modals simultaneously without creating dark tile borders.
        """
        h, w = gray.shape
        if h < 32 or w < 32:
            return np.ascontiguousarray(255 - gray) if float(gray.mean()) < 128.0 else gray
        g_f = gray.astype(np.float32)
        step = 4 if (h >= 120 and w >= 120) else 2
        q = g_f[::step, ::step]
        r = min(3 if step == 4 else 6, max(1, min(q.shape[0], q.shape[1]) // 4))
        p = np.pad(q, ((r, r), (r, r)), mode="edge")
        cs = np.cumsum(p, axis=0)
        z0 = np.zeros((1, p.shape[1]), dtype=np.float32)
        inv_span = 1.0 / float(2 * r + 1)
        v = (cs[2 * r:, :] - np.vstack([z0, cs[:-2 * r - 1, :]])) * inv_span
        cs2 = np.cumsum(v, axis=1)
        z1 = np.zeros((v.shape[0], 1), dtype=np.float32)
        bg_q = (cs2[:, 2 * r:] - np.hstack([z1, cs2[:, :-2 * r - 1]])) * inv_span
        bg = np.repeat(np.repeat(bg_q, step, axis=0), step, axis=1)[:h, :w]
        dark = (bg < 150.0) | ((g_f >= 75.0) & (g_f < 175.0) & (bg < 220.0))
        if not dark.any():
            return gray
        # Noise dead-zone (20) wipes out low-contrast photo/video ripples (~2x faster on media screens)
        # while 0.35 contrast gain lifts dim UI placeholders (#6d6f78 on #1e1f22) well below Otsu threshold.
        delta = np.maximum(0.0, (g_f - bg) - 20.0)
        inv_boost = np.clip(255.0 - delta * (255.0 / np.maximum(48.0, (255.0 - bg) * 0.35)), 0.0, 255.0)
        return np.ascontiguousarray(np.where(dark, inv_boost, g_f).astype(np.uint8))

    @staticmethod
    def _frame_fingerprint(
        rgba: np.ndarray,
        origin_x: int,
        origin_y: int,
        scale: float,
        min_conf: float,
    ) -> bytes:
        """Compute a ~0.1 ms blake2b digest over a dense ~160x90 RGB grid plus frame metadata."""
        h, w = rgba.shape[:2]
        step_x = max(1, w // 160)
        step_y = max(1, h // 90)
        hasher = hashlib.blake2b(digest_size=16)
        hasher.update(
            f"{int(origin_x)},{int(origin_y)},{w},{h},{round(float(scale), 3)},{round(float(min_conf), 2)}|".encode("ascii")
        )
        sample = np.ascontiguousarray(rgba[::step_y, ::step_x, :3] if rgba.ndim == 3 else rgba[::step_y, ::step_x])
        hasher.update(memoryview(sample))
        return hasher.digest()

    def _scan_green_inprocess(
        self,
        green_u8: np.ndarray,
        ox: int,
        oy: int,
        sc: float,
        min_conf: float,
    ) -> list[dict[str, Any]]:
        h, w = green_u8.shape
        sc = float(sc) if sc and float(sc) > 0 else 1.0
        gray = self._normalize_dark_light_gray(green_u8)
        n_workers = min(len(self._apis), max(1, h // 48))
        lib = self._lib
        apis = self._apis
        overlap = max(20, int(round(20 * sc)))
        source_dpi = max(72, int(round(96 * sc)))

        def run_strip(idx: int) -> list[dict[str, Any]]:
            y0 = max(0, (idx * h) // n_workers - (overlap if idx > 0 else 0))
            y1 = min(h, ((idx + 1) * h) // n_workers + (overlap if idx < n_workers - 1 else 0))
            if y1 - y0 < 6:
                return []
            sub = np.ascontiguousarray(gray[y0:y1, :])
            # Skip solid blank strips in ~0.02 ms without invoking Tesseract
            if int((sub[::2, ::2] < 190).sum()) < 5:
                return []
            a = apis[idx]
            lib.TessBaseAPISetImage(a, sub.ctypes.data, w, y1 - y0, 1, w)
            lib.TessBaseAPISetSourceResolution(a, source_dpi)
            ptr = lib.TessBaseAPIGetTsvText(a, 0)
            txt = ctypes.string_at(ptr).decode("utf-8", errors="replace") if ptr else ""
            if ptr:
                lib.TessDeleteText(ptr)
            out: list[dict[str, Any]] = []
            band_lo = (idx * h) // n_workers
            band_hi = ((idx + 1) * h) // n_workers
            for ln in txt.splitlines()[1:]:
                p = ln.split("\t")
                if len(p) < 12:
                    continue
                word = p[11].strip()
                if not word:
                    continue
                try:
                    conf = float(p[10])
                except ValueError:
                    continue
                if conf < min_conf:
                    continue
                px = int(p[6])
                py = y0 + int(p[7])
                pw = int(p[8])
                ph = int(p[9])
                if pw < 2 or ph < 4:
                    continue
                mid_y = py + ph * 0.5
                if idx > 0 and mid_y < band_lo:
                    continue
                if idx < n_workers - 1 and mid_y >= band_hi:
                    continue
                lx = ox + int(round(px / sc))
                ly = oy + int(round(py / sc))
                lw = max(1, int(round(pw / sc)))
                lh = max(1, int(round(ph / sc)))
                out.append({"text": word, "x": lx, "y": ly, "w": lw, "h": lh, "conf": conf})
            return out

        assert self._pool is not None
        if n_workers == 1:
            return run_strip(0)
        return [item for chunk in self._pool.map(run_strip, range(n_workers)) for item in chunk]

    def scan_frame(self, frame, *, min_conf: float = 35.0) -> list[dict[str, Any]]:
        """Extract all UI word boxes from a Frame in screen logical coordinates (cached per unchanged frame)."""
        with self._scan_lock:
            if not self._ensure_init():
                return []
            rgba = frame.rgba
            h, w = rgba.shape[:2]
            if w < 8 or h < 8:
                return []

            sc = frame.scale if frame.scale > 0 else 1.0
            ox, oy = frame.origin_x, frame.origin_y
            fp = self._frame_fingerprint(rgba, ox, oy, sc, min_conf)
            rect_sig = (ox, oy, w, h, round(sc, 3), round(float(min_conf), 2))
            if fp == self._cache_fp and rect_sig == self._cache_rect:
                self.cache_hits += 1
                return [dict(item) for item in self._cache_words]

            self.cache_misses += 1
            green_u8 = np.ascontiguousarray(rgba[:, :, 1])

            words: list[dict[str, Any]] | None = None
            iso = self._isolated
            if iso is not None:
                words = iso.scan_gray(green_u8, ox, oy, sc, min_conf)
                if words is None:
                    # Worker died or timed out; attempt one clean restart
                    iso.close()
                    if iso.start():
                        words = iso.scan_gray(green_u8, ox, oy, sc, min_conf)
                if words is None:
                    # Isolated worker permanently failed; clear broken client and try in-process fallback
                    iso.close()
                    teardown: tuple[_IsolatedOCRClient | None, ThreadPoolExecutor | None, Any, list[int]] | None = None
                    with self._lock:
                        if self._isolated is iso:
                            self._isolated = None
                        if self._lib is None or not self._apis:
                            fallback_ok, teardown = self._init_inprocess_locked()
                            if not fallback_ok:
                                self._available = False
                                self._init_done = True
                    if teardown is not None:
                        self._teardown_resources(*teardown)

            if words is None:
                if self._lib is None or not self._apis:
                    return []
                words = self._scan_green_inprocess(green_u8, ox, oy, sc, min_conf)

            cached = [dict(item) for item in words]
            self._cache_fp = fp
            self._cache_rect = rect_sig
            self._cache_words = cached
            return [dict(item) for item in cached]

    def find_all_text(
        self,
        frame,
        query: str,
        *,
        case_sensitive: bool = False,
    ) -> list[dict[str, Any]]:
        """Find all reading-order OCR phrase matches in a Frame."""
        words = self.scan_frame(frame)
        return match_all_ocr_phrases(words, query, case_sensitive=case_sensitive)

    def find_text(
        self,
        frame,
        query: str,
        *,
        case_sensitive: bool = False,
        occurrence: int | None = None,
        near: str | dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        words = self.scan_frame(frame)
        if occurrence is None and near is None:
            return match_ocr_phrase(words, query, case_sensitive=case_sensitive)
        hit, _ = select_ocr_match(words, query, case_sensitive=case_sensitive, occurrence=occurrence, near=near)
        return hit

    def scan_lines(
        self,
        frame,
        *,
        min_conf: float = 35.0,
        y_tolerance_ratio: float = 0.6,
        column_gap_ratio: float = 3.0,
        min_column_gap_px: int = 48,
    ) -> list[dict[str, Any]]:
        """Extract reading-order visual OCR lines (with multi-column splitting) from a Frame."""
        words = self.scan_frame(frame, min_conf=min_conf)
        return group_ocr_lines(
            words,
            y_tolerance_ratio=y_tolerance_ratio,
            column_gap_ratio=column_gap_ratio,
            min_column_gap_px=min_column_gap_px,
        )

    def find_line(
        self,
        frame,
        query: str,
        *,
        min_conf: float = 35.0,
        min_similarity: float = 0.65,
    ) -> dict[str, Any] | None:
        """Scan a Frame and locate the best exact/substring/fuzzy matching visual OCR line."""
        lines = self.scan_lines(frame, min_conf=min_conf)
        return find_ocr_line(lines, query, min_similarity=min_similarity)


def _run_worker_main(workers: int, mem_fd: int) -> int:
    os.environ["OMP_THREAD_LIMIT"] = "1"
    os.environ["_AGCU_OMP_CLEAN"] = "1"
    os.environ["COMPUTER_USE_OCR_INPROCESS"] = "1"
    ocr = FastOCR(workers=workers)
    ok = ocr._ensure_init()
    sys.stdout.write(json.dumps({"ready": ok, "tessdata_fast": ocr._tessdata_fast}) + "\n")
    sys.stdout.flush()
    if not ok:
        return 1

    mm: mmap.mmap | None = None
    mm_size = 0
    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
                sz = int(req["sz"])
                if mm is None or sz > mm_size:
                    if mm is not None:
                        mm.close()
                    mm = mmap.mmap(mem_fd, sz, access=mmap.ACCESS_READ)
                    mm_size = sz
                h, w = int(req["h"]), int(req["w"])
                green = np.ndarray((h, w), dtype=np.uint8, buffer=mm)
                words = ocr._scan_green_inprocess(
                    green,
                    int(req["ox"]),
                    int(req["oy"]),
                    float(req["sc"]),
                    float(req["mc"]),
                )
                sys.stdout.write(json.dumps({"ok": True, "words": words}, separators=(",", ":")) + "\n")
                sys.stdout.flush()
            except Exception as exc:
                sys.stdout.write(json.dumps({"ok": False, "error": str(exc)}) + "\n")
                sys.stdout.flush()
    finally:
        if mm is not None:
            try:
                mm.close()
            except Exception:
                pass
        try:
            os.close(mem_fd)
        except Exception:
            pass
        ocr.close()
    return 0


if __name__ == "__main__":
    if len(sys.argv) >= 4 and sys.argv[1] == "--worker":
        sys.exit(_run_worker_main(int(sys.argv[2]), int(sys.argv[3])))
