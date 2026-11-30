"""Cross-platform unit tests for scripts/fast_ocr.py (no live display or libtesseract required)."""

from __future__ import annotations

import ctypes
import os
import sys
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest import mock

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import capture
import fast_ocr


class _BlockingPipeStream:
    """Pure-Python stream without fileno() that blocks until an event is released (tests Windows fallback too)."""

    def __init__(self, release_ev: threading.Event, data: bytes = b"") -> None:
        self._ev = release_ev
        self._data = data
        self.closed = False

    def readline(self) -> bytes:
        self._ev.wait(timeout=5.0)
        return self._data

    def close(self) -> None:
        self.closed = True
        self._ev.set()


class _FakeWritableStream:
    def __init__(self) -> None:
        self.written: list[bytes] = []
        self.closed = False

    def write(self, b: bytes) -> int:
        self.written.append(bytes(b))
        return len(b)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True


class _FakeMmap(bytearray):
    def __init__(self, size: int) -> None:
        super().__init__(size)
        self.closed = False

    def close(self) -> None:
        self.closed = True


class _FakeWedgedProc:
    def __init__(self, stdout_stream: Any) -> None:
        self.stdin = _FakeWritableStream()
        self.stdout = stdout_stream
        self.killed = False
        self.terminated = False
        self.waited = False
        self._rc: int | None = None

    def poll(self) -> int | None:
        return self._rc

    def terminate(self) -> None:
        self.terminated = True
        self._rc = -15

    def kill(self) -> None:
        self.killed = True
        self._rc = -9

    def wait(self, timeout: float | None = None) -> int:
        self.waited = True
        if self._rc is None:
            self._rc = 0
        return self._rc


class TestIsolatedOCRClientTimeouts(unittest.TestCase):
    def test_start_timeout_kills_wedged_worker_without_hanging(self):
        release = threading.Event()
        fake_proc = _FakeWedgedProc(_BlockingPipeStream(release))
        closed_fds: list[int] = []
        fake_mm = _FakeMmap(1920 * 1080)

        iso = fast_ocr._IsolatedOCRClient(workers=2, start_timeout_s=0.08, scan_timeout_s=0.08)
        t0 = time.monotonic()
        with (
            mock.patch.object(fast_ocr.os, "memfd_create", create=True, return_value=777),
            mock.patch.object(fast_ocr.os, "ftruncate", return_value=None),
            mock.patch.object(fast_ocr.os, "close", side_effect=closed_fds.append),
            mock.patch.object(fast_ocr.mmap, "mmap", return_value=fake_mm),
            mock.patch.object(fast_ocr.subprocess, "Popen", return_value=fake_proc),
        ):
            ok = iso.start()
        elapsed = time.monotonic() - t0
        release.set()

        self.assertFalse(ok)
        self.assertLess(elapsed, 1.0)
        self.assertTrue(fake_proc.killed)
        self.assertTrue(fake_proc.waited)
        self.assertTrue(fake_proc.stdin.closed)
        self.assertTrue(fake_mm.closed)
        self.assertIn(777, closed_fds)
        self.assertIsNone(iso._proc)

    def test_scan_gray_timeout_kills_wedged_worker_and_cleans_up(self):
        # On POSIX, exercise the real select.select + os.read partial-line timeout path
        if os.name == "posix":
            r_fd, w_fd = os.pipe()
            try:
                # Write an incomplete line (no trailing newline) so naive select-then-readline would deadlock
                os.write(w_fd, b'{"ok":true,"words":[')
                r_stream = os.fdopen(r_fd, "rb", buffering=0)
                fake_proc = _FakeWedgedProc(r_stream)
                fake_mm = _FakeMmap(64 * 64)
                iso = fast_ocr._IsolatedOCRClient(workers=2, start_timeout_s=0.08, scan_timeout_s=0.08)
                iso._proc = fake_proc
                iso._fd = 888
                iso._mm = fake_mm
                iso._buf_size = 64 * 64

                closed_fds: list[int] = []
                t0 = time.monotonic()
                with mock.patch.object(fast_ocr.os, "close", side_effect=closed_fds.append):
                    res = iso.scan_gray(np.zeros((32, 32), dtype=np.uint8), 0, 0, 1.0, 35.0)
                elapsed = time.monotonic() - t0

                self.assertIsNone(res)
                self.assertLess(elapsed, 1.0)
                self.assertTrue(fake_proc.killed)
                self.assertTrue(fake_proc.waited)
                self.assertTrue(fake_mm.closed)
                self.assertIn(888, closed_fds)
                self.assertIsNone(iso._proc)
            finally:
                try:
                    os.close(w_fd)
                except OSError:
                    pass
        else:
            release = threading.Event()
            fake_proc = _FakeWedgedProc(_BlockingPipeStream(release))
            fake_mm = _FakeMmap(64 * 64)
            iso = fast_ocr._IsolatedOCRClient(workers=2, start_timeout_s=0.08, scan_timeout_s=0.08)
            iso._proc = fake_proc
            iso._fd = 888
            iso._mm = fake_mm
            iso._buf_size = 64 * 64
            with mock.patch.object(fast_ocr.os, "close", return_value=None):
                res = iso.scan_gray(np.zeros((32, 32), dtype=np.uint8), 0, 0, 1.0, 35.0)
            release.set()
            self.assertIsNone(res)
            self.assertTrue(fake_proc.killed)
            self.assertTrue(fake_proc.waited)
            self.assertIsNone(iso._proc)

    def test_readline_timeout_cross_platform_stream_fallback(self):
        iso = fast_ocr._IsolatedOCRClient(workers=2)
        ready = threading.Event()
        ready.set()
        line = iso._readline_with_timeout_locked(_BlockingPipeStream(ready, b'{"ready":true}\n'), 0.2)
        self.assertEqual(line, '{"ready":true}\n')

        never = threading.Event()
        t0 = time.monotonic()
        timed_out = iso._readline_with_timeout_locked(_BlockingPipeStream(never), 0.06)
        elapsed = time.monotonic() - t0
        never.set()
        self.assertIsNone(timed_out)
        self.assertLess(elapsed, 1.0)


