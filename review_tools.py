"""Read-only GitHub tool for the Reviews Codex server."""

import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from tempfile import NamedTemporaryFile

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from reader_data import review_discussion
from sources import lookup
from state import CONFIG, STATE

server = FastMCP("reviews")


@server.tool(annotations=ToolAnnotations(readOnlyHint=True))
def inspect_pr(run_id: int) -> str:
    """Check live GitHub status and fetch all comments, reviews and replies for a Reviews run. Read the returned JSONL file in full."""
    uri = (STATE / "reviews.db").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        row = db.execute(
            "SELECT number,head FROM runs WHERE id=? AND repo=?",
            (run_id, CONFIG["repo"]),
        ).fetchone()
    if not row:
        raise ValueError("Unknown review run")
    number, head = row
    pr = lookup(CONFIG["repo"], number)
    status = {
        key: pr.get(key)
        for key in (
            "number",
            "title",
            "author",
            "state",
            "isDraft",
            "baseRefName",
            "baseRefOid",
            "headRefName",
            "headRefOid",
            "mergeable",
            "mergeStateStatus",
            "reviewDecision",
            "statusCheckRollup",
            "reviewRequests",
            "viewerLatestReview",
            "updatedAt",
            "changedFiles",
        )
    }
    status["matches_review_head"] = head == pr["headRefOid"]
    threads = review_discussion(CONFIG["repo"], number)
    # A long review can exceed the MCP response limit. Preserve every reply.
    job = STATE / "reports" / str(run_id)
    job.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", dir=job, delete=False) as out:
        print(json.dumps(status), file=out)
        for thread in threads:
            print(json.dumps(thread), file=out)
    path = job / "github.jsonl"
    os.replace(out.name, path)
    return json.dumps(
        {"status": status, "threads": len(threads), "read_all_lines": str(path)}
    )


if __name__ == "__main__":
    _, repo, login, profile = sys.argv
    CONFIG.update(repo=repo, login=login)
    STATE = Path(profile)
    server.run(transport="stdio")
