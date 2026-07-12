# lpv Cursor Mode — Multi-Viewer Coordination Design

**Date:** 2026-07-09
**Status:** Approved (design), pending implementation plan

## Problem

Two `lpv` instances in one pipeline collide:

```bash
lpv data.jsonl | jq -c "select(.value <= 1)" | lpv > output.jsonl
```

Both inherit the same stderr (the terminal) and both render with a bare
carriage return (`sys.stderr.write(f"\r{padded_output}")`, `lpv.py:246`). `\r`
returns to column 0 of *the current line*, which both processes believe is
theirs, so they overwrite each other every update interval.

We want the two progress lines displayed **simultaneously, on separate rows**,
and this must also work when one of the viewers is `pv` (GNU pv 1.8.x):

```bash
pv data.jsonl | jq -c "select(.value <= 1)" | lpv > output.jsonl
```

## Goals

1. Add a `-c/--cursor` mode: multiple line-progress viewers stack on their own
   terminal rows instead of overlapping.
2. **True co-registration with `pv -c`**: lpv joins pv's coordination protocol
   so pv and lpv share one row-slot counter and stack on adjacent rows, in any
   interleaving (`pv | … | lpv`, `lpv | … | pv`, etc.).
3. Add pv-style **name-column alignment** (`-N` names padded to a common width
   so stacked bars line up), building on lpv's existing `-N/--name` flag.

## Non-Goals

- Windows / non-POSIX support (pv is POSIX-only; cursor mode is POSIX-only).
- Reading or writing pv's *private* shared-memory struct fields. lpv reads only
  the OS-maintained attach count (`shm_nattch`); it does not depend on pv's C
  struct layout.
- Pixel-perfect name alignment *between lpv and pv* (see Limitations).
- Changing any existing default behavior. Cursor mode is strictly opt-in.

## Background — how `pv -c` coordinates (the protocol we join)

Reverse-engineered from pv 1.8.5 (`src/pv/cursor.c`, GPLv3):

- **Temp dir:** first of `$TMPDIR`, `$TMP`, else `/tmp`.
- **Lockfile:** `"%s/pv-%s-%i.lock"` = `<tmpdir>/pv-<basename(ttyname)>-<euid>.lock`,
  opened `O_RDWR|O_CREAT|O_NOFOLLOW`, mode `0600`, `flock`'d to serialize the
  tty during setup.
- **IPC key:** `key = ftok(ttyfile, 'p')` — per-tty, so other terminals don't
  interfere.
- **Segment:** `shmget(key, sizeof(struct), 0600|IPC_CREAT)`.
- **Instance count / row offset:** read via `shmctl(shmid, IPC_STAT, &buf)` →
  `buf.shm_nattch`. Each instance's `y_offset = nattch - 1` (clamped ≥ 0). First
  attacher = offset 0, next = 1, …
- **Anchor row:** the first attacher (`nattch < 2`) queries the cursor with the
  ECMA-48 CPR request `\033[6n`, reads the `ESC[row;colR` answerback (raw termios,
  byte-by-byte until `R`), and stores it as `y_topmost` in shared memory. Later
  attachers reuse the shared anchor.
- **Render move:** `\033[<y>;1H` where `y = y_topmost + y_offset`, wrapped by
  lock/unlock.
- **Cleanup:** `shmdt`; if last (`nattch < 2`) `shmctl(IPC_RMID)`; remove
  lockfile.

Because lpv uses the **same tmpdir, same lockfile name, same `ftok(ttyfile,'p')`
key**, it attaches the **same segment** pv created (or vice versa), and
`shm_nattch` counts pv and lpv instances together — giving each a distinct row.

## Approach

**Share the counter only.** lpv attaches pv's segment purely to read
`shm_nattch` for its row offset. lpv does **not** parse pv's private struct
fields; it runs its own `\033[6n` anchor query and keeps lpv-specific state
(e.g. name widths) in its own region of the segment. This keeps lpv robust
across pv versions whose struct layout may differ.

**ctypes, not a package.** SysV `ftok/shmget/shmat/shmctl/shmdt` aren't in the
Python stdlib. Call them via `ctypes` against libc so lpv stays a
zero-dependency single file (its core selling point). No new pip dependency; the
`chmod +x lpv.py; cp to /usr/local/bin` install path is preserved.

**Opt-in `-c` with graceful fallback.** Cursor mode activates only with
`-c/--cursor`. If stderr isn't a tty, the platform isn't POSIX, or any
ctypes/shm step fails, lpv silently falls back to today's `\r` single-line
render. Existing invocations are byte-for-byte unchanged.

