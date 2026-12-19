#!/usr/bin/env python3
# requires Python 3.11+
"""Single-writer advisory lock shared by the DB-writing cron jobs (ingest, rescore).

Why this exists: the writers must not collide. ingest commits per item (releasing
SQLite's write lock between rows, so the web UI isn't starved during the per-job AI
reformat calls), which means the SQLite lock alone no longer serializes a whole run
against a concurrent writer — this process-level lock is the *only* thing that does.
Two overlapping ingests would both take the "new job" branch for the same posting and
race to INSERT it, one crashing on the jobs.job_id UNIQUE constraint; two overlapping
rescores would burn duplicate Anthropic tokens re-scoring the same needs_rescored
jobs. WAL keeps the web UI's *reads* unaffected either way.

We serialize them with a non-blocking fcntl.flock on one lock file keyed to the
database file. The lock is advisory and process-scoped: it releases automatically
when the holding process exits (or its fd closes), so a crashed run can't wedge the
lock. macOS ships fcntl.flock but NOT the `flock(1)` shell tool, so doing this in
Python keeps the cron lines portable.

Both halves of the lock's identity — the directory AND the filename — have to be
environment-independent, or two runs of the same code mutually fail to see each
other. See lock_path_for; this has now gone wrong once per half.

Usage — keep the returned handle alive for the whole process:

    from runlock import acquire_run_lock
    _lock = acquire_run_lock(db_path, label="ingest")   # exits(0) if another run holds it
"""

import hashlib
import os
import sys

import osdeps


# Deliberately a fixed, user-scoped path rather than the system temp dir. This used to
# be tempfile.gettempdir(), and on macOS that answer DEPENDS ON THE ENVIRONMENT: a login
# shell has TMPDIR set to a per-user /var/folders/…/T sandbox, while cron runs with TMPDIR
# unset and falls back to /tmp. So a manual ./ingest.sh and the 1am cron ingest computed
# the same *filename* (same DB, same hash) in two DIFFERENT directories, took two
# different locks, and ran concurrently — observed live: a hand-started catch-up ingest
# and the hourly cron ingest writing the same jobs.db at the same time, which is precisely
# the collision this module exists to prevent. Not XDG_CACHE_HOME either: reading another
# environment variable would reintroduce exactly this failure. HOME is the one thing both
# contexts agree on (cron sets it from the passwd entry, and expanduser falls back to that
# entry if it is somehow unset), so it is the anchor.
#
# A function, not a module constant, so it is resolved per call: binding it at import
# would be an invisible second way for two processes to disagree, and it keeps the tests
# able to point HOME at a tmpdir and exercise the real expanduser path.
def lock_dir() -> str:
    """The directory holding every jobsearch lock file. Fixed; does not read TMPDIR."""
    return os.path.join(os.path.expanduser("~"), ".cache", "jobsearch")


def lock_path_for(db_path: str) -> str:
    """The lock file that guards writes to ``db_path``. Pure — creates nothing.

    Keyed on the *canonical* (symlink-resolved) path so two spellings of the same
    physical DB share one lock, while genuinely different DB files get their own.
    This uses os.path.realpath, NOT abspath: this repo is reachable both directly and
    via a ~/src symlink into the Dropbox folder, and abspath does not resolve symlinks
    — so a run launched via the symlink and one via the real path would compute
    DIFFERENT keys, take DIFFERENT locks, and fail to serialize (the exact race that
    produced a jobs.job_id UNIQUE-constraint crash mid-ingest). realpath collapses both
    to the same key. Hashed to keep the filename short and free of path separators;
    lives in lock_dir() (deliberately NOT next to the DB, which sits in a Dropbox-synced
    folder we don't want a churning lock file syncing around).

    `normcase` after `realpath` for the same failure on Windows, where paths are
    case-insensitive: `C:\\Users\\…` and `c:\\users\\…` name one file but would hash to two
    keys and never contend. On macOS and Linux `normcase` is the identity, so existing lock
    files keep their names — an upgrade can't split a running cron from the app."""
    key = hashlib.sha256(
        os.path.normcase(os.path.realpath(db_path)).encode()).hexdigest()[:16]
    return os.path.join(lock_dir(), f"jobsearch-{key}.lock")


