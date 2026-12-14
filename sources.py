"""GitHub direct assignments and inbound Slack review requests."""

import json
import os
import re
import sqlite3
import subprocess
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote

from commands import run, stop_process
from state import CONFIG, STATE, connect, health, record, request

MERGE_FIELDS = """mergeStateStatus mergeable reviewDecision totalCommentsCount
    statusCheckRollup{state} viewerLatestReview{state commit{oid}}"""
FIELDS = """number title state isDraft createdAt updatedAt headRefOid baseRefOid repository{nameWithOwner}
    author{login} reviewRequests(first:100){nodes{requestedReviewer{... on User{login}}}}"""
SEARCH = (
    """query($q:String!, $after:String) {
    viewer{login}
    search(query:$q, type:ISSUE, first:50,after:$after){
        pageInfo{hasNextPage endCursor}
        nodes{... on PullRequest{"""
    + FIELDS
    + """
            timelineItems(itemTypes:[REVIEW_REQUESTED_EVENT],last:30){
                nodes{... on ReviewRequestedEvent{id createdAt requestedReviewer{... on User{login}}}}
            }
        }}
    }
}"""
)
LOOKUP = (
    """query($owner:String!,$name:String!,$number:Int!){
    viewer{login}
    repository(owner:$owner,name:$name){pullRequest(number:$number){"""
    + FIELDS
    + " baseRefName headRefName body additions deletions changedFiles "
    + MERGE_FIELDS
    + "}}}"
)


def github(query, *variables):
    data = json.loads(
        run("gh", "api", "graphql", "-f", "query=" + query, *variables, timeout=45)
    )["data"]
    if data["viewer"]["login"].lower() != CONFIG["login"].lower():
        raise RuntimeError("Unexpected GitHub identity")
    return data


def me(node):
    return (node.get("requestedReviewer") or {}).get("login", "").lower() == CONFIG[
        "login"
    ].lower()


def assigned(pr):
    return any(map(me, pr["reviewRequests"]["nodes"]))


def lookup(repo, number):
    if repo != CONFIG["repo"]:
        raise ValueError("Outside the configured repository")
    owner, name = repo.split("/")
    data = github(
        LOOKUP, "-f", "owner=" + owner, "-f", "name=" + name, "-F", f"number={number}"
    )
    pr = data["repository"]["pullRequest"]
    if not pr or pr["repository"]["nameWithOwner"].lower() != repo:
        raise ValueError("PR missing or repository moved")
    return pr


def open_pulls(qualifier):
    query = f"is:open is:pr repo:{CONFIG['repo']} {qualifier}:{CONFIG['login']}"
    cursor = []
    while True:
        page = github(SEARCH, "-f", "q=" + query, *cursor)["search"]
        for pr in page["nodes"]:
            if (
                pr
                and pr["state"] == "OPEN"
                and pr["repository"]["nameWithOwner"].lower() == CONFIG["repo"]
            ):
                yield pr
        info = page["pageInfo"]
        if not info["hasNextPage"]:
            return
        cursor = ["-f", "after=" + info["endCursor"]]


def sync(db):
    pulls = [pr for pr in open_pulls("user-review-requested") if assigned(pr)]
    mine = [
        pr
        for pr in open_pulls("author")
        if (pr["author"] or {}).get("login", "").lower() == CONFIG["login"].lower()
    ]
    baseline = db.execute("SELECT updated FROM health WHERE name='baseline'").fetchone()
    with db:
        db.execute("UPDATE pulls SET assigned=0")
        for pr in mine:
            record(db, pr, "Mine", datetime.fromisoformat(pr["createdAt"]).timestamp())
        for pr in pulls:
            events = list(filter(me, pr["timelineItems"]["nodes"]))
            if not events:
                continue
            event = events[-1]
            ts = datetime.fromisoformat(event["createdAt"]).timestamp()
            repo = pr["repository"]["nameWithOwner"].lower()
            key = "github:" + event["id"]
            fresh = (
                baseline
                and ts >= baseline[0]
                and not db.execute(
                    "SELECT 1 FROM requests WHERE event=?", (key,)
                ).fetchone()
            )
            if fresh and not pr["isDraft"]:
                request(db, key, repo, pr["number"], "GitHub", ts)
                db.execute("UPDATE requests SET processed=1 WHERE event=?", (key,))
            record(
                db,
                pr,
                "GitHub",
                ts,
                assigned=True,
                schedule=bool(fresh and not pr["isDraft"]),
            )
        db.execute("""UPDATE pulls SET archived=1 WHERE assigned=0 AND source='GitHub'
                      AND NOT EXISTS(SELECT 1 FROM runs WHERE runs.repo=pulls.repo AND runs.number=pulls.number)""")
        if not baseline:
            db.execute(
                "INSERT INTO health VALUES('baseline','initialized',?)", (time.time(),)
            )
    health(db, "github", f"{len(pulls)} assigned · {len(mine)} mine")