class TestFastOCRRecoveryAndConcurrency(unittest.TestCase):
    def _make_frame(self, w: int = 160, h: int = 100, color=(30, 40, 50, 255), scale: float = 1.0) -> capture.Frame:
        arr = np.zeros((h, w, 4), dtype=np.uint8)
        arr[:, :] = color
        return capture.Frame(rgba=arr, origin_x=0, origin_y=0, width=w, height=h, scale=scale, backend="synthetic", capture_ms=0.1)

    def test_isolated_worker_restart_failure_falls_back_to_inprocess(self):
        ocr = fast_ocr.FastOCR(workers=2)
        dead_iso = mock.MagicMock()
        dead_iso.scan_gray.return_value = None
        dead_iso.start.return_value = False
        ocr._isolated = dead_iso
        ocr._init_done = True
        ocr._available = True

        fallback_words = [{"text": "Recovered", "x": 10, "y": 10, "w": 70, "h": 18, "conf": 95.0}]

        def _fake_init_inprocess():
            ocr._lib = object()
            ocr._apis = [101]
            ocr._available = True
            return True, None

        try:
            with (
                mock.patch.object(ocr, "_init_inprocess_locked", side_effect=_fake_init_inprocess) as init_mock,
                mock.patch.object(ocr, "_scan_green_inprocess", return_value=fallback_words) as scan_mock,
            ):
                got = ocr.scan_frame(self._make_frame())

            self.assertEqual(got, fallback_words)
            self.assertIsNone(ocr._isolated)
            self.assertTrue(ocr.available)
            self.assertEqual(ocr.backend_name, "libtesseract-parallel")
            init_mock.assert_called_once()
            scan_mock.assert_called_once()
        finally:
            ocr._lib = None
            ocr._apis = []

    def test_isolated_worker_restart_failure_marks_unavailable_when_fallback_fails(self):
        ocr = fast_ocr.FastOCR(workers=2)
        dead_iso = mock.MagicMock()
        dead_iso.scan_gray.return_value = None
        dead_iso.start.return_value = False
        ocr._isolated = dead_iso
        ocr._init_done = True
        ocr._available = True

        with mock.patch.object(ocr, "_init_inprocess_locked", return_value=(False, None)):
            got = ocr.scan_frame(self._make_frame())

        self.assertEqual(got, [])
        self.assertIsNone(ocr._isolated)
        self.assertFalse(ocr.available)
        self.assertEqual(ocr.backend_name, "unavailable")
        self.assertIsNone(ocr._cache_fp)

    def test_cache_mutation_isolation_and_scan_close_serialization(self):
        ocr = fast_ocr.FastOCR(workers=2)
        in_scan = threading.Event()
        allow_finish = threading.Event()
        events: list[str] = []

        class _FakeLib:
            @staticmethod
            def TessBaseAPIDelete(handle):
                events.append(f"delete:{handle}")

        def _slow_scan(green_u8, ox, oy, sc, min_conf):
            events.append("scan_start")
            in_scan.set()
            allow_finish.wait(timeout=2.0)
            events.append("scan_end")
            return [{"text": "Submit", "x": 20, "y": 20, "w": 50, "h": 18, "conf": 94.0}]

        ocr._init_done = True
        ocr._available = True
        ocr._lib = _FakeLib()
        ocr._apis = [501, 502]

        frame = self._make_frame()
        # 1. Mutation isolation on both fresh scan and cache hit
        with mock.patch.object(ocr, "_scan_green_inprocess", return_value=[{"text": "Save", "x": 10, "y": 10, "w": 40, "h": 16, "conf": 90.0}]):
            first = ocr.scan_frame(frame)
            first[0]["text"] = "MUTATED"
            first.append({"text": "EXTRA", "x": 0, "y": 0, "w": 1, "h": 1, "conf": 99.0})
            second = ocr.scan_frame(frame)
            second.clear()
            third = ocr.scan_frame(frame)

        self.assertEqual(third, [{"text": "Save", "x": 10, "y": 10, "w": 40, "h": 16, "conf": 90.0}])

        # 2. close() waits for an active scan_frame() to finish before deleting TessBaseAPI handles
        frame2 = self._make_frame(color=(90, 90, 90, 255))
        scan_result: list[Any] = []
        with mock.patch.object(ocr, "_scan_green_inprocess", side_effect=_slow_scan):
            t_scan = threading.Thread(target=lambda: scan_result.append(ocr.scan_frame(frame2)), daemon=True)
            t_scan.start()
            self.assertTrue(in_scan.wait(timeout=1.0))

            t_close = threading.Thread(target=ocr.close, daemon=True)
            t_close.start()
            time.sleep(0.05)
            # Handles MUST NOT be deleted while scan is still running
            self.assertEqual(events, ["scan_start"])
            allow_finish.set()
            t_scan.join(timeout=2.0)
            t_close.join(timeout=2.0)

        self.assertEqual(events, ["scan_start", "scan_end", "delete:501", "delete:502"])
        self.assertEqual(scan_result[0][0]["text"], "Submit")
        self.assertFalse(ocr.available)
        self.assertFalse(ocr._scan_lock.locked())
        self.assertFalse(ocr._lock.locked())


