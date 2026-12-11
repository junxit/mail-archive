"""The message list's and Explorer's cursor and selected rows, each drawn on its class's own
shade (#423).

The cursor's row is drawn on ``$accent 30%`` while its widget has the focus and on
``$accent 22%`` while it hasn't, and a selected row on ``$secondary 25%``: each share of the
color laid over the widget's background, as ``get_visual_style()`` works a widget's own out.
Read as the classes' partial styles, whose alpha Textual 8.2.8 drops, they came out in the full
``$accent`` and ``$secondary``, the same focused or not: the cursor's text read at about 2.5:1,
and its mark ``▶``, ``$accent`` on ``$accent``, not at all.

On those rows, in both themes, focused or not, the text reads at 5:1 or better (docs/PLAN.md
§6.4); the muted text, worked out against the row's own shade, at 4.5:1 or better and dimmer
than the text; and ``▶``, ``✓`` and the state, backup and star glyphs at 3:1 or better (WCAG
2.2's 1.4.11): the bars the owner set. An account's own color, from its config, is the user's.
"""

from dataclasses import replace

import pytest
from rich.color import Color
from rich.segment import Segment
from textual.pilot import Pilot
from textual.widget import Widget

from mail_archive.core.state import MessageState, Place
from mail_archive.demo.mailbox import DemoMailbox
from mail_archive.tui.app import MailArchiveApp
from mail_archive.tui.widgets.explorer import ExplorerTree
from mail_archive.tui.widgets.message_list import ROW_HEIGHT, MessageList
from tests.tui.helpers import SIZE, app_on, settle
from tests.tui.test_actions import until
from tests.tui.test_muted_text import THEMES, WHITE, color_of, contrast, drawn

#: The bars the owner set (#423): for the text, for the muted text, and for the marks and the
#: state, backup and star glyphs.
TEXT_BAR, MUTED_BAR, GLYPH_BAR = 5.0, 4.5, 3.0


def bgcolor_of(segment: Segment) -> Color:
    """The color a segment is drawn on."""
    assert segment.style is not None and segment.style.bgcolor is not None, segment
    return segment.style.bgcolor


def shade(widget: Widget, row: str) -> Color:
    """The background ``get_visual_style()`` gives a row's class: its share of the color, laid
    over the widget's background, for the focus the widget has now."""
    color = widget.get_visual_style(row).rich_style.bgcolor
    assert color is not None
    return color


def muted_on(widget: Widget, row: str, muted: str) -> Color:
    """The color ``get_visual_style()`` gives the muted class's text on a row's shade."""
    color = widget.get_visual_style(row, muted).rich_style.color
    assert color is not None
    return color


def background(widget: Widget) -> Color:
    """The widget's own background, as it draws any other row."""
    color = widget.rich_style.bgcolor
    assert color is not None
    return color


def glyphs_on(messages: MessageList, index: int) -> list[Segment]:
    """The state, backup and star glyphs the list's row at an index draws, as it is drawn now,
    the cursor's or selected: the row drawn in each state, with a copy on the backup drive and a
    star, since the demo's first rows have neither."""
    row = messages.row_at(index)
    assert row is not None
    width = messages.scrollable_content_region.width
    glyphs = messages.glyphs
    found: list[Segment] = []
    for place in Place:
        each = replace(row, state=MessageState(place, backup=True), starred=True)
        line = messages._draw(each, index, 0, width, messages.rich_style)
        marks = {glyphs.places[place], glyphs.backup, glyphs.star}
        shown = [segment for segment in line if segment.text.strip() in marks]
        assert len(shown) == 3, shown
        found += shown
    return found


def assert_reads(texts: list[Segment], muted: list[Segment], marks: list[Segment]) -> None:
    """Assert that a row's text, muted text, and marks and glyphs read at the owner's bars on
    the shade each is drawn on, the muted text dimmer than the text."""
    weakest = min(contrast(color_of(each), bgcolor_of(each)) for each in texts)
    assert weakest >= TEXT_BAR, [(each.text, str(each.style)) for each in texts]
    for each in muted:
        assert MUTED_BAR <= contrast(color_of(each), bgcolor_of(each)) < weakest, each
    for each in marks:
        assert contrast(color_of(each), bgcolor_of(each)) >= GLYPH_BAR, each


