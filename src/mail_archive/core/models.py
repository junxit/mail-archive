"""Shared dataclasses: what an IMAP session returns.

Every :class:`~mail_archive.core.imap.ImapSession` returns these, whether it talks to a real
server or to the fake one in :mod:`mail_archive.demo.fake_server`. They hold the server's
answers with the wire encoding taken off: folder names are decoded from modified UTF-7 and
header text from RFC 2047, and flags and MIME types get one canonical spelling, so callers
never meet two spellings of the same thing.

Their strings come from a server or from mail, so they are untrusted: they go through the
sanitizer before they reach a terminal (docs/decisions.md, D20).
"""

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime

#: The SPECIAL-USE attributes (RFC 6154, and ``\Important`` from RFC 8457), in the order
#: :attr:`FolderInfo.special_use` prefers them.
SPECIAL_USE = (
    "\\All",
    "\\Archive",
    "\\Drafts",
    "\\Flagged",
    "\\Important",
    "\\Junk",
    "\\Sent",
    "\\Trash",
)

_SYSTEM_FLAGS = {
    flag.lower(): flag for flag in ("\\Answered", "\\Deleted", "\\Draft", "\\Flagged", "\\Seen")
}
_UNSELECTABLE = frozenset({"\\noselect", "\\nonexistent"})


def normalize_flags(flags: Iterable[str]) -> frozenset[str]:
    """Put message flags in their canonical form.

    IMAP flags ignore case, so system flags are matched without it and spelled as in
    RFC 9051 (``\\Seen``). ``\\Recent`` is dropped: it describes a session rather than a
    message, and IMAP4rev2 removed it. Keywords such as ``$Forwarded`` are kept as sent.

    Args:
        flags: Flags as a server sent them.

    Returns:
        The canonical flags.
    """
    result = set()
    for flag in flags:
        lowered = flag.lower()
        if lowered != "\\recent":
            result.add(_SYSTEM_FLAGS.get(lowered, flag))
    return frozenset(result)


def _require_aware(value: datetime | None, name: str) -> None:
    """Reject a naive datetime, whose instant is ambiguous.

    Args:
        value: The datetime to check, or None.
        name: The field's name, for the error message.

    Raises:
        ValueError: If ``value`` has no time zone.
    """
    if value is not None and value.utcoffset() is None:
        raise ValueError(f"{name} must have a time zone: {value!r}")


@dataclass(frozen=True, slots=True)
class FolderInfo:
    """One folder from ``LIST``.

    Attributes:
        name: The full name, decoded from modified UTF-7, such as ``"Archive/2024"``.
        delimiter: The hierarchy delimiter, such as ``"/"`` or ``"."``, or None when the
            server's namespace is flat.
        attributes: The name attributes as the server sent them: ``\\HasNoChildren``,
            ``\\Noselect``, and SPECIAL-USE ones such as ``\\Sent``. IMAP ignores their case,
            so test them with :meth:`has_attribute`, :attr:`special_use` and
            :attr:`selectable`.
    """

    name: str
    delimiter: str | None
    attributes: frozenset[str] = frozenset()

    def has_attribute(self, attribute: str) -> bool:
        """Whether the folder has an attribute, ignoring case.

        Args:
            attribute: The attribute, such as ``"\\Noselect"``.

        Returns:
            True if the server listed it.
        """
        lowered = attribute.lower()
        return any(own.lower() == lowered for own in self.attributes)

    @property
    def special_use(self) -> str | None:
        """The folder's SPECIAL-USE attribute, spelled as in :data:`SPECIAL_USE`, or None.

        A folder with several gets the first in that order.
        """
        own = {attribute.lower() for attribute in self.attributes}
        return next((use for use in SPECIAL_USE if use.lower() in own), None)

    @property
    def selectable(self) -> bool:
        """Whether the folder can be opened: it is not ``\\Noselect`` or ``\\NonExistent``."""
        return not any(attribute.lower() in _UNSELECTABLE for attribute in self.attributes)


@dataclass(frozen=True, slots=True)
class FolderStatus:
    """A folder's counters from ``STATUS``, read without opening it.

    Attributes:
        messages: How many messages the folder holds.
        uidnext: The UID the next message will get. It only grows, so a new value means new
            mail.
        uidvalidity: The UIDVALIDITY. When it changes, every UID known for the folder is void.
        highest_modseq: HIGHESTMODSEQ, which grows with every change to the folder's
            messages, or None when the server lacks CONDSTORE (RFC 7162).
    """

    messages: int
    uidnext: int
    uidvalidity: int
    highest_modseq: int | None = None


