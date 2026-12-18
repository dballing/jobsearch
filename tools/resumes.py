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
    ./tools/resumes.sh import --adopt --name "Platform engineering"   # the one you already use
    ./tools/resumes.sh import --adopt --name "…" --remove-original    # …and tidy the old copy
    ./tools/resumes.sh import FILE --name "Platform engineering" [--adopt]
    ./tools/resumes.sh rename STORED_NAME "New name"
    ./tools/resumes.sh remove STORED_NAME
"""

import argparse
import os
import sqlite3
import sys
from pathlib import Path

import resume_store
from config import ConfigError, load_config
from runlock import try_acquire_run_lock


def _open(cfg, *, writing: bool) -> sqlite3.Connection:
    """A connection to the library. Creates the table only for a WRITER.

    `CREATE TABLE IF NOT EXISTS` is a write, and it would be taken outside the writer lock on a
    read command — on a database an hourly cron ingest may be holding. `library()` tolerates a
    missing table by design (it has to, for a database that predates the feature), so `list` has
    nothing to gain from it and an empty library is the honest answer there anyway.
    """
    conn = sqlite3.connect(cfg.db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    if writing:
        conn.execute("PRAGMA journal_mode=WAL")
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


def _declared_resume_paths(cfg) -> list[Path]:
    """Every distinct resume file the searches' own files already name, resolved.

    These paths are relative to the LENS FILE's directory, not to the repo root or to your
    shell — which is the single most confusing thing about the setting, and the reason
    `import --adopt` can take no file at all: the config already says which file it is.
    """
    seen: dict[str, Path] = {}
    for s in cfg.searches:
        if (declared := resume_store.declared_resume_path(s)) is not None:
            seen.setdefault(str(declared.resolve() if declared.exists() else declared), declared)
    return list(seen.values())


def _resolve_file(cfg, raw: str) -> "Path | None":
    """The file the user meant, or None with an explanation printed.

    A relative path is anchored to the directory the wrapper was invoked FROM (it `cd`s to the
    repo root, which would otherwise reinterpret it), then — only if that misses — to the repo
    root itself, so an old habit keeps working.
    """
    candidates = [Path(raw)] if os.path.isabs(raw) else [
        Path(os.environ.get("JOBSEARCH_CWD") or os.getcwd()) / raw, Path(raw)]
    for c in candidates:
        if c.is_file():
            return c
    print(f"ERROR: no file at {candidates[0]}.", file=sys.stderr)
    if declared := _declared_resume_paths(cfg):
        # The common case by far, and the reason this is worth more than "not found": the
        # path in a lens file is relative to THAT FILE, so the name you read there does not
        # work from your shell. Print the ones that do.
        print("\nThe searches already name these resume files:", file=sys.stderr)
        for d in declared:
            print(f"    {d}{'' if d.is_file() else '   (also missing)'}", file=sys.stderr)
        print("\nTo import what you already use, with no path at all:\n"
              "    ./tools/resumes.sh import --adopt --name \"Your name for it\"",
              file=sys.stderr)
    return None


def cmd_import(cfg, conn, args) -> int:
    """Store a file under a name. With --adopt, also re-point every search already using it."""
    if args.remove_original and not args.adopt:
        # Without --adopt nothing is re-pointed, so the "original" is still the file every
        # search reads — deleting it would break them all. Refuse rather than narrow the flag's
        # meaning silently.
        print("ERROR: --remove-original only makes sense with --adopt; without it nothing is "
              "re-pointed, so that file is still the one your searches read.", file=sys.stderr)
        return 1
    if args.file:
        src = _resolve_file(cfg, args.file)
        if src is None:
            return 1
    else:
        # No file given: only legal with --adopt, where the config itself is the answer.
        declared = _declared_resume_paths(cfg)
        if not args.adopt:
            print("ERROR: which file? (or use --adopt to import the one your searches already "
                  "name).", file=sys.stderr)
            return 1
        if len(declared) != 1:
            print("ERROR: " + ("no search names a resume file, so there is nothing to adopt — "
                              "give a file." if not declared else
                              f"the searches name {len(declared)} different resume files, so "
                              f"--adopt can't choose; give one explicitly:"), file=sys.stderr)
            for d in declared:
                print(f"    {d}", file=sys.stderr)
            return 1
        src = declared[0]
        print(f"Adopting {src}, which every search already points at.")
    args.file = str(src)
    name = args.name or src.stem
    if args.adopt:
        # One call, because the hash guard is only meaningful if the import and the re-point
        # are decided together — see resume_store.adopt_path.
        entry, message, ok = resume_store.adopt_path(
            conn, cfg, src, name, remove_original=args.remove_original)
        print(message)
        return 0 if ok else 1
    try:
        data = src.read_bytes()
    except OSError as exc:
        print(f"ERROR: could not read {src} ({exc}).", file=sys.stderr)
        return 1
    entry, err = resume_store.add_resume(conn, cfg.aliases_path.parent, name, src.name, data)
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
    imp.add_argument("file", nargs="?",
                     help="the resume file; omit it with --adopt to take the one the searches "
                          "already name (their paths are relative to each search's own file, "
                          "so the name written there usually won't work from your shell)")
    imp.add_argument("--name", help="what to call it (defaults to the filename)")
    imp.add_argument("--adopt", action="store_true",
                     help="also re-point every search that already uses this file; refuses if "
                          "doing so would change any search's scoring input")
    imp.add_argument("--remove-original", action="store_true",
                     help="with --adopt: delete the file that was imported, once nothing points "
                          "at it. Off by default — the library holds a snapshot, so that file "
                          "may well be the copy you actually edit")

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
    conn = _open(cfg, writing=lock is not None)
    try:
        return {"list": cmd_list, "import": cmd_import, "rename": cmd_rename,
                "remove": cmd_remove}[args.command](cfg, conn, args)
    finally:
        conn.close()
        if lock is not None:
            lock.close()


if __name__ == "__main__":
    sys.exit(main())