def assert_lists_row_reads(messages: MessageList, index: int, row: str, mark: str) -> None:
    """Assert that the list's row at an index is drawn on its class's own shade, as
    ``get_visual_style()`` gives it for the focus the list has, and reads at the bars: its
    sender; its count, date and a read subject, in the muted color worked out against that
    shade; its mark; and its glyphs."""
    shown = messages.row_at(index)
    assert shown is not None and not shown.state.backup and not shown.starred
    on = shade(messages, row)
    lines = [messages.render_line(index * ROW_HEIGHT + part) for part in range(ROW_HEIGHT)]
    assert {bgcolor_of(segment) for line in lines for segment in line} == {on}
    first, second = drawn(messages, index * ROW_HEIGHT), drawn(messages, index * ROW_HEIGHT + 1)
    marked, _, sender, *faint = first  # The mark, the state, the sender, then the muted text.
    assert marked.text == mark and len(faint) == (2 if shown.messages > 1 else 1)
    muted = muted_on(messages, row, "message-list--muted")
    assert {color_of(each) for each in faint} == {muted}
    assert muted.get_truecolor().hex != WHITE
    texts = [sender]
    (texts if shown.unread else faint).append(second[0])  # A read row's subject is muted.
    assert_reads(texts, faint, [marked, *glyphs_on(messages, index)])


def assert_explorers_line_reads(tree: ExplorerTree, line: int, row: str, mark: str) -> None:
    """Assert that Explorer's line is drawn on its class's own shade, as ``get_visual_style()``
    gives it for the focus the tree has, and reads at the bars: its label, its fold mark and
    counts in the muted color worked out against that shade, and its mark."""
    on = shade(tree, row)
    assert {bgcolor_of(segment) for segment in tree.render_line(line)} == {on}
    marked, fold, label, counts = drawn(tree, line)
    assert marked.text == mark and "email" in counts.text
    muted = muted_on(tree, row, "explorer-tree--muted")
    assert color_of(fold) == color_of(counts) == muted
    assert muted.get_truecolor().hex != WHITE
    assert_reads([label], [fold, counts], [marked])


@pytest.mark.parametrize("theme", THEMES)
async def test_the_cursors_and_the_selections_rows_read_at_the_owners_bars(
    demo_mailbox: DemoMailbox, theme: str
) -> None:
    """In each theme, the list's cursor row, focused and not, and a selected row, and Explorer's
    cursor line, focused and not, and a selected line, are each drawn on its class's own shade,
    the focused cursor's further from the background than the unfocused one's; on each, the
    text reads at 5:1 or better, the muted text, in the color worked out against that shade and
    not white, at 4.5:1 or better and dimmer than the text, and ``▶``, ``✓`` and the state,
    backup and star glyphs at 3:1 or better (acceptance criteria 1 and 2)."""
    app = app_on(demo_mailbox, theme=theme)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        messages = app.query_one(MessageList)
        glyphs = messages.glyphs
        assert app.focused is messages
        await pilot.press("x", "down")  # The first row selected, the cursor on the second.
        await settle(pilot)
        assert messages.cursor == 1 and messages.selected
        focused = shade(messages, "message-list--cursor")
        assert_lists_row_reads(messages, 1, "message-list--cursor", glyphs.cursor)
        assert_lists_row_reads(messages, 0, "message-list--selected", glyphs.selected)
        app.set_focus(None)
        await settle(pilot)
        unfocused = shade(messages, "message-list--cursor")
        assert_lists_row_reads(messages, 1, "message-list--cursor", glyphs.cursor)
        assert_lists_row_reads(messages, 0, "message-list--selected", glyphs.selected)
        under = background(messages)
        assert contrast(focused, under) > contrast(unfocused, under) > 1

        app.set_focus(messages)  # For v to give Explorer the focus.
        await pilot.press("v")
        await settle(pilot)
        tree = app.query_one(ExplorerTree)
        assert app.focused is tree
        await pilot.press("x", "down")  # The first line selected, the cursor on the second.
        await settle(pilot)
        assert tree.cursor == 1 and tree.selected
        assert_explorers_line_reads(tree, 1, "explorer-tree--cursor", glyphs.cursor)
        assert_explorers_line_reads(tree, 0, "explorer-tree--selected", glyphs.selected)
        app.set_focus(None)
        await settle(pilot)
        assert_explorers_line_reads(tree, 1, "explorer-tree--cursor", glyphs.cursor)
        assert_explorers_line_reads(tree, 0, "explorer-tree--selected", glyphs.selected)


