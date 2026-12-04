"""The wire guard: an IMAP connection that can send only the commands its allowlist names.

Phase 1 code must be physically unable to write to a server (docs/decisions.md, D9, invariant 7).
:class:`WireGuard` enforces that at the last step before the network. Every byte the client
writes passes through :meth:`WireGuard.outgoing` first, and a command that isn't on the allowlist
raises :class:`ReadOnlyViolation` before any byte of it reaches the socket.
:class:`GuardedConnection` fits a guard to an ``imaplib.IMAP4`` class by overriding ``send()``,
the method imaplib documents for overriding. imaplib and IMAPClient write every byte through it.

**The read-only allowlist** (:data:`ALLOWED_COMMANDS`), which a connection gets unless its
builder asks for the other one:

- ``CAPABILITY``, ``NOOP``, ``LOGOUT``, ``STARTTLS``, ``LOGIN``, ``AUTHENTICATE``, ``ENABLE``,
  ``ID`` and ``NAMESPACE``;
- ``LIST``, ``LSUB``, ``STATUS``, and ``EXAMINE``, which opens a folder read-only;
- ``SEARCH`` and ``UID SEARCH``;
- ``IDLE``, and the ``DONE`` that ends it;
- ``FETCH`` and ``UID FETCH``, when every item is one that leaves ``\\Seen`` alone
  (:data:`FETCH_ITEMS`, ``BODY.PEEK[...]`` and ``BINARY.PEEK[...]``). ``RFC822``,
  ``RFC822.TEXT``, ``BODY[...]`` and ``BINARY[...]`` set ``\\Seen``, so they are refused.

Everything else is refused: every command that changes mail or folders, such as ``STORE``,
``COPY``, ``MOVE``, ``APPEND``, ``EXPUNGE``, ``CREATE``, ``DELETE``, ``RENAME``, ``SUBSCRIBE``,
``UNSUBSCRIBE`` and ``SETACL``; ``SELECT``, which opens a folder read-write; and any command the
guard doesn't know.

**The write allowlist** (:data:`WRITE_COMMANDS`) is what #9's writable session gets: the
read-only allowlist, plus ``SELECT``, ``APPEND``, ``UID STORE``, ``UID MOVE``, ``UID COPY`` and
``UID EXPUNGE``. Everything else stays refused, and four refusals matter (D9, invariant 2):

- a plain ``EXPUNGE``, which would remove every message flagged ``\\Deleted`` rather than the
  UIDs named, so the app can never send one;
- ``CLOSE``, which expunges a read-write folder as it closes, so the writable session leaves a
  folder open rather than close it;
- a plain ``STORE``, ``COPY`` or ``MOVE``, which take sequence numbers that another client's
  expunge can shift under them, so every write is UID-scoped;
- a ``UID STORE``, ``UID MOVE``, ``UID COPY`` or ``UID EXPUNGE`` whose UID set doesn't name its
  UIDs: one that holds ``*``, which the server reads as the folder's last UID, or is ``$``, a
  search result the server saved (RFC 5182). Either way the server picks the UIDs, up to every
  message in the folder, so ``UID EXPUNGE 1:*`` would be a plain ``EXPUNGE``. A set the guard
  can't read is refused too.

A ``FETCH`` is checked the same way on either allowlist, so not even the writable session marks
mail read as a side effect of reading it: ``\\Seen`` is set by its own ``UID STORE`` (D21).

**How the guard reads the stream.** It holds back each line until the line's CRLF arrives, then
decides on the whole line. Only three kinds of data pass without being checked as a command:

- literal data: the ``n`` bytes after a line that ends in ``{n}``, once the server has asked
  for them with a continuation request. A server asks only after reading the line up to the
  literal, so it reads the bytes as data too. If it refuses the literal instead, whatever the
  client sends next is checked as a command, as the server reads it;
- SASL responses during ``AUTHENTICATE``: one line per continuation request from the server,
  and only base64 or the ``*`` that cancels, which no server can read as a command;
- the ``DONE`` line that ends an ``IDLE``.

Every other line is checked as a command. A line may hold only printable ASCII and tabs: a bare
CR or LF, a NUL, any other control character, or an 8-bit byte is refused, because some parser
could read it as a line break and so as a second command. So is a ``FETCH`` that continues in
a literal, since the guard can't see all of its items. So is a non-synchronizing literal
(``{n+}``, LITERAL+): the client sends its bytes without waiting, and a server that rejects the
line before reaching the literal would read them as commands.

**After a refusal** the guard sends nothing more, and every later call raises. A refused command
is a bug in the code that sent it, so the connection isn't trusted again.
"""

