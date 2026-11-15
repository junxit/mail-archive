"""The TUI's look: the default dark theme, its semantic state colors, and the glyph sets
(docs/PLAN.md §6.4).

**Colors.** Every color a state needs is a CSS variable, so the widgets name the meaning and the
theme the color: ``$state-server`` (blue), ``$state-vault`` (green), ``$state-only`` (amber),
``$state-backup`` and ``$danger`` (red), beside Textual's own, with ``$accent`` violet. The
colors are this project's own choice, not MailVault's (D1). #30 adds the light theme, with the
same variables.

**Glyphs.** ``unicode`` is the default, with core's state glyphs
(:mod:`mail_archive.core.state`). #30 adds ``nerd``, for patched fonts, and ``ascii``
(``S V L .``), for terminals that draw ambiguous-width glyphs badly, as other :class:`Glyphs`
the settings screen switches between.
"""

from collections.abc import Mapping
from dataclasses import dataclass

from rich.style import Style
from textual.theme import Theme
from textual.widget import Widget

from mail_archive.core.state import BACKUP_GLYPH, GLYPHS, Place

#: The semantic variables, with the dark theme's values. Every theme must set them;
#: :func:`variable_defaults` gives a theme that doesn't these.
SEMANTIC: Mapping[str, str] = {
    "state-server": "#5b9ef0",
    "state-vault": "#55c58c",
    "state-only": "#efb041",
    "state-backup": "#55c58c",
    "danger": "#ec5f5b",
}

#: The CSS variable of each state's color.
STATE_COLORS: Mapping[Place, str] = {
    Place.SERVER_ONLY: "state-server",
    Place.IN_VAULT: "state-vault",
    Place.ONLY_COPY: "state-only",
}

#: The default theme.
DARK = Theme(
    name="mail-archive-dark",
    primary="#9b7cf0",
    secondary="#6f61b0",
    accent="#9b7cf0",
    warning=SEMANTIC["state-only"],
    error=SEMANTIC["danger"],
    success=SEMANTIC["state-vault"],
    foreground="#e5e2ee",
    background="#15141b",
    surface="#1c1a24",
    panel="#29263a",
    dark=True,
    variables=dict(SEMANTIC),
)


def variable_defaults() -> dict[str, str]:
    """The semantic variables' values for a theme that doesn't set them, such as Textual's own.

    Returns:
        The variables.
    """
    return dict(SEMANTIC)


def color(widget: Widget, variable: str) -> Style:
    """The style of a theme variable's color, as the app's theme sets it now.

    Args:
        widget: A widget of the app.
        variable: The variable, such as ``state-server``.

    Returns:
        The style; a plain one if the theme has no such variable.
    """
    value = widget.app.theme_variables.get(variable)
    return Style(color=value) if value else Style()


@dataclass(frozen=True, slots=True)
class Glyphs:
    """One glyph set. Each glyph takes one terminal cell.

    Attributes:
        name: What the settings call it.
        places: Each state's glyph: server only, in your vault, only copy.
        backup: The mark of a copy on the backup drive.
        star: The mark of a starred message.
        attachment: The mark of a message with an attachment.
        cursor: The mark of the row the cursor is on.
        selected: The mark of a selected row.
        bar_full: The filled part of a progress bar.
        bar_empty: The rest of it.
        working: The mark of background work in the status bar, such as an archive.
    """

    name: str
    places: Mapping[Place, str]
    backup: str
    star: str
    attachment: str
    cursor: str
    selected: str
    bar_full: str
    bar_empty: str
    working: str


#: The default glyph set.
UNICODE = Glyphs(
    name="unicode",
    places=GLYPHS,
    backup=BACKUP_GLYPH,
    star="★",
    attachment="@",
    cursor="▶",
    selected="✓",
    bar_full="█",
    bar_empty="▁",
    working="⟳",
)
