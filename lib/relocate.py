#!/usr/bin/env python3
"""Moving the two things a config path BINDS: the database file and the attachments folder.

These are the app's only startup-pinned settings, and the reason they are pinned is that
changing one is not a config edit — it is a question. *Move my data there*, or *start fresh
there*? Answering it wrongly either strands every attachment record or silently runs the app
against an empty database, and neither announces itself: the UI looks fine, the job list is
just empty, and a restart banner does not help because the data never followed.

Everything here is filesystem work with no Flask and no config loading, so the route stays
"ask, then call one of these", and the refusals are testable against the bytes on disk.

Two rules the callers depend on:

* **Refuse rather than half-move.** Every function checks what it can before touching
  anything and undoes what it managed on a mid-way failure. A half-moved database is not a
  state anybody can reason about.
* **The database move needs the writer lock held by the caller** for its whole duration — see
  `runlock.try_acquire_run_lock`. The lock's identity is `sha256(realpath(db_path))`, so it
  MOVES with the file: a lock taken on the old path says nothing about the new one, which is
  why the move must finish before anything opens the destination.
"""
from __future__ import annotations

import contextlib
import os
import sqlite3
from pathlib import Path

import osdeps

# SQLite's companions. `-wal` holds committed transactions not yet folded into the main file,
# so moving `jobs.db` without it is data loss — and a *successful* move of the db plus a
# failed move of the wal is the worst outcome of the three. The database move therefore
# checkpoints the WAL away first and moves ONE file; these names are still needed to recognise
# and clean up what a previous process left behind.
DB_SIDECARS = ("-wal", "-shm")


def sidecar_paths(db_path) -> list[Path]:
    """The `-wal`/`-shm` files beside ``db_path`` that currently exist."""
    p = Path(db_path)
    return [q for s in DB_SIDECARS if (q := p.with_name(p.name + s)).exists()]


def destination_problem(target) -> "str | None":
    """Why ``target`` can't be written, or None. Checked BEFORE anything moves."""
    target = Path(target)
    if target.exists():
        return f"{target} already exists. Pick a path that isn't in use."
    parent = target.parent
    if not parent.exists():
        return f"{parent} doesn't exist. Create the folder first, or pick one that does."
    if not parent.is_dir():
        return f"{parent} isn't a folder."
    if not os.access(parent, os.W_OK):
        return f"{parent} isn't writable by the app."
    return None


def checkpoint_and_close(db_path) -> "str | None":
    """Fold the WAL back into the main database file and remove the sidecars.

    This is what turns "move three files atomically" — which cannot be done — into "move one
    file". `wal_checkpoint(TRUNCATE)` writes every committed page into the main file and
    empties the log; closing the last connection then deletes `-wal` and `-shm`.

    It is also the one step that must not be skipped on a crash-safety argument: the sidecars
    are meaningless beside a database that is no longer there, and a `-wal` left behind in the
    OLD directory is a quiet way to lose the last transactions.
    """
    try:
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.commit()
        finally:
            conn.close()
    except sqlite3.Error as e:
        return f"could not flush the database before moving it ({e})"
    return None


def move_database(old_path, new_path) -> "str | None":
    """Move the database to ``new_path``. Returns an error message, or None on success.

    The caller must be holding the writer lock for the old path. Order matters: check the
    destination, flush the WAL into the main file, then one move (`osdeps.move`: `shutil.move`,
    tolerating Windows briefly holding the file open). A failure at any point leaves the
    database exactly where it was.
    """
    old_path, new_path = Path(old_path), Path(new_path)
    if not old_path.exists():
        return f"{old_path} doesn't exist, so there is nothing to move."
    if problem := destination_problem(new_path):
        return problem
    if err := checkpoint_and_close(old_path):
        return err
    try:
        osdeps.move(str(old_path), str(new_path))
    except OSError as e:
        return f"could not move the database ({e}); it is still at {old_path}."
    # A sidecar surviving the checkpoint means another process has the old database open,
    # which the writer lock was supposed to prevent. Leave them rather than delete them:
    # they are evidence, and the database itself is already safely moved.
    return None


