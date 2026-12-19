"""Build `Jobsearch.app`: a clickable Mac app that opens THIS copy of the repo in its window.

Not an installer. The bundle holds an icon, a name and a short launcher; the code, the `.venv`
and the data stay where they are, so a `git pull` still updates the app. The price is that it
only works on this Mac, and has to be rebuilt if the repo folder moves.

Three things in the bundle aren't obvious:

* **It carries a copy of Python's own app stub.** macOS names a process in the Dock after the
  bundle its executable sits in, and a Homebrew or python.org `python` re-executes itself from
  inside `Python.app`. Run plainly, the Dock would show "Python" and its icon. The stub is 33 KB
  and only loads the real Python library, so a copy inside our bundle is the same interpreter
  under our name.
* **The launcher refreshes that copy at every start.** The stub names its library by exact
  version, which `brew upgrade` then deletes; a stale copy dies before Python starts, with
  nothing on screen.
* **It is signed, ad hoc** (no Apple account involved), and that is what lets a fetch outlive the
  window. When an app quits, macOS ends everything it started unless its background-task service
  can identify the app, and for an unsigned one it can't. So quitting killed the fetch, however
  detached. A launchd job is no way round it: macOS unloads those too. Signed, the app may keep
  working in the background, and the Dock says so until the fetch ends.
"""
import argparse
import os
import plistlib
import shlex
import shutil
import subprocess
import sys
import tempfile

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
NAME = "Jobsearch"
BUNDLE_ID = "local.jobsearch.desktop"
ICON = os.path.join(REPO_ROOT, "lib", "icon.png")


def info_plist() -> dict:
    return {
        "CFBundleName": NAME,
        "CFBundleDisplayName": NAME,
        "CFBundleIdentifier": BUNDLE_ID,
        "CFBundleExecutable": "launch",
        "CFBundleIconFile": "icon",
        "CFBundlePackageType": "APPL",
        "CFBundleShortVersionString": "1.0",
        "CFBundleVersion": "1",
        "NSHighResolutionCapable": True,
        # The executable is a script, from which macOS can't tell the architecture, and it may
        # then offer to install Rosetta.
        "LSArchitecturePriority": ["arm64", "x86_64"],
        "NSAppTransportSecurity": {"NSAllowsLocalNetworking": True},    # http://127.0.0.1
    }


def stub_path(base_prefix: str = sys.base_prefix) -> "str | None":
    """Python's app stub, or None for a build without one (pyenv's and uv's, usually)."""
    path = os.path.join(base_prefix, "Resources", "Python.app", "Contents", "MacOS", "Python")
    return path if os.path.isfile(path) else None


def launcher_script(repo: str, stub: "str | None") -> str:
    """The bundle's executable. Every path goes through `shlex.quote`: this repo's own folder
    has spaces in it, and a folder name is not ours to choose."""
    return f"""#!/bin/bash
# Written by tools/make_mac_app.sh. Run that again instead of editing this.
REPO={shlex.quote(repo)}
STUB={shlex.quote(stub or "")}
HERE="$(cd "$(dirname "$0")" && pwd)"
VENV_PYTHON="$REPO/.venv/bin/python3"

if [ ! -x "$VENV_PYTHON" ] || [ ! -f "$REPO/lib/desktop.py" ]; then
    osascript -e 'on run argv' \\
        -e 'display dialog (item 1 of argv) with title "{NAME}" buttons {{"OK"}} default button 1 with icon stop' \\
        -e 'end run' \\
        "Can't find the app's files in $REPO. If you moved that folder, run tools/make_mac_app.sh in its new place." >/dev/null
    exit 1
fi
cd "$REPO" || exit 1

# No terminal to print to: keep this run's output here, and have desktop.py show a failure to
# start in a dialog.
mkdir -p "$HOME/Library/Logs"
exec >"$HOME/Library/Logs/{NAME}.log" 2>&1
export JOBSEARCH_NO_TERMINAL=1 PYTHONUTF8=1

# A Python upgrade replaces the library our copy of the stub loads, so take the new stub.
# Compared with the untouched copy, because signing changes the one that runs.
if [ -f "$STUB" ] && ! cmp -s "$STUB" "$HERE/../Resources/stub"; then
    cp "$STUB" "$HERE/{NAME}.new" && mv -f "$HERE/{NAME}.new" "$HERE/{NAME}" &&
        cp "$STUB" "$HERE/../Resources/stub"
    # The change broke the app's signature, without which quitting would kill a fetch.
    codesign --force -s - "$HERE/{NAME}" && codesign --force -s - "$HERE/../.." ||
        echo "Couldn't sign the app: quitting it will stop a fetch that's under way."
fi
if [ -f "$STUB" ] && [ -x "$HERE/{NAME}" ]; then
    # How Python's own launcher says which virtual environment it was started from.
    export __PYVENV_LAUNCHER__="$VENV_PYTHON"
    exec "$HERE/{NAME}" lib/desktop.py
fi
exec "$VENV_PYTHON" lib/desktop.py          # works the same; the Dock calls it Python
"""


