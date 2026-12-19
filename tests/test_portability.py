"""Rules that keep the app portable to Windows — checked here, on whatever OS runs the suite.

Nobody working on this has a Windows machine, and the Windows CI job only runs after a push.
So the rules that CAN be checked without Windows are checked on every run, everywhere: a new
file open without an encoding fails on macOS today, rather than surviving until it meets a
job title the Windows console code page can't encode.
"""
import ast
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
# The application and its tools. Tests are exempt: the Windows CI job runs them in UTF-8 mode
# (PYTHONUTF8=1), as the `.cmd` launchers run the app — and checking ~300 test fixtures'
# write_text() calls would be churn that guards nothing a user runs.
_SOURCES = sorted([*(_REPO / "lib").glob("*.py"), *(_REPO / "tools").glob("*.py")])


def _text_io_without_encoding(path: Path) -> "list[str]":
    """Every `open(...)` / `.open(...)` / `.read_text(...)` / `.write_text(...)` in `path` that
    opens a file in TEXT mode without saying `encoding=`.

    Binary mode is exempt (no encoding applies). `os.open`, `urllib`'s `opener.open(req)` and
    `webbrowser.open` aren't file opens, so an attribute call named `open` only counts when it
    looks like one: a mode string or nothing at all after the target. Conservative on purpose —
    a missed case costs a Windows bug later, a false alarm costs one keyword argument now.
    """
    found = []
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        kw = {k.arg for k in node.keywords}
        if "encoding" in kw:
            continue
        if isinstance(f, ast.Name) and f.id == "open":
            mode_pos = 1
        elif isinstance(f, ast.Attribute) and f.attr in ("read_text", "write_text"):
            # write_text(data, encoding) / read_text(encoding): positional encoding counts.
            if len(node.args) >= (2 if f.attr == "write_text" else 1):
                continue
            found.append(f"{path.name}:{node.lineno}")
            continue
        elif (isinstance(f, ast.Attribute) and f.attr == "open"
              and isinstance(f.value, ast.Name) and f.value.id not in ("os", "webbrowser")):
            mode_pos = 0                              # Path.open(mode)
            if node.args and not isinstance(node.args[0], ast.Constant):
                continue                              # opener.open(request) — not a file
        else:
            continue
        mode = None
        if len(node.args) > mode_pos and isinstance(node.args[mode_pos], ast.Constant):
            mode = node.args[mode_pos].value
        for k in node.keywords:
            if k.arg == "mode" and isinstance(k.value, ast.Constant):
                mode = k.value.value
        if isinstance(mode, str) and "b" in mode:
            continue
        found.append(f"{path.name}:{node.lineno}")
    return found


def test_the_app_never_opens_a_text_file_without_saying_utf_8():
    """Without `encoding=`, Python uses the locale's: UTF-8 on macOS and Linux, cp1252 on
    Windows. So a file the app writes with an em-dash or an accented employer name reads back
    differently there — or fails to write at all. Python 3.15 makes UTF-8 the default; until
    the floor reaches it, say it."""
    offenders = [hit for p in _SOURCES for hit in _text_io_without_encoding(p)]
    assert not offenders, ("text file I/O without encoding= (add encoding=\"utf-8\"): "
                           + ", ".join(offenders))


def test_the_check_actually_finds_one(tmp_path):
    """The scanner itself, against known shapes — a checker that finds nothing proves nothing."""
    src = tmp_path / "sample.py"
    src.write_text(
        'open(p)\n'                                   # 1: flagged
        'open(p, "w")\n'                              # 2: flagged
        'open(p, "rb")\n'                             # binary: fine
        'open(p, encoding="utf-8")\n'                 # fine
        'Path(p).read_text()\n'                       # 5: flagged
        'Path(p).read_text("utf-8")\n'                # positional encoding: fine
        'Path(p).write_text(s)\n'                     # 7: flagged
        'Path(p).write_text(s, encoding="utf-8")\n'   # fine
        'os.open(p, 0)\n'                             # not a file object: fine
        'opener.open(req, timeout=5)\n',              # urllib: fine
        encoding="utf-8")
    assert _text_io_without_encoding(src) == ["sample.py:1", "sample.py:2", "sample.py:5",
                                              "sample.py:7"]


