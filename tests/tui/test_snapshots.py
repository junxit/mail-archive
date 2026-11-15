"""Snapshots of the TUI (#7, docs/PLAN.md §6.4): the main screen at 120×40, on the demo mailbox
with a fixed seed, a fixed clock and UTC dates, so the same screen draws on every run.

pytest-textual-snapshot compares each with its SVG under ``__snapshots__/``; after a change to
the screen that is meant, ``uv run pytest tests/tui/test_snapshots.py --snapshot-update`` writes
them again, and the diff of the SVGs goes in the pull request. #30 adds 80×24 and the light
theme.
"""

from collections.abc import Callable
from pathlib import Path

from textual.pilot import Pilot

from mail_archive.demo.mailbox import DemoMailbox
from tests.conftest import copy_demo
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


def test_a_search_in_the_list(
    demo_mailbox: DemoMailbox, tmp_path: Path, snap_compare: Callable[..., bool]
) -> None:
    """``/`` and a query: its hits in the list, the query above them, the reader on the first
    (#29). On a copy, since the first search indexes the archived mail."""

    async def search(pilot: Pilot[None]) -> None:
        await settle(pilot)
        await pilot.press("slash", *"is:starred", "enter")
        await settle(pilot)

    demo = copy_demo(demo_mailbox, tmp_path / "demo", servers=True)  # The reader fetches the hit.
    assert snap_compare(app_on(demo), terminal_size=SIZE, run_before=search)


def test_a_links_confirmation(demo_mailbox: DemoMailbox, snap_compare: Callable[..., bool]) -> None:
    """``3`` on a message whose link text names another domain: its real target, first (#8)."""

    async def confirm_a_link(pilot: Pilot[None]) -> None:
        await settle(pilot)
        await pilot.press("j", "j")
        await settle(pilot)
        await pilot.press("3")
        await settle(pilot)

    assert snap_compare(app_on(demo_mailbox), terminal_size=SIZE, run_before=confirm_a_link)


def test_the_keys_screen(demo_mailbox: DemoMailbox, snap_compare: Callable[..., bool]) -> None:
    """``?`` over the main screen."""

    async def open_keys(pilot: Pilot[None]) -> None:
        await settle(pilot)
        await pilot.press("question_mark")
        await pilot.pause()

    assert snap_compare(app_on(demo_mailbox), terminal_size=SIZE, run_before=open_keys)
