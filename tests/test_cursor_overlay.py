"""Cross-platform unit tests for CursorOverlay concurrency, dirty rects, and Wayland wire safety."""

from __future__ import annotations

import os
import struct
import subprocess
import sys
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import cursor_overlay


def _make_stub_wayland_overlay() -> cursor_overlay._WaylandLayerOverlay:
    """Create a _WaylandLayerOverlay without touching a real Wayland socket."""
    ov = cursor_overlay._WaylandLayerOverlay.__new__(cursor_overlay._WaylandLayerOverlay)
    ov._w = 0
    ov._h = 0
    ov._buf_w = 0
    ov._buf_h = 0
    ov._sock = None
    ov._rx_buf = b""
    ov._next_id = 20
    ov._reg_id = 2
    ov._sync_id = 3
    ov._sync_done = False
    ov._globals = {}
    ov._shm_id = 4
    ov._surface_id = 5
    ov._layer_id = 6
    ov._pool_id = 0
    ov._buffers = [10, 11]
    ov._buf_busy = [True, True]
    ov._buf_dirty = [None, None]
    ov._committed_dirty = None
    ov._memfd = -1
    ov._mm = None
    ov._views = []
    ov._surfaces = []
    ov._frame_size = 0
    ov._configured = False
    ov._needs_realloc = False
    ov._closed = False
    ov._ready = True
    return ov


