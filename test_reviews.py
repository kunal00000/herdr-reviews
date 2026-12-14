import asyncio
import json
import time
from datetime import UTC, datetime, timedelta

import pytest

import dashboard
import reviewer
import runner
import sources
import state
from commands import OPEN

REPO = "example/project"
URL = f"https://github.com/{REPO}/pull/47"
SLACK = {"userId": "UME", "teamId": "TTEST", "accountId": "test"}


@pytest.fixture(autouse=True)
def example_repo(monkeypatch):
    monkeypatch.setitem(state.CONFIG, "repo", REPO)
    monkeypatch.setitem(state.CONFIG, "login", "reviewer")
    monkeypatch.setitem(state.CONFIG, "limit", 2)


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(state, "STATE", tmp_path)
    monkeypatch.setattr("reader.github_pages", lambda endpoint: [])
    monkeypatch.setitem(state.CONFIG, "slack", SLACK)
    db = state.connect()
    yield db
    db.close()


def message(text, **changes):
    return {
        "type": "composio.trigger.message",
        "metadata": {"trigger_slug": sources.TRIGGER, "connected_account_id": "test"},
        "data": {
            "user": "UOTHER",
            "channel": "D123",
            "channel_type": "im",
            "team_id": "TTEST",
            "ts": f"{time.time():.6f}",
            "text": text,
            **changes,
        },
    }


@pytest.mark.parametrize(
    "ask",
    [
        "ptal",
        "Hey, could you review this?",
        "review pls",
        "please take a look",
        "review?",
        "Can u check this PR?",
        "Could you re-review?",
    ],
)
def test_positive(ask):
    event = message(
        f"{ask} <{URL}|pr> {URL}/files https://github.com/example/other/pull/1"
    )
    assert {row[1:4] for row in sources.dm_requests(event, SLACK)} == {
        (REPO, 47, "Slack")
    }


@pytest.mark.parametrize(
    "changes",
    [
        {"channel": "C123"},
        {"channel_type": "mpim"},
        {"team_id": "TOTHER"},
        {"user": "UME"},
        {"bot_id": "B1"},
        {"subtype": "message_changed"},
        {"user": None},
    ],
)
def test_not_inbound_dm(changes):
    assert not list(
        sources.dm_requests(message(f"please review {URL}", **changes), SLACK)
    )


@pytest.mark.parametrize(
    "text",
    [
        "Can you review?",
        f"FYI {URL}",
        f"{URL}#pullrequestreview-1234567890",
        f"please review <{URL}#pullrequestreview-123|{URL}>",
        f"<{URL}/files?diff=split#pullrequestreview-123|Review>",
        f"PTAL {URL}?foo=1%23pullrequestreview-123",
        f"Don't review this {URL}",
        f"Thanks for reviewing {URL}",
        "Can you review https://github.com/example/other/pull/47",
        f"Please review {URL}abc",
        f"I will review this {URL}",
        f"Can you check if CI passed? {URL}",
        f"Please review this later, not ready {URL}",
    ],
)
def test_ignore(text):
    assert not list(sources.dm_requests(message(text), SLACK))


@pytest.mark.parametrize("ask, strategy", [("", "inbox"), ("PTAL ", "auto")])
def test_slack_ignores_only_the_review_permalink(ask, strategy):
    event = message(f"{ask}<{URL}#pullrequestreview-123|{URL}> <{URL}8/files|PR>")
    assert [(row[2], row[5]) for row in sources.dm_requests(event, SLACK)] == [
        (478, strategy)
    ]


def pull():
    who = {"requestedReviewer": {"login": state.CONFIG["login"]}}
    return {
        "repository": {"nameWithOwner": REPO},
        "number": 47,
        "createdAt": "2024-12-31T00:00:00Z",
        "updatedAt": (datetime.now(UTC) - timedelta(days=2)).isoformat(
            timespec="seconds"
        ),
        "baseRefName": "main",
        "body": "Purpose of this change",
        "title": "Test",
        "author": {"login": "dev"},
        "headRefOid": "a" * 40,
        "baseRefOid": "b" * 40,
        "isDraft": False,
        "state": "OPEN",
        "reviewRequests": {"nodes": [who]},
        "timelineItems": {
            "nodes": [dict(who, id="1", createdAt="2025-01-01T00:00:00Z")]
        },
    }


def test_github_baseline_reassignment_and_stale_report(db, monkeypatch):
    pr = pull()

    def query(query, flag, search):
        if " author:" in search:
            return {"search": {"nodes": [], "pageInfo": {"hasNextPage": False}}}
        assert "repo:example/project user-review-requested:" in search
        return {"search": {"nodes": [pr], "pageInfo": {"hasNextPage": False}}}

    monkeypatch.setattr(sources, "github", query)
    sources.sync(db)
    assert state.inbox(db)[0]["status"] == "waiting"
    pr["headRefOid"] = "c" * 40
    sources.sync(db)
    assert state.inbox(db)[0]["status"] == "waiting"
    event = pr["timelineItems"]["nodes"][0]
    event.update(id="2", createdAt=datetime.now(UTC).isoformat())
    sources.sync(db)
    sources.sync(db)
    assert state.inbox(db)[0]["status"] == "queued"
    db.execute("UPDATE runs SET status='ready'")
    pr["headRefOid"] = "d" * 40
    sources.sync(db)
    assert state.inbox(db)[0]["status"] == "changed"
    event.update(id="3", createdAt=datetime.now(UTC).isoformat())
    sources.sync(db)
    assert [r[0] for r in db.execute("SELECT status FROM runs ORDER BY id")] == [
        "ready",
        "queued",
    ]


def test_slack_replay_and_cross_source_dedup(db, monkeypatch, tmp_path):
    pr = pull()
    monkeypatch.setattr(sources, "lookup", lambda *args: pr)
    event = message(f"please review <{URL}|PR> {URL}")
    for _ in range(2):
        path = tmp_path / "test-payload.json"
        path.write_text(json.dumps(event))
        sources.ingest(db, path)
        assert not path.exists()
        sources.resolve(db)
    assert db.execute("SELECT count(*) FROM requests").fetchone()[0] == 1
    state.record(db, pr, "GitHub", time.time(), schedule=True)
    assert db.execute("SELECT count(*) FROM runs").fetchone()[0] == 1
    db.execute("UPDATE runs SET status='ready'")
    state.record(db, pr, "GitHub", time.time(), schedule=True)
    assert db.execute("SELECT count(*) FROM runs").fetchone()[0] == 1
    assert "please review" not in str(list(db.iterdump()))


def test_handoff_and_report(db, monkeypatch):
    pr = pull()
    state.record(db, pr, "GitHub", time.time(), schedule=True)
    workers = {}
    monkeypatch.setattr(reviewer, "lookup", lambda *args: pr)
    monkeypatch.setattr(reviewer, "snapshot", lambda *args: ("cache", "base"))
    monkeypatch.setattr(
        reviewer,
        "codex",
        lambda *args: {
            "summary": "Sample report",
            "coverage": "Static review",
            "findings": [],
        },
    )
    runner.dispatch(db, workers)
    workers[1].join(3)
    assert "Sample report" in state.inbox(db)[0]["report"]
    assert state.inbox(db)[0]["status"] == "ready"


def test_private_controls(db):
    with db:
        state.record(db, pull(), "GitHub", time.time())

    async def check():
        app = dashboard.Dashboard()
        async with app.run_test(size=(90, 28)) as pilot:
            await pilot.press("enter")
            assert not app.screen.has_class("expanded")
            await pilot.press("right", "x")
            assert app.screen.has_class("expanded")
            await pilot.press("left", "a")
            assert not state.inbox(db)
            await pilot.press("h", "a", "h", "r")
            assert db.execute("SELECT source FROM requests").fetchone()[0] == "Manual"

    asyncio.run(check())


def ready(db):
    with db:
        state.record(db, pull(), "GitHub", time.time(), schedule=True)
        db.execute("UPDATE runs SET status='ready',report='One issue'")
        db.execute(
            "INSERT INTO deliveries(run_id,payload) VALUES(1,?)",
            (json.dumps({"commit_id": "a" * 40, "body": "One issue"}),),
        )


@pytest.mark.parametrize("mode,expected", [("draft", "PENDING"), ("post", "COMMENTED")])
def test_delivery(db, monkeypatch, mode, expected):
    import delivery

    ready(db)
    monkeypatch.setattr(delivery, "lookup", lambda *args: pull())
    writes = []

    def fake_run(*args, **kwargs):
        if "--paginate" in args:
            return "[[]]"
        writes.append(json.loads(kwargs["input"]))
        return json.dumps({"state": expected})

    monkeypatch.setattr(delivery, "run", fake_run)
    delivery.publish(db, 1, mode)
    assert len(writes) == 1
    assert writes[0].get("event") == ("COMMENT" if mode == "post" else None)
    with pytest.raises(ValueError):
        delivery.publish(db, 1, mode)
    assert len(writes) == 1


def test_stale_or_pending_blocks_delivery(db, monkeypatch):
    import delivery

    ready(db)
    pr = pull()
    monkeypatch.setattr(delivery, "lookup", lambda *args: pr)
    pr["headRefOid"] = "b" * 40
    monkeypatch.setattr(delivery, "run", lambda *args: "[[]]")
    with pytest.raises(RuntimeError, match="changed"):
        delivery.publish(db, 1, "post")
    pr["headRefOid"] = "a" * 40

    def reviews(*args):
        assert "--paginate" in args
        return json.dumps(
            [[{"state": "PENDING", "user": {"login": state.CONFIG["login"]}}]]
        )

    monkeypatch.setattr(delivery, "run", reviews)
    with pytest.raises(RuntimeError, match="pending review"):
        delivery.publish(db, 1, "post")


def test_inline_anchors(monkeypatch):
    import delivery

    monkeypatch.setattr(
        delivery,
        "run",
        lambda *args, **kwargs: "@@ -1,0 +2,2 @@\n+one\n+two\n@@ -8,1 +9,0 @@",
    )
    result = {
        "summary": "Summary",
        "coverage": "Static",
        "findings": [
            {"priority": "P1", "body": "Fix", "path": "a.ts", "line": n}
            for n in [1, 2, 3, 9]
        ],
    }
    report, payload = delivery.prepare(result, None, "base", "head")
    assert [c["line"] for c in payload["comments"]] == [2, 3]
    assert report.count("Fix") == 4


