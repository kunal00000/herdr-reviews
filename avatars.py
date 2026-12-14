"""Small author portraits shared by comment previews and the PR reader."""

import asyncio
import re
from functools import lru_cache
from http.client import HTTPException
from io import BytesIO
from itertools import groupby
from time import monotonic
from urllib.request import build_opener

from PIL import Image, ImageDraw, ImageOps
from rich.console import Group
from rich.style import Style
from rich.styled import Styled
from rich.table import Table
from rich.text import Text
from textual import work
from textual.containers import Vertical
from textual.visual import RichVisual, Visual
from textual.widgets import OptionList, Static
from textual_image.renderable import Image as RenderImage
from textual_image.renderable import TGPImage

from dialogs import clean
from discussion import initials
from media import Attachment, NoRedirects, parts
from palette import BLUE, BRIGHT, GREEN, LAVENDER, MUTED
from state import CONFIG


def author_heading(author, owner):
    if author.casefold() == "@" + CONFIG["login"].casefold():
        return Text().append("You", style=f"bold {BLUE}")
    if author.casefold() == "@" + owner.casefold():
        return Text().append("Author", style=f"bold {GREEN}")
    if author.endswith("[bot]"):
        return Text().append("Bot", style=LAVENDER)
    if not author.startswith("@"):
        return Text().append(author, style=f"bold {BRIGHT}")
    return Text()


@lru_cache(maxsize=64)
def fetch_avatar(key, hour):
    # The hour is part of the cache key so a transient failure can recover.
    # Only construct fixed CDN requests, never follow a URL from a comment.
    if not re.fullmatch(r"[a-z0-9-]{1,39}|in/[0-9]+", key):
        return None
    try:
        url = f"https://avatars.githubusercontent.com/{key}?s=64"
        with build_opener(NoRedirects).open(url, timeout=15) as response:
            data = response.read(131073)
        if len(data) > 131072:
            return None
        with Image.open(BytesIO(data), formats=("PNG", "JPEG", "WEBP", "GIF")) as image:
            # GitHub can return a 420px identicon even when s=64 is requested.
            if max(image.size) > 512:
                return None
            photo = ImageOps.fit(image.convert("RGBA"), (64, 64))
        mask = Image.new("L", photo.size)
        ImageDraw.Draw(mask).ellipse((0, 0, 63, 63), fill=255)
        photo.putalpha(mask)
        return photo
    except (
        ValueError,
        OSError,
        HTTPException,
        SyntaxError,
        Image.DecompressionBombError,
    ):
        return None


