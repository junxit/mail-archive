"""An in-memory IMAP server, for the tests and the demo mailbox.

:class:`FakeImapServer` keeps folders and messages in memory, and :meth:`~FakeImapServer.connect`
opens a :class:`FakeImapSession` on it. That is an :class:`~mail_archive.core.imap.ImapSession`
which passes the same contract suite (``tests/contract/``) as the adapter for real servers.
``mail-archive --demo`` runs against it, filled with generated mail (docs/decisions.md, D12).

Mail goes in as plain data: raw bytes, plus folder, flags, INTERNALDATE and Gmail labels::

    server = FakeImapServer()
    server.add_folder("Sent", special_use="\\Sent")
    uid = server.add_message("INBOX", raw, flags={"\\Seen"}, internal_date=when)

A test can then change the mail as another client would, between a session's calls or during
one: :meth:`~FakeImapServer.add_message` delivers new mail, :meth:`~FakeImapServer.set_flags`
changes flags and MODSEQ, :meth:`~FakeImapServer.expunge` removes messages, and
:meth:`~FakeImapServer.reset_uidvalidity` renumbers a folder. :meth:`~FakeImapServer.before`
makes such a change just before a given call, and :meth:`~FakeImapServer.fail` makes a call
fail::

    server.before("fetch_headers", lambda: server.expunge("INBOX", [uid]))
    server.fail("UID FETCH", nth=2)  # the second UID FETCH drops the connection

**IDLE.** :meth:`FakeImapSession.idle` waits until another client changes the session's open
folder, as the methods above do, or until its time is up; a change made since the folder was
opened returns at once, as a real server reports it during the next command.
:meth:`FakeImapSession.abort`, from any thread, drops the connection and wakes the wait.

Every call is recorded in :attr:`FakeImapServer.calls`, by session method and by the IMAP
command it sends, so a test can check what a sync cost::

    assert server.calls.count("STATUS") == 3
    assert server.calls.count("UID FETCH") == 0

**Gmail mode.** ``FakeImapServer(gmail=True)`` lays folders out as Gmail does and models its
labels. Each message is stored once, in All Mail, Trash or Spam, and each label it carries is a
folder that shows it under that folder's own UID. Sessions see ``X-GM-MSGID``, ``X-GM-THRID``
and ``X-GM-LABELS``.

**Capabilities.** ``FakeImapServer(without={"CONDSTORE"})`` is a server without CONDSTORE, and
the same works for MOVE, UIDPLUS and the rest of :data:`CAPABILITIES`.
``FakeImapServer(silent_fetch=False)`` keeps CONDSTORE but answers a ``.SILENT`` store with no
untagged ``FETCH``, as RFC 7162 allows (#203) and Gmail does, for stores of labels and of flags
alike (the owner's check, #311).

**Two Message-ID fields.** RFC 5322 allows one, but nothing stops a sender writing two, and
servers differ on which one ``ENVELOPE`` reports. This one's reports the first, and
``FakeImapServer(envelope_message_id="last")`` the last, as Dovecot's does. Header rows and
identity rows take the first either way, as they read it from the header section, so a test
can show that a message's identity doesn't depend on the server's choice.

Sessions on one server may run in different threads, as the TUI's connections per account
do (D6). Each session is used by one thread at a time, as a real connection is.
"""

import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from email import message_from_bytes, policy
from email.message import Message
from email.utils import collapse_rfc2231_value, getaddresses
from types import TracebackType
from typing import Literal, NamedTuple, Self

from mail_archive.core.imap import (
    HEADER_FIELDS,
    NO_UID_EXPUNGE,
    NO_UIDPLUS,
    ImapCommandError,
    ImapConnectionError,
    ImapError,
    check_appended,
    check_flag,
    check_label,
    decode_bytes,
    decode_text,
    first_message_id,
    iter_header_fields,
    message_id_fields,
    parse_date,
    threading_fields,
    unfold,
)
from mail_archive.core.models import (
    SPECIAL_USE,
    Address,
    AppendResult,
    BodyPart,
    CopiedUids,
    Envelope,
    FlagRow,
    FolderInfo,
    FolderStatus,
    HeaderRow,
    IdentityRow,
    MoveResult,
    RawMessage,
    SelectInfo,
    StoreResult,
    normalize_flags,
)

#: What a plain server announces, much like Dovecot: CONDSTORE, IDLE, MOVE, UIDPLUS and
#: SPECIAL-USE.
CAPABILITIES = frozenset(
    {
        "IMAP4REV1",
        "CHILDREN",
        "CONDSTORE",
        "ENABLE",
        "ID",
        "IDLE",
        "MOVE",
        "NAMESPACE",
        "SPECIAL-USE",
        "UIDPLUS",
    }
)

#: What a Gmail server announces: the same, plus Gmail's extensions.
GMAIL_CAPABILITIES = CAPABILITIES | {"X-GM-EXT-1"}

#: The session methods that :class:`CallLog` and the scripting methods match by name. The last
#: six are a writable session's (#9, #14).
METHODS = frozenset(
    {
        "capabilities",
        "list_folders",
        "status",
        "examine",
        "search_all_uids",
        "search_uids",
        "fetch_headers",
        "fetch_identities",
        "fetch_flags",
        "fetch_changed_since",
        "fetch_messages",
        "idle",
        "abort",
        "logout",
        "select",
        "store_flags",
        "store_labels",
        "move",
        "expunge",
        "append",
    }
)

#: The IMAP commands those methods send, which :class:`CallLog` and the scripting methods also
#: match. ``capabilities``, ``abort`` and ``why_no_move`` send none, and neither does a fetch of
#: no UIDs or a store of no flags. A plain ``EXPUNGE``, which no session sends, is not among
#: them, so ``calls.count("EXPUNGE")`` raises rather than quietly read 0.
COMMANDS = frozenset(
    {
        "LIST",
        "STATUS",
        "EXAMINE",
        "UID SEARCH",
        "UID FETCH",
        "IDLE",
        "LOGOUT",
        "SELECT",
        "UID STORE",
        "UID MOVE",
        "UID COPY",
        "UID EXPUNGE",
        "APPEND",
    }
)

# How long an IDLE waits, at most, between asking whether to end early: less than
# IDLE_CHECK_SECONDS, so that tests that interrupt one don't wait a second.
_IDLE_WAIT = 0.02

# Gmail's folders: name, attribute, and the label that puts a message in the folder. The
# Starred folder holds flagged messages instead, and All Mail, Spam and Trash are where a
# message lives rather than labels.
_GMAIL_FOLDERS = (
    ("INBOX", None, "\\Inbox"),
    ("[Gmail]", "\\Noselect", None),
    ("[Gmail]/All Mail", "\\All", None),
    ("[Gmail]/Drafts", "\\Drafts", "\\Draft"),
    ("[Gmail]/Important", "\\Important", "\\Important"),
    ("[Gmail]/Sent Mail", "\\Sent", "\\Sent"),
    ("[Gmail]/Spam", "\\Junk", None),
    ("[Gmail]/Starred", "\\Flagged", None),
    ("[Gmail]/Trash", "\\Trash", None),
)
_GMAIL_SYSTEM_LABELS = {
    label.lower(): label for label in ("\\Draft", "\\Important", "\\Inbox", "\\Sent", "\\Starred")
}

_FIRST_UIDVALIDITY = 1_700_000_001
_FIRST_GM_MSGID = 1_800_000_000_000_000_001

_ENVELOPE_FIELDS = frozenset(
    {
        "date",
        "subject",
        "from",
        "sender",
        "reply-to",
        "to",
        "cc",
        "bcc",
        "in-reply-to",
        "message-id",
    }
)
_EXTRA_FIELDS = frozenset(name.lower() for name in HEADER_FIELDS)


@dataclass(frozen=True, slots=True)
class FakeMessage:
    """One message to load into a :class:`FakeImapServer`, as plain data.

    Attributes:
        raw: The message's bytes, with CRLF line endings.
        folder: The folder to deliver it to. In Gmail mode, INBOX or a label's folder adds that
            label, and the Trash and Spam folders put the message there instead of All Mail.
        flags: Its flags, such as ``\\Seen``.
        internal_date: INTERNALDATE, with a time zone; None means now.
        labels: Gmail labels, such as ``\\Inbox`` or ``Receipts``. Gmail mode only.
        gm_msgid: Gmail's X-GM-MSGID; None picks the next free one. Gmail mode only.
        gm_thrid: Gmail's X-GM-THRID; None uses the X-GM-MSGID. Gmail mode only.
    """

    raw: bytes
    folder: str
    flags: frozenset[str] = frozenset()
    internal_date: datetime | None = None
    labels: frozenset[str] = frozenset()
    gm_msgid: int | None = None
    gm_thrid: int | None = None


@dataclass(frozen=True, slots=True)
class Call:
    """One call that a session made.

    Attributes:
        session: The :attr:`FakeImapSession.number` of the session that made it.
        method: The session method, such as ``"fetch_headers"``.
        command: The IMAP command it sends, such as ``"UID FETCH"``, or None when it sends
            nothing.
        folder: The folder it named, or for search and fetch calls the open folder. None when
            there is none.
        uids: The UIDs a fetch asked for, ascending, without repeats.
        modseq: The mod-sequence that :meth:`FakeImapSession.fetch_changed_since` was given.
    """

    session: int
    method: str
    command: str | None
    folder: str | None = None
    uids: tuple[int, ...] = ()
    modseq: int | None = None


def _canonical(folder: str) -> str:
    """Spell a folder name the way the server stores it: ``INBOX`` ignores case.

    Args:
        folder: The name as given.

    Returns:
        The name, with any spelling of ``INBOX`` as ``"INBOX"``.
    """
    return "INBOX" if folder.upper() == "INBOX" else folder