def create_database(new_path) -> "str | None":
    """Create a database at ``new_path`` with the BASE schema. Returns an error, or None.

    Base only, and the caller must finish the job. A complete database is
    `ingest.ensure_schema` plus `app._migrate`, and that split is long-standing: the CREATEs
    live in `ingest.SCHEMA` while a dozen later columns and whole tables (`company_hotlist`
    among them) are added by the app's idempotent migrations. Stopping here produces a
    database the app opens happily and then 500s on the first job list — found exactly that
    way. `app.relocate_pinned` re-runs `_init_db` against the new path, which is the same code
    path a restart would take.
    """
    new_path = Path(new_path)
    if problem := destination_problem(new_path):
        return problem
    try:
        import ingest
        conn = sqlite3.connect(new_path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            ingest.ensure_schema(conn)
            conn.commit()
        finally:
            conn.close()
    except (sqlite3.Error, OSError) as e:
        return f"could not create a database at {new_path} ({e})."
    return None


def attachment_inventory(conn: sqlite3.Connection) -> tuple[int, list[str]]:
    """``(row count, distinct stored filenames)`` for the attachments table.

    Two numbers, not one, and the gap between them is real: an attachment fans out to every
    member of a fuzzy-match group, so one file on disk routinely has several rows. "46 records
    across 36 files" is the honest way to say it, and quoting only the row count would
    overstate how much there is to move.
    """
    try:
        rows = conn.execute("SELECT COUNT(*) FROM job_attachments").fetchone()[0]
        names = [r[0] for r in conn.execute(
            "SELECT DISTINCT stored_name FROM job_attachments ORDER BY stored_name")]
    except sqlite3.OperationalError:
        return 0, []                       # no table yet — a fresh database has no attachments
    return rows, names


def move_uploads(conn: sqlite3.Connection, old_dir, new_dir) -> tuple[int, "str | None"]:
    """Move every file the attachments table references. Returns ``(moved, error)``.

    Only the files the DATABASE names, not the whole directory: `uploads/` can also hold a
    file left behind by a deleted attachment, and sweeping those along would make the move
    quietly include things nobody is tracking.

    Collisions are checked for ALL files before any of them moves, and a mid-way `OSError`
    rolls the moved ones back — a half-moved attachment set is indistinguishable from a
    partially-corrupt one, since the DB says every file should be in one place.
    """
    old_dir, new_dir = Path(old_dir), Path(new_dir)
    _rows, names = attachment_inventory(conn)
    present = [n for n in names if (old_dir / n).exists()]
    if clashes := [n for n in present if (new_dir / n).exists()]:
        return 0, (f"{len(clashes)} file(s) of that name are already in {new_dir} "
                   f"(first: {clashes[0]}). Nothing was moved.")
    try:
        new_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return 0, f"could not create {new_dir} ({e}). Nothing was moved."
    done: list[str] = []
    for name in present:
        try:
            osdeps.move(str(old_dir / name), str(new_dir / name))
            done.append(name)
        except OSError as e:
            for undo in done:              # put back what we managed, then report
                with contextlib.suppress(OSError):
                    osdeps.move(str(new_dir / undo), str(old_dir / undo))
            return 0, f"could not move {name} ({e}). Nothing was moved."
    return len(done), None


def missing_attachment_files(conn: sqlite3.Connection, uploads_dir) -> list[str]:
    """Stored filenames the table references that aren't on disk in ``uploads_dir``.

    Used to say, before a *start fresh*, how many records will point at nothing — and after a
    move, to notice that some already did.
    """
    uploads_dir = Path(uploads_dir)
    _rows, names = attachment_inventory(conn)
    return [n for n in names if not (uploads_dir / n).exists()]
