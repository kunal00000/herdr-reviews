"""Read GitHub conversations and compare immutable commits in the review cache."""

import json
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from rich.cells import cell_len

from commands import run
from git_cache import snapshot

ASSET = re.compile(r"https://github\.com/user-attachments/assets/([0-9a-fA-F-]{36})")


@dataclass
class Discussion:
    title: str
    messages: list[tuple[str, str]]
    path: str = ""
    line: int | None = None
    side: str = "RIGHT"
    head: str = ""
    is_comment: bool = True
    resolved: bool | None = None
    hunk: str = ""
    url: str = ""
    outdated: bool = False
    created_at: str = ""
    review_id: int | None = None
    avatars: dict[str, str] = field(default_factory=dict)
    image_sources: dict[str, str] = field(default_factory=dict)

    @property
    def location(self):
        return f"{self.path}:{self.line}" if self.line else self.path


def saved_review(db, row):
    saved = db.execute(
        """SELECT r.head, r.report, d.payload, d.state FROM runs r
        LEFT JOIN deliveries d ON d.run_id=r.id
        WHERE r.repo=? AND r.number=? AND r.report IS NOT NULL ORDER BY r.id DESC LIMIT 1""",
        (row["repo"], row["number"]),
    ).fetchone()
    if not saved:
        return []
    head = saved["head"]
    payload = json.loads(saved["payload"] or "{}")
    label = f"Codex  ·  {saved['state'] or 'private'}  ·  {head[:8]}"
    if head != row["head"]:
        label += "  ·  older commit"
    items = [
        Discussion(
            "Codex review",
            [(label, payload.get("body") or saved["report"])],
            head=head,
            is_comment=False,
        )
    ]
    for comment in payload.get("comments", []):
        items.append(
            Discussion(
                "Codex finding",
                [(label, comment["body"])],
                comment["path"],
                comment["line"],
                head=head,
            )
        )
    return items


def thread_states(repo, number):
    """REST includes the entire conversation but omits resolution state."""
    owner, name = repo.split("/")
    query = """query($owner:String!, $name:String!, $number:Int!, $endCursor:String) {
      repository(owner:$owner, name:$name) {
        pullRequest(number:$number) {
          reviewThreads(first:100, after:$endCursor) {
            pageInfo { hasNextPage endCursor }
            nodes { isResolved isOutdated comments(first:1) { nodes { databaseId } } }
          }
        }
      }
    }"""
    try:
        pages = run(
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
            "-F",
            f"number={number}",
            timeout=25,
        )
        return {
            root["databaseId"]: thread
            for page in json.loads(pages)
            for thread in page["data"]["repository"]["pullRequest"]["reviewThreads"][
                "nodes"
            ]
            for root in thread["comments"]["nodes"]
        }
    except (
        ValueError,
        OSError,
        RuntimeError,
        subprocess.SubprocessError,
        KeyError,
        TypeError,
    ):
        # Keep REST comments readable when GitHub cannot supply thread metadata.
        return {}


def github_pages(endpoint):
    response = run(
        "gh",
        "api",
        f"repos/{endpoint}?per_page=100",
        "--paginate",
        "--slurp",
        timeout=90,
    )
    return [item for page in json.loads(response) for item in page]


def local_date(value):
    if not value:
        return ""
    date = datetime.fromisoformat(value).astimezone()
    now = datetime.now().astimezone()
    if date.date() == now.date():
        return date.strftime("%H:%M")
    return date.strftime("%d %b  %H:%M" if date.year == now.year else "%d %b %Y")


def github_threads(repo, number):
    endpoints = [
        f"{repo}/pulls/{number}/comments",
        f"{repo}/issues/{number}/comments",
        f"{repo}/pulls/{number}/reviews",
    ]
    with ThreadPoolExecutor(max_workers=4) as pool:
        states = pool.submit(thread_states, repo, number)
        inline, general, reviews = pool.map(github_pages, endpoints)
        metadata = states.result()
    conversations = []
    threads = {}
    for item in inline:
        threads.setdefault(item.get("in_reply_to_id") or item["id"], []).append(item)
    for root_id, replies in threads.items():
        root = next((c for c in replies if c["id"] == root_id), replies[0])
        conversations.append((root, "Inline", replies))
    for item in general:
        conversations.append((item, "Comment", [item]))
    for item in reviews:
        state = item["state"].replace("_", " ").title()
        if item.get("body") or state != "Commented":
            conversations.append((item, state, [item]))

    for root, kind, items in conversations:
        items.sort(key=timestamp)
        state = metadata.get(root.get("id"), {}) if kind == "Inline" else {}
        yield root, kind, items, state


def timestamp(item):
    return item.get("created_at") or item.get("submitted_at") or ""


def author(item):
    return "@" + (item.get("user") or {}).get("login", "unknown")


