"""The Reviews inbox inside Herdr."""

import asyncio
import json
import sqlite3
import subprocess
import time
import tomllib
import uuid
from collections import Counter
from datetime import datetime
from pathlib import Path

from rich.console import Group
from rich.style import Style
from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.content import Content
from textual.screen import ModalScreen
from textual.visual import Visual
from textual.widgets import Button, OptionList, Static
from textual.widgets.option_list import Option

from avatars import AuthorHeader, AuthorPost, Avatars, InboxList, author_heading
from commands import OPEN
from conversations import show_thread
from delivery import (
    MODES,
    approval_blocker,
    approve,
    format_payload,
    pending_draft,
    publish,
)
from dialogs import Action, Confirm, PromptEditor, clean
from discussion import Prose, excerpt
from media import Message
from palette import AMBER, BLUE, BRIGHT, GREEN, LAVENDER, MUTED, RED, THEME
from reader import READ_ERRORS, Reader
from reader_data import github_discussion, saved_review
from runner import refresh_now
from state import (
    CONFIG,
    connect,
    default_prompt,
    health,
    inbox,
    request,
)

RECENT_SECONDS = 4 * 86400

STYLES = {
    "waiting": ("○  Manual", MUTED),
    "queued": ("◷  Queued", AMBER),
    "starting": ("◷  Starting", AMBER),
    "reviewing": ("●  Reviewing", BLUE),
    "ready": ("✓  Reviewed", GREEN),
    "changed": ("↻  Changed", AMBER),
    "failed": ("!  Failed", RED),
    "superseded": ("·  Old", MUTED),
}


def age(ts):
    elapsed = max(0, int(time.time() - ts))
    for size, suffix in [(86400, "d"), (3600, "h"), (60, "m")]:
        if elapsed >= size:
            return f"{elapsed // size}{suffix}"
    return "now"


def pr_status(row):
    status, color = STYLES[row["status"]]
    if row["draft"] and row["status"] == "waiting":
        status, color = "○  Draft PR", AMBER
    if row["status"] == "ready" and row["delivery"] in (
        "draft",
        "posted",
        "sending",
        "unverified",
        "failed",
    ):
        status, color = {
            "draft": ("◌  Draft", LAVENDER),
            "posted": ("✓  Posted", GREEN),
            "sending": ("◷  Sending", AMBER),
            "unverified": ("?  Check GitHub", AMBER),
            "failed": ("!  Unsent", RED),
        }[row["delivery"]]
    if row["lifecycle"] != "OPEN":
        status, color = (
            ("✓  Merged", LAVENDER)
            if row["lifecycle"] == "MERGED"
            else ("×  Closed", RED)
        )
    return status, color


MERGE_STATES = {
    "CLEAN": ("Mergeable", GREEN),
    "DIRTY": ("Conflicts", RED),
    "BEHIND": ("Behind", AMBER),
    "BLOCKED": ("Blocked", AMBER),
    "UNSTABLE": ("Unstable", AMBER),
    "HAS_HOOKS": ("Hooks", AMBER),
}


def merge_status(row):
    if row["lifecycle"] != "OPEN":
        return pr_status(row)
    if row["draft"]:
        return "Draft", MUTED
    return MERGE_STATES.get(row["merge_state"], ("Checking", MUTED))


def merge_detail(row):
    label, color = merge_status(row)
    detail = Text(f"Merge  ·  {label}", style=f"bold {color}")
    if row["checks"]:
        state = row["checks"]
        color = {"SUCCESS": GREEN, "PENDING": AMBER, "EXPECTED": AMBER}.get(state, RED)
        detail.append(f"    CI  ·  {state.lower()}", style=color)
    if row["decision"]:
        detail.append(
            "\n" + row["decision"].replace("_", " ").capitalize(), style=BRIGHT
        )
    if row["my_review"] == "APPROVED":
        detail.append("    ✓ You approved", style=GREEN)
    return detail


class ColumnNames(Static):
    def render(self):
        width = self.size.width - 1
        suffix = "       Merge" if width >= 65 else ""
        if width >= 37:
            suffix += "  Comments" if width >= 58 else "   C  "
        if width >= 48:
            suffix += "  Age "
        return Text(
            "   Pull request".ljust(max(0, width - len(suffix))) + suffix, no_wrap=True
        )


class PullLine(Visual):
    """Measure against the actual list viewport after sidebar and scrollbar layout."""

    def __init__(self, row, focus):
        self.row = row
        self.focus = focus

    def get_height(self, rules, width):
        return 1

    def get_optimal_width(self, rules, container_width):
        return container_width

    def render_strips(self, width, height, style, options):
        row = self.row
        status, color = pr_status(row)
        line = Text()
        if self.focus:
            line.append(f"   #{row['number']:<5} ", style=MUTED)
        else:
            line.append(
                f" {status[0]}  " if width < 65 else f"   {status:<14}", style=color
            )
            line.append(f"#{row['number']:<5} ", style=BLUE)
        suffix = Text()
        if self.focus and row["status"] != "waiting" and row["lifecycle"] == "OPEN":
            suffix.append(
                f"  {status}" if width >= 76 else f" {status[0]}", style=color
            )
        if width >= 65:
            label, merge_color = merge_status(row)
            if self.focus and label == "Blocked":
                merge_color = MUTED
            suffix.append(f"  {label:>10}", style=merge_color)
        if not self.focus and width >= 117:
            suffix.append(f"   {row['source']:<7}", style=MUTED)
        if width >= 37:
            count = row["comment_count"]
            number = "–" if count is None else str(count)
            if self.focus and width >= 58:
                comments = f"   {number:>5}  "
            elif width >= 108:
                word = "comment" if count == 1 else "comments"
                comments = f"  {number:>3} {word:<8}"
            else:
                comments = f"  C {number:>2}"
            suffix.append(
                comments,
                style=Style(color=BLUE if count else MUTED, meta={"discussion": True}),
            )
        if width >= 48:
            updated = age(row["github_updated"]) if row["github_updated"] else "–"
            suffix.append(f" {updated:>4} ", style=MUTED)
        title = Text(" ".join(clean(row["title"]).split()))
        title.truncate(
            max(1, width - line.cell_len - suffix.cell_len),
            overflow="ellipsis",
            pad=True,
        )
        line.append_text(title)
        line.append_text(suffix)
        return Content.from_rich_text(line).render_strips(width, 1, style, options)


