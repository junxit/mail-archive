"""The message list's and Explorer's muted text, in the theme's muted color (#398).

The list draws a row's date, a conversation's count, a read row's subject and the attachment mark
muted, and the dots of a page still being read fainter still; Explorer's tree draws its fold
marks and counts muted. Each takes the color of its component class, ``$text-muted`` or
``$text-disabled``, worked out against the widget's background as Textual works out a widget's
own: a share of the color that reads there. Read as the class's partial style, both came out
plain white in either theme: nearly invisible on the light background, and brighter than the
text on the dark one (#389).

The cursor's and the selection's rows are drawn on backgrounds in their classes' full colors,
which #398 keeps as they are: their muted text keeps the color it had, which reads there, where
the one worked out against the widget's background wouldn't.
"""

import threading
from typing import Any

import pytest
from rich.color import Color
from rich.segment import Segment
from rich.style import Style
from textual.widget import Widget

from mail_archive.core.listing import Row
from mail_archive.demo.mailbox import DemoMailbox
from mail_archive.tui.widgets import message_list
from mail_archive.tui.widgets.body import CLOSED
from mail_archive.tui.widgets.explorer import ExplorerTree
from mail_archive.tui.widgets.message_list import ROW_HEIGHT, MessageList
from tests.tui.helpers import SIZE, app_on, settle
from tests.tui.test_actions import until

#: The themes, as ``config.toml`` names them.
THEMES = ["dark", "light"]

#: The color the classes' partial styles give their muted text, in either theme.
WHITE = "#ffffff"


def drawn(widget: MessageList | ExplorerTree, y: int) -> list[Segment]:
    """The segments a line of the widget's view draws, those with text in them."""
    return [segment for segment in widget.render_line(y) if segment.text.strip()]


def color_of(segment: Segment) -> Color:
    """The color a segment's text is drawn in."""
    assert segment.style is not None and segment.style.color is not None, segment
    return segment.style.color


def worked_out(widget: Widget, component: str) -> Color:
    """The color ``get_visual_style()`` gives a component class's text against the widget's
    background."""
    color = widget.get_visual_style(component).rich_style.color
    assert color is not None
    return color


def contrast(color: Color, background: Color) -> float:
    """How well a color reads on a background: WCAG's contrast ratio, 1 for none, 21 for black
    on white."""

    def luminance(of: Color) -> float:
        def linear(channel: int) -> float:
            value = channel / 255
            return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4

        red, green, blue = of.get_truecolor()
        return 0.2126 * linear(red) + 0.7152 * linear(green) + 0.0722 * linear(blue)

    lighter, darker = sorted((luminance(color), luminance(background)), reverse=True)
    return (lighter + 0.05) / (darker + 0.05)


def reads(widget: Widget, color: Color) -> tuple[float, float]:
    """How well a color reads on the widget's background, and how well its text does."""
    base = widget.rich_style
    assert base.color is not None and base.bgcolor is not None
    return contrast(color, base.bgcolor), contrast(base.color, base.bgcolor)


def lists_muted_text(messages: MessageList) -> list[Segment]:
    """The list's muted text on rows drawn on its own background, neither the cursor's nor
    selected: a read conversation's count, date and subject, and an attachment's mark."""
    rows = {index: messages.row_at(index) for index in range(messages.rows)}
    plain = {
        index: row
        for index, row in rows.items()
        if row is not None and index != messages.cursor and not messages.selected & set(row.keys)
    }
    read = next(index for index, row in plain.items() if row.messages > 1 and not row.unread)
    first, second = drawn(messages, read * ROW_HEIGHT), drawn(messages, read * ROW_HEIGHT + 1)
    (count,) = [segment for segment in first if CLOSED in segment.text]
    attached = next(index for index, row in plain.items() if row.attachment)
    mark = drawn(messages, attached * ROW_HEIGHT + 1)[-1]
    assert mark.text.strip() == "@"
    # The date ends the row's first line, and the subject opens its second.
    return [count, first[-1], second[0], mark]


def explorers_muted_text(tree: ExplorerTree) -> list[Segment]:
    """Explorer's muted text on a line drawn on its own background, the one after the cursor's:
    its fold mark and its counts."""
    assert tree.cursor == 0 and not tree.selected
    line = drawn(tree, 1)
    (fold,) = [segment for segment in line if CLOSED in segment.text]
    assert "email" in line[-1].text
    return [fold, line[-1]]


@pytest.mark.parametrize("theme", THEMES)
async def test_the_lists_and_explorers_muted_text_takes_the_themes_muted_color(
    demo_mailbox: DemoMailbox, theme: str
) -> None:
    """In each theme, a conversation's count, a read row's date and subject, and the attachment
    mark are drawn in the color the list's muted class gives against its background, not white,
    and dimmer than the text, though plainly legible; so are Explorer's fold marks and counts
    (acceptance criterion 1)."""
    app = app_on(demo_mailbox, theme=theme)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        messages = app.query_one(MessageList)
        muted = worked_out(messages, "message-list--muted")
        assert [color_of(segment) for segment in lists_muted_text(messages)] == [muted] * 4
        await pilot.press("v")
        await settle(pilot)  # The years read, for enter to open the newest (#245).
        await pilot.press("enter")
        await settle(pilot)
        tree = app.query_one(ExplorerTree)
        faint = worked_out(tree, "explorer-tree--muted")
        assert [color_of(segment) for segment in explorers_muted_text(tree)] == [faint] * 2
        for widget, color in ((messages, muted), (tree, faint)):
            assert color.get_truecolor().hex != WHITE
            muted_reads, text_reads = reads(widget, color)
            assert 4.5 < muted_reads < text_reads


