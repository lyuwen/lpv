#!/usr/bin/env python3
"""Tests for lpv cursor mode (multi-viewer coordination)."""

import io
import os
import pty
import re
import select
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
import lpv

LPV = str(Path(__file__).parent.parent / "lpv.py")


class TestCursorHelpers:
    def test_offset_from_nattch(self):
        assert lpv.CursorCoordinator._offset_from_nattch(1) == 0
        assert lpv.CursorCoordinator._offset_from_nattch(2) == 1
        assert lpv.CursorCoordinator._offset_from_nattch(5) == 4

    def test_offset_never_negative(self):
        assert lpv.CursorCoordinator._offset_from_nattch(0) == 0

    def test_lockfile_path_format(self):
        p = lpv.CursorCoordinator._lockfile_path("/tmp", "pts/3", 1000)
        assert p == "/tmp/pv-pts_3-1000.lock" or p.endswith("pv-3-1000.lock")

    def test_parse_cpr(self):
        assert lpv.CursorCoordinator._parse_cpr(b"\033[12;1R") == 12
        assert lpv.CursorCoordinator._parse_cpr(b"\033[7;40R") == 7

    def test_parse_cpr_bad(self):
        assert lpv.CursorCoordinator._parse_cpr(b"garbage") is None
        assert lpv.CursorCoordinator._parse_cpr(b"") is None

    def test_pad_name(self):
        assert lpv.CursorCoordinator._pad_name("output", 6) == "output"
        assert lpv.CursorCoordinator._pad_name("in", 6) == "    in"


from unittest.mock import patch, MagicMock


class TestCursorAttach:
    def test_attach_returns_none_when_no_libc(self):
        c = lpv.CursorCoordinator(tty_fd=2)
        with patch.object(lpv, '_load_libc', return_value=None):
            assert c.attach() is None

    def test_attach_returns_none_on_shmget_failure(self):
        c = lpv.CursorCoordinator(tty_fd=2)
        fake = MagicMock()
        fake.shmget.return_value = -1  # failure
        with patch.object(lpv, '_load_libc', return_value=fake), \
             patch('os.ttyname', return_value='/dev/pts/3'), \
             patch('os.geteuid', return_value=1000), \
             patch('fcntl.flock'), \
             patch('builtins.open', MagicMock()):
            assert c.attach() is None

    def test_detach_is_safe_when_not_attached(self):
        c = lpv.CursorCoordinator(tty_fd=2)
        c.detach()  # must not raise

    def test_detach_restores_cursor(self):
        c = lpv.CursorCoordinator(tty_fd=2)
        c.shm_addr = None
        c.shmid = None
        c.lock_fd = None
        buf = io.StringIO()
        with patch('sys.stderr', buf):
            c.detach()
        assert '\033[?25h' in buf.getvalue()

    def test_detach_removes_lockfile_when_created(self):
        import tempfile
        fd, path = tempfile.mkstemp(prefix='lpv-test-lock-')
        os.close(fd)
        c = lpv.CursorCoordinator(tty_fd=2)
        c.created_lock = True
        c.lock_path = path
        c.lock_fd = open(path, 'a+')
        c.shmid = None
        c.shm_addr = None
        c.detach()
        assert not os.path.exists(path)

    def test_shmid_ds_type_selects_by_platform(self):
        with patch.object(lpv.sys, 'platform', 'darwin'):
            assert lpv._shmid_ds_type() is lpv._ShmidDsDarwin
        with patch.object(lpv.sys, 'platform', 'linux'):
            assert lpv._shmid_ds_type() is lpv._ShmidDsLinux

    def test_read_nattch_reads_typed_field(self):
        buf = lpv._ShmidDsLinux()
        buf.shm_nattch = 3
        assert lpv.CursorCoordinator._read_nattch(buf) == 3
        dbuf = lpv._ShmidDsDarwin()
        dbuf.shm_nattch = 2
        assert lpv.CursorCoordinator._read_nattch(dbuf) == 2


class TestRenderAt:
    def test_render_at_writes_positioned_escape(self):
        c = lpv.CursorCoordinator(tty_fd=2)
        c.anchor = 10
        c.offset = 1
        c.lock_fd = None  # render_at must tolerate no lock
        buf = io.StringIO()
        with patch('sys.stderr', buf):
            c.render_at("hello")
        out = buf.getvalue()
        assert "\033[11;1H" in out   # anchor(10)+offset(1)
        assert "hello" in out

    def test_render_at_no_anchor_is_noop(self):
        c = lpv.CursorCoordinator(tty_fd=2)
        c.anchor = None
        buf = io.StringIO()
        with patch('sys.stderr', buf):
            c.render_at("hello")
        assert buf.getvalue() == ""


