import json
import os
import threading
from contextlib import contextmanager
from pathlib import Path

import pytest

import dashboard
import plugin
import runner
import sources
import state


@pytest.fixture
def profile(tmp_path, monkeypatch):
    monkeypatch.setenv("HERDR_PLUGIN_ID", "reviews")
    monkeypatch.setenv("HERDR_PLUGIN_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("HERDR_SESSION", "work")
    monkeypatch.setenv("HERDR_WORKSPACE_ID", "w8")
    monkeypatch.setenv("HERDR_PANE_ID", "w8:p2")
    monkeypatch.setenv(
        "HERDR_PLUGIN_CONTEXT_JSON", json.dumps({"workspace_cwd": str(tmp_path)})
    )
    monkeypatch.setenv("REVIEWS_STATE", str(tmp_path))
    monkeypatch.setattr(plugin, "account", lambda: "reviewer")
    monkeypatch.setattr(state, "CONFIG", {})
    return tmp_path / "config.json"


def test_open_in_active_workspace_and_restore_only_opted_in_session(
    profile, monkeypatch
):
    calls = []

    def herdr(*args):
        calls.append(args)
        return {"workspaces": [{"focused": True, "workspace_id": "w8"}]}

    monkeypatch.setattr(plugin, "herdr", herdr)
    plugin.open_pane(profile.parent, "restore")
    profile.write_text('{"restore":"other"}')
    plugin.open_pane(profile.parent, "restore")
    assert not calls
    plugin.open_pane(profile.parent, "open")
    assert calls[-1][-4:] == ("inbox", "--workspace", "w8", "--focus")
    plugin.open_pane(profile.parent, "configure")
    assert calls[-1][-4:] == ("setup", "--workspace", "w8", "--focus")
    profile.write_text('{"restore":"work"}')
    plugin.open_pane(profile.parent, "restore")
    assert calls[-1][-4:] == ("inbox", "--workspace", "w8", "--no-focus")


def test_github_only_setup_and_single_inbox(profile, monkeypatch):
    calls = []

    def gh(*args, **kwargs):
        if "cwd" in kwargs:
            assert kwargs["cwd"] == str(profile.parent)
        else:
            assert args[3] == "Example/Project"
        return "Example/Project"

    def running():
        plugin.open_pane(profile.parent, "open")
        with pytest.raises(RuntimeError, match="already open"):
            plugin.inbox(profile.parent, False)

    monkeypatch.setattr(plugin.shutil, "which", lambda tool: None)
    monkeypatch.setattr(plugin, "run", gh)
    monkeypatch.setattr(plugin, "herdr", lambda *args: calls.append(args))
    monkeypatch.setattr(plugin.Prompt, "ask", lambda *args, default, **kwargs: default)
    monkeypatch.setattr(plugin.Confirm, "ask", lambda *args, default, **kwargs: default)
    monkeypatch.setattr(runner, "run_inbox", running)
    plugin.inbox(profile.parent, False)
    assert json.loads(profile.read_text()) == {
        "login": "reviewer",
        "repo": "example/project",
        "local": {},
        "limit": 2,
    }
    assert calls == [("plugin", "pane", "focus", "w8:p2")]
    assert state.CONFIG["repo"] == "example/project"


def test_explicit_slack_setup_and_session_restore(profile, monkeypatch):
    answers = iter(["bad", "org/repo", "U1", "T1", "CA1"])
    monkeypatch.setattr(plugin.shutil, "which", lambda tool: tool)
    monkeypatch.setattr(plugin, "run", lambda *args, **kwargs: "org/repo")
    monkeypatch.setattr(plugin.Prompt, "ask", lambda *args, **kwargs: next(answers))
    monkeypatch.setattr(plugin.Confirm, "ask", lambda *args, **kwargs: True)
    monkeypatch.setattr("builtins.input", lambda *args: "")
    plugin.inbox(profile.parent, True)
    saved = json.loads(profile.read_text())
    assert saved["slack"] == {"userId": "U1", "teamId": "T1", "accountId": "CA1"}
    assert saved["restore"] == "work"


def test_history_scoped_to_verified_identity_and_repo(profile, monkeypatch):
    paths = []
    monkeypatch.setattr(
        runner, "run_inbox", lambda: paths.append(os.environ["REVIEWS_STATE"])
    )
    for repo in ["example/one", "example/two", "example/one"]:
        profile.write_text(json.dumps({"login": "reviewer", "repo": repo, "limit": 2}))
        plugin.inbox(profile.parent, False)
    assert paths[0] == paths[2] != paths[1]
    monkeypatch.setattr(plugin, "account", lambda: "other")
    with pytest.raises(RuntimeError, match="identity changed"):
        plugin.inbox(profile.parent, False)
    profile.write_text(
        json.dumps({"login": "other", "repo": "example/one", "limit": 2})
    )
    plugin.inbox(profile.parent, False)
    assert paths[-1] not in paths[:-1]
    assert all(Path(path).parent == profile.parent for path in paths)


def test_github_only_lifecycle_stops_on_exit(tmp_path, monkeypatch):
    events = []

    @contextmanager
    def server():
        events.append("start")
        try:
            yield None
        finally:
            events.append("stop")

    monkeypatch.setattr(state, "STATE", tmp_path)
    monkeypatch.setattr(runner, "CONFIG", {})
    monkeypatch.setattr(runner, "codex_server", server)
    monkeypatch.setattr(runner, "repeat", lambda *args: None)
    monkeypatch.setattr(
        runner, "listen", lambda stop: events.append("unexpected Slack")
    )
    monkeypatch.setattr(dashboard.Dashboard, "run", lambda app: events.append("inbox"))
    runner.run_inbox()
    assert events == ["start", "inbox", "stop"]
    assert (
        state.connect()
        .execute("SELECT value FROM health WHERE name='slack'")
        .fetchone()[0]
        == "off"
    )


def test_slack_stream_stops_without_waiting_for_more_events():
    stop = threading.Event()
    reader, writer = os.pipe()
    with os.fdopen(reader, "rb") as stream, os.fdopen(writer, "wb", buffering=0) as out:
        out.write(b"event: one\nevent: tw")
        lines = sources.event_lines(stream, stop)
        assert next(lines) == "event: one"
        out.write(b"o\n")
        assert next(lines) == "event: two"
        stop.set()
        assert list(lines) == []
