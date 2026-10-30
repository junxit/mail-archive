"""Tests for the Textual app shell."""

from textual.widgets import Static

from mail_archive.tui.app import MailArchiveApp


async def test_shell_shows_three_panes() -> None:
    """The sidebar, message list and reader are laid out side by side."""
    app = MailArchiveApp()
    async with app.run_test(size=(120, 30)):
        panes = [app.query_one(f"#{name}", Static) for name in ("sidebar", "messages", "reader")]
        lefts = [pane.region.x for pane in panes]
        assert lefts == sorted(lefts)
        assert all(pane.region.width > 0 for pane in panes)


async def test_q_quits() -> None:
    """Pressing q exits the app with return code 0."""
    app = MailArchiveApp()
    async with app.run_test() as pilot:
        await pilot.press("q")
    assert app.return_code == 0
