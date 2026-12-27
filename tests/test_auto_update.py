import json
from types import SimpleNamespace

from satchel import gui, wow
from satchel.download import Release
from satchel.store import SatchelError


def release(repo, tag, source="github"):
    return Release(source, repo, tag, "a.zip", "https://x")


def entry(id, source="github", repo="a/b", version="v1", uninstalled=False):
    return SimpleNamespace(id=id, name=id, source=source, repo=repo, version=version, uninstalled=uninstalled)


class FakeStore:
    def __init__(self, entries=(), unmarked=()):
        self._entries = {item.id: item for item in entries}
        self._unmarked = set(unmarked)

    def entries(self):
        return self._entries

    def rows(self):
        return [SimpleNamespace(id=id, status=wow.STATUS_UNKNOWN) for id in self._unmarked]


class FakeClient:
    def __init__(self, latest):
        self._latest = latest

    def latest(self, repo):
        value = self._latest[repo]
        if isinstance(value, Exception):
            raise value
        return value


def test_config_keeps_other_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(gui, "CONFIG_PATH", tmp_path / "Satchel" / "config.json")
    assert gui.load_config() == {}
    gui.save_path(tmp_path / "_forever_")
    gui.save_config(auto_update=True)
    assert gui.load_saved_path() == str(tmp_path / "_forever_")
    assert gui.load_config()["auto_update"] is True
    # Choosing a folder later must not switch auto-update off.
    gui.save_path(tmp_path / "other")
    assert gui.load_config() == {"forever_dir": str(tmp_path / "other"), "auto_update": True}


def test_unreadable_config_counts_as_empty(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    monkeypatch.setattr(gui, "CONFIG_PATH", path)
    path.write_text("not json", "utf-8")
    assert gui.load_config() == {}
    path.write_text(json.dumps(["a list"]), "utf-8")
    assert gui.load_config() == {}


def test_find_updates_skips_what_cannot_be_updated():
    store = FakeStore([
        entry("github:a/current", repo="a/current", version="v1"),
        entry("github:a/stale", repo="a/stale", version="v1"),
        entry("github:a/broken", repo="a/broken"),
        entry("github:a/gone", repo="a/gone", uninstalled=True),
        entry("local:zip", source="local"),
        entry("wowinterface:7", source="wowinterface", repo="7", version="1.0"),
    ])
    clients = {
        "github": FakeClient({
            "a/current": release("a/current", "v1"),
            "a/stale": release("a/stale", "v2"),
            "a/broken": SatchelError("offline"),
        }),
        "wowinterface": FakeClient({"7": release("7", "1.1", source="wowinterface")}),
    }
    updates, errors = gui.find_updates(store, clients)
    assert set(updates) == {"github:a/stale", "wowinterface:7"}
    assert errors == {"github:a/broken": "github:a/broken: offline"}


def test_apply_updates_only_allows_already_accepted_unmarked_addons(monkeypatch):
    calls = []

    def fake_install(store, rel, allow_unverified=False):
        calls.append((rel.repo, allow_unverified))
        if rel.repo == "a/fails":
            raise SatchelError("bad zip")

    monkeypatch.setattr(gui, "install_release", fake_install)
    pending = {
        "github:a/ok": release("a/ok", "v2"),
        "github:a/unmarked": release("a/unmarked", "v2"),
        "github:a/fails": release("a/fails", "v2"),
    }
    finished, failures = gui.apply_updates(FakeStore(unmarked={"github:a/unmarked"}), pending)
    assert finished == ["github:a/ok", "github:a/unmarked"]
    assert failures == {"github:a/fails": "bad zip"}
    assert ("a/ok", False) in calls and ("a/unmarked", True) in calls


class FakeRoot:
    """Runs `after` callbacks only when the test says so, recording each delay."""

    def __init__(self):
        self.jobs = []

    def after(self, delay, callback):
        self.jobs.append((delay, callback))
        return str(len(self.jobs))

    def after_cancel(self, job):
        pass

    def run_next(self):
        delay, callback = self.jobs.pop(0)
        callback()
        return delay


def auto_update(monkeypatch, game_running, failure=None):
    """Runs one Auto-update that finds an update for a/b, and returns the installs and the app."""
    installs = []

    def install(store, release, allow_unverified=False):
        if failure:
            raise SatchelError(failure)
        installs.append((release.repo, release.tag))

    monkeypatch.setattr(gui, "install_release", install)
    monkeypatch.setattr(wow, "is_game_running", lambda: game_running)
    app = SimpleNamespace(
        root=FakeRoot(), _auto_job=None, auto_update=SimpleNamespace(get=lambda: True), busy=False,
        store=FakeStore([entry("github:a/b")]), clients={"github": FakeClient({"a/b": release("a/b", "v2")})},
        updates={}, update_errors={}, game_running=False, messages=[], _report=lambda *_: None)
    app.refresh = app.messages.append
    app._cancel_auto_update = lambda: None
    app._auto_update = lambda: gui.App._auto_update(app)
    app._schedule_auto_update = lambda delay: gui.App._schedule_auto_update(app, delay)
    app._finished_message = lambda text: gui.App._finished_message(app, text)

    def run(label, work, done, check_game=False):
        value = work()
        if check_game:
            app.game_running = wow.is_game_running()
        done(value, None)

    app._run = run
    app._auto_update()
    return installs, app


def test_auto_update_installs_while_the_game_runs(monkeypatch):
    installs, app = auto_update(monkeypatch, game_running=True)
    assert installs == [("a/b", "v2")] and app.updates == {}
    assert "updated 1 addon." in app.messages[-1] and "/reload" in app.messages[-1]
    assert [delay for delay, _ in app.root.jobs] == [gui.AUTO_UPDATE_EVERY_MS]


def test_auto_update_mentions_reload_only_while_the_game_runs(monkeypatch):
    installs, app = auto_update(monkeypatch, game_running=False)
    assert installs == [("a/b", "v2")] and "/reload" not in app.messages[-1]


def test_auto_update_tries_again_when_the_game_has_a_file_open(monkeypatch):
    installs, app = auto_update(monkeypatch, game_running=True, failure="Could not change the addon files")
    assert installs == [] and list(app.updates) == ["github:a/b"]
    assert "Could not change the addon files" in app.messages[-1]
    assert [delay for delay, _ in app.root.jobs] == [gui.AUTO_UPDATE_EVERY_MS]
