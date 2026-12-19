"""Regression guards for the single-writer lock, one per half of the lock's identity.

Both halves have failed in production, the same way: two runs of the same code computed
different lock paths, so flock never contended and they wrote jobs.db concurrently.

The FILENAME half keyed on os.path.abspath, which does NOT resolve symlinks — this repo
is reachable both directly and via a ~/src symlink into a Dropbox folder, so a run
launched via the symlink and one via the real path took different locks, both entered
ingest's "new job" branch for the same posting, and one crashed on the jobs.job_id
UNIQUE constraint. realpath collapses them.

The DIRECTORY half used tempfile.gettempdir(), which on macOS answers from the
environment: /var/folders/…/T in a login shell (TMPDIR set), /tmp under cron (unset).
A hand-started ingest and the hourly cron ingest were observed running at the same time
against one DB for exactly this reason. Anchoring on HOME, which cron and a login shell
agree on, is what fixes it — hence test_lock_path_ignores_tmpdir, the one test the old
suite could not have had, since it asserted the opposite.
"""
import os
import subprocess
import sys

import pytest

from fixtures.home import set_home

import runlock


def test_symlink_and_target_share_one_lock(tmp_path):
    real = tmp_path / "real" / "jobs.db"
    real.parent.mkdir()
    real.write_text("")                       # realpath requires the target to exist to resolve
    link_dir = tmp_path / "link"
    os.symlink(real.parent, link_dir)         # ~/src-style symlink to the containing dir
    via_link = link_dir / "jobs.db"

    assert os.path.abspath(via_link) != os.path.abspath(real)      # the bug's precondition
    assert runlock.lock_path_for(str(via_link)) == runlock.lock_path_for(str(real))


def test_distinct_databases_get_distinct_locks(tmp_path):
    a = tmp_path / "a.db"; a.write_text("")
    b = tmp_path / "b.db"; b.write_text("")
    assert runlock.lock_path_for(str(a)) != runlock.lock_path_for(str(b))


def test_lock_path_ignores_tmpdir(tmp_path, monkeypatch):
    """THE bug: a shell sets TMPDIR, cron does not, so the lock must not consult it."""
    db = tmp_path / "jobs.db"; db.write_text("")

    # The dir must really exist: tempfile.gettempdir() probes its candidates for
    # writability and silently falls back to /tmp, so pointing TMPDIR at a missing
    # directory would make even the OLD implementation agree across the two calls and
    # this test pass vacuously.
    shell_tmp = tmp_path / "shell-tmp"; shell_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(shell_tmp))
    with_tmpdir = runlock.lock_path_for(str(db))
    monkeypatch.delenv("TMPDIR")                   # what cron sees
    without_tmpdir = runlock.lock_path_for(str(db))

    assert with_tmpdir == without_tmpdir
    # Belt and braces: not merely equal, but nowhere near either temp dir. An
    # implementation that read TMPDIR *and* happened to normalize it would pass above.
    assert "shell-tmp" not in with_tmpdir
    assert not with_tmpdir.startswith("/tmp/")
    assert not with_tmpdir.startswith("/var/folders/")


def test_lock_path_is_under_home_and_stable(tmp_path, monkeypatch):
    set_home(monkeypatch, tmp_path)
    db = tmp_path / "jobs.db"; db.write_text("")
    lp = runlock.lock_path_for(str(db))
    assert lp.startswith(runlock.lock_dir())
    assert runlock.lock_dir().startswith(str(tmp_path))
    assert lp == runlock.lock_path_for(str(db))     # deterministic


def test_lock_path_for_creates_nothing(tmp_path, monkeypatch):
    """Callers use it to *ask* about the path (reprice's diagnostics do); mkdir is
    acquire_run_lock's job, so a read-only question must not touch the filesystem."""
    set_home(monkeypatch, tmp_path / "home")
    db = tmp_path / "jobs.db"; db.write_text("")
    runlock.lock_path_for(str(db))
    assert not (tmp_path / "home").exists()


def test_acquire_creates_the_lock_dir_on_a_cold_cache(tmp_path, monkeypatch):
    """~/.cache/jobsearch may not exist — first ever run, or a cleaned cache. Without
    the makedirs this raises FileNotFoundError instead of serializing anything."""
    set_home(monkeypatch, tmp_path / "home")
    db = tmp_path / "jobs.db"; db.write_text("")
    assert not os.path.exists(runlock.lock_dir())

    fh = runlock.acquire_run_lock(str(db), label="test")
    try:
        assert os.path.exists(runlock.lock_path_for(str(db)))
    finally:
        fh.close()


def test_second_holder_in_a_differently_TMPDIRd_process_is_refused(tmp_path):
    """End-to-end proof, across real processes, that the fix serializes cron vs shell.

    Child A runs with TMPDIR set (a login shell); child B with it unset (cron). Under
    the old tempfile.gettempdir() implementation B would sail past A's lock; it must
    now hit flock and exit(0) with the skip notice.
    """
    db = tmp_path / "jobs.db"; db.write_text("")
    home = tmp_path / "home"
    shell_tmp = tmp_path / "shell-tmp"; shell_tmp.mkdir()   # must exist — see above
    holder = tmp_path / "holder.py"
    holder.write_text(
        "import sys, runlock\n"
        "fh = runlock.acquire_run_lock(sys.argv[1], label='holder')\n"
        "print('HELD', flush=True)\n"
        "sys.stdin.readline()\n"                   # hold the lock until we say stop
    )
    contender = tmp_path / "contender.py"
    contender.write_text(
        "import sys, runlock\n"
        "runlock.acquire_run_lock(sys.argv[1], label='contender')\n"
        "print('ACQUIRED')\n"
    )

    env = dict(os.environ, HOME=str(home),
               PYTHONPATH=os.path.dirname(os.path.abspath(runlock.__file__)))
    shell_env = dict(env, TMPDIR=str(shell_tmp))
    cron_env = {k: v for k, v in env.items() if k != "TMPDIR"}

    a = subprocess.Popen([sys.executable, str(holder), str(db)], env=shell_env,
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert a.stdout.readline().strip() == "HELD"
        b = subprocess.run([sys.executable, str(contender), str(db)], env=cron_env,
                           capture_output=True, text=True, timeout=30)
        assert b.returncode == 0                   # a deliberate skip is not a failure
        assert "ACQUIRED" not in b.stdout
        assert "skipping this contender" in b.stdout
    finally:
        a.stdin.write("\n"); a.stdin.close()
        a.wait(timeout=30)


@pytest.mark.parametrize("module", ["ingest", "rescore_viability", "reprice"])
def test_every_writer_still_takes_the_lock(module):
    """The lock is only as good as its adoption; a new writer path that skips it
    reintroduces the collision with no symptom until two runs overlap."""
    import importlib
    mod = importlib.import_module(module)
    src = open(mod.__file__).read()
    assert "acquire_run_lock" in src, f"{module} no longer takes the writer lock"