import re
from enum import Enum, auto


class ReadOnlyViolation(Exception):
    """A guarded connection was asked to send a command its allowlist doesn't name.

    On a read-only connection that is something that could change the server. On the writable
    connection (#9) it is a command outside the write allowlist, such as a plain ``EXPUNGE``,
    ``CLOSE`` or a ``STORE`` by sequence number, or a UID-scoped write whose set leaves the
    server to pick the UIDs, such as ``UID EXPUNGE 1:*``.

    Either way it means a bug in the code that sent it, never a server's doing. It is not an
    :class:`~mail_archive.core.imap.ImapError`, so code that handles server errors can't catch
    it by accident. The message names the command, but never quotes its arguments, which could
    hold a password.
    """


#: The commands a read-only connection may send. A UID command is named with its prefix.
ALLOWED_COMMANDS = frozenset(
    {
        "CAPABILITY",
        "NOOP",
        "LOGOUT",
        "STARTTLS",
        "LOGIN",
        "AUTHENTICATE",
        "ENABLE",
        "ID",
        "NAMESPACE",
        "LIST",
        "LSUB",
        "STATUS",
        "EXAMINE",
        "SEARCH",
        "UID SEARCH",
        "IDLE",
        "FETCH",
        "UID FETCH",
    }
)

#: The commands the writable connection may send (#9): the read-only ones, plus a read-write
#: ``SELECT``, ``APPEND``, and the UID-scoped writes. A plain ``EXPUNGE``, ``CLOSE``, and
#: ``STORE``, ``COPY`` or ``MOVE`` by sequence number stay refused (D9, invariant 2).
WRITE_COMMANDS = ALLOWED_COMMANDS | {
    "SELECT",
    "APPEND",
    "UID STORE",
    "UID MOVE",
    "UID COPY",
    "UID EXPUNGE",
}

# The UID-scoped writes: each names its messages by a UID set, which check_command() reads, so
# that no write leaves the server to pick the UIDs (D9, invariant 2).
_UID_WRITES = frozenset({"UID STORE", "UID MOVE", "UID COPY", "UID EXPUNGE"})

#: The FETCH items, other than ``.PEEK`` sections, that a guarded connection may ask for.
#: None of them sets ``\\Seen``. ``RFC822.HEADER`` is the same as ``BODY.PEEK[HEADER]``.
FETCH_ITEMS = frozenset(
    {
        # RFC 3501, including its three macros.
        "ALL",
        "FAST",
        "FULL",
        "BODY",
        "BODYSTRUCTURE",
        "ENVELOPE",
        "FLAGS",
        "INTERNALDATE",
        "RFC822.HEADER",
        "RFC822.SIZE",
        "UID",
        # CONDSTORE (RFC 7162), OBJECTID (RFC 8474) and SAVEDATE (RFC 8514).
        "MODSEQ",
        "EMAILID",
        "THREADID",
        "SAVEDATE",
        # Gmail's extensions.
        "X-GM-MSGID",
        "X-GM-THRID",
        "X-GM-LABELS",
    }
)

# The FETCH items that take a section, such as BODY.PEEK[HEADER], without setting \Seen.
_PEEK_ITEMS = frozenset({"BODY.PEEK", "BINARY.PEEK", "BINARY.SIZE"})

