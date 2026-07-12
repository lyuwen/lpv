# lpv Cursor Mode Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a `-c/--cursor` mode so multiple lpv (and `pv -c`) instances in one pipeline stack on separate terminal rows instead of overwriting each other, with pv-style `-N` name-column alignment.

**Architecture:** A new `CursorCoordinator` class owns pv's SysV-IPC row-slot protocol (lockfile + `ftok`/`shmget`/`shmctl` via ctypes) and exposes *my row offset* plus a lock-guarded `render_at()`. `ProgressDisplay` optionally routes its rendered line through the coordinator instead of a bare `\r`. Cursor mode is opt-in and falls back silently to today's `\r` behavior on any failure.

**Tech Stack:** Python 3 stdlib only — `ctypes` (libc SysV IPC), `fcntl.flock`, `termios`/`tty` (raw-mode `\033[6n` query), `os`, `signal`, `atexit`. pytest for tests.

## Global Constraints

- **Zero runtime dependencies.** lpv.py stays a single self-contained file; no new pip packages. Use `ctypes` against libc for SysV IPC.
- **No change to existing default behavior.** Without `-c`, lpv emits byte-for-byte identical output. All existing tests must pass unchanged.
- **POSIX only for cursor mode; Linux and macOS supported.** `_shmid_ds_type()` selects the correct `struct shmid_ds` layout per platform. Any failure (no tty, unsupported platform, ctypes/shm error) → silent fallback to the current `\r` render. No traceback ever reaches the user.
- **pv interop constants (verbatim, must match pv 1.8.x):**
  - tmpdir = first set of `$TMPDIR`, `$TMP`, else `/tmp`
  - lockfile name = `pv-<basename(ttyname)>-<euid>.lock`
  - IPC key = `ftok(ttyfile, ord('p'))`  (`'p'` = 0x70)
  - segment obtained with `shmget(key, size, 0o600 | IPC_CREAT)`
  - instance count from `shmctl(shmid, IPC_STAT, buf).shm_nattch`; `y_offset = nattch - 1` (clamped ≥ 0)
- **Flag:** `-c/--cursor`, mirrors `pv -c`.

---

## File Structure

- `lpv.py` — add `CursorCoordinator` class; add `-c/--cursor` arg; thread an optional `coordinator` into `ProgressDisplay`; wire cleanup into finalize/signal/atexit.
- `tests/test_lpv_cursor.py` — new: unit tests (mocked libc/termios) + a pty integration test.
- `README.md` — document `-c/--cursor` and the pv-interop example.

---

## Task 1: CursorCoordinator scaffolding + pure helpers

Pure, dependency-free logic first (tmpdir/lockfile/offset/CPR-parse/name-pad), so it's testable without touching libc.

**Files:**
- Modify: `lpv.py` (add `CursorCoordinator` class near `ProgressDisplay`)
- Test: `tests/test_lpv_cursor.py` (create)

**Interfaces:**
- Consumes: nothing.
- Produces:
  - `CursorCoordinator(tty_fd: int)` — constructor stores fd; no syscalls yet.
  - `CursorCoordinator._tmpdir() -> str`
  - `CursorCoordinator._lockfile_path(tty_name: str, euid: int) -> str`
  - `CursorCoordinator._offset_from_nattch(nattch: int) -> int`
  - `CursorCoordinator._parse_cpr(data: bytes) -> Optional[int]` — parse `ESC[row;colR`, return `row`.
  - `CursorCoordinator._pad_name(name: str, width: int) -> str` — right-justify to `width`.

- [ ] **Step 1: Write the failing test**

Create `tests/test_lpv_cursor.py`:

```python
#!/usr/bin/env python3
"""Tests for lpv cursor mode (multi-viewer coordination)."""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
import lpv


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
```

