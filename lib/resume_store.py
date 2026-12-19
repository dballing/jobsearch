#!/usr/bin/env python3
"""The resume library: upload a resume once, name it, and point any search at it.

``[viability].resume_file`` was the last setting you could not supply without a text editor
and a file manager — a path you had to work out yourself, relative to the lens file. This
module is the store behind the settings page's pull-down and ``tools/resumes.sh``.

**The config still holds a PATH**, and that is the load-bearing decision. ``config.py`` has no
database dependency and must not acquire one: ``db_path`` comes *from* the config, so a loader
that resolved a resume id through the database would have to resolve a path, open a database
and then finish loading — and `verify_candidate` on a candidate config that moves ``db_path``
would become unanswerable. Keeping a path means ``load_config``, ``_apply_resume``, the
mtime-reload registration and ``tools/preview_resume.sh`` are untouched by all of this, and a
hand-written path anywhere on disk keeps working exactly as it did.

So the table here is a LIBRARY INDEX, not a resolver: it maps a stored filename to the name you
gave it. Nothing in the scoring or ingest path reads it.

**Freshness needs nothing new.** ``_apply_resume`` folds the extracted text into
``[viability].prompt`` and ``scoring_hash_for_config`` hashes that folded prompt, so the resume's
CONTENT is already in the staleness hash and its path is not. Two consequences this module is
built around: replacing a resume must create a new entry rather than overwrite one (an
overwrite changes the text with no config edit, so the re-score dialog never fires and every
search using it silently restamps on the next cron run), and *importing a path you already use*
is provably free — same bytes, same text, same hash — which `adopt_path` asserts rather than
assumes.
"""
from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import config as config_mod
from resume import ResumeError, extract_resume_text
from viability import scoring_hash_for_config

# DDL owned here and appended to `ingest.SCHEMA`, the way `spend.SCHEMA` is: the module that
# reads a table is the one that should describe it.
SCHEMA = """
-- The resume library. One row per uploaded resume; the file itself lives under
-- <config dir>/searches/resumes/<stored_name>. This is an INDEX, not a resolver — a lens
-- file names the file by PATH and the loader never reads this table (see the module
-- docstring for why that split is deliberate).
CREATE TABLE IF NOT EXISTS resumes (
    stored_name   TEXT PRIMARY KEY,
    display_name  TEXT NOT NULL,
    original_name TEXT,
    content_hash  TEXT,
    size          INTEGER,
    chars         INTEGER,
    uploaded_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_resumes_hash ON resumes(content_hash);
"""

# A resume is a few pages. The cap exists so a mis-picked file (a video, a disk image) is
# refused before anything is written, rather than after we have copied 400MB into the store.
MAX_UPLOAD_BYTES = 10 * 1024 * 1024

# Where a slug stops being a filename and starts being a paragraph. The display name carries
# the meaning; this only has to be recognizable in a directory listing.
_MAX_SLUG = 40


def ensure_resumes(conn: sqlite3.Connection) -> None:
    """CREATE the library table if it isn't there. Called from `ingest.open_db` and
    `app._migrate` — the `ensure_job_search_state` / `ensure_spend_ledger` pattern, because a
    live database already exists and `ingest.SCHEMA` alone only helps a fresh one.

    `rescore_viability` deliberately gets no call site: it never reads the library, and adding
    one would imply it does."""
    conn.executescript(SCHEMA)


# ── Naming ─────────────────────────────────────────────────────────────────────────────────

def slug_for(display_name: str) -> str:
    """A filename-safe stem from the name the user typed. Pure.

    Cosmetic by design: the display name is what anyone reads, and this only has to make a
    directory listing recognizable. So a name that slugifies to nothing (all punctuation, or a
    script with no ASCII at all) falls back to "resume" rather than being refused — refusing a
    perfectly good Japanese or Greek display name because of how it transliterates would be
    absurd, and the stored name is not the identity anyway (the random suffix is).
    """
    slug = re.sub(r"[^a-z0-9]+", "-", (display_name or "").lower()).strip("-")
    return slug[:_MAX_SLUG].strip("-") or "resume"


