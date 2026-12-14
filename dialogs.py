"""Modal controls for the review inbox."""

import asyncio
import re
import subprocess
from typing import ClassVar

from rich.text import Text
from textual import work
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, OptionList, Static, TextArea
from websockets.exceptions import WebSocketException

from conversations import Codex, suggest_prompt
from delivery import MODES
from state import (
    BUILTIN_PROMPT,
    CONFIG,
    default_prompt,
    save_prompt,
)


def clean(value):
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]", "", value)


class Action(Button, can_focus=False):
    """Mouse actions leave keyboard focus on the list or report."""


class PromptEditor(ModalScreen):
    DEFAULT_CSS = """
    PromptEditor {align: center middle; background: #000000 75%;}
    PromptEditor #editor {width: 94%; max-width: 108; height: 94%; background: $background;
        border: round $divider; padding: 0 1;}
    PromptEditor #title {height: 2; color: $bright; text-style: bold;}
    PromptEditor #hint {height: auto; color: $muted; padding: 0 1;}
    PromptEditor #notice {height: 2; color: $accent; padding: 0 1;}
    PromptEditor TextArea {height: 1fr; background: $surface; border: tall $divider;}
    PromptEditor TextArea:focus {border: tall $primary;}
    PromptEditor .bar {height: 2; padding: 0 0;}
    """
    BINDINGS = (
        Binding("ctrl+s", "save", "Save default", priority=True),
        Binding("escape", "cancel", "Back", priority=True),
        Binding("ctrl+g", "suggest", "Suggest", priority=True),
    )

    def __init__(self, row):
        super().__init__()
        self.row = row
        self.original = default_prompt()
        self.before_suggestion = None

    def compose(self):
        available = (
            self.row
            and self.row["lifecycle"] == "OPEN"
            and self.row["status"]
            not in (
                "queued",
                "starting",
                "reviewing",
            )
        )
        label = (
            f"#{self.row['number']}  ·  {clean(self.row['title'])}"
            if self.row
            else CONFIG["repo"]
        )
        with Vertical(id="editor"):
            yield Static("Review prompt    /    " + label, markup=False, id="title")
            with Horizontal(classes="bar"):
                yield Action(
                    "Suggest  ^G",
                    id="suggest",
                    disabled=not self.row,
                    tooltip="Ask Codex for review checks based on the PR title and first 60 changed files",
                )
                yield Action("Undo suggestion", id="undo-suggestion", disabled=True)
                yield Action(
                    "Built-in",
                    id="builtin",
                    tooltip="Load the original prompt into the editor",
                )
                yield Action("Saved", id="saved", tooltip="Reload your saved default")
            yield TextArea(
                self.original,
                id="prompt-text",
                soft_wrap=True,
                highlight_cursor_line=False,
            )
            yield Static(
                "Save default applies to future reviews. Run once and Fresh once stay private. Follow up once uses your delivery setting.",
                id="hint",
            )
            yield Static(
                "Edit here. Arrow keys move the cursor. Esc closes without saving.",
                id="notice",
                markup=False,
            )
            with Horizontal(classes="bar"):
                yield Action("← Back", id="close-editor")
                yield Action("Save default  ^S", id="save", classes="primary")
                if self.row:
                    yield Action(
                        "Fresh once" if self.row["prior_id"] else "Run once",
                        id="once",
                        disabled=not available,
                    )
                    if self.row["prior_id"]:
                        yield Action(
                            "Follow up once", id="follow-once", disabled=not available
                        )

    def on_mount(self):
        self.editor = self.query_one(TextArea)
        self.editor.focus()

    def notice(self, text):
        self.query_one("#notice", Static).update(text)

    def action_cancel(self):
        self.dismiss(None)

    def action_save(self):
        try:
            save_prompt(self.editor.text)
        except (ValueError, OSError) as exc:
            self.notice(str(exc))
            return
        self.app.notify("Default saved for future reviews")
        self.dismiss(None)

    def action_suggest(self):
        if self.row and not self.query_one("#suggest", Button).disabled:
            self.request_suggestion()

    @work(exclusive=True)
    async def request_suggestion(self):
        button = self.query_one("#suggest", Button)
        button.disabled = True
        current = self.editor.text
        self.notice(
            "Codex is suggesting checks for this PR. Nothing will be saved or run."
        )
        try:
            result = await asyncio.to_thread(suggest_prompt, self.row, current)
        except (
            ValueError,
            RuntimeError,
            KeyError,
            OSError,
            subprocess.SubprocessError,
            WebSocketException,
        ) as exc:
            self.notice("Suggestion unavailable · " + clean(str(exc)))
            return
        finally:
            button.disabled = False
        if self.editor.text != current:
            self.notice(
                "You edited the prompt while Codex was working. Click Suggest to try again."
            )
            return
        self.before_suggestion = current
        self.query_one("#undo-suggestion", Button).disabled = False
        self.editor.load_text(clean(result))
        self.notice(
            "Codex suggestion · Unsaved. Review it before running once or changing your default."
        )
        self.editor.focus()

    def on_button_pressed(self, event):
        event.stop()
        source = event.button.id
        if source == "close-editor":
            self.action_cancel()
        elif source == "save":
            self.action_save()
        elif source == "suggest":
            self.action_suggest()
        elif source in ("once", "follow-once"):
            text = self.editor.text.strip()
            if not text:
                self.notice("Enter a review prompt before starting.")
                return
            self.dismiss(("fresh" if source == "once" else "follow", text))
        else:
            draft = {
                "saved": self.original,
                "builtin": BUILTIN_PROMPT,
                "undo-suggestion": self.before_suggestion,
            }[source]
            self.editor.load_text(draft)
            self.query_one("#undo-suggestion", Button).disabled = True
            self.notice("Loaded into editor. Your saved default is unchanged.")
            self.editor.focus()


