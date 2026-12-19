"""The clickable Mac app: the bundle tools/make_mac_app.py writes, the launcher inside it, and
what a failed start shows when there's no terminal. Nothing here opens a window or a dialog."""
import os
import plistlib
import subprocess
import sys

import pytest

import desktop
import make_mac_app as mk

posix = pytest.mark.skipif(os.name == "nt", reason="the launcher is a bash script in a Mac bundle")


def no_icon(png, dest):
    with open(dest, "wb") as fh:
        fh.write(b"icns")


def executable(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)
    return path


@pytest.fixture
def repo(tmp_path):
    """A stand-in repo whose folder name needs quoting, with a "Python" that says how it ran."""
    r = tmp_path / "it's a $HOME repo"
    (r / "lib").mkdir(parents=True)
    (r / "lib" / "desktop.py").write_text("")
    executable(r / ".venv" / "bin" / "python3", '#!/bin/bash\necho "venv python: $@ in $PWD"\n')
    return r


def launch(app, tmp_path):
    """Run the bundle's launcher. Returns (process, its log, what it asked osascript to show)."""
    home, said = tmp_path / "home", tmp_path / "said"
    home.mkdir(exist_ok=True)
    executable(tmp_path / "bin" / "osascript", f'#!/bin/bash\nprintf "%s" "${{@: -1}}" > "{said}"\n')
    done = subprocess.run([os.path.join(app, "Contents", "MacOS", "launch")], text=True,
                          env={"HOME": str(home), "PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin"})
    log = home / "Library" / "Logs" / "Jobsearch.log"
    return done, log.read_text() if log.exists() else "", said.read_text() if said.exists() else ""


STUB = '#!/bin/bash\necho "stub $(basename "$0"): $@ in $PWD venv=$__PYVENV_LAUNCHER__ $JOBSEARCH_NO_TERMINAL"\n'


@posix
def test_the_app_runs_the_repo_under_its_own_name(repo, tmp_path):
    stub = executable(tmp_path / "Python", STUB)
    app = mk.build(str(tmp_path / "apps"), repo=str(repo), stub=str(stub), icns=no_icon)
    done, log, _ = launch(app, tmp_path)
    assert done.returncode == 0
    assert log.strip() == (f"stub Jobsearch: lib/desktop.py in {repo} "
                           f"venv={repo}/.venv/bin/python3 1")


@posix
def test_a_python_upgrade_is_picked_up_at_the_next_start(repo, tmp_path):
    """The copied stub names a library the upgrade deletes, so the old copy can't run at all."""
    stub = executable(tmp_path / "Python", "#!/bin/bash\nexit 9\n")
    app = mk.build(str(tmp_path / "apps"), repo=str(repo), stub=str(stub), icns=no_icon)
    executable(stub, STUB)
    done, log, _ = launch(app, tmp_path)
    assert done.returncode == 0 and log.splitlines()[-1].startswith("stub Jobsearch:")


def signature_problem(app):
    done = subprocess.run(["codesign", "--verify", "--strict", app], capture_output=True, text=True)
    return done.stderr if done.returncode else None


@pytest.mark.skipif(sys.platform != "darwin", reason="codesign is macOS's")
def test_the_app_is_signed_and_stays_so_after_a_python_upgrade(repo, tmp_path):
    """Quitting an UNSIGNED app makes macOS kill the fetch it left running: the background-task
    service can't identify it, so the answer to "may it?" is no. Seen live, mid-fetch."""
    stub = executable(tmp_path / "Python", "#!/bin/bash\nexit 9\n")
    app = mk.build(str(tmp_path / "apps"), repo=str(repo), stub=str(stub), icns=no_icon)
    assert signature_problem(app) is None
    executable(stub, STUB)
    launch(app, tmp_path)
    assert signature_problem(app) is None


@posix
def test_an_ordinary_start_changes_nothing_in_the_app(repo, tmp_path):
    """Signing alters the copy that runs, so comparing THAT with Python's would re-copy and
    re-sign at every start."""
    stub = executable(tmp_path / "Python", STUB)
    app = mk.build(str(tmp_path / "apps"), repo=str(repo), stub=str(stub), icns=no_icon)
    ours = os.path.join(app, "Contents", "MacOS", "Jobsearch")
    before = os.stat(ours).st_ino
    launch(app, tmp_path)
    assert os.stat(ours).st_ino == before