class Avatars:
    def __init__(self):
        self.slots = asyncio.Semaphore(3)
        self.pending = {}

    async def get(self, key):
        async with self.slots:
            return await asyncio.to_thread(fetch_avatar, key, int(monotonic() // 3600))

    async def image(self, key):
        # Several comments by the same person can enter the viewport at once.
        if key not in self.pending:
            task = asyncio.create_task(self.get(key))
            self.pending[key] = task
            task.add_done_callback(lambda _: self.pending.pop(key))
        return await asyncio.shield(self.pending[key])


class InboxList(OptionList):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.portraits = {}

    def portrait(self, author):
        if (
            author not in self.portraits
            and RenderImage is TGPImage
            and author != "unknown"
        ):
            self.portraits[author] = None
            self.call_after_refresh(self.load_portrait, author)
        return self.portraits.get(author) or Text(
            initials(author), style=f"bold {BLUE} on #263d54"
        )

    @work()
    async def load_portrait(self, author):
        image = await self.app.avatars.image(author.lower())
        if not self.is_mounted:
            return
        if image is None:
            # Allow the next list refresh to retry after the shared cache expires.
            self.portraits.pop(author, None)
            return
        self.portraits[author] = TGPImage(image, width=2, height=1)
        # The selected filter or group order can change while the photo loads.
        for option in self.options:
            if option.id == f"author-{author}":
                self.replace_option_prompt(option.id, option.prompt)
                break

    def on_mouse_move(self, event):
        index = event.style.meta.get("option")
        self.tooltip = None
        if index is not None and index < self.option_count:
            option = self.get_option_at_index(index)
            if option.disabled:
                self.tooltip = "@" + option.id.removeprefix("author-")

    def on_unmount(self):
        for photo in self.portraits.values():
            if photo:
                photo.cleanup()


class AuthorHeader(Visual):
    """One row per group, including when its portrait has not loaded yet."""

    def __init__(self, queue, author, count, collapsed):
        self.queue = queue
        self.author = author
        self.count = count
        self.collapsed = collapsed

    def get_height(self, rules, width):
        return 1

    def get_optimal_width(self, rules, container_width):
        return container_width

    def render_strips(self, width, height, style, options):
        grid = Table.grid(expand=True)
        grid.add_column(width=4)
        grid.add_column(width=2)
        grid.add_column(ratio=1, no_wrap=True)
        arrow = Text(" ▸" if self.collapsed else " ▾", style=BLUE)
        label = Text("  ")
        if self.author == CONFIG["login"]:
            label.append("You   ·   ", style=BRIGHT)
        label.append(
            f"{self.count} " + ("PR" if self.count == 1 else "PRs"), style=MUTED
        )
        grid.add_row(arrow, self.queue.portrait(self.author), label)
        return RichVisual(self.queue, grid).render_strips(width, 1, style, options)


class AuthorPost(Static):
    """The portrait and its initials occupy the same space, even while loading."""

    DEFAULT_CSS = "AuthorPost {height: auto; min-height: 2;}"

    def __init__(self, author, body, *, thread=None, avatar_url=""):
        super().__init__(markup=False)
        self.author = clean(author)
        self.body = body
        self.thread = thread
        self.photo = None
        self.key = self.author.removeprefix("@").lower()
        if bot := re.fullmatch(
            r"https://avatars\.githubusercontent\.com/(in/\d+)(?:\?.*)?",
            avatar_url or "",
        ):
            self.key = bot[1]
        self.pending = (
            RenderImage is TGPImage and author.startswith("@") and self.key != "unknown"
        )
        self.update(self.layout_post())

    def layout_post(self):
        grid = Table.grid(padding=(0, 1), expand=True)
        grid.add_column(width=3)
        grid.add_column(ratio=1)
        meta = {"author": self.author}
        if self.thread is not None:
            meta["thread"] = self.thread
        badge = self.photo or Text(
            f"{initials(self.author):2} ", style=f"bold {BLUE} on #263d54"
        )
        grid.add_row(Styled(badge, Style(meta=meta)), self.body)
        return grid

    def render_lines(self, crop):
        if self.pending:
            self.pending = False
            self.call_after_refresh(self.load_avatar)
        return super().render_lines(crop)

    @work()
    async def load_avatar(self):
        image = await self.app.avatars.image(self.key)
        if image is not None and self.is_mounted:
            # A 3 × 2 placement spans roughly 48 × 68 pixels in Herdr.
            padded = ImageOps.expand(image, border=(0, 13), fill=(0, 0, 0, 0))
            self.photo = TGPImage(padded, width=3, height=2)
            self.update(self.layout_post())

    def on_mouse_move(self, event):
        if "author" in event.style.meta:
            self.tooltip = Text(
                self.author + ("  ·  Open thread" if self.thread is not None else "")
            )
        elif "diff" in event.style.meta:
            self.tooltip = "View diff"
        else:
            self.tooltip = None

    def on_unmount(self):
        if self.photo:
            self.photo.cleanup()


def author_post(author, body, *, thread=None, avatar_url="", classes=None):
    """Keep attachments in their original position after the author and byline."""
    widgets = []
    for is_image, chunk in groupby(
        parts(body), key=lambda part: isinstance(part, Attachment)
    ):
        if is_image:
            widgets.extend(chunk)
        elif not widgets:
            widgets.append(
                AuthorPost(author, Group(*chunk), thread=thread, avatar_url=avatar_url)
            )
        else:
            widgets.append(Static(Group(*chunk), markup=False))
    post = widgets[0] if len(widgets) == 1 else Vertical(*widgets)
    if classes:
        post.add_class(classes)
    return post
