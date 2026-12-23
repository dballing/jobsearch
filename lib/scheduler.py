#!/usr/bin/env python3
# requires Python 3.11+
"""The in-app scheduler: when to ingest, derived from the Apify schedules that feed it.

This module's top half is PURE (no I/O, no clock, no Flask) and answers one question: given
the account's schedules, the configured feeds and a CURSOR, when is the next ingest due, and
why? The thread that acts on the answer lives further down.

**The cursor is the whole state machine.** It is the instant up to which every due time counts
as handled:

* it starts at the last time an ingest finished (whoever ran it: this app, cron, a hand-run
  `./ingest.sh`), so a laptop that slept overnight finds due times before "now" and runs ONE
  catch-up ingest, while a code-save restart five minutes after an ingest finds none;
* every ingest that LAUNCHES moves it to its own start time, because an ingest fetches every
  run that has finished by then, so it covers every due time at or before its start;
* a due time that arrives while another run holds the slot is therefore NOT covered (it is
  after the cursor) and runs once the slot frees, exactly once;
* a pause is resumed with the cursor where it was, so everything missed while paused collapses
  into the same single catch-up, never a stampede.

One rule, so catch-up, coalescing, deferral and resume cannot disagree with each other.

**A due time is a schedule's fire time plus `settle`.** Ingest only takes runs Apify reports
SUCCEEDED, so an ingest that fires before a run has finished simply misses it and the next
cycle collects it. Settle only has to be long enough that it usually doesn't, which is why
it is a setting and not a poll of the run's status.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

import cronexpr
import osdeps


# Due times this close together share one ingest: two schedules on :06 and :08 would
# otherwise run two ingests two minutes apart, the second finding (almost) nothing.
COALESCE = timedelta(minutes=5)

# The most jobs one edit re-scores at once. Above it the jobs wait for the scheduled run, as
# every edit did before: renaming an employer can touch hundreds of postings, each one a
# billed call, and nothing asked before spending on them.
EDIT_RESCORE_CAP = 25


@dataclass(frozen=True)
class Watched:
    """A schedule whose runs some configured feed reads."""
    name: str
    cron: str
    timezone: str | None


@dataclass(frozen=True)
class Due:
    """The next ingest: when, and which schedules (or the fallback interval) put it there."""
    at: datetime
    schedules: tuple[str, ...] = ()
    fallback: bool = False

    def reason(self) -> str:
        if self.schedules:
            return "after " + ", ".join(self.schedules)
        return "the fallback interval (the Apify schedules could not be read)"


@dataclass
class Watchlist:
    schedules: list[Watched] = field(default_factory=list)
    # Schedules that matter but whose cron this module refuses: shown on the Runs page and
    # covered by the fallback interval rather than guessed at.
    unreadable: list[str] = field(default_factory=list)


def _short(name: str) -> str:
    """A feed may name its task `username~task`; the account's records carry the bare name."""
    return name.split("~", 1)[-1]


def _scope(feed: dict) -> list[str]:
    raw = feed.get("schedule_name")
    if isinstance(raw, list):
        return [str(r) for r in raw if r]
    return [str(raw)] if raw else []


def watched_schedules(details, feeds: list[dict]) -> Watchlist:
    """Enabled schedules that run a task some feed reads, honouring each feed's schedule scope.

    `details` is `apify_catalog.Details` (records keyed by id, as Apify returns them); `feeds`
    is every search's `[[tasks]]` entries as plain dicts — `app._apify_feeds`, the join the
    Apify tab already draws. A schedule nothing reads is ignored: ingesting after it would
    fetch nothing, and a disabled one never fires.
    """
    task_names = {tid: str(t.get("name") or "") for tid, t in (details.tasks or {}).items()}
    by_task: dict[str, list[dict]] = {}
    for f in feeds:
        by_task.setdefault(_short(str(f.get("name") or "")), []).append(f)
    out = Watchlist()
    for sched in (details.schedules or {}).values():
        if not sched.get("isEnabled"):
            continue
        name = str(sched.get("name") or sched.get("id") or "")
        read = False
        for action in sched.get("actions") or []:
            for f in by_task.get(task_names.get(action.get("actorTaskId"), ""), []):
                scope = _scope(f)
                if not scope or name in scope:
                    read = True
        if not read:
            continue
        cron = str(sched.get("cronExpression") or "")
        tz = sched.get("timezone")
        try:
            cronexpr.parse(cron)
            if tz and tz.upper() != "UTC":
                cronexpr.zone(tz)
        except cronexpr.CronError:
            out.unreadable.append(name)
            continue
        out.schedules.append(Watched(name, cron, tz))
    out.schedules.sort(key=lambda w: w.name)
    return out