@dataclass(frozen=True, slots=True)
class SelectInfo:
    """The folder that ``EXAMINE``, or #9's read-write ``SELECT``, opened.

    Attributes:
        exists: How many messages the folder holds.
        uidvalidity: The UIDVALIDITY that its UIDs belong to.
        uidnext: The UID the next message will get, or None if the server didn't say.
        highest_modseq: HIGHESTMODSEQ, or None when the server lacks CONDSTORE or the folder
            keeps no mod-sequences (``NOMODSEQ``).
        read_only: Whether the server confirmed the folder is open read-only. ``EXAMINE``
            always opens it that way, so this is True for every read-only session's reply, and
            False for #9's read-write ``SELECT``, which refuses a folder the server answers
            ``[READ-ONLY]`` (:meth:`~mail_archive.core.imap.WritableSession.select`).
    """

    exists: int
    uidvalidity: int
    uidnext: int | None
    highest_modseq: int | None
    read_only: bool


@dataclass(frozen=True, slots=True)
class Address:
    """One address from an envelope.

    Attributes:
        name: The display name, decoded from RFC 2047, or None if there was none.
        email: The address, ``mailbox@host``, as written; just the mailbox if it had no host.
    """

    name: str | None
    email: str


@dataclass(frozen=True, slots=True)
class Envelope:
    """A message's main headers, from ``ENVELOPE``.

    The server parses these, so a client gets them without downloading the header. Groups
    (``undisclosed-recipients:;``) are left out of the address lists.

    Attributes:
        date: The Date header, which is the sender's claim (docs/decisions.md, D18), or None
            if it is missing or can't be read. A date without a zone is taken as UTC.
        subject: The Subject header, unfolded and decoded from RFC 2047, or None if missing.
        from_: The From addresses.
        sender: The Sender addresses. Servers fill this in from From when it is missing.
        reply_to: The Reply-To addresses. Servers fill this in from From when it is missing.
        to: The To addresses.
        cc: The Cc addresses.
        bcc: The Bcc addresses, which received mail rarely has.
        in_reply_to: The In-Reply-To header as written, such as ``"<a@example.com>"``.
        message_id: The Message-ID header as written, such as ``"<b@example.com>"``. When a
            message has two Message-ID fields, the server chooses which one this is (Dovecot's
            the last), so the message's identity uses :attr:`HeaderRow.message_id` instead.
    """

    date: datetime | None = None
    subject: str | None = None
    from_: tuple[Address, ...] = ()
    sender: tuple[Address, ...] = ()
    reply_to: tuple[Address, ...] = ()
    to: tuple[Address, ...] = ()
    cc: tuple[Address, ...] = ()
    bcc: tuple[Address, ...] = ()
    in_reply_to: str | None = None
    message_id: str | None = None

    def __post_init__(self) -> None:
        """Check the date.

        Raises:
            ValueError: If ``date`` has no time zone.
        """
        _require_aware(self.date, "date")


@dataclass(frozen=True, slots=True)
class BodyPart:
    """One node of a message's MIME tree, from ``BODYSTRUCTURE``.

    Type names, parameter names and the disposition are lowercased on construction, because
    servers differ in how they spell them. Parameter values are kept as the server reported
    them, which may be RFC 2231 or RFC 2047 encoded.

    Attributes:
        content_type: ``"type/subtype"``, such as ``"text/plain"`` or ``"multipart/mixed"``.
        params: The Content-Type parameters, such as ``{"charset": "utf-8"}``.
        disposition: ``"inline"`` or ``"attachment"``, or None without a Content-Disposition.
        disposition_params: The Content-Disposition parameters, such as
            ``{"filename": "report.pdf"}``.
        parts: The children of a multipart part, in order. Every other part has none; an
            attached message (``message/rfc822``) counts as one part.
    """

    content_type: str
    params: dict[str, str] = field(default_factory=dict)
    disposition: str | None = None
    disposition_params: dict[str, str] = field(default_factory=dict)
    parts: tuple[BodyPart, ...] = ()

    def __post_init__(self) -> None:
        """Lowercase the names that servers spell differently."""
        object.__setattr__(self, "content_type", self.content_type.lower())
        object.__setattr__(self, "params", {k.lower(): v for k, v in self.params.items()})
        if self.disposition is not None:
            object.__setattr__(self, "disposition", self.disposition.lower())
        object.__setattr__(
            self, "disposition_params", {k.lower(): v for k, v in self.disposition_params.items()}
        )
        object.__setattr__(self, "parts", tuple(self.parts))

    @property
    def maintype(self) -> str:
        """The type before the slash, such as ``"text"``."""
        return self.content_type.partition("/")[0]

    @property
    def subtype(self) -> str:
        """The type after the slash, such as ``"plain"``."""
        return self.content_type.partition("/")[2]

    def walk(self) -> Iterator[BodyPart]:
        """Yield this part, then every part below it, depth first.

        Yields:
            Each part of the tree, in document order.
        """
        yield self
        for part in self.parts:
            yield from part.walk()

    @property
    def is_attachment(self) -> bool:
        """Whether this part is an attachment.

        A part is one when its disposition is ``attachment``, or when it has no disposition
        and has a file name or is an attached message. Inline parts never are, so images
        embedded in HTML don't count. Multipart containers never are.
        """
        if self.parts or self.maintype == "multipart" or self.disposition == "inline":
            return False
        if self.disposition == "attachment":
            return True
        named = any(
            key == "filename" or key.startswith("filename*") for key in self.disposition_params
        )
        named = named or any(key == "name" or key.startswith("name*") for key in self.params)
        return named or self.content_type == "message/rfc822"

    @property
    def has_attachment(self) -> bool:
        """Whether this part or any part below it is an attachment."""
        return any(part.is_attachment for part in self.walk())