# ── osdeps.replace / move: a Windows sharing violation is waited out, nothing else is ─────
import os

import osdeps


def _flaky(fail_times, exc=PermissionError):
    calls = []
    def fn(*args):
        calls.append(args)
        if len(calls) <= fail_times:
            raise exc("in use by another process")
        return "done"
    return fn, calls


def test_a_momentary_sharing_violation_is_retried(monkeypatch):
    """What Windows does while the app or an antivirus scanner briefly has the file open."""
    monkeypatch.setattr(osdeps, "_RETRY_SHARING_VIOLATIONS", True)
    monkeypatch.setattr(osdeps.time, "sleep", lambda s: None)
    fn, calls = _flaky(2)
    assert osdeps._retrying(fn, "a", "b") == "done" and len(calls) == 3


def test_a_violation_that_does_not_clear_is_still_reported(monkeypatch):
    monkeypatch.setattr(osdeps, "_RETRY_SHARING_VIOLATIONS", True)
    monkeypatch.setattr(osdeps.time, "sleep", lambda s: None)
    fn, calls = _flaky(99)
    with pytest.raises(PermissionError):
        osdeps._retrying(fn)
    assert len(calls) == len(osdeps._RETRY_DELAYS) + 1


def test_off_windows_a_permission_error_is_real_and_reported_at_once(monkeypatch):
    monkeypatch.setattr(osdeps, "_RETRY_SHARING_VIOLATIONS", False)
    fn, calls = _flaky(1)
    with pytest.raises(PermissionError):
        osdeps._retrying(fn)
    assert len(calls) == 1


def test_only_permission_errors_are_retried(monkeypatch):
    monkeypatch.setattr(osdeps, "_RETRY_SHARING_VIOLATIONS", True)
    fn, calls = _flaky(1, FileNotFoundError)
    with pytest.raises(FileNotFoundError):
        osdeps._retrying(fn)
    assert len(calls) == 1


def test_replace_still_replaces(tmp_path):
    (tmp_path / "a").write_text("new", encoding="utf-8")
    (tmp_path / "b").write_text("old", encoding="utf-8")
    osdeps.replace(tmp_path / "a", tmp_path / "b")
    assert (tmp_path / "b").read_text(encoding="utf-8") == "new" and not (tmp_path / "a").exists()


def test_the_retry_is_on_exactly_where_it_should_be():
    assert osdeps._RETRY_SHARING_VIOLATIONS == (os.name == "nt")


def test_config_writes_go_through_the_retrying_replace(tmp_path, monkeypatch):
    """The point of the module is that callers USE it: a config save is the commonest write."""
    import config
    seen = []
    monkeypatch.setattr(osdeps, "replace", lambda s, d: (seen.append(d), os.replace(s, d)))
    p = tmp_path / "config.toml"
    p.write_text("a = 1\n", encoding="utf-8")
    assert config.write_config_atomically(p, "a = 2\n") is None
    assert seen == [p] and p.read_text(encoding="utf-8") == "a = 2\n"


# ── the run lock's identity on a case-insensitive filesystem ────────────────────────────────
def test_the_lock_key_ignores_case_where_the_filesystem_does(monkeypatch, tmp_path):
    """Windows: `C:\\Users\\…` and `c:\\users\\…` are one file. Without normcase they'd be two
    lock keys, two lock files, no contention — the lock-identity failure CLAUDE.md records
    twice already. Simulated here by giving normcase Windows' behaviour."""
    import runlock
    monkeypatch.setattr(os.path, "normcase", lambda p: p.lower())
    assert (runlock.lock_path_for(str(tmp_path / "Jobs.DB"))
            == runlock.lock_path_for(str(tmp_path / "jobs.db")))


