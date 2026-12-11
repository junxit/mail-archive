"""The IMAP session protocol: the one interface to a mail server that the rest of the app uses.

Sync and archive reach servers only through :class:`ImapSession`. Two classes implement it:

- :class:`mail_archive.core.imap_adapter.ReadOnlyImapSession`, the read-only IMAPClient
  adapter, for real servers; :func:`mail_archive.core.imap_adapter.connect` opens one;
- :class:`mail_archive.demo.fake_server.FakeImapSession`, an in-memory server for tests and
  ``--demo``.

The contract suite in ``tests/contract/`` runs the same tests against both, so code that works
on the fake server works on a real one.

**Shape.** A session is one logged-in connection. It is synchronous, like IMAPClient, and one
thread uses it at a time; the TUI runs it in a worker thread (docs/decisions.md, D6). It is
stateful, like IMAP: :meth:`ImapSession.examine` opens a folder, and the search and fetch calls
work on the folder it opened.

**Read-only.** No call changes mail on the server. Folders open with ``EXAMINE``, and messages
are fetched with ``BODY.PEEK``, so not even ``\\Seen`` changes. On a real server the wire guard
in :mod:`mail_archive.core.imap_guard` enforces this.

**Writing** is :class:`WritableSession`, a separate protocol with its own factory (#9), so sync
and archive, which take an :class:`ImapSession`, can't reach one (docs/decisions.md, D9,
invariants 1 and 7). Should one reach them anyway, they refuse it at run time
(:func:`refuse_writable`, #234).

**Waiting for mail.** :meth:`ImapSession.idle` waits, with ``IDLE`` (RFC 2177), until the server
reports a change to the open folder, and :meth:`ImapSession.abort` lets another thread end a
wait, or any call, at once. Live updates (:mod:`mail_archive.core.live`) use both.

**Errors.** Every call can raise :class:`ImapConnectionError` once the connection is gone, and
:class:`ImapCommandError` when the server refuses a command. Opening a session on a real server
can also raise :class:`ImapLoginError`.

The helpers at the end (:func:`decode_text`, :func:`decode_bytes`, :func:`unfold`,
:func:`parse_date`, :func:`parse_header_fields`, :func:`message_id_fields`,
:func:`first_message_id` and :func:`threading_fields`) turn header values as servers send them
into model values. Every implementation uses them, so they all decode the same way.
"""

import codecs
import email.errors
import email.header
import email.utils
import re
import unicodedata
from collections.abc import Callable, Iterable, Iterator
from datetime import UTC, datetime, timedelta, timezone
from types import TracebackType
from typing import NamedTuple, Protocol, Self, get_protocol_members, runtime_checkable

from mail_archive.core.models import (
    AppendResult,
    FlagRow,
    FolderInfo,
    FolderStatus,
    HeaderRow,
    IdentityRow,
    MoveResult,
    RawMessage,
    SelectInfo,
    StoreResult,
)
from mail_archive.core.text import replace_surrogates

#: The header fields that :meth:`ImapSession.fetch_headers` fetches beyond ``ENVELOPE``, as
#: ``BODY.PEEK[HEADER.FIELDS (...)]``. References feeds threading; List-Unsubscribe, Precedence
#: and Auto-Submitted tell automated mail apart, for Insights; and Message-ID gives the message
#: its identity, from its first field, as the vault reads it (:func:`first_message_id`).
#: ``ENVELOPE`` reports one field too, but with two the server chooses which: Dovecot's the last.
HEADER_FIELDS = ("REFERENCES", "LIST-UNSUBSCRIBE", "PRECEDENCE", "AUTO-SUBMITTED", "MESSAGE-ID")

#: How long :meth:`ImapSession.idle` waits, at most, between asking whether to end early, in
#: seconds.
IDLE_CHECK_SECONDS = 1.0


class ImapError(Exception):
    """The base class of every error a session raises.

    The message can quote the server, so it is untrusted text (docs/decisions.md, D20).
    """


class ImapConnectionError(ImapError):
    """The connection is gone: it dropped, timed out, was closed by the server, or logged out.

    The session can't be used again. Open a new one to carry on.
    """


class ImapCommandError(ImapError):
    """The server refused a command with a ``NO`` or ``BAD`` reply.

    For example, the folder doesn't exist, or no folder is open. The session is still usable.
    """


class ImapLoginError(ImapError):
    """The server refused to log in: a wrong username or password, or a login it won't accept.

    Opening a session raises it, so there is no session to go on with. The message never holds
    the password.
    """


class ImapLoginNotOffered(ImapLoginError):
    """The server offers no way to send the login, so mail-archive sent none of it: such as a
    server without ``AUTH=PLAIN``, which a password needs where it holds a character outside
    ASCII, or the server disables ``LOGIN``. The server refused nothing: its configuration is in
    the way, not a wrong password (#153).

    Attributes:
        needs: What the server would have to offer for the login to go, as a server announces
            it, such as ``"AUTH=PLAIN"``.
    """

    def __init__(self, message: str, *, needs: str) -> None:
        """Make the error.

        Args:
            message: Why, naming the server and what it doesn't offer.
            needs: What the server would have to offer.
        """
        super().__init__(message)
        self.needs = needs