def stored_name_for(display_name: str, original_name: str, token: str | None = None) -> str:
    """The on-disk filename: ``<slug>-<6 hex>.<ext>``.

    Readable in a hand-edited lens file, collision-proof, and stable under a rename (renaming
    touches only `display_name`). The client's filename never reaches disk — only its
    EXTENSION does, and that part is not cosmetic: `resume.extract_resume_text` dispatches on
    `path.suffix.lower()`, so dropping or changing it would silently route a PDF through the
    UTF-8 text reader. `token` is injectable so the name is testable.
    """
    ext = Path(original_name or "").suffix.lower()
    # Only an extension we would actually dispatch on, and never a path separator smuggled
    # through a crafted filename. Anything else is dropped, which lands the file in the
    # text-reader branch — correct, since that is what an extension-less resume means.
    if not re.fullmatch(r"\.[a-z0-9]{1,8}", ext):
        ext = ""
    return f"{slug_for(display_name)}-{token or uuid.uuid4().hex[:6]}{ext}"


def store_dir(config_dir) -> Path:
    """``<config dir>/searches/resumes``.

    Under `searches/` because `.gitignore` already blanket-ignores that directory, so a resume
    stays out of git for exactly the reason a lens file does — no new rule, and no `!` negation
    to get wrong. Anchored to the CONFIG's directory, never the cwd or `__file__`, which is the
    same rule `resolve_pinned_path` follows.
    """
    return Path(config_dir) / "searches" / "resumes"


def relative_to_lens(stored_name: str, config_dir, lens_path) -> str:
    """What to write into a lens file's ``resume_file`` so it resolves to this stored resume.

    Computed rather than hard-coded as ``resumes/<name>``, because `_apply_resume` resolves
    relative to the directory of the file that DECLARED `[viability]`. For the conventional
    layout (`searches/<id>.toml`) this returns exactly `resumes/<name>`; for a lens file
    somewhere else it returns whatever actually reaches the store from there.
    """
    target = store_dir(config_dir) / stored_name
    # Forward slashes on every OS: Windows reads them fine, and a lens file that says
    # `resumes\\cv.pdf` would stop resolving the day the config moves to a Mac or Linux box.
    return Path(os.path.relpath(target, Path(lens_path).parent)).as_posix()


def declared_resume_path(search) -> "Path | None":
    """The resume path a search's own FILE declares, resolved — or None.

    The declared side (`Search.own`), not the effective config, for two reasons: it is the file
    you would have to edit to change it, and `resume_file` has no shipped default
    (`search.toml.DEFAULT` leaves it commented out), so there is no inherited value to miss.
    """
    rel = ((search.own or {}).get("viability") or {}).get("resume_file")
    if not rel or search.path is None:
        return None
    path = Path(str(rel))
    return path if path.is_absolute() else Path(search.path).parent / path


def _same_file(a: "Path | None", b: "Path | None") -> bool:
    """Whether two paths name the same file, symlinks and `..` resolved. Neither need exist."""
    if a is None or b is None:
        return False
    return os.path.realpath(a) == os.path.realpath(b)


def searches_using(stored_name: str, config_dir, searches) -> list:
    """Every search whose own file points at this stored resume. Drives the delete refusal."""
    target = store_dir(config_dir) / stored_name
    return [s for s in searches if _same_file(declared_resume_path(s), target)]


def searches_pointing_at(path, searches, *, content_hash: str | None = None) -> list:
    """Every search whose own file points at ``path`` — by identity first, then by CONTENT.

    The content fallback is what makes `adopt_path` useful on a real install: two lenses often
    carry their own copies of the same resume (`../cv.pdf` and `searches/cv.pdf`), and adopting
    one while leaving the other pointing at a duplicate is half a migration. Identical bytes
    extract to identical text, so re-pointing both is provably free — which `adopt_path`
    checks before writing either way.
    """
    out = []
    for s in searches:
        declared = declared_resume_path(s)
        if declared is None:
            continue
        if _same_file(declared, path):
            out.append(s)
        elif content_hash and declared.exists() and hash_bytes(declared.read_bytes()) == content_hash:
            out.append(s)
    return out


