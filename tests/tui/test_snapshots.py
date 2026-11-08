"""Snapshots of the TUI (#7, docs/PLAN.md §6.4): the main screen at 120×40, on the demo mailbox
with a fixed seed, a fixed clock and UTC dates, so the same screen draws on every run.

pytest-textual-snapshot compares each with its SVG under ``__snapshots__/``; after a change to
the screen that is meant, ``uv run pytest tests/tui/test_snapshots.py --snapshot-update`` writes
them again, and the diff of the SVGs goes in the pull request. #30 adds 80×24 and the light
theme.
"""

from collections.abc import Callable

from textual.pilot import Pilot

from mail_archive.demo.mailbox import DemoMailbox
from tests.tui.helpers import SIZE, app_on, settle


def test_the_main_screen_at_120_by_40(
    demo_mailbox: DemoMailbox, snap_compare: Callable[..., bool]
) -> None:
    """The main screen as it opens: the first INBOX, its newest message in the reader."""
    assert snap_compare(app_on(demo_mailbox), terminal_size=SIZE, run_before=settle)


def test_the_main_screen_with_a_selection_and_another_scope(
    demo_mailbox: DemoMailbox, snap_compare: Callable[..., bool]
) -> None:
    """The Vault scope, with the cursor moved down and two messages selected."""

    async def select_in_the_vault_scope(pilot: Pilot[None]) -> None:
        await settle(pilot)
        await pilot.press("z", "z")
        await settle(pilot)
        await pilot.press("x", "j", "j", "x", "j")
        await settle(pilot)

    run_before = select_in_the_vault_scope
    assert snap_compare(app_on(demo_mailbox), terminal_size=SIZE, run_before=run_before)


def test_the_keys_screen(demo_mailbox: DemoMailbox, snap_compare: Callable[..., bool]) -> None:
    """``?`` over the main screen."""

    async def open_keys(pilot: Pilot[None]) -> None:
        await settle(pilot)
        await pilot.press("question_mark")
        await pilot.pause()

    assert snap_compare(app_on(demo_mailbox), terminal_size=SIZE, run_before=open_keys)
