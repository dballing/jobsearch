"""Run one command and record its exit code in a file — the scheduler's run wrapper.

    python lib/runwrap.py <command…>          (the code goes to $JOBSEARCH_EXIT_FILE)

Why it exists: the scheduler starts each fetch and scoring run detached, so that a restart of
the app (the debug reloader restarts it on every save) doesn't kill a run mid-transaction. The
cost is that whichever process sees a run END is usually not the one that started it, and
only a parent can `wait()` for an exit code. So the run writes its own code to a file anyone
can read (`scheduler.read_exit`) — without it, every run that straddled a restart was recorded
"unknown" and reported as a failure.

It used to be four words of `/bin/sh`. It's Python so that it is ONE code path on every OS —
Windows has no `sh` — and so that the macOS test suite, which is where this gets exercised
daily, exercises exactly what Windows will run.

Deliberately tiny and dependency-free: it imports nothing of the app's, so it can't fail for
any reason the run itself wouldn't.
"""
import os
import subprocess
import sys


def write_exit(path: str, code: int) -> None:
    """Write `code` to `path` so a reader never sees a half-written file: write beside it, then
    rename over it (atomic on every OS this runs on)."""
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(str(code))
    os.replace(tmp, path)


def main(argv: "list[str]") -> int:
    if not argv:
        print("runwrap: no command given", file=sys.stderr)
        return 2
    # Same stdout/stderr as us (the run's log), same environment, same working directory.
    # On Windows we were started DETACHED (no console), and a console program started from a
    # process without one gets a brand-new visible console window — a black box flashing up
    # on every scheduled fetch. CREATE_NO_WINDOW stops that; its output still goes to the log.
    kw = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    code = subprocess.call(argv, **kw)
    path = os.environ.get("JOBSEARCH_EXIT_FILE")
    if path:
        try:
            write_exit(path, code)
        except OSError as e:
            # The run itself finished; failing to RECORD it must not turn into a failed run.
            # The scheduler then reports "unknown", which is the honest answer.
            print(f"runwrap: couldn't record exit code {code} in {path}: {e}", file=sys.stderr)
    # A negative code means the command died by a signal (POSIX). Exit with a positive status,
    # as a shell would (128 + signal), since a process can't exit with a negative one.
    return code if code >= 0 else 128 - code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
