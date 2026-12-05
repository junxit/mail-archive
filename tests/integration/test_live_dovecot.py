"""Live updates against a real server (#13): the TUI on a Dovecot account, in CI's integration
job.

The fake server's suite (``tests/tui/test_live.py`` and ``tests/core/test_live.py``) covers
every path. This shows the same over the read-only adapter on a real server: mail another client
appends shows in the open TUI within seconds, through IDLE, and again once the connection has
dropped and come back.
"""

import asyncio
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from mail_archive.backends import Backends
from mail_archive.config import Account, Config, make_account
from mail_archive.core.imap import ImapSession, WritableSession
from mail_archive.demo.mailbox import MemoryPasswords
from mail_archive.tui.app import MailArchiveApp
from mail_archive.tui.widgets.message_list import MessageList
from mail_archive.tui.widgets.status_bar import StatusBar
from tests.integration.harness import (
    HOST,
    PASSWORD,
    DovecotContractServer,
    open_session,
    open_writable_session,
)
from tests.messages import note
from tests.tui.helpers import SIZE, screen_text

pytestmark = pytest.mark.integration

ACCOUNT = "dovecot"


@pytest.fixture
def dovecot() -> Iterator[DovecotContractServer]:
    """A fresh user's mailbox on Dovecot, with one message in INBOX.

    Yields:
        The server.
    """
    server = DovecotContractServer()
    try:
        server.append("INBOX", note(1), internal_date=datetime.now(UTC))
        yield server
    finally:
        server.close()


def app_on(dovecot: DovecotContractServer, root: Path) -> MailArchiveApp:
    """The TUI on the Dovecot user's account, with live updates and a short wait to reconnect.

    Args:
        dovecot: The server.
        root: Where the run's config, data and vault go.

    Returns:
        The app, not yet running.
    """

    def connect(account: Account, *, password: str | None = None) -> ImapSession:
        return open_session(dovecot.user, password=PASSWORD if password is None else password)

    def connect_writable(account: Account, *, password: str | None = None) -> WritableSession:
        return open_writable_session(
            dovecot.user, password=PASSWORD if password is None else password
        )

    backends = Backends(
        config_path=root / "config.toml",
        default_vault=root / "vault",
        config_required=False,
        data_dir=root / "data",
        open_session=connect,
        open_writable_session=connect_writable,
        read_password=lambda account: PASSWORD,
        describe_server=lambda account: f"{HOST}, as {dovecot.user}",
        passwords=MemoryPasswords(),
    )
    account = make_account({"id": ACCOUNT, "email": f"{dovecot.user}@example.test", "host": HOST})
    config = Config(path=backends.config_path, vault=backends.default_vault, accounts=(account,))
    app = MailArchiveApp(backends, config, tz=UTC)
    assert app.live is not None
    app.live.first_backoff = 0.2
    return app


async def until(condition: Callable[[], bool], what: str, seconds: float = 20.0) -> float:
    """Wait, letting the app run, until a condition holds.

    Returns:
        How long it took, in seconds.

    Raises:
        AssertionError: If it doesn't within ``seconds``.
    """
    started = time.monotonic()
    while not condition():
        assert time.monotonic() - started < seconds, f"timed out waiting for {what}"
        await asyncio.sleep(0.02)
    return time.monotonic() - started


def shown(app: MailArchiveApp, text: str) -> int:
    """How many lines of the screen hold a text."""
    return sum(text in line for line in screen_text(app))


async def test_mail_appended_to_dovecot_shows_in_the_open_tui_within_five_seconds(
    dovecot: DovecotContractServer, tmp_path: Path
) -> None:
    """The first sync fills the list as the app starts; a message appended after shows within
    5 seconds, with no key pressed."""
    app = app_on(dovecot, tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        status = app.query_one(StatusBar)
        await until(lambda: app.query_one(MessageList).rows == 1, "the first sync")
        await until(lambda: status.live == "live", "IDLE")
        await until(lambda: "sync" not in app.jobs, "the first sync's end")
        dovecot.append("INBOX", note(2), internal_date=datetime.now(UTC))
        await until(lambda: shown(app, "Note 2") == 1, "the new mail", seconds=5)
        await pilot.pause()


async def test_after_a_drop_dovecot_mail_shows_once(
    dovecot: DovecotContractServer, tmp_path: Path
) -> None:
    """When the watcher's connection drops, it reconnects on its own, and mail appended after
    shows once, beside the mail from before."""
    app = app_on(dovecot, tmp_path)
    async with app.run_test(size=SIZE) as pilot:
        status = app.query_one(StatusBar)
        await until(lambda: status.live == "live", "IDLE")
        await until(lambda: "sync" not in app.jobs, "the first sync's end")
        assert app.live is not None
        watcher = app.live._watchers[ACCOUNT]
        session = watcher._session
        assert session is not None
        session.abort()  # As a dropped connection does: the watcher's IDLE fails.
        await until(lambda: status.live_warning, "the account offline")
        await until(lambda: status.live == "live", "IDLE again")
        assert watcher._session is not session
        dovecot.append("INBOX", note(3), internal_date=datetime.now(UTC))
        await until(lambda: shown(app, "Note 3") == 1, "the new mail", seconds=5)
        await pilot.pause(0.5)
        # Two rows, each once; the reader shows the cursor's message, Note 1, beside the list.
        assert app.query_one(MessageList).rows == 2
