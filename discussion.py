"""Presentation of review threads shared by the inbox and the reader."""

import re
from pathlib import PurePosixPath
from typing import ClassVar

from rich import box
from rich.markdown import Markdown, TableElement
from rich.text import Text
from rich.theme import Theme

from dialogs import clean
from palette import AMBER, BLUE, BRIGHT, GREEN, LAVENDER, MUTED, RED

READING_THEME = Theme(
    {
        "markdown.code": LAVENDER,
        "markdown.link": BLUE,
        "markdown.link_url": MUTED,
        **{f"markdown.h{i}": f"bold {BRIGHT}" for i in range(1, 7)},
    }
)


class ReviewTable(TableElement):
    def __rich_console__(self, console, options):
        for table in super().__rich_console__(console, options):
            table.box = box.ROUNDED
            table.style = "none"
            table.border_style = "#53565c"
            table.pad_edge = True
            table.collapse_padding = False
            yield table


class Prose(Markdown):
    elements: ClassVar = {**Markdown.elements, "table_open": ReviewTable}

    def __init__(self, body):
        super().__init__(clean(body), hyperlinks=False)
        for token in self.parsed:
            if token.type == "inline" and token.children:
                first = token.children[0]
                if first.type == "text":
                    first.content = re.sub(
                        r"^\[([ xX])\] ",
                        lambda m: "☐ " if m[1] == " " else "☑ ",
                        first.content,
                    )

    def __rich_console__(self, console, options):
        with console.use_theme(READING_THEME):
            yield from super().__rich_console__(console, options)


def excerpt(body):
    """Keep the original Markdown for reading, strip decoration in the index."""
    text = re.sub(r"<!--.*?-->|</?[a-zA-Z][^>]*>", " ", clean(body), flags=re.DOTALL)
    text = re.sub(r"!?\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(
        r"^\s*(?:this is an automated review\.|automated review\s*\n)",
        "",
        text,
        flags=re.IGNORECASE,
    )
    return " ".join(text.replace("**", "").replace("`", "").lstrip("# ").split())


def initials(author):
    name = author.lstrip("@").removesuffix("[bot]")
    words = re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|[0-9]+", name)
    if len(words) > 1 and not words[-1].isdigit():
        return (words[0][0] + words[-1][0]).upper()
    return name[:2].upper() or "?"


def short_title(item):
    author, _, detail = item.messages[0][0].partition("  ·  ")
    if not author.startswith("@") or item.title == "PR description":
        return item.title
    action = item.title.partition("  ·  ")[2]
    suffix = detail if item.is_comment else action
    return initials(author) + ("   " + suffix if suffix else "")


def thread_label(item):
    """Two short lines, with a consistent gap between conversations."""
    title = PurePosixPath(item.location).name if item.path else short_title(item)
    text = Text(" ", no_wrap=True, overflow="ellipsis")
    if item.resolved:
        text.append("✓ ", style=GREEN)
    elif item.outdated:
        text.append("◷ ", style=AMBER)
    elif item.resolved is False:
        text.append("● ", style=BLUE)
    if len(item.messages) > 1:
        text.append(f"↳{len(item.messages) - 1}  ", style=BLUE)
    text.append(clean(title), style=f"bold {LAVENDER if item.head else BRIGHT}")
    text.append("\n " + excerpt(item.messages[0][1])[:160] + "\n ", style=MUTED)
    return text


def thread_context(item):
    if not item.hunk:
        return None
    # GitHub ends the original hunk at the commented line. Outdated threads
    # have no reliable line number on the new head.
    lines = [line for line in item.hunk.splitlines()[-3:] if not line.startswith("@@")]
    code = Text(no_wrap=True, overflow="ellipsis")
    for i, line in enumerate(lines):
        if i:
            code.append("\n")
        color = (
            GREEN if line.startswith("+") else RED if line.startswith("-") else MUTED
        )
        code.append("▸ " if i == len(lines) - 1 else "  ", style=BLUE)
        code.append(clean(line).expandtabs(4), style=color)
    return code