def _check_call_name(name: str) -> None:
    """Reject a name that is neither a session method nor an IMAP command.

    Without this check, ``calls.count("FETCH")`` would quietly be 0, because the command is
    ``UID FETCH``.

    Args:
        name: A method name, such as ``"fetch_headers"``, or a command, such as ``"UID FETCH"``.

    Raises:
        ValueError: If the name is neither.
    """
    if name not in METHODS and name not in COMMANDS:
        raise ValueError(
            f"unknown call {name!r}: name a session method, such as 'fetch_headers', or an "
            f"IMAP command: {', '.join(sorted(COMMANDS))}"
        )


class CallLog:
    """Every call that sessions on one :class:`FakeImapServer` have made, oldest first.

    Calls are matched by session method (lowercase, such as ``"fetch_headers"``) or by IMAP
    command (uppercase, such as ``"UID FETCH"``). Calls on a closed session are not recorded,
    since a real one would send nothing.
    """

    def __init__(self) -> None:
        """Start an empty log."""
        self._calls: list[Call] = []
        self._lock = threading.Lock()

    def __len__(self) -> int:
        """Count every recorded call.

        Returns:
            The number of calls.
        """
        with self._lock:
            return len(self._calls)

    def __iter__(self) -> Iterator[Call]:
        """Iterate over the calls recorded so far.

        Returns:
            An iterator over a snapshot of the calls, oldest first.
        """
        with self._lock:
            return iter(list(self._calls))

    def __getitem__(self, index: int) -> Call:
        """Get one call by position.

        Args:
            index: Its position; negative counts from the newest.

        Returns:
            The call.
        """
        with self._lock:
            return self._calls[index]

    def clear(self) -> None:
        """Forget every call, for example between two syncs."""
        with self._lock:
            self._calls.clear()

    def matching(
        self, name: str | None = None, *, folder: str | None = None, session: int | None = None
    ) -> list[Call]:
        """List the calls that match.

        Args:
            name: A session method or an IMAP command; None matches every call.
            folder: Only calls on this folder.
            session: Only calls by the session with this number.

        Returns:
            The matching calls, oldest first.

        Raises:
            ValueError: If ``name`` is neither a session method nor an IMAP command.
        """
        if name is not None:
            _check_call_name(name)
        if folder is not None:
            folder = _canonical(folder)
        with self._lock:
            calls = list(self._calls)
        return [
            call
            for call in calls
            if (name is None or name in (call.method, call.command))
            and (folder is None or call.folder == folder)
            and (session is None or call.session == session)
        ]

    def count(
        self, name: str | None = None, *, folder: str | None = None, session: int | None = None
    ) -> int:
        """Count the calls that match, as :meth:`matching` finds them.

        Args:
            name: A session method or an IMAP command; None matches every call.
            folder: Only calls on this folder.
            session: Only calls by the session with this number.

        Returns:
            How many calls match.

        Raises:
            ValueError: If ``name`` is neither a session method nor an IMAP command.
        """
        return len(self.matching(name, folder=folder, session=session))

    def _append(self, call: Call) -> None:
        """Record a call.

        Args:
            call: The call.
        """
        with self._lock:
            self._calls.append(call)


class _Parsed(NamedTuple):
    """What a server works out from a message's bytes, once."""

    envelope: Envelope
    body: BodyPart
    fields: dict[str, str]


class _Message:
    """A stored message. In Gmail mode, one object appears in several folders."""

    __slots__ = (
        "_parsed",
        "flags",
        "gm_msgid",
        "gm_thrid",
        "internal_date",
        "labels",
        "location",
        "modseq",
        "raw",
        "uids",
    )

    def __init__(
        self,
        raw: bytes,
        internal_date: datetime,
        flags: frozenset[str],
        *,
        labels: frozenset[str] = frozenset(),
        gm_msgid: int | None = None,
        gm_thrid: int | None = None,
        location: str = "all",
    ) -> None:
        """Store a message.

        Args:
            raw: Its bytes.
            internal_date: Its INTERNALDATE.
            flags: Its flags, already normalized.
            labels: Its Gmail labels.
            gm_msgid: Its X-GM-MSGID, in Gmail mode.
            gm_thrid: Its X-GM-THRID, in Gmail mode.
            location: In Gmail mode, where it lives: ``"all"``, ``"trash"`` or ``"spam"``.
        """
        self.raw = raw
        self.internal_date = internal_date
        self.flags = flags
        self.labels = labels
        self.gm_msgid = gm_msgid
        self.gm_thrid = gm_thrid
        self.location = location
        self.modseq = 0
        self.uids: dict[str, int] = {}
        self._parsed: _Parsed | None = None

    def parsed(self) -> _Parsed:
        """Parse the message the first time it is needed.

        Returns:
            Its envelope, body structure and extra header fields.
        """
        if self._parsed is None:
            self._parsed = _parse(self.raw)
        return self._parsed


class _Folder:
    """A folder and the messages in it, by UID in ascending order."""

    __slots__ = (
        "attributes",
        "highest_modseq",
        "label",
        "messages",
        "name",
        "uidnext",
        "uidvalidity",
    )

    def __init__(
        self,
        name: str,
        attributes: frozenset[str],
        label: str | None,
        uidvalidity: int,
        modseq: int,
    ) -> None:
        """Create an empty folder.

        Args:
            name: Its full name.
            attributes: Its name attributes, such as ``\\Sent``.
            label: In Gmail mode, the label that puts a message in it, if any.
            uidvalidity: Its UIDVALIDITY.
            modseq: Its HIGHESTMODSEQ to start with.
        """
        self.name = name
        self.attributes = attributes
        self.label = label
        self.uidvalidity = uidvalidity
        self.uidnext = 1
        self.highest_modseq = modseq
        self.messages: dict[int, _Message] = {}

    @property
    def selectable(self) -> bool:
        """Whether a session can open the folder."""
        return "\\Noselect" not in self.attributes


@dataclass(slots=True)
class _Rule:
    """A scripted action or failure, waiting for the call it targets."""

    name: str
    folder: str | None
    remaining: int
    action: Callable[[], object] | None = None
    error: Exception | None = None

    def matches(self, call: Call) -> bool:
        """Whether a call is one this rule counts.

        Args:
            call: The call.

        Returns:
            True if the call has the rule's name, and its folder if it has one.
        """
        return self.name in (call.method, call.command) and (
            self.folder is None or call.folder == self.folder
        )


def _uid_set(uids: Iterable[int]) -> tuple[int, ...]:
    """Sort UIDs and drop repeats, as the IMAP set a client would send.

    Args:
        uids: The UIDs.

    Returns:
        The UIDs, ascending, without repeats.

    Raises:
        ValueError: If a UID is below 1.
    """
    wanted = tuple(sorted(set(uids)))
    if wanted and wanted[0] < 1:
        raise ValueError(f"UIDs start at 1, not {wanted[0]}")
    return wanted