class Models(ModalScreen):
    DEFAULT_CSS = """
    Models {align: center middle; background: #000000 75%;}
    Models #models {width: 56; height: auto; max-height: 90%; background: $background; border: round $divider; padding: 1;}
    Models OptionList {height: auto; max-height: 60vh; margin: 1 0;}
    """
    BINDINGS = (
        ("left", "cancel", "Back"),
        ("escape", "cancel", "Back"),
        ("right", "choose", "Choose"),
    )

    def __init__(self, current):
        super().__init__()
        self.current = current
        self.values = [""]

    def compose(self):
        with Vertical(id="models"):
            yield Static("Review model  ·  ↑ ↓ select  ·  → use")
            yield OptionList("Codex default", compact=True)
            yield Static("Loading available models…", id="model-state", markup=False)
            yield Action("← Back", id="model-back")

    @staticmethod
    def available():
        with Codex() as rpc:
            return rpc.call("model/list", limit=100)["data"]

    @work
    async def on_mount(self):
        options = self.query_one(OptionList)
        options.focus()
        note = self.query_one("#model-state", Static)
        try:
            models = await asyncio.to_thread(self.available)
        except (OSError, RuntimeError, ValueError, KeyError, WebSocketException):
            note.update(
                "Model list unavailable. Keep your selection or reset to default."
            )
            return
        for model in models:
            if not model.get("hidden"):
                self.values.append(model["model"])
                options.add_option(Text(model["displayName"]))
        if self.current in self.values:
            options.highlighted = self.values.index(self.current)
        note.update("Applies to future reviews after you save settings.")

    def action_choose(self):
        i = self.query_one(OptionList).highlighted
        if i is not None:
            self.dismiss(self.values[i])

    def on_option_list_option_selected(self, event):
        event.stop()
        self.action_choose()

    def on_button_pressed(self, event):
        event.stop()
        self.action_cancel()

    def action_cancel(self):
        self.dismiss(None)


class Confirm(ModalScreen):
    DEFAULT_CSS = """
    Confirm {align: center middle; background: #000000 75%;}
    Confirm #dialog {width: 85%; max-width: 94; height: 85%; background: $background;
        border: round $divider; padding: 0 2; }
    Confirm #heading {height: 2; content-align: left middle; color: $bright; text-style: bold;}
    Confirm #preview {height: 1fr; scrollbar-size: 1 1;}
    Confirm .option {width: 1fr; margin: 0 1 0 0;}
    """
    BINDINGS = (
        Binding("left", "cancel", "Back", priority=True),
        ("escape", "cancel", "Back"),
        ("y", "confirm", "Confirm"),
    )
    choices: ClassVar = {
        "1": "private",
        "2": "draft",
        "3": "post",
        "4": "follow",
        "5": "fresh",
    }

    def __init__(self, title, preview="", settings=None, action="Confirm"):
        super().__init__()
        self.title_text = title
        self.preview = preview
        self.settings = settings
        self.action_label = action

    def compose(self):
        with Vertical(id="dialog"):
            yield Static(self.title_text, markup=False, id="heading")
            with VerticalScroll(id="preview"):
                if self.settings:
                    yield Action(
                        "Model  ·  "
                        + (self.settings["model"] or "Codex default")
                        + "  ▾  6",
                        id="model",
                    )
                    yield Static(
                        "Delivery for incoming requests and follow-ups",
                        classes="caption",
                    )
                    with Horizontal(classes="bar"):
                        for key, label in MODES.items():
                            yield Action(label, id=key, classes="option")
                    yield Static(
                        "When someone asks again after a change", classes="caption"
                    )
                    with Horizontal(classes="bar"):
                        yield Action(
                            "Follow up in same chat", id="follow", classes="option"
                        )
                        yield Action("Start fresh", id="fresh", classes="option")
                yield Static(self.preview, markup=False)
            with Horizontal(classes="bar"):
                yield Action("← Back", id="cancel")
                yield Action(self.action_label + "  Y", id="accept", classes="primary")

    def on_mount(self):
        self.highlight_choices()
        self.query_one(VerticalScroll).focus()

    def highlight_choices(self):
        if self.settings:
            for button in self.query(".option"):
                button.set_class(button.id in self.settings.values(), "chosen")
                name = (
                    MODES.get(button.id)
                    or {"follow": "Follow up in same chat", "fresh": "Start fresh"}[
                        button.id
                    ]
                )
                button.label = (
                    "● " if button.id in self.settings.values() else "○ "
                ) + name

    def choose(self, value):
        self.settings["mode" if value in MODES else "repeat"] = value
        self.highlight_choices()

    def on_key(self, event):
        if self.settings and event.key == "6":
            self.pick_model()
        elif self.settings and event.key in self.choices:
            self.choose(self.choices[event.key])

    def on_button_pressed(self, event):
        event.stop()
        if event.button.id == "model":
            self.pick_model()
        elif event.button.id == "cancel":
            self.action_cancel()
        elif event.button.id == "accept":
            self.action_confirm()
        else:
            self.choose(event.button.id)

    def action_cancel(self):
        self.dismiss(None)

    def pick_model(self):
        def selected(value):
            if value is not None:
                self.settings["model"] = value
                self.query_one("#model", Button).label = (
                    "Model  ·  " + (value or "Codex default") + "  ▾  6"
                )

        self.app.push_screen(Models(self.settings["model"]), selected)

    def action_confirm(self):
        self.dismiss(self.settings or True)