def next_due(watch: "Watchlist | None", cursor: datetime, *, settle: timedelta,
             fallback: timedelta) -> Due:
    """The first ingest due strictly after `cursor`.

    `watch` None means the schedules could not be read at all (no token, Apify down, nothing
    cached): the fallback interval is the whole answer. With a watchlist, the earliest
    schedule-derived time wins, and any others within COALESCE of it ride along — the launch
    is then the LAST of the group, so the one ingest is late enough for all of them. An
    unreadable schedule adds the fallback as a candidate, so it is covered without being
    guessed. A watchlist with nothing in it (no enabled schedule feeds anything) also falls
    back, because "never" is not an interval anyone chose.
    """
    if watch is None or not (watch.schedules or watch.unreadable):
        return Due(cursor + fallback, fallback=True)
    candidates: list[tuple[datetime, str]] = []
    for w in watch.schedules:
        # A fire F gives a due time F + settle > cursor, i.e. F > cursor - settle.
        fire = cronexpr.next_fire(w.cron, w.timezone, cursor - settle)
        candidates.append((fire + settle, w.name))
    candidates.sort()
    if watch.unreadable and (not candidates or cursor + fallback < candidates[0][0]):
        return Due(cursor + fallback, fallback=True)
    first = candidates[0][0]
    group = [(t, n) for t, n in candidates if t - first <= COALESCE]
    return Due(max(t for t, _ in group), tuple(sorted({n for _, n in group})))


# ════════════════════════════════════════════════════════════════════════════════════════
# The thread: launching runs, and the one slot they share
# ════════════════════════════════════════════════════════════════════════════════════════
#
# Everything below acts. Three rules it exists to keep:
#
# * ONE launch path. Scheduled, startup and manual runs all go through `Runner.launch`, under
#   one mutex, into one current-run SLOT. The buttons never start a process themselves —
#   otherwise a manual fetch and a scheduled one are two schedulers again.
# * The children outlive us. `osdeps.detached_spawn_kwargs()` puts each in its own session
#   (POSIX) or detached process group (Windows), so
#   a debug-reloader restart (every code save) or a Ctrl-C of the app lets a fetch finish
#   instead of killing it mid-item. A later instance ADOPTS a run it finds still going.
# * Never signal a process we can't prove is ours. Abort checks the row is the live one, the
#   pid is alive, and the writer lock is held — a pid can be recycled, a lock can't lie.

import json
import os
import sqlite3
import subprocess
import sys
import threading
import time as _time
from datetime import timezone

import runlock

UTC = timezone.utc
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = {"ingest": os.path.join(REPO_ROOT, "lib", "ingest.py"),
           "rescore": os.path.join(REPO_ROOT, "lib", "rescore_viability.py")}
TICK_SECONDS = 30
# Before the first fetch ever, the cursor sits this far back so the first tick runs one.
_NEVER = timedelta(days=30)


def _now() -> datetime:
    return datetime.now(UTC)