class TestResolveAnchor:
    def test_resolve_anchor_times_out_without_reply(self):
        # Silent terminal: select never reports data ready, so resolve_anchor
        # must break out and return None instead of blocking on os.read.
        c = lpv.CursorCoordinator(tty_fd=0)
        with patch('termios.tcgetattr', return_value=None), \
             patch('tty.setraw'), \
             patch('termios.tcsetattr'), \
             patch('select.select', return_value=([], [], [])), \
             patch('os.write'):
            result = c.resolve_anchor()
        assert result is None
        assert c.anchor is None


class TestNameWidth:
    def test_pad_name_alignment(self):
        assert lpv.CursorCoordinator._pad_name("in", 6) == "    in"
        assert lpv.CursorCoordinator._pad_name("output", 6) == "output"

    def test_name_width_without_shm_returns_local(self):
        c = lpv.CursorCoordinator(tty_fd=2)
        c.shm_addr = None
        assert c.name_width(4) == 4


class TestSharedAnchor:
    def test_shared_anchor_noop_without_shm(self):
        c = lpv.CursorCoordinator(tty_fd=2)
        c.shm_addr = None
        c._write_shared_anchor(10)      # must not raise
        assert c._read_shared_anchor() is None

    def test_shared_anchor_roundtrip_via_buffer(self):
        # Back the shm region with a real ctypes buffer so from_address works.
        import ctypes
        backing = (ctypes.c_ubyte * 4096)()
        c = lpv.CursorCoordinator(tty_fd=2)
        c.shm_addr = ctypes.addressof(backing)
        assert c._read_shared_anchor() is None  # unset -> 0 -> None
        c._write_shared_anchor(7)
        assert c._read_shared_anchor() == 7

    def test_anchor_offset_clear_of_name_table(self):
        # The shared anchor (4 bytes) must not overlap the name-slot table.
        C = lpv.CursorCoordinator
        name_end = C._LPV_REGION + C._MAX_SLOTS  # 2048 + 64 = 2112
        assert C._ANCHOR_OFFSET >= name_end
        assert C._ANCHOR_OFFSET + 4 <= 4096

    def test_establish_anchor_offset0_queries_and_publishes(self):
        import ctypes
        backing = (ctypes.c_ubyte * 4096)()
        c = lpv.CursorCoordinator(tty_fd=2)
        c.shm_addr = ctypes.addressof(backing)
        c.offset = 0
        with patch.object(c, 'resolve_anchor', return_value=15) as ra:
            assert c.establish_anchor() == 15
            ra.assert_called_once()
        assert c.anchor == 15
        assert c._read_shared_anchor() == 15

    def test_establish_anchor_offset_positive_reads_shared(self):
        import ctypes
        backing = (ctypes.c_ubyte * 4096)()
        c = lpv.CursorCoordinator(tty_fd=2)
        c.shm_addr = ctypes.addressof(backing)
        c._write_shared_anchor(20)
        c.offset = 1
        with patch.object(c, 'resolve_anchor', return_value=99) as ra:
            assert c.establish_anchor() == 20  # reads shared, not its own query
            ra.assert_not_called()
        assert c.anchor == 20

    def test_establish_anchor_offset_positive_falls_back(self):
        import ctypes
        backing = (ctypes.c_ubyte * 4096)()
        c = lpv.CursorCoordinator(tty_fd=2)
        c.shm_addr = ctypes.addressof(backing)  # shared anchor unset (0)
        c.offset = 2
        with patch.object(c, 'resolve_anchor', return_value=42) as ra:
            assert c.establish_anchor() == 42  # falls back to own query
            ra.assert_called_once()


class TestCursorFlag:
    def test_cursor_flag_accepted_and_passthrough(self):
        data = "a\nb\nc\n"
        r = subprocess.run([sys.executable, LPV, "-c"], input=data,
                           capture_output=True, text=True)
        assert r.returncode == 0
        assert r.stdout == data  # stderr not a tty -> plain fallback

    def test_cursor_help_lists_flag(self):
        r = subprocess.run([sys.executable, LPV, "-h"],
                           capture_output=True, text=True)
        assert "--cursor" in r.stdout