def review_discussion(repo, number):
    """Stable, complete thread data for offline follow-ups, without UI labels."""
    threads = []
    for root, kind, items, state in github_threads(repo, number):
        thread = {"kind": kind, "id": root["id"]}
        if kind == "Inline":
            thread.update(
                path=root["path"],
                line=root.get("line"),
                original_line=root.get("original_line"),
                side=root.get("side"),
                resolved=state.get("isResolved"),
                outdated=state.get("isOutdated"),
            )
        thread["messages"] = [
            {
                "author": author(item),
                "at": timestamp(item),
                "body": item.get("body") or "",
            }
            for item in items
        ]
        threads.append(thread)
    return threads


def github_discussion(repo, number):
    result = []
    for root, kind, items, state in github_threads(repo, number):
        line = root.get("line")
        outdated = bool(
            state.get("isOutdated") or (not line and root.get("original_line"))
        )
        if outdated:
            line = None
            kind = "Outdated"
            if original := root.get("original_line"):
                kind += f" · was line {original}"
        messages = []
        sources = {}
        for item in items:
            date = local_date(timestamp(item))
            body = re.sub(
                r"<!-- (?:herdr-reviews:[0-9a-f]+|greptile[-_][\w-]+) -->",
                "",
                item.get("body") or "",
            ).strip()
            for asset in ASSET.finditer(body):
                if "path" in item:
                    endpoint = "pulls/comments"
                elif "state" in item:
                    endpoint = f"pulls/{number}/reviews"
                else:
                    endpoint = "issues/comments"
                sources[asset[0]] = f"{endpoint}/{item['id']}"
            messages.append((f"{author(item)}  ·  {date or 'Pending'}", body or kind))
        topic = Discussion(
            f"{author(root)}  ·  {kind}",
            messages,
            root.get("path", ""),
            line,
            root.get("side", "RIGHT"),
            is_comment=bool((root.get("body") or "").strip() or len(items) > 1),
            resolved=state.get("isResolved"),
            hunk=root.get("diff_hunk") or "",
            url=root.get("html_url") or "",
            outdated=outdated,
            created_at=timestamp(root),
            review_id=root.get("pull_request_review_id"),
            avatars={
                author(item): (item.get("user") or {}).get("avatar_url")
                for item in items
            },
            image_sources=sources,
        )
        result.append((timestamp(items[-1]), topic))
    # Keep automated notices available without burying human feedback.
    topics = [
        topic for _, topic in sorted(result, key=lambda entry: entry[0], reverse=True)
    ]
    return sorted(topics, key=lambda topic: "[bot]" in topic.title)


@dataclass
class Change:
    status: str
    path: str
    previous: str = ""


@dataclass
class Comparison:
    cache: Path
    base: str
    head: str
    files: list[Change]


def git_diff(cache, base, head, *options):
    # Preserve indentation, trailing whitespace, and NUL-delimited filenames.
    result = subprocess.run(
        [
            "git",
            "--literal-pathspecs",
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--no-color",
            "--find-renames",
            base,
            head,
            *options,
        ],
        check=False,
        cwd=cache,
        capture_output=True,
        timeout=90,
    )
    if result.returncode:
        raise RuntimeError(result.stderr.decode(errors="replace")[-350:])
    return result.stdout


def compare(repo, pr):
    head = pr["headRefOid"]
    cache, base = snapshot(repo, pr["baseRefOid"], head)
    raw = git_diff(cache, base, head, "--name-status", "-z")
    names = iter(
        raw.decode(errors="surrogateescape").rstrip("\0").split("\0") if raw else []
    )
    files = []
    for status in names:
        previous = next(names) if status.startswith("R") else ""
        files.append(Change(status[0], next(names), previous))
    files.sort(key=lambda file: file.path.rpartition("/")[0])
    return Comparison(cache, base, head, files)


HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def patch(comparison, change, comments, target=None, full=False):
    paths = [change.previous, change.path] if change.previous else [change.path]
    raw = git_diff(
        comparison.cache,
        comparison.base,
        comparison.head,
        "-U99999999" if full else "-U3",
        "--",
        *paths,
    )
    by_line = {}
    for item in comments:
        if (
            item.path == change.path
            and item.line
            and (not item.head or item.head == comparison.head)
        ):
            by_line.setdefault((item.side, item.line), []).append(item)
    lines = []
    added = removed = 0
    width = 0
    anchor = None
    old = new = None
    for line in raw.decode(errors="replace").rstrip("\n").split("\n"):
        left = right = None
        if old is None and line.startswith(("diff --git ", "index ", "--- ", "+++ ")):
            continue
        if match := HUNK.match(line):
            old, new = map(int, match.groups())
        elif old is not None:
            if line.startswith((" ", "-")):
                left = old
                old += 1
            if line.startswith((" ", "+")):
                right = new
                new += 1
        added += right is not None and left is None
        removed += left is not None and right is None
        line = line.expandtabs(4)
        width = max(width, cell_len(line))
        lines.append((left, right, line))
        for key in (("LEFT", left), ("RIGHT", right)):
            for item in by_line.get(key, ()):
                if item is target:
                    anchor = len(lines) - 1
                lines.append(item)
    if not lines:
        lines.append((None, None, "No text changes."))
    return lines, width, anchor, added, removed