def test_confirmations(db, monkeypatch):
    ready(db)
    writes = []

    def send(run_id, mode, draft):
        assert draft is None
        writes.append((run_id, mode))
        return "posted"

    monkeypatch.setattr(dashboard, "send_review", send)

    async def check():
        app = dashboard.Dashboard()
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.press("m", "3", "escape")
            assert not db.execute("SELECT * FROM health WHERE name='mode'").fetchone()
            await pilot.press("m", "2", "y")
            assert (
                db.execute("SELECT value FROM health WHERE name='mode'").fetchone()[0]
                == "draft"
            )
            await pilot.press("d", "escape", "p", "escape")
            assert not writes
            await pilot.press("p", "y")
            assert writes == [(1, "post")]

    asyncio.run(check())


@pytest.mark.parametrize(
    ("source", "mode", "fresh", "findings", "expected"),
    [
        ("GitHub", "private", True, True, []),
        ("Slack", "post", True, True, ["post"]),
        ("GitHub", "draft", True, True, ["draft"]),
        ("Manual", "post", True, True, []),
        ("GitHub", "post", False, True, []),
        ("Slack", "post", True, False, []),
    ],
)
def test_automatic_delivery(db, monkeypatch, source, mode, fresh, findings, expected):
    pr = pull()
    state.health(db, "mode", mode)
    with db:
        state.record(db, pr, source, time.time() if fresh else 1, schedule=True)
        db.execute("UPDATE runs SET status='starting'")
    writes = []
    monkeypatch.setattr(reviewer, "lookup", lambda *args: pr)
    monkeypatch.setattr(reviewer, "snapshot", lambda *args: ("cache", "base"))
    monkeypatch.setattr(reviewer, "codex", lambda *args: {"findings": findings})
    monkeypatch.setattr(reviewer, "prepare", lambda *args: ("Review", {}))
    monkeypatch.setattr(
        reviewer, "publish", lambda db, run_id, action: writes.append(action)
    )
    reviewer.review(1)
    assert writes == expected


@pytest.mark.parametrize(
    ("strategy", "default", "reuse"),
    [
        ("auto", None, True),
        ("auto", "fresh", False),
        ("fresh", "follow", False),
        ("follow", "fresh", True),
    ],
)
def test_repeat_request_thread_choice(db, strategy, default, reuse):
    ready(db)
    db.execute("UPDATE runs SET thread_id='first'")
    if default:
        state.health(db, "repeat", default)
    pr = pull()
    pr["headRefOid"] = "c" * 40
    state.record(db, pr, "Slack", time.time(), schedule=True, strategy=strategy)
    row = state.inbox(db)[0]
    assert row["parent_id"] == (1 if reuse else None)
    assert row["thread_id"] == ("first" if reuse else None)
    assert row["status"] == "queued"


def test_followup_extracts_only_current_findings():
    text = """New issue introduced.

## Previous findings
Fixed — checkout.py:2

## Findings
### [P1] `cart.py:12`
New. Last line omitted.

### [P2] `cart.py:18`
Still open. Total is rounded twice.

## Coverage
Static review."""
    result = reviewer.parse_report(text)
    assert "Fixed" in result["summary"]
    assert [f["line"] for f in result["findings"]] == [12, 18]
    assert result["coverage"] == "Static review."


def test_chat_cannot_replace_review_turn(monkeypatch):
    import conversations

    rpc = conversations.Codex()
    events = iter(
        [
            {
                "method": "turn/completed",
                "params": {
                    "threadId": "t",
                    "turn": {
                        "id": "chat",
                        "status": "completed",
                        "items": [{"type": "agentMessage", "text": "Chat"}],
                    },
                },
            },
            {
                "method": "item/completed",
                "params": {
                    "threadId": "t",
                    "turnId": "r",
                    "item": {"type": "agentMessage", "text": "Review"},
                },
            },
            {
                "method": "turn/completed",
                "params": {
                    "threadId": "t",
                    "turn": {"id": "r", "status": "completed", "items": []},
                },
            },
        ]
    )
    monkeypatch.setattr(rpc, "receive", lambda timeout: next(events))
    assert rpc.wait_review("t", "r") == "Review"


@pytest.mark.parametrize(
    ("width", "action", "strategy"),
    [(82, "followup", "follow"), (144, "review", "fresh")],
)
def test_clickable_inbox_and_back(db, monkeypatch, width, action, strategy):
    ready(db)
    with db:
        db.execute("UPDATE runs SET thread_id='first',pane='p',tab='t'")
    opened = []
    monkeypatch.setattr(dashboard, "open_chat", opened.append)

    async def test_clicks():
        app = dashboard.Dashboard()
        async with app.run_test(size=(width, 34)) as pilot:
            assert await pilot.click("#details")
            assert app.screen.has_class("preview")
            assert await pilot.click("#details")
            assert app.screen.has_class("expanded")
            await pilot.press("left")
            assert not app.screen.has_class("expanded")
            assert await pilot.click("#agent")
            assert opened == [1]
            assert await pilot.click("#mode")
            assert await pilot.click("#fresh")
            assert await pilot.click("#accept")
            assert (
                db.execute("SELECT value FROM health WHERE name='repeat'").fetchone()[0]
                == "fresh"
            )
            assert await pilot.click("#small-post" if width < 116 else "#post")
            await pilot.press("left")
            assert state.inbox(db)[0]["delivery"] == "private"
            assert await pilot.click("#history")
            assert app.archived
            await pilot.press("left")
            assert not app.archived
            assert await pilot.click("#" + action)
            assert db.execute("SELECT strategy FROM requests").fetchone()[0] == strategy

    asyncio.run(test_clicks())


def test_closed_pane_reopens_exact_thread(db, monkeypatch):
    import conversations

    ready(db)
    with db:
        db.execute("UPDATE runs SET thread_id='first',pane='old',tab='stale'")
    calls = []

    def fake(*args):
        calls.append(args)
        if args[:2] == ("pane", "process-info"):
            return {"process_info": {"foreground_processes": [{"argv": ["zsh"]}]}}
        if args[:2] == ("pane", "get"):
            return {"pane": {"workspace_id": "w"}}
        if args[:2] == ("tab", "create"):
            return {"root_pane": {"pane_id": "new"}, "tab": {"tab_id": "live"}}
        return {}

    monkeypatch.setenv("HERDR_PANE_ID", "inbox")
    monkeypatch.setattr(conversations, "herdr", fake)
    monkeypatch.setattr(
        conversations, "launch", lambda pane, thread: calls.append((pane, thread))
    )
    assert conversations.show_thread(db, 1, focus=True) == "new"
    assert ("new", "first") in calls
    assert calls[-1] == ("tab", "focus", "live")


def test_new_manual_and_automatic_prompts_are_pinned(db, monkeypatch):
    state.save_prompt("Check queue retries.")
    state.record(db, pull(), "GitHub", time.time(), schedule=True)
    state.save_prompt("Check shared state.")
    assert db.execute("SELECT prompt FROM runs").fetchone()[0] == "Check queue retries."
    db.execute("UPDATE runs SET status='ready',thread_id='prior'")
    state.request(
        db,
        "manual:test",
        REPO,
        47,
        "Manual",
        time.time(),
        "follow",
        "Check retries again.",
    )
    monkeypatch.setattr(sources, "lookup", lambda *args: pull())
    sources.resolve(db)
    assert tuple(
        db.execute("SELECT prompt,parent_id FROM runs WHERE id=2").fetchone()
    ) == ("Check retries again.", 1)
    assert state.default_prompt() == "Check shared state."
    state.save_prompt(state.BUILTIN_PROMPT)
    assert state.default_prompt() == state.BUILTIN_PROMPT


def test_prompt_editor_drafts_and_arrow_keys(db, monkeypatch):
    import dialogs

    ready(db)
    monkeypatch.setattr(
        dialogs, "suggest_prompt", lambda *args: "Check concurrent updates."
    )

    async def check():
        app = dashboard.Dashboard()
        async with app.run_test(size=(98, 31)) as pilot:
            await pilot.press("e", "right", "right", "left", "enter", "r", "m", "p")
            editor = app.screen.editor
            assert editor.cursor_location == (1, 3)
            assert await pilot.click("#saved")
            assert editor.text == state.BUILTIN_PROMPT
            assert await pilot.click("#suggest")
            await pilot.pause()
            assert editor.text == "Check concurrent updates."
            assert state.default_prompt() == state.BUILTIN_PROMPT
            assert await pilot.click("#undo-suggestion")
            assert editor.text == state.BUILTIN_PROMPT
            editor.load_text("Saved criteria")
            await pilot.press("ctrl+s")
            assert state.default_prompt() == "Saved criteria"
            assert await pilot.click("#prompt")
            app.screen.editor.load_text("Only this PR")
            assert await pilot.click("#once")
            assert (
                db.execute("SELECT prompt FROM requests").fetchone()[0]
                == "Only this PR"
            )
            assert state.default_prompt() == "Saved criteria"

    asyncio.run(check())


def test_mine_is_manual_and_filters_work(db, monkeypatch):
    mine = dict(
        pull(),
        author={"login": state.CONFIG["login"]},
        number=48,
        createdAt="2026-01-01T00:00:00Z",
    )
    monkeypatch.setattr(
        sources, "open_pulls", lambda query: [mine] if query == "author" else [pull()]
    )
    sources.sync(db)
    assert len(state.inbox(db)) == 2
    assert not db.execute("SELECT id FROM runs").fetchone()

    async def check():
        app = dashboard.Dashboard()
        async with app.run_test(size=(112, 32)) as pilot:
            assert await pilot.click("#mine")
            assert [r["number"] for r in app.rows] == [48]
            assert await pilot.click("#others")
            assert [r["number"] for r in app.rows] == [47]
            await pilot.press("left")
            assert len(app.rows) == 2
            await pilot.press("home")
            assert app.selected()["number"] == 47
            await pilot.press("down")
            assert app.selected()["number"] == 48
            await pilot.press("up")
            assert app.selected()["number"] == 47
            assert await pilot.click("#queue", offset=(4, 0))
            assert app.selected()["number"] == 48
            assert await pilot.click("#fold")
            assert len(app.pr_by_id) == 2
            await pilot.press("u")
            assert app.selected() is None
            await pilot.press("u")
            assert app.selected()["number"] == 47

    asyncio.run(check())