class FakeImapServer:
    """An IMAP server in memory, holding the folders and messages that tests put in it.

    The methods here act as the server itself, or as another client: they change the mail
    behind the sessions' backs. Sessions, from :meth:`connect`, only read.

    Attributes:
        calls: Every call the sessions have made.
        silent_fetch: Whether a ``.SILENT`` store draws an untagged ``FETCH`` with the MODSEQ
            of each message it changed, under CONDSTORE, as the ``silent_fetch`` argument
            says. A test may change it at any time.
    """

    def __init__(
        self,
        *,
        gmail: bool = False,
        delimiter: str = "/",
        without: Iterable[str] = (),
        envelope_message_id: Literal["first", "last"] = "first",
        silent_fetch: bool = True,
    ) -> None:
        """Start a server with only INBOX, or with Gmail's folders.

        Args:
            gmail: Behave like Gmail: its folder layout, labels and ``X-GM-*`` attributes.
            delimiter: The hierarchy delimiter. Gmail's is ``/``.
            without: Capabilities to leave out, such as ``"CONDSTORE"``. Without CONDSTORE
                there are no mod-sequences, without SPECIAL-USE no special-use attributes, and
                without CHILDREN no ``\\HasChildren`` attributes.
            envelope_message_id: Which Message-ID field ``ENVELOPE`` reports for a message
                that has more than one: the ``"first"``, or the ``"last"``, as Dovecot's does.
                Header rows and identity rows hold the first either way.
            silent_fetch: Whether a ``.SILENT`` store of flags or labels, under CONDSTORE,
                draws an untagged ``FETCH`` with the MODSEQ of each message it changed, as
                Dovecot's does and RFC 7162's Example 14 shows. False stands for a server that
                sends none, which RFC 7162 allows, since its MUST is a store with
                ``UNCHANGEDSINCE``'s (section 3.1.3): the server #203 and #311 guard against,
                which Gmail is, for stores of labels and of flags alike (the owner's check of
                2026-12-11). The store still changes the mail, and a fetch shows it.

        Raises:
            ValueError: If the delimiter isn't one character, or Gmail's; if ``without`` names
                a capability the server wouldn't have; or if ``envelope_message_id`` is neither
                ``"first"`` nor ``"last"``.
        """
        if len(delimiter) != 1:
            raise ValueError(f"the delimiter must be one character, not {delimiter!r}")
        if gmail and delimiter != "/":
            raise ValueError("Gmail's delimiter is '/'")
        if envelope_message_id not in ("first", "last"):
            raise ValueError(
                f"envelope_message_id must be 'first' or 'last', not {envelope_message_id!r}"
            )
        base = GMAIL_CAPABILITIES if gmail else CAPABILITIES
        dropped = {name.upper() for name in without}
        if unknown := dropped - base:
            raise ValueError(f"not a capability of this server: {', '.join(sorted(unknown))}")
        self._capabilities = base - dropped
        self._gmail = gmail
        self._delimiter = delimiter
        self._envelope_reports_last = envelope_message_id == "last"
        self._lock = threading.RLock()
        # Notified, under the lock, whenever mail changes or a session drops, for IDLE.
        self._changed = threading.Condition(self._lock)
        self._folders: dict[str, _Folder] = {}
        # Gmail mode: the folder for each attribute (\All, \Trash, ...) and system label.
        self._gmail_special: dict[str, str] = {}
        self._label_folders: dict[str, str] = {}
        self._by_msgid: dict[int, _Message] = {}
        self._modseq = 1
        self._next_uidvalidity = _FIRST_UIDVALIDITY
        self._next_msgid = _FIRST_GM_MSGID
        self._sessions: set[FakeImapSession] = set()
        self._session_count = 0
        self._rules: list[_Rule] = []
        self.calls = CallLog()
        self.silent_fetch = silent_fetch
        if gmail:
            for name, attribute, label in _GMAIL_FOLDERS:
                self._create_folder(name, attribute, label)
                if attribute in SPECIAL_USE:
                    self._gmail_special[attribute] = name
                if label is not None:
                    self._label_folders[label] = name
        else:
            self._create_folder("INBOX")

    # --- What the server is ------------------------------------------------------------

    @property
    def gmail(self) -> bool:
        """Whether the server behaves like Gmail."""
        return self._gmail

    @property
    def delimiter(self) -> str:
        """The hierarchy delimiter."""
        return self._delimiter

    @property
    def capabilities(self) -> frozenset[str]:
        """What the server announces to sessions."""
        return self._capabilities

    def special_folder(self, attribute: str) -> str:
        """Find the folder with a SPECIAL-USE attribute.

        Args:
            attribute: The attribute, such as ``"\\Trash"`` or ``"\\All"``.

        Returns:
            The folder's name.

        Raises:
            KeyError: If no folder has the attribute.
        """
        with self._lock:
            for folder in self._folders.values():
                if attribute in folder.attributes:
                    return folder.name
        raise KeyError(f"no folder is {attribute}")

    # --- Setting up and changing the mail ----------------------------------------------

    def add_folder(self, name: str, *, special_use: str | None = None) -> None:
        """Create a folder, and any parent folders it needs.

        In Gmail mode this creates a label, and Gmail's own folders are already there.

        Args:
            name: The folder's full name, with the server's delimiter between levels.
            special_use: A SPECIAL-USE attribute for it, such as ``"\\Sent"``.

        Raises:
            ValueError: If the folder exists, the name is invalid, or the attribute isn't a
                SPECIAL-USE one; or, in Gmail mode, if an attribute is given.
        """
        with self._lock:
            name = _canonical(name)
            if name in self._folders:
                raise ValueError(f"folder {name!r} already exists")
            if self._gmail:
                if special_use is not None:
                    raise ValueError("Gmail's special-use folders are fixed")
                self._check_label(name)
                self._create_label_folder(name)
                return
            if special_use is not None and special_use not in SPECIAL_USE:
                raise ValueError(f"not a SPECIAL-USE attribute: {special_use!r}")
            self._check_name(name)
            self._create_parents(name)
            self._create_folder(name, special_use)

    def add_message(
        self,
        folder: str,
        raw: bytes,
        *,
        flags: Iterable[str] = (),
        internal_date: datetime | None = None,
        labels: Iterable[str] = (),
        gm_msgid: int | None = None,
        gm_thrid: int | None = None,
    ) -> int:
        """Deliver a message, as new mail or another client's ``APPEND`` would.

        Args:
            folder: The folder to put it in. In Gmail mode, INBOX or a label's folder adds that
                label, the Starred folder sets ``\\Flagged``, and the Trash and Spam folders
                put the message there instead of in All Mail.
            raw: The message's bytes, with CRLF line endings.
            flags: Its flags, such as ``\\Seen``.
            internal_date: Its INTERNALDATE, with a time zone. None means now. Like a real
                server's, it keeps whole seconds.
            labels: Gmail labels, such as ``\\Inbox`` or ``Receipts``; a new label gets a
                folder. Gmail mode only.
            gm_msgid: Its X-GM-MSGID; None picks the next free one. Gmail mode only.
            gm_thrid: Its X-GM-THRID; None uses its X-GM-MSGID. Gmail mode only.

        Returns:
            Its UID in ``folder``.

        Raises:
            KeyError: If the folder doesn't exist.
            TypeError: If ``raw`` isn't bytes.
            ValueError: If the folder can't hold messages, the date has no time zone, the
                X-GM-MSGID is taken, or Gmail values are given outside Gmail mode.
        """
        if not isinstance(raw, bytes | bytearray):
            raise TypeError(f"raw must be bytes, not {type(raw).__name__}")
        when = _internal_date(internal_date)
        message_flags = normalize_flags(flags)
        labels = tuple(labels)  # An iterator would always look non-empty.
        with self._lock:
            target = self._folder(folder)
            if not target.selectable:
                raise ValueError(f"folder {target.name!r} can't hold messages")
            if not self._gmail:
                if labels or gm_msgid is not None or gm_thrid is not None:
                    raise ValueError("labels and X-GM-* ids need FakeImapServer(gmail=True)")
                message = _Message(bytes(raw), when, message_flags)
                modseq = self._bump()
                message.modseq = modseq
                return self._insert(target, message, modseq)
            if gm_msgid is not None and gm_msgid in self._by_msgid:
                raise ValueError(f"X-GM-MSGID {gm_msgid} is already taken")
            location, label, flagged = self._gmail_target(target)
            message_labels = self._gmail_labels(labels) | ({label} if label else set())
            if flagged:
                message_flags |= {"\\Flagged"}
            msgid = gm_msgid if gm_msgid is not None else self._new_msgid()
            message = _Message(
                bytes(raw),
                when,
                message_flags,
                labels=message_labels,
                gm_msgid=msgid,
                gm_thrid=gm_thrid if gm_thrid is not None else msgid,
                location=location,
            )
            self._by_msgid[msgid] = message
            self._place(message, self._bump())
            return message.uids[target.name]

    def load(self, messages: Iterable[FakeMessage]) -> None:
        """Deliver many messages, in order, as :meth:`add_message` does.

        Args:
            messages: The messages, as plain data.
        """
        for message in messages:
            self.add_message(
                message.folder,
                message.raw,
                flags=message.flags,
                internal_date=message.internal_date,
                labels=message.labels,
                gm_msgid=message.gm_msgid,
                gm_thrid=message.gm_thrid,
            )

    def set_flags(self, folder: str, uid: int, flags: Iterable[str]) -> None:
        """Replace a message's flags, as another client's ``STORE`` would.

        A change raises the message's MODSEQ; setting the flags it already has changes
        nothing. In Gmail mode, flags belong to the message in every folder it is in.

        Args:
            folder: The folder.
            uid: The message's UID there.
            flags: Its new flags.

        Raises:
            KeyError: If there is no such folder or message.
        """
        new_flags = normalize_flags(flags)
        with self._lock:
            target = self._folder(folder)
            message = self._message(target, uid)
            if new_flags == message.flags:
                return
            message.flags = new_flags
            modseq = self._bump()
            if self._gmail:
                self._place(message, modseq)
            else:
                message.modseq = target.highest_modseq = modseq

    def set_labels(self, gm_msgid: int, labels: Iterable[str]) -> None:
        """Replace a message's Gmail labels, as a change in Gmail's web interface would.

        The message leaves the folders of labels it loses and enters the folders of labels it
        gains, under new UIDs. Its MODSEQ rises. Gmail mode only.

        Args:
            gm_msgid: The message's X-GM-MSGID.
            labels: Its new labels, such as ``{"\\Inbox", "Receipts"}``.

        Raises:
            KeyError: If no message has that X-GM-MSGID.
            ValueError: Outside Gmail mode, or for a label that can't be a folder.
        """
        if not self._gmail:
            raise ValueError("labels need FakeImapServer(gmail=True)")
        with self._lock:
            message = self._by_msgid[gm_msgid]
            new_labels = self._gmail_labels(labels)
            if new_labels == message.labels:
                return
            message.labels = new_labels
            self._place(message, self._bump())

    def expunge(self, folder: str, uids: Iterable[int]) -> None:
        """Remove messages from a folder, as another client's expunge would.

        In Gmail mode this does what Gmail does with an expunge: from INBOX or a label's
        folder it removes that label, from Starred it clears ``\\Flagged``, from All Mail it
        moves the message to Trash, and from Trash or Spam it deletes the message for good.

        Args:
            folder: The folder.
            uids: The messages' UIDs there.

        Raises:
            KeyError: If there is no such folder, or a UID isn't in it.
        """
        with self._lock:
            target = self._folder(folder)
            messages = [self._message(target, uid) for uid in sorted(set(uids))]
            if not messages:
                return
            modseq = self._bump()
            special = self._gmail_special
            for message in messages:
                if not self._gmail:
                    self._remove(target, message, modseq)
                elif target.name in (special["\\Trash"], special["\\Junk"]):
                    for name in list(message.uids):
                        self._remove(self._folders[name], message, modseq)
                    del self._by_msgid[message.gm_msgid]
                else:
                    if target.name == special["\\All"]:
                        message.location = "trash"
                    elif target.name == special["\\Flagged"]:
                        message.flags -= {"\\Flagged"}
                    elif target.label is not None:
                        message.labels -= {target.label}
                    self._place(message, modseq)

    def reset_uidvalidity(self, folder: str) -> int:
        """Give a folder a new UIDVALIDITY and renumber its messages from 1.

        This is what a server does when it rebuilds a folder. Every UID a client knew for the
        folder becomes void, while the messages and their bytes stay. As Dovecot does, the
        server drops the connection of every session that has the folder open.

        Args:
            folder: The folder.

        Returns:
            The new UIDVALIDITY, which is higher than the old one.

        Raises:
            KeyError: If there is no such folder.
            ValueError: If the folder can't hold messages.
        """
        with self._lock:
            target = self._folder(folder)
            if not target.selectable:
                raise ValueError(f"folder {target.name!r} can't hold messages")
            target.uidvalidity = self._new_uidvalidity()
            messages = list(target.messages.values())
            target.messages = {}
            for uid, message in enumerate(messages, start=1):
                target.messages[uid] = message
                message.uids[target.name] = uid
            target.uidnext = len(messages) + 1
            target.highest_modseq = self._bump()
            for session in list(self._sessions):
                if session._selected == target.name:
                    session._drop()
            return target.uidvalidity

    # --- Scripting calls ---------------------------------------------------------------

    def before(
        self,
        name: str,
        action: Callable[[], object],
        *,
        folder: str | None = None,
        nth: int = 1,
    ) -> None:
        """Run an action just before a session's call is served, once.

        Use it to change the mail in the middle of a sweep: deliver new mail, expunge, change
        flags or reset UIDVALIDITY, as another client could between two commands.

        Args:
            name: A session method, such as ``"fetch_headers"``, or an IMAP command, such as
                ``"UID FETCH"``.
            action: What to run, with no arguments. It may call this server's methods.
            folder: Only count calls on this folder.
            nth: Run before the nth matching call from now on; 1 is the next.

        Raises:
            ValueError: If ``name`` is unknown or ``nth`` is below 1.
        """
        self._add_rule(_Rule(name, folder, nth, action=action))

    def fail(
        self,
        name: str,
        *,
        folder: str | None = None,
        nth: int = 1,
        error: Exception | type[Exception] | None = None,
    ) -> None:
        """Make one of a session's calls fail, once.

        The call is recorded, then raises instead of being served. An
        :class:`~mail_archive.core.imap.ImapConnectionError` (the default) also drops the
        session's connection, so every later call on it fails too. Any other error, such as
        :class:`~mail_archive.core.imap.ImapCommandError` for a ``NO`` reply, leaves the session
        usable. A failed ``examine`` leaves no folder open, as in IMAP.

        Args:
            name: A session method, such as ``"fetch_headers"``, or an IMAP command, such as
                ``"UID FETCH"``.
            folder: Only count calls on this folder.
            nth: Fail the nth matching call from now on; 1 is the next.
            error: The error to raise, or its class. By default, a dropped connection.

        Raises:
            ValueError: If ``name`` is unknown or ``nth`` is below 1.
        """
        if error is None:
            error = ImapConnectionError(f"injected failure in {name}")
        elif isinstance(error, type):
            error = error(f"injected failure in {name}")
        self._add_rule(_Rule(name, folder, nth, error=error))

    # --- Sessions ----------------------------------------------------------------------

    def connect(self) -> FakeImapSession:
        """Open a new connection, already logged in.

        Returns:
            A session that reads from this server.
        """
        return self._open(FakeImapSession)

    def connect_writable(self) -> FakeWritableImapSession:
        """Open a new connection that may also change mail: the separate factory D9 asks for.

        Sync and archive take an :class:`~mail_archive.core.imap.ImapSession`, which
        :meth:`connect` gives, so they can't reach one of these (#9).

        Returns:
            A session that reads from this server and writes to it.
        """
        return self._open(FakeWritableImapSession)

    def _open[S: FakeImapSession](self, kind: type[S]) -> S:
        """Open a session of one class, numbered after the ones before it.

        Args:
            kind: The session class.

        Returns:
            The session.
        """
        with self._lock:
            self._session_count += 1
            session = kind(self, self._session_count)
            self._sessions.add(session)
            return session

    # --- Internals: the sessions' side -------------------------------------------------

    def _serve[T](self, session: FakeImapSession, call: Call, handler: Callable[[], T]) -> T:
        """Record a call, run what is scripted for it, then serve it.

        Args:
            session: The session making the call.
            call: The call.
            handler: Works out the reply. It runs under the server's lock.

        Returns:
            The reply.

        Raises:
            ImapConnectionError: If the session's connection is gone, or drops now.
            Exception: A failure scripted with :meth:`fail`.
        """
        with self._lock:
            if session._closed:
                raise ImapConnectionError("the connection is closed")
            self.calls._append(call)
            actions, error = self._due(call)
        # Actions run outside the lock, so a scripted change can take as long as it likes.
        for action in actions:
            action()
        with self._lock:
            if session._closed:
                raise ImapConnectionError("the server closed the connection")
            if error is not None:
                if call.method == "examine":
                    session._selected = None
                if isinstance(error, ImapConnectionError) or call.method == "logout":
                    session._drop()
                raise error
            return handler()

    def _list(self) -> list[FolderInfo]:
        """List every folder, as ``LIST "" "*"`` does.

        Returns:
            The folders, in the order they were created.
        """
        children = "CHILDREN" in self._capabilities
        special_use = "SPECIAL-USE" in self._capabilities
        names = list(self._folders)
        result = []
        for folder in self._folders.values():
            attributes = set(folder.attributes)
            if not special_use:
                attributes -= set(SPECIAL_USE)
            if children:
                prefix = folder.name + self._delimiter
                has_children = any(other.startswith(prefix) for other in names)
                attributes.add("\\HasChildren" if has_children else "\\HasNoChildren")
            result.append(FolderInfo(folder.name, self._delimiter, frozenset(attributes)))
        return result

    def _status(self, folder: str) -> FolderStatus:
        """Read a folder's counters, as ``STATUS`` does.

        Args:
            folder: The folder's name.

        Returns:
            Its counters.

        Raises:
            ImapCommandError: If the folder doesn't exist or can't be opened.
        """
        target = self._selectable(folder)
        return FolderStatus(
            messages=len(target.messages),
            uidnext=target.uidnext,
            uidvalidity=target.uidvalidity,
            highest_modseq=self._modseq_if_supported(target.highest_modseq),
        )

    def _examine(self, session: FakeImapSession, folder: str) -> SelectInfo:
        """Open a folder for a session, as ``EXAMINE`` does.

        Args:
            session: The session.
            folder: The folder's name.

        Returns:
            What the server says about the folder.

        Raises:
            ImapCommandError: If the folder doesn't exist or can't be opened, in which case
                no folder is left open.
        """
        session._selected = session._writing = None
        target = self._selectable(folder)
        session._selected = target.name
        session._seen = target.highest_modseq
        return SelectInfo(
            exists=len(target.messages),
            uidvalidity=target.uidvalidity,
            uidnext=target.uidnext,
            highest_modseq=self._modseq_if_supported(target.highest_modseq),
            read_only=True,
        )

    def _idle(
        self, session: FakeImapSession, seconds: float, interrupt: Callable[[], bool] | None
    ) -> bool:
        """Wait for a change to a session's open folder, as ``IDLE`` does.

        It runs under the server's lock, which the wait lets go of.

        Args:
            session: The session.
            seconds: The most time to wait.
            interrupt: Asked whether to end the wait early.

        Returns:
            True if the folder changed since the session opened it, or last heard of a change.

        Raises:
            ImapCommandError: If no folder is open, or the server doesn't offer IDLE.
            ImapConnectionError: If the session's connection drops meanwhile.
        """
        folder = self._open_folder(session)
        if "IDLE" not in self._capabilities:
            raise ImapCommandError("BAD IDLE isn't offered")
        deadline = time.monotonic() + seconds
        while True:
            if session._closed:
                raise ImapConnectionError("the server closed the connection")
            if folder.highest_modseq != session._seen:  # Every change takes a new one.
                session._seen = folder.highest_modseq
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0 or (interrupt is not None and interrupt()):
                return False
            self._changed.wait(min(remaining, _IDLE_WAIT))

    def _search(self, session: FakeImapSession) -> list[int]:
        """List the UIDs in a session's open folder, as ``UID SEARCH ALL`` does.

        Args:
            session: The session.

        Returns:
            The UIDs, ascending.
        """
        return list(self._open_folder(session).messages)

    def _search_uids(self, session: FakeImapSession, uids: tuple[int, ...]) -> list[int]:
        """List which of some UIDs a session's open folder holds, as ``UID SEARCH UID`` does.

        Args:
            session: The session.
            uids: The UIDs, ascending, without repeats.

        Returns:
            Those it holds, ascending.
        """
        if not uids:
            return []
        messages = self._open_folder(session).messages
        return [uid for uid in uids if uid in messages]

    def _fetch_headers(self, session: FakeImapSession, uids: tuple[int, ...]) -> list[HeaderRow]:
        """Build header rows, as the ``UID FETCH`` of :meth:`FakeImapSession.fetch_headers` does.

        A row's Message-ID is the message's first Message-ID field, read from the header as
        ``BODY.PEEK[HEADER.FIELDS (... MESSAGE-ID)]`` gives it, whichever one the envelope
        reports.

        Args:
            session: The session.
            uids: The UIDs, ascending, without repeats.

        Returns:
            A row for each UID in the open folder.
        """
        if not uids:
            return []
        gmail = "X-GM-EXT-1" in self._capabilities
        rows = []
        for uid, message in self._fetched(session, uids):
            envelope, body, fields = message.parsed()
            if self._envelope_reports_last and (found := message_id_fields(message.raw)):
                envelope = replace(envelope, message_id=found[-1] or None)
            rows.append(
                HeaderRow(
                    uid=uid,
                    flags=message.flags,
                    internal_date=message.internal_date,
                    size=len(message.raw),
                    envelope=envelope,
                    body=body,
                    message_id=first_message_id(message.raw),
                    references=fields.get("references"),
                    list_unsubscribe=fields.get("list-unsubscribe"),
                    precedence=fields.get("precedence"),
                    auto_submitted=fields.get("auto-submitted"),
                    gm_msgid=message.gm_msgid if gmail else None,
                    gm_thrid=message.gm_thrid if gmail else None,
                    gm_labels=message.labels if gmail else None,
                )
            )
        return rows

    def _fetch_identities(
        self, session: FakeImapSession, uids: tuple[int, ...]
    ) -> list[IdentityRow]:
        """Build identity rows, as the ``UID FETCH`` of :meth:`FakeImapSession.fetch_identities`
        does.

        The Message-ID comes from the header alone, as ``BODY.PEEK[HEADER]`` gives it, without
        parsing the rest of the message: the first Message-ID field, as in a header row; and so
        do its In-Reply-To, References and Date, as the adapter reads them
        (:func:`~mail_archive.core.imap.threading_fields`). Both readers stop at the blank line
        that ends the header, so reading the message's bytes reads just what
        ``BODY.PEEK[HEADER]`` returns, the whole message when it has no blank line. In Gmail
        mode the X-GM-MSGID and the X-GM-THRID come along, as in a header row.

        Args:
            session: The session.
            uids: The UIDs, ascending, without repeats.

        Returns:
            A row for each UID in the open folder.
        """
        if not uids:
            return []
        gmail = "X-GM-EXT-1" in self._capabilities
        rows = []
        for uid, message in self._fetched(session, uids):
            threading = threading_fields(message.raw)
            rows.append(
                IdentityRow(
                    uid=uid,
                    size=len(message.raw),
                    message_id=first_message_id(message.raw),
                    gm_msgid=message.gm_msgid if gmail else None,
                    gm_thrid=message.gm_thrid if gmail else None,
                    in_reply_to=threading.in_reply_to,
                    references=threading.references,
                    date=threading.date,
                )
            )
        return rows

    def _fetch_flags(self, session: FakeImapSession, uids: tuple[int, ...]) -> list[FlagRow]:
        """Build flag rows, as ``UID FETCH (FLAGS)`` does.

        Args:
            session: The session.
            uids: The UIDs, ascending, without repeats.

        Returns:
            A row for each UID in the open folder.
        """
        if not uids:
            return []
        return [self._flag_row(uid, message) for uid, message in self._fetched(session, uids)]

    def _fetch_changed_since(self, session: FakeImapSession, modseq: int) -> list[FlagRow]:
        """Build flag rows for what changed, as ``CHANGEDSINCE`` does.

        Args:
            session: The session.
            modseq: The mod-sequence to compare with.

        Returns:
            A row for each message in the open folder whose MODSEQ is greater.

        Raises:
            ImapCommandError: Without CONDSTORE, or if no folder is open.
        """
        if "CONDSTORE" not in self._capabilities:
            raise ImapCommandError("BAD CHANGEDSINCE needs CONDSTORE, which this server lacks")
        folder = self._open_folder(session)
        return [
            self._flag_row(uid, message)
            for uid, message in folder.messages.items()
            if message.modseq > modseq
        ]

    def _fetch_messages(self, session: FakeImapSession, uids: tuple[int, ...]) -> list[RawMessage]:
        """Return whole messages, as ``UID FETCH (FLAGS RFC822.SIZE BODY.PEEK[])`` does.

        Args:
            session: The session.
            uids: The UIDs, ascending, without repeats.

        Returns:
            A message for each UID in the open folder.
        """
        if not uids:
            return []
        return [
            RawMessage(uid=uid, flags=message.flags, size=len(message.raw), data=message.raw)
            for uid, message in self._fetched(session, uids)
        ]

    # --- Internals: the writable sessions' side (#9) ------------------------------------

    def _select(self, session: FakeImapSession, folder: str) -> SelectInfo:
        """Open a folder read-write for a session, as ``SELECT`` does.

        Args:
            session: The session.
            folder: The folder's name.

        Returns:
            What the server says about the folder, with ``read_only`` False.

        Raises:
            ImapCommandError: If the folder doesn't exist or can't be opened, in which case
                no folder is left open.
        """
        info = self._examine(session, folder)
        session._writing = session._selected
        return replace(info, read_only=False)

    def _store(
        self,
        session: FakeImapSession,
        uids: tuple[int, ...],
        values: frozenset[str],
        *,
        labels: bool,
        add: bool,
    ) -> StoreResult:
        """Add or take away flags or Gmail labels, as ``UID STORE ±FLAGS.SILENT`` does.

        Args:
            session: The session.
            uids: The UIDs, ascending, without repeats.
            values: The flags, or the labels.
            labels: Whether ``values`` are labels rather than flags.
            add: True to add them.

        Returns:
            The new MODSEQ of each message it changed, as a server with CONDSTORE reports it
            even with ``.SILENT``. A message it had nothing to change on keeps its
            mod-sequence and is reported with none, as RFC 7162 section 3.1.11 says a server
            should and Dovecot does (the contract suite checks both), so a store's reply names
            just the messages it changed. With :attr:`silent_fetch` False it reports none at
            all, though it changes the mail all the same (#203).

        Raises:
            ImapCommandError: If no folder is open for writing.
        """
        folder = self._writable_folder(session)
        if labels:
            # As Gmail does: a label it doesn't have yet becomes one, with a folder of its own,
            # and a system label is spelled as Gmail spells it.
            values = self._gmail_labels(values)
        modseqs: dict[int, int] = {}
        for uid in uids:
            message = folder.messages.get(uid)
            if message is None:
                continue  # A UID the folder doesn't hold: a store says nothing about it.
            own = message.labels if labels else message.flags
            wanted = (own | values) if add else (own - values)
            if wanted == own:
                continue  # Nothing to change: no new mod-sequence, so nothing to report.
            modseq = self._bump()
            if labels:
                message.labels = wanted
            else:
                message.flags = normalize_flags(wanted)
            if self._gmail:
                self._place(message, modseq)
            else:
                message.modseq = folder.highest_modseq = modseq
            if (reported := self._modseq_if_supported(modseq)) is not None:
                modseqs[uid] = reported
        return StoreResult(modseqs if self.silent_fetch else {})

    def _move(
        self, session: FakeImapSession, uids: tuple[int, ...], folder: str
    ) -> CopiedUids | None:
        """Move messages out of the open folder, as ``UID MOVE`` does.

        In Gmail mode it does what Gmail does: the target decides where the message lives, so
        a move to Trash or Spam puts it there, a move to All Mail takes it out of either, and a
        move to a label's folder gives it that label. The source folder's label, if it has one,
        is taken away.

        Args:
            session: The session.
            uids: The UIDs, ascending, without repeats.
            folder: Where to move them.

        Returns:
            The ``COPYUID``: where each message went, or None without UIDPLUS.

        Raises:
            ImapCommandError: If no folder is open for writing, or the target can't hold mail.
        """
        source = self._writable_folder(session)
        target = self._selectable(folder)
        mapped: dict[int, int] = {}
        for uid in uids:
            message = source.messages.get(uid)
            if message is None:
                continue
            modseq = self._bump()
            if not self._gmail:
                self._remove(source, message, modseq)
                message.modseq = modseq
                mapped[uid] = self._insert(target, message, modseq)
                continue
            location, label, flagged = self._gmail_target(target)
            message.location = location
            if source.label is not None:
                message.labels -= {source.label}
            if label is not None:
                message.labels |= {label}
            if flagged:
                message.flags |= {"\\Flagged"}
            self._place(message, modseq)
            if target.name in message.uids:
                mapped[uid] = message.uids[target.name]
        if "UIDPLUS" not in self._capabilities or not mapped:
            return None
        return CopiedUids(target.uidvalidity, mapped)

    def _copy(
        self, session: FakeImapSession, uids: tuple[int, ...], folder: str
    ) -> CopiedUids | None:
        """Copy messages into another folder, leaving the originals, as ``UID COPY`` does.

        It is the first step of the fallback for a server without MOVE. Off Gmail the copy is
        a second message with the same bytes; in Gmail mode, where one message appears in the
        folders its labels name, the target's label is added instead, as Gmail does.

        Args:
            session: The session.
            uids: The UIDs, ascending, without repeats.
            folder: Where to copy them.

        Returns:
            The ``COPYUID``, or None without UIDPLUS.

        Raises:
            ImapCommandError: If no folder is open for writing, or the target can't hold mail.
        """
        source = self._writable_folder(session)
        target = self._selectable(folder)
        mapped: dict[int, int] = {}
        for uid in uids:
            message = source.messages.get(uid)
            if message is None:
                continue
            modseq = self._bump()
            if not self._gmail:
                copy = _Message(message.raw, message.internal_date, message.flags)
                copy.modseq = modseq
                mapped[uid] = self._insert(target, copy, modseq)
                continue
            location, label, flagged = self._gmail_target(target)
            message.location = location
            if label is not None:
                message.labels |= {label}
            if flagged:
                message.flags |= {"\\Flagged"}
            self._place(message, modseq)
            if target.name in message.uids:
                mapped[uid] = message.uids[target.name]
        if "UIDPLUS" not in self._capabilities or not mapped:
            return None
        return CopiedUids(target.uidvalidity, mapped)

    def _uid_expunge(self, session: FakeImapSession, uids: tuple[int, ...]) -> None:
        """Remove the messages among some UIDs that are flagged ``\\Deleted``, as
        ``UID EXPUNGE`` does: never any other message (RFC 4315, D9, invariant 2).

        Args:
            session: The session.
            uids: The UIDs, ascending, without repeats.

        Raises:
            ImapCommandError: Without UIDPLUS, or if no folder is open for writing.
        """
        if "UIDPLUS" not in self._capabilities:
            raise ImapCommandError("BAD UID EXPUNGE needs UIDPLUS, which this server lacks")
        folder = self._writable_folder(session)
        gone = [
            uid
            for uid in uids
            if uid in folder.messages and "\\Deleted" in folder.messages[uid].flags
        ]
        if gone:
            self.expunge(folder.name, gone)

    def _append(
        self,
        folder: str,
        raw: bytes,
        flags: frozenset[str],
        internal_date: datetime | None,
    ) -> AppendResult:
        """Add a message to a folder, as ``APPEND`` does.

        Args:
            folder: The folder.
            raw: The message's bytes.
            flags: Its flags.
            internal_date: Its INTERNALDATE, or None for now.

        Returns:
            The ``APPENDUID``, or an empty result without UIDPLUS.

        Raises:
            ImapCommandError: If the folder doesn't exist or can't hold mail.
        """
        target = self._selectable(folder)
        uid = self.add_message(target.name, raw, flags=flags, internal_date=internal_date)
        if "UIDPLUS" not in self._capabilities:
            return AppendResult()
        return AppendResult(target.uidvalidity, uid)

    def _writable_folder(self, session: FakeImapSession) -> _Folder:
        """Find the folder a session opened read-write.

        Args:
            session: The session.

        Returns:
            The folder.

        Raises:
            ImapCommandError: If no folder is open for writing.
        """
        if session._writing is None or session._writing != session._selected:
            raise ImapCommandError("BAD No mailbox selected for writing")
        return self._folders[session._writing]

    def _flag_row(self, uid: int, message: _Message) -> FlagRow:
        """Build one flag row.

        Args:
            uid: The message's UID in the open folder.
            message: The message.

        Returns:
            Its flags, with MODSEQ and labels where the server has them.
        """
        return FlagRow(
            uid=uid,
            flags=message.flags,
            modseq=self._modseq_if_supported(message.modseq),
            gm_labels=message.labels if "X-GM-EXT-1" in self._capabilities else None,
        )

    def _fetched(
        self, session: FakeImapSession, uids: tuple[int, ...]
    ) -> list[tuple[int, _Message]]:
        """Find the messages a fetch asks for.

        Args:
            session: The session.
            uids: The UIDs, ascending.

        Returns:
            ``(uid, message)`` for each UID in the open folder, ascending.

        Raises:
            ImapCommandError: If no folder is open.
        """
        messages = self._open_folder(session).messages
        return [(uid, messages[uid]) for uid in uids if uid in messages]

    def _open_folder(self, session: FakeImapSession) -> _Folder:
        """Find a session's open folder.

        Args:
            session: The session.

        Returns:
            The folder.

        Raises:
            ImapCommandError: If no folder is open.
        """
        if session._selected is None:
            raise ImapCommandError("BAD No mailbox selected")
        return self._folders[session._selected]

    def _selectable(self, folder: str) -> _Folder:
        """Find a folder that a session names.

        Args:
            folder: Its name.

        Returns:
            The folder.

        Raises:
            ImapCommandError: If it doesn't exist or can't be opened.
        """
        target = self._folders.get(_canonical(folder))
        if target is None:
            raise ImapCommandError(f"NO Mailbox doesn't exist: {folder}")
        if not target.selectable:
            raise ImapCommandError(f"NO Mailbox isn't selectable: {folder}")
        return target

    def _modseq_if_supported(self, modseq: int) -> int | None:
        """Hide mod-sequences from sessions on a server without CONDSTORE.

        Args:
            modseq: The mod-sequence.

        Returns:
            ``modseq``, or None without CONDSTORE.
        """
        return modseq if "CONDSTORE" in self._capabilities else None

    def _due(self, call: Call) -> tuple[list[Callable[[], object]], Exception | None]:
        """Count a call against the scripted rules, and take the ones it sets off.

        Args:
            call: The call.

        Returns:
            The actions to run before it, and the first error it should raise, if any.
        """
        actions: list[Callable[[], object]] = []
        error: Exception | None = None
        for rule in list(self._rules):
            if not rule.matches(call):
                continue
            rule.remaining -= 1
            if rule.remaining:
                continue
            self._rules.remove(rule)
            if rule.action is not None:
                actions.append(rule.action)
            if rule.error is not None and error is None:
                error = rule.error
        return actions, error

    # --- Internals: the server's side --------------------------------------------------

    def _add_rule(self, rule: _Rule) -> None:
        """Check a rule and keep it.

        Args:
            rule: The rule.

        Raises:
            ValueError: If its name is unknown or its count is below 1.
        """
        _check_call_name(rule.name)
        if rule.remaining < 1:
            raise ValueError(f"nth counts from 1, not {rule.remaining}")
        if rule.folder is not None:
            rule.folder = _canonical(rule.folder)
        with self._lock:
            self._rules.append(rule)

    def _bump(self) -> int:
        """Take the next mod-sequence.

        Returns:
            A mod-sequence higher than any before it.
        """
        self._modseq += 1
        self._changed.notify_all()  # A change is coming, which IDLE sees once it is made.
        return self._modseq

    def _new_uidvalidity(self) -> int:
        """Take the next UIDVALIDITY.

        Returns:
            A UIDVALIDITY higher than any before it.
        """
        value = self._next_uidvalidity
        self._next_uidvalidity += 1
        return value

    def _new_msgid(self) -> int:
        """Take the next free X-GM-MSGID.

        Returns:
            An X-GM-MSGID that no message has.
        """
        while self._next_msgid in self._by_msgid:
            self._next_msgid += 1
        msgid = self._next_msgid
        self._next_msgid += 1
        return msgid

    def _folder(self, name: str) -> _Folder:
        """Find a folder that a test names.

        Args:
            name: Its name.

        Returns:
            The folder.

        Raises:
            KeyError: If it doesn't exist.
        """
        target = self._folders.get(_canonical(name))
        if target is None:
            raise KeyError(f"no folder named {name!r}")
        return target

    def _message(self, folder: _Folder, uid: int) -> _Message:
        """Find a message that a test names.

        Args:
            folder: Its folder.
            uid: Its UID there.

        Returns:
            The message.

        Raises:
            KeyError: If the folder has no such UID.
        """
        message = folder.messages.get(uid)
        if message is None:
            raise KeyError(f"no UID {uid} in {folder.name!r}")
        return message

    def _check_name(self, name: str) -> None:
        """Reject a folder name that a real server would.

        Args:
            name: The full name.

        Raises:
            ValueError: If a level is empty, or the name has a ``LIST`` wildcard.
        """
        if any(not level for level in name.split(self._delimiter)):
            raise ValueError(f"folder name {name!r} has an empty level")
        if "*" in name or "%" in name:
            raise ValueError(f"folder name {name!r} has a LIST wildcard")

    def _create_folder(
        self, name: str, attribute: str | None = None, label: str | None = None
    ) -> _Folder:
        """Create one folder, with no parents.

        Args:
            name: Its full name.
            attribute: An attribute, such as ``\\Sent`` or ``\\Noselect``.
            label: In Gmail mode, the label that puts a message in it.

        Returns:
            The new folder.
        """
        attributes = frozenset({attribute}) if attribute else frozenset()
        folder = _Folder(name, attributes, label, self._new_uidvalidity(), self._modseq)
        self._folders[name] = folder
        return folder

    def _create_parents(self, name: str) -> None:
        """Create the missing parents of a folder, as servers do.

        In Gmail mode, each parent is a label too.

        Args:
            name: The folder's full name.
        """
        levels = name.split(self._delimiter)
        for depth in range(1, len(levels)):
            parent = _canonical(self._delimiter.join(levels[:depth]))
            if parent not in self._folders:
                self._create_folder(parent, label=parent if self._gmail else None)

    def _check_label(self, label: str) -> None:
        """Reject a user's Gmail label that can't be a folder.

        Args:
            label: The label.

        Raises:
            ValueError: If it is inside Gmail's own folders, or isn't a valid folder name.
        """
        if label.startswith("[Gmail]"):
            raise ValueError(f"label {label!r} is inside Gmail's own folders")
        self._check_name(label)

    def _create_label_folder(self, label: str) -> None:
        """Give a user's Gmail label a folder, and parents, unless it has one.

        Args:
            label: The label, already checked.
        """
        if label not in self._folders:
            self._create_parents(label)
            self._create_folder(label, label=label)

    def _gmail_labels(self, labels: Iterable[str]) -> frozenset[str]:
        """Spell Gmail labels canonically, and give new ones folders.

        Every label is checked before any folder is created, and folders are created in name
        order, so the same labels always give the same folders.

        Args:
            labels: The labels as given.

        Returns:
            The labels, with system labels such as ``\\Inbox`` spelled as Gmail does.

        Raises:
            ValueError: If a label can't be a folder.
        """
        result = set()
        for label in labels:
            if label.upper() == "INBOX":
                label = "\\Inbox"
            if label.startswith("\\"):
                result.add(_GMAIL_SYSTEM_LABELS.get(label.lower(), label))
            else:
                self._check_label(label)
                result.add(label)
        for label in sorted(result):
            if not label.startswith("\\"):
                self._create_label_folder(label)
        return frozenset(result)

    def _gmail_target(self, folder: _Folder) -> tuple[str, str | None, bool]:
        """Work out what delivering to a Gmail folder means.

        Args:
            folder: The folder.

        Returns:
            Where the message lives (``"all"``, ``"trash"`` or ``"spam"``), the label it gets,
            and whether it gets ``\\Flagged``.
        """
        if folder.name == self._gmail_special["\\Trash"]:
            return "trash", None, False
        if folder.name == self._gmail_special["\\Junk"]:
            return "spam", None, False
        if folder.name == self._gmail_special["\\Flagged"]:
            return "all", None, True
        return "all", folder.label, False

    def _gmail_folders_of(self, message: _Message) -> set[str]:
        """Work out which folders show a Gmail message.

        Args:
            message: The message.

        Returns:
            The folders' names.
        """
        special = self._gmail_special
        if message.location == "trash":
            return {special["\\Trash"]}
        if message.location == "spam":
            return {special["\\Junk"]}
        names = {special["\\All"]}
        if "\\Flagged" in message.flags:
            names.add(special["\\Flagged"])
        for label in message.labels:
            if label.startswith("\\"):
                if label in self._label_folders:
                    names.add(self._label_folders[label])
            else:
                names.add(label)
        return names

    def _place(self, message: _Message, modseq: int) -> None:
        """Put a changed Gmail message in the folders that should show it, and only those.

        It leaves folders that no longer show it, enters new ones under new UIDs, and takes
        the new mod-sequence in every folder that still has it.

        Args:
            message: The message.
            modseq: The mod-sequence of the change.
        """
        wanted = self._gmail_folders_of(message)
        for name in [name for name in message.uids if name not in wanted]:
            self._remove(self._folders[name], message, modseq)
        for name in sorted(wanted - message.uids.keys()):
            self._insert(self._folders[name], message, modseq)
        for name in message.uids:
            self._folders[name].highest_modseq = modseq
        message.modseq = modseq

    def _insert(self, folder: _Folder, message: _Message, modseq: int) -> int:
        """Give a message the next UID in a folder.

        Args:
            folder: The folder.
            message: The message.
            modseq: The mod-sequence of the change.

        Returns:
            The message's UID in the folder.
        """
        uid = folder.uidnext
        folder.uidnext += 1
        folder.messages[uid] = message
        folder.highest_modseq = modseq
        message.uids[folder.name] = uid
        return uid

    def _remove(self, folder: _Folder, message: _Message, modseq: int) -> None:
        """Take a message out of a folder.

        Args:
            folder: The folder.
            message: The message.
            modseq: The mod-sequence of the change.
        """
        del folder.messages[message.uids.pop(folder.name)]
        folder.highest_modseq = modseq