class ImapLoginUnsendable(ImapLoginError):
    """The username or password holds a character that mail-archive can't send in a login, so it
    sent none of it: a control character other than tab, which ``LOGIN`` can't send safely, or a
    NUL or a lone surrogate, which ``AUTHENTICATE PLAIN`` can't carry either. The server refused
    nothing, and its configuration isn't in the way: a changed password mends it (#271). The
    message says which kind of character, and nothing else of the password.
    """


@runtime_checkable
class ImapSession(Protocol):
    """A logged-in IMAP connection that reads mail and never changes it.

    Folder names are full names decoded from modified UTF-7, as :meth:`list_folders` returns
    them; ``INBOX`` is matched without regard to case. UIDs are positive integers.

    Once the connection is gone or the session has logged out, every method except
    :meth:`logout` and :meth:`abort` raises :class:`ImapConnectionError`. The fetch methods raise
    :class:`ValueError`, without sending anything, for a UID below 1.
    """

    def capabilities(self) -> frozenset[str]:
        """Return what the server announced after login.

        It answers from that announcement, so it sends nothing.

        Returns:
            Capability names in uppercase, such as ``"CONDSTORE"``, ``"MOVE"``, ``"UIDPLUS"``,
            or ``"X-GM-EXT-1"`` on Gmail.
        """
        ...

    def list_folders(self) -> list[FolderInfo]:
        """List every folder, with ``LIST "" "*"``.

        Returns:
            The folders in no particular order, including ones that can't be opened; see
            :attr:`FolderInfo.selectable`.
        """
        ...

    def status(self, folder: str) -> FolderStatus:
        """Read a folder's counters with ``STATUS``, without opening it.

        Asks for ``MESSAGES UIDNEXT UIDVALIDITY``, plus ``HIGHESTMODSEQ`` with CONDSTORE. A
        quiet folder costs this one command per sync (docs/decisions.md, D15).

        Args:
            folder: The folder's name.

        Returns:
            The counters.

        Raises:
            ImapCommandError: If the folder doesn't exist or can't be opened.
        """
        ...

    def examine(self, folder: str) -> SelectInfo:
        """Open a folder read-only with ``EXAMINE``.

        The search and fetch calls then work on this folder, until another :meth:`examine`.
        As in IMAP, a failed ``EXAMINE`` leaves no folder open.

        Args:
            folder: The folder's name.

        Returns:
            What the server said about the folder it opened.

        Raises:
            ImapCommandError: If the folder doesn't exist or can't be opened.
        """
        ...

    def search_all_uids(self) -> list[int]:
        """List every UID in the open folder, with ``UID SEARCH ALL``.

        Returns:
            The UIDs, ascending.

        Raises:
            ImapCommandError: If no folder is open.
        """
        ...

    def search_uids(self, uids: Iterable[int]) -> list[int]:
        """Say which of some UIDs the open folder still holds, with ``UID SEARCH UID <set>``.

        Args:
            uids: The UIDs, in any order. Repeats are searched once.

        Returns:
            Those the folder holds, ascending. No UIDs means no command and no UIDs.

        Raises:
            ImapCommandError: If no folder is open, or the server refuses the search.
            ValueError: If a UID is below 1.
        """
        ...

    def fetch_headers(self, uids: Iterable[int]) -> list[HeaderRow]:
        """Fetch what sync caches about some messages in the open folder.

        One ``UID FETCH`` of ``FLAGS INTERNALDATE RFC822.SIZE ENVELOPE BODYSTRUCTURE`` and the
        :data:`HEADER_FIELDS`, plus ``X-GM-MSGID X-GM-THRID X-GM-LABELS`` when the server has
        ``X-GM-EXT-1``. It never sets ``\\Seen``.

        A row's :attr:`~mail_archive.core.models.HeaderRow.message_id`, which its identity uses,
        is the message's first Message-ID field, from the header section
        (:func:`first_message_id`), as :meth:`fetch_identities` and the vault read it, whichever
        field ``ENVELOPE`` reports.

        Args:
            uids: The UIDs to fetch, in any order. Repeats are fetched once.

        Returns:
            One row per message, in ascending UID order. UIDs that aren't in the folder, for
            example because the message was expunged, are left out, and so is a message whose
            reply lacks what was asked for, or may have lost part of it: its header section
            must end in the blank line that ends a header. An empty section, as some servers
            send for a message with none of the fields asked for, doesn't. No UIDs means no
            command and no rows.

        Raises:
            ImapCommandError: If no folder is open.
        """
        ...

    def fetch_identities(self, uids: Iterable[int]) -> list[IdentityRow]:
        """Fetch only what identifies some messages in the open folder: the minimal fetch.

        Sync uses it for a message whose header row can't be read. One ``UID FETCH`` of
        ``RFC822.SIZE`` and ``BODY.PEEK[HEADER]``, the message's whole header, plus
        ``X-GM-MSGID X-GM-THRID`` when the server has ``X-GM-EXT-1``. It never sets ``\\Seen``.
        A row's Message-ID is the message's first Message-ID field, read from that header as the
        vault reads it from the message's bytes, and as its header rows read it from their
        section (:func:`first_message_id`). So it doesn't depend on which fields a server's
        ``HEADER.FIELDS`` returns, nor on its answer for a message that has none of them. Its
        In-Reply-To, References and Date, which thread the message until a header row of it
        reads (#136), come from that header too (:func:`threading_fields`), never from
        ``ENVELOPE``; and on Gmail its X-GM-THRID does (#242), which, unlike the X-GM-MSGID, a
        row can do without: one that can't be read is left out, not the message.

        Args:
            uids: The UIDs to fetch, in any order. Repeats are fetched once.

        Returns:
            One row per message, in ascending UID order. UIDs that aren't in the folder are left
            out, and so is a message whose reply lacks what was asked for, or may have lost part
            of it: its header must end in the blank line that ends a header, or be exactly as
            long as its RFC822.SIZE, when that isn't 0, as the whole of a message with no body
            and no blank line is. No UIDs means no command and no rows.

        Raises:
            ImapCommandError: If no folder is open.
        """
        ...

    def fetch_flags(self, uids: Iterable[int]) -> list[FlagRow]:
        """Fetch some messages' flags in the open folder, with ``UID FETCH (FLAGS)``.

        Also fetches ``MODSEQ`` with CONDSTORE, and ``X-GM-LABELS`` on Gmail. On a server
        without CONDSTORE, fetching every message's flags is the only way to find changes.

        Args:
            uids: The UIDs to fetch, in any order. Repeats are fetched once.

        Returns:
            One row per message, in ascending UID order, leaving out UIDs that aren't in the
            folder. No UIDs means no command and no rows.

        Raises:
            ImapCommandError: If no folder is open.
        """
        ...

    def fetch_changed_since(self, modseq: int) -> list[FlagRow]:
        """Fetch the flags of messages that changed after a mod-sequence (CONDSTORE).

        Sends ``UID FETCH 1:* (FLAGS) (CHANGEDSINCE <modseq>)`` (RFC 7162), adding
        ``X-GM-LABELS`` on Gmail. Pass the ``highest_modseq`` of an earlier
        :meth:`examine` to get everything that changed since then. Expunged messages don't
        appear; find those with :meth:`search_all_uids`.

        Args:
            modseq: The mod-sequence to compare with; 0 or more.

        Returns:
            Every message whose MODSEQ is greater, including messages added since, in
            ascending UID order.

        Raises:
            ValueError: If ``modseq`` is negative.
            ImapCommandError: If the server lacks CONDSTORE, or no folder is open.
        """
        ...

    def fetch_messages(self, uids: Iterable[int]) -> list[RawMessage]:
        """Fetch whole messages from the open folder, byte for byte.

        One ``UID FETCH`` of ``FLAGS RFC822.SIZE BODY.PEEK[]``. The bytes are exactly what the
        server stores, and it never sets ``\\Seen``.

        Args:
            uids: The UIDs to fetch, in any order. Repeats are fetched once.

        Returns:
            One message per UID, in ascending UID order, leaving out UIDs that aren't in the
            folder. No UIDs means no command and no messages.

        Raises:
            ImapCommandError: If no folder is open.
        """
        ...

    def idle(self, seconds: float, *, interrupt: Callable[[], bool] | None = None) -> bool:
        """Wait for the open folder to change, with ``IDLE`` (RFC 2177), for at most some time.

        It returns as soon as the server reports a change to the folder made since it was
        opened: new mail (``EXISTS``), mail gone (``EXPUNGE`` or ``VANISHED``), or changed
        flags (``FETCH``), including a change that the server reported during another command.
        Otherwise it ends the ``IDLE`` with ``DONE`` when the time is up, or when ``interrupt``
        returns True, which it asks at least once every :data:`IDLE_CHECK_SECONDS`. Either way
        the folder stays open, and the session is ready for the next command. Changes to other
        folders aren't reported.

        Args:
            seconds: The most time to wait. RFC 2177 asks a client to end an ``IDLE`` within 29
                minutes, since a server may log out a client that has been idle for 30.
            interrupt: Asked, on the session's thread, whether to end the wait early.

        Returns:
            True if the server reported a change, False if the wait ended without one.

        Raises:
            ImapCommandError: If no folder is open, the server doesn't offer ``IDLE``, or it
                refuses it.
        """
        ...

    def abort(self) -> None:
        """Close the connection at once, without logging out. Any thread may call it.

        A call blocked on the server, in another thread, returns at once, raising
        :class:`ImapConnectionError`, rather than waiting out its timeout, and so does every
        later call but :meth:`logout`. Use it to stop work on a server that has stopped
        answering.
        """
        ...

    def logout(self) -> None:
        """Send ``LOGOUT`` and close the connection.

        Calling it again does nothing. Afterwards, every other call raises
        :class:`ImapConnectionError`.
        """
        ...

    def __enter__(self) -> Self:
        """Use the session in a ``with`` block, which logs out at the end.

        Returns:
            The session itself.
        """
        ...

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Log out, ignoring any :class:`ImapError`, since the session is over either way.

        Args:
            exc_type: The type of the exception that ended the block, if any.
            exc: That exception, if any.
            traceback: Its traceback, if any.
        """
        ...


#: Why a server can't be written to at all, for :meth:`WritableSession.why_no_move` and the
#: notes the TUI shows. A session on such a server still reads.
NO_UIDPLUS = (
    "the server offers neither MOVE nor UIDPLUS, so mail can't be moved or deleted by UID; a "
    "plain EXPUNGE is never sent (D9)"
)

#: Why a server can't expunge mail by UID, for :meth:`WritableSession.expunge` and archive &
#: delete's ``server_delete = "expunge"`` (#14). A session on such a server can still move mail
#: to Trash, where it offers MOVE.
NO_UID_EXPUNGE = (
    "the server doesn't offer UIDPLUS, so mail can't be expunged by UID; a plain EXPUNGE is "
    "never sent (D9), so set server_delete to \"trash\" to delete by moving to Trash"
)


@runtime_checkable
class WritableSession(ImapSession, Protocol):
    """A logged-in IMAP connection that may also change mail, as #9's writes need (D9).

    It reads everything an :class:`ImapSession` reads, and adds the few writes the app makes.
    It is a separate class, opened by a separate factory
    (:func:`mail_archive.core.imap_adapter.connect_writable`,
    :meth:`mail_archive.demo.fake_server.FakeImapServer.connect_writable`), so sync and archive,
    which take an :class:`ImapSession`, never get one: nothing automatic can write (D9,
    invariant 1). They refuse one that reaches them anyway (:func:`refuse_writable`).

    **What it offers, and nothing more:** a read-write :meth:`select`, :meth:`store_flags`,
    :meth:`store_labels` on Gmail, :meth:`move`, :meth:`expunge`, which only archive & delete
    sends (#14), and :meth:`append`. Every write names UIDs, so
    another client's expunge can't shift it onto another message, and the app never sends a
    plain ``EXPUNGE`` (D9, invariant 2); the wire guard refuses one, and ``CLOSE``, which would
    expunge a folder as it closed.

    **Opening a folder.** The writes work on the folder :meth:`select` opened, as the reads
    work on the folder :meth:`~ImapSession.examine` opened; either call replaces the other's
    folder, and a later ``examine`` leaves nothing open for writing. A write without a folder
    open for writing raises :class:`ImapCommandError` without sending anything.

    **What the server has to offer.** :meth:`why_no_move` says whether :meth:`move` can work:
    it needs MOVE, or UIDPLUS for the ``UID COPY`` fallback. :meth:`expunge` needs UIDPLUS,
    whose ``UID EXPUNGE`` it sends. :meth:`append` reports the new UID only under UIDPLUS, and a
    ``STORE``'s MODSEQ only under CONDSTORE.
    """

    def select(self, folder: str) -> SelectInfo:
        """Open a folder read-write with ``SELECT``, so that the writes below can work on it.

        As in IMAP, a failed ``SELECT`` leaves no folder open.

        Args:
            folder: The folder's name.

        Returns:
            What the server said about the folder it opened, with ``read_only`` False.

        Raises:
            ImapCommandError: If the folder doesn't exist, can't be opened, or the server
                answered ``[READ-ONLY]``, as for a folder this login may only read. Nothing is
                then open, and nothing was written.
        """
        ...

    def store_flags(self, uids: Iterable[int], flags: Iterable[str], *, add: bool) -> StoreResult:
        """Add or take away flags on messages of the open folder.

        Sends ``UID STORE <set> +FLAGS.SILENT (...)``, or ``-FLAGS.SILENT`` to take them away.
        ``.SILENT`` keeps the server from sending every message's whole flag list back; under
        CONDSTORE a server may still report each MODSEQ, as Dovecot does, which the result
        carries so the caller can tell its own change from another client's. None is owed
        (RFC 7162 section 3.1.3), so a caller that needs one fetches it (#203).

        Args:
            uids: The UIDs, in any order. Repeats are stored once.
            flags: The flags, such as ``\\Seen``. An empty set sends nothing.
            add: True to add them, False to take them away.

        Returns:
            What the server reported.

        Raises:
            ImapCommandError: If no folder is open, the folder is read-only, or the server
                refuses the store.
            ValueError: If a UID is below 1, or a flag can't be sent: one holding a space, a
                control character, a quote, a backslash other than a leading one, or a
                character outside ASCII.
        """
        ...

    def store_labels(self, uids: Iterable[int], labels: Iterable[str], *, add: bool) -> StoreResult:
        """Add or take away Gmail labels on messages of the open folder.

        Sends ``UID STORE <set> +X-GM-LABELS.SILENT (...)``. On Gmail a folder other than All
        Mail, Trash or Spam is a view over a label, so moving mail between them is a label
        change rather than a move (D2).

        Each label goes as Gmail spells it in ``X-GM-LABELS`` (#232): a system label, such as
        ``\\Inbox``, as the atom it is, and any other as an IMAP astring of its name in
        modified UTF-7, quoted where it isn't an atom. So a label may hold a space, a quote or
        a character outside ASCII, as a flag may not.

        Args:
            uids: The UIDs, in any order.
            labels: The labels, decoded, such as ``\\Inbox``, ``Receipts`` or ``Follow up``.
                An empty set sends nothing.
            add: True to add them, False to take them away.

        Returns:
            What the server reported.

        Raises:
            ImapCommandError: If the server doesn't offer ``X-GM-EXT-1``, no folder is open,
                the folder is read-only, or the server refuses the store.
            ValueError: If a UID is below 1, or a label can't be sent at all
                (:func:`check_label`). Nothing is then sent.
        """
        ...

    def move(self, uids: Iterable[int], folder: str) -> MoveResult:
        """Move messages out of the open folder into another one.

        Sends ``UID MOVE`` where the server offers MOVE (RFC 6851). Otherwise, and only where
        it offers UIDPLUS, it sends ``UID COPY``, then ``UID STORE +FLAGS.SILENT (\\Deleted)``
        and ``UID EXPUNGE`` of those UIDs alone (RFC 4315). Never a plain ``EXPUNGE``.

        Args:
            uids: The UIDs, in any order. Repeats are moved once. None of them moves nothing
                and sends no command.
            folder: Where to move them.

        Returns:
            What it did, with the ``COPYUID`` where the server sent one.

        Raises:
            ImapCommandError: If the server offers neither MOVE nor UIDPLUS
                (:data:`NO_UIDPLUS`), no folder is open, the folder is read-only, the
                destination doesn't exist, or the server refuses a command.
            ValueError: If a UID is below 1.
        """
        ...

    def expunge(self, uids: Iterable[int]) -> None:
        """Remove messages of the open folder from the server for good, by UID alone (#14).

        Sends ``UID STORE <set> +FLAGS.SILENT (\\Deleted)``, then ``UID EXPUNGE <set>`` of the
        same UIDs (RFC 4315), so a message another client has flagged ``\\Deleted`` stays where
        it is. Only archive & delete in ``server_delete = "expunge"`` mode sends it, once the
        vault copy of each message is verified (D9, invariant 1). It reports nothing: a caller
        that needs to know what went asks ``UID SEARCH`` afterwards.

        Args:
            uids: The UIDs, in any order. Repeats are removed once. None of them sends nothing.

        Raises:
            ImapCommandError: If the server doesn't offer UIDPLUS (:data:`NO_UID_EXPUNGE`), in
                which case nothing is sent; no folder is open for writing; or the server
                refuses a command.
            ValueError: If a UID is below 1.
        """
        ...

    def append(
        self,
        folder: str,
        raw: bytes,
        *,
        flags: Iterable[str] = (),
        internal_date: datetime | None = None,
    ) -> AppendResult:
        """Add a message to a folder with ``APPEND``, as the outbox, drafts and restore do.

        The bytes go on the wire as they are, in a synchronizing literal. A message holding a
        bare CR or a bare LF, which isn't a valid message, raises rather than reach the server
        rewritten, so what the server holds is always what was passed (#18, #20, #31).

        The folder it opened, if any, stays open: ``APPEND`` names its own folder.

        Args:
            folder: The folder to add it to.
            raw: The message's bytes, with CRLF line endings.
            flags: The flags to give it.
            internal_date: The INTERNALDATE to give it, which must have a time zone; None lets
                the server use the current time.

        Returns:
            The new UID, under UIDPLUS.

        Raises:
            ImapCommandError: If the folder doesn't exist, or the server refuses the append.
            ValueError: If ``raw`` is empty, holds a bare CR or a bare LF, ``internal_date``
                has no time zone, or a flag can't be sent.
        """
        ...

    def why_no_move(self) -> str | None:
        """Say why this server can't move or delete mail, if it can't.

        It answers from the server's capabilities, so it sends nothing.

        Returns:
            :data:`NO_UIDPLUS` when the server offers neither MOVE nor UIDPLUS, else None.
        """
        ...


# What a WritableSession adds to an ImapSession: the writes, and why_no_move(). A read-only
# session has none of them.
_WRITES = get_protocol_members(WritableSession) - get_protocol_members(ImapSession)


def refuse_writable(session: ImapSession, what: str) -> None:
    """Refuse a session that can write, where only a read-only one may go (D9, invariants 1
    and 7).

    Sync, archive, a link by bytes and each account's watcher take an :class:`ImapSession`,
    which a :class:`WritableSession` is too, so neither their signatures nor the tripwire in
    ``tests/core/test_read_only_sessions.py``, which reads names rather than values, can keep
    one out. Each calls this before it sends or writes anything.

    A session can write when it has any of the methods :class:`WritableSession` adds, however
    it has them: its class's own, or through a wrapper whose ``__getattr__`` passes them on,
    which ``isinstance(session, WritableSession)`` alone would miss, since it looks each one up
    statically. A read-only session has none of them, so it always passes. Nothing is sent.

    Args:
        session: The session.
        what: What takes it, for the message, such as ``"sync"``.

    Raises:
        TypeError: If the session can write. It is left open, for its owner to close.
    """
    if isinstance(session, WritableSession) or any(hasattr(session, name) for name in _WRITES):
        raise TypeError(
            f"{what} takes only a read-only session, and was handed a "
            f"{type(session).__name__}, which can write: open it with open_session, never "
            "open_writable_session (D9)"
        )


# What an APPEND's message may not hold: a line break that isn't a CRLF. A server counts the
# literal's octets, so such bytes would reach it as they are; but a message with one isn't a
# valid message, and imaplib's own append() rewrites them, so the caller is told rather than
# have the server hold bytes nobody chose.
_BARE_BREAK = re.compile(rb"\r(?!\n)|(?<!\r)\n")


# What an IMAP atom may not hold besides what isn't printable ASCII: RFC 3501's atom-specials,
# the space among them, which str.isprintable() counts as printable. So no atom can end the
# list it goes in, or start another command.
_ATOM_SPECIALS = frozenset('(){%*"\\] ')


def is_atom(text: str) -> bool:
    """Say whether text can go on the wire as an IMAP atom, as it is (RFC 3501, section 9).

    Args:
        text: The text.

    Returns:
        True when it is printable ASCII, not empty, and holds no space, parenthesis, ``{``,
        ``%``, ``*``, quote, backslash or ``]``.
    """
    return bool(text) and text.isascii() and text.isprintable() and not _ATOM_SPECIALS & set(text)


def check_flag(flag: str) -> str:
    """Check a flag, as every session checks them alike.

    Args:
        flag: The flag, such as ``\\Seen`` or ``$Forwarded``.

    Returns:
        The flag, unchanged.

    Raises:
        ValueError: If it can't be sent as an IMAP atom, with a backslash before it for a
            system flag: empty, or holding white space, a control character, a quote, a
            bracket, a brace, ``%``, ``*``, a backslash other than a leading one, or a
            character outside ASCII.
    """
    if not is_atom(flag[1:] if flag.startswith("\\") else flag):
        raise ValueError(f"not a flag a session can send: {flag!r}")
    return flag


# What no Gmail label can hold, by Unicode category: a control character (Cc: C0, DEL and C1,
# so CR, LF and NEL), a line or paragraph separator (Zl, Zp: U+2028 and U+2029), or an unpaired
# surrogate (Cs), which isn't text, so neither UTF-16 nor modified UTF-7 can encode it.
_NOT_IN_A_LABEL = frozenset({"Cc", "Zl", "Zp", "Cs"})


def check_label(label: str) -> str:
    """Check a Gmail label, as every session checks them alike (#232).

    A label isn't a flag. It is a system label, such as ``\\Inbox``, which goes as the atom it
    is, or else a name, as LIST gives the label's folder, which goes as Gmail spells it in
    ``X-GM-LABELS``: an IMAP astring, quoted where it isn't an atom, in modified UTF-7. So it
    may hold a space, a quote, a backslash or a character outside ASCII, and only what can't
    be sent at all is refused.

    Args:
        label: The label, decoded, such as ``\\Inbox``, ``Receipts`` or ``Follow up``.

    Returns:
        The label, unchanged.

    Raises:
        ValueError: If it is empty, or holds a control character, a line break or an unpaired
            surrogate.
    """
    if not label or any(unicodedata.category(char) in _NOT_IN_A_LABEL for char in label):
        raise ValueError(f"not a label a session can send: {label!r}")
    return label


def check_appended(raw: bytes) -> bytes:
    """Check the bytes an ``APPEND`` is to carry, as every session checks them alike.

    Args:
        raw: The message's bytes.

    Returns:
        The bytes, unchanged.

    Raises:
        ValueError: If they are empty, or hold a bare CR or a bare LF.
    """
    if not raw:
        raise ValueError("an APPEND needs a message, not no bytes")
    if _BARE_BREAK.search(raw):
        raise ValueError(
            "the message holds a bare CR or a bare LF, so it isn't a valid message; APPEND "
            "would send bytes the server reads differently"
        )
    return bytes(raw)


# Line folding (RFC 5322 §2.2.3): a line break followed by white space.
_FOLD = re.compile(r"\r?\n(?=[ \t])")


def _to_text(value: bytes | str) -> str:
    """Read header bytes as text: UTF-8 (RFC 6532) if they are valid UTF-8, else Latin-1.

    Latin-1 maps every byte, so this never fails.

    Args:
        value: The raw value.

    Returns:
        The text.
    """
    if isinstance(value, str):
        return value
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError:
        return value.decode("latin-1")


def unfold(value: bytes | str | None) -> str | None:
    """Unfold a raw header value and strip the white space around it.

    For structured values that are never RFC 2047 encoded, such as Message-ID, References and
    List-Unsubscribe.

    Args:
        value: The value as the server or the message has it, or None for NIL.

    Returns:
        The value on one line, or None if ``value`` is None.
    """
    if value is None:
        return None
    return _FOLD.sub("", _to_text(value)).strip()


# An RFC 2047 encoded word, and a run of them with nothing but white space between. Neither the
# charset nor the encoded text can hold a "?", so matching stops at the first one.
_ENCODED_WORD = r"=\?[^?]*\?[QqBb]\?[^?]*\?="
_ENCODED_RUN = re.compile(rf"{_ENCODED_WORD}(?:\s*{_ENCODED_WORD})*")

# Python codecs that a charset mustn't name: two turn escape sequences such as \u202e into the
# characters they stand for, and two raise however errors are handled.
_UNSAFE_CODECS = frozenset({"raw-unicode-escape", "unicode-escape", "idna", "undefined"})


def decode_bytes(data: bytes, charset: str) -> str:
    """Decode bytes in the charset that mail names for them, as :func:`decode_text` decodes an
    encoded word, so that decoding never fails.

    Undecodable bytes become U+FFFD. A charset that is unknown, isn't a text encoding, or would
    decode escape sequences such as ``\\u202e`` into the characters they stand for, is read as
    UTF-8 instead. An unpaired surrogate, which a charset such as UTF-7 can decode to, becomes
    U+FFFD too. The result is untrusted text (docs/decisions.md, D20).

    Args:
        data: The bytes.
        charset: The charset the mail names, such as ``iso-8859-1``. It may name a language
            after a ``*``, as RFC 2231 allows: ``utf-8*en``.

    Returns:
        The text.
    """
    # RFC 2231 lets an encoded word name a language after the charset: utf-8*en.
    name = charset.partition("*")[0]
    try:
        # Charset names are ASCII (RFC 2978). Python warns about any other name, and the
        # registry raises ValueError for one holding a NUL.
        codec = codecs.lookup(name).name if name.isascii() else "utf-8"
    except LookupError, ValueError:
        codec = "utf-8"
    if codec in _UNSAFE_CODECS:
        codec = "utf-8"
    try:
        text = data.decode(codec, "replace")
    except LookupError, UnicodeError:
        # Not a text encoding, or one that can't replace what it can't read.
        text = data.decode("utf-8", "replace")
    return replace_surrogates(text)


def _decode_word(chunk: bytes | str, charset: str | None) -> str:
    """Decode one chunk from :func:`email.header.decode_header`.

    Args:
        chunk: The chunk's bytes, or text when the value had no encoded words.
        charset: The chunk's charset, or None for the white space between encoded words.

    Returns:
        The chunk's text, decoded by :func:`decode_bytes`.
    """
    if isinstance(chunk, str):
        return chunk
    if charset is None:
        return chunk.decode("latin-1")
    return decode_bytes(chunk, charset)


def _decode_run(match: re.Match[str]) -> str:
    """Decode a run of encoded words, or keep it as written if it can't be decoded.

    Args:
        match: The run.

    Returns:
        Its text.
    """
    try:
        chunks = email.header.decode_header(match.group())
    except email.errors.HeaderParseError:
        return match.group()
    return "".join(_decode_word(chunk, charset) for chunk, charset in chunks)


def decode_text(value: bytes | str | None) -> str | None:
    """Turn a header value into text: unfolded, with RFC 2047 encoded words decoded.

    For unstructured values, such as Subject, and for display names. Raw 8-bit bytes are read
    as UTF-8, or as Latin-1 when they aren't valid UTF-8. Only the encoded words are decoded:
    the text around them stays exactly as written, and a word that can't be decoded stays as
    written too, so decoding never fails. A word can decode to an unpaired surrogate, as
    ``=?utf-7?Q?+2AA-?=`` does, which can't be stored or printed, so each one becomes U+FFFD,
    as :func:`~mail_archive.core.text.safe_text` does for display. The result is untrusted text
    (docs/decisions.md, D20).

    Args:
        value: The value as the server or the message has it, or None for NIL.

    Returns:
        The decoded text without surrounding white space, or None if ``value`` is None.
    """
    text = unfold(value)
    if text is None:
        return None
    if "=?" in text:
        text = _ENCODED_RUN.sub(_decode_run, text).strip()
    return replace_surrogates(text)


def parse_date(value: bytes | str | None) -> datetime | None:
    """Parse a Date header into a datetime with a time zone.

    A date without a zone, or with ``-0000``, is taken as UTC.

    Args:
        value: The header's value, or None if the message has none.

    Returns:
        The date, or None if ``value`` is None or can't be read.
    """
    text = unfold(value)
    if not text:
        return None
    try:
        parsed = email.utils.parsedate_tz(text)
        if parsed is None:
            return None
        zone = UTC if not parsed[9] else timezone(timedelta(seconds=parsed[9]))
        return datetime(*parsed[:6], tzinfo=zone)
    except ValueError, OverflowError, IndexError, TypeError:
        return None


def iter_header_fields(header: bytes) -> Iterator[tuple[str, bytes]]:
    """Split a message's header into its fields, in order.

    Stops at the first empty line, which ends the header, so a whole message can be passed.
    Lines that aren't fields are skipped. A name is read loosely, with the white space around
    it stripped, which suits fields that are only shown or counted. A Message-ID field, which a
    message's identity uses, is matched strictly instead (:func:`message_id_fields`).

    Args:
        header: The header, or the whole message.

    Yields:
        ``(name, value)`` pairs: the field name stripped and lowercased, and the raw value with
        its folding.
    """
    for name, value in _raw_header_fields(header):
        yield name.strip().decode("ascii", "replace").lower(), value


def _raw_header_fields(header: bytes) -> Iterator[tuple[bytes, bytes]]:
    """Split a message's header into its fields, in order, each name exactly as written.

    Each line ends at LF, less the CR before it. A line that starts with a space or a tab
    continues the field before it; a line without a colon is no field, and neither are the
    lines that continue it. The first empty line ends the header.

    Args:
        header: The header, or the whole message.

    Yields:
        ``(name, value)`` pairs: the bytes before the line's first colon, and the raw value
        with its folding.
    """
    name: bytes | None = None
    value: list[bytes] = []
    for line in header.split(b"\n"):
        line = line.removesuffix(b"\r")
        if not line:
            break
        if line[:1] in (b" ", b"\t"):
            value.append(b"\r\n" + line)
            continue
        if name is not None:
            yield name, b"".join(value)
        field, colon, rest = line.partition(b":")
        name = field if colon else None
        value = [rest]
    if name is not None:
        yield name, b"".join(value)


def parse_header_fields(block: bytes) -> dict[str, str]:
    """Parse a ``BODY[HEADER.FIELDS (...)]`` reply into field values.

    Args:
        block: The header lines the server returned.

    Returns:
        Each field's lowercased name, mapped to its value unfolded by :func:`unfold`. When a
        field repeats, the first one wins.
    """
    fields: dict[str, str] = {}
    for name, value in iter_header_fields(block):
        text = unfold(value)
        if text is not None:
            fields.setdefault(name, text)
    return fields


def message_id_fields(header: bytes) -> list[str]:
    """List a header's Message-ID fields, matched strictly by name.

    A field is a Message-ID field when its name, the bytes before its line's first colon, is
    ``Message-ID`` in any letter case, with nothing stripped: no white space before the colon,
    and no other byte before or after the name. Servers differ on what else counts as one in
    ``BODY[HEADER.FIELDS (MESSAGE-ID)]``. Dovecot also returns a field whose name has spaces or
    tabs before its colon, and Cyrus, which Fastmail runs, only the exact name, as their sources
    read. Both return every field this matches, in order and with its folding, so the first one
    read from the section either sends is the first one read from the message's bytes: a field
    that one returns and this skips is skipped in the bytes too. A looser match, such as
    stripping the white space around a name, would read a field there that Cyrus never sends.

    RFC 5322 allows one. With more, servers differ on which one their ``ENVELOPE`` reports
    (Dovecot's reports the last), so a message's identity takes the first
    (:func:`first_message_id`).

    Args:
        header: The header lines, or the whole message.

    Returns:
        Each field's value, unfolded by :func:`unfold`, in order. A field with no value gives
        an empty string.
    """
    return [
        unfold(value) or ""
        for name, value in _raw_header_fields(header)
        if name.lower() == b"message-id"
    ]


def first_message_id(header: bytes) -> str | None:
    """Read a header's first Message-ID field: the one a message's identity uses.

    Header rows read it from the ``HEADER.FIELDS`` section their fetch returns, identity rows
    from the message's whole header, and the vault from the message's bytes
    (:func:`mail_archive.core.vault.message_id_of`), all with this function and its strict
    match by name (:func:`message_id_fields`). So they agree, whichever field the server's
    ``ENVELOPE`` reports when there are two.

    Args:
        header: The header lines, as ``BODY[HEADER.FIELDS (...)]`` or ``BODY[HEADER]`` holds
            them, or the whole message.

    Returns:
        The first field's value, unfolded by :func:`unfold`, or None when there is no field or
        the first is empty, even if another follows. It isn't normalized:
        :func:`~mail_archive.core.identity.message_identity` does that.
    """
    found = message_id_fields(header)
    return (found[0] or None) if found else None


class ThreadingFields(NamedTuple):
    """What a message's own header says for threading it, beside its Message-ID.

    Attributes:
        in_reply_to: The first In-Reply-To field, unfolded, or None if missing or empty.
        references: The first References field, unfolded, or None if missing or empty.
        date: The Date field, read by :func:`parse_date`, or None if missing or unreadable.
    """

    in_reply_to: str | None
    references: str | None
    date: datetime | None


def threading_fields(header: bytes) -> ThreadingFields:
    """Read what threads a message from its header's bytes, where no header row says it.

    Mail the header cache has no header row of is threaded by these, with its first Message-ID
    field (:func:`first_message_id`): a vault copy by its own file's (#103), which indexing
    keeps, and a message whose header row can't be read by the whole header that
    :meth:`ImapSession.fetch_identities` returns (#136). A header row reads its References the
    same way, from its ``HEADER.FIELDS`` section, and its In-Reply-To and Date from
    ``ENVELOPE``. Each is the first field of its name, matched loosely
    (:func:`parse_header_fields`).

    Args:
        header: The header lines, or the whole message: reading stops at the blank line that
            ends the header.

    Returns:
        The fields. Untrusted text (docs/decisions.md, D20).
    """
    fields = parse_header_fields(header)
    return ThreadingFields(
        in_reply_to=fields.get("in-reply-to") or None,
        references=fields.get("references") or None,
        date=parse_date(fields.get("date")),
    )