def refresh_lifecycle(db, *, include_history=False):
    # Leaving the reviewer list can mean an assignment was removed. Only the
    # PR itself can tell us whether it is safe to retire its review panes.
    repo = CONFIG["repo"]
    owner, name = repo.split("/")
    numbers = [
        r[0]
        for r in db.execute(
            """SELECT number FROM pulls
            WHERE repo=? AND (
                ? OR github_updated IS NULL OR (
                    lifecycle='OPEN' AND (
                        archived=0 OR EXISTS(
                            SELECT 1 FROM runs r WHERE r.repo=pulls.repo
                            AND r.number=pulls.number AND r.pane IS NOT NULL
                        )
                    )
                )
            )""",
            (repo, include_history),
        )
    ]
    for start in range(0, len(numbers), 50):
        batch = numbers[start : start + 50]
        fields = " ".join(
            f"pr{n}:pullRequest(number:{n}){{state title author{{login}} headRefOid baseRefOid isDraft createdAt updatedAt {MERGE_FIELDS}}}"
            for n in batch
        )
        query = (
            "query($owner:String!,$name:String!){viewer{login} repository(owner:$owner,name:$name){"
            + fields
            + "}}"
        )
        results = github(query, "-f", "owner=" + owner, "-f", "name=" + name)[
            "repository"
        ]
        with db:
            for n in batch:
                pr = results.get(f"pr{n}")
                if not pr or pr["state"] not in ("CLOSED", "MERGED", "OPEN"):
                    continue
                closed = pr["state"] != "OPEN"
                review = pr.get("viewerLatestReview") or {}
                mine = review.get("state")
                if (
                    mine != "PENDING"
                    and (review.get("commit") or {}).get("oid") != pr["headRefOid"]
                ):
                    mine = None
                merge = (
                    "DIRTY"
                    if pr.get("mergeable") == "CONFLICTING"
                    else pr.get("mergeStateStatus")
                )
                db.execute(
                    """UPDATE pulls SET lifecycle=?,draft=?,head=?,created=?,github_updated=?,
                    merge_state=?,checks=?,decision=?,my_review=?,comment_count=?,
                    title=coalesce(?,title),author=coalesce(?,author),base=coalesce(?,base),
                    archived=CASE WHEN ? THEN 1 WHEN lifecycle!='OPEN' THEN 0 ELSE archived END WHERE repo=? AND number=?""",
                    (
                        pr["state"],
                        pr["isDraft"],
                        pr["headRefOid"],
                        datetime.fromisoformat(pr["createdAt"]).timestamp(),
                        datetime.fromisoformat(pr["updatedAt"]).timestamp(),
                        merge,
                        (pr.get("statusCheckRollup") or {}).get("state"),
                        pr.get("reviewDecision"),
                        mine,
                        pr.get("totalCommentsCount"),
                        pr.get("title"),
                        (pr.get("author") or {}).get("login"),
                        pr.get("baseRefOid"),
                        closed,
                        repo,
                        n,
                    ),
                )
                if closed:
                    db.execute(
                        """UPDATE runs SET status='superseded' WHERE repo=? AND number=? AND status='queued'""",
                        (repo, n),
                    )


def resolve(db):
    for event in db.execute(
        "SELECT * FROM requests WHERE processed=0 AND retry<=? ORDER BY received LIMIT 10",
        (time.time(),),
    ).fetchall():
        try:
            pr = lookup(event["repo"], event["number"])
            manual = event["source"] == "Manual"
            inbox_only = event["strategy"] == "inbox"
            reason = None
            if pr["state"] != "OPEN":
                reason = "PR is closed"
            elif pr["isDraft"] and not (manual or inbox_only):
                reason = "PR is a draft"
            with db:
                if not reason:
                    record(
                        db,
                        pr,
                        event["source"],
                        event["received"],
                        schedule=not inbox_only,
                        manual=manual,
                        strategy=event["strategy"],
                        prompt=event["prompt"],
                    )
                db.execute(
                    "UPDATE requests SET processed=1,error=? WHERE event=?",
                    (reason, event["event"]),
                )
        except (
            RuntimeError,
            ValueError,
            KeyError,
            TypeError,
            OSError,
            sqlite3.Error,
            subprocess.SubprocessError,
        ) as error:
            with db:
                db.execute(
                    "UPDATE requests SET retry=?,error=?,processed=? WHERE event=?",
                    (
                        time.time() + 120,
                        str(error)[:200],
                        time.time() - event["received"] > 3600,
                        event["event"],
                    ),
                )