def _stamp(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(ts: "str | None") -> "datetime | None":
    if not ts:
        return None
    try:
        t = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def _connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def last_ingest_finished(conn) -> "datetime | None":
    """When a fetch last finished, by ANY route — this app, cron, or a hand-run ./ingest.sh.

    Read from `ingest_state.last_synced_at` (stamped per task as ingest finishes each one)
    rather than from `scheduler_runs`, which knows only what this app launched: starting the
    cursor from the app's own history would make the first start after switching from cron
    refetch for no reason.
    """
    row = conn.execute("SELECT MAX(last_synced_at) FROM ingest_state").fetchone()
    return _parse(row[0]) if row else None


def is_paused(conn) -> bool:
    row = conn.execute("SELECT paused FROM scheduler_state WHERE id = 1").fetchone()
    return bool(row and row[0])


def set_paused(conn, paused: bool, *, now: "datetime | None" = None) -> None:
    conn.execute(
        "INSERT INTO scheduler_state (id, paused, paused_at) VALUES (1, ?, ?) "
        "ON CONFLICT(id) DO UPDATE SET paused = excluded.paused, paused_at = excluded.paused_at",
        (1 if paused else 0, _stamp(now or _now()) if paused else None))
    conn.commit()


def _pid_alive(pid: "int | None", created: "float | None" = None) -> bool:
    """See osdeps.pid_alive — and never `os.kill(pid, 0)`, which on Windows kills it."""
    return osdeps.pid_alive(pid, created)


def _writer_lock_held(db_path: str) -> bool:
    """Is some process holding the ingest/rescore writer lock right now?"""
    fh = runlock.try_acquire_run_lock(db_path)
    if fh is None:
        return True
    fh.close()
    return False


# Each run's command is wrapped so it writes its own exit code to a file before exiting.
#
# Only a process's PARENT can collect its exit status, and the parent here is whichever app
# process launched it — which the debug reloader replaces on every code save, and which you
# replace by restarting. A run deliberately outlives that (`osdeps.detached_spawn_kwargs`), so the process
# that later sees it end is usually NOT its parent, and could only record "unknown" — which the
# butter bar then reported as "didn't finish" for a fetch that finished fine. The file is the
# exit status, written by the run itself, readable by anyone. A run that is killed (Stop)
# never writes it: the wrapper dies with its child, which correctly leaves "aborted"/"unknown".
# The wrapper is `runwrap.py` — Python, so it's the same on every OS (it was `/bin/sh` once,
# which Windows doesn't have). The command follows its path in the argv.
WRAPPER = os.path.join(REPO_ROOT, "lib", "runwrap.py")
WRAPPER_MARK = WRAPPER


def exit_path_for(db_path: str, run_id: int) -> str:
    """Beside the locks (HOME-anchored, for the lock's reason), keyed to the database too, so
    two installs' run #7 can't read each other's code."""
    base = os.path.basename(runlock.lock_path_for(db_path))[:-len(".lock")]
    return os.path.join(runlock.lock_dir(), f"{base}.run-{run_id}.exit")


def read_exit(db_path: str, run_id: int) -> "int | None":
    """The code a run recorded for itself, consumed (the file is removed), or None."""
    path = exit_path_for(db_path, run_id)
    try:
        with open(path, encoding="utf-8") as fh:
            code = int(fh.read().strip())
    except (OSError, ValueError):
        return None
    try:
        os.remove(path)
    except OSError:
        pass
    return code


def _outcome(code: "int | None") -> str:
    if code is None:
        return "unknown"
    return "ok" if code == 0 else ("aborted" if code < 0 else "failed")


def open_log(path: str, max_bytes: int):
    """Open `path` for appending, rotating it to `<path>.1` first if it has grown past
    `max_bytes`. Returns (file, inode, start offset)."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    try:
        if os.path.getsize(path) > max_bytes:
            osdeps.replace(path, path + ".1")
    except FileNotFoundError:
        pass
    fh = open(path, "ab")
    st = os.fstat(fh.fileno())
    return fh, st.st_ino, st.st_size


def read_log_slice(path: str, inode: "int | None", start: int, end: "int | None",
                   offset: int = 0, limit: int = 256 * 1024) -> "tuple[bytes, int, bool] | None":
    """Bytes of one run's output from `start + offset`, up to `end` (None = still being
    written) and `limit`. Returns (data, next offset, finished?) or None when the file that
    held this range has rotated away entirely. The inode decides WHICH file: the current one,
    or its `.1` predecessor — a byte range from the old file read out of the new one would be
    someone else's output, presented as this run's."""
    for candidate in (path, path + ".1"):
        try:
            if inode is not None and os.stat(candidate).st_ino != inode:
                continue
            with open(candidate, "rb") as fh:
                fh.seek(start + offset)
                want = limit if end is None else max(0, min(limit, end - start - offset))
                data = fh.read(want)
        except FileNotFoundError:
            continue
        nxt = offset + len(data)
        done = end is not None and start + nxt >= end
        return data, nxt, done
    return None


@dataclass
class Launch:
    """What `Runner.launch` did: started a run (`run_id`), recorded a skip, or refused."""
    run_id: "int | None" = None
    refused: "str | None" = None
    skipped: bool = False


class Runner:
    """The one slot, and the only code that starts or stops an ingest/rescore process."""

    def __init__(self, db_path: str, config_path: str, *, settings=None,
                 spawn=subprocess.Popen, now=_now, on_ingest_launch=None, precheck=None,
                 on_idle=None):
        self.db_path = db_path
        self.config_path = os.path.abspath(config_path)
        # () -> the [scheduler] dict (log paths, size). A callable so an edit applies to the
        # next launch with no restart, like every other non-pinned setting.
        self._settings = settings or (lambda: {})
        self._spawn = spawn
        self._now = now
        self._on_ingest_launch = on_ingest_launch
        # () -> None, or why nothing may launch right now. The app's answer is "the scripts
        # would write a different database than this process reads" (see app._scheduler_blocker).
        self._precheck = precheck or (lambda: None)
        # () -> None, called when a run ends and nothing was chained into the slot: the moment
        # work that had to wait for it (an edit's re-scoring) can go.
        self._on_idle = on_idle
        self._lock = threading.RLock()
        self.current: "dict | None" = None      # {"id", "kind", "pid", "proc"?, "chain"}

    # ── state ─────────────────────────────────────────────────────────────────────────
    def busy(self) -> bool:
        with self._lock:
            return self.current is not None

    def adopt_orphans(self) -> None:
        """Rows a previous instance left without an end. A run whose pid is alive while the
        writer lock is held is still going: watch it and report it like our own. Otherwise it
        ended while nobody was looking — record the exit code it wrote for itself (the wrapper's
        file), or, honestly, 'unknown' if there is none — and start the scoring it was owed."""
        succeeded = {}                 # ended unseen with code 0: {run id: its row}
        owed = None
        conn = _connect(self.db_path)
        try:
            rows = conn.execute("SELECT * FROM scheduler_runs WHERE ended_at IS NULL "
                                "ORDER BY id").fetchall()
            for r in rows:
                if (self.current is None and _pid_alive(r["pid"], r["pid_created"])
                        and _writer_lock_held(self.db_path)):
                    # The chain intent comes from the ROW: this process didn't launch it.
                    self.current = {"id": r["id"], "kind": r["kind"], "pid": r["pid"],
                                    "created": r["pid_created"],
                                    "chain": bool(r["chain"]), "trigger": r["trigger"]}
                    # A fetch still going covers every due time up to its start, exactly as
                    # one we launched would. Without this, the new instance's first tick saw
                    # the schedule as due, waited for the slot, and fetched AGAIN seconds after
                    # this one finished.
                    started = _parse(r["started_at"])
                    if r["kind"] == "ingest" and started and self._on_ingest_launch:
                        self._on_ingest_launch(started)
                    threading.Thread(target=self._watch_orphan, args=(r["id"], r["pid"]),
                                     daemon=True).start()
                else:
                    code = read_exit(self.db_path, r["id"])
                    self._finish(conn, r["id"], code, _outcome(code))
                    if code == 0:
                        succeeded[r["id"]] = r
            owed = self._scoring_owed(conn, succeeded)
        finally:
            conn.close()
        # `launch` refuses by itself if a run adopted above holds the slot.
        if owed is not None:
            self.launch("rescore", owed["trigger"] or "scheduled", reason="after the fetch",
                        chain_id=owed["id"])

    @staticmethod
    def _scoring_owed(conn, succeeded: dict):
        """The fetch whose "then score" nobody was around to act on, or None. Ordinary in the
        app window, where closing it quits: the fetch outlives the app and ends with nothing
        watching. Only the NEWEST fetch counts (one scoring run covers everything unscored), and
        only if no scoring has started since. A `skipped` row never ran, so it counts as neither."""
        newest = conn.execute("SELECT id, chain FROM scheduler_runs WHERE kind = 'ingest' AND "
                              "outcome IS NOT 'skipped' ORDER BY id DESC LIMIT 1").fetchone()
        if newest is None or newest["id"] not in succeeded or not newest["chain"]:
            return None
        scored = conn.execute("SELECT 1 FROM scheduler_runs WHERE kind = 'rescore' AND id > ? "
                              "AND outcome IS NOT 'skipped'", (newest["id"],)).fetchone()
        return None if scored else succeeded[newest["id"]]

    # ── launching ─────────────────────────────────────────────────────────────────────
    def launch(self, kind: str, trigger: str, *, flags=(), reason: "str | None" = None,
               chain: bool = False, chain_id: "int | None" = None) -> Launch:
        """Start `kind` ("ingest" | "rescore") unless something already holds the slot.

        `chain` = when this ingest exits 0, start the default rescore in the same slot (the
        cron line's `&&`), without ever freeing it in between — a manual click must not slip
        into that gap. `flags` follow `--config` verbatim: callers build them from a
        whitelist (`rescore_argv`), never from a client string.
        """
        with self._lock:
            if self.current is not None:
                return Launch(refused=f"A {self.current['kind']} run is already going.")
            blocker = self._precheck()
            if blocker:
                return Launch(refused=blocker)
            started = self._now()
            if _writer_lock_held(self.db_path):
                conn = _connect(self.db_path)
                try:
                    cur = conn.execute(
                        "INSERT INTO scheduler_runs (kind, trigger, reason, argv, started_at, "
                        "ended_at, outcome, chain_id) VALUES (?, ?, ?, ?, ?, ?, 'skipped', ?)",
                        (kind, trigger, "another run (cron, or a hand-run script) is in "
                         "progress", json.dumps(list(flags)), _stamp(started), _stamp(started),
                         chain_id))
                    conn.commit()
                finally:
                    conn.close()
                # Whoever holds the lock is fetching (or scoring a fetch) right now, so this due
                # time is covered: advancing the cursor is what stops a skip being re-recorded
                # every tick for as long as a cron ingest runs.
                if kind == "ingest" and self._on_ingest_launch:
                    self._on_ingest_launch(started)
                return Launch(run_id=cur.lastrowid, skipped=True)
            settings = self._settings() or {}
            log_key = "ingest_log" if kind == "ingest" else "viability_log"
            log_path = settings.get(log_key) or os.path.join(
                os.path.dirname(self.config_path), f"{kind}.log")
            max_bytes = int(float(settings.get("log_max_mb") or 10) * 1024 * 1024)
            fh, inode, start = open_log(log_path, max_bytes)
            # The row goes in FIRST: its id names the exit-code file the run will write.
            conn = _connect(self.db_path)
            try:
                cur = conn.execute(
                    "INSERT INTO scheduler_runs (kind, trigger, reason, argv, started_at, "
                    "log_path, log_inode, log_start, chain_id, chain) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (kind, trigger, reason, json.dumps(list(flags)), _stamp(started),
                     log_path, inode, start, chain_id, int(bool(chain))))
                conn.commit()
            finally:
                conn.close()
            run_id = cur.lastrowid
            command = [sys.executable, SCRIPTS[kind], "--config", self.config_path, *flags]
            argv = [sys.executable, WRAPPER, *command]
            exit_file = exit_path_for(self.db_path, run_id)
            try:
                # The precheck's lock probe normally made this already; don't depend on it,
                # since a redirect into a missing directory loses the code silently.
                os.makedirs(os.path.dirname(exit_file), exist_ok=True)
                fh.write(f"\n=== {kind} ({trigger}) started {_stamp(started)} ===\n".encode())
                fh.flush()
                proc = self._spawn(argv, stdout=fh, stderr=subprocess.STDOUT,
                                   stdin=subprocess.DEVNULL, cwd=REPO_ROOT,
                                   env={**os.environ, "PYTHONUNBUFFERED": "1",
                                        # UTF-8 mode: output goes to a log file, and without
                                        # this Windows writes it in the console code page —
                                        # where the first job title with an emoji in it
                                        # raises UnicodeEncodeError and kills the fetch.
                                        "PYTHONUTF8": "1",
                                        "JOBSEARCH_EXIT_FILE": exit_file},
                                   **osdeps.detached_spawn_kwargs())
            except Exception:
                conn = _connect(self.db_path)
                try:
                    self._finish(conn, run_id, None, "failed")
                finally:
                    conn.close()
                raise
            finally:
                fh.close()           # the child has its own copy of the descriptor
            # The pid AND when that process started: a pid alone can be handed to some other
            # process once ours ends (Windows reuses them readily), and every later "is the run
            # still going?" — an adopting restart's, Stop's — must not be fooled by that.
            created = osdeps.process_created(proc.pid)
            conn = _connect(self.db_path)
            try:
                conn.execute("UPDATE scheduler_runs SET pid = ?, pid_created = ? WHERE id = ?",
                             (proc.pid, created, run_id))
                conn.commit()
            finally:
                conn.close()
            self.current = {"id": run_id, "kind": kind, "pid": proc.pid, "created": created,
                            "chain": chain, "trigger": trigger}
            if kind == "ingest" and self._on_ingest_launch:
                self._on_ingest_launch(started)
            threading.Thread(target=self._wait, args=(run_id, proc, trigger, chain),
                             daemon=True).start()
            return Launch(run_id=run_id)

    def _wait(self, run_id: int, proc, trigger: str, chain: bool) -> None:
        wrapper_code = proc.wait()
        # The COMMAND's own code, from the file, over the wrapper's: they agree when it exited
        # normally, but a command killed by a signal is a negative code in the file and only
        # an encoded positive one from the wrapper. No file means the wrapper itself was
        # killed (Stop signals the whole group), and then the wrapper's code is the truth.
        code = read_exit(self.db_path, run_id)
        self._ended(run_id, wrapper_code if code is None else code)

    def _watch_orphan(self, run_id: int, pid: int) -> None:
        """A run some earlier process of ours launched (the reloader restarted us mid-run).
        We can't wait() on it, so poll, then read the code it wrote for itself."""
        conn = _connect(self.db_path)
        try:
            row = conn.execute("SELECT pid_created FROM scheduler_runs WHERE id = ?",
                               (run_id,)).fetchone()
        finally:
            conn.close()
        created = row["pid_created"] if row else None
        while _pid_alive(pid, created):
            _time.sleep(5)
        self._ended(run_id, read_exit(self.db_path, run_id))

    def _ended(self, run_id: int, code: "int | None") -> None:
        """ONE ending for a run whoever launched it, so an adopted fetch is recorded AND
        chained exactly as our own would be. (They were two paths once, and the adopted one
        never chained: the scoring after a fetch that straddled a restart silently didn't run.)"""
        with self._lock:
            cur = self.current if self.current and self.current["id"] == run_id else None
            aborted = bool(cur and cur.get("aborted"))
        conn = _connect(self.db_path)
        try:
            # Asked to stop is "aborted" whatever the exit code: a script that handles SIGTERM
            # and exits 0 was still stopped, and calling that "ok" would hide it.
            self._finish(conn, run_id, code, "aborted" if aborted else _outcome(code))
        finally:
            conn.close()
        with self._lock:
            # Read the LIVE flag, not the one this run launched with: abort clears it.
            chain = bool(cur and self.current is cur and cur["chain"])
            if self.current is cur:
                self.current = None
            chained = chain and code == 0
            if chained:
                self.launch("rescore", cur.get("trigger") or "scheduled",
                            reason="after the fetch", chain_id=run_id)
        # Outside the lock: the callback launches through `launch`, which takes it again, and a
        # failure there must not be mistaken for this run's ending.
        if not chained and self._on_idle:
            try:
                self._on_idle()
            except Exception:
                pass

    def _finish(self, conn, run_id: int, code, outcome: str) -> None:
        row = conn.execute("SELECT log_path, log_inode FROM scheduler_runs WHERE id = ?",
                           (run_id,)).fetchone()
        end = None
        if row and row["log_path"]:
            try:
                st = os.stat(row["log_path"])
                if row["log_inode"] is None or st.st_ino == row["log_inode"]:
                    end = st.st_size
            except FileNotFoundError:
                pass
        conn.execute("UPDATE scheduler_runs SET ended_at = ?, exit_code = ?, outcome = ?, "
                     "log_end = COALESCE(?, log_end) WHERE id = ? AND ended_at IS NULL",
                     (_stamp(self._now()), code, outcome, end, run_id))
        conn.commit()

    # ── stopping ──────────────────────────────────────────────────────────────────────
    def abort(self, run_id: int) -> "str | None":
        """SIGTERM the run's process group. Returns None on success, else why not.

        The checks are the point: the row must be the live slot, its pid alive, and the
        writer lock held. A pid alone can be recycled by the OS into something unrelated;
        all three together cannot be a coincidence.
        """
        with self._lock:
            cur = self.current
            if cur is None or cur["id"] != run_id:
                return "That run isn't the one going now."
            if not _pid_alive(cur["pid"], cur.get("created")):
                return "That run's process has already ended."
            if not _writer_lock_held(self.db_path):
                return ("That run's process isn't holding the database, so it may not be ours "
                        "any more. Not stopping it.")
            # The chained scoring run must not start after an abort; a nonzero exit already
            # prevents it, but say so rather than rely on how SIGTERM maps to a code.
            cur["chain"] = False
            cur["aborted"] = True
            # And on the row, so a restart between here and the run ending can't revive it.
            conn = _connect(self.db_path)
            try:
                conn.execute("UPDATE scheduler_runs SET chain = 0 WHERE id = ?", (run_id,))
                conn.commit()
            finally:
                conn.close()
            try:
                osdeps.stop_tree(cur["pid"])
            except ProcessLookupError:
                return "That run's process has already ended."
        return None


def last_runs(conn, limit: int = 50) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM scheduler_runs ORDER BY id DESC LIMIT ?", (limit,))]


class Scheduler:
    """The ticking half: owns the cursor, asks `next_due`, and launches through the Runner.

    `config` returns the current AppConfig (or None in setup mode); `watch` maps it to a
    Watchlist or None (it reads the Apify details, which can touch the network, which is one
    reason this runs on its own thread rather than in a request).
    """

    def __init__(self, db_path: str, config_path: str, *, config, watch, spawn=subprocess.Popen,
                 now=_now, precheck=None):
        self.db_path = db_path
        self._config = config
        self._watch = watch
        self._now = now
        self._started = False
        self._ticked = False
        self._cursor_ready = False
        self._leader_fh = None
        self.cursor: "datetime | None" = None
        self.last_due: "Due | None" = None
        self.last_problem: "str | None" = None
        self.runner = Runner(db_path, config_path, settings=self._settings, spawn=spawn,
                             now=now, on_ingest_launch=self._advance, precheck=precheck,
                             on_idle=self.flush_edited)
        # Jobs an edit made stale, waiting for the slot (see rescore_edited).
        self._edited: set[str] = set()
        self._edited_lock = threading.Lock()

    def _settings(self) -> dict:
        cfg = self._config()
        return dict(cfg.shared.get("scheduler") or {}) if cfg is not None else {}

    def _advance(self, started: datetime) -> None:
        """An ingest launched at `started` covers every due time up to then (it fetches every
        run that has finished), whoever launched it."""
        if self.cursor is None or started > self.cursor:
            self.cursor = started

    # ── re-scoring after an edit ────────────────────────────────────────────────────
    def rescore_edited(self, job_ids) -> str:
        """Score jobs an edit just made stale, now rather than at the next scheduled run.

        Returns what happened, for the page to say: "queued" (a run starts now, or as soon as
        the slot is free), "deferred" (more than EDIT_RESCORE_CAP jobs: one employer rename can
        touch hundreds, and each is a billed call nobody confirmed, so they are left to the
        scheduled run as before), or "" (nothing to do, or scheduling is paused).

        It launches the batch scorer itself, narrowed with --job-id, rather than scoring
        in-process: that script also auto-skips, un-skips and promotes, and a second copy of
        those rules in the web app would drift from it. The writer lock it takes is what keeps
        it from colliding with a fetch.
        """
        ids = {j for j in job_ids if j}
        if not ids:
            return ""
        if len(ids) > EDIT_RESCORE_CAP:
            return "deferred"
        conn = _connect(self.db_path)
        try:
            # Paused means the app starts nothing by itself, and this would be the app
            # spending money on its own initiative a moment after a click.
            if is_paused(conn):
                return ""
        finally:
            conn.close()
        with self._edited_lock:
            self._edited |= ids
        self.flush_edited()
        return "queued"

    def flush_edited(self) -> "Launch | None":
        """Start one scoring run for every edited job still waiting, if the slot is free.

        Called on each edit, whenever a run ends, and every tick. Jobs edited while a run holds
        the slot accumulate and go together in one run when it frees. Pending jobs that no
        longer need scoring (a scheduled run got there first) are dropped without a launch.
        """
        with self._edited_lock:
            if not self._edited or self.runner.busy():
                return None
            cfg = self._config()
            if cfg is None:
                return None
            # A cron run or hand-run script holds the writer lock: wait for it rather than
            # writing a "skipped" row every tick for as long as it runs.
            if _writer_lock_held(self.db_path):
                return None
            enabled = {s.id for s in cfg.searches
                       if (s.config.get("viability") or {}).get("enabled")}
            ids = sorted(self._edited)
            conn = _connect(self.db_path)
            try:
                marks = ",".join("?" * len(ids))
                rows = conn.execute(
                    f"SELECT DISTINCT job_id, search_id FROM job_search_state "
                    f"WHERE needs_rescored = 1 AND job_id IN ({marks})", ids).fetchall()
            finally:
                conn.close()
            rows = [r for r in rows if r["search_id"] in enabled]
            self._edited.clear()
            if not rows:
                return None
            jobs = sorted({r["job_id"] for r in rows})
            searches = sorted({r["search_id"] for r in rows})
            # One search: name it, so the scorer doesn't start a child for every other search
            # only to find nothing to do in each.
            flags = ["--search", searches[0]] if len(searches) == 1 else []
            for job_id in jobs:
                flags += ["--job-id", job_id]
            noun = "job" if len(jobs) == 1 else "jobs"
            res = self.runner.launch("rescore", "edit", flags=flags,
                                     reason=f"after you edited {len(jobs)} {noun}")
            if res.refused or res.skipped:
                # Lost a race for the slot or the lock: put them back for the next chance.
                self._edited |= set(jobs)
            return res

    # ── leadership ────────────────────────────────────────────────────────────────────
    def take_leadership(self) -> bool:
        """One scheduler per database. A second app instance on the same file (two ports)
        must not schedule too, and must not offer buttons whose slot it doesn't own."""
        path = leader_lock_path(self.db_path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fh = open(path, "a+", encoding="utf-8")
        if not osdeps.try_lock(fh):
            fh.close()
            return False
        fh.seek(0)
        fh.truncate()
        fh.write(str(os.getpid()))
        fh.flush()
        self._leader_fh = fh
        return True

    # ── the loop ──────────────────────────────────────────────────────────────────────
    def start(self) -> bool:
        if self._started:
            return True
        if not self.take_leadership():
            return False
        self._started = True
        try:
            self.runner.adopt_orphans()
        except Exception as exc:
            # It can launch a run, so it can fail like one (an unwritable log, say). That must
            # not cost the loop below: `_started` is already set, so nothing would retry.
            self.last_problem = f"{type(exc).__name__}: {exc}"
        threading.Thread(target=self._loop, daemon=True, name="jobsearch-scheduler").start()
        return True

    def _loop(self) -> None:
        while True:
            try:
                self.tick()
            except Exception as exc:          # never let one bad tick end scheduling
                self.last_problem = f"{type(exc).__name__}: {exc}"
            # Short, fixed sleeps against the wall clock, never one long sleep until the due
            # time: a laptop that sleeps through a due time must notice on waking.
            _time.sleep(TICK_SECONDS)

    def tick(self) -> "Launch | None":
        cfg = self._config()
        if cfg is None:
            return None
        settings = dict(cfg.shared.get("scheduler") or {})
        now = self._now()
        conn = _connect(self.db_path)
        try:
            if not self._cursor_ready:
                # The later of: the last finished fetch, and a fetch adopted at start (which
                # set the cursor before this first tick).
                finished = last_ingest_finished(conn) or (now - _NEVER)
                self.cursor = max(finished, self.cursor) if self.cursor else finished
                self._cursor_ready = True
            paused = is_paused(conn)
        finally:
            conn.close()
        due = next_due(self._watch(cfg), self.cursor,
                       settle=timedelta(minutes=float(settings.get("settle_minutes", 10))),
                       fallback=timedelta(minutes=float(settings.get("fallback_minutes", 60))))
        self.last_due = due
        first, self._ticked = not self._ticked, True
        if paused:
            return None
        if not settings.get("enabled", True) or due.at > now:
            # No fetch due (or cron does them): an edit's re-scoring that couldn't start
            # earlier — a cron run held the lock — gets its turn.
            return self.flush_edited()
        if self.runner.busy():
            return None          # stays due: runs when the slot frees (see the cursor rule)
        # "startup" only for a catch-up found on the very first look; anything later is the
        # schedule doing its job.
        return self.runner.launch("ingest", "startup" if first else "scheduled",
                                  reason=due.reason(), chain=True)


def leader_lock_path(db_path: str) -> str:
    """Beside the writer lock, keyed the same way, so it names the same database."""
    return runlock.lock_path_for(db_path).replace(".lock", ".scheduler.lock")


# ── "Run rescore now": the form → the command line, through a whitelist ──────────────────────

# The status scopes the CLI makes mutually exclusive, as one choice. "default" is no flag:
# the same selection a scheduled run makes.
RESCORE_SCOPES = ("default", "early_stage", "autoskipped", "status", "all")
_SCOPE_FLAG = {"early_stage": "--early-stage", "autoskipped": "--autoskipped", "all": "--all"}
# What each costly switch does, said next to the figure it explains. Keyed by the form field.
RESCORE_WARNINGS = {
    "force": "Re-scores jobs whose score is already current, and bills each one again.",
    "all": "Includes closed, rejected and skipped jobs — ones nobody is going to read.",
    "autoskipped": "Can promote auto-skipped jobs back to New, putting them back in your list.",
    "status:skipped": "Re-judges postings you passed on yourself. It won't un-skip them, but "
                      "it will bill for each.",
}


def rescore_argv(form, search_ids) -> "tuple[list[str], dict, list[str]] | str":
    """The flags for a manual rescore, or a sentence saying what's wrong with the form.

    Returns (flags, selection, warnings): `flags` follow `--config` on the command line,
    `selection` is the same choice as keyword arguments for `rescore_viability.count_selection`
    (so the dialog's count and the run's selection come from one decision), and `warnings`
    are the RESCORE_WARNINGS that apply.

    Every value is checked with the CLI's OWN argparse validators, so the form can't accept
    something the script would then reject, and nothing the browser sent reaches the command
    line except as one of these known flags. An empty form is the scheduled run exactly.
    """
    import argparse
    import rescore_viability as rv

    def get(k):
        v = form.get(k)
        return v.strip() if isinstance(v, str) else v

    flags: list[str] = []
    sel: dict = {}
    warnings: list[str] = []
    search = get("search") or ""
    if search:
        if search not in search_ids:
            return f"There's no search called {search!r}."
        flags += ["--search", search]
    scope = get("scope") or "default"
    if scope not in RESCORE_SCOPES:
        return f"Unknown scope {scope!r}."
    try:
        if scope == "status":
            status = rv.valid_status(get("status") or "")
            flags += ["--status", status]
            sel["status"] = status
            if f"status:{status}" in RESCORE_WARNINGS:
                warnings.append(RESCORE_WARNINGS[f"status:{status}"])
        elif scope != "default":
            flags.append(_SCOPE_FLAG[scope])
            sel[{"early_stage": "early_stage", "autoskipped": "autoskipped",
                 "all": "all_statuses"}[scope]] = True
            if scope in RESCORE_WARNINGS:
                warnings.append(RESCORE_WARNINGS[scope])
        if get("current_viability"):
            v = rv.valid_viability(get("current_viability"))
            flags += ["--current-viability", v]
            sel["current_viability"] = v
        since, days = get("since"), get("previous_days")
        if since and days:
            return "Choose a start date OR a number of days, not both."
        if since:
            flags += ["--since", rv.valid_since_date(since)]
            sel["since"] = since
        if days:
            n = rv.positive_int(str(days))
            flags += ["--previous-days", str(n)]
            sel["previous_days"] = n
    except argparse.ArgumentTypeError as exc:
        return str(exc)
    if get("force") in (True, "1", "on", "true"):
        flags.append("--force")
        sel["force"] = True
        warnings.insert(0, RESCORE_WARNINGS["force"])
    return flags, sel, warnings


# Above either of these, the confirm button says what it spends instead of "OK".
BIG_RESCORE_JOBS = 200
BIG_RESCORE_USD = 5.0
