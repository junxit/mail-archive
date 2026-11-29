"""The servers that the contract suite runs against.

Each entry in :data:`SERVERS` builds a :class:`ContractServer` that starts with INBOX and one
folder for each of ``\\Drafts``, ``\\Junk``, ``\\Sent`` and ``\\Trash``, all empty. A test puts
the mail it needs in through the server's back door, then reads it through
:class:`~mail_archive.core.imap.ImapSession` alone.

To run the suite against another implementation, add a factory here. The IMAPClient adapter
on Dovecot is marked ``integration``, so the default run leaves it out, and CI's integration job
runs it (``tests/integration/harness.py``).
"""

from collections.abc import Iterable
from datetime import datetime
from typing import Literal, Protocol

import pytest

from mail_archive.core.imap import ImapSession, WritableSession
from mail_archive.demo.fake_server import FakeImapServer
from tests.integration.harness import DovecotContractServer


class ContractServer(Protocol):
    """An IMAP server for the contract suite, with a back door for changing its mail.

    The back door acts as another client would. A session is only sure to see its changes
    after it next opens the folder, so the tests open it again after each change.
    """

    def connect(self) -> ImapSession:
        """Open a new logged-in session.

        Returns:
            The session.
        """
        ...

    def connect_writable(self) -> WritableSession:
        """Open a new logged-in session that may also change mail (#9).

        Returns:
            The session.
        """
        ...

    def create_folder(self, name: str) -> None:
        """Create an empty folder. Its parent, if it has one, already exists.

        Args:
            name: The folder's full name, using the server's delimiter.
        """
        ...

    def append(
        self, folder: str, raw: bytes, *, flags: Iterable[str] = (), internal_date: datetime
    ) -> int:
        """Add a message, as another client's ``APPEND`` would.

        Args:
            folder: The folder.
            raw: The message's bytes.
            flags: Its flags.
            internal_date: Its INTERNALDATE.

        Returns:
            Its UID in the folder.
        """
        ...

    def carries(self, raw: bytes) -> bool:
        """Tell whether :meth:`append` delivers a message's bytes as they are.

        Args:
            raw: The message's bytes.

        Returns:
            False if the back door would change them on the way, so that the server would hold
            other bytes than the test's.
        """
        ...

    def set_flags(self, folder: str, uid: int, flags: Iterable[str]) -> None:
        """Replace a message's flags, as another client's ``STORE`` would.

        Args:
            folder: The folder.
            uid: The message's UID.
            flags: Its new flags.
        """
        ...

    def expunge(self, folder: str, uid: int) -> None:
        """Remove a message, as another client's ``UID EXPUNGE`` would.

        Args:
            folder: The folder.
            uid: The message's UID.
        """
        ...

    def close(self) -> None:
        """Release whatever the server holds, at the end of a test."""
        ...


class FakeContractServer:
    """The in-memory fake server, in plain or Gmail mode."""

    def __init__(
        self,
        *,
        gmail: bool = False,
        envelope_message_id: Literal["first", "last"] = "first",
        without: Iterable[str] = (),
    ) -> None:
        """Start a fake server with the folders the suite expects.

        Args:
            gmail: Use Gmail mode, which has those folders already.
            envelope_message_id: Which of two Message-ID fields ``ENVELOPE`` reports.
            without: Capabilities to leave out, such as ``"MOVE"`` (#9).
        """
        self.server = FakeImapServer(
            gmail=gmail, envelope_message_id=envelope_message_id, without=without
        )
        if not gmail:
            for name in ("Drafts", "Junk", "Sent", "Trash"):
                self.server.add_folder(name, special_use=f"\\{name}")

    def connect(self) -> ImapSession:
        """Open a session on the fake server.

        Returns:
            The session.
        """
        return self.server.connect()

    def connect_writable(self) -> WritableSession:
        """Open a session on the fake server that may also change mail (#9).

        Returns:
            The session.
        """
        return self.server.connect_writable()

    def create_folder(self, name: str) -> None:
        """Create a folder, which is a label in Gmail mode.

        Args:
            name: Its full name.
        """
        self.server.add_folder(name)

    def append(
        self, folder: str, raw: bytes, *, flags: Iterable[str] = (), internal_date: datetime
    ) -> int:
        """Deliver a message.

        Args:
            folder: The folder.
            raw: Its bytes.
            flags: Its flags.
            internal_date: Its INTERNALDATE.

        Returns:
            Its UID in the folder.
        """
        return self.server.add_message(folder, raw, flags=flags, internal_date=internal_date)

    def carries(self, raw: bytes) -> bool:
        """Tell whether a message's bytes reach the server as they are, which they always do.

        Args:
            raw: The message's bytes.

        Returns:
            True: the fake server holds the bytes it is given.
        """
        return True

    def set_flags(self, folder: str, uid: int, flags: Iterable[str]) -> None:
        """Replace a message's flags.

        Args:
            folder: The folder.
            uid: The message's UID.
            flags: Its new flags.
        """
        self.server.set_flags(folder, uid, flags)

    def expunge(self, folder: str, uid: int) -> None:
        """Remove a message from a folder.

        Args:
            folder: The folder.
            uid: The message's UID.
        """
        self.server.expunge(folder, [uid])

    def close(self) -> None:
        """Nothing to release: the fake server lives in memory."""


def _fake_gmail() -> FakeContractServer:
    """Build the fake server in Gmail mode.

    Returns:
        The server.
    """
    return FakeContractServer(gmail=True)


def _fake_last_message_id() -> FakeContractServer:
    """Build the fake server with an ``ENVELOPE`` that reports the last of two Message-ID fields.

    Dovecot's does, so the default run shows what only the Dovecot run would otherwise: that a
    message's identity doesn't depend on which field ``ENVELOPE`` reports.

    Returns:
        The server.
    """
    return FakeContractServer(envelope_message_id="last")


def _fake_without_move() -> FakeContractServer:
    """Build the fake server without MOVE, so moves take the ``UID COPY`` fallback (#9).

    Returns:
        The server.
    """
    return FakeContractServer(without={"MOVE"})


#: Every server the contract suite runs against.
SERVERS = [
    pytest.param(FakeContractServer, id="fake"),
    pytest.param(_fake_gmail, id="fake-gmail"),
    pytest.param(_fake_last_message_id, id="fake-last-message-id"),
    pytest.param(_fake_without_move, id="fake-without-move"),
    pytest.param(DovecotContractServer, id="dovecot", marks=pytest.mark.integration),
]
