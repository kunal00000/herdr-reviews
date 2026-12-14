"""Read-only discussion and file browser for one pull request."""

import asyncio
import subprocess
from datetime import datetime
from pathlib import PurePosixPath

from rich.console import Group
from rich.segment import Segment
from rich.style import Style
from rich.text import Text
from textual import work
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.geometry import Size
from textual.screen import ModalScreen
from textual.scroll_view import ScrollView
from textual.strip import Strip
from textual.widgets import Input, OptionList, Static
from textual.widgets.option_list import Option

from activity import ActivityView
from avatars import author_heading, author_post
from commands import OPEN
from delivery import approval_blocker
from dialogs import Action, clean
from discussion import Prose, excerpt, short_title, thread_context, thread_label
from media import Message
from palette import AMBER, BLUE, BRIGHT, GREEN, LAVENDER, MUTED, RED
from reader_data import (
    Discussion,
    compare,
    github_discussion,
    github_pages,
    patch,
    saved_review,
)
from sources import lookup

READ_ERRORS = (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError)


class PatchView(ScrollView):
    """Draw only visible lines, keeping line numbers fixed when panning."""

    lines = ()
    anchor = None

    def show_patch(self, lines, width, anchor):
        self.lines = lines
        self.anchor = anchor
        self.virtual_size = Size(width + 14, len(lines))
        self.scroll_to(x=0, y=max(0, (anchor or 0) - 4), animate=False)
        self.refresh()

    def on_click(self, event):
        i = self.scroll_offset.y + event.y
        if 0 <= i < len(self.lines) and isinstance(self.lines[i], Discussion):
            self.screen.open_thread(self.lines[i])

    def render_line(self, y):
        x, top = self.scroll_offset
        width = self.scrollable_content_region.width
        i = top + y
        if i >= len(self.lines) or width <= 14:
            return Strip.blank(width, self.rich_style)
        if isinstance(self.lines[i], Discussion):
            thread = self.lines[i]
            label = Text(
                f"  ↳ {short_title(thread)}   {excerpt(thread.messages[0][1])}"
            )
            label.truncate(width, overflow="ellipsis", pad=True)
            return Strip(
                [Segment(label.plain, Style(color=LAVENDER, bgcolor="#302c40"))]
            )
        left, right, line = self.lines[i]
        style = self.rich_style
        if left is None and right is None:
            style = Style(color=BLUE if line.startswith("@@") else MUTED)
        elif left is None:
            style = Style(color=GREEN, bgcolor="#1e3528")
        elif right is None:
            style = Style(color=RED, bgcolor="#402628")
        marker = " "
        if i == self.anchor:
            marker = "▶"
            style = Style(color=BRIGHT, bgcolor="#35466e", bold=True)
        gutter = Segment(
            f"{marker}{left or '':>5} {right or '':>5}  ",
            Style(color=BLUE if i == self.anchor else MUTED, bgcolor="#262626"),
        )
        code = Strip([Segment(clean(line), style)]).crop_extend(
            x, x + width - 14, style
        )
        return Strip([gutter, *code])


def path_label(path):
    return (
        clean(path.encode(errors="replace").decode())
        .replace("\n", "↵")
        .replace("\t", " ")
    )


def comment_feed(local, remote, summary):
    """Lead with actual feedback, then review summaries, votes and the description."""
    entries = local + remote
    threads = [item for item in entries if item.is_comment]
    return threads + [item for item in entries if not item.is_comment] + [summary]