@pytest.mark.parametrize("status", ["CLOSED", "MERGED", "OPEN", None])
def test_cleanup_matches_thread_and_preserves_history(db, monkeypatch, status):
    import conversations

    ready(db)
    with db:
        db.execute("UPDATE runs SET pane='owned',thread_id='thread',tab='shared'")
        db.execute(
            "INSERT INTO runs(repo,number,pane,thread_id,tab,status) VALUES(?,47,'reused','other','shared','failed')",
            (REPO,),
        )

    def query(*args):
        return {"repository": {"pr47": dict(pull(), state=status) if status else None}}

    monkeypatch.setattr(sources, "github", query)
    sources.refresh_lifecycle(db)
    closed = []

    def herdr(*args):
        if args[:2] == ("pane", "list"):
            return {"panes": [{"pane_id": "owned"}, {"pane_id": "reused"}]}
        if args[:2] == ("pane", "process-info"):
            argv = [
                "codex",
                "--remote",
                f"unix://{conversations.SOCKET}",
                "resume",
                "thread",
            ]
            return {"process_info": {"foreground_processes": [{"argv": argv}]}}
        assert args[:2] == ("pane", "close")
        closed.append(args[2])

    monkeypatch.setattr(conversations, "herdr", herdr)
    conversations.close_finished_panes(db)
    conversations.close_finished_panes(db)
    terminal = status in ("CLOSED", "MERGED")
    assert closed == (["owned"] if terminal else [])
    assert len(state.inbox(db, archived=terminal)) == 1
    assert db.execute("SELECT report FROM runs WHERE id=1").fetchone()[0] == "One issue"


def test_author_groups_use_github_update_date_and_keep_selection(db):
    ready(db)
    with db:
        state.record(
            db,
            dict(
                pull(),
                number=45,
                updatedAt=(datetime.now(UTC) - timedelta(hours=12)).isoformat(),
            ),
            "Slack",
            1,
        )
        state.record(
            db,
            dict(
                pull(),
                number=46,
                author={"login": "other"},
                updatedAt=(datetime.now(UTC) - timedelta(days=1)).isoformat(),
            ),
            "GitHub",
            2,
        )

    async def check():
        app = dashboard.Dashboard()
        async with app.run_test(size=(90, 26)) as pilot:
            assert [item.id for item in app.table.options] == [
                "author-dev",
                "pr-45",
                "pr-47",
                "author-other",
                "pr-46",
            ]
            assert app.selected()["number"] == 45
            await pilot.press("down")
            assert app.selected()["number"] == 47
            with db:
                state.record(
                    db,
                    dict(pull(), number=48, updatedAt=datetime.now(UTC).isoformat()),
                    "GitHub",
                    3,
                )
            app.refresh_queue()
            await pilot.pause()
            assert app.selected()["number"] == 47
            assert app.table.highlighted == 3
            await pilot.press("down")
            assert app.selected()["number"] == 46
            await pilot.press("home")
            assert app.selected()["number"] == 48

    asyncio.run(check())


@pytest.mark.parametrize("follow", [True, False])
@pytest.mark.parametrize("custom", [None, "Check queue retries in detail."])
def test_review_prompt_and_background_checks_without_pr_description(
    db, monkeypatch, tmp_path, follow, custom
):
    from unittest.mock import MagicMock

    import conversations

    if follow:
        ready(db)
        db.execute("UPDATE runs SET thread_id='previous'")
        state.health(db, "model", "chosen-model")
    pr = dict(pull(), headRefOid="c" * 40, body="PR intent " + "x" * 4000 + "omitted")
    state.record(db, pr, "GitHub", time.time(), schedule=True, prompt=custom)
    state.save_prompt("This later edit should not be used.")
    row = db.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 1").fetchone()
    rpc = MagicMock()
    rpc.__enter__.return_value = rpc
    rpc.call.return_value = {
        "thread": {"id": "thread", "status": {"type": "idle"}},
        "turn": {"id": "turn"},
    }
    rpc.wait_review.return_value = "review"
    monkeypatch.setattr(conversations, "Codex", lambda: rpc)
    monkeypatch.setattr(conversations, "show_thread", lambda *args: None)
    monkeypatch.setattr(conversations, "run", lambda *args: "git")
    stack = "Related open PRs\n#48 on #47: base...head" if custom else ""
    conversations.review_turn(db, row, "cache", "base", tmp_path, stack=stack)
    turn = rpc.__enter__.return_value.call.call_args
    assert turn.args == ("turn/start",)
    assert turn.kwargs.get("model") == ("chosen-model" if follow else None)
    text = turn.kwargs["input"][0]["text"]
    revisions = turn.kwargs["additionalContext"]["review"]["value"]
    if follow:
        expected = (
            custom
            or "Can you review this again now? The author has pushed changes. "
            "Check the latest replies. Flag new issues and anything from the last review that’s still unfixed or out of line with the PR’s intent."
        )
        assert text == expected and "#47" not in text
    elif custom:
        assert text.startswith("Review PR #47.\n\n" + custom)
    else:
        assert text.startswith(state.BUILTIN_PROMPT.replace("#{number}", "#47"))
    checks = revisions if follow else text
    assert "This later edit" not in text
    assert "## Findings" in checks and "## Coverage" in checks
    assert ("Verify each previous finding" in checks) == follow
    assert ("Lead Previous findings with any still-open issues" in checks) == follow
    assert turn.kwargs["cwd"] == str(tmp_path)
    assert turn.kwargs["sandboxPolicy"] == {"type": "readOnly", "networkAccess": False}
    assert pr["headRefOid"] in revisions and "BASE is base" in revisions
    assert "call inspect_pr" in checks
    assert f"inspect_pr with run_id={row['id']}" in revisions
    assert ("Respect explanations of intended behavior" in checks) == follow
    assert pr["headRefOid"] not in text
    assert ("read the full stack first" in checks) == bool(stack)
    assert ("#48 on #47" in revisions) == bool(stack)
    assert "#48" not in text
    calls = str(rpc.call.call_args_list)
    assert "PR intent" not in calls and "One issue" not in calls
    assert not (tmp_path / "pr.json").exists()
    assert not (tmp_path / "review-task.md").exists()


@pytest.mark.parametrize("width", [82, 146])
def test_sidebar_follows_user_focus_only(db, width):
    ready(db)
    with db:
        state.record(
            db, dict(pull(), number=48, title="Another PR"), "GitHub", time.time()
        )

    async def check():
        app = dashboard.Dashboard()
        async with app.run_test(size=(width, 32)) as pilot:
            sidebar = app.query_one("#sidebar")
            assert not sidebar.display
            full_width = app.table.size.width
            assert await pilot.click("#queue", offset=(6, 1))
            assert sidebar.display
            assert sidebar.region.x >= app.table.region.right
            assert app.table.size.width < full_width
            assert app.selected()["number"] == 48
            await pilot.press("down")
            assert app.selected()["number"] == 47
            body = app.query_one("#body")
            assert any(
                "One issue" in body.render_line(y).text for y in range(body.size.height)
            )
            await pilot.press("x")
            assert not app.table.display and sidebar.display
            assert await pilot.click("#back")
            assert app.table.display and sidebar.display
            assert await pilot.click("#back")
            assert not sidebar.display
            assert app.table.size.width == full_width
            with db:
                db.execute("UPDATE pulls SET title='Refreshed' WHERE number=47")
            app.refresh_queue()
            await pilot.pause()
            assert app.selected()["title"] == "Refreshed"
            assert not sidebar.display
            await pilot.press("up")
            assert sidebar.display
            await pilot.press("3")
            assert not sidebar.display
            await pilot.press("right")
            assert sidebar.display
            await pilot.press("u")
            assert not sidebar.display and app.selected() is None
            await pilot.press("right")
            assert not sidebar.display

    asyncio.run(check())


def test_single_line_sidebar_rows_survive_resizing(db):
    with db:
        for n in range(24):
            state.record(
                db,
                dict(pull(), number=n + 1, title="⚡ 修复  fix retries " * 15),
                "GitHub",
                time.time(),
            )

    async def check():
        app = dashboard.Dashboard()
        async with app.run_test(size=(162, 31)) as pilot:
            await pilot.press("right")
            for width in (86, 64, 123, 98, 152):
                await pilot.resize_terminal(width, 30)
                await pilot.pause()
                assert app.query_one("#github").display == (width >= 132)
                assert app.query_one("#compact").display == (width < 132)
                assert app.table.virtual_size.height == app.table.option_count == 25
                assert "#24" in app.table.render_line(1).text
                assert "#23" in app.table.render_line(2).text
                assert "…" in app.table.render_line(1).text
            await pilot.press("left")
            assert app.table.virtual_size.height == 25

    asyncio.run(check())


def test_model_picker_pins_choice_only_after_save(db, monkeypatch):
    from dialogs import Models

    monkeypatch.setattr(
        Models,
        "available",
        staticmethod(lambda: [{"model": "model-one", "displayName": "Model 1"}]),
    )

    async def check():
        app = dashboard.Dashboard()
        async with app.run_test(size=(108, 33)) as pilot:
            await pilot.press("m", "6")
            await app.workers.wait_for_complete()
            assert isinstance(app.screen, Models)
            await pilot.press("down", "right")
            assert app.screen.settings["model"] == "model-one"
            assert not db.execute(
                "SELECT value FROM health WHERE name='model'"
            ).fetchone()
            await pilot.press("y")
            state.record(db, pull(), "GitHub", time.time(), schedule=True)
            state.health(db, "model", "other-model")
            assert db.execute("SELECT model FROM runs").fetchone()[0] == "model-one"

    asyncio.run(check())