def open_chat(run_id):
    db = connect()
    try:
        show_thread(db, run_id, focus=True)
    finally:
        db.close()


def can_deliver(row, mode):
    return bool(
        row
        and row["lifecycle"] == "OPEN"
        and not row["draft"]
        and row["status"] == "ready"
        and (
            row["delivery"] in ("private", "failed")
            or (mode == "post" and row["delivery"] == "draft")
        )
    )


def send_review(run_id, mode, draft=None):
    db = connect()
    try:
        return publish(db, run_id, mode, draft)
    finally:
        db.close()


class Dashboard(App):
    CSS = """
    Screen {background: $background; color: $foreground;}
    #top {height: 3; padding: 0 1; background: $surface; align-vertical: middle;}
    #brand {width: 1fr; height: 3; padding: 0 1; content-align: left middle; text-wrap: nowrap; text-overflow: ellipsis;}
    .bar {height: 3; padding: 0 1; align-vertical: middle;}
    #top Action {margin-top: 1;}
    Action {width: auto; min-width: 7; height: 1; padding: 0 1; margin-right: 1;
        border: none; background: $control; color: $foreground; text-style: none;}
    Reader #threads Action {min-width: 3;}
    Reader #reader-nav Action {min-width: 4; padding: 0 1; margin: 0 1 0 0; background: $panel; color: $foreground;}
    Reader #reader-nav Action.selected {background: $selection; color: $accent; text-style: bold;}
    Reader #reader-nav Action:hover {background: $panel; color: $bright;}
    Reader.compact-reader #more-tools Action {padding: 0; min-width: 3;}
    Reader #reader-tools Action {background: $surface; color: $muted;}
    Reader #reader-tools Action:hover, Reader #reader-tools Action.selected {background: $panel; color: $accent;}
    Reader.compact-reader #threads Action {padding: 0;}
    Action:hover {background: $divider; color: $bright;}
    Action:disabled {color: #808080; background: #242424;}
    Action.primary:enabled {background: $primary; color: white; text-style: bold;}
    Action.primary:enabled:hover {background: #026ec1;}
    Action.selected, Action.chosen {background: $selection; color: $accent; text-style: bold;}
    #agent:enabled {color: $accent;}
    #post:enabled, #small-post:enabled {color: $warning;}
    #actions {background: $surface;}
    .approve:enabled {color: $success; text-style: bold;}
    #quick-discussion:enabled, #view {color: $accent;}
    Screen.focus-list #top Action, Screen.focus-list #filters Action, Screen.focus-list .bar Action.secondary {background: $surface;}
    Screen.focus-list #top Action:hover, Screen.focus-list #filters Action:hover, Screen.focus-list .bar Action:hover {background: $panel;}
    Screen.focus-list #queue > .option-list--option-disabled {background: $surface;}
    #snippets {height: auto; color: $foreground; pointer: pointer;}
    #snippets > * {margin-bottom: 1;}
    #snippets > *:hover {background: $panel;}
    #info {height: auto;}
    Screen.expanded #details {display: none;}
    .caption {height: 1; margin-top: 1; color: $muted;}
    #compact {display: none;}
    Screen.narrow #actions {height: 2; padding-top: 1;}
    Screen.narrow #compact {display: block; height: 2; background: $surface;}
    Screen.narrow #actions .secondary, .secondary.unavailable {display: none;}
    #filters {height: 2; padding: 0 1; background: $surface;}
    #stats {width: 1fr; height: 1; padding-left: 1; color: $muted; text-wrap: nowrap; text-overflow: ellipsis;}
    Screen.narrow #stats {display: none;}
    OptionList {padding: 0; border: none; background: $background; scrollbar-size: 1 1;
        text-wrap: nowrap; text-overflow: ellipsis;}
    OptionList:focus {background-tint: transparent;}
    OptionList > .option-list--option-disabled {background: #262626; color: $bright;}
    OptionList > .option-list--option-hover {background: $panel;}
    OptionList > .option-list--option-highlighted {background: $selection; color: white; text-style: bold;}
    #listing {width: 1fr; height: 1fr; margin: 0 1;}
    #columns {height: 1; color: $muted; background: $surface; text-wrap: nowrap; display: none;}
    Screen.focus-list #columns {display: block;}
    #queue {width: 1fr; height: 1fr; scrollbar-gutter: stable;}
    #sidebar {display: none; width: $preview-width; min-width: 28; border-left: solid $divider; background: $surface;}
    Screen.preview #sidebar {display: block;}
    Screen.expanded #sidebar {display: block; width: 1fr; border: none;}
    #panel-header {height: 3; padding: 1; background: $panel;}
    #inspect {height: 2; background: $panel; padding: 0 1;}
    #inspect Action {color: $accent;}
    #panel-status {width: 1fr; height: 1; padding-left: 1; text-style: bold; text-wrap: nowrap;}
    #detail {height: 1fr; padding: 1 2; scrollbar-size: 1 1;}
    Screen.narrow #detail {padding: 1;}
    #empty {display: none; height: auto; padding: 1 2; color: $muted;}
    #body {height: auto;}
    #health {height: 1; padding: 0 2; color: $muted; background: $surface; text-wrap: nowrap;}
    Screen.expanded #listing, Screen.expanded #queue, Screen.expanded #filters {display: none;}
    """

    def __init__(self):
        super().__init__()
        try:
            config = tomllib.loads((Path.home() / ".codex/config.toml").read_text())
            width = config.get("tui", {}).get("sidebar_width_percent", 42)
            if isinstance(width, int):
                THEME.variables["preview-width"] = f"{min(65, max(32, width))}%"
        except (OSError, ValueError):
            pass
        self.register_theme(THEME)
        self.theme = THEME.name

    BINDINGS = (
        Binding("enter", "default_review", "Review", priority=True),
        Binding("right", "open_selection", "Open", priority=True),
        ("x", "details", "Expand preview"),
        ("e", "prompt", "Prompt"),
        ("c", "discussion", "Comments"),
        ("g", "approve", "Approve"),
        ("v", "changes", "Diff"),
        ("1", "all", "All"),
        ("2", "mine", "Mine"),
        ("3", "others", "Others"),
        ("l", "recent", "Last 4 days"),
        ("u", "fold", "Collapse or expand all"),
        ("ctrl+r", "sync", "Refresh inbox"),
        ("r", "review", "Fresh review"),
        ("f", "followup", "Follow up"),
        ("t", "agent", "Agent"),
        ("d", "draft", "Draft"),
        ("p", "post", "Post"),
        ("m", "mode", "Mode"),
        ("o", "github", "GitHub"),
        ("a", "archive", "Archive"),
        ("h", "history", "History"),
        Binding("left", "back", "Back", priority=True),
        ("escape", "back", "Back"),
    )

    def compose(self) -> ComposeResult:
        with Horizontal(id="top"):
            yield Static(id="brand")
            yield Action("↻ Refresh", id="sync", tooltip="Sync with GitHub  ·  Ctrl+R")
            yield Action("Prompt  E", id="prompt")
            yield Action("History  H", id="history")
            yield Action("Settings  M", id="mode")
        with Horizontal(id="filters"):
            yield Action("All", id="all", tooltip="All PRs  ·  1")
            yield Action("Mine", id="mine", tooltip="Your PRs  ·  2")
            yield Action("Others", id="others", tooltip="PRs by others  ·  3")
            yield Action(
                "✓ Last 4d L",
                id="recent",
                tooltip="Show only PRs updated on GitHub in the last 96 hours  ·  L",
            )
            yield Action(
                "Collapse all", id="fold", tooltip="Collapse or expand authors  ·  U"
            )
            yield Action(
                "Focus ⇄", id="view", tooltip="Switch between Focus and Classic lists"
            )
            yield Static(id="stats")
        yield Static(id="empty")
        with Horizontal(id="workspace"):
            with Vertical(id="listing"):
                yield ColumnNames(id="columns")
                yield InboxList(id="queue", compact=True)
            with Vertical(id="sidebar"):
                with Horizontal(id="panel-header"):
                    yield Static(id="panel-status")
                    yield Action("← Hide", id="back")
                with Horizontal(id="inspect"):
                    yield Action(
                        "→ Diff",
                        id="changes",
                        classes="selected",
                        tooltip="Browse all changed files  ·  V",
                    )
                    yield Action(
                        "Activity C",
                        id="discussion",
                        tooltip="Read the full PR activity and comments",
                    )
                with VerticalScroll(id="detail"):
                    yield Static(id="info", markup=False)
                    yield Message(id="snippets")
                    yield Static(id="body", markup=False)
        with Horizontal(id="actions", classes="bar"):
            yield Action(
                "Review  R",
                id="review",
                classes="primary",
                tooltip="Start a private review in a new Codex conversation",
            )
            yield Action(
                "Follow up  ↵",
                id="followup",
                classes="primary",
            )
            yield Action(
                "Chat  T",
                id="agent",
                tooltip="Watch the agent or ask questions in Codex",
            )
            yield Action("Preview →", id="details")
            yield Action(
                "Activity C",
                id="quick-discussion",
                tooltip="Read the full PR conversation",
            )
            yield from self.secondary_actions("")
        with Horizontal(id="compact", classes="bar"):
            yield from self.secondary_actions("small-")
        yield Static(id="health", markup=False)

    def secondary_actions(self, prefix):
        for key, label in [
            ("approve", "Approve"),
            ("github", "GitHub  O"),
            ("draft", "Draft  D"),
            ("post", "Post  P"),
            ("archive", "Archive  A"),
        ]:
            yield Action(
                label,
                id=prefix + key,
                classes="secondary approve" if key == "approve" else "secondary",
            )

    async def on_button_pressed(self, event):
        name = event.button.id.removeprefix("small-").removeprefix("quick-")
        await self.run_action(name)

    def on_resize(self, event):
        self.screen.set_class(event.size.width < 132, "narrow")
        if hasattr(self, "table"):
            self.call_after_refresh(self.refresh_queue)

    def on_mount(self):
        self.avatars = Avatars()
        self.db = connect()
        self.archived = False
        self.recent = True
        pref = self.db.execute(
            "SELECT value FROM health WHERE name='layout'"
        ).fetchone()
        self.focus_list = not pref or pref[0] != "classic"
        self.approving = set()
        self.comment_cache = {}
        self.preview_key = None
        self.author_filter = None
        self.screen.set_class(self.size.width < 132, "narrow")
        self.rows = []
        self.version = None
        self.collapsed = set()
        self.pr_by_id = {}
        self.table = self.query_one("#queue", InboxList)
        self.table.focus()
        # These controls immediately change their action for the next click.
        for selector in ("#back", "#details"):
            self.query_one(selector, Button).active_effect_duration = 0
        self.query_one("#detail").can_focus = False
        self.refresh_queue()
        self.set_interval(2, self.refresh_queue)

    def selected(self):
        option = self.table.highlighted_option
        return self.pr_by_id.get(option.id) if option else None

    def on_click(self, event):
        if event.widget is not None and any(
            w.id == "snippets" for w in event.widget.ancestors_with_self
        ):
            if isinstance(event.widget, AuthorPost):
                self.open_reader("discussion", event.widget.thread)
            else:
                self.action_discussion()
            return
        if event.widget is not self.table:
            return
        index = event.style.meta.get("option")
        if index is None or index >= self.table.option_count:
            return
        option = self.table.get_option_at_index(index)
        if option.disabled:
            self.collapsed.symmetric_difference_update(
                {option.id.removeprefix("author-")}
            )
            self.refresh_queue()
        elif event.style.meta.get("discussion"):
            self.action_discussion()
        elif not self.screen.has_class("preview"):
            self.focus_pr()

    @work()
    async def action_sync(self):
        button = self.query_one("#sync", Button)
        if button.disabled:
            return
        button.disabled = True
        button.label = "Syncing…"
        try:
            await asyncio.to_thread(refresh_now)
            self.comment_cache.clear()
            self.preview_key = None
            self.version = None
            self.notify("Inbox refreshed")
        except (*READ_ERRORS, sqlite3.Error, TypeError) as exc:
            self.notify("Refresh failed · " + clean(str(exc)), severity="error")
        finally:
            button.disabled = False
            button.label = "↻ Refresh"
            self.refresh_queue()

    def refresh_queue(self):
        if isinstance(self.screen, ModalScreen):
            return
        statuses = {r["name"]: r for r in self.db.execute("SELECT * FROM health")}
        info = []
        for name in ("runner", "github", "slack"):
            row = statuses.get(name)
            msg = row["value"] if row else "starting"
            if row and name != "slack":
                if name == "runner" and time.time() - row["updated"] > 45:
                    msg = "offline"
                elif name == "github":
                    msg += f" · {age(row['updated'])}"
            label = "GitHub" if name == "github" else name.title()
            info.append(f"{label}  {msg}")
        failure = self.db.execute(
            "SELECT error FROM requests WHERE error IS NOT NULL AND received>? ORDER BY received DESC LIMIT 1",
            (time.time() - 3600,),
        ).fetchone()
        if failure:
            info.insert(0, "Request · " + failure[0])
        self.query_one("#health", Static).update(clean("    │    ".join(info)))
        rows = inbox(self.db, self.archived)
        total = len(rows)
        if self.recent and not self.archived:
            cutoff = time.time() - RECENT_SECONDS
            rows = [
                row
                for row in rows
                if row["github_updated"] is None or row["github_updated"] >= cutoff
            ]
        self.hidden_count = total - len(rows)
        width = self.size.width
        mode = statuses["mode"]["value"] if "mode" in statuses else "private"
        repeat = statuses["repeat"]["value"] if "repeat" in statuses else "follow"
        self.settings = {
            "mode": mode,
            "repeat": repeat,
            "model": statuses["model"]["value"] if "model" in statuses else "",
        }
        version = (
            rows,
            width,
            int(time.time() / 60),
            self.archived,
            self.recent,
            self.focus_list,
            self.hidden_count,
            mode,
            repeat,
            self.author_filter,
            frozenset(self.collapsed),
        )
        if version == self.version:
            return
        self.version = version
        current = self.selected()
        me = CONFIG["login"]
        mine = sum(row["author"] == me for row in rows)
        self.screen.set_class(self.focus_list, "focus-list")
        self.query_one("#view", Button).label = (
            "Focus ⇄" if self.focus_list else "Classic ⇄"
        )
        selected = self.author_filter
        recent = self.query_one("#recent", Button)
        recent.display = not self.archived
        recent.label = ("✓ " if self.recent else "○ ") + (
            "Last 4d" if self.focus_list else "Last 4d L"
        )
        recent.set_class(self.recent, "selected")
        for key, title, value, count in [
            ("all", "All", None, len(rows)),
            ("mine", "Mine", me, mine),
            ("others", "Others", "*", len(rows) - mine),
        ]:
            button = self.query_one("#" + key, Button)
            button.label = title if width < 86 else f"{title}  {count}"
            button.set_class(selected == value, "selected")
        if selected == "*":
            rows = [r for r in rows if r["author"] != me]
        elif selected:
            rows = [r for r in rows if r["author"] == selected]
        self.rows = rows
        brand = Text("◆  ", style=BLUE)
        if width >= 76:
            brand.append("REVIEWS", style=f"bold {BRIGHT}")
        if width >= 90:
            brand.append(
                "   /   " + ("History" if self.archived else "Inbox"), style=MUTED
            )
        if width >= 110:
            brand.append(f"    {CONFIG['repo']}", style=MUTED)
        mode_color = {"private": MUTED, "draft": LAVENDER, "post": AMBER}
        brand.append(
            ("   ·   " if width >= 76 else "") + MODES[mode], style=mode_color[mode]
        )
        self.query_one("#brand", Static).update(brand)
        self.query_one("#history", Button).label = (
            "← Inbox" if self.archived else "History  H"
        )
        counts = Counter(row["status"] for row in rows)
        stats = Text()
        if self.hidden_count:
            stats.append(f"{self.hidden_count} older hidden   ", style=MUTED)
        for label, n, color in [
            (
                "Active",
                sum(counts[k] for k in ("reviewing", "queued", "starting")),
                BLUE,
            ),
            ("Reviewed", counts["ready"], GREEN),
            ("Changed", counts["changed"], AMBER),
            ("Failed", counts["failed"], RED),
            ("Manual", counts["waiting"], MUTED),
        ]:
            if n:
                stats.append(f"{n} {label}   ", style=color)
        if self.focus_list:
            stats = Text("↑ ↓ Browse   → Open   ← Back", style=MUTED)
            if self.hidden_count and width >= 145:
                stats.append(f"   ·   {self.hidden_count} older hidden")
        self.query_one("#stats", Static).update(stats)
        self.show_groups(current)

    def show_groups(self, current):
        groups = {}
        for row in self.rows:
            groups.setdefault(row["author"], []).append(row)
        me = CONFIG["login"]
        if me in groups:
            groups[me] = groups.pop(me)

        self.collapsed.intersection_update(groups)
        fold = self.query_one("#fold", Button)
        fold.label = "Expand all" if self.collapsed else "Collapse all"
        if self.size.width < 94:
            fold.label = "Expand" if self.collapsed else "Fold"
        fold.disabled = not groups
        options = []
        self.pr_by_id = {}
        selected = None
        for author, pulls in groups.items():
            collapsed = author in self.collapsed
            header = AuthorHeader(self.table, author, len(pulls), collapsed)
            options.append(Option(header, id=f"author-{author}", disabled=True))
            if collapsed:
                continue
            for row in pulls:
                key = f"pr-{row['number']}"
                if selected is None or (current and row["number"] == current["number"]):
                    selected = len(options)
                self.pr_by_id[key] = row
                options.append(Option(PullLine(row, self.focus_list), id=key))

        scroll = self.table.scroll_y
        previous_index = self.table.highlighted
        # Only user navigation opens the sidebar. Refreshes also move the cursor.
        with self.table.prevent(OptionList.OptionHighlighted):
            self.table.set_options(options)
            self.table.highlighted = selected
        if selected == previous_index:
            self.table.scroll_to(y=scroll, animate=False)
        elif selected is not None:
            self.call_after_refresh(self.table.scroll_to_highlight)
        if current and f"pr-{current['number']}" not in self.pr_by_id:
            self.set_view("list")
        self.render_detail()

    def on_option_list_option_highlighted(self, event):
        if event.option_list is self.table:
            self.focus_pr()

    def focus_pr(self):
        if not self.selected() or isinstance(self.screen, ModalScreen):
            return
        self.query_one("#detail").scroll_home(animate=False)
        if not self.screen.has_class("preview"):
            self.set_view("preview")
        self.render_detail()

    def set_view(self, view):
        expanded = view == "expanded"
        if view == "list":
            self.preview_key = None
        self.query_one("#quick-discussion", Button).display = view == "list"
        self.screen.set_class(view == "preview", "preview")
        self.screen.set_class(expanded, "expanded")
        self.query_one("#details", Button).label = (
            "Expand X" if view == "preview" else "Preview →"
        )
        self.query_one("#back", Button).label = "← Back" if expanded else "← Hide"
        detail = self.query_one("#detail")
        detail.can_focus = expanded
        if expanded:
            detail.focus()
        else:
            self.table.focus()

    def render_detail(self):
        row = self.selected()
        active = bool(
            row
            and (
                row["status"] in ("queued", "starting", "reviewing")
                or row["lifecycle"] != "OPEN"
            )
        )
        prior = bool(row and row["prior_id"])
        review = self.query_one("#review", Button)
        review.label = "Fresh review  R" if prior else "Review  ↵"
        review.set_class(not prior, "primary")
        review.disabled = active or not row
        followup = self.query_one("#followup", Button)
        followup.display = prior
        followup.disabled = active
        followup.tooltip = f"Recheck prior findings and look for new issues · {MODES[self.settings['mode']]}"
        self.query_one("#agent", Button).disabled = (
            not row
            or row["lifecycle"] != "OPEN"
            or not ((row["thread_id"] and row["pane"]) or (prior and not active))
        )
        self.query_one("#details", Button).disabled = not row
        self.query_one("#quick-discussion", Button).disabled = not row
        agent = self.query_one("#agent", Button)
        agent.display = not self.focus_list or not agent.disabled
        for button in self.query(".secondary"):
            action = button.id.removeprefix("small-")
            button.disabled = not row
            if action in ("draft", "post"):
                button.disabled = not can_deliver(row, action)
            if action == "approve":
                reason = approval_blocker(row) if row else "Choose a PR"
                button.disabled = bool(reason or row["number"] in self.approving)
                button.tooltip = (
                    reason or "Confirm a GitHub approval for this commit  ·  G"
                )
                button.label = (
                    "✓ Approved"
                    if row and row["my_review"] == "APPROVED"
                    else "Approve"
                )
            if action == "archive":
                button.label = "Restore  A" if self.archived else "Archive  A"
                button.disabled = not row or active
            button.set_class(
                self.focus_list and button.disabled and action != "archive",
                "unavailable",
            )
        empty = self.query_one("#empty", Static)
        empty.display = not row
        if not row:
            if self.rows:
                empty.update(
                    "Click an author to show their PRs, or press U to expand all."
                )
            elif self.hidden_count:
                empty.update(
                    "No matching PRs in the last 4 days. Press L to include older PRs."
                )
            elif self.author_filter:
                empty.update("No matching PRs. Choose All to clear the filter.")
            else:
                empty.update(
                    "Nothing here yet. Press H to switch between Inbox and History."
                )
            return
        if not self.screen.has_class("preview") and not self.screen.has_class(
            "expanded"
        ):
            return
        body = self.query_one("#body", Static)
        status, color = pr_status(row)
        self.query_one("#panel-status", Static).update(Text(status, style=color))
        detail = Text(f"#{row['number']}  ", style=f"bold {BLUE}")
        detail.append(clean(row["title"]) + "\n\n", style=f"bold {BRIGHT}")
        date = (
            datetime.fromtimestamp(row["created"]).strftime("%d %b %Y, %H:%M")
            if row["created"]
            else "unknown"
        )
        updated = (
            datetime.fromtimestamp(row["github_updated"]).strftime("%d %b %Y, %H:%M")
            if row["github_updated"]
            else "unknown"
        )
        detail.append_text(merge_detail(row))
        detail.append(
            f"\n@{row['author']}  ·  {row['source']}  ·  {row['head'][:8]}\nUpdated {updated}"
            + ("" if self.focus_list else f"\nOpened {date}"),
            style=MUTED,
        )
        if row["reviewed"] and row["reviewed"] != row["head"]:
            detail.append(
                f"    Older run · {row['reviewed'][:8]}", style=f"bold {AMBER}"
            )
        if row["parent_id"]:
            detail.append(f"    Follow-up to run {row['parent_id']}", style=BLUE)
        detail.append("\n\n")
        self.query_one("#info", Static).update(detail)
        self.preview_comments(row)
        detail = Text()
        if row["delivery_error"]:
            detail.append(clean(row["delivery_error"]) + "\n", style=RED)
        if row["delivery"] == "draft" and can_deliver(row, "post"):
            detail.append(
                "Pending on GitHub · P to preview and post · O to edit\n",
                style=LAVENDER,
            )
        elif row["delivery"] == "unverified":
            detail.append(
                "Could not match this draft · O to check GitHub\n", style=AMBER
            )
        if row["error"]:
            detail.append(clean(row["error"]) + "\n", style=RED)
        if row["report"]:
            body.update(Group(detail, Prose(row["report"])))
            return
        if row["status"] == "waiting":
            detail.append(
                "Press R to review your latest commit."
                if row["author"] == CONFIG["login"]
                else "Press R to review the latest commit.",
                style=MUTED,
            )
        elif row["status"] == "failed":
            detail.append(
                "Start a fresh review or open the previous chat.", style=MUTED
            )
        elif row["tab"]:
            detail.append(
                "Open Chat to watch the review and ask Codex questions.",
                style=MUTED,
            )
        else:
            detail.append("Waiting for an available reviewer.", style=MUTED)
        body.update(detail)

    def preview_comments(self, row):
        key = (
            row["number"],
            row["head"],
            row["github_updated"],
            row["comment_count"],
            row["id"],
            row["status"],
        )
        count = row["comment_count"]
        self.query_one("#discussion", Button).label = (
            f"Activity · {count}"
            if count is not None and self.size.width >= 94
            else "Activity C"
        )
        if self.preview_key == key:
            return
        self.preview_key = key
        preview = self.query_one("#snippets", Message)
        findings = [item for item in saved_review(self.db, row) if item.is_comment]
        if key in self.comment_cache:
            self.render_snippets(preview, findings, self.comment_cache[key])
        elif count:
            self.render_snippets(preview, findings, [], "Loading comments…")
            self.load_preview(key, row, preview, findings)
        else:
            self.render_snippets(preview, findings, [])

    @work(exclusive=True, group="previews")
    async def load_preview(self, key, row, preview, findings):
        await asyncio.sleep(0.45)
        if self.preview_key != key:
            return
        try:
            remote = await asyncio.to_thread(
                github_discussion, row["repo"], row["number"]
            )
        except READ_ERRORS:
            if self.preview_key == key:
                self.render_snippets(preview, findings, [], "Open Comments to retry.")
            return
        if self.preview_key == key:
            if len(self.comment_cache) >= 16:
                self.comment_cache.pop(next(iter(self.comment_cache)))
            self.comment_cache[key] = remote
            self.render_snippets(preview, findings, remote)

    def render_snippets(self, preview, findings, remote, note=""):
        items = findings + [item for item in remote if item.is_comment]
        posts = []
        row = self.selected()
        if not row:
            return
        owner = row["author"]
        for index, item in enumerate(items[:2]):
            label, body = item.messages[-1]
            author, _, date = label.partition("  ·  ")
            header = author_heading(author, owner)
            detail = item.location.split("/")[-1] if item.path else date
            if detail:
                header.append(("   " if header else "") + clean(detail), style=BLUE)
            snippet = excerpt(body)
            if header:
                header.append("\n")
            header.append(snippet[:155] + ("…" if len(snippet) > 155 else ""))
            posts.append(
                AuthorPost(
                    author, header, thread=index, avatar_url=item.avatars.get(author)
                )
            )
        if note:
            posts.append(Static(Text(note, style=MUTED)))
        elif len(items) > 2:
            posts.append(Static(Text(f"Read all {len(items)} threads  →", style=BLUE)))
        preview.update(posts)
        preview.display = bool(posts)

    def action_approve(self):
        if row := self.selected():
            self.confirm_approval(row)

    def confirm_approval(self, row):
        if reason := approval_blocker(row):
            return self.notify(reason, severity="warning")
        number = row["number"]
        if number in self.approving:
            return self.notify("Already submitting this approval")
        if self.db.execute(
            "SELECT 1 FROM pulls WHERE repo=? AND number=? AND head=? AND my_review='APPROVED'",
            (row["repo"], number, row["head"]),
        ).fetchone():
            return self.notify("You already approved this commit.")
        text = f"\n{row['repo']}#{number}  ·  {clean(row['title'])}\n@{row['author']}   ·   {row['head'][:12]}\n\n{merge_detail(row).plain}\n\n"
        if row["reviewed"] != row["head"] or row["status"] != "ready":
            text += "No completed Codex review for this commit.\n\n"
        elif row["findings"]:
            text += f"{row['findings']} inline Codex findings on this commit.\n\n"
        text += "This sends an approval only. It won’t publish your saved comments or merge the PR."

        async def submit_approval(confirmed):
            if not confirmed:
                return
            self.approving.add(number)
            try:
                await asyncio.to_thread(approve, row["repo"], number, row["head"])
                with self.db:
                    self.db.execute(
                        "UPDATE pulls SET my_review='APPROVED' WHERE repo=? AND number=? AND head=?",
                        (row["repo"], number, row["head"]),
                    )
                self.comment_cache.clear()
                self.preview_key = None
                self.notify(f"Approved #{number} at {row['head'][:8]}")
                if (
                    isinstance(self.screen, Reader)
                    and self.screen.row["number"] == number
                ):
                    self.screen.approved()
            except READ_ERRORS as exc:
                self.notify(clean(str(exc)), severity="error")
            finally:
                self.approving.discard(number)
                self.refresh_queue()

        self.push_screen(
            Confirm(
                f"Approve #{number} on GitHub as @{CONFIG['login']}?",
                text,
                action="Approve",
            ),
            submit_approval,
        )

    def action_mode(self):
        preview = (
            "\nPrivate keeps feedback here. Auto-draft prepares a pending GitHub review. "
            f"Auto-post publishes comments immediately as @{CONFIG['login']}.\n\n"
            "This includes follow-ups you start with Enter or F. "
            "Fresh manual reviews and reports without findings stay private."
        )

        def change(settings):
            if settings:
                for key, value in settings.items():
                    if value != self.settings[key]:
                        health(self.db, key, value)
                self.refresh_queue()
                self.notify("Review settings saved")

        self.push_screen(
            Confirm("Review settings", preview, self.settings.copy(), "Save settings"),
            change,
        )

    def action_draft(self):
        self.confirm_delivery("draft")

    def action_post(self):
        self.confirm_delivery("post")

    def confirm_delivery(self, mode):
        row = self.selected()
        if (
            not row
            or row["status"] != "ready"
            or row["lifecycle"] != "OPEN"
            or row["draft"]
        ):
            return self.notify("Review the current commit first")
        if not can_deliver(row, mode):
            return self.notify("Check the existing review on GitHub with O")
        if row["delivery"] == "draft":
            self.preview_draft(row)
            return
        self.show_delivery(row, mode)

    @work(exclusive=True, group="preview-draft")
    async def preview_draft(self, row):
        self.notify("Checking pending review on GitHub…", timeout=2)
        try:
            draft = await asyncio.to_thread(pending_draft, row)
        except READ_ERRORS as exc:
            self.notify(clean(str(exc)), severity="error")
            return
        current = self.selected()
        if (
            not isinstance(self.screen, ModalScreen)
            and current
            and current["id"] == row["id"]
            and can_deliver(current, "post")
            and current["delivery"] == "draft"
        ):
            self.show_delivery(row, "post", draft)

    def show_delivery(self, row, mode, draft=None):
        action = (
            "Create a pending GitHub review"
            if mode == "draft"
            else "Publish a GitHub comment review"
        )
        if draft is not None:
            action = "Post the pending GitHub review"
        title = f"{action} as @{CONFIG['login']}?"
        if draft is not None:
            body = draft.preview()
        else:
            payload = self.db.execute(
                "SELECT payload FROM deliveries WHERE run_id=?", (row["id"],)
            ).fetchone()[0]
            body = format_payload(json.loads(payload))
        preview = f"\n{row['repo']}#{row['number']} · {row['reviewed'][:8]}\n\n{clean(body)}\n\n"

        async def deliver(confirmed):
            if not confirmed:
                return
            try:
                result = await asyncio.to_thread(send_review, row["id"], mode, draft)
                self.comment_cache.clear()
                self.preview_key = None
                self.notify(
                    "Pending review created" if result == "draft" else "Review posted"
                )
            except (
                RuntimeError,
                ValueError,
                OSError,
                subprocess.SubprocessError,
            ) as exc:
                self.notify(clean(str(exc)), severity="error")
            self.refresh_queue()

        self.push_screen(
            Confirm(
                title,
                preview,
                action="Create draft" if mode == "draft" else "Post review",
            ),
            deliver,
        )

    def filter_by(self, author):
        self.author_filter = author
        self.table.highlighted = None
        self.version = None
        self.collapsed.clear()
        self.set_view("list")
        self.refresh_queue()

    def action_all(self):
        self.filter_by(None)

    def action_mine(self):
        self.filter_by(CONFIG["login"])

    def action_others(self):
        self.filter_by("*")

    def action_view(self):
        self.focus_list = not self.focus_list
        health(self.db, "layout", "focus" if self.focus_list else "classic")
        self.refresh_queue()

    def action_recent(self):
        if self.archived or self.screen.has_class("expanded"):
            return
        self.recent = not self.recent
        self.refresh_queue()
        self.table.focus()

    def action_fold(self):
        if self.screen.has_class("expanded"):
            return
        if self.collapsed:
            self.collapsed.clear()
        else:
            self.collapsed = {row["author"] for row in self.rows}
        self.refresh_queue()
        self.table.focus()

    def check_action(self, action, parameters):
        # The editor owns arrow keys and printable shortcuts while typing.
        return not isinstance(self.screen, ModalScreen)

    def action_open_selection(self):
        if self.screen.has_class("preview") or self.screen.has_class("expanded"):
            self.action_changes()
        else:
            self.focus_pr()

    def action_discussion(self):
        self.open_reader("activity")

    def action_changes(self):
        self.open_reader("changes")

    def open_reader(self, mode, thread=0):
        if row := self.selected():
            cached = (
                self.comment_cache.get(self.preview_key)
                if self.preview_key and self.preview_key[0] == row["number"]
                else None
            )
            self.push_screen(Reader(self.db, row, mode, cached, thread))

    def action_prompt(self):
        row = self.selected()

        def use_once(choice):
            if choice:
                strategy, text = choice
                self.action_review(strategy, prompt=text, row=row)

        self.push_screen(PromptEditor(row), use_once)

    def action_details(self):
        if (
            not self.selected()
            or isinstance(self.screen, ModalScreen)
            or self.screen.has_class("expanded")
        ):
            return
        if self.screen.has_class("preview"):
            self.set_view("expanded")
        else:
            self.focus_pr()

    def action_back(self):
        if isinstance(self.screen, ModalScreen):
            self.screen.dismiss(None)
        elif self.screen.has_class("expanded"):
            self.set_view("preview")
        elif self.screen.has_class("preview"):
            self.set_view("list")
        elif self.author_filter:
            self.action_all()
        elif self.archived:
            self.action_history()

    def action_history(self):
        self.archived = not self.archived
        self.filter_by(None)

    def action_default_review(self, row=None):
        row = row or self.selected()
        if not row:
            return
        # A reader may have stayed open while the agent finished in another tab.
        latest = next(
            (
                pr
                for pr in inbox(self.db, self.archived)
                if pr["number"] == row["number"] and pr["repo"] == row["repo"]
            ),
            None,
        )
        if not latest:
            return self.notify("This PR left the inbox. Reopen it to review.")
        self.action_review("follow" if latest["prior_id"] else "fresh", row=latest)

    def action_followup(self):
        self.action_review("follow")

    def action_review(self, strategy="fresh", prompt=None, row=None):
        row = row or self.selected()
        if row:
            if row["lifecycle"] != "OPEN":
                return self.notify("This PR is closed. Its report stays in History.")
            if row["status"] in ("starting", "reviewing", "queued"):
                return self.notify("Already queued or reviewing")
            if strategy == "follow" and not row["prior_id"]:
                return self.notify("Start a first review with R")
            if self.db.execute(
                "SELECT 1 FROM requests WHERE repo=? AND number=? AND processed=0 AND source='Manual'",
                (row["repo"], row["number"]),
            ).fetchone():
                return self.notify("Already checking GitHub")
            with self.db:
                request(
                    self.db,
                    "manual:" + uuid.uuid4().hex,
                    row["repo"],
                    row["number"],
                    "Manual",
                    time.time(),
                    strategy,
                    prompt if strategy == "follow" else prompt or default_prompt(),
                )
            mode = self.settings["mode"] if strategy == "follow" else "private"
            self.notify(f"Checking the latest commit on GitHub · {MODES[mode]}")

    def action_archive(self):
        row = self.selected()
        if row:
            if row["lifecycle"] != "OPEN":
                return self.notify("This PR is closed. Its report stays in History.")
            if row["status"] in ("starting", "reviewing", "queued"):
                return self.notify("Wait for the review to finish")
            with self.db:
                self.db.execute(
                    "UPDATE pulls SET archived=? WHERE repo=? AND number=?",
                    (not self.archived, row["repo"], row["number"]),
                )
            self.refresh_queue()

    async def action_agent(self):
        row = self.selected()
        if (
            row
            and row["status"] in ("starting", "reviewing", "queued")
            and not row["pane"]
        ):
            return self.notify("Preparing the Codex conversation")
        if not row or not (row["thread_id"] or row["prior_id"]):
            return self.notify("The Codex conversation is not ready yet")
        try:
            await asyncio.to_thread(
                open_chat, row["id"] if row["thread_id"] else row["prior_id"]
            )
        except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
            self.notify(clean(str(exc)), severity="error")

    def action_github(self):
        row = self.selected()
        if row:
            subprocess.Popen(
                [
                    OPEN,
                    f"https://github.com/{row['repo']}/pull/{row['number']}"
                    + ("/files" if row["delivery"] == "draft" else ""),
                ]
            )


if __name__ == "__main__":
    Dashboard().run()
