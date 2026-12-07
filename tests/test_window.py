"""Runs the real window, hidden, with no install and no network."""
import time
import tkinter as tk
from pathlib import Path

import pytest

from satchel import gui
from satchel.download import Release

RELEASE = Release("github", "NatAvo/Satchel", "v9.9.9", "Satchel.exe", "https://example.invalid/Satchel.exe", "")


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(gui, "load_config", dict)
    monkeypatch.setattr(gui.App, "_open_install", lambda self, forever_dir: None)
    monkeypatch.setattr(gui.App, "_check_self_update", lambda self: None)
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"no display: {exc}")
    root.withdraw()
    errors = []
    root.report_callback_exception = lambda kind, value, trace: errors.append(value)
    app = gui.App(root, None)
    app.errors = errors
    yield app
    if not app.closed:
        root.destroy()


def run_until(app, finished, seconds=5):
    deadline = time.monotonic() + seconds
    while not finished() and time.monotonic() < deadline:
        app.root.update()
        time.sleep(0.01)
    assert finished()


def test_restarting_after_a_self_update_closes_quietly(app, monkeypatch):
    restarted = []
    monkeypatch.setattr(gui.selfupdate, "install", lambda release, exe: None)
    monkeypatch.setattr(gui.selfupdate, "restart", restarted.append)
    app._install_self_update(RELEASE, Path("Satchel.exe"))
    run_until(app, lambda: app.closed)
    assert restarted == [Path("Satchel.exe")]
    assert app.errors == []


def test_window_keeps_working_after_a_job_fails_to_finish(app):
    def broken(_value, _error):
        raise RuntimeError("broken")

    finished = []
    app._run("First…", lambda: None, broken)
    run_until(app, lambda: app.errors)
    assert [str(error) for error in app.errors] == ["broken"]
    assert not app.busy and not app._progress_shown
    app._run("Second…", lambda: 2, lambda value, error: finished.append(value))
    run_until(app, lambda: finished)
