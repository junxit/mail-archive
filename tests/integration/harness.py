"""The Dovecot server that the integration tests run against, and how they reach it.

``tests/integration/dovecot.sh start`` runs Dovecot in Docker, with the config in
``tests/integration/dovecot/`` and a certificate signed by a CA it makes in
``tests/integration/.tls/``. The tests trust that CA explicitly; nothing turns off certificate
checks.

Each test logs in as a fresh user, with a test password, so it starts with an empty mailbox:
INBOX, plus Drafts, Junk, Sent and Trash with their SPECIAL-USE flags. Mail goes in through a
test-only IMAPClient with no guard, acting as another client would.

When Dovecot isn't running, the tests are skipped with a message saying how to start it. In CI,
which sets ``MAIL_ARCHIVE_DOVECOT_REQUIRED``, they fail instead, so a broken container can't pass
as a green run.

Run as a script (``uv run python -m tests.integration.harness``), it waits up to a minute for
Dovecot to answer, which is how ``dovecot.sh`` knows it has started.
"""

import contextlib
import functools
import os
import re
import socket
import ssl
import sys
import time
import uuid
from collections.abc import Iterable, Sequence
from datetime import datetime
from pathlib import Path

import imapclient
import pytest

from mail_archive.core.imap_adapter import (
    PasswordLogin,
    ReadOnlyImapSession,
    WritableImapSession,
    connect,
    connect_writable,
    verified_context,
)

#: Where Dovecot listens; dovecot.sh maps the same ports.
HOST = "127.0.0.1"
IMAPS_PORT = 10993
IMAP_PORT = 10143

#: The test password, from tests/integration/dovecot/auth.conf. It opens only the container.
PASSWORD = "mail-archive-test"  # noqa: S105

#: The other test password there, outside ASCII, which only AUTHENTICATE PLAIN can send. It
#: holds characters that take two, three and four bytes in UTF-8.
NON_ASCII_PASSWORD = "mail-archive-tëst-日本-𝄞"  # noqa: S105

#: The CA that dovecot.sh makes, which signs Dovecot's certificate.
CA_FILE = Path(__file__).parent / ".tls" / "ca.crt"

#: Set in CI, where an unreachable Dovecot is a failure rather than a skip.
REQUIRED = "MAIL_ARCHIVE_DOVECOT_REQUIRED"

HOW_TO = (
    "To run the integration tests, start Dovecot with tests/integration/dovecot.sh start, which "
    "needs Docker (Docker Desktop, or on macOS colima: brew install colima docker && colima "
    "start). Then run uv run pytest -m integration, and tests/integration/dovecot.sh stop "
    "afterwards."
)

_TIMEOUT = 30.0

#: A CR or an LF that isn't part of a CRLF.
_BARE_LINE_BREAK = re.compile(rb"\r(?!\n)|(?<!\r)\n")


def context() -> ssl.SSLContext:
    """Make a TLS context that trusts only the harness's CA, and checks everything.

    Returns:
        The context.
    """
    return verified_context(CA_FILE)


def probe() -> str | None:
    """Check that Dovecot answers over TLS, with a certificate the harness's CA signed.

    Returns:
        None if it does, else why not.
    """
    if not CA_FILE.exists():
        return f"there's no test CA at {CA_FILE}"
    try:
        with socket.create_connection((HOST, IMAPS_PORT), timeout=3) as raw:
            with context().wrap_socket(raw, server_hostname=HOST) as tls:
                tls.settimeout(5)
                greeting = tls.recv(512)
    except OSError as error:
        return str(error) or type(error).__name__
    if not greeting.startswith(b"* OK"):
        return f"it greeted with {greeting[:40]!r}"
    return None


@functools.cache
def _problem() -> str | None:
    """Probe once per test run.

    Returns:
        What :func:`probe` returns.
    """
    return probe()


def require_dovecot() -> None:
    """Skip the test unless Dovecot is running; in CI, fail it instead."""
    problem = _problem()
    if problem is None:
        return
    message = f"Dovecot isn't reachable at {HOST}:{IMAPS_PORT} ({problem}). {HOW_TO}"
    if os.environ.get(REQUIRED):
        pytest.fail(message)
    pytest.skip(message)


def new_user() -> str:
    """Name a user that has never logged in, so it has an empty mailbox.

    Returns:
        The user name.
    """
    return f"test-{uuid.uuid4().hex[:12]}"


def open_session(
    user: str, *, starttls: bool = False, password: str = PASSWORD
) -> ReadOnlyImapSession:
    """Open a read-only session, the way the app does.

    Args:
        user: Who to log in as.
        starttls: Use the plain port and STARTTLS, rather than IMAPS.
        password: The password to log in with.

    Returns:
        The session.
    """
    return connect(
        HOST,
        IMAP_PORT if starttls else IMAPS_PORT,
        tls="starttls" if starttls else "implicit",
        login=PasswordLogin(user, password),
        ssl_context=context(),
        timeout=_TIMEOUT,
    )


def open_writable_session(user: str, *, password: str = PASSWORD) -> WritableImapSession:
    """Open a writable session, the way the TUI's write actions do (#9).

    Args:
        user: Who to log in as.
        password: The password to log in with.

    Returns:
        The session.
    """
    return connect_writable(
        HOST,
        IMAPS_PORT,
        login=PasswordLogin(user, password),
        ssl_context=context(),
        timeout=_TIMEOUT,
    )


