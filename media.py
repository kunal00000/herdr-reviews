"""Render PR attachments on demand. Only GitHub image hosts are fetched automatically."""

import asyncio
import html
import json
import re
import subprocess
from functools import lru_cache
from http.client import HTTPException
from io import BytesIO
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, build_opener

from PIL import Image
from rich.console import Group
from rich.text import Text
from textual import work
from textual.containers import Vertical
from textual.widgets import Static
from textual_image.widget import Image as TerminalImage

from commands import OPEN, run
from dialogs import Action, clean
from discussion import Prose
from reader_data import ASSET

MAX_BYTES = 6 * 1024 * 1024
IMAGE_HOSTS = {
    "private-user-images.githubusercontent.com",
    "user-images.githubusercontent.com",
    "raw.githubusercontent.com",
}
IMAGE = re.compile(
    r"""(?:<a\b(?P<anchor>[^>]*)>\s*)?<img\b(?P<img>[^>]+)>(?:\s*</a>)?"""
    r"""|\[?!\[(?P<alt>[^\]]*)\]\((?P<url>[^\s)]+)(?:\s+["'][^)]*["'])?\)(?:\]\((?P<link>[^)]+)\))?""",
    re.IGNORECASE,
)


def attribute(tag, name):
    match = re.search(
        rf"""\b{name}\s*=\s*(['"])(.*?)\1""", tag, re.IGNORECASE | re.DOTALL
    )
    return html.unescape(match[2]) if match else ""


def host(url):
    if clean(url) != url or any(c.isspace() for c in url):
        return ""
    try:
        parsed = urlsplit(url)
        if (
            parsed.scheme == "https"
            and parsed.netloc
            and not re.search(r"[\s\\\x00-\x1f@]", parsed.netloc)
        ):
            return parsed.netloc.lower()
    except ValueError:
        pass
    return ""


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def signed_image(repo, endpoint, asset_id):
    # gh handles credentials. Only the signed image URL goes to the image host.
    if not re.fullmatch(
        r"(?:pulls/\d+(?:/reviews/\d+)?|(?:issues|pulls)/comments/\d+)", endpoint
    ):
        raise ValueError("Unknown attachment source")
    raw = run(
        "gh",
        "api",
        f"repos/{repo}/{endpoint}",
        "-H",
        "Accept: application/vnd.github.full+json",
        timeout=15,
    )
    for tag in re.findall(
        "<img\\b[^>]+>", json.loads(raw).get("body_html") or "", re.IGNORECASE
    ):
        src = attribute(tag, "src")
        if host(src) in IMAGE_HOSTS and asset_id in urlsplit(src).path:
            return src
    raise ValueError("No signed image available")


@lru_cache(maxsize=8)
def thumbnail(repo, endpoint, url):
    if asset := ASSET.fullmatch(url):
        url = signed_image(repo, endpoint, asset[1])
    if host(url) not in IMAGE_HOSTS:
        raise ValueError("External image")
    with build_opener(NoRedirects).open(url, timeout=10) as response:
        data = response.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("Large image")
    with Image.open(BytesIO(data), formats=("JPEG", "PNG", "WEBP", "GIF")) as source:
        if source.width * source.height > 12_000_000:
            raise ValueError("Large image")
        source.thumbnail((960, 600))
        return source.convert("RGBA")


class PreviewButton(Action):
    def render_lines(self, crop):
        # Offscreen rows are measured too. Only a painted button should start I/O.
        if self.parent.pending:
            self.parent.pending = False
            self.call_after_refresh(self.parent.load_image)
        return super().render_lines(crop)


class Attachment(Vertical):
    DEFAULT_CSS = """
    Attachment {height:auto; width: 1fr; margin: 1 0;}
    Attachment .preview {height:auto; width:100%; max-width:76; pointer:pointer;}
    Attachment .attachment-link {max-width: 100%;}
    """

    def __init__(self, url, label, link):
        super().__init__()
        self.url = url
        self.target = link if host(link) else url
        self.caption = " ".join(clean(label).split())[:64]
        if self.caption.lower() in ("", "image", "screenshot"):
            self.caption = "Open image"
        self.pending = bool(ASSET.fullmatch(url) or host(url) in IMAGE_HOSTS)
        self.preview = TerminalImage(classes="preview") if self.pending else None

    def compose(self):
        yield PreviewButton(
            Text(self.caption + "  ↗"),
            classes="attachment-link",
            tooltip=host(self.target),
        )
        if self.preview is not None:
            yield self.preview

    @work()
    async def load_image(self):
        if not self.is_mounted:
            return
        reader = self.screen
        button = self.query_one(PreviewButton)
        button.label = Text(self.caption + "  ↗  ·  Loading…")
        endpoint = reader.image_sources.get(self.url, f"pulls/{reader.row['number']}")
        try:
            async with reader.image_slots:
                image = await asyncio.to_thread(
                    thumbnail, reader.row["repo"], endpoint, self.url
                )
            if not self.is_mounted:
                return
            widget = self.preview
            widget.styles.max_width = max(
                4, min(76, round(36 * image.width / image.height))
            )
            widget.image = image
            button.label = Text(self.caption + "  ↗")
        except (
            ValueError,
            SyntaxError,
            HTTPException,
            RuntimeError,
            OSError,
            subprocess.SubprocessError,
            Image.DecompressionBombError,
        ):
            if self.is_mounted:
                button.tooltip = f"Preview unavailable · Open on {host(self.target)}"
                button.label = Text(self.caption + "  ↗  ·  No preview")

    def on_button_pressed(self, event):
        event.stop()
        subprocess.Popen([OPEN, self.target])

    def on_click(self, event):
        if isinstance(event.widget, TerminalImage):
            subprocess.Popen([OPEN, self.url])

    def on_unmount(self):
        if self.preview is not None:
            self.preview.image = None


def parts(block):
    """Split at image markup, preserving nested replies and literal code examples."""
    if isinstance(block, Group):
        for part in block.renderables:
            yield from parts(part)
        return
    if not isinstance(block, Prose):
        yield block
        return
    if "![" not in block.markup and "<img" not in block.markup.lower():
        yield block
        return
    protected = set()
    for token in block.parsed:
        if token.type in ("fence", "code_block") and token.map:
            protected.update(range(*token.map))
    start = line = previous = 0
    for match in IMAGE.finditer(block.markup):
        line += block.markup.count("\n", previous, match.start())
        previous = match.start()
        line_start = block.markup.rfind("\n", 0, previous) + 1
        if line in protected or block.markup.count("`", line_start, previous) % 2:
            continue
        tag = match["img"] or ""
        url = match["url"] or attribute(tag, "src")
        link = match["link"] or attribute(match["anchor"] or "", "href")
        if not host(url):
            continue
        before = block.markup[start : match.start()].strip()
        if before:
            yield Prose(before)
        yield Attachment(url, match["alt"] or attribute(tag, "alt"), link)
        start = match.end()
    if not start:
        yield block
    elif tail := block.markup[start:].strip():
        yield Prose(tail)


class Message(Vertical):
    DEFAULT_CSS = "Message {height:auto;}"

    def update(self, body):
        self.body = body
        self.refresh(recompose=True)

    def compose(self):
        if not hasattr(self, "body"):
            return
        if isinstance(self.body, list):
            yield from self.body
        else:
            yield Static(self.body, markup=False)
