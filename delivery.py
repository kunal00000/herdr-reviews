"""Draft and post Codex comments. Approvals have a separate, manual path."""

import json
import re
import subprocess
from dataclasses import dataclass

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
        summary.append(
            "No new actionable findings."
            if "previous" in result
            else "No actionable findings."
        )
    summary.extend([result["coverage"], "_Reviewed with Codex._"])
    payload = {"commit_id": head, "body": "\n\n".join(summary)}
    if comments:
        payload["comments"] = comments
    report = format_payload(payload)
    if result.get("previous"):
        report += "\n\n## Previous findings · private\n\n" + result["previous"]
    return report, payload


def format_payload(payload):
    return payload["body"] + "".join(
        f"\n\n{c['path']}:{c['line']}  ·  {c['body']}"
        for c in payload.get("comments", [])
    )


def pages(endpoint):
    for page in json.loads(run("gh", "api", endpoint, "--paginate", "--slurp")):
        yield from page


def my_reviews(endpoint):
    login = CONFIG["login"].lower()
    for item in pages(endpoint):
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


def find_review(row, *, legacy_payload=None):
    """Only bind an existing draft to its owner, PR and reviewed commit."""
    if row["repo"] != CONFIG["repo"]:
        raise ValueError("Outside the configured repository")
    endpoint = f"repos/{row['repo']}/pulls/{row['number']}/reviews"
    candidates = [r for r in my_reviews(endpoint) if r["commit_id"] == row["head"]]
    if row["review_id"] is not None:
        return next((r for r in candidates if r["id"] == row["review_id"]), None)
    marker = f"<!-- herdr-reviews:{row['head']} -->"
    matches = [r for r in candidates if marker in (r.get("body") or "")]
    if len(matches) == 1:
        return matches[0]
    if not matches and legacy_payload:
        return match_legacy_submission(endpoint, candidates, legacy_payload)
    return None


def refresh_drafts(db, *, include_history=False):
    rows = db.execute(
        """SELECT r.repo,r.number,r.head,r.id,d.payload,d.state,d.review_id
        FROM runs r JOIN deliveries d ON d.run_id=r.id JOIN pulls p USING(repo,number)
        WHERE d.state IN ('draft','unverified') AND p.lifecycle='OPEN'
          AND (p.archived=0 OR ?)
          AND r.id=(SELECT max(id) FROM runs WHERE repo=r.repo AND number=r.number)""",
        (include_history,),
    ).fetchall()
    for row in rows:
        review = find_review(row, legacy_payload=row["payload"])
        if review is None:
            state = "unverified"
        elif review["state"] == "PENDING":
            state = "draft"
        else:
            state = "posted"
        with db:
            db.execute(
                """UPDATE deliveries SET state=?,review_id=coalesce(?,review_id),
                   error=CASE WHEN state!=? THEN NULL ELSE error END
                   WHERE run_id=? AND state=?""",
                (
                    state,
                    review["id"] if review else None,
                    state,
                    row["id"],
                    row["state"],
                ),
            )


def match_legacy_submission(endpoint, candidates, payload):
    # Older versions stored no review ID. Submitting on GitHub can erase the
    # marker, so only recognize published reviews with the exact inline set.
    expected = sorted(
        (c["path"], c["body"]) for c in json.loads(payload).get("comments", [])
    )
    if not expected:
        return None
    for review in candidates:
        if not review.get("submitted_at"):
            continue
        comments = pages(f"{endpoint}/{review['id']}/comments")
        if sorted((c["path"], c["body"]) for c in comments) == expected:
            return review
    return None


@dataclass(frozen=True)
class Draft:
    id: int
    body: str
    comments: tuple

    def preview(self):
        body = re.sub(r"<!-- herdr-reviews:[0-9a-f]+ -->", "", self.body).strip()
        return "\n\n".join(
            [body, *(f"{path}  ·  {text}" for _, path, _, text in self.comments)]
        )


def pending_draft(row):
    review = find_review(row)
    if not review or review["state"] != "PENDING":
        raise ValueError(
            "No matching pending review. Refresh the inbox and check GitHub."
        )
    endpoint = (
        f"repos/{row['repo']}/pulls/{row['number']}/reviews/{review['id']}/comments"
    )
    comments = tuple(
        (c["id"], c["path"], c.get("position"), c["body"]) for c in pages(endpoint)
    )
    return Draft(review["id"], review.get("body") or "", comments)


def publish(db, run_id, mode, draft=None):
    if mode not in ("draft", "post") or (draft is not None and mode != "post"):
        raise ValueError("Unsupported action")
    job = db.execute(
        """SELECT r.*,d.payload,d.review_id,d.state FROM runs r JOIN deliveries d ON d.run_id=r.id
                    WHERE r.id=? AND r.status='ready'""",
        (run_id,),
    ).fetchone()
    if not job:
        raise ValueError("No completed review")
    allowed = ("draft",) if draft is not None else ("private", "failed")
    if job["state"] not in allowed:
        raise ValueError("Already sent or in progress")
    with db:
        if not db.execute(
            """UPDATE deliveries SET state='sending',error=NULL
            WHERE run_id=? AND state=?""",
            (run_id, job["state"]),
        ).rowcount:
            raise ValueError("Already sent or in progress")
    state = "draft" if draft is not None else "failed"
    review_id = job["review_id"]
    error = None
    try:
        repo, num, head = job["repo"], job["number"], job["head"]
        endpoint = f"repos/{repo}/pulls/{num}/reviews"
        if draft is not None:
            if pending_draft(job) != draft:
                raise ValueError(
                    "Draft changed. Preview the current draft before posting."
                )
            endpoint += f"/{draft.id}/events"
            payload = {"event": "COMMENT"}
            if draft.body:
                payload["body"] = draft.body
        else:
            # Submitting a draft on GitHub can strip its marker.
            if db.execute(
                """SELECT 1 FROM runs r JOIN deliveries d ON d.run_id=r.id
                   WHERE r.repo=? AND r.number=? AND r.head=? AND d.state='posted'""",
                (repo, num, head),
            ).fetchone():
                raise ValueError("This commit was already posted.")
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
        pr = lookup(repo, num)
        if pr["state"] != "OPEN" or pr["isDraft"] or pr["headRefOid"] != head:
            raise ValueError(
                "PR is closed, a draft or has changed. Review the latest commit first."
            )
        response = submit(endpoint, payload)
        if draft is not None and (
            response.get("id") != draft.id
            or response.get("commit_id") != head
            or response.get("state") != "COMMENTED"
        ):
            raise RuntimeError("Submission unconfirmed. Refresh before retrying.")
        review_id = response.get("id")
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
                "UPDATE deliveries SET state=?,error=?,review_id=? WHERE run_id=?",
                (state, error, review_id, run_id),
            )
    if error:
        raise RuntimeError(error)
    return state
