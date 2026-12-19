"""Point the home directory somewhere else for one test, on every OS.

`os.path.expanduser("~")` reads HOME on POSIX but USERPROFILE on Windows, so a test that
sets HOME alone to keep the run lock out of `~/.cache/jobsearch` is hermetic on a Mac and
writes into the real profile on Windows. CI found exactly that.
"""


def set_home(monkeypatch, path) -> None:
    monkeypatch.setenv("HOME", str(path))
    monkeypatch.setenv("USERPROFILE", str(path))