def test_github_conversation_preserves_threads_and_paginates(monkeypatch):
    import reader_data

    def api(*args, **kwargs):
        assert "--paginate" in args and "--slurp" in args
        first = {
            "id": 11,
            "body": "first",
            "user": {"login": "owner"},
            "path": "a.py",
            "line": 9,
            "side": "LEFT",
            "created_at": "2026-01-01T10:00:00Z",
        }
        if args[2] == "graphql":
            node = {
                "isResolved": True,
                "isOutdated": False,
                "comments": {"nodes": [{"databaseId": 11}]},
            }
            return json.dumps(
                [
                    {
                        "data": {
                            "repository": {
                                "pullRequest": {"reviewThreads": {"nodes": [node]}}
                            }
                        }
                    }
                ]
            )
        if "/issues/" in args[2]:
            return json.dumps(
                [[{"id": 14, "body": "hello", "user": {"login": "author"}}]]
            )
        if "/reviews" in args[2]:
            return json.dumps(
                [[{"id": 15, "state": "APPROVED", "user": {"login": "reviewer"}}]]
            )
        return json.dumps(
            [
                [first, dict(first, id=12, line=None, original_line=44)],
                [dict(first, id=13, body="reply", in_reply_to_id=11)],
            ]
        )

    monkeypatch.setattr(reader_data, "run", api)
    threads = reader_data.github_discussion(REPO, 47)
    assert len(threads) == 4
    assert [msg[1] for msg in threads[0].messages] == ["first", "reply"]
    assert threads[0].side == "LEFT"
    assert threads[0].resolved is True
    assert any("Outdated" in item.title and item.line is None for item in threads)
    assert any("Approved" in item.title for item in threads)
    data = reader_data.review_discussion(REPO, 47)
    assert data[0]["resolved"] and data[0]["side"] == "LEFT"
    assert [m["body"] for m in data[0]["messages"]] == ["first", "reply"]
    assert {t["kind"] for t in data} == {"Inline", "Comment", "Approved"}


def test_reader_jump_inline_thread_and_revision_progress(db, monkeypatch):
    import reader
    import reader_data
    from reader_data import Change, Comparison, Discussion

    ready(db)
    thread = Discussion("@dev", [("@dev", "Needs a retry")], "app/file.py", 9)
    pr = pull()
    comparison = Comparison(
        None,
        "base",
        pr["headRefOid"],
        [Change("A", "other.py"), Change("M", "app/file.py")],
    )
    monkeypatch.setattr(reader, "lookup", lambda *args: pr)
    monkeypatch.setattr(reader, "compare", lambda *args: comparison)
    monkeypatch.setattr(reader, "github_discussion", lambda *args: [thread])
    monkeypatch.setattr(
        reader_data, "git_diff", lambda *args: b"@@ -8,2 +8,2 @@\n foo\n-old\n+new\n"
    )
    opened = []
    with db:
        db.execute("UPDATE runs SET thread_id='live',pane='p'")
    monkeypatch.setattr(dashboard, "open_chat", opened.append)

    async def check():
        app = dashboard.Dashboard()
        async with app.run_test(size=(124, 34)) as pilot:
            await pilot.press("right")
            assert await pilot.click("#discussion")
            await app.workers.wait_for_complete()
            assert app.screen.mode == "activity"
            assert await pilot.click("#discussion")
            await app.workers.wait_for_complete()
            panel = app.screen
            assert panel.index.option_count == 3
            toolbar = panel.query_one("#more").region
            await pilot.press("down", "left")
            await app.workers.wait_for_complete()
            assert (
                panel.mode == "changes" and panel.query_one("#more").region == toolbar
            )
            await pilot.press("right")
            await app.workers.wait_for_complete()
            assert panel.mode == "discussion" and panel.index.highlighted == 1
            await pilot.press("home", "left")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert panel.index.highlighted_option.id == "1"
            assert panel.code.lines[panel.code.anchor] == (None, 9, "+new")
            assert panel.code.lines[panel.code.anchor + 1] is thread
            await pilot.press("right")
            await app.workers.wait_for_complete()
            assert panel.mode == "discussion" and panel.index.highlighted == 0
            await pilot.press("x")
            assert panel.has_class("wide")
            await pilot.press("left", "left")
            await app.workers.wait_for_complete()
            assert panel.mode == "changes" and not panel.has_class("wide")
            assert await pilot.click("#viewed")
            assert (
                db.execute("SELECT path FROM viewed_files").fetchone()[0]
                == "app/file.py"
            )
            assert await pilot.click("#patch", offset=(3, panel.code.anchor + 1))
            await app.workers.wait_for_complete()
            assert panel.mode == "discussion" and panel.index.highlighted == 0
            await pilot.press("v", "t")
            await app.workers.wait_for_complete()
            assert opened == [1]
            assert panel.viewed == {"app/file.py"}
            comparison.head = "d" * 40
            await pilot.press("ctrl+r")
            await app.workers.wait_for_complete()
            assert not panel.viewed
            await pilot.press("b")
            await app.workers.wait_for_complete()
            assert panel.full
            assert await pilot.click("#reader-index", offset=(2, 2))
            await app.workers.wait_for_complete()
            assert panel.index.highlighted_option.id == "0"
            assert await pilot.click("#reader-index", offset=(2, 0))
            assert panel.index.highlighted is None
            assert await pilot.click("#reader-index", offset=(2, 0))
            await app.workers.wait_for_complete()
            assert panel.index.highlighted_option.id == "0"
            await pilot.press("x")
            assert panel.has_class("wide")
            await pilot.press("left")
            assert panel.mode == "changes" and not panel.has_class("wide")
            await pilot.press("left")
            assert app.screen.has_class("preview")
            assert db.execute("select state from deliveries").fetchone()[0] == "private"

    asyncio.run(check())


def test_patch_preserves_whitespace_and_never_anchors_old_review(monkeypatch):
    import reader_data
    from reader_data import Change, Comparison, Discussion, patch

    diff = Comparison(None, "base", "current", [])
    old = Discussion("old", [], "x", 3, head="before")
    left = Discussion("current", [], "x", 1, "LEFT")
    monkeypatch.setattr(
        reader_data, "git_diff", lambda *args: b"@@ -1 +3 @@\n-old\n+new  \n"
    )
    lines, _, anchor, adds, dels = patch(diff, Change("M", "x"), [old, left], left)
    assert old not in lines
    assert lines[anchor] == (1, None, "-old") and lines[anchor + 1] is left
    assert lines[-1] == (None, 3, "+new  ")
    assert adds == dels == 1


def test_recent_filter_uses_github_activity_and_leaves_history_intact(db, monkeypatch):
    now = datetime.now(UTC)
    stale = dict(
        pull(), number=50, updatedAt=(now - timedelta(days=4, seconds=1)).isoformat()
    )
    with db:
        state.record(db, stale, "Slack", time.time())
        state.record(
            db,
            dict(
                pull(),
                number=51,
                updatedAt=(now - timedelta(days=3, hours=23)).isoformat(),
            ),
            "GitHub",
            1,
        )
        state.record(db, dict(stale, number=52), "GitHub", 1)
        db.execute("UPDATE pulls SET archived=1 WHERE number=52")

    async def check():
        app = dashboard.Dashboard()
        async with app.run_test(size=(94, 30)) as pilot:
            assert [r["number"] for r in app.rows] == [51]
            assert app.hidden_count == 1
            assert await pilot.click("#recent")
            assert [r["number"] for r in app.rows] == [51, 50]
            await pilot.press("l", "h")
            assert [r["number"] for r in app.rows] == [52]
            await pilot.press("left")
            assert [r["number"] for r in app.rows] == [51]
            fresh = dict(stale, updatedAt=datetime.now(UTC).isoformat())
            monkeypatch.setattr(
                sources, "github", lambda *args: {"repository": {"pr50": fresh}}
            )
            sources.refresh_lifecycle(db)
            app.refresh_queue()
            assert [r["number"] for r in app.rows] == [50, 51]
            assert not db.execute("SELECT id FROM runs").fetchone()

    asyncio.run(check())


@pytest.mark.parametrize(
    "block", ["own", "closed", "draft", "changed", "pending", "approved", None]
)
def test_approve_is_commit_pinned_and_never_includes_saved_comments(monkeypatch, block):
    import delivery

    pr = pull()
    head = pr["headRefOid"]
    reviews = []
    if block == "own":
        pr["author"]["login"] = state.CONFIG["login"]
    elif block == "closed":
        pr["state"] = "CLOSED"
    elif block == "draft":
        pr["isDraft"] = True
    elif block == "changed":
        pr["headRefOid"] = "z" * 40
    elif block in ("pending", "approved"):
        reviews.append(
            {
                "state": block.upper(),
                "user": {"login": state.CONFIG["login"]},
                "commit_id": head,
            }
        )
    writes = []

    def fake_run(*args, **kwargs):
        if "--paginate" in args:
            return json.dumps([reviews])
        assert args[2] == f"repos/{REPO}/pulls/47/reviews"
        writes.append(json.loads(kwargs["input"]))
        return json.dumps({"state": "APPROVED", "commit_id": head})

    monkeypatch.setattr(delivery, "run", fake_run)
    monkeypatch.setattr(delivery, "lookup", lambda *args: pr)
    if block:
        with pytest.raises(ValueError):
            delivery.approve(REPO, 47, head)
        assert writes == []
    else:
        delivery.approve(REPO, 47, head)
        assert writes == [{"event": "APPROVE", "commit_id": head}]


def test_merge_status_separates_conflicts_from_approval(db, monkeypatch):
    ready(db)
    pr = dict(
        pull(),
        mergeable="CONFLICTING",
        mergeStateStatus="UNKNOWN",
        totalCommentsCount=3,
        statusCheckRollup={"state": "SUCCESS"},
        reviewDecision="APPROVED",
        viewerLatestReview={"state": "APPROVED", "commit": {"oid": "a" * 40}},
    )
    monkeypatch.setattr(sources, "github", lambda *args: {"repository": {"pr47": pr}})
    sources.refresh_lifecycle(db)
    row = state.inbox(db)[0]
    assert row["comment_count"] == 3
    status = dashboard.merge_detail(row).plain
    assert "Conflicts" in status and "success" in status and "You approved" in status
    pr.update(headRefOid="d" * 40, mergeable="MERGEABLE", mergeStateStatus="CLEAN")
    sources.refresh_lifecycle(db)
    row = state.inbox(db)[0]
    assert not row["my_review"] and dashboard.merge_status(row)[0] == "Mergeable"