@dataclass(frozen=True, slots=True)
class HeaderRow:
    """What sync caches about one message, from one ``UID FETCH``.

    Attributes:
        uid: The message's UID in the open folder.
        flags: Its flags, normalized by :func:`normalize_flags`.
        internal_date: INTERNALDATE: when the server received it. This drives sorting and
            date ranges (docs/decisions.md, D18). Always has a time zone.
        size: RFC822.SIZE, the message's size in octets.
        envelope: The main headers, from ``ENVELOPE``.
        body: The MIME tree, from ``BODYSTRUCTURE``.
        message_id: The first Message-ID field, unfolded, from the header section
            (:func:`~mail_archive.core.imap.first_message_id`): the one the message's identity
            uses, as its identity rows and its vault copy read it. None if the message has none,
            or its first is empty. ``envelope.message_id`` can be another, with two fields.
        references: The References header, unfolded, or None if missing.
        list_unsubscribe: The List-Unsubscribe header, unfolded, or None if missing.
        precedence: The Precedence header, such as ``"bulk"``, or None if missing.
        auto_submitted: The Auto-Submitted header, such as ``"auto-generated"``, or None.
        gm_msgid: Gmail's X-GM-MSGID, the message's identity across folders; None elsewhere.
        gm_thrid: Gmail's X-GM-THRID, its conversation; None elsewhere.
        gm_labels: Gmail's X-GM-LABELS, such as ``\\Inbox`` or ``Receipts``; None elsewhere.
    """

    uid: int
    flags: frozenset[str]
    internal_date: datetime
    size: int
    envelope: Envelope
    body: BodyPart
    message_id: str | None = None
    references: str | None = None
    list_unsubscribe: str | None = None
    precedence: str | None = None
    auto_submitted: str | None = None
    gm_msgid: int | None = None
    gm_thrid: int | None = None
    gm_labels: frozenset[str] | None = None

    def __post_init__(self) -> None:
        """Normalize the flags and labels, and check the date.

        Raises:
            ValueError: If ``internal_date`` has no time zone.
        """
        _require_aware(self.internal_date, "internal_date")
        object.__setattr__(self, "flags", normalize_flags(self.flags))
        if self.gm_labels is not None:
            object.__setattr__(self, "gm_labels", frozenset(self.gm_labels))


@dataclass(frozen=True, slots=True)
class IdentityRow:
    """What identifies one message, from a minimal ``UID FETCH``, and what threads it.

    Sync asks for it when a message's header row can't be read, so the message still counts as
    on the server (docs/PLAN.md §5.5). It holds what
    :func:`~mail_archive.core.identity.message_identity` needs, and the UID, which shows where
    the message is; and what threads it into its conversation until a header row of it reads:
    what its whole header says (#136), as :func:`~mail_archive.core.imap.threading_fields`
    reads it, and on Gmail its X-GM-THRID (#242).

    Attributes:
        uid: The message's UID in the open folder.
        size: RFC822.SIZE, the message's size in octets.
        message_id: The first Message-ID field, unfolded, as written, read from the message's
            whole header (:func:`~mail_archive.core.imap.first_message_id`), as in its header
            rows and its vault copy; None if the message has none, or its first is empty.
        gm_msgid: Gmail's X-GM-MSGID, the message's identity across folders; None elsewhere.
        gm_thrid: Gmail's X-GM-THRID, its conversation; None elsewhere, and when it can't be
            read, since unlike the X-GM-MSGID the row can do without it.
        in_reply_to: The first In-Reply-To field, unfolded, or None if missing or empty.
        references: The first References field, unfolded, or None if missing or empty.
        date: The Date field, the sender's claim (docs/decisions.md, D18), or None if it is
            missing or can't be read. A date without a zone is taken as UTC.
    """

    uid: int
    size: int
    message_id: str | None = None
    gm_msgid: int | None = None
    gm_thrid: int | None = None
    in_reply_to: str | None = None
    references: str | None = None
    date: datetime | None = None

    def __post_init__(self) -> None:
        """Check the date.

        Raises:
            ValueError: If ``date`` has no time zone.
        """
        _require_aware(self.date, "date")