@posix
def test_a_python_without_a_stub_still_opens_the_app(repo, tmp_path):
    app = mk.build(str(tmp_path / "apps"), repo=str(repo), stub=None, icns=no_icon)
    _, log, _ = launch(app, tmp_path)
    assert log.strip() == f"venv python: lib/desktop.py in {repo}"


@posix
def test_a_moved_repo_says_so_instead_of_doing_nothing(repo, tmp_path):
    app = mk.build(str(tmp_path / "apps"), repo=str(repo), icns=no_icon)
    repo.rename(tmp_path / "elsewhere")
    done, _, said = launch(app, tmp_path)
    assert done.returncode == 1
    assert str(repo) in said and "make_mac_app.sh" in said


def test_the_plist_names_what_the_bundle_contains(repo, tmp_path):
    stub = executable(tmp_path / "Python", STUB)
    app = mk.build(str(tmp_path / "apps"), repo=str(repo), stub=str(stub), icns=no_icon)
    contents = os.path.join(app, "Contents")
    with open(os.path.join(contents, "Info.plist"), "rb") as fh:
        info = plistlib.load(fh)
    assert os.path.isfile(os.path.join(contents, "MacOS", info["CFBundleExecutable"]))
    assert os.path.isfile(os.path.join(contents, "Resources", info["CFBundleIconFile"] + ".icns"))
    assert os.path.isfile(mk.ICON)


def test_rebuilding_replaces_our_own_app_and_leaves_nothing_behind(repo, tmp_path):
    apps = tmp_path / "apps"
    first = mk.build(str(apps), repo="/old/place", icns=no_icon)
    assert mk.build(str(apps), repo=str(repo), icns=no_icon) == first
    with open(os.path.join(first, "Contents", "MacOS", "launch"), encoding="utf-8") as fh:
        assert "/old/place" not in fh.read()
    assert os.listdir(apps) == ["Jobsearch.app"]


def test_somebody_elses_app_by_that_name_is_never_replaced(tmp_path):
    theirs = tmp_path / "Jobsearch.app" / "Contents"
    theirs.mkdir(parents=True)
    (theirs / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": "com.other"}))
    with pytest.raises(FileExistsError):
        mk.build(str(tmp_path), icns=no_icon)
    assert mk.is_ours(str(tmp_path / "Jobsearch.app")) is False


def test_a_failed_rebuild_keeps_the_working_app(repo, tmp_path):
    app = mk.build(str(tmp_path), repo=str(repo), icns=no_icon)

    def broken(png, dest):
        raise OSError("no iconutil")
    with pytest.raises(OSError):
        mk.build(str(tmp_path), repo=str(repo), icns=broken)
    assert mk.is_ours(app)


# ── a start that fails with no terminal ───────────────────────────────────────────────────
def shown(run):
    said = []
    code = desktop.run_without_terminal(run, said.append)
    return code, said


def test_a_start_that_fails_shows_what_it_printed():
    def busy():
        print("Port 5002 is already in use.", file=sys.stderr)
        return 1
    assert shown(busy) == (1, ["Port 5002 is already in use."])


def test_a_config_with_a_mistake_shows_the_explanation():
    """app.py refuses a broken config at import, with sys.exit("Cannot start: …")."""
    def bad():
        sys.exit("Cannot start: no [[searches]]")
    assert shown(bad) == (1, ["Cannot start: no [[searches]]"])


def test_a_crash_is_one_line_in_the_dialog_and_whole_in_the_log(capsys):
    def crash():
        raise RuntimeError("boom")
    assert shown(crash) == (1, ["RuntimeError: boom"])
    assert "Traceback" in capsys.readouterr().err


def test_an_ordinary_quit_shows_nothing():
    def fine():
        print("some library warning", file=sys.stderr)
        return 0
    assert shown(fine) == (0, [])
    assert shown(lambda: sys.exit(0)) == (0, [])


def test_a_silent_failure_still_says_where_to_look():
    code, said = shown(lambda: 1)
    assert code == 1 and "Jobsearch.log" in said[0]


def test_stderr_is_put_back(capsys):
    before = sys.stderr
    shown(lambda: 1)
    assert sys.stderr is before