class FakeImapSession:
    """One connection to a :class:`FakeImapServer`; open one with
    :meth:`FakeImapServer.connect`.

    It implements :class:`~mail_archive.core.imap.ImapSession`, which documents each method.
    It has no command that changes mail.

    Attributes:
        number: The session's number on its server, counting from 1, as
            :attr:`Call.session` records it.
    """

    def __init__(self, server: FakeImapServer, number: int) -> None:
        """Attach a session to its server. Use :meth:`FakeImapServer.connect` instead.

        Args:
            server: The server.
            number: The session's number there.
        """
        self._server = server
        self.number = number
        self._selected: str | None = None
        self._writing: str | None = None  # The folder a writable session opened read-write.
        self._seen: int | None = None  # The open folder's mod-sequence, when it last heard.
        self._closed = False

    def capabilities(self) -> frozenset[str]:
        """Return what the server announced after login, sending nothing.

        Returns:
            Capability names in uppercase.
        """
        call = Call(self.number, "capabilities", None)
        return self._server._serve(self, call, lambda: self._server.capabilities)

    def list_folders(self) -> list[FolderInfo]:
        """List every folder, with ``LIST``.

        Returns:
            The folders.
        """
        call = Call(self.number, "list_folders", "LIST")
        return self._server._serve(self, call, self._server._list)

    def status(self, folder: str) -> FolderStatus:
        """Read a folder's counters, with ``STATUS``.

        Args:
            folder: The folder's name.

        Returns:
            The counters.
        """
        call = Call(self.number, "status", "STATUS", _canonical(folder))
        return self._server._serve(self, call, lambda: self._server._status(folder))

    def examine(self, folder: str) -> SelectInfo:
        """Open a folder read-only, with ``EXAMINE``.

        Args:
            folder: The folder's name.

        Returns:
            What the server said about it.
        """
        call = Call(self.number, "examine", "EXAMINE", _canonical(folder))
        return self._server._serve(self, call, lambda: self._server._examine(self, folder))

    def search_all_uids(self) -> list[int]:
        """List every UID in the open folder, with ``UID SEARCH ALL``.

        Returns:
            The UIDs, ascending.
        """
        call = Call(self.number, "search_all_uids", "UID SEARCH", self._selected)
        return self._server._serve(self, call, lambda: self._server._search(self))

    def search_uids(self, uids: Iterable[int]) -> list[int]:
        """Say which of some UIDs the open folder holds, with ``UID SEARCH UID <set>``.

        Args:
            uids: The UIDs.

        Returns:
            Those the folder holds, ascending.
        """
        wanted = _uid_set(uids)
        command = "UID SEARCH" if wanted else None
        call = Call(self.number, "search_uids", command, self._selected, wanted)
        return self._server._serve(self, call, lambda: self._server._search_uids(self, wanted))

    def fetch_headers(self, uids: Iterable[int]) -> list[HeaderRow]:
        """Fetch what sync caches about some messages.

        Args:
            uids: The UIDs.

        Returns:
            One row per message found, ascending by UID.
        """
        wanted = _uid_set(uids)
        call = self._fetch_call("fetch_headers", wanted)
        return self._server._serve(self, call, lambda: self._server._fetch_headers(self, wanted))

    def fetch_identities(self, uids: Iterable[int]) -> list[IdentityRow]:
        """Fetch only what identifies some messages: the minimal fetch.

        Args:
            uids: The UIDs.

        Returns:
            One row per message found, ascending by UID.
        """
        wanted = _uid_set(uids)
        call = self._fetch_call("fetch_identities", wanted)
        return self._server._serve(self, call, lambda: self._server._fetch_identities(self, wanted))

    def fetch_flags(self, uids: Iterable[int]) -> list[FlagRow]:
        """Fetch some messages' flags.

        Args:
            uids: The UIDs.

        Returns:
            One row per message found, ascending by UID.
        """
        wanted = _uid_set(uids)
        call = self._fetch_call("fetch_flags", wanted)
        return self._server._serve(self, call, lambda: self._server._fetch_flags(self, wanted))

    def fetch_changed_since(self, modseq: int) -> list[FlagRow]:
        """Fetch the flags of messages that changed after a mod-sequence.

        Args:
            modseq: The mod-sequence; 0 or more.

        Returns:
            One row per changed message, ascending by UID.

        Raises:
            ValueError: If ``modseq`` is negative.
        """
        if modseq < 0:
            raise ValueError(f"a mod-sequence can't be negative: {modseq}")
        call = Call(self.number, "fetch_changed_since", "UID FETCH", self._selected, modseq=modseq)
        return self._server._serve(
            self, call, lambda: self._server._fetch_changed_since(self, modseq)
        )

    def fetch_messages(self, uids: Iterable[int]) -> list[RawMessage]:
        """Fetch whole messages, byte for byte.

        Args:
            uids: The UIDs.

        Returns:
            One message per UID found, ascending.
        """
        wanted = _uid_set(uids)
        call = self._fetch_call("fetch_messages", wanted)
        return self._server._serve(self, call, lambda: self._server._fetch_messages(self, wanted))

    def idle(self, seconds: float, *, interrupt: Callable[[], bool] | None = None) -> bool:
        """Wait for the open folder to change, with ``IDLE``.

        Args:
            seconds: The most time to wait.
            interrupt: Asked, many times a second, whether to end the wait early.

        Returns:
            True if the folder changed.
        """
        call = Call(self.number, "idle", "IDLE", self._selected)
        return self._server._serve(self, call, lambda: self._server._idle(self, seconds, interrupt))

    def abort(self) -> None:
        """Drop the connection at once, from any thread, waking an ``IDLE`` that waits."""
        if self._closed:
            return

        def drop() -> None:
            self._drop()
            self._server._changed.notify_all()

        with suppress(ImapConnectionError):  # Dropped meanwhile, by another thread.
            self._server._serve(self, Call(self.number, "abort", None), drop)

    def logout(self) -> None:
        """Send ``LOGOUT`` and close the connection; again, it does nothing."""
        if self._closed:
            return
        call = Call(self.number, "logout", "LOGOUT")
        self._server._serve(self, call, self._drop)

    def __enter__(self) -> Self:
        """Use the session in a ``with`` block, which logs out at the end.

        Returns:
            The session.
        """
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Log out, ignoring any IMAP error, since the session is over either way.

        Args:
            exc_type: The type of the exception that ended the block, if any.
            exc: That exception, if any.
            traceback: Its traceback, if any.
        """
        with suppress(ImapError):
            self.logout()

    def _fetch_call(self, method: str, uids: tuple[int, ...]) -> Call:
        """Describe a fetch of some UIDs, which sends nothing when there are none.

        Args:
            method: The session method.
            uids: The UIDs, ascending.

        Returns:
            The call.
        """
        return Call(self.number, method, "UID FETCH" if uids else None, self._selected, uids)

    def _drop(self) -> None:
        """Close the connection. The server calls this under its lock."""
        self._closed = True
        self._selected = self._writing = None
        self._server._sessions.discard(self)


class FakeWritableImapSession(FakeImapSession):
    """A connection that may also change mail (#9); open one with
    :meth:`FakeImapServer.connect_writable`.

    It implements :class:`~mail_archive.core.imap.WritableSession`, which documents each
    method. Writes send the commands a real server would see, in the same order, so a test can
    read them off :attr:`FakeImapServer.calls`: one ``UID MOVE``, or, on a server
    ``without={"MOVE"}``, ``UID COPY`` then ``UID STORE`` then ``UID EXPUNGE``. No session here
    has a plain ``EXPUNGE`` to send.
    """

    def select(self, folder: str) -> SelectInfo:
        """Open a folder read-write, with ``SELECT``.

        Args:
            folder: The folder's name.

        Returns:
            What the server said about it.
        """
        call = Call(self.number, "select", "SELECT", _canonical(folder))
        return self._server._serve(self, call, lambda: self._server._select(self, folder))

    def store_flags(self, uids: Iterable[int], flags: Iterable[str], *, add: bool) -> StoreResult:
        """Add or take away flags, with ``UID STORE ±FLAGS.SILENT``.

        Args:
            uids: The UIDs.
            flags: The flags.
            add: True to add them.

        Returns:
            What the server reported.
        """
        return self._store(uids, flags, labels=False, add=add)

    def store_labels(self, uids: Iterable[int], labels: Iterable[str], *, add: bool) -> StoreResult:
        """Add or take away Gmail labels, with ``UID STORE ±X-GM-LABELS.SILENT``.

        A label is checked as the real adapter checks it (:func:`check_label`), so it may hold
        a space, a quote or a character outside ASCII, as Gmail's labels may (#232).

        Args:
            uids: The UIDs.
            labels: The labels, decoded.
            add: True to add them.

        Returns:
            What the server reported.

        Raises:
            ImapCommandError: On a server without ``X-GM-EXT-1``.
            ValueError: If a label can't be sent at all. Nothing is recorded.
        """
        if "X-GM-EXT-1" not in self._server.capabilities:
            raise ImapCommandError("BAD X-GM-LABELS needs X-GM-EXT-1, which this server lacks")
        return self._store(uids, labels, labels=True, add=add)

    def move(self, uids: Iterable[int], folder: str) -> MoveResult:
        """Move messages into another folder, with ``UID MOVE`` or the ``UID COPY`` fallback.

        Args:
            uids: The UIDs.
            folder: Where to move them.

        Returns:
            What it did.

        Raises:
            ImapCommandError: If the server offers neither MOVE nor UIDPLUS, or it refuses a
                command.
        """
        wanted = _uid_set(uids)
        capabilities = self._server.capabilities
        if (why := self.why_no_move()) is not None:
            raise ImapCommandError(why)
        how = "move" if "MOVE" in capabilities else "copy"
        if not wanted:
            return MoveResult(how, ())
        if how == "move":
            call = Call(self.number, "move", "UID MOVE", self._selected, wanted)
            copied = self._server._serve(
                self, call, lambda: self._server._move(self, wanted, folder)
            )
            return MoveResult("move", wanted, copied)
        call = Call(self.number, "move", "UID COPY", self._selected, wanted)
        copied = self._server._serve(self, call, lambda: self._server._copy(self, wanted, folder))
        # Only what the COPYUID names is flagged and expunged, as the real adapter does: a
        # message the copy didn't name stays where it is (D9, invariant 1).
        if copied is None or not copied.uids:
            raise ImapCommandError("NO UID COPY sent no COPYUID, so nothing was expunged")
        moved = tuple(sorted(copied.uids))
        self._store(moved, ("\\Deleted",), labels=False, add=True, method="move")
        expunge = Call(self.number, "move", "UID EXPUNGE", self._selected, moved)
        self._server._serve(self, expunge, lambda: self._server._uid_expunge(self, moved))
        return MoveResult("copy", moved, copied)

    def expunge(self, uids: Iterable[int]) -> None:
        """Remove messages for good, with ``UID STORE +FLAGS.SILENT (\\Deleted)`` then
        ``UID EXPUNGE`` of those UIDs alone (#14).

        Args:
            uids: The UIDs.

        Raises:
            ImapCommandError: Without UIDPLUS, before anything is recorded, or if a command is
                refused.
        """
        wanted = _uid_set(uids)
        if "UIDPLUS" not in self._server.capabilities:
            raise ImapCommandError(NO_UID_EXPUNGE)
        if not wanted:
            return
        self._store(wanted, ("\\Deleted",), labels=False, add=True, method="expunge")
        call = Call(self.number, "expunge", "UID EXPUNGE", self._selected, wanted)
        self._server._serve(self, call, lambda: self._server._uid_expunge(self, wanted))

    def append(
        self,
        folder: str,
        raw: bytes,
        *,
        flags: Iterable[str] = (),
        internal_date: datetime | None = None,
    ) -> AppendResult:
        """Add a message to a folder, with ``APPEND``.

        Args:
            folder: The folder.
            raw: The message's bytes.
            flags: Its flags.
            internal_date: Its INTERNALDATE.

        Returns:
            The new UID, under UIDPLUS.

        Raises:
            ValueError: If ``raw`` is empty, holds a bare CR or a bare LF, or
                ``internal_date`` has no time zone.
        """
        data = check_appended(raw)
        given = normalize_flags(check_flag(flag) for flag in flags)
        if internal_date is not None and internal_date.utcoffset() is None:
            raise ValueError(f"internal_date must have a time zone: {internal_date!r}")
        call = Call(self.number, "append", "APPEND", _canonical(folder))
        return self._server._serve(
            self, call, lambda: self._server._append(folder, data, given, internal_date)
        )

    def why_no_move(self) -> str | None:
        """Say why this server can't move or delete mail, if it can't.

        Returns:
            :data:`~mail_archive.core.imap.NO_UIDPLUS`, or None.
        """
        if {"MOVE", "UIDPLUS"} & self._server.capabilities:
            return None
        return NO_UIDPLUS

    def _store(
        self,
        uids: Iterable[int],
        values: Iterable[str],
        *,
        labels: bool,
        add: bool,
        method: str | None = None,
    ) -> StoreResult:
        """Send one ``UID STORE``, or none when there is nothing to store.

        Args:
            uids: The UIDs.
            values: The flags, or the labels.
            labels: Whether ``values`` are labels.
            add: True to add them.
            method: The session method to record it under; the storing one by default, and
                ``"move"`` for the store inside the fallback, so that counting flag changes
                doesn't count a move's own.

        Returns:
            What the server reported.
        """
        wanted = _uid_set(uids)
        checked = [check_label(value) if labels else check_flag(value) for value in values]
        given = frozenset(checked) if labels else normalize_flags(checked)
        if not wanted or not given:
            return StoreResult()
        if method is None:
            method = "store_labels" if labels else "store_flags"
        call = Call(self.number, method, "UID STORE", self._selected, wanted)
        return self._server._serve(
            self, call, lambda: self._server._store(self, wanted, given, labels=labels, add=add)
        )


def _internal_date(value: datetime | None) -> datetime:
    """Check an INTERNALDATE and trim it to whole seconds, as IMAP keeps it.

    Args:
        value: The date, or None for now.

    Returns:
        The date, with a time zone.

    Raises:
        ValueError: If the date has no time zone.
    """
    if value is None:
        return datetime.now(UTC).replace(microsecond=0)
    if value.utcoffset() is None:
        raise ValueError(f"internal_date must have a time zone: {value!r}")
    return value.replace(microsecond=0)


def _parse(raw: bytes) -> _Parsed:
    """Work out what a server reports about a message from its bytes.

    Args:
        raw: The message.

    Returns:
        Its envelope, its body structure, and the :data:`HEADER_FIELDS` it has.
    """
    headers: dict[str, bytes] = {}
    for name, value in iter_header_fields(raw):
        if name in _ENVELOPE_FIELDS or name in _EXTRA_FIELDS:
            headers.setdefault(name, value)
    from_ = _addresses(headers.get("from"))
    envelope = Envelope(
        date=parse_date(headers.get("date")),
        subject=decode_text(headers.get("subject")),
        from_=from_,
        # A server fills in Sender and Reply-To from From when they are missing (RFC 3501).
        sender=_addresses(headers.get("sender")) or from_,
        reply_to=_addresses(headers.get("reply-to")) or from_,
        to=_addresses(headers.get("to")),
        cc=_addresses(headers.get("cc")),
        bcc=_addresses(headers.get("bcc")),
        in_reply_to=unfold(headers.get("in-reply-to")) or None,
        message_id=unfold(headers.get("message-id")) or None,
    )
    fields = {name: unfold(value) or "" for name, value in headers.items() if name in _EXTRA_FIELDS}
    body = _body_part(message_from_bytes(raw, policy=policy.compat32))
    return _Parsed(envelope, body, fields)


def _addresses(value: bytes | None) -> tuple[Address, ...]:
    """Parse an address header, as a server does for ``ENVELOPE``.

    Args:
        value: The header's raw value, or None if the message has none.

    Returns:
        Its addresses, without groups.
    """
    text = unfold(value)
    if not text:
        return ()
    return tuple(
        Address(name=decode_text(name) or None, email=address)
        for name, address in getaddresses([text])
        if address
    )


def _body_part(part: Message) -> BodyPart:
    """Describe a MIME part and its children, as ``BODYSTRUCTURE`` does.

    Args:
        part: The parsed part.

    Returns:
        Its description.
    """
    params = _params(part, "content-type")
    if "content-type" not in part and part.get_content_type() == "text/plain":
        # The default from RFC 2045, which servers report.
        params = {"charset": "us-ascii"}
    disposition = part.get_content_disposition()
    children: tuple[BodyPart, ...] = ()
    if part.get_content_maintype() == "multipart" and part.is_multipart():
        children = tuple(_body_part(child) for child in part.get_payload())
    return BodyPart(
        content_type=part.get_content_type(),
        params=params,
        disposition=disposition,
        disposition_params=_params(part, "content-disposition") if disposition else {},
        parts=children,
    )


def _params(part: Message, header: str) -> dict[str, str]:
    """Read a header's parameters, joining RFC 2231 continuations as servers do.

    A value in a charset, such as ``name*=utf-8''r%C3%A9sum%C3%A9.txt``, is decoded as
    :func:`~mail_archive.core.imap.decode_text` decodes an encoded word, so that a charset that
    can't decode, such as ``undefined`` or ``idna``, or one that would decode escape sequences,
    such as ``unicode-escape``, never makes a fetch fail or forge a character: the value is
    read as UTF-8 instead.

    Args:
        part: The parsed part.
        header: ``"content-type"`` or ``"content-disposition"``.

    Returns:
        The parameters, by name.
    """
    found = part.get_params(header=header) or []
    return {name: _param_value(value) for name, value in found[1:]}


def _param_value(value: str | tuple[str | None, str | None, str]) -> str:
    """Turn one parameter's value, as :meth:`email.message.Message.get_params` gives it, into
    text.

    Args:
        value: The value, or for RFC 2231 its charset, language and text.

    Returns:
        The text.
    """
    if not isinstance(value, tuple):
        return collapse_rfc2231_value(value)
    charset, _language, text = value
    # The text back into the bytes it was percent-encoded from, as collapse_rfc2231_value()
    # does, with its fallback of us-ascii when the email package couldn't read the charset.
    data = bytes(text, "raw-unicode-escape")
    return decode_bytes(data, "us-ascii" if charset is None else charset)
