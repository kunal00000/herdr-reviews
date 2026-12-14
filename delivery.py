"""Draft and post Codex comments. Approvals have a separate, manual path."""

import json
import re
import subprocess

from commands import run
from sources import lookup
from state import CONFIG

MODES = {"private": "Private", "draft": "Auto-draft", "post": "Auto-post"}


def prepare(result, cache, base, head):
    # Anchor inline comments only on added right-side lines. Other findings
    # stay in the summary, including deletions and uncertain locations.
    summary = [result["summary"]]
    comments = []
    for finding in result["findings"]:
        path, line = finding["path"], finding["line"]
        body = f"**{finding['priority']}** {finding['body']}"
        if (
            not re.fullmatch(r"[\w./@+()\[\] -]+", path)
            or ".." in path.split("/")
            or path.startswith("/")
        ):
            raise ValueError("Invalid finding path")
        diff = run(
            "git",
            "--literal-pathspecs",
            "diff",
            "--no-textconv",
            "--no-ext-diff",
            "-U0",
            base,
            head,
            "--",
            path,
            cwd=cache,
        )
        hunks = re.findall(r"^@@ -[\d,]+ \+(\d+)(?:,(\d+))? @@", diff, re.MULTILINE)
        if any(
            int(start) <= line < int(start) + int(count or 1) for start, count in hunks
        ):
            comments.append({"path": path, "line": line, "side": "RIGHT", "body": body})
        else:
            summary.append(f"`{path}:{line}` · {body}")
    if not result["findings"] and not result.get("unparsed"):
        summary.append("No actionable findings.")
    summary.extend([result["coverage"], "_Reviewed with Codex._"])
    payload = {"commit_id": head, "body": "\n\n".join(summary)}
    if comments:
        payload["comments"] = comments
    report = payload["body"] + "".join(
        f"\n\n{c['path']}:{c['line']}  ·  {c['body']}" for c in comments
    )
    return report, payload


def my_reviews(endpoint):
    pages = json.loads(run("gh", "api", endpoint, "--paginate", "--slurp"))
    login = CONFIG["login"].lower()
    for page in pages:
        for item in page:
            if (item.get("user") or {}).get("login", "").lower() == login:
                yield item


def submit(endpoint, payload):
    return json.loads(
        run(
            "gh",
            "api",
            endpoint,
            "--method",
            "POST",
            "--input",
            "-",
            input=json.dumps(payload),
        )
    )


def approval_blocker(row):
    if row["lifecycle"] != "OPEN" or row["draft"]:
        return "Only open, non-draft PRs can be approved."
    if row["author"].lower() == CONFIG["login"].lower():
        return "You can’t approve your own PR."
    if row["my_review"] == "APPROVED":
        return "You already approved this commit."
    if row["my_review"] == "PENDING":
        return "Finish your pending review on GitHub first."
    return None


def approve(repo, number, head):
    """Called only after the user confirms a specific PR and commit."""
    if repo != CONFIG["repo"]:
        raise ValueError("Outside the configured repository")
    endpoint = f"repos/{repo}/pulls/{number}/reviews"
    reviews = list(my_reviews(endpoint))
    if any(r["state"] == "PENDING" for r in reviews):
        raise ValueError("Finish your pending review on GitHub first.")
    latest = next(
        (
            r
            for r in reversed(reviews)
            if r["state"] in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED")
        ),
        None,
    )
    if latest and latest["state"] == "APPROVED" and latest["commit_id"] == head:
        raise ValueError("You already approved this commit.")
    pr = lookup(repo, number)
    author = (pr.get("author") or {}).get("login")
    if not author or author.lower() == CONFIG["login"].lower():
        raise ValueError("Cannot approve your own PR or one without a verified author.")
    if pr["state"] != "OPEN" or pr["isDraft"] or pr["headRefOid"] != head:
        raise ValueError(
            "PR closed, became a draft or changed. Check the latest commit."
        )
    result = submit(endpoint, {"event": "APPROVE", "commit_id": head})
    if result.get("state") != "APPROVED" or result.get("commit_id") != head:
        raise RuntimeError("Approval unconfirmed. Check GitHub before retrying.")


def publish(db, run_id, mode):
    if mode not in ("draft", "post"):
        raise ValueError("Unsupported action")
    job = db.execute(
        """SELECT r.*,d.payload FROM runs r JOIN deliveries d ON d.run_id=r.id
                    WHERE r.id=? AND r.status='ready'""",
        (run_id,),
    ).fetchone()
    if not job:
        raise ValueError("No completed review")
    with db:
        if not db.execute(
            """UPDATE deliveries SET state='sending',error=NULL
            WHERE run_id=? AND state IN ('private','failed')""",
            (run_id,),
        ).rowcount:
            raise ValueError("Already sent or in progress")
    state = "failed"
    error = None
    try:
        repo, num, head = job["repo"], job["number"], job["head"]
        pr = lookup(repo, num)
        if pr["state"] != "OPEN" or pr["isDraft"] or pr["headRefOid"] != head:
            raise ValueError(
                "PR is closed, a draft or has changed. Review the latest commit first."
            )
        endpoint = f"repos/{repo}/pulls/{num}/reviews"
        marker = f"<!-- herdr-reviews:{head} -->"
        for item in my_reviews(endpoint):
            if item["state"] == "PENDING":
                raise ValueError(
                    "You have a pending review. Finish it on GitHub first."
                )
            if marker in (item.get("body") or ""):
                raise ValueError("This commit was already posted.")
        payload = json.loads(job["payload"])
        if payload["commit_id"] != head:
            raise ValueError("Review commit mismatch")
        payload["body"] += "\n\n" + marker
        if mode == "post":
            payload["event"] = "COMMENT"
        response = submit(endpoint, payload)
        state = {"PENDING": "draft", "COMMENTED": "posted"}[response["state"]]
    except (
        RuntimeError,
        ValueError,
        KeyError,
        OSError,
        subprocess.SubprocessError,
    ) as exc:
        error = str(exc)[:300]
    finally:
        with db:
            db.execute(
                "UPDATE deliveries SET state=?,error=? WHERE run_id=?",
                (state, error, run_id),
            )
    if error:
        raise RuntimeError(error)
    return state