class TestDenseFingerprintCache(unittest.TestCase):
    def test_small_button_edits_at_1080p_and_4k_invalidate_cache(self):
        ocr = fast_ocr.FastOCR(workers=2)
        ocr._init_done = True
        ocr._available = True
        ocr._lib = object()
        ocr._apis = [1]

        calls = 0

        def _count_scan(green_u8, ox, oy, sc, min_conf):
            nonlocal calls
            calls += 1
            return [{"text": f"Pass{calls}", "x": 10, "y": 10, "w": 40, "h": 16, "conf": 95.0}]

        try:
            with mock.patch.object(ocr, "_scan_green_inprocess", side_effect=_count_scan):
                # 1080p frame with 30x33 toggle located strictly between old 40px coarse grid lines (x=5..35, y=5..38)
                arr_1080 = np.full((1080, 1920, 4), 25, dtype=np.uint8)
                f1 = capture.Frame(arr_1080, 0, 0, 1920, 1080, 1.0, "synthetic", 0.1)
                self.assertEqual(ocr.scan_frame(f1)[0]["text"], "Pass1")
                # Identical frame hits cache
                self.assertEqual(ocr.scan_frame(f1)[0]["text"], "Pass1")
                self.assertEqual(calls, 1)

                arr_1080_mod = arr_1080.copy()
                arr_1080_mod[5:38, 5:35, :3] = 240
                f2 = capture.Frame(arr_1080_mod, 0, 0, 1920, 1080, 1.0, "synthetic", 0.1)
                self.assertEqual(ocr.scan_frame(f2)[0]["text"], "Pass2")
                self.assertEqual(calls, 2)

                # 4K frame with 60x60 edit strictly between old 80px coarse grid lines (x=10..70, y=10..70)
                arr_4k = np.full((2160, 3840, 4), 25, dtype=np.uint8)
                f4k_1 = capture.Frame(arr_4k, 0, 0, 3840, 2160, 2.0, "synthetic", 0.1)
                self.assertEqual(ocr.scan_frame(f4k_1)[0]["text"], "Pass3")
                self.assertEqual(ocr.scan_frame(f4k_1)[0]["text"], "Pass3")
                self.assertEqual(calls, 3)

                arr_4k_mod = arr_4k.copy()
                arr_4k_mod[10:70, 10:70, :3] = 240
                f4k_2 = capture.Frame(arr_4k_mod, 0, 0, 3840, 2160, 2.0, "synthetic", 0.1)
                self.assertEqual(ocr.scan_frame(f4k_2)[0]["text"], "Pass4")
                self.assertEqual(calls, 4)
        finally:
            ocr._lib = None
            ocr._apis = []