# Commands the guard knows by name, so that a refusal can name them. Any other name stays out
# of the message: the "command" might be a misread password.
_WRITES = frozenset(
    {
        "APPEND",
        "COPY",
        "CREATE",
        "DELETE",
        "DELETEACL",
        "EXPUNGE",
        "MOVE",
        "RENAME",
        "REPLACE",
        "SETACL",
        "SETANNOTATION",
        "SETMETADATA",
        "SETQUOTA",
        "STORE",
        "SUBSCRIBE",
        "UNSUBSCRIBE",
        "UID COPY",
        "UID EXPUNGE",
        "UID MOVE",
        "UID REPLACE",
        "UID STORE",
    }
)
# The message commands whose UID forms the write allowlist does name: refused by sequence
# number, since another client's expunge can shift the numbers under them (D9, invariant 2).
_BY_SEQUENCE = frozenset({"STORE", "COPY", "MOVE", "REPLACE"})
_OTHERS = frozenset(
    {
        "CHECK",
        "CLOSE",
        "COMPRESS",
        "GETACL",
        "GETMETADATA",
        "GETQUOTA",
        "GETQUOTAROOT",
        "LISTRIGHTS",
        "MYRIGHTS",
        "NOTIFY",
        "SELECT",
        "SORT",
        "THREAD",
        "UNSELECT",
        "XLIST",
        "UID SORT",
        "UID THREAD",
    }
)

# RFC 9051: a tag is any ASTRING-CHAR except "+".
_TAG = re.compile(rb'[^\x00-\x20\x7f-\xff(){%*"\\+]+')
_COMMAND_NAME = re.compile(rb"[A-Za-z][A-Za-z0-9-]*")
_NUMBER = r"(?:[1-9][0-9]*|\*)"
_SEQUENCE_SET = re.compile(rf"\$|{_NUMBER}(?::{_NUMBER})?(?:,{_NUMBER}(?::{_NUMBER})?)*")
# RFC 9051 makes every UID a nonzero 32-bit number. A server that wraps a larger one around
# would read another UID than the one sent.
_LARGEST_UID = 2**32 - 1
_DIGITS = re.compile(r"[0-9]+")
_ITEM_NAME = re.compile(r"[A-Za-z0-9.-]+")
_PARTIAL = re.compile(r"<[0-9]+\.[1-9][0-9]*>")
_MOD_SEQUENCE = re.compile(r"[0-9]+")
# A literal starts after a space or "(", and ends the line: {n}, or {n+} without waiting
# (LITERAL+ and LITERAL-, RFC 7888), with a "~" before it for literal8 (RFC 3516).
_LITERAL = re.compile(rb"[ (]~?\{([0-9]+)(\+?)\}\Z")
# Outside literals a line holds only printable ASCII and tabs. VT, FF, FS, GS, RS, NEL and
# U+2028 end a line for some parsers, and 8-bit bytes can spell the last two.
_PRINTABLE = re.compile(rb"[\t\x20-\x7e]*")
# A SASL response: base64, possibly empty, or "*" to cancel (RFC 9051, section 6.2.2).
_SASL_RESPONSE = re.compile(rb"[A-Za-z0-9+/]*={0,2}|\*")


def check_command(line: bytes, allowed: frozenset[str] | set[str] | None = None) -> str:
    """Check one command line against an allowlist.

    Only the tag and the command are read, except for ``FETCH``, whose items are all checked,
    and the UID-scoped writes, whose UID sets are.

    Args:
        line: The line as the client sends it, without its CRLF.
        allowed: The commands that may be sent; None means :data:`ALLOWED_COMMANDS`, the
            read-only allowlist, read when the line is checked. Pass
            :data:`WRITE_COMMANDS` for the writable connection.

    Returns:
        The command's name in uppercase, such as ``"UID FETCH"``.

    Raises:
        ReadOnlyViolation: If the command isn't on the allowlist, isn't a command, is a
            ``FETCH`` of something that sets ``\\Seen``, or is a UID-scoped write whose set
            doesn't name its UIDs.
    """
    tag, space, rest = line.partition(b" ")
    if not space or not _TAG.fullmatch(tag):
        raise ReadOnlyViolation("refused a line that isn't an IMAP command")
    names = ALLOWED_COMMANDS if allowed is None else allowed
    word, _, args = rest.partition(b" ")
    name = _command_name(word)
    if name == "UID":
        word, _, args = args.partition(b" ")
        name = f"UID {_command_name(word)}"
    if name not in names:
        raise ReadOnlyViolation(f"refused {_describe(name, names)}")
    if name in ("FETCH", "UID FETCH"):
        _check_fetch(name, args)
    elif name in _UID_WRITES:
        _check_uid_set(name, args)
    return name


