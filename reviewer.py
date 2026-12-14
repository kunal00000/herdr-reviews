"""Review a pinned pair of commits and retain a publishable report."""

import json
import os
import re
import subprocess
import time
from pathlib import Path

from websockets.exceptions import WebSocketException

from commands import run
from conversations import review_turn
from delivery import prepare, publish
from sources import assigned, lookup
from state import CONFIG, STATE, connect


def snapshot(repo, base, head):
    cache = STATE / "git" / repo
    if not (cache / "HEAD").exists():
        run("git", "init", "--bare", cache)
        local = CONFIG["local"].get(repo)
        if local and Path(local).exists():
            common = run(
                "git",
                "rev-parse",
                "--path-format=absolute",
                "--git-common-dir",
                cwd=local,
            )
            (cache / "objects/info/alternates").write_text(common + "/objects\n")
    fetch_commits(cache, repo, base, head)
    merge_base = run("git", "merge-base", base, head, cwd=cache)
    return cache, merge_base


def fetch_commits(cache, repo, *commits):
    # Fetch immutable object IDs. Never run hooks, builds or filters from the PR.
    run(
        "git",
        "-c",
        "credential.helper=",
        "-c",
        "credential.helper=!gh auth git-credential",
        "fetch",
        "--no-tags",
        "--no-write-fetch-head",
        "--no-auto-maintenance",
        f"https://github.com/{repo}.git",
        *commits,
        cwd=cache,
        timeout=420,
        env=dict(os.environ, GIT_TERMINAL_PROMPT="0"),
    )


def stack_revisions(row, cache):
    """Find ancestors and descendants, excluding siblings and release branches."""
    repo, number = row["repo"], row["number"]
    owner, name = repo.split("/")
    query = """query($owner:String!, $name:String!, $endCursor:String) {
      repository(owner:$owner,name:$name) {
        defaultBranchRef{name}
        pullRequests(states:OPEN, first:100, after:$endCursor){
          pageInfo {hasNextPage endCursor}
          nodes {number baseRefName headRefName baseRefOid headRefOid isCrossRepository}
        }
      }
    }"""
    raw = run(
        "gh",
        "api",
        "graphql",
        "--paginate",
        "--slurp",
        "-f",
        "query=" + query,
        "-f",
        "owner=" + owner,
        "-f",
        "name=" + name,
    )
    pulls = {}
    for page in json.loads(raw):
        project = page["data"]["repository"]
        default = project["defaultBranchRef"]["name"]
        for pr in project["pullRequests"]["nodes"]:
            if not pr["isCrossRepository"] and pr["headRefName"] != default:
                pulls[pr["number"]] = pr
    if number not in pulls:
        return ""
    # Match both branch and revision. A shared trunk or a reused branch name
    # must not turn all open PRs into one stack.
    heads = {(pr["headRefName"], pr["headRefOid"]): n for n, pr in pulls.items()}
    parents = {
        n: heads.get((pr["baseRefName"], pr["baseRefOid"])) for n, pr in pulls.items()
    }
    related = {number}
    current = number
    while (parent := parents.get(current)) and parent not in related:
        related.add(parent)
        current = parent
    queue = [number]
    for current in queue:
        for child, parent in parents.items():
            if parent == current and child not in related:
                related.add(child)
                queue.append(child)
    if len(related) == 1:
        return ""
    target = pulls[number]
    if target["headRefOid"] != row["head"] or target["baseRefOid"] != row["base"]:
        raise ValueError("Stack has moved since this review was queued")
    commits = set()
    ranges = []
    for n in sorted(related):
        pr = pulls[n]
        base, head = pr["baseRefOid"], pr["headRefOid"]
        commits.update((base, head))
        parent = f" on #{parents[n]}" if parents[n] in related else ""
        ranges.append(f"#{n}{parent}: {base}...{head}")
    fetch_commits(cache, repo, *sorted(commits))
    return "Related open PRs (git diff ranges, for context only)\n" + "\n".join(ranges)


