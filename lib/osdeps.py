"""The few things that genuinely differ between operating systems, in one place.

Everything else in the app is one code path on every OS, which is what lets the macOS test
suite vouch for it daily. What can't be — how Windows treats a file another process has
open, how to tell whether a process is still running, how to stop one — lives here, behind
small functions with a POSIX branch and a Windows branch, so the platform-specific surface is
this file rather than a scatter of `if os.name == "nt"` across the app.

Nobody working on this has a Windows machine: the Windows branches are exercised by the
Windows job in `.github/workflows/tests.yml`.
"""
import os
import shutil
import signal
import sys
import time

import psutil

WINDOWS = os.name == "nt"

# Windows refuses to rename over, or move, a file another process has open — the app reading
# the config it is about to reload, an antivirus scanner, Dropbox syncing it — and reports it
# as PermissionError. It clears in milliseconds, so a short retry turns a spurious failure
# into a slightly slower success. On POSIX the same error is a REAL permission problem and
# retrying would only delay saying so, hence the flag (a test sets it to exercise the loop).
_RETRY_SHARING_VIOLATIONS = WINDOWS
_RETRY_DELAYS = (0.05, 0.1, 0.2, 0.4, 0.8)        # ~1.5s in all, then give up and raise


def _retrying(fn, *args):
    for delay in (*_RETRY_DELAYS, None):
        try:
            return fn(*args)
        except PermissionError:
            if not _RETRY_SHARING_VIOLATIONS or delay is None:
                raise
            time.sleep(delay)


def replace(src, dst) -> None:
    """`os.replace`, surviving a momentary Windows sharing violation. Atomic, as before."""
    _retrying(os.replace, src, dst)


def move(src, dst) -> None:
    """`shutil.move`, with the same tolerance — for relocating the database and attachments,
    which the web app's own polling requests may be holding open at that moment."""
    _retrying(shutil.move, src, dst)


def batch_stdio() -> None:
    """Make a batch script's output stream to its log, line by line, in UTF-8.

    Line-buffered: redirected to a file (cron's `>> ingest.log`, or the app's scheduler),
    Python block-buffers stdout, which hides progress from a `tail -f` and from the Runs page's
    live log until the buffer fills or the run ends.

    UTF-8: on Windows, output to a file is encoded in the console code page (cp1252), where
    the first job title with an emoji, or in Greek, raises UnicodeEncodeError and kills the
    run part-way. The app's scheduler already runs children in UTF-8 mode; this covers a run
    started by hand or from Task Scheduler. It's a no-op where stdout is already UTF-8.

    Fail-soft: a stream that can't be reconfigured (pytest's capture, say) is left alone.
    """
    try:
        sys.stdout.reconfigure(line_buffering=True, encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass


# ── locks ─────────────────────────────────────────────────────────────────────────────────
# Windows locks are MANDATORY byte-range locks: a locked byte can't be read or written by
# anyone else. The scheduler's leader file holds the leader's pid in its first bytes, so
# locking byte 0 would hide it. Lock one byte far past anything ever written instead —
# Windows allows locking beyond the end of a file, and the file never grows to meet it.
_LOCK_OFFSET = 1 << 30


def try_lock(fh) -> bool:
    """Take an exclusive lock on open file `fh` without waiting; False if another process has
    it. Released when `fh` is closed or the process ends — on both OSes, which is the property
    the run lock and the scheduler's leadership are built on."""
    if WINDOWS:
        import msvcrt
        fd = fh.fileno()
        where = os.lseek(fd, 0, os.SEEK_CUR)
        os.lseek(fd, _LOCK_OFFSET, os.SEEK_SET)        # msvcrt locks from the current position
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        finally:
            # Back where we were: a later write must not land a gigabyte into the file.
            os.lseek(fd, where, os.SEEK_SET)
        return True
    import fcntl
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


# ── processes ─────────────────────────────────────────────────────────────────────────────
def process_created(pid: int) -> "float | None":
    """When process `pid` started (seconds since the epoch), or None if there is no such
    process. Stored beside a pid so that a LATER process given the same pid — Windows reuses
    them readily — is never mistaken for the run we launched."""
    try:
        return psutil.Process(pid).create_time()
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return None


def pid_alive(pid: "int | None", created: "float | None" = None) -> bool:
    """Is `pid` a running process — and, given `created`, the same one that started then?

    Never `os.kill(pid, 0)`: that's the POSIX idiom, and on Windows any signal but the two
    console ones is TerminateProcess, so asking whether a fetch was alive would kill it.
    A zombie (exited, not yet reaped) counts as dead: it will never write anything again.
    """
    if not pid:
        return False
    try:
        p = psutil.Process(pid)
        if p.status() == psutil.STATUS_ZOMBIE:
            return False
        if created is not None and abs(p.create_time() - created) > 1.0:
            return False                                # a different process, same number
        return True
    except psutil.NoSuchProcess:
        return False
    except psutil.AccessDenied:
        return True                                     # exists; just not ours to inspect


def stop_tree(pid: int) -> None:
    """Stop the run whose wrapper is `pid`, and everything it started. ProcessLookupError if
    it has already gone.

    POSIX: SIGTERM to its process group (it leads one: see `detached_spawn_kwargs`). Windows
    has no signals or groups in that sense, so terminate each descendant, then the wrapper.
    Neither script handles SIGTERM, so on POSIX this was always an immediate death that SQLite
    rolls back cleanly — exactly what Windows' TerminateProcess does. Nothing about what Stop
    promises changes.
    """
    if not WINDOWS:
        os.killpg(pid, signal.SIGTERM)
        return
    _terminate_tree(pid)


def _terminate_tree(pid: int) -> None:
    """The Windows half, kept separate so the macOS suite can exercise it too (psutil does the
    same thing on every OS)."""
    try:
        root = psutil.Process(pid)
        family = root.children(recursive=True) + [root]
    except psutil.NoSuchProcess:
        raise ProcessLookupError(pid) from None
    for p in family:
        try:
            p.terminate()
        except psutil.NoSuchProcess:
            pass


def detached_spawn_kwargs() -> dict:
    """`subprocess.Popen` arguments that let a run outlive the app that started it — the debug
    reloader restarts the app on every save, and a fetch must not die mid-transaction.

    POSIX: a new session, so it leads its own process group (which Stop then signals) and
    isn't hung up with the terminal. Windows: a new process group, no console — otherwise
    closing the window `run_app.cmd` runs in would take the fetch down with it.
    """
    if WINDOWS:
        return {"creationflags": subprocess_flags("CREATE_NEW_PROCESS_GROUP",
                                                  "DETACHED_PROCESS")}
    return {"start_new_session": True}


def subprocess_flags(*names: str) -> int:
    import subprocess
    flags = 0
    for n in names:
        flags |= getattr(subprocess, n)
    return flags