@pytest.mark.parametrize("theme", THEMES)
async def test_the_dots_of_a_page_being_read_take_the_themes_disabled_color(
    demo_mailbox: DemoMailbox, theme: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In each theme, while a page of the list is read, its rows' dots are drawn in the color
    the list's placeholder class gives against its background, not white, and dimmer than the
    text (acceptance criterion 1). The test holds the read on the data thread."""
    reached, released = threading.Event(), threading.Event()
    read = message_list._page

    def held(*args: Any, **options: Any) -> list[Row]:
        reached.set()
        assert released.wait(60), "the test never let the page go"
        return read(*args, **options)

    app = app_on(demo_mailbox, theme=theme)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        messages = app.query_one(MessageList)
        monkeypatch.setattr(message_list, "_page", held)
        try:
            await pilot.press("g", "a")  # All Inboxes, listed from its first page.
            await until(pilot, reached.is_set, "the first page's read")
            assert messages.rows and messages.row_at(0) is None
            (dots,) = drawn(messages, 0)
            assert dots.text.strip().startswith("···")
            placeholder = worked_out(messages, "message-list--placeholder")
            assert color_of(dots) == placeholder
            assert placeholder.get_truecolor().hex != WHITE
            dots_read, text_reads = reads(messages, placeholder)
            assert dots_read < text_reads
        finally:
            released.set()
        await settle(pilot)


async def test_a_theme_picked_draws_the_muted_text_in_its_own_colors_at_once(
    demo_mailbox: DemoMailbox,
) -> None:
    """The list's and Explorer's muted text, drawn in the dark theme's muted colors, is drawn in
    the light theme's once the light theme is picked in the settings, without a restart
    (acceptance criterion 2): Explorer's while it shows, and the list's while Explorer has its
    place."""
    app = app_on(demo_mailbox)  # The dark theme, the config's.
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        messages = app.query_one(MessageList)
        dark_list = worked_out(messages, "message-list--muted")
        assert {color_of(segment) for segment in lists_muted_text(messages)} == {dark_list}
        await pilot.press("v")
        await settle(pilot)
        await pilot.press("enter")
        await settle(pilot)
        tree = app.query_one(ExplorerTree)
        dark_tree = worked_out(tree, "explorer-tree--muted")
        assert {color_of(segment) for segment in explorers_muted_text(tree)} == {dark_tree}

        await pilot.press("comma")
        await pilot.pause()
        await pilot.click("#theme-light")
        await until(pilot, lambda: not app.jobs, "the save")
        await pilot.press("escape")
        await settle(pilot)
        light_tree = worked_out(tree, "explorer-tree--muted")
        assert light_tree != dark_tree
        assert {color_of(segment) for segment in explorers_muted_text(tree)} == {light_tree}
        await pilot.press("v")
        await settle(pilot)
        light_list = worked_out(messages, "message-list--muted")
        assert light_list != dark_list
        assert {color_of(segment) for segment in lists_muted_text(messages)} == {light_list}


@pytest.mark.parametrize("theme", THEMES)
async def test_the_cursors_and_the_selections_rows_are_drawn_as_they_were(
    demo_mailbox: DemoMailbox, theme: str
) -> None:
    """In each theme, the cursor's and a selected row's backgrounds are drawn in the full colors
    their classes' partial styles give, as before, and so is their muted text: the muted color
    worked out against the list's background barely reads on them. Explorer's cursor's line
    too."""
    app = app_on(demo_mailbox, theme=theme)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        messages = app.query_one(MessageList)

        def partial(name: str) -> Style:
            return messages.get_component_rich_style(f"message-list--{name}", partial=True)

        await pilot.press("x", "down")  # The first row selected, the cursor on the second.
        await settle(pilot)
        assert messages.cursor == 1 and messages.selected
        for index, name in ((0, "selected"), (1, "cursor")):
            date = drawn(messages, index * ROW_HEIGHT)[-1]
            assert date.style is not None
            assert date.style.bgcolor == partial(name).bgcolor
            assert date.style.color == partial("muted").color
        await pilot.press("v")
        await settle(pilot)
        tree = app.query_one(ExplorerTree)
        counts = drawn(tree, tree.cursor)[-1]
        assert "email" in counts.text and counts.style is not None
        own = tree.get_component_rich_style
        assert counts.style.bgcolor == own("explorer-tree--cursor", partial=True).bgcolor
        assert counts.style.color == own("explorer-tree--muted", partial=True).color
