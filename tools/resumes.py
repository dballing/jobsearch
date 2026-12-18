#!/usr/bin/env python3
# requires Python 3.11+
"""Manage the resume library from the command line.

The settings page's resume pull-down and this tool are the same store (`lib/resume_store.py`):
a file under `searches/resumes/`, and a row naming it. `[viability].resume_file` still holds a
PATH, so nothing here is required — a hand-written path anywhere on disk keeps working exactly
as it always has. What this adds is the two things a CLI user otherwise can't get: a name for a
resume, and `import --adopt`, which moves a path you already use into the library and re-points
the searches using it **without invalidating a single score** (and refuses rather than guessing
if it ever would — see `resume_store.adopt_path`).

Usage (always via the wrapper, which activates .venv and puts lib/ on PYTHONPATH):
    ./tools/resumes.sh list
    ./tools/resumes.sh import FILE --name "Platform engineering" [--adopt]
    ./tools/resumes.sh rename STORED_NAME "New name"
    ./tools/resumes.sh remove STORED_NAME
"""

import argparse
import sqlite3
import sys
from pathlib import Path

import resume_store
from config import ConfigError, load_config
from runlock import try_acquire_run_lock


def _open(cfg) -> sqlite3.Connection:
    conn = sqlite3.connect(cfg.db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    resume_store.ensure_resumes(conn)
    return conn


def cmd_list(cfg, conn, args) -> int:
    """Every resume, with the searches using it — the stored name IS the path to paste."""
    entries = resume_store.library(conn, cfg.aliases_path.parent)
    if not entries:
        print("The library is empty. Add one with:  ./tools/resumes.sh import <file> "
              "--name \"Your name for it\"")
        return 0
    for e in entries:
        users = resume_store.searches_using(e.stored_name, cfg.aliases_path.parent, cfg.searches)
        flags = []
        if not e.named:
            flags.append("unnamed — a file in the store that no row describes")
        if not e.exists:
            flags.append("MISSING — the row is here but the file is gone")
        print(f"{e.stored_name}")
        print(f"    name      {e.display_name}")
        if e.original_name:
            print(f"    from      {e.original_name}")
        if e.chars:
            print(f"    text      {e.chars:,} characters as the scorer sees it")
        print(f"    used by   {', '.join(s.name for s in users) if users else 'no search'}")
        for f in flags:
            print(f"    note      {f}")
    return 0


def cmd_import(cfg, conn, args) -> int:
    """Store a file under a name. With --adopt, also re-point every search already using it."""
    name = args.name or Path(args.file).stem
    if args.adopt:
        # One call, because the hash guard is only meaningful if the import and the re-point
        # are decided together — see resume_store.adopt_path.
        entry, message, ok = resume_store.adopt_path(conn, cfg, args.file, name)
        print(message)
        return 0 if ok else 1
    try:
        data = Path(args.file).read_bytes()
    except OSError as exc:
        print(f"ERROR: could not read {args.file} ({exc}).", file=sys.stderr)
        return 1
    entry, err = resume_store.add_resume(conn, cfg.aliases_path.parent, name,
                                         Path(args.file).name, data)
    if entry is None:
        print(f"ERROR: {err}", file=sys.stderr)
        return 1
    conn.commit()
    if err:
        print(err)          # the "you already had these bytes" note; not a failure
    rel = resume_store.relative_to_lens(entry.stored_name, cfg.aliases_path.parent,
                                        cfg.searches[0].path)
    print(f"Stored as {entry.stored_name} ({entry.chars:,} characters of text).")
    print(f"Point a search at it by setting, in that search's own file:\n"
          f"    [viability]\n    resume_file = \"{rel}\"")
    return 0


def cmd_rename(cfg, conn, args) -> int:
    if err := resume_store.rename_resume(conn, args.stored_name, args.name):
        print(f"ERROR: {err}", file=sys.stderr)
        return 1
    conn.commit()
    print(f"{args.stored_name} is now {args.name!r}.")
    return 0


def cmd_remove(cfg, conn, args) -> int:
    """Delete a resume — refused while any search points at it (see resume_store)."""
    ok, message = resume_store.delete_resume(conn, cfg.aliases_path.parent, args.stored_name,
                                             cfg.searches)
    if not ok:
        print(f"REFUSED: {message}", file=sys.stderr)
        return 1
    conn.commit()
    print(message)
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default="config.toml")
    sub = ap.add_subparsers(dest="command", required=True)

    sub.add_parser("list", help="show every resume and which searches use it")

    imp = sub.add_parser("import", help="store a resume file under a name")
    imp.add_argument("file")
    imp.add_argument("--name", help="what to call it (defaults to the filename)")
    imp.add_argument("--adopt", action="store_true",
                     help="also re-point every search that already uses this file; refuses if "
                          "doing so would change any search's scoring input")

    ren = sub.add_parser("rename", help="change a resume's display name")
    ren.add_argument("stored_name")
    ren.add_argument("name")

    rem = sub.add_parser("remove", help="delete a resume (refused while a search uses it)")
    rem.add_argument("stored_name")

    args = ap.parse_args(argv)
    try:
        cfg = load_config(Path(args.config))
    except ConfigError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    # Writers take the shared lock, readers don't. Held rather than probed for `import --adopt`,
    # which rewrites lens files a cron ingest is about to read; `try_acquire_run_lock` is the
    # non-exiting variant (`acquire_run_lock` exit(0)s by design, which is right for cron and
    # wrong for an interactive command that should say what happened).
    lock = None
    if args.command in ("import", "rename", "remove"):
        lock = try_acquire_run_lock(cfg.db_path)
        if lock is None:
            print("An ingest or re-score is running; try again when it finishes.",
                  file=sys.stderr)
            return 1
    conn = _open(cfg)
    try:
        return {"list": cmd_list, "import": cmd_import, "rename": cmd_rename,
                "remove": cmd_remove}[args.command](cfg, conn, args)
    finally:
        conn.close()
        if lock is not None:
            lock.close()


if __name__ == "__main__":
    sys.exit(main())