@pytest.mark.parametrize("classic", [False, True])
def test_comment_click_opens_right_pr_and_approval_needs_confirmation(
    db, monkeypatch, classic
):
    import reader
    from dialogs import Confirm
    from reader_data import Discussion

    ready(db)
    with db:
        state.record(db, dict(pull(), number=46), "GitHub", time.time())
        db.execute("UPDATE pulls SET comment_count=2,merge_state='CLEAN'")
    writes = []
    threads = [
        Discussion("@ada", [("@ada", "Please check retries")]),
        Discussion("@jo", [("@jo", "Looks good")]),
    ]
    monkeypatch.setattr(reader, "lookup", lambda repo, n: dict(pull(), number=n))
    monkeypatch.setattr(dashboard, "github_discussion", lambda *args: threads)
    monkeypatch.setattr(reader, "github_discussion", lambda *args: threads)
    monkeypatch.setattr(dashboard, "approve", lambda *args: writes.append(args))

    async def check():
        app = dashboard.Dashboard()
        async with app.run_test(size=(154, 38)) as pilot:
            assert app.focus_list
            if classic:
                assert await pilot.click("#view")
                assert not app.focus_list
            await pilot.press("g")
            assert isinstance(app.screen, Confirm)
            await pilot.press("left")
            assert writes == []
            x = 0
            for segment in app.table.render_line(2):
                if segment.style.meta.get("discussion"):
                    break
                x += segment.cell_length
            assert await pilot.click("#queue", offset=(x + 1, 2))
            await app.workers.wait_for_complete()
            assert isinstance(app.screen, reader.Reader)
            assert app.screen.row["number"] == 46
            assert app.screen.comments[:2] == threads
            assert await pilot.click("#more")
            assert await pilot.click("#approve")
            assert isinstance(app.screen, Confirm)
            assert "aaaaaaaaaaaa" in app.screen.preview
            assert writes == []
            await pilot.press("y")
            await app.workers.wait_for_complete()
            assert writes == [(REPO, 46, "a" * 40)]
            assert (
                db.execute("SELECT my_review FROM pulls WHERE number=46").fetchone()[0]
                == "APPROVED"
            )
            await pilot.click("#return")
            await pilot.press("up")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert (
                "Please check retries"
                in app.query_one("#snippets").children[0].body.plain
            )
            assert await pilot.click(
                app.query_one("#snippets").children[1], offset=(1, 0)
            )
            await app.workers.wait_for_complete()
            assert app.screen.index.highlighted_option.id == "1"
            await pilot.click("#return")
            await pilot.press("left", "g", "y")
            assert writes[-1] == (REPO, 47, "a" * 40)
            assert db.execute("SELECT state FROM deliveries").fetchone()[0] == "private"

    asyncio.run(check())


@pytest.mark.parametrize("count", [3, 0, None])
def test_arrows_open_reader_and_restore_sidebar(db, monkeypatch, count):
    import reader
    from reader_data import Comparison, Discussion

    with db:
        state.record(db, pull(), "GitHub", time.time())
        db.execute("UPDATE pulls SET comment_count=?", (count,))
    threads = [Discussion("@dev", [("@dev", "Please check")])] if count else []
    monkeypatch.setattr(reader, "lookup", lambda *args: pull())
    monkeypatch.setattr(
        reader, "compare", lambda *args: Comparison(None, "base", "head", [])
    )
    monkeypatch.setattr(reader, "github_discussion", lambda *args: threads)
    monkeypatch.setattr(dashboard, "github_discussion", lambda *args: threads)

    async def check():
        app = dashboard.Dashboard()
        async with app.run_test(size=(82, 33)) as pilot:
            await pilot.press("right")
            assert app.screen.has_class("preview")
            assert str(app.query_one("#changes").label).startswith("→")
            await pilot.press("right")
            await app.workers.wait_for_complete()
            assert isinstance(app.screen, reader.Reader)
            assert app.screen.mode == "changes"
            await pilot.press("right")
            await app.workers.wait_for_complete()
            assert app.screen.mode == "activity"
            await pilot.press("right")
            await app.workers.wait_for_complete()
            assert app.screen.mode == "discussion"
            await pilot.press("right")
            assert app.screen.has_class("wide")
            await pilot.press("left", "left")
            await app.workers.wait_for_complete()
            assert app.screen.mode == "changes"
            await pilot.press("left")
            assert app.screen.has_class("preview")
            assert app.selected()["number"] == 47
            assert app.focused is app.table
            await pilot.press("left")
            assert not app.screen.has_class("preview")
            assert await pilot.click("#quick-discussion")
            await app.workers.wait_for_complete()
            assert app.screen.mode == "activity"
            await pilot.press("tab")
            await app.workers.wait_for_complete()
            assert app.screen.mode == "changes"
            await pilot.press("left")
            assert not app.screen.has_class("preview")

    asyncio.run(check())


@pytest.mark.parametrize("completed", [True, False])
@pytest.mark.parametrize("view", ["inbox", "sidebar", "reader"])
def test_enter_uses_latest_completed_conversation(db, monkeypatch, completed, view):
    import reader

    monkeypatch.setattr(reader, "lookup", lambda *args: pull())
    monkeypatch.setattr(reader, "github_discussion", lambda *args: [])
    with db:
        state.record(db, pull(), "GitHub", time.time())

    async def check():
        app = dashboard.Dashboard()
        async with app.run_test(size=(104, 32)) as pilot:
            if view == "sidebar":
                await pilot.press("right")
            elif view == "reader":
                await pilot.press("c")
                await app.workers.wait_for_complete()
            if completed:
                ready(db)
                with db:
                    db.execute("UPDATE runs SET thread_id='saved'")
            await pilot.press("enter", "enter")
            requests = db.execute(
                "SELECT strategy FROM requests WHERE source='Manual'"
            ).fetchall()
            assert [r[0] for r in requests] == ["follow" if completed else "fresh"]
            if completed:
                monkeypatch.setattr(sources, "lookup", lambda *_: pull())
                sources.resolve(db)
                prompt = db.execute(
                    "SELECT prompt FROM runs WHERE parent_id=1"
                ).fetchone()[0]
                assert "pushed changes" not in prompt
                assert "Check the latest replies" in prompt

    asyncio.run(check())


def test_thread_filters_find_and_file_jump(db, monkeypatch):
    import reader
    import reader_data
    from reader_data import Change, Comparison, Discussion

    with db:
        state.record(db, pull(), "GitHub", time.time())
    threads = [
        Discussion("@ada", [("@ada", "Done")], "old.py", 2, resolved=True),
        Discussion(
            "@bob",
            [("@bob", "Add tests"), ("@kim", "review")],
            "app.py",
            9,
            resolved=False,
            hunk="+nine",
        ),
        Discussion("@other", [("@other", "summary")]),
    ]
    monkeypatch.setattr(reader, "github_discussion", lambda *args: threads)
    monkeypatch.setattr(reader, "lookup", lambda *args: pull())
    monkeypatch.setattr(
        reader,
        "compare",
        lambda *args: Comparison(None, "base", "head", [Change("M", "app.py")]),
    )
    monkeypatch.setattr(
        reader_data, "git_diff", lambda *args: b"@@ -8,2 +8,2 @@\n a\n-old\n+nine\n"
    )

    async def check():
        app = dashboard.Dashboard()
        async with app.run_test(size=(102, 35)) as pilot:
            await pilot.press("c")
            await app.workers.wait_for_complete()
            r = app.screen
            await pilot.press("right")
            await app.workers.wait_for_complete()
            assert await pilot.click("#unresolved")
            assert r.index.option_count == 1
            assert r.index.highlighted_option.id == "1"
            assert await pilot.click("#all")
            assert await pilot.click("#prev")
            assert r.index.highlighted_option.id == "0"
            assert await pilot.click("#next")
            assert r.index.highlighted_option.id == "1"
            await pilot.press("slash")
            assert r.search.has_focus
            await pilot.press("k", "i", "m", "left", "right", "enter")
            assert r.search.value == "kim"
            assert r.index.option_count == 1 and r.index.has_focus
            assert not db.execute(
                "SELECT 1 FROM requests WHERE source='Manual'"
            ).fetchone()
            await pilot.press("left")
            await app.workers.wait_for_complete()
            assert r.mode == "changes"
            assert r.code.lines[r.code.anchor] == (None, 9, "+nine")
            await pilot.press("right")
            await app.workers.wait_for_complete()
            assert await pilot.click("#all")
            assert await pilot.click("#file")
            await pilot.resize_terminal(68, 30)
            await pilot.pause()
            assert r.search.size.width >= 8
            assert r.index.option_count == 1 and r.index.highlighted_option.id == "1"
            await pilot.press("slash", "z", "z")
            assert not r.index.option_count
            await pilot.press("escape")
            assert app.screen is r and r.index.option_count == 1

    asyncio.run(check())


def test_timeline_order_and_review_grouping():
    from activity import timeline_entries
    from reader_data import Discussion

    threads = [
        Discussion(
            "inline",
            [("@a", "one"), ("@b", "two")],
            "x.py",
            2,
            created_at="2026-01-01",
            review_id=42,
        ),
        Discussion(
            "general", [("@c", "comment")], created_at="2026-01-04", url="issue-1"
        ),
        Discussion(
            "older",
            [("@c", "older")],
            "deleted.py",
            created_at="2026-01-02",
            review_id=27,
        ),
        Discussion("private", [("Codex", "private")], "x.py", 4, head="abcdef"),
    ]
    events = [
        {"event": "commented", "created_at": "2026-01-04", "html_url": "issue-1"},
        {"event": "reviewed", "id": 42, "submitted_at": "2026-01-03"},
        {"event": "committed", "committer": {"date": "2026-01-01"}},
    ]
    ordered = timeline_entries(events, threads)
    assert [
        (item.get("event"), index, inline) for date, item, index, inline in ordered
    ] == [
        ("committed", None, []),
        (None, 2, []),
        ("reviewed", None, [0]),
        ("commented", 1, []),
    ]
    assert len(timeline_entries([], threads)) == 3


