"""Tests for the Textual app shell."""

from pathlib import Path

import pytest
from textual.widgets import Static

from mail_archive.backends import Backends
from mail_archive.config import Account
from mail_archive.core.imap import ImapSession
from mail_archive.demo.mailbox import MemoryPasswords
from mail_archive.tui.app import MailArchiveApp


@pytest.fixture
def backends(tmp_path: Path) -> Backends:
    """Backends in the test's own directory, for a shell that reads nothing yet.

    Returns:
        The backends.
    """

    def no_session(account: Account) -> ImapSession:
        raise AssertionError("the shell opened a session")

    def no_server(account: Account) -> str:
        raise AssertionError("the shell described a server")

    return Backends(
        config_path=tmp_path / "config.toml",
        default_vault=tmp_path / "vault",
        config_required=False,
        data_dir=tmp_path / "data",
        open_session=no_session,
        describe_server=no_server,
        passwords=MemoryPasswords(),
    )


async def test_shell_shows_three_panes(backends: Backends) -> None:
    """The sidebar, message list and reader are laid out side by side."""
    app = MailArchiveApp(backends)
    async with app.run_test(size=(120, 30)):
        panes = [app.query_one(f"#{name}", Static) for name in ("sidebar", "messages", "reader")]
        lefts = [pane.region.x for pane in panes]
        assert lefts == sorted(lefts)
        assert all(pane.region.width > 0 for pane in panes)


async def test_q_quits(backends: Backends) -> None:
    """Pressing q exits the app with return code 0."""
    app = MailArchiveApp(backends)
    async with app.run_test() as pilot:
        await pilot.press("q")
    assert app.return_code == 0


def test_the_app_keeps_its_backends(backends: Backends) -> None:
    """The app reaches what it works on through the backends it was given."""
    assert MailArchiveApp(backends).backends is backends