class TestHiDPIStripScaling(unittest.TestCase):
    def test_hidpi_scales_strip_overlap_and_source_resolution(self):
        ocr = fast_ocr.FastOCR(workers=2)
        seen_heights: list[tuple[int, int]] = []
        seen_dpis: list[int] = []
        tsv_buf = ctypes.create_string_buffer(
            b"level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
            b"5\t1\t1\t1\t1\t1\t40\t20\t80\t32\t95\tRetina\n"
        )
        tsv_ptr = ctypes.addressof(tsv_buf)

        class _FakeLib:
            @staticmethod
            def TessBaseAPISetImage(api, data_ptr, w, h, bpp, stride):
                seen_heights.append((int(api), int(h)))

            @staticmethod
            def TessBaseAPISetSourceResolution(api, dpi):
                seen_dpis.append(int(dpi))

            @staticmethod
            def TessBaseAPIGetTsvText(api, page):
                return tsv_ptr if int(api) == 1 else 0

            @staticmethod
            def TessDeleteText(ptr):
                pass

        # White canvas with dark stripes in both strips so blank-strip skip does not skip either strip
        green = np.full((200, 300), 255, dtype=np.uint8)
        green[20:40, 20:100] = 20
        green[140:160, 20:100] = 20

        pool = ThreadPoolExecutor(max_workers=2)
        try:
            ocr._lib = _FakeLib()
            ocr._apis = [1, 2]
            ocr._pool = pool

            for sc, expected_overlap, expected_dpi in ((1.0, 20, 96), (2.0, 40, 192), (3.0, 60, 288)):
                seen_heights.clear()
                seen_dpis.clear()
                words = ocr._scan_green_inprocess(green, ox=10, oy=20, sc=sc, min_conf=35.0)
                by_api = dict(seen_heights)
                self.assertEqual(by_api[1], 100 + expected_overlap)
                self.assertEqual(by_api[2], 100 + expected_overlap)
                self.assertEqual(seen_dpis, [expected_dpi, expected_dpi])
                self.assertEqual(len(words), 1)
                self.assertEqual(words[0]["text"], "Retina")
                self.assertEqual(words[0]["x"], 10 + int(round(40 / sc)))
                self.assertEqual(words[0]["y"], 20 + int(round(20 / sc)))
                self.assertEqual(words[0]["w"], max(1, int(round(80 / sc))))
                self.assertEqual(words[0]["h"], max(1, int(round(32 / sc))))
        finally:
            ocr._lib = None
            ocr._apis = []
            ocr._pool = None
            pool.shutdown(wait=True)