def on_screen(app: MailArchiveApp, widget: Widget, y: int) -> set[Color]:
    """The colors the screen shows a line of a widget's view on, cell by cell: what the screen
    drew last, which a widget not drawn again since keeps."""
    region = widget.scrollable_content_region
    strip = app.screen._compositor.render_strips()[region.y + y]
    return {bgcolor_of(segment) for segment in strip.crop(region.x, region.right)}


async def assert_shown_on_its_shade(
    pilot: Pilot[None], widget: MessageList | ExplorerTree, lines: range, row: str
) -> Color:
    """Wait until the app is settled, then assert that the screen shows the cursor's lines on
    its class's shade for the focus the widget has now; give that shade."""
    await settle(pilot)
    app = pilot.app
    assert isinstance(app, MailArchiveApp)
    on = shade(widget, row)
    for y in lines:
        assert on_screen(app, widget, y) == {on}, (y, on)
    return on


async def test_a_change_of_focus_or_theme_redraws_the_cursors_row_in_its_shade_at_once(
    demo_mailbox: DemoMailbox,
) -> None:
    """The screen shows the list's cursor row on the focused cursor's shade, on the unfocused
    one's once the list loses the focus, and on the focused one's again once it has it back; so
    with Explorer's cursor line; and once the light theme is picked in the settings, without a
    restart, Explorer's cursor line and then the list's on the light theme's shades
    (acceptance criterion 3)."""
    app = app_on(demo_mailbox)  # The dark theme, the config's.
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        messages = app.query_one(MessageList)
        rows = range(ROW_HEIGHT)  # The cursor's row, the first.
        cursor = "message-list--cursor"
        focused = await assert_shown_on_its_shade(pilot, messages, rows, cursor)
        app.set_focus(None)
        unfocused = await assert_shown_on_its_shade(pilot, messages, rows, cursor)
        assert unfocused != focused
        app.set_focus(messages)
        assert await assert_shown_on_its_shade(pilot, messages, rows, cursor) == focused

        await pilot.press("v")
        await settle(pilot)
        tree = app.query_one(ExplorerTree)
        assert app.focused is tree
        line, own = range(1), "explorer-tree--cursor"
        tree_focused = await assert_shown_on_its_shade(pilot, tree, line, own)
        app.set_focus(None)
        tree_unfocused = await assert_shown_on_its_shade(pilot, tree, line, own)
        assert tree_unfocused != tree_focused
        app.set_focus(tree)
        assert await assert_shown_on_its_shade(pilot, tree, line, own) == tree_focused

        await pilot.press("comma")
        await pilot.pause()
        await pilot.click("#theme-light")
        await until(pilot, lambda: not app.jobs, "the save")
        await pilot.press("escape")
        light_tree = await assert_shown_on_its_shade(pilot, tree, line, own)
        assert app.focused is tree
        assert light_tree not in (tree_focused, tree_unfocused)
        await pilot.press("v")
        light = await assert_shown_on_its_shade(pilot, messages, rows, cursor)
        assert app.focused is messages
        assert light not in (focused, unfocused)
