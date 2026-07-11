#!/usr/bin/env python3
"""Tests for lpv cursor mode (multi-viewer coordination)."""

import io
import os
import subprocess
import sys
from pathlib import Path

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