## Architecture

One new class, `CursorCoordinator`, isolated from `ProgressDisplay`.

### `CursorCoordinator`

- **Responsibility:** own the SysV-IPC row-slot protocol; expose *my row* and a
  guarded render primitive to `ProgressDisplay`.
- **Interface:**
  - `attach() -> int | None` — perform lockfile + ftok + shmget + IPC_STAT,
    compute and return this instance's `y_offset`, resolve the anchor row.
    Returns `None` on any failure (caller falls back to `\r` mode).
  - `render_at(text: str) -> None` — under `flock`: save cursor (`\033[s`), move
    to `\033[<anchor+offset>;1H`, write `text`, restore cursor (`\033[u`), flush.
  - `name_width(local_len: int) -> int` — publish this instance's name length to
    lpv's shared region and return the current max across lpv instances (for
    `-N` alignment).
  - `detach() -> None` — `shmdt`; if last out, `shmctl(IPC_RMID)`; release and
    `remove()` the lockfile if we created it; restore cursor.
- **Depends on:** `ctypes` (libc), the stderr tty fd, `fcntl.flock`, `termios`
  for the raw-mode `\033[6n` query.

### `ProgressDisplay` changes

- Accept an optional `coordinator`. When present and `attach()` succeeded, route
  the rendered line through `coordinator.render_at(...)` instead of
  `\r`-writing; use `name_width(...)` to right-pad the `-N` name.
- When absent/failed, behavior is exactly as today.

### Data flow

```
main() parses -c
  └─ if -c: coordinator = CursorCoordinator(stderr_fd)
       offset = coordinator.attach()      # None -> plain mode
  └─ ProgressDisplay(..., coordinator=coordinator if offset is not None else None)
       every update():
         text = render(...)               # existing render code, name-padded
         coordinator.render_at(text)       # or \r fallback
  └─ finalize()/signal/atexit -> coordinator.detach()
```

## `-N` name alignment

- lpv instances share their name byte-length via lpv's own region of the shared
  segment; each render right-pads its name to the current max so colons align:

  ```
   input: 45.2MiB [12MiB/s] [==> ] 40%
  output: 1.2M lines  30k/s [===>] 55%
  ```

- Alignment is exact **among lpv instances**. See Limitations for lpv↔pv.

## Error handling & cleanup

- `attach()` wraps every syscall; on `OSError`/ctypes failure returns `None` and
  lpv uses `\r` mode. No traceback reaches the user.
- `detach()` is invoked from: normal `finalize()`, the existing `KeyboardInterrupt`
  path, a `BrokenPipeError`/`SIGPIPE` handler, and an `atexit` guard, so the
  segment is detached and the lockfile removed even on abrupt exit.
- Last-instance removes the segment (`IPC_RMID`); a leaked segment (crash) is
  harmless and reclaimed when the last attacher detaches.
- Cursor is always restored (`\033[?25h`) and moved below the reserved rows on
  exit, matching pv's `pv_crs_fini` behavior.

## Limitations

- **lpv↔pv name alignment is not pixel-perfect.** lpv can't read pv's name
  widths without depending on pv's private struct (a non-goal). Row *stacking*
  with pv is exact; name-column *alignment* is exact only among lpv instances.
- **Scroll re-sync is best-effort.** Initial version anchors at the bottom of
  the screen and re-reads the shared anchor each render (as pv does). Full
  terminal-resize/scroll robustness matching every pv edge case is out of scope
  for v1; the fallback is a cosmetic misplacement, not corruption.
- POSIX only.

## Testing

- **Unit:** slot math (`y_offset = nattch-1`), lockfile name format, tmpdir
  resolution, `\033[6n` answerback parsing (`ESC[12;1R` → 12), name-width
  padding — with libc/termios mocked and a fake tty fd.
- **Integration:** spawn two `lpv -c` (and one `pv -c` when the `pv` binary is
  present) against a pseudo-terminal (`pty`); assert each writes a distinct
  `\033[<row>;1H` and that rows are adjacent and non-overlapping. Skipped
  gracefully where `pv` is absent.
- **Regression:** existing tests must pass unchanged; `lpv` without `-c` emits
  identical bytes to before.

## Rollout

Single-file change to `lpv.py` plus tests and README docs for `-c/--cursor`
(including the interop example with `pv`). No packaging/dependency changes.