def parse_report(text):
    """Only recognized, anchored findings are candidates for automated posting."""
    sections = re.split(r"(?im)^## (?:Findings|Coverage)[ \t]*$", text)
    if len(sections) != 3:
        raise ValueError(
            "Unexpected report format. Read the full review in the agent tab."
        )
    summary, active, coverage = map(str.strip, sections)
    findings = []
    if active.lower().rstrip(".") != "no actionable findings":
        for entry in re.split(r"(?m)^###\s+", active):
            if not entry.strip():
                continue
            match = re.fullmatch(
                r"\[(P[0-3])\]\s+`?([^\n`]+):(\d+)`?[ \t]*\n(.+)",
                entry.strip(),
                re.DOTALL,
            )
            if not match:
                raise ValueError(
                    "Unrecognized finding format. Open the agent to inspect it."
                )
            priority, path, line, body = match.groups()
            findings.append(
                {
                    "priority": priority,
                    "path": path,
                    "line": int(line),
                    "body": body.strip(),
                }
            )
    return {"summary": summary, "findings": findings, "coverage": coverage}


def codex(db, row, cache, base):
    job = STATE / "reports" / str(row["id"])
    stack = ""
    if not row["turn_id"]:
        try:
            stack = stack_revisions(row, cache)
        except (
            RuntimeError,
            ValueError,
            KeyError,
            TypeError,
            OSError,
            subprocess.SubprocessError,
        ):
            stack = "Stack lookup failed. State this limitation and review the pinned PR independently."
    text = review_turn(db, row, cache, base, job, stack=stack)
    try:
        return parse_report(text)
    except ValueError:
        # A human-readable answer remains useful, but never auto-publish unparsed text.
        return {"summary": text, "findings": [], "coverage": "", "unparsed": True}


def review(run_id):
    db = connect()
    with db:
        changed = db.execute(
            """UPDATE runs SET status='reviewing',updated=?
            WHERE id=? AND status='starting'""",
            (time.time(), run_id),
        ).rowcount
    if not changed:
        return
    row = db.execute(
        "SELECT * FROM runs WHERE id=?",
        (run_id,),
    ).fetchone()
    repo, num, head = row["repo"], row["number"], row["head"]
    print(f"Reviewing {repo}#{num} · {head[:8]}", flush=True)
    status = "failed"
    error = report = None
    try:
        pr = lookup(repo, num)
        if pr["state"] != "OPEN" or (pr["isDraft"] and row["source"] != "Manual"):
            raise ValueError("PR closed or returned to draft")
        if row["source"] == "GitHub" and not assigned(pr):
            raise ValueError("Review request withdrawn")
        if pr["headRefOid"] != head:
            raise ValueError(
                "Head changed before review. Press R to review the current version."
            )
        cache, base = snapshot(repo, row["base"], head)
        result = codex(db, row, cache, base)
        report, payload = prepare(result, cache, base, head)

        status = "ready"
        latest = lookup(repo, num)
        if latest["headRefOid"] != head:
            with db:
                db.execute(
                    "UPDATE pulls SET head=? WHERE repo=? AND number=? AND head=?",
                    (latest["headRefOid"], repo, num, head),
                )
    except (
        RuntimeError,
        ValueError,
        KeyError,
        TypeError,
        OSError,
        subprocess.SubprocessError,
        KeyboardInterrupt,
        WebSocketException,
    ) as exc:
        error = str(exc) or "Interrupted"
        print(error, flush=True)
    with db:
        if report:
            db.execute(
                "INSERT INTO deliveries(run_id,payload) VALUES(?,?)",
                (run_id, json.dumps(payload)),
            )
        db.execute(
            """UPDATE runs SET status=?,updated=?,report=?,error=?
                     WHERE id=? AND status='reviewing'""",
            (status, time.time(), report, error, run_id),
        )
    if not report:
        print("Review stopped.", flush=True)
        return
    print("Report saved.", flush=True)
    mode = db.execute("SELECT value,updated FROM health WHERE name='mode'").fetchone()
    if (
        mode
        and mode["value"] in ("draft", "post")
        and mode["updated"] < row["requested"]
        and row["source"] != "Manual"
        and result["findings"]
        and not error
    ):
        print(publish(db, run_id, mode["value"]), flush=True)