class TestWaylandWireAndShm(unittest.TestCase):
    def test_wl_str_wl_msg_and_rect_union(self):
        # Empty string: length 1 (NUL) padded to 4 bytes
        s0 = cursor_overlay._wl_str("")
        self.assertEqual(len(s0), 8)
        self.assertEqual(struct.unpack_from("<I", s0, 0)[0], 1)
        self.assertEqual(s0[4:], b"\x00\x00\x00\x00")

        # 6-byte string + NUL = 7 bytes -> padded to 8 bytes
        s1 = cursor_overlay._wl_str("wl_shm")
        self.assertEqual(len(s1), 12)
        self.assertEqual(struct.unpack_from("<I", s1, 0)[0], 7)
        self.assertEqual(s1[4:11], b"wl_shm\x00")
        self.assertEqual(s1[11:], b"\x00")

        # Exact 4-byte multiple ("abc\x00") requires 0 padding bytes
        s2 = cursor_overlay._wl_str("abc")
        self.assertEqual(len(s2), 8)
        self.assertEqual(struct.unpack_from("<I", s2, 0)[0], 4)

        # Message framing: <oid, (size << 16) | opcode> + payload
        msg = cursor_overlay._wl_msg(7, 3, b"\x01\x02\x03\x04")
        oid, sz_op = struct.unpack_from("<II", msg, 0)
        self.assertEqual(oid, 7)
        self.assertEqual(sz_op >> 16, 12)
        self.assertEqual(sz_op & 0xFFFF, 3)
        self.assertEqual(msg[8:], b"\x01\x02\x03\x04")

        # Rect union handles None and overlapping/disjoint rects
        self.assertIsNone(cursor_overlay._rect_union(None, None))
        self.assertEqual(cursor_overlay._rect_union(None, (1, 2, 3, 4)), (1, 2, 3, 4))
        self.assertEqual(cursor_overlay._rect_union((1, 2, 3, 4), None), (1, 2, 3, 4))
        self.assertEqual(cursor_overlay._rect_union((10, 20, 30, 40), (50, 5, 20, 80)), (10, 5, 60, 80))

    def test_wayland_handle_event_valid_and_malformed_packets(self):
        ov = _make_stub_wayland_overlay()
        sent: list[bytes] = []
        ov._send = lambda data, fds=None: sent.append(data)

        # Valid wl_registry.global
        payload_glob = struct.pack("<I", 42) + cursor_overlay._wl_str("wl_compositor") + struct.pack("<I", 4)
        ov._handle_event(ov._reg_id, 0, payload_glob)
        self.assertFalse(ov._closed)
        self.assertEqual(ov._globals["wl_compositor"], (42, 4))

        # Valid wl_callback.done
        ov._handle_event(ov._sync_id, 0, b"")
        self.assertTrue(ov._sync_done)

        # Valid zwlr_layer_surface_v1.configure (initial + resize)
        ov._handle_event(ov._layer_id, 0, struct.pack("<III", 99, 1920, 1080))
        self.assertTrue(ov._configured)
        self.assertEqual((ov._w, ov._h), (1920, 1080))
        self.assertFalse(ov._needs_realloc)
        self.assertEqual(sent[-1], cursor_overlay._wl_msg(ov._layer_id, 6, struct.pack("<I", 99)))

        ov._buf_w = 1920
        ov._handle_event(ov._layer_id, 0, struct.pack("<III", 100, 2560, 1440))
        self.assertEqual((ov._w, ov._h), (2560, 1440))
        self.assertTrue(ov._needs_realloc)

        # Valid wl_buffer.release
        ov._handle_event(11, 0, b"")
        self.assertEqual(ov._buf_busy, [True, False])

        # Valid wl_display.error and layer closed
        ov._handle_event(1, 0, b"")
        self.assertTrue(ov._closed)
        ov._closed = False
        ov._handle_event(ov._layer_id, 1, b"")
        self.assertTrue(ov._closed)

        # Truncated / malformed events must mark _closed=True cleanly without raising struct.error
        malformed_cases = (
            (ov._reg_id, 0, b""),
            (ov._reg_id, 0, b"\x01\x02\x03\x04"),
            (ov._reg_id, 0, struct.pack("<III", 1, 0, 1)),  # slen == 0
            (ov._reg_id, 0, struct.pack("<II", 1, 10) + b"short"),  # truncated string
            (ov._reg_id, 0, struct.pack("<II", 1, 4) + b"abc\x00"),  # missing 4-byte version
            (ov._reg_id, 0, struct.pack("<II", 1, 0xFFFFFFFF) + b"xxxx"),  # huge slen
            (ov._layer_id, 0, struct.pack("<II", 1, 1920)),  # truncated configure (< 12 bytes)
        )
        for oid, op, payload in malformed_cases:
            ov._closed = False
            ov._handle_event(oid, op, payload)
            self.assertTrue(ov._closed, msg=f"Expected _closed=True for oid={oid} op={op} payload={payload!r}")

    def test_wayland_alloc_shm_cleans_up_on_send_failure(self):
        class _FakeMmap(bytearray):
            def __init__(self, size: int):
                super().__init__(size)
                self.closed = False

            def close(self) -> None:
                self.closed = True

        class _FakeSurface:
            def __init__(self):
                self.finished = False

            def finish(self) -> None:
                self.finished = True

        fake_surfaces: list[_FakeSurface] = []
        fake_cairo = types.ModuleType("cairo")
        fake_cairo.FORMAT_ARGB32 = 0

        def _create_for_data(view, fmt, w, h, stride):
            s = _FakeSurface()
            fake_surfaces.append(s)
            return s

        fake_cairo.ImageSurface = types.SimpleNamespace(create_for_data=_create_for_data)

        next_fd = 900
        opened_fds: list[int] = []
        closed_fds: list[int] = []
        created_mms: list[_FakeMmap] = []
        real_ftruncate = os.ftruncate
        real_close = os.close

        def fake_memfd_create(name, flags=0):
            nonlocal next_fd
            next_fd += 1
            opened_fds.append(next_fd)
            return next_fd

        def fake_ftruncate(fd, size):
            if fd in opened_fds:
                return
            real_ftruncate(fd, size)

        def fake_close(fd):
            if fd in opened_fds:
                closed_fds.append(fd)
                return
            real_close(fd)

        def fake_mmap(fd, size, *args, **kwargs):
            mm = _FakeMmap(size)
            created_mms.append(mm)
            return mm

        with (
            mock.patch.dict(sys.modules, {"cairo": fake_cairo}),
            mock.patch.object(cursor_overlay.os, "memfd_create", side_effect=fake_memfd_create, create=True),
            mock.patch.object(cursor_overlay.os, "MFD_CLOEXEC", 1, create=True),
            mock.patch.object(cursor_overlay.os, "ftruncate", side_effect=fake_ftruncate),
            mock.patch.object(cursor_overlay.os, "close", side_effect=fake_close),
            mock.patch.object(cursor_overlay.mmap, "mmap", side_effect=fake_mmap),
            mock.patch.object(cursor_overlay.mmap, "MAP_SHARED", 1, create=True),
            mock.patch.object(cursor_overlay.mmap, "PROT_READ", 1, create=True),
            mock.patch.object(cursor_overlay.mmap, "PROT_WRITE", 2, create=True),
        ):
            # Case 1: _send() fails on create_pool -> memfd + mmap must be destroyed immediately
            ov1 = _make_stub_wayland_overlay()
            ov1._buffers = []

            def fail_on_pool(data, fds=None):
                ov1._closed = True

            ov1._send = fail_on_pool
            self.assertFalse(ov1._alloc_shm(64, 48))
            self.assertEqual(ov1._memfd, -1)
            self.assertIsNone(ov1._mm)
            self.assertEqual(ov1._pool_id, 0)
            self.assertTrue(created_mms[0].closed)
            self.assertEqual(closed_fds, [901])

            # Case 2: _send() fails on second wl_buffer -> first surface/view + mmap + memfd cleaned up
            ov2 = _make_stub_wayland_overlay()
            ov2._buffers = []
            send_calls = 0

            def fail_on_third_send(data, fds=None):
                nonlocal send_calls
                send_calls += 1
                if send_calls == 3:
                    ov2._closed = True

            ov2._send = fail_on_third_send
            self.assertFalse(ov2._alloc_shm(64, 48))
            self.assertEqual(ov2._memfd, -1)
            self.assertIsNone(ov2._mm)
            self.assertEqual(ov2._buffers, [])
            self.assertEqual(ov2._views, [])
            self.assertEqual(ov2._surfaces, [])
            self.assertTrue(fake_surfaces[0].finished)
            self.assertTrue(created_mms[1].closed)
            self.assertEqual(closed_fds, [901, 902])