def _command_name(word: bytes) -> str:
    """Read a command name.

    Args:
        word: The word where the command name should be.

    Returns:
        The name in uppercase, or ``"?"`` if the word isn't a command name.
    """
    return word.decode("ascii").upper() if _COMMAND_NAME.fullmatch(word) else "?"


def _describe(name: str, allowed: frozenset[str] | set[str]) -> str:
    """Say what was refused, naming the command only if it is a known one.

    Args:
        name: The command's name in uppercase.
        allowed: The allowlist it was checked against, so the message names the right one.

    Returns:
        The words for a refusal message.
    """
    which = "write" if "UID STORE" in allowed else "read-only"
    if name == "EXPUNGE":
        return (
            "EXPUNGE, which would remove every message flagged \\Deleted rather than the UIDs "
            "named; writes are UID-scoped, through UID EXPUNGE (D9)"
        )
    if name == "CLOSE":
        return "CLOSE, which expunges a folder it closes read-write; a session leaves it open"
    if name in _BY_SEQUENCE and which == "write":
        return f"{name}, which takes sequence numbers; writes are UID-scoped (D9)"
    if name in _WRITES:
        return f"{name}, which changes the server"
    if name == "SELECT":
        return "SELECT, which opens a folder read-write; the read-only session uses EXAMINE"
    if name in _OTHERS:
        return f"{name}, which isn't on the {which} allowlist"
    return f"a command that isn't on the {which} allowlist"


def _check_uid_set(name: str, args: bytes) -> None:
    """Check that a UID-scoped write names each UID it changes.

    The set is the word after the command's name: all that follows it in a ``UID EXPUNGE``,
    and the word before the item or the folder in a ``UID STORE``, ``UID MOVE`` or
    ``UID COPY``. ``*`` stands for the folder's last UID, whichever it is, and ``$`` for a
    search result the server saved (RFC 5182), so a set with either leaves the server to pick
    the UIDs, up to every message in the folder.

    Args:
        name: ``"UID STORE"``, ``"UID MOVE"``, ``"UID COPY"`` or ``"UID EXPUNGE"``.
        args: What follows the command's name.

    Raises:
        ReadOnlyViolation: If the set holds ``*`` or is ``$``, or can't be read as a set of
            UIDs.
    """
    uids, space, _ = args.decode("latin-1").partition(" ")
    # A UID EXPUNGE ends with its set; the other writes go on after it, to an item or a folder.
    shaped = not space if name == "UID EXPUNGE" else bool(space)
    if (
        not shaped
        or not _SEQUENCE_SET.fullmatch(uids)
        # The length goes first, so that int() never reads more than ten digits.
        or any(len(number) > 10 or int(number) > _LARGEST_UID for number in _DIGITS.findall(uids))
    ):
        raise ReadOnlyViolation(f"refused a {name} whose UID set it couldn't read")
    if uids == "$":
        held = 'is "$": the server reads it as a search result it saved'
    elif "*" in uids:
        held = 'holds "*": the server reads it as the folder\'s last UID'
    else:
        return
    raise ReadOnlyViolation(
        f"refused a {name} whose UID set {held}, so the set can name every message; writes name "
        "their UIDs (D9)"
    )


def _check_fetch(name: str, args: bytes) -> None:
    """Check that every item a FETCH asks for leaves ``\\Seen`` alone.

    Args:
        name: ``"FETCH"`` or ``"UID FETCH"``.
        args: What follows the command name: the sequence set, the items, and any modifiers.

    Raises:
        ReadOnlyViolation: If an item isn't allowed, or the arguments can't be read.
    """
    text = args.decode("latin-1")
    sequence, space, rest = text.partition(" ")
    try:
        if not space or not _SEQUENCE_SET.fullmatch(sequence):
            raise ValueError("no sequence set")
        items, rest = _fetch_items(rest)
        if rest:
            _check_modifiers(rest)
    except ValueError:
        raise ReadOnlyViolation(f"refused a {name} whose items it couldn't read") from None
    for item in items:
        _check_fetch_item(name, item)