def make_icns(png: str, dest: str) -> None:
    with tempfile.TemporaryDirectory(suffix=".iconset") as iconset:
        for size in (16, 32, 128, 256, 512):
            for scale, suffix in ((1, ""), (2, "@2x")):
                px = str(size * scale)
                subprocess.run(["sips", "-z", px, px, png, "--out",
                                os.path.join(iconset, f"icon_{size}x{size}{suffix}.png")],
                               check=True, capture_output=True)
        subprocess.run(["iconutil", "-c", "icns", iconset, "-o", dest],
                       check=True, capture_output=True)


def sign(app: str) -> None:
    """Ad hoc, inside out: the outer signature covers the inner one."""
    if sys.platform != "darwin":
        return                                   # only the tests build a bundle elsewhere
    stub = os.path.join(app, "Contents", "MacOS", NAME)
    for path in ([stub] if os.path.exists(stub) else []) + [app]:
        subprocess.run(["codesign", "--force", "-s", "-", path], check=True, capture_output=True)


def is_ours(app: str) -> bool:
    try:
        with open(os.path.join(app, "Contents", "Info.plist"), "rb") as fh:
            return plistlib.load(fh).get("CFBundleIdentifier") == BUNDLE_ID
    except (OSError, plistlib.InvalidFileException):
        return False


def build(dest_dir: str, *, repo: str = REPO_ROOT, stub: "str | None" = None,
          icns=make_icns) -> str:
    """Write the bundle into `dest_dir`, replacing one we made before. Returns its path."""
    app = os.path.join(dest_dir, NAME + ".app")
    if os.path.lexists(app) and (os.path.islink(app) or not is_ours(app)):
        raise FileExistsError(f"{app} already exists and isn't one this tool made. "
                              "Move it, or choose another folder with --dest.")
    os.makedirs(dest_dir, exist_ok=True)
    # Built beside its destination and then swapped in, so a failure leaves the old one working.
    with tempfile.TemporaryDirectory(prefix=".jobsearch-app-", dir=dest_dir) as work:
        new = os.path.join(work, "new.app")
        macos = os.path.join(new, "Contents", "MacOS")
        resources = os.path.join(new, "Contents", "Resources")
        os.makedirs(macos)
        os.makedirs(resources)
        with open(os.path.join(new, "Contents", "Info.plist"), "wb") as fh:
            plistlib.dump(info_plist(), fh)
        launch = os.path.join(macos, "launch")
        with open(launch, "w", encoding="utf-8") as fh:
            fh.write(launcher_script(repo, stub))
        os.chmod(launch, 0o755)
        if stub:
            shutil.copy(stub, os.path.join(macos, NAME))
            shutil.copy(stub, os.path.join(resources, "stub"))     # what the launcher compares
        icns(ICON, os.path.join(resources, "icon.icns"))
        sign(new)                                # last: it covers everything above
        if os.path.lexists(app):
            os.rename(app, os.path.join(work, "old.app"))      # goes with the work folder
        os.rename(new, app)
    return app


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Build a clickable Jobsearch.app for this Mac.")
    ap.add_argument("--dest", default=os.path.expanduser("~/Applications"),
                    help="folder to put it in (default: ~/Applications)")
    args = ap.parse_args(argv)
    if sys.platform != "darwin":
        print("This builds a Mac app, so it only runs on macOS.", file=sys.stderr)
        return 1
    try:
        import webview  # noqa: F401
    except ImportError:
        print("The app window needs one more package first:\n"
              "  .venv/bin/pip install -r requirements-desktop.txt", file=sys.stderr)
        return 1
    stub = stub_path()
    try:
        app = build(os.path.abspath(os.path.expanduser(args.dest)), stub=stub)
    except FileExistsError as exc:
        print(exc, file=sys.stderr)
        return 1
    print(f"Built {app}\nOpen it from Finder or Spotlight. To keep it in the Dock, drag it there.")
    if not stub:
        print("This Python has no app stub, so the Dock will call the running app Python.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