def test_activity_links_and_navigation(db, monkeypatch):
    import reader
    import reader_data
    from reader_data import Change, Comparison, Discussion

    with db:
        state.record(db, pull(), "GitHub", time.time())
    thread = Discussion(
        "@ada", [("@ada", "Please fix"), ("@dev", "Fixed")], "a.py", 9, review_id=12
    )
    monkeypatch.setattr(reader, "lookup", lambda *args: pull())
    monkeypatch.setattr(reader, "github_discussion", lambda *args: [thread])
    monkeypatch.setattr(
        reader,
        "compare",
        lambda *args: Comparison(None, "base", "head", [Change("M", "a.py")]),
    )
    monkeypatch.setattr(
        reader_data, "git_diff", lambda *args: b"@@ -8,2 +8,2 @@\n a\n-old\n+nine\n"
    )
    calls = []

    def events(endpoint):
        calls.append(endpoint)
        return [
            {
                "event": "committed",
                "sha": "aaa",
                "message": "Fix",
                "committer": {"date": "2026-01-02"},
            }
        ] * 20 + [
            {
                "event": "reviewed",
                "id": 12,
                "state": "approved",
                "submitted_at": "2026-01-03",
                "user": {"login": "ada"},
            }
        ]

    monkeypatch.setattr(reader, "github_pages", events)

    async def check():
        app = dashboard.Dashboard()
        async with app.run_test(size=(118, 36)) as pilot:
            await pilot.press("c")
            await app.workers.wait_for_complete()
            await pilot.pause()
            r = app.screen
            assert (
                r.mode == "activity" and r.feed.has_focus and len(r.feed.children) == 23
            )
            assert r.feed.region.y == 1
            assert not r.query_one("#reader-foot").display
            assert await pilot.click("#more")
            assert await pilot.click("#expand")
            await pilot.pause()
            assert r.feed.region.y == 0
            assert not r.query_one("#reader-nav").display
            await pilot.press("escape")
            assert app.screen is r and r.feed.region.y == 1
            await pilot.press("x", "x")
            assert r.feed.region.y == 1
            assert await pilot.click("#more")
            assert await pilot.click("#latest")
            await pilot.pause()
            assert r.feed.scroll_y > 0
            card = r.feed.children[-1].children[0]

            async def click_link(key):
                for y in range(card.size.height):
                    x = 0
                    for segment in card.render_line(y):
                        if segment.style and key in segment.style.meta:
                            assert await pilot.click(
                                card,
                                offset=(x + card.gutter.left + 1, y + card.gutter.top),
                            )
                            await app.workers.wait_for_complete()
                            return
                        x += segment.cell_length
                pytest.fail(f"Missing {key}")

            await click_link("diff")
            assert r.mode == "changes" and r.code.lines[r.code.anchor] == (
                None,
                9,
                "+nine",
            )
            await pilot.press("right")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert r.mode == "activity" and r.feed.scroll_y > 0
            await click_link("thread")
            assert r.mode == "discussion" and r.index.highlighted == 0
            await pilot.press("c")
            await app.workers.wait_for_complete()
            assert await pilot.click("#more")
            assert await pilot.click("#beginning")
            await pilot.pause()
            assert r.feed.scroll_y == 0
            assert calls == ["example/project/issues/47/timeline"]
            await pilot.press("slash")
            await app.workers.wait_for_complete()
            assert r.search.has_focus

    asyncio.run(check())


def test_screenshot_sources_include_replies_and_reviews(monkeypatch):
    import reader_data

    urls = [f"https://github.com/user-attachments/assets/{i:036d}" for i in range(3)]
    inline = [
        {"id": 10, "path": "a.py"},
        {
            "id": 11,
            "path": "a.py",
            "in_reply_to_id": 10,
            "body": f"![proof]({urls[0]})",
        },
    ]
    general = [{"id": 12, "body": f'<img src="{urls[1]}">'}]
    reviews = [{"id": 13, "body": urls[2], "state": "COMMENTED"}]
    results = {
        f"{REPO}/pulls/47/comments": inline,
        f"{REPO}/issues/47/comments": general,
        f"{REPO}/pulls/47/reviews": reviews,
    }
    monkeypatch.setattr(reader_data, "github_pages", results.get)
    monkeypatch.setattr(reader_data, "thread_states", lambda *_: {})
    topics = reader_data.github_discussion(REPO, 47)
    assert {
        url: src for topic in topics for url, src in topic.image_sources.items()
    } == {
        urls[0]: "pulls/comments/11",
        urls[1]: "issues/comments/12",
        urls[2]: "pulls/47/reviews/13",
    }


def test_media_table_checklist_and_literal_code():
    from rich.console import Console

    from discussion import Prose
    from media import Attachment, parts

    body = Prose("""- [x] done
- [ ] to do

| Check | Result |
| --- | --- |
| UI | passed |

`![sample](https://example.org/example.png)`

```
<img src="https://example.org/image.png">
```
""")
    assert list(parts(body)) == [body]
    console = Console(width=60)
    with console.capture() as output:
        console.print(body)
    text = output.get()
    assert "☑ done" in text and "☐ to do" in text
    assert "╭" in text and "│ Result │" in text
    assert not any(
        isinstance(p, Attachment) for p in parts(Prose("![no](file:///etc/hosts)"))
    )


def test_thumbnail_limits_and_credentials(monkeypatch):
    from io import BytesIO

    from PIL import Image

    import media

    asset = "a" * 36
    url = f"https://github.com/user-attachments/assets/{asset}"
    signed = (
        f"https://private-user-images.githubusercontent.com/img/{asset}.png?jwt=sample"
    )
    calls = []

    class Opener:
        def open(self, src, timeout):
            calls.append(src)
            return BytesIO(data.getvalue())

    data = BytesIO()
    Image.new("RGB", (1200, 630)).save(data, "PNG")
    monkeypatch.setattr(media, "build_opener", lambda _: Opener())
    monkeypatch.setattr(
        media,
        "run",
        lambda *args, **opts: json.dumps({"body_html": f'<img src="{signed}">'}),
    )
    for target in [
        "https://external.example/a",
        "https://raw.githubusercontent.com@other.example/path",
        "http://raw.githubusercontent.com/path",
    ]:
        with pytest.raises(ValueError):
            media.thumbnail(REPO, "pulls/47", target)
    assert not calls
    assert media.thumbnail(REPO, "pulls/47", url).size == (960, 504)
    assert media.thumbnail(REPO, "pulls/47", url).size == (960, 504)
    assert calls == [signed]
    monkeypatch.setattr(media, "MAX_BYTES", 5)
    with pytest.raises(ValueError, match="Large"):
        media.thumbnail(REPO, "pulls/48", url)
    media.thumbnail.cache_clear()


def test_visible_pr_images_and_badge_buttons(db, monkeypatch):
    from PIL import Image

    import media
    import reader

    with db:
        state.record(db, pull(), "GitHub", time.time())
    url = "https://github.com/user-attachments/assets/" + "b" * 36
    badge = '<a href="https://example.org/proof"><img src="https://external.example/badge" alt="Proof"></a>'
    body = badge + "\n\n" + ("Text\n\n" * 30) + f"![proof shot]({url})"
    monkeypatch.setattr(reader, "lookup", lambda *_: {**pull(), "body": body})
    monkeypatch.setattr(reader, "github_discussion", lambda *_: [])
    calls = []

    def fetch(*args):
        calls.append(args)
        return Image.new("RGB", (400, 200))

    monkeypatch.setattr(media, "thumbnail", fetch)
    opened = []

    async def check():
        app = dashboard.Dashboard()
        async with app.run_test(size=(100, 32)) as pilot:
            await pilot.press("c")
            await app.workers.wait_for_complete()
            await pilot.pause()
            r = app.screen
            link, shot = r.feed.query(media.Attachment)
            assert not calls and link.preview is None and shot.pending
            with monkeypatch.context() as patch:
                patch.setattr(media.subprocess, "Popen", opened.append)
                assert await pilot.click(link.query_one(media.PreviewButton))
                await pilot.pause()
                assert opened == [[OPEN, "https://example.org/proof"]]
                r.feed.scroll_end(animate=False)
                await pilot.pause()
                await app.workers.wait_for_complete()
                await pilot.pause()
                assert calls == [(REPO, "pulls/47", url)]
                assert shot.preview.image and shot.preview.region.height > 0
                assert await pilot.click(shot.preview)
                await pilot.pause()
                assert opened[-1] == [OPEN, url]
            await pilot.press("right")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert r.mode == "discussion"
            assert len(r.query_one("#messages").query(media.Attachment)) == 2
            await pilot.press("c")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert r.mode == "activity" and shot.preview.image

    asyncio.run(check())


def test_avatars_use_only_github_and_reuse_photos(monkeypatch):
    from io import BytesIO

    from PIL import Image

    import avatars

    calls = []
    data = BytesIO()
    Image.new("RGB", (420, 420), "red").save(data, "PNG")

    class CDN:
        def open(self, url, timeout):
            calls.append(url)
            return BytesIO(data.getvalue())

    monkeypatch.setattr(avatars, "build_opener", lambda _: CDN())
    assert avatars.fetch_avatar("other.example/track", 0) is None
    assert avatars.fetch_avatar("../../track", 0) is None

    async def check():
        cache = avatars.Avatars()
        results = await asyncio.gather(*(cache.image("dev") for _ in range(8)))
        assert all(p is results[0] for p in results)
        assert results[0].size == (64, 64)
        assert results[0].getbbox() == (0, 0, 64, 64)
        assert results[0].getpixel((0, 0))[3] == 0
        assert await cache.image("dev") is results[0]

    asyncio.run(check())
    assert calls == ["https://avatars.githubusercontent.com/dev?s=64"]
    avatars.fetch_avatar.cache_clear()