def _fetch_items(text: str) -> tuple[list[str], str]:
    """Split a FETCH's items from what follows them.

    Args:
        text: The items, as one item or a parenthesized list, then any modifiers.

    Returns:
        The items, and the text after them.

    Raises:
        ValueError: If the items can't be read.
    """
    if not text.startswith("("):
        end = _item_end(text, 0)
        return [text[:end]], text[end:]
    items = []
    start = 1
    while True:
        end = _item_end(text, start)
        items.append(text[start:end])
        if end >= len(text):
            raise ValueError("the item list isn't closed")
        if text[end] == ")":
            return items, text[end + 1 :]
        if text[end] != " ":
            raise ValueError("items must be separated by one space")
        start = end + 1


def _item_end(text: str, start: int) -> int:
    """Find where one FETCH item ends: a name, an optional section, and an optional partial.

    Args:
        text: The text holding the item.
        start: Where the item starts.

    Returns:
        The index just after the item.

    Raises:
        ValueError: If there is no item at ``start``, or its section isn't closed.
    """
    match = _ITEM_NAME.match(text, start)
    if match is None:
        raise ValueError("no item name")
    end = match.end()
    if end < len(text) and text[end] == "[":
        end = _section_end(text, end)
        if partial := _PARTIAL.match(text, end):
            end = partial.end()
    return end


def _section_end(text: str, start: int) -> int:
    """Find the ``]`` that closes a section, such as ``[HEADER.FIELDS (REFERENCES)]``.

    Args:
        text: The text holding the section.
        start: The index of its ``[``.

    Returns:
        The index just after the ``]``.

    Raises:
        ValueError: If the section isn't closed, or holds a bracket or a literal.
    """
    depth = 0
    index = start + 1
    while index < len(text):
        char = text[index]
        if char == '"':
            index = _quoted_end(text, index)
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth < 0:
                raise ValueError("unbalanced parentheses in a section")
        elif char == "]" and depth == 0:
            return index + 1
        elif char in "[{":
            raise ValueError("a section can't hold a bracket or a literal")
        index += 1
    raise ValueError("the section isn't closed")


def _quoted_end(text: str, start: int) -> int:
    """Find the end of a quoted string.

    Args:
        text: The text holding the string.
        start: The index of its opening quote.

    Returns:
        The index just after its closing quote.

    Raises:
        ValueError: If the string isn't closed.
    """
    index = start + 1
    while index < len(text):
        if text[index] == "\\":
            index += 2
            continue
        if text[index] == '"':
            return index + 1
        index += 1
    raise ValueError("a quoted string isn't closed")


def _check_modifiers(text: str) -> None:
    """Check FETCH modifiers: ``CHANGEDSINCE`` (CONDSTORE) and ``VANISHED`` (QRESYNC) only.

    Args:
        text: The text after the items, such as ``" (CHANGEDSINCE 42)"``.

    Raises:
        ValueError: If it holds anything else.
    """
    if not (text.startswith(" (") and text.endswith(")")):
        raise ValueError("unexpected text after the items")
    words = iter(text[2:-1].split(" "))
    for word in words:
        if word.upper() == "VANISHED":
            continue
        if word.upper() != "CHANGEDSINCE" or not _MOD_SEQUENCE.fullmatch(next(words, "")):
            raise ValueError("an unknown FETCH modifier")


def _check_fetch_item(name: str, item: str) -> None:
    """Check one FETCH item.

    Args:
        name: ``"FETCH"`` or ``"UID FETCH"``.
        item: The item, such as ``"FLAGS"`` or ``"BODY.PEEK[HEADER]<0.512>"``.

    Raises:
        ReadOnlyViolation: If the item sets ``\\Seen``, or isn't one the guard knows.
    """
    bracket = item.find("[")
    if bracket < 0:
        base = item.upper()
        if base in FETCH_ITEMS:
            return
        if base in ("RFC822", "RFC822.TEXT"):
            raise ReadOnlyViolation(f"refused a {name} of {base}, which marks mail as read")
    else:
        base = item[:bracket].upper()
        if base in _PEEK_ITEMS:
            return
        if base in ("BODY", "BINARY"):
            raise ReadOnlyViolation(
                f"refused a {name} of {base}[...] without .PEEK, which marks mail as read"
            )
    raise ReadOnlyViolation(f"refused a {name} of an item that isn't on the read-only allowlist")


