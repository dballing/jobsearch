"""The app in its own window, with no separate browser (`run_desktop.sh` / `.cmd`).

The same Flask app `run_app.sh` serves, on a background thread of this process, shown in a
native window whose web engine the OS already has: WebKit on macOS, Edge's WebView2 on
Windows, GTK/Qt WebKit on Linux (via pywebview). Nothing about the app or its pages changes,
and an ordinary browser keeps working beside it. Job postings and other `target="_blank"`
links still open in the real browser, which is where you're signed in to those sites.

Closing the window quits. A fetch in progress finishes anyway — runs are detached
(`osdeps.detached_spawn_kwargs`) and the next start adopts them — and the scheduler catches up
with one fetch when the app is next opened.

What an embedded engine lacks next to a browser, and who supplies it:
* **Back / reload / find / zoom** — `desktop.js`, run on every page load, plus a Page menu,
  because a shortcut nobody can see is not a Back button.
* **"You have unsaved changes"** — the page's own `beforeunload` check stays the one
  definition of unsaved. Windows' engine asks by itself; on macOS pywebview doesn't implement
  WebKit's hook for it, so a half-written prompt would vanish without a word
  (`install_macos_leave_prompt`). CLOSING the window is nobody's job but ours (`CloseGuard`).

`webview` is imported inside functions only: it's an optional install, and the tests (and
Linux servers) must be able to import this module without it.
"""
import argparse
import json
import os
import socket
import sys
import threading

import osdeps
import runlock

# FIXED, not "any free port": a page's localStorage (theme, column choices, page size, zoom)
# belongs to its origin, and the port is part of that. A random port would forget them at every
# start. Not 5001, so the window and `run_app.sh` can be open together; the scheduler's leader
# lock already lets only one of them schedule.
DEFAULT_PORT = 5002
PORT_ENV = "JOBSEARCH_DESKTOP_PORT"
HOST = "127.0.0.1"

DEFAULT_SIZE = (1400, 900)
MIN_SIZE = (700, 500)
TITLE = "Jobsearch"

_JS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "desktop.js")

LEAVE_MESSAGE = ("This page has changes you haven't saved. "
                 "If you leave, they're lost.")


# ── one window per database ───────────────────────────────────────────────────────────────
def window_lock_path(db_path: str) -> str:
    """Beside the writer lock and keyed the same way, so it names the same database."""
    return runlock.lock_path_for(db_path).replace(".lock", ".desktop.lock")