def test_portrait_tooltip_and_reply_click(db, monkeypatch):
    from PIL import Image
    from rich.text import Text

    import avatars
    import reader
    from discussion import short_title

    class Photo:
        def __init__(self, image, width, height):
            assert (image.size, width, height) == ((64, 90), 3, 2)

        def __rich_console__(self, console, options):
            yield Text("img\nimg")

        def cleanup(self):
            pass

    monkeypatch.setattr(avatars, "TGPImage", Photo)
    monkeypatch.setattr(avatars, "RenderImage", Photo)

    def fetch(key, hour):
        return Image.new("RGBA", (64, 64)) if key == "longreviewername" else None

    monkeypatch.setattr(avatars, "fetch_avatar", fetch)
    with db:
        state.record(db, pull(), "GitHub", time.time())
    thread = reader.Discussion(
        "@LongReviewerName  ·  Inline",
        [("@LongReviewerName  ·  10:30", "Can you check?"), ("@dev  ·  10:33", "Yes")],
        "foo.py",
        4,
    )
    assert short_title(thread) == "LN   10:30"
    monkeypatch.setattr(reader, "lookup", lambda *_: pull())
    monkeypatch.setattr(reader, "github_discussion", lambda *_: [thread])

    async def check():
        app = dashboard.Dashboard()
        async with app.run_test(size=(74, 32)) as pilot:
            await pilot.press("c")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            screen = app.screen
            _, root, reply = screen.feed.query(avatars.AuthorPost)
            assert root.photo and not reply.photo
            assert "img" in root.render_line(0).text
            assert "LongReviewerName" not in root.render_line(0).text
            assert "Author" in reply.render_line(0).text
            assert await pilot.hover(root, offset=(1, 0))
            assert "@LongReviewerName" in str(root.tooltip)
            assert await pilot.click(reply, offset=(1, 0))
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert screen.mode == "discussion" and screen.index.highlighted == 0
            assert len(screen.query_one("#messages").query(avatars.AuthorPost)) == 2

    asyncio.run(check())


@pytest.mark.parametrize(
    "link", [URL, f"<{URL}>", f"<{URL}|github.com/{REPO}/pull/47>", URL + "/files"]
)
def test_dm_link_only_enters_inbox_then_explicit_ask_queues(
    db, monkeypatch, tmp_path, link
):
    monkeypatch.setattr(sources, "lookup", lambda *_: pull())
    event = message(link)
    path = tmp_path / "slack-payload.json"
    for _ in range(2):
        path.write_text(json.dumps(event))
        sources.ingest(db, path)
        sources.resolve(db)
    (row,) = state.inbox(db)
    assert (row["source"], row["status"], row["number"]) == ("Slack", "waiting", 47)
    assert not db.execute("SELECT 1 FROM runs").fetchone()
    assert db.execute("SELECT count(*) FROM requests").fetchone()[0] == 1
    path.write_text(json.dumps(message(f"ptal {link}", ts="1800000000.000111")))
    sources.ingest(db, path)
    sources.resolve(db)
    assert [r["status"] for r in state.inbox(db)] == ["queued"]


@pytest.mark.parametrize(
    "changes",
    [
        {"channel": "C123"},
        {"user": "UME"},
        {"bot_id": "B123"},
        {"team_id": "TOTHER"},
        {"subtype": "message_changed"},
    ],
)
def test_bare_links_still_require_a_human_dm(changes):
    assert not list(sources.dm_requests(message(URL, **changes), SLACK))