class _Next(Enum):
    """What the guard expects the next line to be."""

    COMMAND = auto()  # a new command
    REST = auto()  # the rest of a command line, after literal data
    SASL = auto()  # a SASL response the server asked for, or a new command
    DONE = auto()  # the DONE that ends an IDLE, or a new command


class WireGuard:
    """Checks every byte a client sends to an IMAP server, and holds back what it can't yet judge.

    Feed it everything the client sends, in order, through :meth:`outgoing`, and write only what
    it returns. Tell it about each continuation request from the server with :meth:`continued`.
    It is used by one thread at a time, like the connection it guards.
    """

    def __init__(self, allowed: frozenset[str] | set[str] | None = None) -> None:
        """Start a guard for a new connection, before anything has been sent.

        Args:
            allowed: The commands it lets through; None means :data:`ALLOWED_COMMANDS`, the
                read-only allowlist, read whenever a line is checked. Pass
                :data:`WRITE_COMMANDS` for the writable connection (#9).
        """
        self.allowed = None if allowed is None else frozenset(allowed)
        self._held = bytearray()  # the start of a line whose CRLF hasn't arrived
        self._literal = 0  # bytes of literal data still to let through unread
        self._asked: int | None = None  # a {n} literal the server hasn't asked for yet
        self._next = _Next.COMMAND
        self._command = ""  # the command whose line goes on after literal data
        self._sasl = False  # whether an AUTHENTICATE is the last command sent
        self._refused = False

    @property
    def allowlist(self) -> frozenset[str]:
        """The commands it lets through: :data:`ALLOWED_COMMANDS` unless it was given others."""
        return ALLOWED_COMMANDS if self.allowed is None else self.allowed

    def outgoing(self, data: bytes) -> bytes:
        """Check the next bytes the client sends.

        Args:
            data: The bytes, in the order the client sends them.

        Returns:
            The bytes that may be written now: every line that is whole and allowed, and any
            literal data. The start of a line whose CRLF hasn't arrived is held back, so this
            may be shorter than ``data``, or empty.

        Raises:
            ReadOnlyViolation: If ``data`` completes a line that isn't allowed, or the guard
                has refused something before. Nothing of ``data`` may then be written.
        """
        if self._refused:
            raise ReadOnlyViolation("refused to send anything more, after refusing a command")
        try:
            return self._take(bytes(data))
        except ReadOnlyViolation:
            self._refused = True
            self._held.clear()
            raise

    def continued(self) -> None:
        """Note a continuation request (``+``) from the server.

        If the client is waiting to send a ``{n}`` literal, the server now reads the next ``n``
        bytes as data, so the guard lets them through unread. During ``AUTHENTICATE``, the
        server now reads the next line as a SASL response, so one base64 line may follow. Any
        other continuation request changes nothing.
        """
        if self._asked is not None:
            self._literal, self._asked = self._asked, None
            self._next = _Next.REST
        elif self._sasl and self._next is _Next.COMMAND:
            self._next = _Next.SASL

    def _take(self, data: bytes) -> bytes:
        """Work through some bytes the client sends.

        Args:
            data: The bytes.

        Returns:
            What may be written now.

        Raises:
            ReadOnlyViolation: If a line isn't allowed.
        """
        # The server didn't ask for a {n} literal before the client went on, so it refused the
        # literal and reads what comes next as a new command. So does the guard.
        self._asked = None
        ready = bytearray()
        start = 0
        while start < len(data):
            if self._literal:
                end = min(len(data), start + self._literal)
                ready += data[start:end]
                self._literal -= end - start
                start = end
                continue
            newline = data.find(b"\n", start)
            if newline < 0:
                self._held += data[start:]
                break
            self._held += data[start:newline]
            line = bytes(self._held)
            self._held.clear()
            start = newline + 1
            self._line(line)
            ready += line + b"\n"
            if self._asked is not None and start < len(data):
                # More bytes follow before the server could ask for the literal. If it refuses
                # the literal, it reads them as a new command, so the guard does too.
                self._asked = None
        return bytes(ready)

    def _line(self, line: bytes) -> None:
        """Check one whole line, and note what the next line should be.

        Args:
            line: The line, up to its LF.

        Raises:
            ReadOnlyViolation: If the line isn't allowed.
        """
        if not line.endswith(b"\r"):
            raise ReadOnlyViolation("refused a line that ends in a bare LF")
        line = line[:-1]
        if not _PRINTABLE.fullmatch(line):
            raise ReadOnlyViolation(
                "refused a line holding a bare CR, a NUL, another control character or an "
                "8-bit byte"
            )
        expected, self._next = self._next, _Next.COMMAND
        if expected is _Next.REST:
            self._line_end(line, self._command)
            return
        if expected is _Next.DONE and line.upper() == b"DONE":
            return
        if expected is _Next.SASL and _SASL_RESPONSE.fullmatch(line):
            # The server asked for it, and base64 has no space, which a command needs after
            # its tag. Another response needs another continuation request.
            return
        command = check_command(line, self.allowed)
        self._sasl = False
        self._line_end(line, command)

    def _line_end(self, line: bytes, command: str) -> None:
        """Work out what follows a line of a command: literal data, or the next line.

        Args:
            line: The line, without its CRLF.
            command: The command the line belongs to.

        Raises:
            ReadOnlyViolation: If the line ends in a non-synchronizing literal, ``{n+}``.
        """
        literal = _LITERAL.search(line)
        if literal is None:
            if command == "IDLE":
                self._next = _Next.DONE
            elif command == "AUTHENTICATE":
                # Each response waits for the server's challenge; see continued().
                self._sasl = True
            return
        if literal[2]:
            raise ReadOnlyViolation(
                "refused a non-synchronizing literal ({n+}); the read-only session waits for "
                "the server to ask for each literal"
            )
        # The data goes through once the server asks for it; see continued().
        self._asked = int(literal[1])
        self._command = command