@dataclass(frozen=True, slots=True)
class FlagRow:
    """One message's flags, from a ``UID FETCH`` of ``FLAGS``.

    Attributes:
        uid: The message's UID in the open folder.
        flags: Its flags, normalized by :func:`normalize_flags`.
        modseq: Its MODSEQ, which grows each time the message changes, or None when the
            server lacks CONDSTORE.
        gm_labels: Gmail's X-GM-LABELS, which change without the flags changing; None
            elsewhere.
    """

    uid: int
    flags: frozenset[str]
    modseq: int | None = None
    gm_labels: frozenset[str] | None = None

    def __post_init__(self) -> None:
        """Normalize the flags and labels."""
        object.__setattr__(self, "flags", normalize_flags(self.flags))
        if self.gm_labels is not None:
            object.__setattr__(self, "gm_labels", frozenset(self.gm_labels))


@dataclass(frozen=True, slots=True)
class RawMessage:
    """One whole message, from a ``UID FETCH`` of ``BODY.PEEK[]``.

    Attributes:
        uid: The message's UID in the open folder.
        flags: Its flags at the time of the fetch, normalized by :func:`normalize_flags`.
        size: RFC822.SIZE as the server reported it. Some servers report a size that doesn't
            match the bytes, so a mismatch is a reason to fetch again, never a pass.
        data: The message exactly as the server returned it, CRLF line endings included.
    """

    uid: int
    flags: frozenset[str]
    size: int
    data: bytes = field(repr=False)

    def __post_init__(self) -> None:
        """Normalize the flags."""
        object.__setattr__(self, "flags", normalize_flags(self.flags))


# --- What a write reports (#9) ------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class StoreResult:
    """What a ``UID STORE`` of flags or Gmail labels reported.

    Attributes:
        modseqs: Each UID's new MODSEQ, from the ``FETCH`` replies a ``STORE`` draws even with
            ``.SILENT`` under CONDSTORE, as in RFC 7162's Example 14 (section 3.1.4). Empty
            without CONDSTORE, and for a UID the server left out: one that names no message
            any more, or, as section 3.1.11 says a server should, one the store had nothing
            to change on.
    """

    modseqs: Mapping[int, int] = field(default_factory=dict)

    @property
    def highest_modseq(self) -> int | None:
        """The greatest MODSEQ it reported, or None when it reported none."""
        return max(self.modseqs.values()) if self.modseqs else None


@dataclass(frozen=True, slots=True)
class CopiedUids:
    """A ``COPYUID``: where a copy or a move put the messages (RFC 4315, RFC 6851).

    Attributes:
        uidvalidity: The destination folder's UIDVALIDITY.
        uids: Each source UID mapped to the UID it got there.
    """

    uidvalidity: int
    uids: Mapping[int, int]


@dataclass(frozen=True, slots=True)
class MoveResult:
    """What moving messages out of the open folder did.

    Attributes:
        how: ``"move"`` for ``UID MOVE``, or ``"copy"`` for ``UID COPY`` plus
            ``UID STORE \\Deleted`` and ``UID EXPUNGE``, the fallback for a server without
            MOVE.
        uids: The UIDs it was asked to move, ascending.
        copied: The ``COPYUID`` the server sent, or None when it sent none, which is possible
            for a ``UID MOVE`` on a server without UIDPLUS. Undo needs it, so a move without
            one can't be undone.
    """

    how: str
    uids: tuple[int, ...]
    copied: CopiedUids | None = None


@dataclass(frozen=True, slots=True)
class AppendResult:
    """What an ``APPEND`` reported.

    Attributes:
        uidvalidity: The folder's UIDVALIDITY, from ``APPENDUID``, or None without UIDPLUS.
        uid: The UID the message got, from ``APPENDUID``, or None without UIDPLUS.
    """

    uidvalidity: int | None = None
    uid: int | None = None
