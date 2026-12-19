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
import sys
import time

# Windows refuses to rename over, or move, a file another process has open — the app reading
# the config it is about to reload, an antivirus scanner, Dropbox syncing it — and reports it
# as PermissionError. It clears in milliseconds, so a short retry turns a spurious failure
# into a slightly slower success. On POSIX the same error is a REAL permission problem and
# retrying would only delay saying so, hence the flag (a test sets it to exercise the loop).
_RETRY_SHARING_VIOLATIONS = os.name == "nt"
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