class DovecotContractServer:
    """Dovecot, as a server for the contract suite (``tests/contract/servers.py``).

    It is a fresh user's mailbox. Its back door is an IMAPClient with no guard, used only by
    tests, which changes the mail as another client would.

    Attributes:
        user: The user each session logs in as.
    """

    def __init__(self) -> None:
        """Pick a fresh user, or skip the test if Dovecot isn't running."""
        require_dovecot()
        self.user = new_user()
        self._door: imapclient.IMAPClient | None = None

    def connect(self) -> ReadOnlyImapSession:
        """Open a read-only session as the user.

        Returns:
            The session.
        """
        return open_session(self.user)

    def connect_writable(self) -> WritableImapSession:
        """Open a session as the user that may also change mail (#9).

        Returns:
            The session.
        """
        return open_writable_session(self.user)

    def create_folder(self, name: str) -> None:
        """Create a folder.

        Args:
            name: Its full name, with ``/`` between levels.
        """
        self._back_door().create_folder(name)

    def append(
        self, folder: str, raw: bytes, *, flags: Iterable[str] = (), internal_date: datetime
    ) -> int:
        """Add a message with APPEND.

        Args:
            folder: The folder.
            raw: The message's bytes.
            flags: Its flags.
            internal_date: Its INTERNALDATE.

        Returns:
            Its UID, from the server's APPENDUID reply (UIDPLUS).
        """
        reply = self._back_door().append(folder, raw, flags=tuple(flags), msg_time=internal_date)
        match = re.search(rb"\[APPENDUID [0-9]+ ([0-9]+)\]", reply)
        assert match, f"no APPENDUID in Dovecot's reply: {reply!r}"
        return int(match[1])

    def append_many(
        self, folder: str, raws: Sequence[bytes], *, internal_date: datetime
    ) -> list[int]:
        """Add messages with one MULTIAPPEND (RFC 3502): one command for all of them, where an
        APPEND each costs a round trip each, which 10,000 messages feel (#14).

        Args:
            folder: The folder.
            raws: The messages' bytes.
            internal_date: The INTERNALDATE each gets.

        Returns:
            Their UIDs, in order, from the server's APPENDUID reply (UIDPLUS, RFC 4315).
        """
        # IMAPClient hands MULTIAPPEND's reply back raw: the status, and the reply's lines.
        status, lines = self._back_door().multiappend(
            folder, [{"msg": raw, "date": internal_date} for raw in raws]
        )
        assert status == "OK", f"Dovecot refused the MULTIAPPEND: {status} {lines!r}"
        reply = b" ".join(line for line in lines if isinstance(line, bytes))
        match = re.search(rb"\[APPENDUID [0-9]+ ([0-9:,]+)\]", reply)
        assert match, f"no APPENDUID in Dovecot's reply: {reply!r}"
        uids: list[int] = []
        for part in match[1].split(b","):
            low, _, high = part.partition(b":")
            uids.extend(range(int(low), int(high or low) + 1))
        assert len(uids) == len(raws), f"APPENDUID named {len(uids)} UIDs for {len(raws)}"
        return uids

    def carries(self, raw: bytes) -> bool:
        """Tell whether :meth:`append` delivers a message's bytes as they are.

        The back door's APPEND goes through imaplib, which rewrites each bare CR and each bare
        LF, one that isn't part of a CRLF, to CRLF before sending the message (``MapCRLF`` in
        ``IMAP4.append()``). So Dovecot would hold, and size, other bytes than the test's.

        Args:
            raw: The message's bytes.

        Returns:
            True unless they hold a bare CR or a bare LF.
        """
        return _BARE_LINE_BREAK.search(raw) is None

    def set_flags(self, folder: str, uid: int, flags: Iterable[str]) -> None:
        """Replace a message's flags with STORE.

        Args:
            folder: The folder.
            uid: The message's UID.
            flags: Its new flags.
        """
        door = self._back_door()
        door.select_folder(folder)
        door.set_flags([uid], list(flags))

    def expunge(self, folder: str, uid: int) -> None:
        """Remove a message with UID EXPUNGE.

        Args:
            folder: The folder.
            uid: The message's UID.
        """
        door = self._back_door()
        door.select_folder(folder)
        door.add_flags([uid], [imapclient.DELETED])
        door.uid_expunge([uid])

    def close(self) -> None:
        """Log the back door out."""
        if self._door is not None:
            with contextlib.suppress(imapclient.IMAPClient.Error, OSError):
                self._door.logout()
            self._door = None

    def _back_door(self) -> imapclient.IMAPClient:
        """Open the test-only client, the first time it is needed.

        Returns:
            The client, logged in as the user.
        """
        if self._door is None:
            door = imapclient.IMAPClient(
                HOST, IMAPS_PORT, ssl=True, ssl_context=context(), timeout=_TIMEOUT
            )
            door.login(self.user, PASSWORD)
            self._door = door
        return self._door


def _wait(seconds: float) -> int:
    """Wait for Dovecot to answer.

    Args:
        seconds: How long to keep trying.

    Returns:
        0 once it answers, else 1.
    """
    deadline = time.monotonic() + seconds
    while (problem := probe()) is not None:
        if time.monotonic() > deadline:
            print(f"Dovecot didn't answer at {HOST}:{IMAPS_PORT}: {problem}", file=sys.stderr)
            return 1
        time.sleep(0.5)
    return 0


if __name__ == "__main__":
    sys.exit(_wait(60))