def hash_bytes(data: bytes) -> str:
    """sha256 of the file's bytes — the library's duplicate check and `adopt_path`'s content
    comparison. Not a freshness input: the staleness hash covers the extracted TEXT via the
    folded prompt, which is a stronger statement than this one (two files can differ in bytes
    and extract identically)."""
    return hashlib.sha256(data).hexdigest()


# ── The library ────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Entry:
    """One row of the library, plus whether its file is actually there.

    `named` is False for a file in the store that no row describes. Both mismatches are real
    states rather than corruption: the index lives in `jobs.db` and the files live beside the
    config, so a database relocation with "start fresh" keeps every file and loses every name.
    The page says so in both directions instead of pretending.
    """
    stored_name: str
    display_name: str
    original_name: str | None = None
    content_hash: str | None = None
    size: int | None = None
    chars: int | None = None
    uploaded_at: str | None = None
    exists: bool = True
    named: bool = True

    @property
    def usable(self) -> bool:
        """Whether a search may be pointed at this. A missing file would make `load_config`
        raise — loudly, by design — so the picker must not offer one."""
        return self.exists


def library(conn: sqlite3.Connection, config_dir) -> list[Entry]:
    """Every resume the install has, named rows first, then unnamed files found on disk.

    Sorted by display name so the pull-down reads alphabetically rather than by upload order,
    which is meaningless to the person choosing.
    """
    directory = store_dir(config_dir)
    try:
        rows = conn.execute(
            "SELECT stored_name, display_name, original_name, content_hash, size, chars, "
            "uploaded_at FROM resumes").fetchall()
    except sqlite3.OperationalError as e:
        if "no such table" in str(e).lower():
            rows = []
        else:
            raise
    entries = [Entry(stored_name=r[0], display_name=r[1], original_name=r[2], content_hash=r[3],
                     size=r[4], chars=r[5], uploaded_at=r[6],
                     exists=(directory / r[0]).exists())
               for r in rows]
    known = {e.stored_name for e in entries}
    if directory.is_dir():
        for p in sorted(directory.iterdir()):
            if p.is_file() and p.name not in known:
                # A file nobody named: still offerable (the loader only needs the path), just
                # labelled as what it is, so "my names disappeared" is a visible state rather
                # than an empty library next to a full directory.
                entries.append(Entry(stored_name=p.name, display_name=p.name,
                                     size=p.stat().st_size, named=False))
    return sorted(entries, key=lambda e: (not e.named, e.display_name.lower()))


def get_entry(conn: sqlite3.Connection, config_dir, stored_name: str) -> "Entry | None":
    return next((e for e in library(conn, config_dir) if e.stored_name == stored_name), None)


# ── Adding ─────────────────────────────────────────────────────────────────────────────────