class TestCursorOverlayConcurrencyAndState(unittest.TestCase):
    def test_lost_wakeup_immunity_during_idle_transition(self):
        hide_entered = threading.Event()
        allow_hide_exit = threading.Event()
        first_rendered = threading.Event()
        woken_rendered = threading.Event()
        renders: list[tuple[float, float, float, str]] = []

        class _SyncBackend:
            def render(self, cx, cy, alpha, label, ripples, now):
                renders.append((cx, cy, alpha, label))
                if label == "First" and alpha > 0.5:
                    first_rendered.set()
                elif alpha <= 0.01 and not hide_entered.is_set():
                    hide_entered.set()
                    allow_hide_exit.wait(timeout=2.0)
                elif label == "Woken" and alpha > 0.5:
                    woken_rendered.set()
                return (int(cx) - 20, int(cy) - 20, 120, 60) if alpha > 0.01 else None

            def close(self):
                pass

        ov = cursor_overlay.CursorOverlay()
        ov._enabled = True
        ov._create_backend = lambda: _SyncBackend()
        try:
            with mock.patch.dict(os.environ, {"DISPLAY": ":0"}):
                ov.show_move(100, 100, label="First")
                self.assertTrue(first_rendered.wait(timeout=1.0), "Initial render did not run")

                # Trigger hide() -> renders alpha=0.0 and prepares to enter the 1.0 s idle wait
                ov.hide()
                self.assertTrue(hide_entered.wait(timeout=1.0), "Hide render did not run")

                # Deliver a wakeup WHILE hide render is executing, right before _wake.wait(timeout=1.0)
                t0 = time.monotonic()
                ov.show_move(777, 555, label="Woken")
                allow_hide_exit.set()

                # Must wake immediately (well under the 1.0 s idle timeout)
                self.assertTrue(woken_rendered.wait(timeout=0.4), "Wakeup was lost and stalled in idle wait")
                elapsed = time.monotonic() - t0
                self.assertLess(elapsed, 0.4)
        finally:
            allow_hide_exit.set()
            ov.close()

    def test_concurrent_start_and_close_never_spawns_duplicate_threads(self):
        state_lock = threading.Lock()
        create_count = 0
        close_count = 0
        active_count = 0
        max_active = 0
        rendered = threading.Event()

        class _CountingBackend:
            def __init__(self):
                nonlocal create_count, active_count, max_active
                with state_lock:
                    create_count += 1
                    active_count += 1
                    max_active = max(max_active, active_count)

            def render(self, cx, cy, alpha, label, ripples, now):
                rendered.set()
                return (int(cx), int(cy), 80, 40)

            def close(self):
                nonlocal close_count, active_count
                with state_lock:
                    close_count += 1
                    active_count -= 1

        ov = cursor_overlay.CursorOverlay()
        ov._enabled = True
        ov._create_backend = lambda: _CountingBackend()
        barrier = threading.Barrier(8)
        threads = [
            threading.Thread(
                target=lambda idx=i: (barrier.wait(), ov.show_move(idx * 25.0, idx * 15.0, label=f"T{idx}")),
                daemon=True,
            )
            for i in range(8)
        ]
        try:
            with mock.patch.dict(os.environ, {"DISPLAY": ":0"}):
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=2.0)
                self.assertTrue(rendered.wait(timeout=1.0))
            ov.close()
            self.assertEqual(create_count, 1)
            self.assertEqual(max_active, 1)
            self.assertEqual(close_count, 1)
            self.assertIsNone(ov._thread)
        finally:
            ov.close()

    def test_close_aborts_slow_backend_init_and_mac_proxy_early(self):
        # 1. CursorOverlay.close() stops a slow _create_backend() cleanly without concurrent restarts
        in_init = threading.Event()
        ov = cursor_overlay.CursorOverlay()
        ov._enabled = True

        def slow_create():
            in_init.set()
            ov._stop.wait(timeout=3.0)
            return None

        ov._create_backend = slow_create
        try:
            with mock.patch.dict(os.environ, {"DISPLAY": ":0"}):
                ov.show_move(10, 20)
                self.assertTrue(in_init.wait(timeout=1.0))
                t0 = time.monotonic()
                ov.close()
                self.assertLess(time.monotonic() - t0, 0.5)
                self.assertIsNone(ov._thread)
        finally:
            ov.close()

        # 2. _MacAppKitOverlayProxy._init() aborts early when stop_event is signaled instead of waiting 4.0 s
        stop_ev = threading.Event()
        terminated = False
        stdin_closed = False
        stdout_closed = False
        polls = 0

        class _FakeStream:
            def __init__(self, kind: str):
                self._kind = kind

            def write(self, data):
                return len(data)

            def flush(self):
                pass

            def close(self):
                nonlocal stdin_closed, stdout_closed
                if self._kind == "in":
                    stdin_closed = True
                else:
                    stdout_closed = True

        class _FakeProc:
            def __init__(self):
                self.stdin = _FakeStream("in")
                self.stdout = _FakeStream("out")
                self._exited = False

            def poll(self):
                return 0 if self._exited else None

            def wait(self, timeout=None):
                if self._exited:
                    return 0
                raise subprocess.TimeoutExpired(cmd="helper", timeout=timeout or 0.1)

            def terminate(self):
                nonlocal terminated
                terminated = True
                self._exited = True

            def kill(self):
                self._exited = True

        def fake_select(rlist, wlist, xlist, timeout=None):
            nonlocal polls
            polls += 1
            if polls >= 2:
                stop_ev.set()
            return ([], [], [])

        with (
            mock.patch.object(cursor_overlay.sys, "platform", "darwin"),
            mock.patch.object(cursor_overlay.subprocess, "Popen", return_value=_FakeProc()),
            mock.patch.object(cursor_overlay.select, "select", side_effect=fake_select),
        ):
            t0 = time.monotonic()
            proxy = cursor_overlay._MacAppKitOverlayProxy(stop_event=stop_ev)
            elapsed = time.monotonic() - t0

        self.assertFalse(proxy.ready)
        self.assertLess(elapsed, 0.5, "MacAppKitOverlayProxy did not abort early on stop_event")
        self.assertTrue(terminated)
        self.assertTrue(stdin_closed)
        self.assertTrue(stdout_closed)

    def test_glide_to_initial_dirty_rect_unions_start_and_dest(self):
        ov = cursor_overlay.CursorOverlay()
        ov._enabled = True
        ov._ensure_started = lambda: None
        try:
            ov.glide_to(800, 600, label="Click", duration_ms=100, from_pos=(100, 120))
            r = ov.active_dirty_rect()
            # Union of start (64, 84, 200, 100) and dest (764, 564, 200, 100) -> (64, 84, 900, 580)
            self.assertEqual(r, (64, 84, 900, 580))

            # Reverse glide produces the exact same bounding union
            ov.glide_to(100, 120, label="Back", duration_ms=100, from_pos=(800, 600))
            self.assertEqual(ov.active_dirty_rect(), (64, 84, 900, 580))

            # Instant snap (duration_ms=0) keeps tight rect around destination only
            ov.glide_to(800, 600, label="Snap", duration_ms=0, from_pos=(100, 120))
            self.assertEqual(ov.active_dirty_rect(), (764, 564, 200, 100))
        finally:
            ov.close()

    def test_unavailable_headless_and_capture_excluded_overlays_never_blind_diff_frames(self):
        import capture
        import numpy as np

        # 1. Headless Linux (no DISPLAY / WAYLAND_DISPLAY): never reports a dirty rect
        ov_headless = cursor_overlay.CursorOverlay()
        ov_headless._enabled = True
        try:
            with (
                mock.patch.object(cursor_overlay.sys, "platform", "linux"),
                mock.patch.dict(os.environ, {}, clear=True),
            ):
                ov_headless.show_move(200, 150)
                ov_headless.glide_to(300, 250, duration_ms=80, from_pos=(200, 150))
                ov_headless.show_click(300, 250)
                self.assertEqual(ov_headless.backend, "headless")
                self.assertIsNone(ov_headless.active_dirty_rect())
        finally:
            ov_headless.close()

        # 2. Unavailable backend (e.g., X11 or GNOME Wayland without layer-shell) clears rect
        #    and does not blind ScreenCapture.diff_frames() at clicked coordinates
        create_calls = 0

        def _no_backend():
            nonlocal create_calls
            create_calls += 1
            return None

        ov_unavail = cursor_overlay.CursorOverlay()
        ov_unavail._enabled = True
        ov_unavail._create_backend = _no_backend
        try:
            with mock.patch.dict(os.environ, {"DISPLAY": ":0"}):
                ov_unavail.show_click(200, 150)
                t = ov_unavail._thread
                if t is not None:
                    t.join(timeout=1.0)
                self.assertEqual(ov_unavail.backend, "unavailable")
                self.assertIsNone(ov_unavail.active_dirty_rect())

                # Subsequent moves/clicks stay unavailable and do not respawn the thread
                ov_unavail.show_move(200, 150)
                ov_unavail.glide_to(240, 180, duration_ms=60, from_pos=(200, 150))
                ov_unavail.show_click(200, 150)
                self.assertEqual(create_calls, 1)
                self.assertIsNone(ov_unavail.active_dirty_rect())

            before_arr = np.full((300, 400, 4), 25, dtype=np.uint8)
            after_arr = before_arr.copy()
            after_arr[135:175, 180:240, :3] = 240  # real button highlight right under click (200, 150)
            f_before = capture.Frame(before_arr, 0, 0, 400, 300, 1.0, "synthetic", 0.2)
            f_after = capture.Frame(after_arr, 0, 0, 400, 300, 1.0, "synthetic", 0.2)
            r = ov_unavail.active_dirty_rect()
            cap_inst = capture.ScreenCapture.__new__(capture.ScreenCapture)
            diff = cap_inst.diff_frames(f_before, f_after, ignore_rects=[r] if r else None)
            self.assertGreater(diff["changed_pct"], 1.0)
            self.assertIsNotNone(diff["changed_bbox"])
            self.assertAlmostEqual(diff["changed_bbox"][0], 180, delta=3)
            self.assertAlmostEqual(diff["changed_bbox"][1], 135, delta=3)
        finally:
            ov_unavail.close()

        # 3. Capture-excluded backend (Windows WDA_EXCLUDEFROMCAPTURE) never masks diffs
        rendered = threading.Event()

        class _ExcludedBackend:
            capture_excluded = True

            def render(self, cx, cy, alpha, label, ripples, now):
                rendered.set()
                return (int(cx) - 40, int(cy) - 40, 160, 90)

            def close(self):
                pass

        ov_excl = cursor_overlay.CursorOverlay()
        ov_excl._enabled = True
        ov_excl._create_backend = lambda: _ExcludedBackend()
        try:
            with mock.patch.dict(os.environ, {"DISPLAY": ":0"}):
                ov_excl.show_click(200, 150)
                self.assertTrue(rendered.wait(timeout=1.0))
                ov_excl.show_move(220, 160)
                ov_excl.glide_to(260, 200, duration_ms=50, from_pos=(220, 160))
                self.assertIsNone(ov_excl.active_dirty_rect())
        finally:
            ov_excl.close()

        # 4. Dead non-lazy backend thread returns None even if _active_rect was stale
        ov_dead = cursor_overlay.CursorOverlay()
        ov_dead._enabled = True
        ov_dead._backend_name = "wayland-layer-shell"
        ov_dead._thread = None
        ov_dead._active_rect = (10, 10, 80, 50)
        self.assertIsNone(ov_dead.active_dirty_rect())


if __name__ == "__main__":
    unittest.main()