def take_window_lock(db_path: str):
    """The lock's open file (keep it for the process's life), or None if a window is open."""
    path = window_lock_path(db_path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fh = open(path, "a+", encoding="utf-8")
    if osdeps.try_lock(fh):
        return fh
    fh.close()
    return None


# ── the server ────────────────────────────────────────────────────────────────────────────
def chosen_port(environ=os.environ) -> int:
    raw = (environ.get(PORT_ENV) or "").strip()
    if not raw:
        return DEFAULT_PORT
    if not raw.isdigit() or not 1 <= int(raw) <= 65535:
        raise ValueError(f"{PORT_ENV} must be a port number from 1 to 65535, not {raw!r}.")
    return int(raw)


def port_in_use(port: int) -> bool:
    """Is something already answering there? Asked by CONNECTING, not by trying to bind:
    the stdlib server sets SO_REUSEADDR, and on Windows that lets a second process bind a port
    that's in use — the window would then show whichever of the two happened to answer."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1.0)
        return s.connect_ex((HOST, port)) == 0


def start_server(flask_app, port: int):
    """Serve on a background thread; returns the server. Loopback only: there is no login.

    The socket is listening before this returns, so the window can't load too early. Threaded,
    because pages poll (the run bar) while a slow request is in flight.
    """
    from werkzeug.serving import make_server
    server = make_server(HOST, port, flask_app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True, name="jobsearch-web").start()
    return server


# ── remembered size and position ──────────────────────────────────────────────────────────
# One coordinate system throughout: the whole desktop, x and y of the window's TOP-LEFT corner,
# y increasing downwards. Windows and Linux report and accept exactly that. On macOS pywebview
# reports a position in desktop coordinates but accepts one relative to whichever screen has
# focus, so with a second monitor the window would reopen somewhere else; there we read and set
# the native window's frame ourselves and convert. (macOS's own frame autosave was tried, and
# restores onto the focused screen too.)
def from_cocoa(x, y, width, height) -> dict:
    """Cocoa measures up from the bottom-left; this measures down from the top-left."""
    return {"x": int(x), "y": int(-(y + height)), "width": int(width), "height": int(height)}


def to_cocoa(g: dict) -> "tuple[int, int, int, int]":
    return g["x"], -(g["y"] + g["height"]), g["width"], g["height"]


def cocoa_frame(ns_window) -> dict:
    f = ns_window.frame()
    return from_cocoa(f.origin.x, f.origin.y, f.size.width, f.size.height)


def window_arguments(start: dict, mac: bool) -> dict:
    """What pywebview may be told. On macOS not the position: read as relative to the focused
    screen it can fall on no screen at all, and pywebview then crashes in its own move handler.
    `open_window` places the native window itself instead."""
    return {k: v for k, v in start.items() if not mac or k in ("width", "height")}


def current_screens(webview, mac: bool) -> list:
    """The monitors, in the coordinates above (pywebview passes Cocoa's through untouched)."""
    if not mac:
        return webview.screens
    from types import SimpleNamespace
    return [SimpleNamespace(**from_cocoa(s.x, s.y, s.width, s.height)) for s in webview.screens]


def state_path() -> str:
    return os.path.join(runlock.lock_dir(), "desktop-window.json")


def load_geometry(path: str) -> dict:
    """The last window's geometry, or {} — a missing or damaged file just means defaults."""
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
        return {k: int(raw[k]) for k in ("x", "y", "width", "height") if raw.get(k) is not None}
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def save_geometry(path: str, geometry: dict) -> None:
    """Fail-soft: not remembering a window's size is no reason to fail a quit."""
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(geometry, fh)
        osdeps.replace(tmp, path)
    except OSError:
        pass


def fit_geometry(saved: dict, screens) -> dict:
    """`create_window` arguments for `saved`, made safe for the monitors present NOW.

    A window last closed on a monitor that has since been unplugged would open where nobody
    can see or drag it. Its position is kept only if a usable strip of the TITLE BAR lands on
    some screen; otherwise it's dropped and the window is centred.
    """
    width = max(saved.get("width", DEFAULT_SIZE[0]), MIN_SIZE[0])
    height = max(saved.get("height", DEFAULT_SIZE[1]), MIN_SIZE[1])
    if screens:
        width = min(width, max(s.width for s in screens))
        height = min(height, max(s.height for s in screens))
    out = {"width": width, "height": height}
    x, y = saved.get("x"), saved.get("y")
    if x is None or y is None:
        return out
    for s in screens:
        across = min(x + width, s.x + s.width) - max(x, s.x)
        if across >= 100 and s.y <= y <= s.y + s.height - 40:
            return {**out, "x": x, "y": y}
    return out


class Geometry:
    """Follows the window as it's moved and resized, to write down once at the end."""

    def __init__(self, initial: dict):
        self.now = dict(initial)
        self._maximized = False

    def on_resized(self, width, height):
        # A maximized window's size is the SCREEN's. Remembering it as the window's own would
        # lose the size you actually chose.
        if not self._maximized:
            self.now.update(width=int(width), height=int(height))

    def on_moved(self, x, y):
        if not self._maximized:
            self.now.update(x=int(x), y=int(y))

    def on_frame(self, frame: dict):
        if not self._maximized:
            self.now.update(frame)

    def on_maximized(self):
        self._maximized = True

    def on_restored(self):
        self._maximized = False


# ── closing with unsaved changes ──────────────────────────────────────────────────────────
def close_question(tabs: "list[str]") -> str:
    where = f" on: {', '.join(tabs)}" if tabs else ""
    return f"You have unsaved changes{where}.\n\nClose anyway and lose them?"


class CloseGuard:
    """Asks before closing a window whose page has unsaved changes.

    The question can't be asked from inside the close handler: on macOS that runs on the main
    thread, and waiting there for the page's JavaScript waits for the main thread itself — a
    deadlock. So the handler REFUSES the close, a worker thread asks, and if the answer is yes
    it closes the window itself, which this then lets through.

    `unsaved()` returns None for a clean page, or the names of the tabs with changes (possibly
    an empty list: changes, but no names). It gets `timeout` seconds: a page that has hung must
    never make the window impossible to close.
    """

    def __init__(self, unsaved, confirm, destroy, timeout: float = 3.0):
        self._unsaved, self._confirm, self._destroy = unsaved, confirm, destroy
        self._timeout = timeout
        self._approved = False
        self._asking = threading.Lock()

    def on_closing(self):
        if self._approved:
            return True
        # One question at a time, however often the close button is clicked meanwhile.
        if self._asking.acquire(blocking=False):
            threading.Thread(target=self._ask, daemon=True).start()
        return False

    def _ask(self):
        try:
            answer: list = [None]

            def query():
                try:
                    answer[0] = self._unsaved()
                except Exception:          # no page, or a broken one: nothing to lose there
                    pass
            t = threading.Thread(target=query, daemon=True)
            t.start()
            t.join(self._timeout)
            if answer[0] is None or self._confirm(close_question(answer[0])):
                self._approved = True
                self._destroy()
        finally:
            self._asking.release()


# ── leaving a page with unsaved changes, on macOS ─────────────────────────────────────────
def install_macos_leave_prompt() -> None:
    """Give WebKit the "leave this page?" prompt pywebview doesn't implement.

    WebKit asks the window's UI delegate whether a page that objects (`beforeunload`) may be
    left, and takes a missing method as yes. The method is private API — fine outside the App
    Store — and covers EVERY way of leaving: links, the search picker (which navigates by
    script), reload. Intercepting link clicks from the page would have missed two of those.

    Must run before the window is created: WebKit notes which methods the delegate has when
    it's attached.
    """
    import objc
    from webview.platforms import cocoa
    name = (b"_webView:runBeforeUnloadConfirmPanelWithMessage:initiatedByFrame:"
            b"completionHandler:")
    # A private method has no bridge metadata, so describe its completion block: (BOOL) -> void.
    objc.registerMetaDataForSelector(b"NSObject", name, {
        "retval": {"type": b"v"},
        "arguments": {2: {"type": b"@"}, 3: {"type": b"@"}, 4: {"type": b"@"},
                      5: {"type": b"@?", "callable": {
                          "retval": {"type": b"v"},
                          "arguments": {0: {"type": b"^v"},
                                        1: {"type": objc._C_NSBOOL}}}}}})

    def ask(self, view, message, frame, handler):
        # "Stay" is the first button, so Enter keeps your edits.
        stay = cocoa.BrowserView.display_confirmation_dialog("Stay", "Leave", LEAVE_MESSAGE)
        handler(not stay)

    objc.classAddMethods(cocoa.BrowserView.BrowserDelegate,
                         [objc.selector(ask, selector=name, signature=b"v@:@@@@?")])


# ── the window ────────────────────────────────────────────────────────────────────────────
def page_menu(window):
    """Everything `desktop.js` can do, where it can be found. pywebview can't attach shortcuts
    to menu items, so the labels spell out the ones desktop.js listens for."""
    import webbrowser

    from webview.menu import Menu, MenuAction, MenuSeparator
    mac = sys.platform == "darwin"

    def key(mac_keys, other):
        return f"   ({mac_keys if mac else other})"

    def js(call):
        return lambda: window.evaluate_js(f"window.jobsearchDesktop && jobsearchDesktop.{call}; 0")

    return [Menu("Page", [
        MenuAction("Back" + key("⌘[", "Alt+Left"), js("back()")),
        MenuAction("Forward" + key("⌘]", "Alt+Right"), js("forward()")),
        MenuAction("Reload" + key("⌘R", "Ctrl+R"), js("reload()")),
        MenuSeparator(),
        MenuAction("Find on this page" + key("⌘F", "Ctrl+F"), js("find()")),
        MenuSeparator(),
        MenuAction("Zoom in" + key("⌘+", "Ctrl++"), js("zoom(1)")),
        MenuAction("Zoom out" + key("⌘−", "Ctrl+−"), js("zoom(-1)")),
        MenuAction("Actual size" + key("⌘0", "Ctrl+0"), js("zoom(0)")),
        MenuSeparator(),
        MenuAction("Open this page in your browser",
                   lambda: webbrowser.open(window.get_current_url())),
    ])]


def open_window(url: str, *, smoke: bool = False) -> int:
    """Show the window and block until it closes (the GUI owns the main thread; macOS insists).

    `smoke` is CI's check: wait for a page to load, confirm it's ours, close. Returns an exit
    code."""
    import webview
    if sys.platform == "darwin":
        install_macos_leave_prompt()
    webview.settings["ALLOW_DOWNLOADS"] = True          # off by default: links would do nothing

    mac = sys.platform == "darwin"
    geometry = Geometry(fit_geometry(load_geometry(state_path()), current_screens(webview, mac)))
    start = dict(geometry.now)
    window = webview.create_window(TITLE, url, min_size=MIN_SIZE, text_select=True,
                                   zoomable=True, **window_arguments(start, mac))
    with open(_JS_PATH, encoding="utf-8") as fh:
        script = fh.read() + "\n;0"                     # ends in a value the bridge can return
    window.events.loaded += lambda: window.evaluate_js(script)
    if mac:
        def place():                        # on the main thread, just before it's shown
            if "x" in start:
                from Foundation import NSMakeRect
                window.native.setFrame_display_(NSMakeRect(*to_cocoa(start)), False)

        def follow():
            geometry.on_frame(cocoa_frame(window.native))
        window.events.before_show += place
        window.events.resized += follow
        window.events.moved += follow
    else:
        window.events.resized += geometry.on_resized
        window.events.moved += geometry.on_moved
    window.events.maximized += geometry.on_maximized
    window.events.restored += geometry.on_restored
    guard = CloseGuard(
        unsaved=lambda: window.evaluate_js(
            "window.jobsearchDesktop ? jobsearchDesktop.unsaved() : null"),
        confirm=lambda question: window.create_confirmation_dialog(TITLE, question),
        destroy=window.destroy)
    window.events.closing += guard.on_closing

    outcome = {"code": 0}
    work = None
    if smoke:
        def work():
            ok = window.events.loaded.wait(45)
            title = window.evaluate_js("document.title") if ok else None
            print(f"Window loaded: {title!r}", flush=True)
            outcome["code"] = 0 if ok and "job" in (title or "").lower() else 1
            window.destroy()
        # A window that never appears must fail CI, not hang it.
        t = threading.Timer(90, lambda: os._exit(1))
        t.daemon = True
        t.start()

    # private_mode defaults to True, which WIPES cookies and localStorage at every start:
    # theme, columns and the remembered search would never survive a restart.
    webview.start(work, private_mode=False, menu=page_menu(window),
                  storage_path=os.path.join(runlock.lock_dir(), "webview"))
    if not smoke:
        save_geometry(state_path(), geometry.now)
    return outcome["code"]


def missing_webview_message(problem: Exception) -> str:
    pip = r".venv\Scripts\pip" if osdeps.WINDOWS else ".venv/bin/pip"
    run = "run_app.cmd" if osdeps.WINDOWS else "./run_app.sh"
    return (f"The app window needs pywebview, which isn't installed ({problem}).\n"
            f"  Install it:  {pip} install -r requirements-desktop.txt\n"
            f"  Or use your browser instead:  {run}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Open the app in its own window.")
    ap.add_argument("--smoke", action="store_true",
                    help="open the window, check that a page loads, and close (for CI)")
    args = ap.parse_args(argv)

    # Checked before anything else, so a missing package doesn't first migrate a database.
    try:
        import webview  # noqa: F401
    except ImportError as exc:
        print(missing_webview_message(exc), file=sys.stderr)
        return 1
    try:
        port = chosen_port()
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1

    # Before `app` is used: ask it to fetch and score by itself, as run_app.sh does. Never for
    # a smoke test, whose window is open for seconds and must not start a fetch.
    if not args.smoke:
        os.environ["JOBSEARCH_SCHEDULER"] = "1"
    import logging

    import app as webapp
    logging.getLogger("werkzeug").setLevel(logging.WARNING)      # no line per poll

    lock = take_window_lock(webapp.DB_PATH)
    if lock is None:
        print("The app's window is already open for this database.", file=sys.stderr)
        return 1
    if port_in_use(port):
        print(f"Port {port} is already in use by another program. Close it, or set "
              f"{PORT_ENV} to a different port.", file=sys.stderr)
        return 1
    server = start_server(webapp.app, port)
    try:
        return open_window(f"http://{HOST}:{port}/", smoke=args.smoke)
    finally:
        server.shutdown()
        lock.close()


# ── started from an icon: no terminal ─────────────────────────────────────────────────────
NO_TERMINAL_ENV = "JOBSEARCH_NO_TERMINAL"      # set by the bundle tools/make_mac_app.py builds


class _Tee:
    """stderr that still reaches the log, and is kept for the dialog."""

    def __init__(self, stream):
        self._stream = stream
        self.kept = []

    def write(self, text):
        self.kept.append(text)
        return self._stream.write(text)

    def __getattr__(self, name):
        return getattr(self._stream, name)


def show_error(message: str) -> None:
    """A native dialog, through osascript: the GUI toolkit may be the very thing that's
    missing. The message travels as an argument, never as script text."""
    import subprocess
    subprocess.run(["osascript", "-e", "on run argv",
                    "-e", f'display dialog (item 1 of argv) with title "{TITLE}" '
                          'buttons {"OK"} default button 1 with icon stop',
                    "-e", "end run", message], capture_output=True)


def run_without_terminal(run=main, show=show_error) -> int:
    """`main`, with a failure shown in a dialog. Everything that can stop the app starting — a
    config with a mistake in it, a busy port, a window already open — explains itself on
    stderr, so whatever was written there IS the message. Otherwise clicking the icon would do
    nothing at all, for reasons nobody could see."""
    real, sys.stderr = sys.stderr, _Tee(sys.stderr)
    try:
        try:
            code = run()
        except SystemExit as exc:                 # app.py exits this way on a bad config
            if isinstance(exc.code, str):
                print(exc.code, file=sys.stderr)
            code = exc.code if isinstance(exc.code, int) else int(exc.code is not None)
        except Exception as exc:
            import traceback
            traceback.print_exc(file=real)        # the log gets it all, the dialog one line
            print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
            code = 1
        said = "".join(sys.stderr.kept).strip()
    finally:
        sys.stderr = real
    if code:
        # The end of it: whatever stopped the app is the last thing it said.
        show(said[-1500:] or f"{TITLE} couldn't start. See ~/Library/Logs/{TITLE}.log.")
    return code


if __name__ == "__main__":
    sys.exit(run_without_terminal() if os.environ.get(NO_TERMINAL_ENV) else main())
