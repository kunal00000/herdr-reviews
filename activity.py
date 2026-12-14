"""The PR conversation in GitHub timeline order, including inline review replies."""

from collections import defaultdict
from pathlib import PurePosixPath

from rich.console import Group
from rich.style import Style
from rich.text import Text
from textual.containers import Vertical, VerticalScroll
from textual.widgets import Static

from avatars import AuthorPost, author_heading, author_post
from dialogs import clean
from discussion import Prose
from palette import AMBER, BLUE, BRIGHT, GREEN, MUTED, RED
from reader_data import local_date


def timeline_entries(events, comments):
    """GitHub returns reviews on the timeline and their inline threads separately."""
    by_url = {item.url: i for i, item in enumerate(comments) if item.url}
    by_review = defaultdict(list)
    for i, item in enumerate(comments):
        if item.review_id:
            by_review[item.review_id].append(i)
    entries = []
    used = set()
    for event in events:
        kind = event["event"]
        date = (
            event.get("created_at")
            or event.get("submitted_at")
            or (event.get("committer") or {}).get("date")
            or ""
        )
        index = by_url.get(event.get("html_url"))
        if index is not None:
            used.add(index)
        inline = []
        if kind == "reviewed":
            inline = sorted(
                by_review.get(event.get("id"), []), key=lambda i: comments[i].created_at
            )
            used.update(inline)
        entries.append((date, event, index, inline))
    # Private pending comments and some older threads have no timeline event.
    for i, item in enumerate(comments):
        if i not in used and (item.created_at or item.path) and not item.head:
            entries.append((item.created_at, {}, i, []))
    return sorted(entries, key=lambda entry: (not entry[0], entry[0]))


def conversation(item, index, owner):
    blocks = []
    for i, (label, body) in enumerate(item.messages):
        author, _, date = clean(label).partition("  ·  ")
        header = author_heading(author, owner)
        if not i and item.path:
            filename = clean(PurePosixPath(item.location).name)
            if header:
                header.append("   ")
            if item.line and not item.outdated:
                header.append(filename, style=Style(color=BLUE, meta={"diff": index}))
            else:
                header.append(filename, style=MUTED)
            if item.outdated:
                header.append("   outdated", style=MUTED)
            if item.resolved:
                header.append("   ✓ resolved", style=MUTED)
        if date:
            header.append(("   " if header else "") + date, style=MUTED)
        blocks.append(
            author_post(
                author,
                Group(header, Prose(body)),
                thread=index,
                avatar_url=item.avatars.get(author),
                classes="reply" if i else None,
            )
        )
    post = blocks[0] if len(blocks) == 1 else Vertical(*blocks)
    post.add_class("post")
    return post


def event_label(event):
    kind = event["event"]
    if kind == "committed":
        return (
            "committed   " + event["sha"][:8] + "   " + event["message"].split("\n")[0]
        )
    if kind in ("review_requested", "review_request_removed"):
        target = (event.get("requested_reviewer") or {}).get("login") or (
            event.get("requested_team") or {}
        ).get("slug")
        verb = (
            "requested a review from"
            if kind == "review_requested"
            else "removed the review request for"
        )
        return f"{verb} @{target}" if target else kind.replace("_", " ")
    if kind == "renamed":
        return "renamed the PR to " + event["rename"]["to"]
    if kind == "cross-referenced":
        issue = event.get("source", {}).get("issue", {})
        return f"referenced this PR in #{issue.get('number', '')}  {issue.get('title', '')}"
    label = {
        "ready_for_review": "marked this PR ready for review",
        "head_ref_force_pushed": "force-pushed",
        "review_dismissed": "dismissed a review",
        "merged": "merged this PR",
        "closed": "closed this PR",
        "reopened": "reopened this PR",
        "convert_to_draft": "converted this PR to a draft",
        "mentioned": "was mentioned",
    }.get(kind, kind.replace("_", " "))
    for field, attr in (
        ("label", "name"),
        ("assignee", "login"),
        ("milestone", "title"),
    ):
        detail = (event.get(field) or {}).get(attr)
        if detail:
            label += "  " + detail
    if event.get("commit_id") and kind in (
        "merged",
        "head_ref_force_pushed",
        "referenced",
    ):
        label += "  " + event["commit_id"][:8]
    return label