class Reader(ModalScreen):
    DEFAULT_CSS = """
    Reader {background: $background;}
    Reader #reader-nav, Reader #reader-tools, Reader #more-tools {height: 1; padding: 0 1; background: $surface;}
    Reader #reader-title, Reader #reader-progress {width: 1fr; height: 1; color: $muted; text-wrap: nowrap; text-overflow: ellipsis;}
    Reader #reader-title {padding: 0 1; color: $foreground;}
    Reader #reader-foot, Reader #wide-foot {height: 1; padding: 0 2; color: $muted; background: $surface; text-wrap: nowrap; text-overflow: ellipsis;}
    Reader #feed, Reader #activity-tools, Reader #more-tools, Reader #wide-foot {display: none;}
    Reader.timeline #feed, Reader.timeline #activity-tools, Reader.more #more-tools, Reader.wide #wide-foot {display: block;}
    Reader #activity-tools {width: auto; height: 1;}
    Reader.timeline #split, Reader.timeline #reader-tools, Reader.wide #reader-foot {display: none;}
    Reader.timeline #reader-foot {display: none;}
    Reader.timeline.loading #reader-foot, Reader.timeline.partial #reader-foot {display: block;}
    Reader.reading #reader-nav, Reader.reading #more-tools {display: none;}
    Reader #reader-index {height: 1fr; width: 30%; min-width: 22; max-width: 46; margin-right: 1;}
    Reader #reader-main {width: 1fr; border-left: solid $divider;}
    Reader #location {height: auto; max-height: 4; padding: 0 1; background: $panel; color: $accent;}
    Reader #article {height: 1fr; padding: 1 2; scrollbar-size: 1 1;}
    Reader #messages > * {height:auto; margin-bottom:1;}
    Reader #messages > .reply {border-top: solid $divider; padding-top:1;}
    Reader #patch {height: 1fr; scrollbar-size: 1 1;}
    Reader #threads {display: none; height: 1; width: 1fr;}
    Reader.discussing #threads {display: block;}
    Reader.discussing #reader-progress {display: none;}
    Reader.discussing #reader-index {width: 35%; max-width: 52; background: $surface; margin-right: 0; scrollbar-size: 1 1;}
    Reader.discussing #reader-index > .option-list--option {padding: 0 1 0 0;}
    Reader.discussing #location {padding: 0 2; height: auto;}
    Reader #find {width: 1fr; height: 1; padding: 0 1; border: none; background: $panel; margin-right: 1;}
    Reader #find:focus {background: $selection;}
    Reader #thread-count {width: auto; min-width: 7; height: 1; margin-right: 1; text-align: center; color: $muted;}
    Reader.wide #reader-index {display: none;}
    Reader.wide #reader-main {border: none;}
    """
    BINDINGS = (
        Binding("enter", "default_review", "Review", priority=True),
        ("slash", "find", "Find"),
        Binding("right", "forward", "Comments or expand", priority=True),
        ("x", "expand", "Expand"),
        Binding("left", "previous", "Back", priority=True),
        ("escape", "return", "Back"),
        Binding("tab", "switch_view", "Comments / diff", priority=True),
        ("c", "activity", "Activity"),
        ("v", "changes", "Diff"),
        ("o", "open", "GitHub"),
        ("g", "approve", "Approve"),
        ("t", "chat", "Chat"),
        ("r", "review", "Review"),
        ("b", "context", "Toggle context"),
        ("space", "viewed", "Viewed"),
        ("ctrl+r", "reload", "Refresh"),
        ("shift+left", "pan(-1)", "Pan left"),
        ("shift+right", "pan(1)", "Pan right"),
    )

    def __init__(self, db, row, mode, cached=None, thread=0):
        super().__init__()
        self.db = db
        self.pr = None
        self.viewed = set()
        self.folded = set()
        self.full = False
        self.row = row
        self.mode = mode
        self.conversation = "discussion" if mode == "discussion" else "activity"
        self.activity_loaded = False
        self.image_sources = {}
        self.image_slots = asyncio.Semaphore(2)
        self.local = saved_review(db, row)
        self.cached = cached
        self.comments = None
        self.comparison = None
        self.scope = "all"
        self.file_scope = ""
        self.positions = {"discussion": thread, "changes": 0}

    def compose(self):
        with Horizontal(id="reader-nav"):
            yield Action("Back", id="return")
            yield Static(
                f"#{self.row['number']}   {clean(self.row['title'])}",
                id="reader-title",
                markup=False,
            )
            yield Action("Diff", id="changes", tooltip="Changed files  ·  V")
            yield Action(
                "Activity", id="activity", tooltip="Full PR conversation  ·  C"
            )
            yield Action(
                "Threads", id="discussion", tooltip="Search and filter threads  ·  /"
            )
            yield Action("More", id="more", tooltip="Review, approve and other actions")
        with Horizontal(id="more-tools"):
            yield Action(
                "Refresh", id="reload", tooltip="Refresh from GitHub  ·  Ctrl+R"
            )
            yield Action("GitHub O", id="open")
            reason = approval_blocker(self.row)
            yield Action(
                "✓ Approved" if self.row["my_review"] == "APPROVED" else "Approve",
                id="approve",
                classes="approve",
                disabled=bool(reason),
                tooltip=reason or "Confirm approval for this commit",
            )
            if self.row["thread_id"] or self.row["prior_id"]:
                yield Action(
                    "Chat T", id="chat", disabled=self.row["lifecycle"] != "OPEN"
                )
            else:
                yield Action(
                    "Review ↵",
                    id="review",
                    classes="primary",
                    disabled=self.row["lifecycle"] != "OPEN"
                    or self.row["status"] in ("starting", "queued", "reviewing"),
                )
            with Horizontal(id="activity-tools"):
                yield Action("Top", id="beginning")
                yield Action("Latest", id="latest")
                yield Action(
                    "Focus",
                    id="expand",
                    tooltip="Hide controls  ·  X or Esc to restore",
                )
        with Horizontal(id="reader-tools"):
            yield Action(
                "Full context B",
                id="context",
                tooltip="Show unchanged lines between hunks",
            )
            yield Action(
                "Mark viewed", id="viewed", tooltip="Toggle viewed locally  ·  Space"
            )
            yield Static(id="reader-progress", markup=False)
            with Horizontal(id="threads"):
                yield Action(
                    "All", id="all", tooltip="All threads, reviews and PR description"
                )
                yield Action(
                    "Open", id="unresolved", tooltip="Unresolved GitHub threads"
                )
                yield Action("File", id="file")
                yield Input(
                    placeholder="/ Find by author, file or text",
                    id="find",
                    compact=True,
                )
                yield Action("↑ Prev", id="prev")
                yield Static(id="thread-count", markup=False)
                yield Action("Next ↓", id="next")
        yield ActivityView(id="feed")
        with Horizontal(id="split"):
            yield OptionList(id="reader-index", compact=True)
            with Vertical(id="reader-main"):
                yield Static(id="location", markup=False)
                with VerticalScroll(id="article"):
                    yield Message(id="messages")
                yield PatchView(id="patch")
        yield Static(id="reader-foot", markup=False)
        yield Static(id="wide-foot", markup=False)

    def on_mount(self):
        self.feed = self.query_one("#feed", ActivityView)
        self.index = self.query_one("#reader-index", OptionList)
        self.article = self.query_one("#article")
        self.code = self.query_one("#patch", PatchView)
        self.location = self.query_one("#location", Static)
        self.foot = self.query_one("#reader-foot", Static)
        self.progress = self.query_one("#reader-progress", Static)
        self.context_button = self.query_one("#context", Action)
        self.mark = self.query_one("#viewed", Action)
        self.search = self.query_one("#find", Input)
        self.load(self.mode)

    def on_resize(self, event):
        small = event.size.width < 89
        self.set_class(small, "compact-reader")
        self.query_one("#reload", Action).label = "↻" if small else "Refresh"
        self.query_one("#prev", Action).label = "↑" if small else "↑ Prev"
        self.query_one("#next", Action).label = "↓" if small else "Next ↓"
        self.query_one("#find", Input).placeholder = (
            "/ Find" if small else "/ Find by author, file or text"
        )

    def check_action(self, action, parameters):
        if isinstance(self.focused, Input):
            return action == "return"
        return True

    def action_default_review(self):
        self.app.action_default_review(self.row)

    def action_find(self):
        if self.mode == "activity":
            self.load("discussion", find=True)
        elif self.mode == "discussion":
            self.search.focus()

    def action_more(self):
        self.toggle_class("more")
        self.query_one("#more", Action).set_class(self.has_class("more"), "selected")

    def action_beginning(self):
        self.feed.scroll_home(animate=False)

    def action_latest(self):
        self.feed.scroll_end(animate=False)

    def on_input_changed(self, event):
        if self.mode == "discussion" and self.comments is not None:
            self.show_comments(self.comments)

    def on_input_submitted(self, event):
        event.stop()
        self.index.focus()

    def on_key(self, event):
        if self.search.has_focus and event.key in ("up", "down"):
            event.stop()
            self.index.focus()

    def action_prev(self):
        self.index.action_cursor_up()
        if not self.has_class("wide"):
            self.index.focus()

    def action_next(self):
        self.index.action_cursor_down()
        if not self.has_class("wide"):
            self.index.focus()

    async def on_button_pressed(self, event):
        event.stop()
        if event.button.id in ("all", "unresolved", "file"):
            self.scope = event.button.id
            if self.scope == "all":
                self.search.value = ""
            self.show_comments(self.comments or self.local)
            if not self.has_class("wide"):
                self.index.focus()
            return
        if self.search.has_focus:
            self.set_focus(self.index)
        if self.has_class("more") and event.button.id != "more":
            self.action_more()
        await self.run_action(event.button.id)

    def action_forward(self):
        if self.mode == "changes":
            self.load(self.conversation)
        elif self.mode == "activity":
            self.action_discussion()
        else:
            self.action_expand()

    def action_previous(self):
        if self.mode != "changes" and not self.has_class("wide"):
            self.action_changes()
        else:
            self.action_return()

    def action_return(self):
        if self.has_class("reading"):
            self.remove_class("reading")
        elif self.has_class("more"):
            self.action_more()
        elif self.search.has_focus:
            self.search.value = ""
            self.index.focus()
        elif self.has_class("wide"):
            self.remove_class("wide")
            self.index.focus()
            self.update_navigation()
        else:
            self.dismiss()

    def action_expand(self):
        if self.mode == "activity":
            if self.has_class("more"):
                self.action_more()
            self.toggle_class("reading")
            self.feed.focus()
            if self.has_class("reading"):
                self.notify("X or Esc brings the header back", timeout=2)
            return
        if self.index.highlighted is not None:
            self.add_class("wide")
            (self.code if self.code.display else self.article).focus()
            self.update_navigation()

    def update_navigation(self):
        wide = self.has_class("wide")
        changes = self.mode == "changes"
        self.query_one("#return", Action).label = "← Back" if wide else "Back"
        if wide:
            self.query_one("#wide-foot", Static).update(
                "↑ ↓ Scroll   ← Collapse   "
                + ("→ Conversation   Shift+←/→ Pan" if changes else "")
            )
        for key in ("activity", "discussion", "changes"):
            self.query_one("#" + key).set_class(self.mode == key, "selected")

    def action_pan(self, direction):
        if self.code.display:
            self.code.scroll_relative(x=direction * 16, animate=False)

    def action_open(self):
        url = f"https://github.com/{self.row['repo']}/pull/{self.row['number']}"
        if self.mode == "changes":
            url += "/files"
        elif self.comments and self.index.highlighted_option:
            thread_url = self.comments[self.positions["discussion"]].url
            if thread_url.startswith((url + "#", url + "/files#")):
                url = thread_url
        subprocess.Popen([OPEN, url])

    def action_approve(self):
        if self.query_one("#approve", Action).disabled:
            return
        if self.pr and self.pr["headRefOid"] != self.row["head"]:
            return self.notify(
                "The revision changed. Reopen this PR from the updated inbox.",
                severity="warning",
            )
        self.app.confirm_approval(self.row)

    def approved(self):
        button = self.query_one("#approve", Action)
        button.disabled = True
        button.label = "✓ Approved"
        self.action_reload()

    def action_switch_view(self):
        self.load(self.conversation if self.mode == "changes" else "changes")

    def action_activity(self):
        if self.mode != "activity":
            self.load("activity")

    def action_discussion(self):
        if self.mode != "discussion":
            self.load("discussion")

    def action_changes(self):
        if self.mode != "changes":
            self.load("changes")

    async def action_chat(self):
        if self.query("#chat:enabled"):
            await self.app.action_agent()

    def action_review(self):
        if self.query("#review:enabled"):
            self.dismiss()
            self.app.action_review(row=self.row)

    def action_context(self):
        if self.mode == "changes" and self.index.highlighted is not None:
            self.full = not self.full
            self.show_selected()

    def action_viewed(self):
        if (
            self.mode != "changes"
            or not self.comparison
            or self.index.highlighted is None
        ):
            return
        i = self.positions["changes"]
        file = self.comparison.files[i]
        key = (*self.revision, file.path)
        with self.db:
            if file.path in self.viewed:
                self.db.execute(
                    "DELETE FROM viewed_files WHERE repo=? AND number=? AND base=? AND head=? AND path=?",
                    key,
                )
                self.viewed.remove(file.path)
            else:
                self.db.execute(
                    "INSERT OR IGNORE INTO viewed_files VALUES(?,?,?,?,?)", key
                )
                self.viewed.add(file.path)
        self.index.replace_option_prompt(str(i), self.file_label(file))
        self.file_progress(file)

    def open_thread(self, comment):
        self.scope = "all"
        self.search.value = ""
        self.positions["discussion"] = self.comments.index(comment)
        self.load("discussion")

    def jump_to_diff(self, index):
        self.positions["discussion"] = index
        self.load("changes", target=self.comments[index])

    def action_reload(self):
        self.activity_loaded = False
        self.local = saved_review(self.db, self.row)
        self.pr = self.comparison = self.comments = self.cached = None
        self.load(self.mode)

    def message(self, title, body):
        self.location.update(title)
        self.code.display = False
        self.article.display = True
        self.query_one("#messages", Message).update(body)
        self.article.scroll_home(animate=False)

    @work(exclusive=True, group="reader-data")
    async def load(self, mode, target=None, find=False):
        if (
            mode == "changes"
            and self.mode == "discussion"
            and self.index.highlighted is not None
        ):
            target = (self.comments or self.local)[self.positions["discussion"]]
        if (
            mode != "changes"
            and self.mode == "changes"
            and self.comparison
            and self.index.highlighted_option
        ):
            current = self.comparison.files[self.positions["changes"]].path
            if current != self.file_scope:
                self.file_scope = current
                if self.scope == "file":
                    self.scope = "all"
        if self.has_class("more"):
            self.action_more()
        if mode != "activity":
            self.remove_class("reading")
        self.add_class("loading")
        self.remove_class("partial")
        self.mode = mode
        if mode != "changes":
            self.conversation = mode
        self.set_class(mode == "activity", "timeline")
        self.set_class(mode == "discussion", "discussing")
        self.remove_class("wide")
        (self.feed if mode == "activity" else self.index).focus()
        self.update_navigation()
        self.index.clear_options()
        self.query_one("#threads").disabled = True
        self.context_button.display = self.mark.display = False
        self.progress.update("")
        self.message("Loading…", "")
        self.foot.update("Reading GitHub…")
        args = self.row["repo"], self.row["number"]
        if (
            self.comments is None
            and mode == "discussion"
            and self.local
            and not self.positions["discussion"]
        ):
            self.show_comments(self.local)
        try:
            if self.pr is None:
                self.pr = await asyncio.to_thread(lookup, *args)
            if self.comments is None:
                summary = Discussion(
                    "PR description",
                    [
                        (
                            f"@{self.row['author']}  ·  →  {self.pr['baseRefName']}  ·  {self.pr['headRefOid'][:8]}",
                            self.pr["body"] or "No description.",
                        )
                    ],
                )
                summary.is_comment = False
                try:
                    remote = (
                        self.cached
                        if self.cached is not None
                        and datetime.fromisoformat(self.pr["updatedAt"]).timestamp()
                        == self.row["github_updated"]
                        else await asyncio.to_thread(github_discussion, *args)
                    )
                    self.partial = False
                except READ_ERRORS:
                    remote = []
                    self.partial = True
                self.image_sources = {
                    url: endpoint
                    for item in remote
                    for url, endpoint in item.image_sources.items()
                }
                self.comments = comment_feed(self.local, remote, summary)
            if mode == "activity":
                if not self.activity_loaded:
                    try:
                        events = await asyncio.to_thread(
                            github_pages, f"{args[0]}/issues/{args[1]}/timeline"
                        )
                    except READ_ERRORS:
                        events = []
                        self.partial = True
                    await self.feed.populate(self.pr, self.row, events, self.comments)
                    self.activity_loaded = True
                self.feed.focus()
            elif mode == "discussion":
                self.show_comments(self.comments)
                if find:
                    self.search.focus()
            else:
                if self.comparison is None:
                    self.message("Comparing commits…", "")
                    self.comparison = await asyncio.to_thread(
                        compare, self.row["repo"], self.pr
                    )
                    self.revision = (*args, self.comparison.base, self.comparison.head)
                    self.viewed = {
                        r[0]
                        for r in self.db.execute(
                            "SELECT path FROM viewed_files WHERE repo=? AND number=? AND base=? AND head=?",
                            self.revision,
                        )
                    }
                self.show_files(target)
            self.remove_class("loading")
            if self.partial:
                self.add_class("partial")
                self.foot.update(
                    Text(
                        "Some GitHub activity is unavailable · Refresh to retry",
                        style=AMBER,
                    )
                )
        except READ_ERRORS as exc:
            self.remove_class("timeline", "loading", "reading")
            if self.index.option_count:
                self.foot.update(
                    Text(
                        "GitHub unavailable · showing saved review only · Refresh to retry",
                        style=AMBER,
                    )
                )
            else:
                self.message(
                    "Couldn’t load this view", Text(clean(str(exc)), style=RED)
                )
                self.foot.update("Refresh to retry  ·  O GitHub  ·  ← Back")

    def set_index(self, labels, selected):
        if not labels:
            return
        with self.index.prevent(OptionList.OptionHighlighted):
            self.index.set_options(labels)
            self.index.highlighted = (
                self.index.get_option_index(str(selected))
                if selected is not None
                else None
            )
        self.show_selected()
        self.call_after_refresh(self.index.scroll_to_highlight)

    def show_comments(self, items):
        self.query_one("#threads").disabled = False
        scope = self.file_scope
        query = self.search.value.casefold().strip()
        opened = sum(item.resolved is False for item in items)
        file_count = sum(item.path == scope for item in items) if scope else 0
        for key, title, count in (
            ("all", "All", len(items)),
            ("unresolved", "Open", opened),
            ("file", "File", file_count),
        ):
            button = self.query_one("#" + key, Action)
            button.label = f"{title} {count}" if self.size.width >= 105 else title
            button.set_class(self.scope == key, "selected")
            if key == "file":
                button.display = bool(scope)
                button.tooltip = path_label(scope)
            if key == "unresolved":
                button.display = self.scope == key or any(
                    t.resolved is not None for t in items
                )
        labels = []
        for i, item in enumerate(items):
            if self.scope == "unresolved" and item.resolved is not False:
                continue
            if self.scope == "file" and item.path != scope:
                continue
            if (
                query
                and query not in (item.title + " " + item.location).casefold()
                and not any(
                    query in (by + " " + text).casefold() for by, text in item.messages
                )
            ):
                continue
            labels.append(Option(thread_label(item), id=str(i)))
        for key in ("prev", "next"):
            self.query_one("#" + key, Action).disabled = len(labels) < 2
        if not labels:
            self.index.clear_options()
            self.query_one("#thread-count", Static).update("0 / 0")
            self.message(
                "No matching threads",
                "Try another search or choose All to clear filters.",
            )
        else:
            selected = self.positions["discussion"]
            if not any(option.id == str(selected) for option in labels):
                selected = int(labels[0].id)
            self.set_index(labels, selected)
        self.foot.update("↑ ↓ Threads    ← Diff    → Expand    / Search    Esc Back")

    def file_label(self, file):
        status = file.status
        if file.path in self.viewed:
            status = "✓"
        label = Text(
            f" {status}  ",
            style={"✓": GREEN, "A": GREEN, "D": RED, "R": LAVENDER}.get(status, BLUE),
        )
        label.append(
            path_label(PurePosixPath(file.path).name),
            style=MUTED if status == "✓" else BRIGHT,
        )
        return label

    def file_progress(self, file):
        self.context_button.display = self.mark.display = True
        self.context_button.label = "Hunks B" if self.full else "Full context B"
        self.mark.label = "✓ Viewed" if file.path in self.viewed else "Mark viewed"
        self.progress.update(
            f"{len(self.viewed)}/{len(self.comparison.files)} viewed locally   ·   {self.comparison.head[:8]}"
        )

    def on_click(self, event):
        if event.widget is not self.index or self.mode != "changes":
            return
        i = event.style.meta.get("option")
        if i is None or i >= self.index.option_count:
            return
        option = self.index.get_option_at_index(i)
        if option.disabled:
            self.folded.symmetric_difference_update({option.id})
            self.show_files(None)

    def show_files(self, target):
        diff = self.comparison
        if not diff.files:
            self.message("No changed files", "The head matches its merge base.")
            self.foot.update("→ Comments")
            return
        labels = []
        selected = min(self.positions["changes"], len(diff.files) - 1)
        directory = None
        visible = []
        if target and target.path:
            self.folded.discard("dir-" + str(PurePosixPath(target.path).parent))
        for i, file in enumerate(diff.files):
            parent = PurePosixPath(file.path).parent
            key = "dir-" + str(parent)
            collapsed = key in self.folded
            if parent != directory:
                directory = parent
                arrow = "▸" if collapsed else "▾"
                folder = path_label(str(parent) if parent.parts else "Root")
                labels.append(
                    Option(
                        Text(f" {arrow}  {folder}", style=f"bold {MUTED}"),
                        id=key,
                        disabled=True,
                    )
                )
            if collapsed:
                continue
            visible.append(i)
            labels.append(Option(self.file_label(file), id=str(i)))
            if target and file.path == target.path:
                selected = i
        if selected not in visible:
            selected = visible[0] if visible else None
        self.set_index(labels, selected)
        if selected is None:
            self.context_button.display = self.mark.display = False
            self.message("Folders collapsed", "Click a folder to reopen its files.")
            return
        self.foot.update(
            "↑ ↓ Files   → Conversation   ← Back   X Expand   Shift+←/→ Pan   Space Viewed"
        )
        if target and target.path and diff.files[selected].path != target.path:
            self.foot.update(
                Text(
                    "This comment’s file is absent from the current diff · → Comments",
                    style=AMBER,
                )
            )

    def on_option_list_option_highlighted(self, event):
        event.stop()
        self.show_selected()

    def show_selected(self):
        option = self.index.highlighted_option
        if not option or option.disabled:
            return
        i = int(option.id)
        self.positions[self.mode] = i
        if self.mode == "changes":
            file = self.comparison.files[i]
            self.file_progress(file)
            self.show_file(file)
            return
        entry = (self.comments or self.local)[i]
        self.query_one("#thread-count", Static).update(
            f"{self.index.highlighted + 1} / {self.index.option_count}"
        )
        title = Text(
            path_label(entry.location) or entry.title.split("  ·  ")[-1],
            style=f"bold {BRIGHT}",
        )
        if entry.outdated:
            title.append("   Outdated", style=AMBER)
        if entry.resolved is not None:
            title.append(
                "   ✓ Resolved" if entry.resolved else "   ● Open",
                style=GREEN if entry.resolved else BLUE,
            )
        if len(entry.messages) > 1:
            replies = len(entry.messages) - 1
            title.append(
                f"   {replies} " + ("reply" if replies == 1 else "replies"), style=MUTED
            )
        posts = []
        if context := thread_context(entry):
            posts.append(Static(context))
        for index, (label, body) in enumerate(entry.messages):
            author, _, detail = label.partition("  ·  ")
            byline = author_heading(author, self.row["author"])
            if detail:
                byline.append(("   " if byline else "") + clean(detail), style=MUTED)
            posts.append(
                author_post(
                    author,
                    Group(byline, Prose(body)),
                    avatar_url=entry.avatars.get(author),
                    classes="reply" if index else None,
                )
            )
        self.message(title, posts)

    @work(exclusive=True, group="reader-patch")
    async def show_file(self, file):
        title = path_label(
            f"{file.previous} → {file.path}" if file.previous else file.path
        )
        self.message(title, "Loading diff…")
        comment = self.comments[
            min(self.positions["discussion"], len(self.comments) - 1)
        ]
        stale = comment.head and comment.head != self.comparison.head
        target = comment if comment.path == file.path and not stale else None
        try:
            lines, width, anchor, added, removed = await asyncio.to_thread(
                patch, self.comparison, file, self.comments, target, self.full
            )
        except READ_ERRORS as exc:
            self.message(title, Text(clean(str(exc)), style=RED))
            return
        if (
            self.mode != "changes"
            or not self.comparison
            or self.index.highlighted is None
            or self.comparison.files[self.positions["changes"]] != file
        ):
            return
        if target and target.line and anchor is None:
            title += "  ·  line outside current diff"
        elif comment.path == file.path and stale:
            title += "  ·  finding on an older commit"
        heading = Text(title)
        if added or removed:
            heading.append(f"   +{added}", style=GREEN)
            heading.append(f"  −{removed}", style=RED)
        self.location.update(heading)
        self.article.display = False
        self.code.display = True
        self.code.show_patch(lines, width, anchor)
        if self.has_class("wide"):
            self.code.focus()