def test_on_posix_the_lock_key_is_what_it_always_was(tmp_path):
    """normcase is the identity off Windows, so no running install's lock file is renamed by
    upgrading — which would let an old cron ingest and the new app run at once."""
    import hashlib
    import runlock
    db = str(tmp_path / "jobs.db")
    if os.name != "nt":
        old_key = hashlib.sha256(os.path.realpath(db).encode()).hexdigest()[:16]
        assert runlock.lock_path_for(db).endswith(f"jobsearch-{old_key}.lock")


# ── search ids that would be device names on Windows ────────────────────────────────────────
@pytest.mark.parametrize("sid", ["con", "NUL", "aux", "prn", "com1", "LPT9"])
def test_a_windows_device_name_is_refused_as_a_search_id(sid):
    import config
    assert "Windows reserves" in config.validate_new_search_id(sid, set())


@pytest.mark.parametrize("sid", ["console", "com", "com10", "nullable", "aux_tpm"])
def test_names_that_merely_resemble_one_are_fine(sid):
    import config
    assert config.validate_new_search_id(sid, set()) is None


# ── osdeps: locks and processes. psutil is the same library on every OS, so most of this runs
# for real on macOS; the msvcrt lock and the Windows spawn flags are proven by the CI job. ──
import subprocess
import sys
import time
import textwrap

_HOLD = textwrap.dedent("""
    import sys, time
    sys.path.insert(0, {lib!r})
    import osdeps
    fh = open({path!r}, "a+", encoding="utf-8")
    print("got" if osdeps.try_lock(fh) else "busy", flush=True)
    time.sleep(30)
""")


def _holder(path):
    lib = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lib")
    return subprocess.Popen([sys.executable, "-c", _HOLD.format(lib=lib, path=str(path))],
                            stdout=subprocess.PIPE, text=True)


def test_a_lock_held_by_another_process_is_refused_then_freed_when_it_dies(tmp_path):
    """The property the run lock and the leader lock rest on: exclusive across PROCESSES, and
    released by the holder's death — no stale lock file to clean up after a crash."""
    path = tmp_path / "x.lock"
    p = _holder(path)
    try:
        assert p.stdout.readline().strip() == "got"
        with open(path, "a+", encoding="utf-8") as fh:
            assert osdeps.try_lock(fh) is False
    finally:
        p.kill()
        p.wait()
    with open(path, "a+", encoding="utf-8") as fh:
        assert osdeps.try_lock(fh) is True


def test_the_locked_file_stays_readable_by_others(tmp_path):
    """Windows locks are mandatory: locking byte 0 would hide the leader pid written there."""
    path = tmp_path / "leader.lock"
    with open(path, "a+", encoding="utf-8") as fh:
        assert osdeps.try_lock(fh)
        fh.seek(0); fh.truncate(); fh.write("4242"); fh.flush()
        assert open(path, encoding="utf-8").read() == "4242"


def test_a_living_process_is_alive_and_a_reaped_one_is_not():
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        assert osdeps.pid_alive(p.pid)
        assert osdeps.pid_alive(p.pid, osdeps.process_created(p.pid))
    finally:
        p.kill()
        p.wait()
    assert not osdeps.pid_alive(p.pid)
    assert not osdeps.pid_alive(None)


def test_a_recycled_pid_is_not_mistaken_for_the_run(monkeypatch):
    """Same number, different start time: a different process. Windows reuses pids readily."""
    me = os.getpid()
    born = osdeps.process_created(me)
    assert osdeps.pid_alive(me, born)
    assert not osdeps.pid_alive(me, born - 3600)


@pytest.mark.skipif(os.name == "nt", reason="zombies are a POSIX state")
def test_an_unreaped_exited_child_counts_as_dead():
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    deadline = time.time() + 10
    while osdeps.pid_alive(p.pid) and time.time() < deadline:
        time.sleep(0.05)
    assert not osdeps.pid_alive(p.pid)             # not yet wait()ed: still a zombie
    p.wait()


def test_stopping_a_tree_takes_its_children_too():
    """Stop must end the SCRIPT, not just the wrapper above it — or the fetch carries on."""
    code = ("import subprocess, sys, time;"
            "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']);"
            "print(c.pid, flush=True); time.sleep(30)")
    p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True,
                         **osdeps.detached_spawn_kwargs())
    child = int(p.stdout.readline())
    osdeps._terminate_tree(p.pid)
    p.wait(timeout=10)
    deadline = time.time() + 10
    while osdeps.pid_alive(child) and time.time() < deadline:
        time.sleep(0.05)
    assert not osdeps.pid_alive(child)
    with pytest.raises(ProcessLookupError):
        osdeps._terminate_tree(p.pid)