def add_resume(conn: sqlite3.Connection, config_dir, display_name: str, original_name: str,
               data: bytes, *, token: str | None = None) -> tuple["Entry | None", "str | None"]:
    """Store these bytes as a named resume. Returns ``(entry, error)``; commits nothing.

    **The bytes are validated BEFORE the entry exists**, by running the real
    `resume.extract_resume_text` over the stored file. That is the whole reason uploading goes
    through here rather than trusting an extension: an image-only PDF, an encrypted one, a
    `.doc`, or a scan wearing a `.pdf` all become a refusal *at upload*, in `resume.py`'s own
    words — instead of a `ConfigError` that stops the 1am cron the first time a search points at
    it. It also yields `chars` for free, which the settings page already knows how to show.

    Identical bytes already in the library return THAT entry with no second copy: with "a new
    upload is a new entry" as the rule, an accidental re-upload would otherwise quietly double
    the library.

    Note the file is written under its FINAL name rather than a `.tmp` and renamed, which is the
    opposite of `write_config_atomically`. The extension is load-bearing here — extraction
    dispatches on it — so a `.tmp` suffix would route every upload through the UTF-8 text
    reader and refuse every PDF. The random token makes the final name collision-free, and the
    file is removed on every path that does not end in a row.
    """
    display_name = (display_name or "").strip()
    if not display_name:
        return None, "A name is needed — it's what the resume is called in every search's picker."
    if not data:
        return None, "That file is empty."
    if len(data) > MAX_UPLOAD_BYTES:
        return None, (f"That file is {len(data) / 1e6:.1f} MB, over the "
                      f"{MAX_UPLOAD_BYTES // (1024 * 1024)} MB limit. A resume is a few pages — "
                      f"is this the right file?")

    digest = hash_bytes(data)
    if dup := conn.execute("SELECT stored_name, display_name FROM resumes WHERE content_hash = ?",
                           (digest,)).fetchone():
        existing = get_entry(conn, config_dir, dup[0])
        if existing is not None and existing.exists:
            return existing, (f"You already have these exact bytes in the library as "
                              f"{dup[1]!r} — using that rather than storing a second copy.")

    directory = store_dir(config_dir)
    stored_name = stored_name_for(display_name, original_name, token)
    path = directory / stored_name
    try:
        directory.mkdir(parents=True, exist_ok=True)
        if path.exists():
            return None, f"{stored_name} is already in the store. Try again."
        path.write_bytes(data)
    except OSError as e:
        return None, f"Could not write the resume into the library ({e}); nothing was stored."

    stored = False
    try:
        try:
            text = extract_resume_text(path)
        except ResumeError as e:
            # resume.py's own words: it already explains an image-only PDF, a .doc, a missing
            # extractor library and a mislabelled binary better than a generic message could.
            return None, f"{e} Nothing was stored."
        conn.execute(
            "INSERT INTO resumes (stored_name, display_name, original_name, content_hash, "
            "size, chars, uploaded_at) VALUES (?,?,?,?,?,?,?)",
            (stored_name, display_name, (original_name or None), digest, len(data), len(text),
             datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")))
        stored = True
        return Entry(stored_name=stored_name, display_name=display_name,
                     original_name=original_name or None, content_hash=digest, size=len(data),
                     chars=len(text)), None
    finally:
        if not stored:
            # Mirrors `upload_attachment`'s `linked` flag: a file under a name no row mentions
            # is invisible in the UI and unreachable by the delete path, so it must not survive
            # a refusal.
            try:
                path.unlink()
            except OSError:
                pass


# ── Renaming and removing ──────────────────────────────────────────────────────────────────

def rename_resume(conn: sqlite3.Connection, stored_name: str,
                  display_name: str) -> "str | None":
    """Give a stored resume a different name. Returns an error, or None. Commits nothing.

    Touches no file, no path and no hash — which is the point: a library that grows one entry
    per revision stays legible only if "Platform engineering (Jan 2027)" is something you can
    write after the fact, and it must cost nothing to do so.
    """
    display_name = (display_name or "").strip()
    if not display_name:
        return "A name is needed."
    cur = conn.execute("UPDATE resumes SET display_name = ? WHERE stored_name = ?",
                       (display_name, stored_name))
    if not cur.rowcount:
        return (f"{stored_name} isn't in the library — it may be a file nobody has named yet, "
                f"or the page is out of date. Reload.")
    return None


def delete_resume(conn: sqlite3.Connection, config_dir, stored_name: str,
                  searches) -> tuple[bool, str]:
    """Delete a stored resume and its row. Returns ``(ok, message)``; commits nothing.

    **Refuses while any search points at it**, and that is a hard guard rather than a courtesy.
    `resume.py`'s contract is that a configured-but-unreadable resume RAISES, which `config.py`
    turns into a `ConfigError` — so deleting one in use would make `ingest.py` and
    `rescore_viability.py` exit at the next cron run. The web app would survive on
    `current_config()`'s last-good fallback, which is worse: nothing visible would change while
    ingestion quietly stopped.

    The row goes before the file, mirroring `delete_attachment` and picking the safer orphan: a
    leftover file shows up in the library as unnamed, where a leftover row would point at
    nothing. An unlink failure is therefore clutter, not a failed delete, and says so.
    """
    users = searches_using(stored_name, config_dir, searches)
    if users:
        names = ", ".join(repr(s.name) for s in users)
        return False, (
            f"{names} still point{'s' if len(users) == 1 else ''} at this resume. Deleting it "
            f"would stop ingest and re-scoring from running at all — a search naming a resume "
            f"that isn't there is a config that won't load. Point "
            f"{'that search' if len(users) == 1 else 'those searches'} at another resume (or "
            f"clear the field) first.")
    conn.execute("DELETE FROM resumes WHERE stored_name = ?", (stored_name,))
    path = store_dir(config_dir) / os.path.basename(stored_name)
    try:
        if path.exists():
            path.unlink()
    except OSError as e:
        return True, (f"Removed it from the library, but the file itself could not be deleted "
                      f"({e}). {path.name} is still on disk, which is harmless — nothing reads "
                      f"it, and it will show as unnamed until you remove it by hand.")
    return True, "Removed."


# ── Adopting a path a search already uses ──────────────────────────────────────────────────
# The existing-CLI-user migration, and the one operation here that writes config files.
#
# The obvious worry about it has a provable answer. `prompt_hash`'s material is
# (_SCORING_INPUT_VERSION, _SYSTEM_BOILERPLATE, the folded prompt, location_prompt,
# location_use_description, effort, geo_effort), and `compose_candidate_prompt` is
# `prompt + _RESUME_INSTRUCTION + resume_text.strip()`. The PATH appears nowhere — only the
# extracted text does. So copying /Users/me/cv.pdf into the store and re-pointing `resume_file`
# at `resumes/cv-8f3a2c.pdf` leaves every score current and re-scores nothing.
#
# That is a claim worth checking rather than trusting, because being wrong about it bills a
# full re-score of every job in every affected search with nothing visibly wrong. So this
# asserts it: `verify_candidate` answers "did the config change more than I asked?", and the
# hash comparison answers the different and sharper question "did the scoring INPUT change at
# all?". Either failing writes nothing.


def adopt_path(conn: sqlite3.Connection, cfg, src, display_name: str,
               *, token: str | None = None,
               remove_original: bool = False) -> tuple["Entry | None", str, bool]:
    """Import ``src`` into the library and re-point every search already using it.

    Returns ``(entry, message, ok)``. ``ok`` is False only when nothing was imported; a
    successful import whose re-point was refused returns the entry, False-free, with a message
    saying which half happened — the import is independently useful and the config is untouched.

    ``remove_original`` deletes ``src`` afterwards — and is deliberately OPT-IN rather than the
    default, because the file this leaves behind is not obviously junk: it is very often the
    copy someone actually edits (in Word, in a git repo, in Dropbox) and exports from, and the
    store now holds a SNAPSHOT of it rather than a link to it. Deleting that uninvited would be
    the single most destructive thing in this module. The message names the file either way, so
    a stale duplicate is at least never silent.
    """
    src = Path(src)
    if not src.exists():
        return None, f"{src} isn't there.", False
    if _same_file(src.parent, store_dir(cfg.aliases_path.parent)):
        return None, f"{src.name} is already in the library.", False
    try:
        data = src.read_bytes()
    except OSError as e:
        return None, f"Could not read {src} ({e}).", False

    entry, err = add_resume(conn, cfg.aliases_path.parent, display_name, src.name, data,
                            token=token)
    if entry is None:
        return None, err or "Could not import that file.", False
    # Committed before the config is touched, deliberately: the bytes are already on disk, so
    # leaving the row uncommitted would manufacture exactly the unnamed-file state the library
    # merely tolerates. A failed re-point below then leaves a usable library entry.
    conn.commit()

    targets = searches_pointing_at(src, cfg.searches, content_hash=entry.content_hash)
    if not targets:
        return entry, (f"Imported as {entry.display_name!r} ({entry.chars:,} characters). No "
                       f"search pointed at that file, so nothing was re-pointed — pick it on a "
                       f"search's tab, or set resume_file to "
                       f"{relative_to_lens(entry.stored_name, cfg.aliases_path.parent, cfg.searches[0].path)!r}."
                       ), True

    canonical = cfg.aliases_path
    candidates: dict[Path, str] = {}
    try:
        for s in targets:
            original = Path(s.path).read_text(encoding="utf-8")
            nl = "\r\n" if "\r\n" in original else "\n"
            rel = relative_to_lens(entry.stored_name, canonical.parent, s.path)
            candidates[Path(s.path)] = config_mod.set_keys(
                original, {("viability", "resume_file"): config_mod.encode_toml_value(rel)}, nl)
    except OSError as e:
        return entry, f"Imported, but could not read a search's file ({e}); nothing was changed.", True

    expect = {f"{s.id}.viability.resume_file" for s in targets}
    ok, why = config_mod.verify_candidate(canonical, candidates, expect)
    if not ok:
        return entry, f"Imported, but the re-point was refused: {why}", True

    # The claim, checked. A hash that moved means the stored file does not extract to what the
    # original did — a changed extension, or bytes that are not in fact the same file — and
    # accepting it would silently bill a full re-score.
    before = {s.id: scoring_hash_for_config(s.config or {}) for s in cfg.searches}
    after_cfg = config_mod.load_config(canonical, candidates)
    moved = sorted(s.id for s in after_cfg.searches
                   if scoring_hash_for_config(s.config or {}) != before.get(s.id))
    if moved:
        return entry, (
            f"Imported as {entry.display_name!r}, but the re-point was REFUSED: it would change "
            f"the scoring input for {', '.join(moved)}, which would re-score every job in "
            f"{'that search' if len(moved) == 1 else 'those searches'} at your expense. The "
            f"stored copy must not extract to the same text as the original — a changed file "
            f"extension is the usual cause. Nothing was changed; pick the resume on the search's "
            f"own tab instead, where the cost is quoted before you accept it."), True

    for path, text in candidates.items():
        if werr := config_mod.write_config_atomically(path, text):
            return entry, (f"Imported, and some searches may have been re-pointed before this "
                           f"failed: {werr}"), True
    named = ", ".join(repr(s.name) for s in targets)
    return entry, (f"Imported as {entry.display_name!r} ({entry.chars:,} characters) and "
                   f"re-pointed {named} at it. No scores were invalidated — the resume text is "
                   f"unchanged, so every existing rating stays current."
                   + _original_note(src, after_cfg, entry, remove_original)), True


def _original_note(src: Path, after_cfg, entry: "Entry", remove: bool) -> str:
    """What became of the file that was adopted, now that nothing points at it.

    Re-derived from the WRITTEN config rather than from `targets`, because "no search points at
    it any more" is the only safe precondition for deleting anything and the whole point of
    re-asking is that a search we did not re-point may still name it (its own copy of identical
    bytes is re-pointed; a second file at the same path is not a case, but a hand-edit landing
    between the read and the write is).
    """
    if searches_pointing_at(src, after_cfg.searches):
        # Shouldn't happen, and is exactly the state in which deleting would break a search.
        return ""
    if not remove:
        return (f"\n\nThe original at {src} is now read by no search. It is yours to keep — "
                f"the library holds a snapshot of it, not a link to it, so if that file is the "
                f"copy you edit, keep editing it and re-import when it changes. To delete it "
                f"instead, re-run with --remove-original.")
    try:
        src.unlink()
    except OSError as e:
        return (f"\n\nThe original at {src} is now read by no search, but could not be deleted "
                f"({e}) — it is harmless where it is.")
    return f"\n\nDeleted the original at {src}; nothing pointed at it any more."