class TestMatchOCRPhrasePunctuation(unittest.TestCase):
    def test_punctuation_separators_and_edge_cases(self):
        words = [
            {"text": "File", "x": 20, "y": 40, "w": 32, "h": 18, "conf": 95.0},
            {"text": ">", "x": 58, "y": 40, "w": 10, "h": 18, "conf": 88.0},
            {"text": "Export", "x": 74, "y": 40, "w": 52, "h": 18, "conf": 94.0},
            {"text": "Settings", "x": 20, "y": 90, "w": 64, "h": 18, "conf": 93.0},
            {"text": "|", "x": 90, "y": 90, "w": 6, "h": 18, "conf": 85.0},
            {"text": "Privacy", "x": 102, "y": 90, "w": 56, "h": 18, "conf": 92.0},
            {"text": "Save", "x": 20, "y": 140, "w": 36, "h": 18, "conf": 96.0},
            {"text": "-", "x": 62, "y": 140, "w": 8, "h": 18, "conf": 86.0},
            {"text": "Draft", "x": 76, "y": 140, "w": 42, "h": 18, "conf": 95.0},
            {"text": "+", "x": 300, "y": 40, "w": 16, "h": 18, "conf": 91.0},
            {"text": "auto-save", "x": 300, "y": 90, "w": 72, "h": 18, "conf": 94.0},
            # Distant column on same row as File > Export -> must not falsely pair with Export
            {"text": "Help", "x": 600, "y": 40, "w": 38, "h": 18, "conf": 97.0},
        ]

        hit_menu = fast_ocr.match_ocr_phrase(words, "File > Export")
        self.assertIsNotNone(hit_menu)
        self.assertEqual(hit_menu["match_type"], "phrase_exact")
        self.assertEqual(hit_menu["text"], "File > Export")
        self.assertEqual(hit_menu["bbox"], [20, 40, 106, 18])

        hit_pipe = fast_ocr.match_ocr_phrase(words, "Settings | Privacy")
        self.assertIsNotNone(hit_pipe)
        self.assertEqual(hit_pipe["match_type"], "phrase_exact")
        self.assertEqual(hit_pipe["text"], "Settings | Privacy")

        hit_dash = fast_ocr.match_ocr_phrase(words, "Save - Draft")
        self.assertIsNotNone(hit_dash)
        self.assertEqual(hit_dash["match_type"], "phrase_exact")
        self.assertEqual(hit_dash["text"], "Save - Draft")

        # Punctuation-only query still finds exact symbol button
        hit_plus = fast_ocr.match_ocr_phrase(words, "+")
        self.assertIsNotNone(hit_plus)
        self.assertEqual(hit_plus["match_type"], "exact")
        self.assertEqual(hit_plus["text"], "+")

        # Hyphenated single token still matches cleanly
        hit_hy = fast_ocr.match_ocr_phrase(words, "auto-save")
        self.assertIsNotNone(hit_hy)
        self.assertEqual(hit_hy["match_type"], "exact")

        # Wide horizontal gap still rejected
        self.assertIsNone(fast_ocr.match_ocr_phrase(words, "Export Help"))


if __name__ == "__main__":
    unittest.main()
