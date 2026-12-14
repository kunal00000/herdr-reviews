"""Dark Modern surfaces with the terminal agents' softer accent colors."""

from textual.theme import Theme

MUTED = "#a9aaad"
BRIGHT = "#f2f2f2"
BLUE = "#89b4fa"
GREEN = "#a6e3a1"
RED = "#f38ba8"
AMBER = "#f6d89b"
LAVENDER = "#b1b9f9"

THEME = Theme(
    name="reviews",
    background="#1f1f1f",
    surface="#181818",
    panel="#2b2b2b",
    foreground="#cccccc",
    primary="#0078d4",
    secondary=LAVENDER,
    accent=BLUE,
    success=GREEN,
    warning=AMBER,
    error=RED,
    variables={
        "preview-width": "42%",
        "muted": MUTED,
        "bright": BRIGHT,
        "selection": "#263d54",
        "control": "#313131",
        "divider": "#414141",
        "scrollbar": "#53565c",
        "scrollbar-background": "#1f1f1f",
        "scrollbar-hover": "#82868d",
        "scrollbar-active": BLUE,
    },
)
