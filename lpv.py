#!/usr/bin/env python3
"""
lpv - Line-counting Progress Viewer
A pipe viewer that counts lines instead of bytes.
"""

import sys
import os
import re
import argparse
import time
import signal
import ctypes
import fcntl
from typing import Optional, BinaryIO


__version__ = "0.1.0"


class ProgressDisplay:
    """Handles progress display on stderr."""

    # ANSI escape codes for cursor control
    HIDE_CURSOR = '\033[?25l'
    SHOW_CURSOR = '\033[?25h'

    def __init__(self, total_lines: Optional[int], interval: float,
                 numeric: bool, name: Optional[str], quiet: bool, width: Optional[int],
                 coordinator=None):
        self.total_lines = total_lines
        self.interval = interval
        self.numeric = numeric
        self.name = name
        self._display_name = self.name
        self.quiet = quiet
        self.coordinator = coordinator
        # Cached shared name width (published once via the coordinator in
        # show_initial()); avoids re-scanning/re-writing the shm name slot on
        # every update() tick. Best-effort: a later instance widening the max
        # after we cache won't retroactively re-pad this instance.
        self._cached_name_width = None
        self.width = width or self._get_terminal_width()
        self.lines_processed = 0
        self.bytes_processed = 0
        self.start_time = time.time()
        self.last_update = 0.0
        self.show_progress = sys.stderr.isatty() and not quiet
        # Calculate max width needed for line count display
        # Allow for up to 10 digits if unknown, or actual digit count + 1
        self.max_lines_width = len(str(total_lines)) if total_lines else 10
        # Track the actual max width seen to handle overflow
        self._seen_max_lines_width = self.max_lines_width

    def _get_terminal_width(self) -> int:
        """Get terminal width, default to 80."""
        try:
            return os.get_terminal_size(sys.stderr.fileno()).columns
        except (OSError, AttributeError):
            return 80

    def _format_time(self, seconds: float) -> str:
        """Format seconds as H:MM:SS or M:SS."""
        hours = int(seconds // 3600)
        minutes = int((seconds % 3600) // 60)
        secs = int(seconds % 60)
        if hours > 0:
            return f"{hours}:{minutes:02d}:{secs:02d}"
        return f"{minutes}:{secs:02d}"

    def _format_bytes(self, bytes_count: int) -> str:
        """Format bytes as human-readable size with fixed width."""
        size = float(bytes_count)
        for unit in ['B', 'KiB', 'MiB', 'GiB', 'TiB']:
            if size < 1024.0:
                if unit == 'B':
                    return f"{size:5.0f}{unit:>3}"
                return f"{size:5.1f}{unit:>3}"
            size /= 1024.0
        return f"{size:5.1f}PiB"

    def _format_rate(self, bytes_per_sec: float) -> str:
        """Format byte rate as human-readable throughput with fixed width."""
        for unit in ['B/s', 'KiB/s', 'MiB/s', 'GiB/s', 'TiB/s']:
            if bytes_per_sec < 1024.0:
                if unit == 'B/s':
                    return f"{bytes_per_sec:5.0f}{unit:>5}"
                return f"{bytes_per_sec:5.1f}{unit:>5}"
            bytes_per_sec /= 1024.0
        return f"{bytes_per_sec:5.1f}PiB/s"

    def _calculate_rate(self, elapsed: float) -> float:
        """Calculate lines per second."""
        if elapsed < 0.001:
            return 0.0
        return self.lines_processed / elapsed

    def _calculate_byte_rate(self, elapsed: float) -> float:
        """Calculate bytes per second."""
        if elapsed < 0.001:
            return 0.0
        return self.bytes_processed / elapsed

    def _calculate_eta(self, elapsed: float) -> Optional[float]:
        """Calculate estimated time remaining."""
        if not self.total_lines or self.lines_processed == 0:
            return None
        rate = self._calculate_rate(elapsed)
        if rate < 0.001:
            return None
        remaining = self.total_lines - self.lines_processed
        return remaining / rate

    def _format_number_fixed(self, value: int, width: int) -> str:
        """Format a number with fixed width, handling overflow gracefully."""
        s = str(value)
        if len(s) <= width:
            return s.rjust(width)
        # Update the seen max width for future renders
        self._seen_max_lines_width = max(self._seen_max_lines_width, len(s))
        # If overflow, still right-align but it will expand
        return s.rjust(width)

    def _format_rate_fixed(self, rate: float, width: int = 5) -> str:
        """Format a rate with fixed width, handling overflow gracefully."""
        s = f"{rate:.0f}"
        if len(s) <= width:
            return s.rjust(width)
        # If overflow, use compact notation
        if rate >= 1e6:
            compact = f"{rate/1e6:.1f}M"
            if len(compact) <= width:
                return compact.rjust(width)
        elif rate >= 1e3:
            compact = f"{rate/1e3:.1f}K"
            if len(compact) <= width:
                return compact.rjust(width)
        # Last resort: show as-is (will exceed width)
        return s.rjust(width)

    def _render_progress_bar(self, elapsed: float) -> str:
        """Render progress bar for known-size mode."""
        if not self.total_lines:
            return self._render_stream_mode(elapsed)

        percentage = min(100, int(100 * self.lines_processed / self.total_lines))
        rate = self._calculate_rate(elapsed)
        byte_rate = self._calculate_byte_rate(elapsed)

        prefix = f"{self._display_name}: " if self._display_name else ""

        # Build status parts with fixed-width fields using overflow-safe helpers
        lines_str = self._format_number_fixed(self.lines_processed, self.max_lines_width)
        rate_str = self._format_rate_fixed(rate, 5)
        time_str = self._format_time(elapsed)
        bytes_str = self._format_bytes(self.bytes_processed)
        rate_bytes_str = self._format_rate(byte_rate)

        # Format: "N lines R/s T | B [R] [====>  ] P%"
        # More compact: combine rates with their values
        stats = f"{lines_str} {rate_str}/s {time_str}"
        byte_info = f"{bytes_str} [{rate_bytes_str}]"
        bar_suffix = f" {percentage:3d}%"

        # Calculate available width for progress bar
        prefix_len = len(prefix)
        stats_len = len(stats)
        byte_info_len = len(byte_info)
        bar_suffix_len = len(bar_suffix)

        # Format: "{prefix}{stats} | {byte_info} [{bar}]{bar_suffix}"
        status_line_len = prefix_len + stats_len + 3 + byte_info_len + 3 + bar_suffix_len  # " | ", " [" and "]"
        available_for_bar = self.width - status_line_len

        if available_for_bar < 10:
            # Not enough space for bar, show compact format
            compact = f"{prefix}{lines_str} {rate_str}/s {time_str} | {bytes_str} {percentage:3d}%"
            if len(compact) <= self.width:
                return compact
            # Ultra-compact if still too long
            return f"{prefix}{lines_str} {bytes_str} {percentage:3d}%"

        # Render progress bar
        filled = int(available_for_bar * self.lines_processed / self.total_lines)
        bar = "=" * filled + ">" + " " * (available_for_bar - filled - 1)

        result = f"{prefix}{stats} | {byte_info} [{bar}]{bar_suffix}"

        # Ensure we don't exceed width
        if len(result) > self.width:
            result = result[:self.width]

        return result

    def _render_stream_mode(self, elapsed: float) -> str:
        """Render progress for stream mode (unknown size)."""
        rate = self._calculate_rate(elapsed)
        byte_rate = self._calculate_byte_rate(elapsed)
        prefix = f"{self._display_name}: " if self._display_name else ""

        # Build the status line with proper spacing and fixed-width fields using overflow-safe helpers
        lines_str = self._format_number_fixed(self.lines_processed, 10)
        rate_str = self._format_rate_fixed(rate, 6)
        parts = [
            f"{lines_str} lines",
            f"{rate_str} lines/s",
            f"elapsed: {self._format_time(elapsed)}",
            f"{self._format_bytes(self.bytes_processed)}",
            f"{self._format_time(elapsed)}",
            f"[{self._format_rate(byte_rate)}]"
        ]

        status = f"{prefix}{' | '.join(parts[:3])}    {' '.join(parts[3:])}"

        # Truncate if too long
        if len(status) > self.width:
            # Try without byte details first
            status = f"{prefix}{lines_str} lines | {rate_str} lines/s | {self._format_time(elapsed)} | {self._format_bytes(self.bytes_processed)}"
            if len(status) > self.width:
                # Minimal format
                status = f"{prefix}{lines_str} lines | {self._format_bytes(self.bytes_processed)}"
                if len(status) > self.width:
                    status = status[:self.width]

        return status

    def _render_numeric(self, elapsed: float) -> str:
        """Render numeric output for scripting."""
        rate = self._calculate_rate(elapsed)
        if self.total_lines:
            percentage = min(100, int(100 * self.lines_processed / self.total_lines))
            return f"{self.lines_processed} {self.total_lines} {percentage} {rate:.2f}"
        return f"{self.lines_processed} {rate:.2f}"

    def update(self, force: bool = False) -> None:
        """Update progress display if enough time has passed."""
        if not self.show_progress:
            return

        current_time = time.time()
        if not force and (current_time - self.last_update) < self.interval:
            return

        self.last_update = current_time
        elapsed = current_time - self.start_time

        if self.coordinator is not None and self.name:
            w = self._cached_name_width
            if w is None:
                # Not yet published (update() before show_initial()); publish now.
                w = self.coordinator.name_width(len(self.name))
                self._cached_name_width = w
            self._display_name = self.coordinator._pad_name(self.name, w)
        else:
            self._display_name = self.name

        if self.numeric:
            output = self._render_numeric(elapsed)
        elif self.total_lines:
            output = self._render_progress_bar(elapsed)
        else:
            output = self._render_stream_mode(elapsed)

        # Pad output to terminal width to maintain consistent size
        # This prevents display flickering from varying digit counts
        padded_output = output.ljust(self.width)
        if self.coordinator is not None:
            self.coordinator.render_at(padded_output)
        else:
            sys.stderr.write(f"\r{padded_output}")
            sys.stderr.flush()

    def increment(self, byte_count: int = 0) -> None:
        """Increment line counter and add bytes."""
        self.lines_processed += 1
        self.bytes_processed += byte_count

    def finalize(self) -> None:
        """Show final statistics."""
        if not self.show_progress:
            return

        self.update(force=True)
        if self.coordinator is not None:
            self.coordinator.detach()
            self.coordinator = None
        # Show cursor again and move to new line
        sys.stderr.write(f"{self.SHOW_CURSOR}\n")
        sys.stderr.flush()

    def show_initial(self) -> None:
        """Show initial progress state before any data arrives."""
        if not self.show_progress:
            return

        # Hide cursor
        sys.stderr.write(self.HIDE_CURSOR)
        sys.stderr.flush()

        # Show initial state with zero values
        elapsed = 0.0

        if self.coordinator is not None and self.name:
            # Publish this instance's name width to shm once; cache the shared
            # max for all subsequent update() ticks.
            w = self.coordinator.name_width(len(self.name))
            self._cached_name_width = w
            self._display_name = self.coordinator._pad_name(self.name, w)
        else:
            self._display_name = self.name

        if self.numeric:
            output = self._render_numeric(elapsed)
        elif self.total_lines:
            output = self._render_progress_bar(elapsed)
        else:
            output = self._render_stream_mode(elapsed)

        # Pad output to terminal width
        padded_output = output.ljust(self.width)
        if self.coordinator is not None:
            self.coordinator.render_at(padded_output)
        else:
            sys.stderr.write(f"\r{padded_output}")
            sys.stderr.flush()
        self.last_update = time.time()


IPC_CREAT = 0o1000
IPC_STAT = 2
IPC_RMID = 0
_FTOK_PROJ = ord('p')

# Per-read timeout (seconds) for the \033[6n cursor-position (CPR) query.
# A silent terminal (some multiplexers, dumb/redirected ttys that still report
# isatty) would otherwise block os.read forever; guard each read with this.
_CPR_TIMEOUT = 0.25


def _load_libc():
    """Return a ctypes handle to libc (glibc on Linux, libSystem on macOS)."""
    try:
        import ctypes.util
        name = ctypes.util.find_library('c') or 'libc.so.6'
        return ctypes.CDLL(name, use_errno=True)
    except Exception:
        return None


class _IpcPermLinux(ctypes.Structure):
    _fields_ = [
        ("__key", ctypes.c_int),
        ("uid", ctypes.c_uint),
        ("gid", ctypes.c_uint),
        ("cuid", ctypes.c_uint),
        ("cgid", ctypes.c_uint),
        ("mode", ctypes.c_ushort),
        ("__pad1", ctypes.c_ushort),
        ("__seq", ctypes.c_ushort),
        ("__pad2", ctypes.c_ushort),
        ("__glibc1", ctypes.c_ulong),
        ("__glibc2", ctypes.c_ulong),
    ]


class _ShmidDsLinux(ctypes.Structure):
    # Linux x86_64 glibc struct shmid_ds. shm_nattch is shmatt_t (unsigned long).
    _fields_ = [
        ("shm_perm", _IpcPermLinux),
        ("shm_segsz", ctypes.c_size_t),
        ("shm_atime", ctypes.c_long),
        ("shm_dtime", ctypes.c_long),
        ("shm_ctime", ctypes.c_long),
        ("shm_cpid", ctypes.c_int),
        ("shm_lpid", ctypes.c_int),
        ("shm_nattch", ctypes.c_ulong),
        ("__unused1", ctypes.c_ulong),
        ("__unused2", ctypes.c_ulong),
    ]


class _IpcPermDarwin(ctypes.Structure):
    # macOS <sys/ipc.h> struct ipc_perm (uid_t/gid_t are uint32, mode is mode_t=uint16)
    _fields_ = [
        ("uid", ctypes.c_uint),
        ("gid", ctypes.c_uint),
        ("cuid", ctypes.c_uint),
        ("cgid", ctypes.c_uint),
        ("mode", ctypes.c_ushort),
        ("_seq", ctypes.c_ushort),
        ("_key", ctypes.c_int),
    ]


class _ShmidDsDarwin(ctypes.Structure):
    # macOS <sys/shm.h> struct shmid_ds. shm_nattch is shmatt_t = unsigned short.
    _fields_ = [
        ("shm_perm", _IpcPermDarwin),
        ("shm_segsz", ctypes.c_size_t),
        ("shm_lpid", ctypes.c_int),
        ("shm_cpid", ctypes.c_int),
        ("shm_nattch", ctypes.c_ushort),
        ("shm_atime", ctypes.c_long),
        ("shm_dtime", ctypes.c_long),
        ("shm_ctime", ctypes.c_long),
        ("shm_internal", ctypes.c_void_p),
    ]


def _shmid_ds_type():
    """Return the platform-appropriate struct shmid_ds ctypes type."""
    if sys.platform == 'darwin':
        return _ShmidDsDarwin
    return _ShmidDsLinux


class CursorCoordinator:
    """Coordinates multiple progress viewers on one tty via pv's SysV-IPC
    row-slot protocol. Pure helpers here; syscall wiring in later methods."""

    _CPR_RE = re.compile(rb'\033\[(\d+);\d+R')

    _LPV_REGION = 2048   # offset into segment for lpv's private slot table
    _MAX_SLOTS = 64
    # Shared anchor row stored as a 4-byte little-endian int at a fixed offset
    # clear of the name-slot table (2048..2111). The first attacher (offset 0)
    # writes it under the setup flock; later attachers read it.
    _ANCHOR_OFFSET = _LPV_REGION + 128   # 2176..2179, well within the 4096 seg

    def __init__(self, tty_fd: int):
        self.tty_fd = tty_fd
        self.shmid = None
        self.shm_addr = None
        self.offset = 0
        self.anchor = None
        self.lock_fd = None
        self.lock_path = None
        self.created_lock = False

    @staticmethod
    def _tmpdir() -> str:
        return os.environ.get('TMPDIR') or os.environ.get('TMP') or '/tmp'

    @staticmethod
    def _lockfile_path(tmpdir: str, tty_basename: str, euid: int) -> str:
        safe = tty_basename.replace('/', '_')
        return f"{tmpdir}/pv-{safe}-{euid}.lock"

    @staticmethod
    def _offset_from_nattch(nattch: int) -> int:
        return max(0, nattch - 1)

    @classmethod
    def _parse_cpr(cls, data: bytes) -> Optional[int]:
        m = cls._CPR_RE.search(data)
        return int(m.group(1)) if m else None

    @staticmethod
    def _pad_name(name: str, width: int) -> str:
        return name.rjust(width)

    def name_width(self, local_len: int) -> int:
        if self.shm_addr is None:
            return local_len
        try:
            idx = min(self.offset, self._MAX_SLOTS - 1)
            table = (ctypes.c_ubyte * self._MAX_SLOTS).from_address(
                self.shm_addr + self._LPV_REGION)
            table[idx] = min(local_len, 255)
            return max(local_len, max(table))
        except Exception:
            return local_len

    def _write_shared_anchor(self, row: int) -> None:
        """Store the shared anchor row in shm for later attachers to read."""
        if self.shm_addr is None:
            return
        try:
            cell = ctypes.c_int32.from_address(self.shm_addr + self._ANCHOR_OFFSET)
            cell.value = int(row)
        except Exception:
            pass

    def _read_shared_anchor(self) -> Optional[int]:
        """Read the shared anchor row from shm; None if unset/unavailable."""
        if self.shm_addr is None:
            return None
        try:
            cell = ctypes.c_int32.from_address(self.shm_addr + self._ANCHOR_OFFSET)
            val = int(cell.value)
            return val if val > 0 else None
        except Exception:
            return None

    def establish_anchor(self) -> Optional[int]:
        """Resolve the anchor row, sharing it across instances via shm.

        Offset 0 (first attacher): query the terminal (\\033[6n) and publish
        the result. Offset > 0: read the shared anchor written by the first
        attacher; fall back to its own query only if the shared value is
        missing (e.g. the first instance's query failed).
        """
        if self.offset == 0:
            row = self.resolve_anchor()
            if row is not None:
                self._write_shared_anchor(row)
                self.anchor = row
            return self.anchor
        shared = self._read_shared_anchor()
        if shared is not None:
            self.anchor = shared
            return self.anchor
        # Race/fallback: first instance hasn't published (or its query failed).
        return self.resolve_anchor()

    @staticmethod
    def _set_prototypes(libc):
        """Set complete ctypes prototypes for every libc call we make.

        Called from both attach() and detach() (each reloads libc via
        _load_libc()) so the two paths stay symmetric.
        """
        libc.shmat.restype = ctypes.c_void_p
        libc.shmat.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
        libc.ftok.argtypes = [ctypes.c_char_p, ctypes.c_int]
        libc.ftok.restype = ctypes.c_int
        libc.shmget.argtypes = [ctypes.c_int, ctypes.c_size_t, ctypes.c_int]
        libc.shmget.restype = ctypes.c_int
        libc.shmctl.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
        libc.shmctl.restype = ctypes.c_int
        libc.shmdt.argtypes = [ctypes.c_void_p]
        libc.shmdt.restype = ctypes.c_int

    def attach(self):
        libc = _load_libc()
        if libc is None:
            return None
        try:
            tty_name = os.ttyname(self.tty_fd)
        except OSError:
            return None
        try:
            self._set_prototypes(libc)

            euid = os.geteuid()
            tmpdir = self._tmpdir()
            self.lock_path = self._lockfile_path(
                tmpdir, os.path.basename(tty_name), euid)

            # Lock the tty setup via the shared lockfile (same name pv uses).
            self.lock_fd = open(self.lock_path, 'a+')
            self.created_lock = True
            fcntl.flock(self.lock_fd, fcntl.LOCK_EX)
            try:
                key = libc.ftok(tty_name.encode(), _FTOK_PROJ)
                if key == -1:
                    return None
                # Reserve room for pv's struct AND lpv's own region
                # (name-width slot). 4096 is ample and matches nothing pv
                # relies on beyond the first sizeof(pv struct) bytes.
                self.shmid = libc.shmget(key, 4096, 0o600 | IPC_CREAT)
                if self.shmid == -1:
                    return None
                addr = libc.shmat(self.shmid, None, 0)
                if ctypes.c_long(addr).value == -1:
                    self.shmid = None
                    return None
                self.shm_addr = addr

                buf = _shmid_ds_type()()
                if libc.shmctl(self.shmid, IPC_STAT, ctypes.byref(buf)) != 0:
                    return None
                nattch = self._read_nattch(buf)
                self.offset = self._offset_from_nattch(nattch)
                # Establish the shared anchor while still holding the flock so
                # that a later instance (which can only attach after this lock
                # is released, since attach() is serialized by the same lock)
                # will always observe a populated anchor. Only offset 0 does
                # the \033[6n query + publish here; offset>0 reads afterward.
                if self.offset == 0:
                    row = self.resolve_anchor()
                    if row is not None:
                        self._write_shared_anchor(row)
                        self.anchor = row
                return self.offset
            finally:
                fcntl.flock(self.lock_fd, fcntl.LOCK_UN)
        except Exception:
            return None

    @staticmethod
    def _read_nattch(buf):
        # buf is a _ShmidDsLinux or _ShmidDsDarwin whose shm_nattch field
        # maps the kernel-updated attach count. Typed access = portable.
        try:
            return int(buf.shm_nattch)
        except Exception:
            return 1

    def detach(self):
        # Restore the terminal cursor first, independent of shm cleanup, so
        # that this (atexit-registered, idempotent) path un-hides the cursor
        # on KeyboardInterrupt / normal exit even if shm teardown fails.
        try:
            sys.stderr.write('\033[?25h')
            sys.stderr.flush()
        except Exception:
            pass
        libc = _load_libc()
        if libc is not None:
            self._set_prototypes(libc)
        try:
            if self.shm_addr and libc is not None:
                libc.shmdt(ctypes.c_void_p(self.shm_addr))
                self.shm_addr = None
            if self.shmid is not None and libc is not None:
                buf = _shmid_ds_type()()
                if libc.shmctl(self.shmid, IPC_STAT, ctypes.byref(buf)) == 0:
                    if self._read_nattch(buf) < 1:
                        libc.shmctl(self.shmid, IPC_RMID, None)
                self.shmid = None
        except Exception:
            pass
        finally:
            if self.lock_fd is not None:
                try:
                    self.lock_fd.close()
                except Exception:
                    pass
                self.lock_fd = None
                if self.created_lock and self.lock_path:
                    try:
                        os.remove(self.lock_path)
                    except Exception:
                        pass
                    self.created_lock = False

    def resolve_anchor(self) -> Optional[int]:
        import termios, tty, select
        try:
            old = termios.tcgetattr(self.tty_fd)
        except Exception:
            return None
        try:
            tty.setraw(self.tty_fd)
            os.write(self.tty_fd, b'\033[6n')
            data = b''
            # Total-time bound so repeated partial replies can't loop forever.
            deadline = time.monotonic() + 4 * _CPR_TIMEOUT
            while b'R' not in data and len(data) < 32:
                if time.monotonic() >= deadline:
                    break
                r, _, _ = select.select([self.tty_fd], [], [], _CPR_TIMEOUT)
                if not r:
                    break  # terminal did not reply in time -> give up
                ch = os.read(self.tty_fd, 1)
                if not ch:
                    break
                data += ch
        except Exception:
            data = b''
        finally:
            try:
                termios.tcsetattr(self.tty_fd, termios.TCSANOW, old)
            except Exception:
                pass
        self.anchor = self._parse_cpr(data)
        return self.anchor

    def render_at(self, text: str) -> None:
        if self.anchor is None:
            return
        y = self.anchor + self.offset
        seq = f"\033[s\033[{y};1H{text}\033[u"
        try:
            if self.lock_fd is not None:
                fcntl.flock(self.lock_fd, fcntl.LOCK_EX)
            sys.stderr.write(seq)
            sys.stderr.flush()
        except Exception:
            pass
        finally:
            if self.lock_fd is not None:
                try:
                    fcntl.flock(self.lock_fd, fcntl.LOCK_UN)
                except Exception:
                    pass


def count_lines_in_file(filepath: str) -> Optional[int]:
    """Count total lines in a file efficiently."""
    try:
        with open(filepath, 'rb') as f:
            count = 0
            while True:
                chunk = f.read(1024 * 1024)  # 1MB chunks
                if not chunk:
                    break
                count += chunk.count(b'\n')
            return count
    except (OSError, IOError):
        return None


def process_stream(input_stream: BinaryIO, output_stream: BinaryIO,
                   progress: ProgressDisplay) -> None:
    """Process input stream line by line, updating progress."""
    try:
        buffer = b''
        while True:
            chunk = input_stream.read(4096)
            if not chunk:
                # Handle any remaining data in buffer
                if buffer:
                    output_stream.write(buffer)
                    if b'\n' in buffer or buffer:
                        progress.increment(len(buffer))
                        progress.update()
                break

            buffer += chunk
            lines = buffer.split(b'\n')
            buffer = lines[-1]  # Keep incomplete line in buffer

            for line in lines[:-1]:
                line_with_newline = line + b'\n'
                output_stream.write(line_with_newline)
                output_stream.flush()
                progress.increment(len(line_with_newline))
                progress.update()

    except BrokenPipeError:
        # Downstream closed, exit gracefully
        pass
    except KeyboardInterrupt:
        # Show final stats on Ctrl+C
        progress.finalize()
        sys.exit(130)


def main() -> int:
    """Main entry point."""
    parser = argparse.ArgumentParser(
        prog='lpv',
        description='Line-counting progress viewer - like pv but for lines',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  lpv file.txt              # Show progress for file
  cat file.txt | lpv        # Stream mode (unknown size)
  cat file.txt | lpv -s 1000  # Stream with known size
  lpv -n file.txt           # Numeric output for scripting
        """
    )

    parser.add_argument('files', nargs='*', metavar='FILE',
                        help='Input files (default: stdin)')
    parser.add_argument('-s', '--size', type=int, metavar='SIZE',
                        help='Expected total line count')
    parser.add_argument('-i', '--interval', type=float, default=0.1, metavar='SEC',
                        help='Update interval in seconds (default: 0.1)')
    parser.add_argument('-n', '--numeric', action='store_true',
                        help='Numeric output for scripting')
    parser.add_argument('-N', '--name', type=str, metavar='NAME',
                        help='Prefix output with NAME')
    parser.add_argument('-q', '--quiet', action='store_true',
                        help='No progress display')
    parser.add_argument('-w', '--width', type=int, metavar='WIDTH',
                        help='Terminal width override')
    parser.add_argument('-c', '--cursor', action='store_true',
                        help='Use cursor positioning so multiple viewers '
                             '(incl. pv -c) stack on separate terminal rows')
    parser.add_argument('-V', '--version', action='version',
                        version=f'%(prog)s {__version__}')

    args = parser.parse_args()

    # Determine total line count
    total_lines = args.size
    if not total_lines and args.files:
        # Try to count lines in files
        total_lines = 0
        for filepath in args.files:
            count = count_lines_in_file(filepath)
            if count is None:
                total_lines = None
                break
            total_lines += count

    # Setup progress display
    progress = ProgressDisplay(
        total_lines=total_lines,
        interval=args.interval,
        numeric=args.numeric,
        name=args.name,
        quiet=args.quiet,
        width=args.width
    )

    coordinator = None
    if args.cursor and sys.stderr.isatty() and not args.quiet:
        cand = CursorCoordinator(sys.stderr.fileno())
        # attach() establishes the shared anchor for offset 0 (under the setup
        # flock). For offset>0, read the anchor the first instance published.
        if cand.attach() is not None:
            if cand.anchor is None and cand.offset > 0:
                cand.establish_anchor()
            if cand.anchor is not None:
                coordinator = cand
                progress.coordinator = coordinator
                import atexit
                atexit.register(coordinator.detach)
            else:
                # Could not establish an anchor -> fall back to plain mode.
                cand.detach()

    # Show initial state before data arrives
    progress.show_initial()

    # Handle SIGPIPE gracefully
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)

    # In cursor mode the terminal cursor is hidden; atexit does NOT run on
    # SIG_DFL signal death, so install handlers that restore the cursor and
    # release shm before dying. Only installed when a coordinator is active,
    # so the plain path (including plain SIGPIPE = SIG_DFL) is unchanged.
    if coordinator is not None:
        def _cursor_signal_handler(signum, frame):
            try:
                sys.stderr.write(ProgressDisplay.SHOW_CURSOR)
                sys.stderr.flush()
            except Exception:
                pass
            try:
                coordinator.detach()
            except Exception:
                pass
            # Restore default disposition and re-raise so exit status/behavior
            # matches the signal (does not hang).
            try:
                signal.signal(signum, signal.SIG_DFL)
                os.kill(os.getpid(), signum)
            except Exception:
                os._exit(128 + signum)
        signal.signal(signal.SIGTERM, _cursor_signal_handler)
        signal.signal(signal.SIGPIPE, _cursor_signal_handler)

    try:
        if args.files:
            # Process files
            for filepath in args.files:
                try:
                    with open(filepath, 'rb') as f:
                        process_stream(f, sys.stdout.buffer, progress)
                except (OSError, IOError) as e:
                    sys.stderr.write(f"\nlpv: {filepath}: {e}\n")
                    return 1
        else:
            # Process stdin
            process_stream(sys.stdin.buffer, sys.stdout.buffer, progress)

        progress.finalize()
        return 0

    except KeyboardInterrupt:
        progress.finalize()
        return 130


if __name__ == '__main__':
    sys.exit(main())

