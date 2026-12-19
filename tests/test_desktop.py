"""The app window's own logic, without a window: pywebview is an optional install, so nothing
here imports it. What a real window does is covered by `desktop.py --smoke` in CI."""
import builtins
import json
import os
import socket
import threading
import time
import urllib.request
from types import SimpleNamespace

import pytest

from fixtures.home import set_home

import desktop


def screen(x=0, y=0, width=1920, height=1080):
    return SimpleNamespace(x=x, y=y, width=width, height=height)


# ── remembered geometry ───────────────────────────────────────────────────────────────────
def test_geometry_round_trips(tmp_path):
    path = str(tmp_path / "new-folder" / "window.json")
    desktop.save_geometry(path, {"x": -5, "y": 40, "width": 1200, "height": 800})
    assert desktop.load_geometry(path) == {"x": -5, "y": 40, "width": 1200, "height": 800}


@pytest.mark.parametrize("text", ["", "{", "[1]", '{"width": "wide"}', "null"])
def test_a_damaged_geometry_file_means_defaults_not_a_crash(tmp_path, text):
    p = tmp_path / "w.json"
    p.write_text(text)
    assert desktop.load_geometry(str(p)) == {}
    assert desktop.load_geometry(str(tmp_path / "absent.json")) == {}


def test_a_position_on_a_present_screen_is_kept():
    saved = {"x": 2000, "y": 50, "width": 1000, "height": 700}
    assert desktop.fit_geometry(saved, [screen(), screen(x=1920)]) == saved


def test_a_window_last_seen_on_an_unplugged_monitor_is_brought_back():
    saved = {"x": 2000, "y": 50, "width": 1000, "height": 700}
    assert desktop.fit_geometry(saved, [screen()]) == {"width": 1000, "height": 700}


def test_a_title_bar_nobody_could_grab_is_not_a_kept_position():
    # Above the top edge, below the bottom, and all but a sliver off the side.
    for x, y in ((100, -30), (100, 1070), (1880, 50)):
        fitted = desktop.fit_geometry({"x": x, "y": y, "width": 900, "height": 700}, [screen()])
        assert "x" not in fitted and "y" not in fitted


def test_a_window_bigger_than_every_screen_is_shrunk_and_a_tiny_one_grown():
    small = [screen(width=1280, height=720)]
    assert desktop.fit_geometry({"width": 3000, "height": 2000}, small) == {
        "width": 1280, "height": 720}
    assert desktop.fit_geometry({"width": 10, "height": 10}, small) == {
        "width": desktop.MIN_SIZE[0], "height": desktop.MIN_SIZE[1]}


def test_mac_coordinates_convert_both_ways_and_keep_the_window_on_its_own_monitor():
    """Real figures: a monitor to the right whose origin is below the main one's. Getting this
    wrong reopened the window on a different monitor."""
    main, right = (0, 0, 3440, 1440), (3440, -538, 3840, 2160)
    screens = [SimpleNamespace(**desktop.from_cocoa(*s)) for s in (main, right)]
    frame = (3700, 100, 1200, 800)
    saved = desktop.from_cocoa(*frame)
    fitted = desktop.fit_geometry(saved, screens)
    assert desktop.to_cocoa(fitted) == frame
    assert "x" not in desktop.fit_geometry(saved, screens[:1])     # that monitor unplugged


def test_pywebview_is_never_given_a_position_on_macos():
    """It misreads one, and crashes when the result is off every screen."""
    g = {"x": 7400, "y": -400, "width": 1000, "height": 700}
    assert desktop.window_arguments(g, mac=True) == {"width": 1000, "height": 700}
    assert desktop.window_arguments(g, mac=False) == g