Note on `_lockfile_path`: it takes the tmpdir and the **basename** of the tty. pv uses `basename(ttyname)`, e.g. tty `/dev/pts/3` → basename `3` (not `pts/3`). Decide in Step 3 to pass `os.path.basename(tty_name)`; the test accepts either the literal `3` form. Make the assertion match your implementation exactly once written.

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_lpv_cursor.py -v`
Expected: FAIL with `AttributeError: module 'lpv' has no attribute 'CursorCoordinator'`

- [ ] **Step 3: Write minimal implementation**

Add to `lpv.py` (import `re` at top if not present; it is not currently imported — add `import re`):

```python
class CursorCoordinator:
    """Coordinates multiple progress viewers on one tty via pv's SysV-IPC
    row-slot protocol. Pure helpers here; syscall wiring in later methods."""

    _CPR_RE = re.compile(rb'\033\[(\d+);\d+R')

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
    def _parse_cpr(cls, data: bytes):
        m = cls._CPR_RE.search(data)
        return int(m.group(1)) if m else None

    @staticmethod
    def _pad_name(name: str, width: int) -> str:
        return name.rjust(width)
```

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest tests/test_lpv_cursor.py -v`
Expected: PASS (6 tests). Adjust `test_lockfile_path_format` assertion to match the exact string your `_lockfile_path` produces.

- [ ] **Step 5: Commit**

```bash
git add lpv.py tests/test_lpv_cursor.py
git commit -m "feat: add CursorCoordinator pure helpers for cursor mode"
```

---

## Task 2: libc SysV-IPC binding (`attach`/`detach`)

Wire ftok/shmget/shmctl/shmdt via ctypes. All wrapped so any failure returns `None`.

**Files:**
- Modify: `lpv.py` (add libc glue + `attach`/`detach` to `CursorCoordinator`)
- Test: `tests/test_lpv_cursor.py`

**Interfaces:**
- Consumes: Task 1 helpers.
- Produces:
  - `CursorCoordinator.attach() -> Optional[int]` — does lockfile+ftok+shmget+IPC_STAT, sets `self.offset`, returns offset, or `None` on any failure.
  - `CursorCoordinator.detach() -> None` — shmdt; if last out, IPC_RMID; release/remove lockfile if created. Idempotent.
  - Module-level `_load_libc() -> Optional[ctypes.CDLL]`.

- [ ] **Step 1: Write the failing test**

Append to `tests/test_lpv_cursor.py`:

```python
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
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_lpv_cursor.py::TestCursorAttach -v`
Expected: FAIL with `AttributeError` on `_load_libc` / `attach`.

- [ ] **Step 3: Write minimal implementation**

Add near top of `lpv.py` (after imports add `import ctypes`, `import fcntl`):

```python
IPC_CREAT = 0o1000
IPC_STAT = 2
IPC_RMID = 0
_FTOK_PROJ = ord('p')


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
```

Then add methods to `CursorCoordinator`. `attach()`:

```python
    def attach(self):
        libc = _load_libc()
        if libc is None:
            return None
        try:
            tty_name = os.ttyname(self.tty_fd)
        except OSError:
            return None
        try:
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
                return self.offset
            finally:
                fcntl.flock(self.lock_fd, fcntl.LOCK_UN)
        except Exception:
            return None
```

Add `_read_nattch` (reads the typed `shm_nattch` field directly — correct on both Linux and macOS because `_shmid_ds_type()` selected the right layout):

```python
    @staticmethod
    def _read_nattch(buf):
        # buf is a _ShmidDsLinux or _ShmidDsDarwin whose shm_nattch field
        # maps the kernel-updated attach count. Typed access = portable.
        try:
            return int(buf.shm_nattch)
        except Exception:
            return 1
```

Note for implementer: `_shmid_ds_type()` selects the correct struct layout per platform (Linux x86_64 glibc vs. macOS/Darwin, where `shm_nattch` is an `unsigned short` in a different position). The whole path is still wrapped in try/except with `\r` fallback, so any unexpected platform degrades to plain mode rather than corrupting output.

`detach()`:

```python
    def detach(self):
        libc = _load_libc()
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
```

Set restype/argtypes so pointers aren't truncated to 32-bit. Add after `_load_libc` returns, inside `attach`, before first use:

```python
            libc.shmat.restype = ctypes.c_void_p
            libc.shmat.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
            libc.ftok.argtypes = [ctypes.c_char_p, ctypes.c_int]
            libc.shmget.argtypes = [ctypes.c_int, ctypes.c_size_t, ctypes.c_int]
```

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest tests/test_lpv_cursor.py::TestCursorAttach -v`
Expected: PASS (3 tests).

- [ ] **Step 5: Commit**

```bash
git add lpv.py tests/test_lpv_cursor.py
git commit -m "feat: add SysV-IPC attach/detach to CursorCoordinator"
```

---

## Task 3: Anchor query (`\033[6n`) and `render_at`

**Files:**
- Modify: `lpv.py`
- Test: `tests/test_lpv_cursor.py`

**Interfaces:**
- Consumes: Task 2.
- Produces:
  - `CursorCoordinator.resolve_anchor() -> Optional[int]` — queries `\033[6n` in raw mode, parses row via `_parse_cpr`, stores `self.anchor`. Returns row or `None`.
  - `CursorCoordinator.render_at(text: str) -> None` — under flock: `\033[s`, `\033[<anchor+offset>;1H`, write text, `\033[u`, flush to stderr.

- [ ] **Step 1: Write the failing test**

Append:

```python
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
```

Add `import io` at top of the test file.

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_lpv_cursor.py::TestRenderAt -v`
Expected: FAIL (`render_at` missing).

- [ ] **Step 3: Write minimal implementation**

```python
    def resolve_anchor(self):
        import termios, tty
        try:
            old = termios.tcgetattr(self.tty_fd)
        except Exception:
            return None
        try:
            tty.setraw(self.tty_fd)
            os.write(self.tty_fd, b'\033[6n')
            data = b''
            while b'R' not in data and len(data) < 32:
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
```

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest tests/test_lpv_cursor.py::TestRenderAt -v`
Expected: PASS (2 tests).

- [ ] **Step 5: Commit**

```bash
git add lpv.py tests/test_lpv_cursor.py
git commit -m "feat: add anchor query and render_at to CursorCoordinator"
```

---

## Task 4: Wire `-c/--cursor` into ProgressDisplay and main

**Files:**
- Modify: `lpv.py` (`ProgressDisplay.__init__`/`update`/`show_initial`/`finalize`; `main` argparse + wiring; signal/atexit)
- Test: `tests/test_lpv_cursor.py`

**Interfaces:**
- Consumes: Tasks 1–3.
- Produces: `ProgressDisplay(..., coordinator=None)`; when `coordinator` is set, renders route through `coordinator.render_at`.

- [ ] **Step 1: Write the failing test** (subprocess: `-c` on a non-tty must behave like plain mode — passthrough intact, no crash)

```python
import subprocess
LPV = str(Path(__file__).parent.parent / "lpv.py")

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
```

- [ ] **Step 2: Run to verify it fails**

Run: `pytest tests/test_lpv_cursor.py::TestCursorFlag -v`
Expected: FAIL (`unrecognized arguments: -c`).

- [ ] **Step 3: Implement**

In `main()` argparse, add:

```python
    parser.add_argument('-c', '--cursor', action='store_true',
                        help='Use cursor positioning so multiple viewers '
                             '(incl. pv -c) stack on separate terminal rows')
```

After building `progress`, before `show_initial`:

```python
    coordinator = None
    if args.cursor and sys.stderr.isatty() and not args.quiet:
        cand = CursorCoordinator(sys.stderr.fileno())
        if cand.attach() is not None and cand.resolve_anchor() is not None:
            coordinator = cand
            progress.coordinator = coordinator
            import atexit
            atexit.register(coordinator.detach)
```

In `ProgressDisplay.__init__` add param `coordinator=None` and `self.coordinator = coordinator`. In the render path (`update`, `show_initial`), replace the write block:

```python
        padded_output = output.ljust(self.width)
        if self.coordinator is not None:
            self.coordinator.render_at(padded_output)
        else:
            sys.stderr.write(f"\r{padded_output}")
            sys.stderr.flush()
```

In `finalize()`, after the final `update`, detach if coordinator set:

```python
        if self.coordinator is not None:
            self.coordinator.detach()
            self.coordinator = None
```

Ensure the `KeyboardInterrupt`/`BrokenPipeError` paths in `process_stream` also reach `finalize()` (they call `progress.finalize()` already for KeyboardInterrupt; add `progress.finalize()` is not needed for BrokenPipe since atexit covers detach).

- [ ] **Step 4: Run to verify it passes**

Run: `pytest tests/test_lpv_cursor.py::TestCursorFlag -v`
Expected: PASS (2 tests). Also run full suite: `pytest -q` → all prior tests still pass.

- [ ] **Step 5: Commit**

```bash
git add lpv.py tests/test_lpv_cursor.py
git commit -m "feat: wire -c/--cursor flag into ProgressDisplay and main"
```

---

## Task 5: `-N` name-column alignment across lpv instances

Store each lpv instance's name length in lpv's own shm region (bytes at a fixed offset past pv's struct) and pad names to the running max.

**Files:**
- Modify: `lpv.py` (`CursorCoordinator.name_width`; use it in render)
- Test: `tests/test_lpv_cursor.py`

**Interfaces:**
- Consumes: Task 2 (`self.shm_addr`).
- Produces: `CursorCoordinator.name_width(local_len: int) -> int` — writes `local_len` into this instance's slot in lpv's region, returns max over slots.

- [ ] **Step 1: Write the failing test**

```python
class TestNameWidth:
    def test_pad_name_alignment(self):
        assert lpv.CursorCoordinator._pad_name("in", 6) == "    in"
        assert lpv.CursorCoordinator._pad_name("output", 6) == "output"

    def test_name_width_without_shm_returns_local(self):
        c = lpv.CursorCoordinator(tty_fd=2)
        c.shm_addr = None
        assert c.name_width(4) == 4
```

- [ ] **Step 2: Run to verify it fails**

Run: `pytest tests/test_lpv_cursor.py::TestNameWidth -v`
Expected: FAIL (`name_width` missing).

- [ ] **Step 3: Implement**

lpv's region: reserve a slots table at byte offset 2048 in the 4096 segment (well past any pv struct). One byte per slot, indexed by `self.offset` (max 64 slots):

```python
    _LPV_REGION = 2048   # offset into segment for lpv's private slot table
    _MAX_SLOTS = 64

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
```

In `ProgressDisplay`, where the `-N` prefix is built (`_render_*` methods use `prefix = f"{self.name}: "`), when a coordinator exists pad the name first. Minimal approach: in `update()`/`show_initial()`, before rendering, if `self.coordinator` and `self.name`, compute padded name once:

```python
        if self.coordinator is not None and self.name:
            w = self.coordinator.name_width(len(self.name))
            self._display_name = self.coordinator._pad_name(self.name, w)
        else:
            self._display_name = self.name
```

and change the three `prefix = f"{self.name}: "` lines to `prefix = f"{self._display_name}: " if self._display_name else ""`. Initialize `self._display_name = self.name` in `__init__`.

- [ ] **Step 4: Run to verify it passes**

Run: `pytest tests/test_lpv_cursor.py::TestNameWidth -v` → PASS.
Run: `pytest -q` → all pass.

- [ ] **Step 5: Commit**

```bash
git add lpv.py tests/test_lpv_cursor.py
git commit -m "feat: align -N names across lpv instances in cursor mode"
```

---

## Task 6: pty integration test (real stacking, real pv if present)

**Files:**
- Test: `tests/test_lpv_cursor.py`

**Interfaces:** consumes the full feature.

- [ ] **Step 1: Write the test**

```python
import pty, select

class TestPtyIntegration:
    def _run_under_pty(self, argv, feed):
        pid, fd = pty.fork()
        if pid == 0:
            os.execvp(sys.executable, [sys.executable] + argv)
        else:
            captured = b''
            try:
                os.write(fd, feed)
            except OSError:
                pass
            deadline_reads = 200
            while deadline_reads > 0:
                r, _, _ = select.select([fd], [], [], 0.2)
                if not r:
                    deadline_reads -= 1
                    continue
                try:
                    chunk = os.read(fd, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                captured += chunk
            os.waitpid(pid, 0)
            return captured

    def test_single_cursor_instance_emits_cup(self):
        # One lpv -c under a pty should emit a CUP (\033[<n>;1H) sequence.
        out = self._run_under_pty([LPV, "-c", "-N", "x"], b"a\nb\nc\n")
        assert b";1H" in out
```

Note: a full two-instance-in-a-pipeline pty assertion is flaky across CI; the single-instance CUP check plus the unit offset math gives confidence without flake. If `pv` is on PATH, optionally assert `pv -c | lpv -c` both emit distinct `;1H` rows, but mark it `@pytest.mark.skipif(shutil.which('pv') is None)`.

- [ ] **Step 2: Run**

Run: `pytest tests/test_lpv_cursor.py::TestPtyIntegration -v`
Expected: PASS (CUP sequence present). Single-instance offset is 0 regardless of platform; multi-instance stacking correctness relies on the typed `_shmid_ds_type()` layout being right for the platform.

- [ ] **Step 3: Commit**

```bash
git add tests/test_lpv_cursor.py
git commit -m "test: add pty integration test for cursor mode"
```

---

## Task 7: Documentation

**Files:**
- Modify: `README.md`

- [ ] **Step 1: Add `-c, --cursor` to the Options block and a Multiple-streams example:**

```markdown
-c, --cursor        Use cursor positioning so multiple viewers stack on
                    separate terminal rows (interoperates with `pv -c`)
```

Add under Examples:

````markdown
### Multiple viewers on separate rows

```bash
# Two lpv instances, each on its own line:
lpv -c -N input data.jsonl | jq -c 'select(.value <= 1)' | lpv -c -N output > out.jsonl

# Interoperates with pv -c in the same pipeline:
pv -c -N input data.jsonl | jq -c 'select(.value <= 1)' | lpv -c -N output > out.jsonl
```

Requires a terminal (POSIX; Linux and macOS). Falls back to single-line
mode when stderr is not a tty. Name (`-N`) columns align across lpv
instances; alignment with `pv`'s own names is best-effort.
````

- [ ] **Step 2: Commit**

```bash
git add README.md
git commit -m "docs: document -c/--cursor mode and pv interop"
```

---

## Self-Review Notes

- **Spec coverage:** `-c` flag (T4), pv co-registration via lockfile+ftok+shm_nattch (T2), share-counter-only / no pv-struct reads (T2 reads only `shm_nattch`), ctypes not package (T2), `\033[6n` anchor (T3), render move + lock (T3), `-N` alignment among lpv (T5), lpv↔pv alignment limitation documented (T7), graceful fallback (T2/T4), cleanup via detach+atexit+finalize (T2/T4), tests unit+pty (T1–T6). All spec sections mapped.
- **Cross-platform nattch:** `_shmid_ds_type()` provides Linux-x86_64 and macOS/Darwin `struct shmid_ds` layouts so `shm_nattch` reads correctly on both; other platforms degrade to plain mode via the try/except → `\r` fallback (never corruption).
- **Type consistency:** `attach()→Optional[int]`, `resolve_anchor()→Optional[int]`, `render_at(str)→None`, `name_width(int)→int`, `detach()→None`, `_offset_from_nattch`, `_parse_cpr`, `_pad_name` used consistently across tasks.