def acquire_run_lock(db_path: str, *, label: str = "run"):
    """Take the exclusive ingest/rescore lock, or exit(0) if another run holds it.

    The lock is non-blocking: a second runner does NOT queue behind the first — it
    prints a notice and exits cleanly. That's the right behavior for a cron cadence,
    since the skipped work is harmless (needs_rescored / new-job state persists and is
    picked up by the next run) and skipping avoids a pile-up of waiting processes.

    Args:
        db_path: the SQLite path; the lock file is derived from its canonical
            (symlink-resolved) path so ingest and rescore against the *same* physical
            DB share one lock (mutually exclusive), while a different DB gets its own
            lock. See lock_path_for.
        label:   what to call this run in the skip message (e.g. "ingest", "rescore").

    Returns:
        The open file object holding the lock. The caller MUST keep a reference for
        the process lifetime — the lock is released when this fd is closed/GC'd or the
        process exits. (We never explicitly release it; process exit is the signal.)
    """
    fh = try_acquire_run_lock(db_path)
    if fh is None:
        # Another ingest/rescore is in progress. Skip this run rather than crash or
        # queue. exit(0) (not nonzero) so cron / logs don't treat a deliberate skip as
        # a failure.
        print(f"Another ingest/rescore run is in progress; skipping this {label}.")
        sys.exit(0)
    return fh


def try_acquire_run_lock(db_path: str):
    """Take the writer lock, or return None if another run holds it. Never exits.

    The same lock as `acquire_run_lock` — that one is this plus "print and exit(0)", which is
    right for a cron script and wrong for anything else. The web app needs to move a database
    file without a concurrent ingest writing to it, and a request handler cannot call
    `sys.exit`.

    Returning the HANDLE rather than a boolean is the point: a probe that acquires and
    releases answers "was it free a moment ago", which is not a question worth asking — an
    hourly cron ingest can start in that moment. The caller holds this for the whole
    operation and closes it when done.
    """
    lock_path = lock_path_for(db_path)
    # lock_dir() is ours and may not exist yet (first run, or a cleared cache). Create it
    # here rather than in lock_path_for, which callers use to *ask* about the path.
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    fh = open(lock_path, "w", encoding="utf-8")
    # Non-blocking: fail immediately instead of waiting if another run holds it. flock on
    # POSIX, msvcrt on Windows — see osdeps.try_lock.
    if not osdeps.try_lock(fh):
        fh.close()
        return None
    return fh


def release_write_lock(conn) -> None:
    """Commit whatever this connection has pending, so no write lock is held across a slow call.

    Call this immediately before any network round-trip (an AI call, an Apify fetch) made while
    a writer might have something uncommitted. SQLite has ONE write lock per database, and
    Python's sqlite3 opens a transaction implicitly at the first INSERT/UPDATE/DELETE and keeps
    it, and the lock with it, until commit. So a single ledger row written before a scoring call
    held the lock for the call's full duration: a reasoning call regularly outlasts the web
    app's 5s `busy_timeout`, and changing a job's status mid-run answered 503 "Database busy".
    The writers already committed per item; this closes the gap inside an item.

    `in_transaction` is true only while a write is pending (sqlite3 never BEGINs for a SELECT),
    so this is a no-op when there is nothing to release. Committing early is safe at each call
    site because what precedes the call stands on its own: a billed call's ledger row is MORE
    correct committed before the next call than after it, and ingest's per-item work is already
    idempotent on a re-run (see the per-item commit in `ingest.ingest`). It is a real commit,
    not a rollback, so the disk-full rule is unaffected: an error still raises here.
    """
    if conn.in_transaction:
        conn.commit()