def test_maximizing_does_not_overwrite_the_size_you_chose():
    g = desktop.Geometry({"width": 1000, "height": 700})
    g.on_maximized()
    g.on_resized(1920, 1080)
    g.on_moved(0, 0)
    g.on_frame({"x": 0, "y": 0, "width": 1920, "height": 1080})
    assert g.now == {"width": 1000, "height": 700}
    g.on_restored()
    g.on_resized(900, 650)
    g.on_moved(10, 20)
    assert g.now == {"width": 900, "height": 650, "x": 10, "y": 20}


# ── one window, one port ──────────────────────────────────────────────────────────────────
def test_only_one_window_per_database(tmp_path, monkeypatch):
    set_home(monkeypatch, tmp_path)
    first = desktop.take_window_lock(str(tmp_path / "a.db"))
    assert first is not None
    assert desktop.take_window_lock(str(tmp_path / "a.db")) is None
    other = desktop.take_window_lock(str(tmp_path / "b.db"))
    assert other is not None                       # a different database is a different app
    first.close()
    again = desktop.take_window_lock(str(tmp_path / "a.db"))
    assert again is not None
    again.close()
    other.close()


def test_the_window_lock_is_not_the_writer_or_scheduler_lock(tmp_path, monkeypatch):
    """Sharing either would stop every fetch for as long as the window is open."""
    import runlock
    import scheduler
    set_home(monkeypatch, tmp_path)
    db = str(tmp_path / "a.db")
    assert len({desktop.window_lock_path(db), runlock.lock_path_for(db),
                scheduler.leader_lock_path(db)}) == 3


def test_the_port_is_fixed_unless_told_otherwise():
    assert desktop.chosen_port({}) == 5002         # localStorage is per port: see DEFAULT_PORT
    assert desktop.chosen_port({desktop.PORT_ENV: " 6001 "}) == 6001
    for bad in ("x", "0", "70000", "-1", "5.5"):
        with pytest.raises(ValueError, match=desktop.PORT_ENV):
            desktop.chosen_port({desktop.PORT_ENV: bad})


def test_a_busy_port_is_noticed():
    with socket.socket() as s:
        s.bind((desktop.HOST, 0))
        s.listen()
        port = s.getsockname()[1]
        assert desktop.port_in_use(port)
    assert not desktop.port_in_use(port)


def test_the_server_answers_at_once_on_loopback_and_stops():
    from flask import Flask
    tiny = Flask("tiny")
    tiny.add_url_rule("/", view_func=lambda: "hello")
    server = desktop.start_server(tiny, 0)
    port = server.server_port
    assert server.server_address[0] == "127.0.0.1"        # there is no login: never 0.0.0.0
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=10) as r:
        assert r.read() == b"hello"
    server.shutdown()
    server.server_close()
    assert not desktop.port_in_use(port)


# ── closing with unsaved changes ──────────────────────────────────────────────────────────
def guard(unsaved, confirm=True, timeout=5.0):
    asked, closed = [], threading.Event()
    g = desktop.CloseGuard(unsaved, lambda q: (asked.append(q), confirm)[1], closed.set, timeout)
    return g, asked, closed


def settle(g):
    """Until the question has been dealt with: the guard holds its lock while asking."""
    deadline = time.time() + 10
    while not g._asking.acquire(blocking=False):
        assert time.time() < deadline
        time.sleep(0.01)
    g._asking.release()


def test_a_clean_page_closes_without_a_question():
    g, asked, closed = guard(lambda: None)
    assert g.on_closing() is False                 # refused: the worker does the closing
    assert closed.wait(5) and asked == []
    assert g.on_closing() is True                  # ...which must then be let through


def test_unsaved_changes_are_asked_about_by_name_and_no_means_no():
    g, asked, closed = guard(lambda: ["Shared settings", "NYC"], confirm=False)
    g.on_closing()
    settle(g)
    assert "Shared settings, NYC" in asked[0]
    assert not closed.is_set()
    assert g.on_closing() is False                 # and the next close asks again
    settle(g)
    assert len(asked) == 2