def test_inbox_portraits_keep_headers_clickable_and_one_line(db, monkeypatch):
    from PIL import Image
    from rich.text import Text

    import avatars

    class Photo:
        def __init__(self, image, width, height):
            assert (image.size, width, height) == ((64, 64), 2, 1)

        def __rich_console__(self, console, options):
            yield Text("◉◉")

        def cleanup(self):
            pass

    monkeypatch.setattr(avatars, "TGPImage", Photo)
    monkeypatch.setattr(avatars, "RenderImage", Photo)
    monkeypatch.setattr(
        avatars,
        "fetch_avatar",
        lambda key, hour: (
            Image.new("RGBA", (64, 64)) if key == "longreviewername" else None
        ),
    )
    with db:
        state.record(
            db,
            dict(pull(), author={"login": "LongReviewerName"}),
            "GitHub",
            time.time(),
        )
        state.record(
            db,
            dict(pull(), number=48, author={"login": state.CONFIG["login"]}),
            "Mine",
            time.time(),
        )

    async def check():
        app = dashboard.Dashboard()
        async with app.run_test(size=(80, 25)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            table = app.table
            assert table.virtual_size.height == table.option_count == 4
            assert "◉◉  1 PR" in table.render_line(0).text
            assert "LongReviewerName" not in table.render_line(0).text
            assert "You" in table.render_line(2).text
            assert await pilot.hover(table, offset=(4, 0))
            assert str(table.tooltip) == "@LongReviewerName"
            assert await pilot.click(table, offset=(4, 0))
            assert "LongReviewerName" in app.collapsed
            assert "▸" in table.render_line(0).text and table.option_count == 3
            await pilot.click(table, offset=(4, 0))
            assert table.option_count == 4
            await pilot.press("home", "right")
            await pilot.pause()
            assert "◉◉  1 PR" in table.render_line(0).text
            assert "#47" in table.render_line(1).text
            assert table.virtual_size.height == 4

    asyncio.run(check())


def pending_fixture(db, monkeypatch):
    import delivery

    ready(db)
    head = pull()["headRefOid"]
    review = {
        "id": 49,
        "state": "PENDING",
        "commit_id": head,
        "body": f"Updated summary\n\n<!-- herdr-reviews:{head} -->",
        "user": {"login": state.CONFIG["login"]},
    }
    comment = {"id": 3, "path": "code.py", "position": 3, "body": "Edited inline note"}
    monkeypatch.setattr(delivery, "lookup", lambda *_: pull())
    monkeypatch.setattr(
        delivery,
        "pages",
        lambda url: [comment] if url.endswith("/comments") else [review],
    )
    with db:
        db.execute("UPDATE deliveries SET state='draft'")
    return review, comment


@pytest.mark.parametrize("width,button", [(82, "#small-post"), (150, "#post")])
def test_post_pending_previews_current_draft_and_submits_once(
    db, monkeypatch, width, button
):
    import delivery
    from dialogs import Confirm

    review, comment = pending_fixture(db, monkeypatch)
    writes = []

    def submit(endpoint, payload):
        writes.append((endpoint, payload))
        return {**review, "state": "COMMENTED"}

    monkeypatch.setattr(delivery, "submit", submit)

    async def check():
        app = dashboard.Dashboard()
        async with app.run_test(size=(width, 33)) as pilot:
            assert await pilot.click(button)
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert isinstance(app.screen, Confirm)
            assert (
                "Updated summary" in app.screen.preview
                and comment["body"] in app.screen.preview
            )
            assert "herdr-reviews:" not in app.screen.preview
            await pilot.press("left")
            assert not writes and state.inbox(db)[0]["delivery"] == "draft"
            await pilot.press("p")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert isinstance(app.screen, Confirm)
            await pilot.press("y")
            await app.workers.wait_for_complete()
            assert writes == [
                (
                    f"repos/{REPO}/pulls/47/reviews/49/events",
                    {"event": "COMMENT", "body": review["body"]},
                )
            ]
            assert state.inbox(db)[0]["delivery"] == "posted"
            assert not app.query_one(button).display

    asyncio.run(check())


@pytest.mark.parametrize(
    "change",
    [
        "id",
        "commit",
        "comment",
        "summary",
        "submitted",
        "author",
        "new_head",
        "missing",
    ],
)
def test_changed_or_foreign_draft_cannot_be_sent(db, monkeypatch, change):
    import delivery

    review, comment = pending_fixture(db, monkeypatch)
    delivery.refresh_drafts(db)
    row = state.inbox(db)[0]
    assert row["review_id"] == 49
    draft = delivery.pending_draft(row)
    monkeypatch.setattr(
        delivery, "submit", lambda *_: pytest.fail("Unexpected submission")
    )
    if change == "id":
        review["id"] = 50
    if change == "commit":
        review["commit_id"] = "c" * 40
    if change == "comment":
        comment["body"] = "new text"
    if change == "summary":
        review["body"] = "new body"
    if change == "submitted":
        review["state"] = "COMMENTED"
    if change == "author":
        review["user"]["login"] = "other"
    if change == "new_head":
        monkeypatch.setattr(
            delivery, "lookup", lambda *_: dict(pull(), headRefOid="c" * 40)
        )
    if change == "missing":
        monkeypatch.setattr(delivery, "pages", lambda _: [])
    with pytest.raises(RuntimeError):
        delivery.publish(db, 1, "post", draft)
    with pytest.raises(ValueError):
        delivery.publish(db, 1, "post")
    assert state.inbox(db)[0]["delivery"] == "draft"


def test_github_sync_tracks_review_id_after_marker_removed(db, monkeypatch):
    import delivery

    review, _ = pending_fixture(db, monkeypatch)
    with db:
        db.execute("UPDATE deliveries SET state='private'")
    monkeypatch.setattr(delivery, "my_reviews", lambda _: [])
    monkeypatch.setattr(delivery, "submit", lambda *_: review)
    assert delivery.publish(db, 1, "draft") == "draft"
    assert state.inbox(db)[0]["review_id"] == 49
    review.update(state="COMMENTED", body="")
    monkeypatch.setattr(delivery, "my_reviews", lambda _: [review])
    delivery.refresh_drafts(db)
    assert state.inbox(db)[0]["delivery"] == "posted"


def test_legacy_submission_requires_matching_inline_comments(db, monkeypatch):
    import delivery

    review, comment = pending_fixture(db, monkeypatch)
    review.update(state="COMMENTED", body="", submitted_at="2026-01-01T00:00:00Z")
    with db:
        db.execute(
            "UPDATE deliveries SET payload=?",
            (json.dumps({"comments": [dict(comment, body="other")]}),),
        )
    delivery.refresh_drafts(db)
    assert state.inbox(db)[0]["delivery"] == "unverified"
    comment["body"] = "other"
    delivery.refresh_drafts(db)
    row = state.inbox(db)[0]
    assert (row["delivery"], row["review_id"]) == ("posted", 49)


def test_refresh_button_and_shortcut_preserve_selection(db, monkeypatch):
    ready(db)
    calls = []

    def refresh():
        calls.append("sync")
        other = state.connect()
        with other:
            other.execute(
                "UPDATE pulls SET title=?,merge_state='CLEAN' WHERE number=47",
                (f"new {len(calls)}",),
            )
        other.close()

    monkeypatch.setattr(dashboard, "refresh_now", refresh)

    async def check():
        app = dashboard.Dashboard()
        async with app.run_test(size=(90, 32)) as pilot:
            await pilot.press("right")
            app.comment_cache["stale"] = []
            assert await pilot.click("#sync")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert app.selected()["title"] == "new 1" and app.screen.has_class(
                "preview"
            )
            assert "stale" not in app.comment_cache
            await pilot.press("ctrl+r")
            await app.workers.wait_for_complete()
            assert app.selected()["title"] == "new 2"
            assert not app.query_one("#sync").disabled

    asyncio.run(check())


def test_chat_recognizes_migrated_socket_only_for_same_thread(tmp_path, monkeypatch):
    import conversations

    socket = tmp_path / "codex.sock"
    alias = tmp_path / "old.sock"
    alias.symlink_to(socket)
    monkeypatch.setattr(conversations, "SOCKET", socket)
    argv = ["codex", "--remote", f"unix://{alias}", "resume", "abc"]
    monkeypatch.setattr(
        conversations,
        "herdr",
        lambda *_: {"process_info": {"foreground_processes": [{"argv": argv}]}},
    )
    assert conversations.owns_pane("pane", "abc")
    assert not conversations.owns_pane("pane", "def")
    alias.unlink()
    assert not conversations.owns_pane("pane", "abc")


def test_stack_uses_only_connected_open_branches_at_pinned_revisions(monkeypatch):
    def pr(number, base, head, fork=False):
        return {
            "number": number,
            "baseRefName": base,
            "headRefName": head,
            "baseRefOid": base + "-oid",
            "headRefOid": head + "-oid",
            "isCrossRepository": fork,
        }

    def page(*pulls):
        return {
            "data": {
                "repository": {
                    "defaultBranchRef": {"name": "trunk"},
                    "pullRequests": {"nodes": pulls},
                }
            }
        }

    pages = [
        page(
            pr(1, "release", "trunk"),
            pr(2, "trunk", "a"),
            pr(3, "a", "b"),
            pr(4, "a", "sibling"),
        ),
        page(
            pr(5, "b", "c"),
            pr(6, "c", "d"),
            pr(7, "b", "fork", True),
            dict(pr(8, "b", "unrelated"), baseRefOid="old"),
            pr(9, "trunk", "solo"),
        ),
    ]
    monkeypatch.setattr(reviewer, "run", lambda *args: json.dumps(pages))
    fetched = []
    monkeypatch.setattr(
        reviewer, "fetch_commits", lambda cache, repo, *oids: fetched.extend(oids)
    )
    row = {"repo": REPO, "number": 3, "base": "a-oid", "head": "b-oid"}
    result = reviewer.stack_revisions(row, "cache")
    assert result.splitlines()[1:] == [
        "#2: trunk-oid...a-oid",
        "#3 on #2: a-oid...b-oid",
        "#5 on #3: b-oid...c-oid",
        "#6 on #5: c-oid...d-oid",
    ]
    assert fetched == ["a-oid", "b-oid", "c-oid", "d-oid", "trunk-oid"]
    assert reviewer.stack_revisions(dict(row, number=9), "cache") == ""
    with pytest.raises(ValueError, match="Stack has moved"):
        reviewer.stack_revisions(dict(row, head="old"), "cache")


def test_stack_lookup_failure_keeps_review_available(monkeypatch):
    def unavailable(*args):
        raise RuntimeError("GitHub unavailable")

    monkeypatch.setattr(reviewer, "stack_revisions", unavailable)
    monkeypatch.setattr(reviewer, "review_turn", lambda *args, stack: stack)
    result = reviewer.codex(
        None, {"id": 1, "turn_id": None, "parent_id": None}, "cache", "base"
    )
    assert "Stack lookup failed" in result["summary"]


def test_refresh_checks_history_and_restores_reopened_pull(db, monkeypatch):
    ready(db)
    with db:
        db.execute("UPDATE pulls SET lifecycle='CLOSED', archived=1")
    pr = dict(
        pull(), title="Reopened", author={"login": "another"}, baseRefOid="d" * 40
    )
    monkeypatch.setattr(sources, "github", lambda *args: {"repository": {"pr47": pr}})
    monkeypatch.setattr(runner, "sync", lambda db: None)
    runner.poll(db)
    assert not state.inbox(db)
    runner.refresh_now()
    row = state.inbox(db)[0]
    assert (row["title"], row["author"], row["base"]) == (
        "Reopened",
        "another",
        "d" * 40,
    )


@pytest.mark.parametrize(
    ("mode", "key", "discussion", "expected"),
    [
        ("post", "enter", "stable", "posted"),
        ("post", "f", "stable", "posted"),
        ("draft", "enter", "stable", "draft"),
        ("private", "enter", "stable", "private"),
        ("post", "r", "stable", "private"),
        ("post", "f", "skipped", "private"),
        ("post", "f", "new reply", "private"),
        ("post", "f", "unavailable", "private"),
        ("post", "f", "no metadata", "private"),
        ("post", "f", "old only", "private"),
    ],
)
def test_manual_review_delivery_with_previous_chat(
    db, monkeypatch, mode, key, discussion, expected
):
    import delivery
    import review_tools

    ready(db)
    with db:
        db.execute("UPDATE runs SET thread_id='first'")
        db.execute("UPDATE deliveries SET state='posted'")
    state.health(db, "mode", mode)
    pr = dict(pull(), headRefOid="c" * 40)
    for module in (sources, reviewer, delivery, review_tools):
        monkeypatch.setattr(module, "lookup", lambda *_: pr)
    monkeypatch.setattr(reviewer, "snapshot", lambda *_: ("cache", "base"))
    monkeypatch.setattr(reviewer, "stack_revisions", lambda *_: "")
    monkeypatch.setattr(reviewer, "STATE", state.STATE)
    monkeypatch.setattr(review_tools, "STATE", state.STATE)
    thread = {
        "kind": "Inline",
        "path": "app.py",
        "line": 3,
        "side": "RIGHT",
        "messages": [{"body": "Old issue"}, {"body": "Expected behavior"}],
        "resolved": None if discussion == "no metadata" else False,
    }
    monkeypatch.setattr(review_tools, "review_discussion", lambda *_: [thread])

    def recheck(*args):
        if discussion == "unavailable":
            raise RuntimeError("offline")
        if discussion == "new reply":
            return [
                dict(thread, messages=[*thread["messages"], {"body": "Another reply"}])
            ]
        return [thread]

    monkeypatch.setattr(reviewer, "review_discussion", recheck)

    def turn(db, row, cache, base, job, **kwargs):
        if discussion != "skipped":
            response = json.loads(review_tools.inspect_pr(row["id"]))
            assert response["status"]["matches_review_head"]
            assert "body" not in response["status"]
            assert response["read_all_lines"] == str(job / "github.jsonl")
            assert "Expected behavior" in (job / "github.jsonl").read_text()
        text = """Change summary
## Previous findings
Intentional per developer.
## Findings
### [P1] `app.py:3`
New: duplicate on an answered line
### [P1] `app.py:9`
**Still open — prior finding**
"""
        if discussion != "old only":
            text += "### [P2] `app.py:7`\nNew: regression\n"
        return text + "## Coverage\nStatic checks."

    monkeypatch.setattr(reviewer, "review_turn", turn)
    monkeypatch.setattr(delivery, "run", lambda *args, **kwargs: "@@ -0,0 +1,10 @@")
    monkeypatch.setattr(delivery, "my_reviews", lambda _: [])
    writes = []

    def submit(endpoint, payload):
        writes.append(payload)
        return {"id": 42, "state": "COMMENTED" if payload.get("event") else "PENDING"}

    monkeypatch.setattr(delivery, "submit", submit)

    async def start():
        app = dashboard.Dashboard()
        async with app.run_test(size=(120, 32)) as pilot:
            await pilot.press(key)

    asyncio.run(start())
    sources.resolve(db)
    with db:
        db.execute("UPDATE runs SET status='starting' WHERE status='queued'")
    reviewer.review(2)
    row = state.inbox(db)[0]
    assert row["id"] == 2 and row["parent_id"] == (None if key == "r" else 1)
    assert row["delivery"] == expected
    assert "Intentional per developer" in row["report"]
    if discussion in ("skipped", "new reply", "unavailable", "no metadata"):
        assert row["delivery_error"].startswith("Private")
    if expected == "private":
        assert not writes
    else:
        assert len(writes) == 1
        assert [c["line"] for c in writes[0]["comments"]] == [7]
        assert "Intentional per developer" not in writes[0]["body"]
        assert "prior finding" not in str(writes[0])
        assert writes[0]["commit_id"] == pr["headRefOid"]
        assert writes[0].get("event") == ("COMMENT" if mode == "post" else None)


def test_repeat_of_already_posted_commit_blocks_duplicate_without_marker(
    db, monkeypatch
):
    import delivery

    ready(db)
    with db:
        db.execute("UPDATE deliveries SET state='posted'")
        db.execute("UPDATE runs SET thread_id='first'")
        state.record(
            db,
            pull(),
            "Manual",
            time.time(),
            schedule=True,
            manual=True,
            strategy="follow",
        )
        db.execute("UPDATE runs SET status='ready' WHERE id=2")
        db.execute(
            "INSERT INTO deliveries(run_id,payload) SELECT 2,payload FROM deliveries WHERE run_id=1"
        )
    monkeypatch.setattr(
        delivery, "my_reviews", lambda _: [{"state": "COMMENTED", "body": ""}]
    )
    monkeypatch.setattr(delivery, "lookup", lambda *_: pull())
    monkeypatch.setattr(delivery, "submit", lambda *_: pytest.fail("duplicate post"))
    with pytest.raises(RuntimeError, match="already posted"):
        delivery.publish(db, 2, "post")