class GuardedConnection:
    """A mixin for an ``imaplib.IMAP4`` class that puts a :class:`WireGuard` on its send path.

    List it before the imaplib class: ``class Connection(GuardedConnection, imaplib.IMAP4)``.
    The guard exists before imaplib connects, so even the first ``CAPABILITY`` goes through it.

    A subclass sets :attr:`commands` to choose its allowlist. It stays None, which means
    :data:`ALLOWED_COMMANDS`, the read-only one, unless the subclass is one of the writable
    connections (#9), which set :data:`WRITE_COMMANDS`.

    Attributes:
        commands: The allowlist its guard is built with; None for the read-only one.
        wire_guard: The connection's guard.
    """

    commands: frozenset[str] | set[str] | None = None

    def __init__(self, *args: object, **kwargs: object) -> None:
        """Make the guard, then connect as the imaplib class does.

        Args:
            *args: The imaplib class's arguments.
            **kwargs: Its keyword arguments.
        """
        self.wire_guard = WireGuard(self.commands)
        super().__init__(*args, **kwargs)

    @property
    def writes_allowed(self) -> bool:
        """Whether its guard lets every command in :data:`WRITE_COMMANDS` through.

        The writable session asks before it takes a connection over, so a session that can
        write is never built on a read-only one, whatever its class.
        """
        return WRITE_COMMANDS <= self.wire_guard.allowlist

    def send(self, data: bytes) -> None:
        """Write to the server what the guard allows, and hold back the rest.

        Args:
            data: The bytes imaplib or IMAPClient wants to send.

        Raises:
            ReadOnlyViolation: If they hold a command that isn't allowed. Nothing is written.
        """
        ready = self.wire_guard.outgoing(data)
        if ready:
            super().send(ready)  # type: ignore[misc]

    def _get_response(self, *args: object, **kwargs: object) -> bytes | None:
        """Read a response as imaplib does, and pass any continuation request to the guard.

        imaplib and IMAPClient both wait for a continuation request through this method, and it
        returns None exactly when it reads one.

        Args:
            *args: imaplib's arguments.
            **kwargs: imaplib's keyword arguments.

        Returns:
            What imaplib returns: the response line, or None for a continuation request.
        """
        response = super()._get_response(*args, **kwargs)  # type: ignore[misc]
        if response is None:
            self.wire_guard.continued()
        return response