def test_saying_yes_closes():
    g, asked, closed = guard(lambda: [])           # changed, but on a page without tabs
    g.on_closing()
    assert closed.wait(5) and len(asked) == 1


def test_the_close_handler_never_waits_for_the_page():
    """It runs on the GUI's main thread, which the page's answer needs: waiting deadlocks."""
    release = threading.Event()
    g, _, closed = guard(lambda: release.wait(10) and None)
    t0 = time.time()
    g.on_closing()
    g.on_closing()                                 # an impatient second click
    assert time.time() - t0 < 1
    release.set()
    assert closed.wait(5)


@pytest.mark.parametrize("unsaved", [lambda: time.sleep(30), lambda: 1 / 0])
def test_a_hung_or_broken_page_can_still_be_closed(unsaved):
    g, asked, closed = guard(unsaved, timeout=0.1)
    g.on_closing()
    assert closed.wait(5) and asked == []


# ── starting ──────────────────────────────────────────────────────────────────────────────
def test_without_pywebview_it_says_what_to_do(monkeypatch, capsys):
    real = builtins.__import__

    def no_webview(name, *a, **k):
        if name == "webview":
            raise ImportError("No module named 'webview'")
        return real(name, *a, **k)
    monkeypatch.setattr(builtins, "__import__", no_webview)
    assert desktop.main([]) == 1
    err = capsys.readouterr().err
    assert "requirements-desktop.txt" in err and "run_app" in err


@pytest.fixture
def started(monkeypatch, tmp_path):
    """main() with the window itself faked; returns what the window was asked to show."""
    set_home(monkeypatch, tmp_path)
    monkeypatch.setitem(__import__("sys").modules, "webview", SimpleNamespace())
    monkeypatch.setenv("JOBSEARCH_SCHEDULER", "unset")
    with socket.socket() as s:
        s.bind((desktop.HOST, 0))
        monkeypatch.setenv(desktop.PORT_ENV, str(s.getsockname()[1]))
    seen = {}

    def fake_window(url, *, smoke=False):
        seen.update(url=url, smoke=smoke, scheduler=os.environ["JOBSEARCH_SCHEDULER"])
        return 0
    monkeypatch.setattr(desktop, "open_window", fake_window)
    return seen


def test_the_window_runs_the_scheduler_as_run_app_does(started):
    assert desktop.main([]) == 0
    assert started["scheduler"] == "1"
    assert started["url"].startswith("http://127.0.0.1:")


def test_a_smoke_test_never_starts_a_fetch(started):
    assert desktop.main(["--smoke"]) == 0
    assert started["smoke"] and started["scheduler"] == "unset"


def test_a_taken_port_and_a_second_window_are_refused(started, capsys):
    import app
    port = int(os.environ[desktop.PORT_ENV])
    with socket.socket() as s:
        s.bind((desktop.HOST, port))
        s.listen()
        assert desktop.main([]) == 1
    assert desktop.PORT_ENV in capsys.readouterr().err
    held = desktop.take_window_lock(app.DB_PATH)
    try:
        assert desktop.main([]) == 1
    finally:
        held.close()
    assert "already open" in capsys.readouterr().err
    assert started == {}


# ── downloads ─────────────────────────────────────────────────────────────────────────────
def test_every_download_link_says_so():
    """macOS's engine ignores the attachment header for anything it can display: without the
    `download` attribute a PDF REPLACES the page, in a window with no Back button. An exception
    to "don't assert on markup", since the attribute is the whole fix."""
    import re
    templates = os.path.join(os.path.dirname(desktop.__file__), "templates")
    links = []
    for name in os.listdir(templates):
        with open(os.path.join(templates, name), encoding="utf-8") as fh:
            links += re.findall(
                r"""<a\b[^"]*(?:"[^"]*"[^">]*)*?href="[^"]*(?:download_resume|/attachment/)[^"]*"[^>]*>""",
                fh.read())
    assert len(links) == 3, links
    assert all(re.search(r"\sdownload>", link) for link in links), links