def test_stop_tree_reports_a_run_that_has_already_gone():
    p = subprocess.Popen([sys.executable, "-c", "pass"], **osdeps.detached_spawn_kwargs())
    p.wait()
    with pytest.raises(ProcessLookupError):
        osdeps.stop_tree(p.pid)


def test_a_detached_run_outlives_the_process_that_launched_it(tmp_path):
    """The reloader replaces the app on every save; a fetch it launched must keep going."""
    lib = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lib")
    launcher = (f"import subprocess, sys; sys.path.insert(0, {lib!r}); import osdeps;"
                "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'],"
                " stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,"
                " **osdeps.detached_spawn_kwargs()); print(c.pid, flush=True)")
    # (the grandchild's stdio goes nowhere: inheriting our pipe would keep `run` waiting on it)
    out = subprocess.run([sys.executable, "-c", launcher], capture_output=True, text=True,
                         timeout=30)
    grandchild = int(out.stdout)
    try:
        time.sleep(0.3)
        assert osdeps.pid_alive(grandchild)
    finally:
        try:
            osdeps._terminate_tree(grandchild)
        except ProcessLookupError:
            pass


def test_the_detach_arguments_match_the_platform():
    kw = osdeps.detached_spawn_kwargs()
    if os.name == "nt":
        assert kw["creationflags"] & subprocess.CREATE_NEW_PROCESS_GROUP
        assert kw["creationflags"] & subprocess.DETACHED_PROCESS
    else:
        assert kw == {"start_new_session": True}


# ── strftime: `%-d`, `%-m`, `%-I` (unpadded) are glibc/BSD extensions. Windows' strftime raises
# "Invalid format string" on them — found by CI in the weekly report and the Apify tab. ──────
import re

_UNPADDED = re.compile(r"(?<!\d)%-[a-zA-Z]")      # not "100%-stacked" in prose


def test_no_unpadded_strftime_directives_in_the_app():
    offenders = []
    for root in ("lib", "tools"):
        for dirpath, _, names in os.walk(os.path.join(_REPO, root)):
            for n in names:
                if n.endswith((".py", ".html")):
                    path = os.path.join(dirpath, n)
                    with open(path, encoding="utf-8") as fh:
                        for i, line in enumerate(fh, 1):
                            code = line.split("#", 1)[0] if n.endswith(".py") else line
                            if _UNPADDED.search(code):
                                offenders.append(f"{os.path.relpath(path, _REPO)}:{i}")
    assert not offenders, "Windows can't format these: " + ", ".join(offenders)


# ── Entry points: every root .sh has a .cmd twin, and the twin runs the same thing ─────────
def test_every_entry_point_has_a_windows_twin():
    """A launcher added for macOS and forgotten for Windows is a command the README can't name.
    CI runs each twin on a Windows runner; this only checks that one exists and points at the
    same script, which is the part a mac can check."""
    for sh in sorted(_REPO.glob("*.sh")):
        if sh.name == "standup_test.sh":                  # a developer's own, untracked
            continue
        cmd = sh.with_suffix(".cmd")
        assert cmd.exists(), f"{sh.name} has no {cmd.name}"
        target = re.search(r"(lib/\w+\.py|flask --app app|pytest tests)", sh.read_text())
        assert target, sh.name
        assert target.group(1).replace("/", "\\") in cmd.read_text(encoding="utf-8"), cmd.name


def test_the_cmd_twins_are_crlf_in_the_working_tree():
    """cmd.exe misparses labels and blocks in an LF batch file. .gitattributes asks for CRLF;
    this is the check that the files really are."""
    for cmd in _REPO.glob("*.cmd"):
        data = cmd.read_bytes()
        assert data.count(b"\n") == data.count(b"\r\n"), cmd.name