TRIGGER = "SLACK_DIRECT_MESSAGE_RECEIVED"
SLACK_URL = re.compile(
    r"<(https?://[^>|]+)(?:\|[^>]*)?>|(?<![\w./])(https?://[^\s<>]+)",
    re.IGNORECASE,
)
LINK = re.compile(
    r"https://github\.com/([\w.-]+/[\w.-]+)/pull/([1-9]\d{0,8})(?=$|[/?#>|\s.,)\]])",
    re.IGNORECASE,
)
ASK = re.compile(
    r"""\b(?:
      (?:can|could|would|will)\s+(?:you|u)\s+(?:(?:please|pls|plz|also|quickly)\s+)*
        (?:re-?review|review|look\s+(?:at|over)|take\s+a\s+(?:quick\s+)?look|give\s+feedback
           |check\s+(?:this|the|my)\s+pr)
      |(?:please|pls|plz|kindly)\s+(?:re-?review|review|check\s+this\s+pr|take\s+a\s+look|look\s+at)
      |(?:re-?review|review|take\s+a\s+look)\s+(?:please|pls|plz)
      |(?:need|requesting|appreciate|want)\s+(?:a\s+|your\s+)?(?:quick\s+)?(?:review|feedback)
      |ptal
    )\b""",
    re.IGNORECASE | re.VERBOSE,
)
DIRECT = re.compile(
    r"^(?:(?:hey|hi)[ ,!]+)?(?:re-?review|review|take a look)"
    r"(?:\s+(?:this|these|my pr|when free|when you can)\b|[?! .]*$)",
    re.IGNORECASE,
)
SKIP = re.compile(
    r"\b(?:do not|don['’]?t|no need|never mind|nevermind|hold off|wait|ignore|"
    r"already reviewed|not ready|no review|skip|cancel|no longer)\b",
    re.IGNORECASE,
)


def dm_requests(envelope, slack):
    meta = envelope.get("metadata") or {}
    m = envelope.get("data") or {}
    user = m.get("user") or ""
    if (
        envelope.get("type") != "composio.trigger.message"
        or meta.get("trigger_slug") != TRIGGER
        or meta.get("connected_account_id") != slack["accountId"]
        or m.get("team_id") != slack["teamId"]
        or not re.fullmatch("D[A-Z0-9]+", m.get("channel") or "")
        or m.get("channel_type") not in ("im", None)
        or not re.fullmatch("[UW][A-Z0-9]+", user)
        or user == slack["userId"]
        or m.get("bot_id")
        or m.get("subtype")
        or not re.fullmatch(r"\d+\.\d+", m.get("ts") or "")
    ):
        return
    text = m.get("text") or ""
    clean = SLACK_URL.sub(" ", text).strip()
    if clean and (SKIP.search(clean) or not (ASK.search(clean) or DIRECT.match(clean))):
        return
    for target, plain in SLACK_URL.findall(text):
        # A Slack label can repeat the PR URL without the review fragment.
        url = target or plain
        match = LINK.match(url)
        if not match or "#pullrequestreview-" in unquote(url).casefold():
            continue
        repo, number = match.groups()
        repo = repo.lower()
        if repo == CONFIG["repo"]:
            yield (
                f"slack:{m['channel']}:{m['ts']}:{repo}:{number}",
                repo,
                int(number),
                "Slack",
                float(m["ts"]),
                "auto" if clean else "inbox",
            )


def ingest(db, path):
    try:
        envelope = json.loads(path.read_bytes())
    except (ValueError, UnicodeError):
        path.unlink()
        health(db, "slack", "invalid event discarded")
        return
    with db:
        for args in dm_requests(envelope, CONFIG["slack"]):
            request(db, *args)
    path.unlink()


def event_lines(stream, stop):
    # The CLI can stay silent for hours. Check for shutdown between reads.
    os.set_blocking(stream.fileno(), False)
    buffer = b""
    while not stop.is_set():
        chunk = stream.read(65536)
        if chunk is None:
            stop.wait(0.25)
            continue
        if not chunk:
            break
        *lines, buffer = (buffer + chunk).split(b"\n")
        for line in lines:
            yield line.decode(errors="replace")


def listen(stop):
    db = connect()
    spool = STATE / "spool"
    directory = spool / "composio/triggers" / TRIGGER
    directory.mkdir(exist_ok=True, parents=True)
    delay = 3
    while not stop.is_set():
        health(db, "slack", "connecting")
        child = None
        try:
            for file in directory.glob("*-payload.json"):
                ingest(db, file)
            child = subprocess.Popen(
                [
                    "composio",
                    "listen",
                    TRIGGER,
                    "--account",
                    CONFIG["slack"]["accountId"],
                    "--params",
                    '{"trigger_config":{}}',
                    "--fail-fast",
                ],
                env=dict(os.environ, TMPDIR=str(spool)),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
            for line in event_lines(child.stdout, stop):
                if line.startswith("listening for events "):
                    health(db, "slack", "listening")
                    delay = 3
                elif line.startswith("event: "):
                    path = Path(line[7:].strip()).resolve()
                    if path.parent == directory.resolve() and path.name.endswith(
                        "-payload.json"
                    ):
                        ingest(db, path)
            if not stop.is_set():
                health(db, "slack", "disconnected")
        except (
            RuntimeError,
            ValueError,
            KeyError,
            TypeError,
            OSError,
            sqlite3.Error,
            subprocess.SubprocessError,
        ) as error:
            health(db, "slack", type(error).__name__)
        finally:
            if child:
                stop_process(child)
                child.stdout.close()
        stop.wait(delay)
        delay = min(120, delay * 2)
