"""The TUI's look: the dark and light themes, their semantic state colors, and the glyph sets
(docs/PLAN.md §6.4).

**Colors.** Every color a state needs is a CSS variable, so the widgets name the meaning and the
theme the color: ``$state-server`` (blue), ``$state-vault`` (green), ``$state-only`` (amber),
``$state-backup`` and ``$danger`` (red), beside Textual's own, with ``$accent`` violet. The
colors are this project's own choice, not MailVault's (D1). Both themes set the same variables,
each with the same hue; the light theme's are darker, to read on its light background.

**Glyphs.** ``unicode`` is the default, with core's state glyphs
(:mod:`mail_archive.core.state`); ``nerd`` is for fonts patched with Nerd Fonts' icons; and
``ascii`` (``S V L .``) is for terminals that draw ambiguous-width glyphs badly. The settings
screen switches between them (``,``), and between the themes; ``theme`` and ``glyphs`` in
``config.toml`` keep the choice, by the names :data:`THEMES` and :data:`GLYPH_SETS` give them,
which are the config's own (:data:`mail_archive.config.THEMES` and
:data:`mail_archive.config.GLYPH_SETS`).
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

#: The light theme's semantic variables: each the dark one's hue, darker, so that it reads at
#: 5:1 or better on the light background.
LIGHT_SEMANTIC: Mapping[str, str] = {
    "state-server": "#1f63c4",
    "state-vault": "#17783f",
    "state-only": "#9a5b00",
    "state-backup": "#17783f",
    "danger": "#c22f2a",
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

#: The light theme.
LIGHT = Theme(
    name="mail-archive-light",
    primary="#6a4bd0",
    secondary="#8577c2",
    accent="#6a4bd0",
    warning=LIGHT_SEMANTIC["state-only"],
    error=LIGHT_SEMANTIC["danger"],
    success=LIGHT_SEMANTIC["state-vault"],
    foreground="#24212d",
    background="#f6f5fa",
    surface="#ffffff",
    panel="#e4e0ef",
    dark=False,
    variables=dict(LIGHT_SEMANTIC),
)

#: The themes, by the name ``theme`` gives them in ``config.toml``.
THEMES: Mapping[str, Theme] = {"dark": DARK, "light": LIGHT}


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


def text_style(widget: Widget, component: str) -> Style:
    """A component class's style, its text color worked out against the widget's background as
    Textual works out a widget's own (#398).

    The class's partial style (``get_component_rich_style()`` with ``partial``) gives its color
    as it stands: an ``auto`` color isn't worked out and the alpha is dropped, so
    ``$text-muted``, ``auto 60%``, comes out plain white. ``get_visual_style()`` works it out,
    as a conversation card's note takes it (#296): a share of the color that reads on the
    background beneath the widget, blended into that background.

    Args:
        widget: The widget, mounted.
        component: One of its component classes, such as ``message-list--muted``.

    Returns:
        The class's partial style, in the color worked out.
    """
    worked_out = widget.get_visual_style(component).rich_style.color
    return widget.get_component_rich_style(component, partial=True) + Style(color=worked_out)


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
        account: The mark a row of a list of several accounts' mail, such as All Inboxes
            (#12), shows in its account's color.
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
    account: str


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
    account="●",
)

#: Icons from the Nerd Fonts' Font Awesome set, which patched fonts draw in one cell each: a
#: cloud, an archive box, a ban sign and a hard disk for the states, then a star, a paper clip,
#: a caret, a check mark, a refresh sign and a circle. Written as code points, in the Private
#: Use Area.
NERD = Glyphs(
    name="nerd",
    places={
        Place.SERVER_ONLY: chr(0xF0C2),
        Place.IN_VAULT: chr(0xF187),
        Place.ONLY_COPY: chr(0xF05E),
    },
    backup=chr(0xF0A0),
    star=chr(0xF005),
    attachment=chr(0xF0C6),
    cursor=chr(0xF0DA),
    selected=chr(0xF00C),
    bar_full="█",
    bar_empty="▁",
    working=chr(0xF021),
    account=chr(0xF111),
)

#: Plain ASCII, for terminals that draw ambiguous-width glyphs badly: S for server only, V for
#: in your vault, L for only copy (the last one), a dot for the backup drive, and an o for an
#: account.
ASCII = Glyphs(
    name="ascii",
    places={Place.SERVER_ONLY: "S", Place.IN_VAULT: "V", Place.ONLY_COPY: "L"},
    backup=".",
    star="*",
    attachment="@",
    cursor=">",
    selected="+",
    bar_full="#",
    bar_empty="-",
    working="~",
    account="o",
)

#: The glyph sets, by the name ``glyphs`` gives them in ``config.toml``.
GLYPH_SETS: Mapping[str, Glyphs] = {glyphs.name: glyphs for glyphs in (UNICODE, NERD, ASCII)}