def timeline(pr, row, events, comments):
    author = (pr.get("author") or {}).get("login") or row["author"]
    heading = author_heading(f"@{author}", author)
    heading.append(
        "   opened this pull request   " + local_date(pr.get("createdAt")), style=MUTED
    )
    state = "Draft" if pr["isDraft"] and pr["state"] == "OPEN" else pr["state"].title()
    info = Text(state, style=MUTED)
    info.append(
        "    "
        + clean(pr.get("headRefName") or pr["headRefOid"][:8])
        + "  →  "
        + clean(pr["baseRefName"]),
        style=BLUE,
    )
    if "changedFiles" in pr:
        count = pr["changedFiles"]
        info.append(f"\n{count} " + ("file" if count == 1 else "files"), style=MUTED)
        info.append(f"   +{pr['additions']}  −{pr['deletions']}", style=MUTED)
    if pr.get("reviewDecision"):
        info.append(
            "    " + pr["reviewDecision"].replace("_", " ").capitalize(), style=BRIGHT
        )
    checks = (pr.get("statusCheckRollup") or {}).get("state")
    if checks:
        info.append(
            "    CI " + checks.lower(),
            style=RED if checks in ("ERROR", "FAILURE") else MUTED,
        )
    yield author_post(
        f"@{author}",
        Group(heading, info, Text(""), Prose(pr.get("body") or "No description.")),
        classes="post",
    )
    for date, event, index, inline in timeline_entries(events, comments):
        if not event:
            yield conversation(comments[index], index, author)
            continue
        kind = event["event"]
        user = event.get("user") or event.get("actor") or {}
        actor = user.get("login")
        name = (
            "@" + actor
            if actor
            else (event.get("author") or {}).get("name") or "GitHub"
        )
        byline = author_heading(clean(name), author)
        gap = "   " if byline else ""
        if kind in ("reviewed", "commented"):
            state = (event.get("state") or "").lower()
            action, color = {
                "approved": ("approved", GREEN),
                "changes_requested": ("requested changes", RED),
                "dismissed": ("review dismissed", AMBER),
            }.get(state, ("reviewed" if kind == "reviewed" else "commented", MUTED))
            byline.append(gap + action, style=color)
            if inline:
                byline.append(
                    f"   {len(inline)} "
                    + ("thread" if len(inline) == 1 else "threads"),
                    style=MUTED,
                )
            byline.append("   " + local_date(date), style=MUTED)
            body = (
                comments[index].messages[0][1]
                if index is not None and event.get("body")
                else event.get("body")
            )
            if body:
                yield author_post(
                    name,
                    Group(byline, Prose(body)),
                    thread=index,
                    avatar_url=user.get("avatar_url"),
                    classes="post",
                )
            else:
                yield AuthorPost(
                    name, byline, thread=index, avatar_url=user.get("avatar_url")
                )
            for i in inline:
                yield conversation(comments[i], i, author)
        else:
            byline.append(
                gap + clean(event_label(event)),
                style=MUTED,
            )
            byline.append("    " + local_date(date), style=MUTED)
            yield (
                AuthorPost(name, byline, avatar_url=user.get("avatar_url"))
                if actor
                else Static(byline)
            )


class ActivityView(VerticalScroll):
    DEFAULT_CSS = """
    ActivityView {height: 1fr; padding: 0 2 1 2; scrollbar-size: 1 1; align-horizontal: center;}
    ActivityView > * {height: auto; width: 100%; max-width: 92; margin-top: 1;}
    ActivityView Vertical {height:auto;}
    ActivityView .reply {height:auto; margin:1 0 0 4;}
    ActivityView > .post {border: round $divider; padding: 0 1;}
    Reader.reading ActivityView > .post {border: round $background;}
    """

    def on_click(self, event):
        meta = event.style.meta
        if "thread" in meta:
            self.screen.open_thread(self.screen.comments[meta["thread"]])
        elif "diff" in meta:
            self.screen.jump_to_diff(meta["diff"])

    async def populate(self, pr, row, events, comments):
        await self.remove_children()
        await self.mount(*timeline(pr, row, events, comments))
        self.scroll_home(animate=False)