class TestPtyIntegration:
    def _run_under_pty(self, argv, feed):
        try:
            pid, fd = pty.fork()
        except (OSError, AttributeError) as e:
            pytest.skip(f"pty.fork unavailable: {e}")
        if pid == 0:
            # Child: exec the real lpv process on the pty slave, so its
            # sys.stderr.isatty() is True and cursor mode actually engages.
            os.execvp(sys.executable, [sys.executable] + argv)
            os._exit(127)  # pragma: no cover - only if execvp fails
        # Parent: play the terminal on the master fd.
        captured = b''
        try:
            os.write(fd, feed)
        except OSError:
            pass
        responded = False  # answer the \033[6n (DSR) query exactly once
        # Bounded read loop: decrements on every idle poll so it can never
        # hang CI. 200 * 0.05s = 10s hard ceiling, but we break out much
        # sooner once the CUP sequence is seen.
        deadline_reads = 200
        while deadline_reads > 0:
            deadline_reads -= 1
            r, _, _ = select.select([fd], [], [], 0.05)
            if not r:
                continue
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            captured += chunk
            # Under a bare pty nothing answers the child's cursor-position
            # request, so resolve_anchor() would time out and cursor mode
            # would fall back to plain mode (no CUP). Play the terminal:
            # reply to the Device Status Report with a fake CPR so the
            # child's resolve_anchor() succeeds and cursor mode engages.
            if not responded and b'\033[6n' in captured:
                try:
                    os.write(fd, b'\033[5;1R')
                except OSError:
                    pass
                responded = True
            # lpv reads its stdin until EOF; under a pty the slave never sees
            # EOF from our one-shot feed, so the child would run forever. Once
            # we've observed the CUP sequence we've proven what we needed, so
            # stop reading and tear the child down below.
            if b';1H' in captured:
                break
        # Reliable teardown: terminate the child (it may still be blocked
        # reading stdin) and reap it without ever blocking indefinitely.
        try:
            os.close(fd)
        except OSError:
            pass
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                break
            for _ in range(20):  # up to ~1s per signal
                wpid, _ = os.waitpid(pid, os.WNOHANG)
                if wpid == pid:
                    return captured
                time.sleep(0.05)
        try:
            os.waitpid(pid, 0)
        except ChildProcessError:
            pass
        return captured

    def test_single_cursor_instance_emits_cup(self):
        # One lpv -c under a pty should emit a CUP (\033[<n>;1H) sequence.
        out = self._run_under_pty([LPV, "-c", "-N", "x"], b"a\nb\nc\n")
        assert b";1H" in out

    def _run_pipeline_under_pty(self, pipeline, timeout=12.0):
        """Run a shell pipeline under a single pty, answering every DSR."""
        try:
            pid, fd = pty.fork()
        except (OSError, AttributeError) as e:
            pytest.skip(f"pty.fork unavailable: {e}")
        if pid == 0:
            os.execvp('bash', ['bash', '-lc', pipeline])
            os._exit(127)  # pragma: no cover
        captured = b''
        start = time.time()
        cup_re = re.compile(rb'\033\[(\d+);1H')
        while time.time() - start < timeout:
            r, _, _ = select.select([fd], [], [], 0.05)
            if not r:
                # Reap if the pipeline finished on its own.
                wpid, _ = os.waitpid(pid, os.WNOHANG)
                if wpid == pid:
                    pid = None
                    break
                continue
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            captured += chunk
            # Answer EVERY DSR (\033[6n) we see; there may be two (one per lpv).
            n_req = captured.count(b'\033[6n')
            n_ans = getattr(self, '_dsr_answered', 0)
            for _ in range(n_req - n_ans):
                try:
                    os.write(fd, b'\033[5;1R')
                except OSError:
                    pass
            self._dsr_answered = n_req
            # Stop once we've seen two distinct CUP rows.
            rows = {int(m) for m in cup_re.findall(captured)}
            if len(rows) >= 2:
                break
        self._dsr_answered = 0
        try:
            os.close(fd)
        except OSError:
            pass
        if pid is not None:
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.kill(pid, sig)
                except ProcessLookupError:
                    break
                for _ in range(20):
                    try:
                        wpid, _ = os.waitpid(pid, os.WNOHANG)
                    except ChildProcessError:
                        wpid = pid
                    if wpid == pid:
                        break
                    time.sleep(0.05)
        return captured

    def test_two_cursor_instances_get_distinct_rows(self):
        # Two `lpv -c` sharing one pty must render on DISTINCT (adjacent) rows,
        # proving the shared-anchor + offset stacking works end to end.
        import tempfile
        data = b"".join(b"line%d\n" % i for i in range(50))
        with tempfile.NamedTemporaryFile('wb', suffix='.txt', delete=False) as tf:
            tf.write(data)
            datafile = tf.name
        try:
            pipeline = (
                f"{sys.executable} {LPV} -c -N a {datafile} | "
                f"{sys.executable} {LPV} -c -N b >/dev/null"
            )
            out = self._run_pipeline_under_pty(pipeline)
        finally:
            try:
                os.remove(datafile)
            except OSError:
                pass
        rows = sorted({int(m) for m in re.findall(rb'\033\[(\d+);1H', out)})
        assert len(rows) >= 2, (
            f"expected >=2 distinct CUP rows, got {rows} from {out!r}"
        )
        # Rows should be adjacent (shared_anchor + offset 0/1).
        assert rows[1] - rows[0] == 1, f"rows not adjacent: {rows}"
