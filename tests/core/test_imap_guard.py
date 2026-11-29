"""Tests for the wire guard: what it lets through, what it refuses, and how it reads the stream."""

import imaplib
from collections.abc import Callable

import pytest

from mail_archive.core.imap import ImapError
from mail_archive.core.imap_guard import (
    ALLOWED_COMMANDS,
    WRITE_COMMANDS,
    GuardedConnection,
    ReadOnlyViolation,
    WireGuard,
    check_command,
)
from tests.scripted_imap import ScriptedServer

# One line for each allowed command, and for each kind of FETCH the guard lets through, with
# the command name check_command() reports.
ALLOWED = [
    (b"A1 CAPABILITY", "CAPABILITY"),
    (b"A1 NOOP", "NOOP"),
    (b"A1 LOGOUT", "LOGOUT"),
    (b"A1 STARTTLS", "STARTTLS"),
    (b'A1 LOGIN "ines@example.com" "correct horse"', "LOGIN"),
    (b"A1 AUTHENTICATE XOAUTH2", "AUTHENTICATE"),
    (b"A1 ENABLE CONDSTORE", "ENABLE"),
    (b'A1 ID ("name" "mail-archive")', "ID"),
    (b"A1 NAMESPACE", "NAMESPACE"),
    (b'A1 LIST "" "*"', "LIST"),
    (b'A1 LIST "" "*" RETURN (SPECIAL-USE)', "LIST"),
    (b'A1 LSUB "" "*"', "LSUB"),
    (b'A1 STATUS "INBOX" (MESSAGES UIDNEXT UIDVALIDITY HIGHESTMODSEQ)', "STATUS"),
    (b'A1 EXAMINE "INBOX"', "EXAMINE"),
    (b'A1 EXAMINE "INBOX" (CONDSTORE)', "EXAMINE"),
    (b"A1 SEARCH ALL", "SEARCH"),
    (b"A1 UID SEARCH ALL", "UID SEARCH"),
    (b"A1 UID SEARCH RETURN (ALL) ALL", "UID SEARCH"),
    (b"A1 IDLE", "IDLE"),
    (b"A1 FETCH 1:* (FLAGS)", "FETCH"),
    (b"A1 FETCH $ FLAGS", "FETCH"),
    (b"A1 FETCH 1 ALL", "FETCH"),
    (b"A1 FETCH 1 FAST", "FETCH"),
    (b"A1 FETCH 1 FULL", "FETCH"),
    (b"A1 UID FETCH 1,3:5 (FLAGS MODSEQ X-GM-LABELS) (CHANGEDSINCE 42)", "UID FETCH"),
    (b"A1 UID FETCH 1:* (FLAGS) (CHANGEDSINCE 42 VANISHED)", "UID FETCH"),
    (
        b"A1 UID FETCH 7 (FLAGS INTERNALDATE RFC822.SIZE ENVELOPE BODYSTRUCTURE BODY.PEEK"
        b"[HEADER.FIELDS (REFERENCES LIST-UNSUBSCRIBE PRECEDENCE AUTO-SUBMITTED)])",
        "UID FETCH",
    ),
    (b"A1 UID FETCH 7 (FLAGS RFC822.SIZE BODY.PEEK[])", "UID FETCH"),
    (b"A1 UID FETCH 7 (RFC822.SIZE BODY.PEEK[HEADER] X-GM-MSGID)", "UID FETCH"),
    (b"A1 UID FETCH 7 BODY.PEEK[1.2.MIME]<0.512>", "UID FETCH"),
    (b'A1 UID FETCH 7 (BODY.PEEK[HEADER.FIELDS.NOT ("X-Spam" "]")])', "UID FETCH"),
    (b"A1 UID FETCH 7 (BINARY.PEEK[1] BINARY.SIZE[1])", "UID FETCH"),
    (b"A1 UID FETCH 7 (UID RFC822.HEADER RFC822.SIZE BODY X-GM-MSGID X-GM-THRID)", "UID FETCH"),
    (b"A1 UID FETCH 7 (EMAILID THREADID SAVEDATE)", "UID FETCH"),
    (b"a1 uid fetch 7 (flags body.peek[])", "UID FETCH"),
]

# Every command the ticket lists as refused, plain and UID forms, and every FETCH that sets
# \Seen.
REFUSED_WRITES = {
    "STORE": b"A1 STORE 1 +FLAGS (\\Seen)",
    "UID STORE": b"A1 UID STORE 1 +FLAGS.SILENT (\\Deleted)",
    "COPY": b'A1 COPY 1 "Archive"',
    "UID COPY": b'A1 UID COPY 1:3 "Archive"',
    "MOVE": b'A1 MOVE 1 "Trash"',
    "UID MOVE": b'A1 UID MOVE 1:3 "Trash"',
    "APPEND": b'A1 APPEND "INBOX" (\\Seen) {12}',
    "EXPUNGE": b"A1 EXPUNGE",
    "UID EXPUNGE": b"A1 UID EXPUNGE 1:3",
    "CREATE": b'A1 CREATE "Projects"',
    "DELETE": b'A1 DELETE "Projects"',
    "RENAME": b'A1 RENAME "Projects" "Old projects"',
    "SUBSCRIBE": b'A1 SUBSCRIBE "Projects"',
    "UNSUBSCRIBE": b'A1 UNSUBSCRIBE "Projects"',
    "SETACL": b'A1 SETACL "INBOX" "someone" "lrswipkxtecda"',
    "SELECT": b'A1 SELECT "INBOX"',
    "SELECT with CONDSTORE": b'A1 SELECT "INBOX" (CONDSTORE)',
    "FETCH RFC822": b"A1 FETCH 1 RFC822",
    "UID FETCH RFC822": b"A1 UID FETCH 1 (FLAGS RFC822)",
    "FETCH RFC822.TEXT": b"A1 FETCH 1 (RFC822.TEXT)",
    "UID FETCH RFC822.TEXT": b"A1 UID FETCH 1 RFC822.TEXT",
    "FETCH BODY[]": b"A1 FETCH 1 (BODY[])",
    "UID FETCH BODY[]": b"A1 UID FETCH 1 (FLAGS BODY[])",
    "UID FETCH BODY[TEXT]": b"A1 UID FETCH 1 BODY[TEXT]",
    "UID FETCH BODY[HEADER]": b"A1 UID FETCH 1 (BODY[HEADER])",
    "UID FETCH BODY[HEADER.FIELDS]": b"A1 UID FETCH 1 (BODY[HEADER.FIELDS (SUBJECT)])",
    "FETCH BODY[1.2]": b"A1 FETCH 1 (BODY[1.2])",
    "UID FETCH BODY[] partial": b"A1 UID FETCH 1 BODY[]<0.100>",
    "FETCH BINARY[1]": b"A1 FETCH 1 (BINARY[1])",
    "UID FETCH BINARY[1]": b"A1 UID FETCH 1 BINARY[1]<0.10>",
    "UID FETCH PEEK and not": b"A1 UID FETCH 1 (BODY.PEEK[HEADER] BODY[TEXT])",
    "UID FETCH in lowercase": b"a1 uid fetch 1 (flags body[])",
}

# Lines refused because they aren't on the allowlist, or can't be read as allowed commands.
REFUSED_OTHERS = {
    "CHECK": b"A1 CHECK",
    "CLOSE": b"A1 CLOSE",
    "UNSELECT": b"A1 UNSELECT",
    "XLIST": b'A1 XLIST "" "*"',
    "GETQUOTAROOT": b'A1 GETQUOTAROOT "INBOX"',
    "UID SORT": b"A1 UID SORT (DATE) UTF-8 ALL",
    "an unknown command": b"A1 XYZZY",
    "UID alone": b"A1 UID",
    "UID with an unknown command": b"A1 UID XYZZY 1",
    "no command": b"A1",
    "an empty line": b"",
    "a leading space": b" A1 NOOP",
    "two spaces after the tag": b"A1  NOOP",
    "a tag with a quote": b'A"1 NOOP',
    "a continuation as a command": b"+ go ahead",
    "a FETCH without a sequence set": b"A1 FETCH (FLAGS)",
    "a FETCH with sequence number 0": b"A1 FETCH 0 (FLAGS)",
    "a FETCH with an unknown item": b"A1 UID FETCH 1 (FLAGS PREVIEW)",
    "a FETCH of BODY.PEEK without a section": b"A1 UID FETCH 1 BODY.PEEK",
    "a FETCH of an unknown section item": b"A1 UID FETCH 1 X-MAGIC[1]",
    "a FETCH with an unknown modifier": b"A1 UID FETCH 1 (FLAGS) (PARTIAL 1:5)",
    "a FETCH with a bad CHANGEDSINCE": b"A1 UID FETCH 1 (FLAGS) (CHANGEDSINCE x)",
    "a FETCH whose items aren't closed": b"A1 UID FETCH 1 (FLAGS",
    "a FETCH with an unclosed section": b"A1 UID FETCH 1 (BODY.PEEK[HEADER)",
    "a FETCH with two spaces between items": b"A1 UID FETCH 1 (FLAGS  UID)",
    "a FETCH with text after its items": b"A1 UID FETCH 1 (FLAGS) junk",
    "a FETCH whose items go on in a literal": b"A1 UID FETCH 1 (BODY.PEEK[HEADER.FIELDS {7}",
}


@pytest.mark.parametrize(("line", "name"), ALLOWED, ids=[line.decode() for line, _ in ALLOWED])
def test_allowed_commands_pass(line: bytes, name: str) -> None:
    """Each allowed command is named, and the guard lets its line through whole."""
    assert check_command(line) == name
    assert WireGuard().outgoing(line + b"\r\n") == line + b"\r\n"


def test_every_allowed_command_has_a_test() -> None:
    """The allowlist is exactly what the tests above let through."""
    assert {name for _, name in ALLOWED} == ALLOWED_COMMANDS


@pytest.mark.parametrize("line", REFUSED_WRITES.values(), ids=REFUSED_WRITES.keys())
def test_writes_and_marking_read_are_refused(line: bytes) -> None:
    """A command that changes the server, or a FETCH that sets \\Seen, raises."""
    with pytest.raises(ReadOnlyViolation):
        check_command(line)


@pytest.mark.parametrize("line", REFUSED_OTHERS.values(), ids=REFUSED_OTHERS.keys())
def test_other_commands_and_malformed_lines_are_refused(line: bytes) -> None:
    """Anything not on the allowlist, or not readable as an allowed command, raises."""
    with pytest.raises(ReadOnlyViolation):
        check_command(line)


@pytest.mark.parametrize(
    "line",
    [*REFUSED_WRITES.values(), *REFUSED_OTHERS.values()],
    ids=[*REFUSED_WRITES, *REFUSED_OTHERS],
)
def test_a_refused_line_releases_nothing(line: bytes) -> None:
    """The guard raises on a refused line instead of returning any of it to write."""
    guard = WireGuard()
    with pytest.raises(ReadOnlyViolation):
        guard.outgoing(line + b"\r\n")


def test_messages_name_known_commands_and_quote_nothing_else() -> None:
    """A refusal names a command it knows, but never repeats words it doesn't know."""
    with pytest.raises(ReadOnlyViolation, match="STORE, which changes the server"):
        check_command(b"A1 UID STORE 1 +FLAGS (\\Deleted)")
    with pytest.raises(ReadOnlyViolation, match="EXAMINE"):
        check_command(b'A1 SELECT "INBOX"')
    with pytest.raises(ReadOnlyViolation, match=r"BODY\[\.\.\.\] without \.PEEK") as caught:
        check_command(b"A1 UID FETCH 1 BODY[HEADER.FIELDS (X-SECRET-HEADER)]")
    assert "X-SECRET" not in str(caught.value)
    # A password line misread as a command: none of it appears in the message.
    with pytest.raises(ReadOnlyViolation) as caught:
        check_command(b"Tr0ub4dor hunter2 swordfish")
    for word in ("Tr0ub4dor", "HUNTER2", "hunter2", "swordfish"):
        assert word not in str(caught.value)


def test_the_violation_is_not_a_server_error() -> None:
    """Code that handles IMAP errors can't swallow a refusal, and imaplib can't wrap one."""
    assert not issubclass(ReadOnlyViolation, ImapError)
    assert not issubclass(ReadOnlyViolation, OSError)
    assert not issubclass(ReadOnlyViolation, imaplib.IMAP4.error)


def test_a_line_is_held_until_its_crlf() -> None:
    """Nothing of a line is released before its end arrives, however it is split."""
    guard = WireGuard()
    assert guard.outgoing(b"A1 UID SEARCH ALL") == b""
    assert guard.outgoing(b"\r") == b""
    assert guard.outgoing(b"\n") == b"A1 UID SEARCH ALL\r\n"


def test_a_line_sent_byte_by_byte_comes_out_whole() -> None:
    """Fed one byte at a time, allowed lines come out unchanged."""
    guard = WireGuard()
    stream = b"A1 NOOP\r\nA2 UID FETCH 1:* (FLAGS)\r\nA3 LOGOUT\r\n"
    released = b"".join(guard.outgoing(stream[i : i + 1]) for i in range(len(stream)))
    assert released == stream


def test_a_refused_line_sent_byte_by_byte_raises_at_its_end() -> None:
    """Every byte before the LF is held, and the LF raises."""
    guard = WireGuard()
    line = b"A1 UID STORE 1 +FLAGS (\\Deleted)\r"
    for i in range(len(line)):
        assert guard.outgoing(line[i : i + 1]) == b""
    with pytest.raises(ReadOnlyViolation):
        guard.outgoing(b"\n")


def test_two_allowed_commands_in_one_send() -> None:
    """Several whole lines in one send are released together."""
    data = b"A1 NOOP\r\nA2 CAPABILITY\r\n"
    assert WireGuard().outgoing(data) == data


def test_an_allowed_line_isnt_released_beside_a_refused_one() -> None:
    """When one line in a send is refused, none of the send is written."""
    guard = WireGuard()
    with pytest.raises(ReadOnlyViolation):
        guard.outgoing(b"A1 NOOP\r\nA2 EXPUNGE\r\n")


def test_after_a_refusal_nothing_is_sent() -> None:
    """A refusal is final: even allowed commands raise afterwards."""
    guard = WireGuard()
    with pytest.raises(ReadOnlyViolation):
        guard.outgoing(b"A1 EXPUNGE\r\n")
    for data in (b"A2 NOOP\r\n", b"A3 LOGOUT\r\n", b""):
        with pytest.raises(ReadOnlyViolation, match="anything more"):
            guard.outgoing(data)


@pytest.mark.parametrize(
    "data",
    [
        b"A1 NOOP\nA2 UID STORE 1 +FLAGS (\\Deleted)\r\n",
        b"A1 NOOP\rA2 UID STORE 1 +FLAGS (\\Deleted)\r\n",
        b"A1 NOOP\x00A2 UID STORE 1 +FLAGS (\\Deleted)\r\n",
        b"A1 NOOP\n",
    ],
    ids=["bare LF", "bare CR", "NUL", "a lone LF"],
)
def test_lines_that_a_server_could_split_are_refused(data: bytes) -> None:
    """A bare CR or LF, or a NUL, could start a second command on a lenient server."""
    with pytest.raises(ReadOnlyViolation):
        WireGuard().outgoing(data)


def test_a_crlf_inside_a_quoted_string_starts_a_checked_line() -> None:
    """A password that smuggles CRLF in can't slip a command past: the next line is checked."""
    guard = WireGuard()
    with pytest.raises(ReadOnlyViolation):
        guard.outgoing(b'A1 LOGIN user "x\r\nA2 DELETE INBOX\r\n"\r\n')


@pytest.mark.parametrize(
    "separator",
    [b"\x0b", b"\x0c", b"\x1c", b"\x1d", b"\x1e", b"\x7f", b"\x85", b"\xc2\x85", b"\xe2\x80\xa8"],
    ids=["VT", "FF", "FS", "GS", "RS", "DEL", "NEL byte", "NEL in UTF-8", "U+2028 in UTF-8"],
)
def test_other_line_breaks_are_refused_outside_literals(separator: bytes) -> None:
    """Some parsers end a line at these too, so none may appear in a command line."""
    with pytest.raises(ReadOnlyViolation):
        WireGuard().outgoing(b"A1 SEARCH ALL" + separator + b"A2 DELETE Trash\r\n")


def test_a_tab_may_appear_in_a_line() -> None:
    """A tab is no line break, and IMAP allows it in a quoted string."""
    line = b'A1 STATUS "Tabbed\tfolder" (MESSAGES)\r\n'
    assert WireGuard().outgoing(line) == line


def test_literal_data_may_hold_any_byte() -> None:
    """Literal data isn't a command line, so control characters and 8-bit bytes pass in it."""
    guard = WireGuard()
    guard.outgoing(b"A1 UID SEARCH CHARSET UTF-8 TEXT {6}\r\n")
    guard.continued()
    assert guard.outgoing(b"\x0b\x85\xc3\xa9\x00\r") == b"\x0b\x85\xc3\xa9\x00\r"
    assert guard.outgoing(b"\r\n") == b"\r\n"


def test_literal_data_waits_for_the_servers_request() -> None:
    """Until the server asks for a literal, the next bytes are read as a command."""
    guard = WireGuard()
    assert guard.outgoing(b"A1 LOGIN {33}\r\n") == b"A1 LOGIN {33}\r\n"
    with pytest.raises(ReadOnlyViolation):
        guard.outgoing(b"A2 UID STORE 1 +FLAGS (\\Seen)\r\n")


def test_literal_data_passes_unread_once_the_server_asks() -> None:
    """After a continuation request, literal bytes pass, CRLFs and command-like text included."""
    guard = WireGuard()
    data = b"x\r\nA2 UID STORE 1 +FLAGS (\\Seen)\r\n"
    assert guard.outgoing(b"A1 LOGIN user {%d}\r\n" % len(data)) == b"A1 LOGIN user {%d}\r\n" % (
        len(data)
    )
    guard.continued()
    assert guard.outgoing(data) == data
    assert guard.outgoing(b"\r\n") == b"\r\n"
    # The command is over, so the next line is checked again.
    with pytest.raises(ReadOnlyViolation):
        guard.outgoing(b"A3 EXPUNGE\r\n")


def test_a_command_with_several_literals() -> None:
    """The rest of a line after a literal can hold another literal."""
    guard = WireGuard()
    assert guard.outgoing(b"A1 LOGIN {4}\r\n") == b"A1 LOGIN {4}\r\n"
    guard.continued()
    assert guard.outgoing(b"user") == b"user"
    assert guard.outgoing(b" {8}\r\n") == b" {8}\r\n"
    guard.continued()
    assert guard.outgoing(b"pass\r\nAB\r\n") == b"pass\r\nAB\r\n"
    assert guard.outgoing(b"A2 NOOP\r\n") == b"A2 NOOP\r\n"


def test_a_literal8_waits_like_a_literal() -> None:
    """``~{n}`` (literal8) also needs the server's request."""
    guard = WireGuard()
    guard.outgoing(b"A1 UID SEARCH CHARSET UTF-8 TEXT ~{4}\r\n")
    with pytest.raises(ReadOnlyViolation):
        guard.outgoing(b"A2 X\r\n")


def test_a_late_continuation_doesnt_open_a_literal() -> None:
    """Once the client has sent more, a continuation request can't turn bytes into data."""
    guard = WireGuard()
    guard.outgoing(b"A1 LOGIN {5}\r\nA2 NOOP\r\n")
    guard.continued()
    with pytest.raises(ReadOnlyViolation):
        guard.outgoing(b"A3 EXPUNGE\r\n")


def test_an_unrequested_continuation_changes_nothing() -> None:
    """A continuation request with no literal waiting doesn't let anything through."""
    guard = WireGuard()
    guard.outgoing(b"A1 NOOP\r\n")
    guard.continued()
    with pytest.raises(ReadOnlyViolation):
        guard.outgoing(b"A2 EXPUNGE\r\n")


@pytest.mark.parametrize(
    "data",
    [b"A1 LOGIN {5+}\r\n", b"A1 UID SEARCH TEXT ~{5+}\r\n"],
    ids=["LITERAL+", "literal8"],
)
def test_non_synchronizing_literals_are_refused(data: bytes) -> None:
    """A ``{n+}`` literal goes out unasked, so a server that rejects its line would run it."""
    with pytest.raises(ReadOnlyViolation, match="non-synchronizing"):
        WireGuard().outgoing(data)


def test_a_non_synchronizing_literal_after_a_literal_is_refused() -> None:
    """The rest of a line after literal data can't hold a ``{n+}`` either."""
    guard = WireGuard()
    guard.outgoing(b"A1 LOGIN {4}\r\n")
    guard.continued()
    guard.outgoing(b"user")
    with pytest.raises(ReadOnlyViolation):
        guard.outgoing(b" {8+}\r\n")


def test_sasl_responses_pass_after_authenticate() -> None:
    """After AUTHENTICATE, each challenge lets one response through: base64, empty, or ``*``."""
    guard = WireGuard()
    guard.outgoing(b"A1 AUTHENTICATE PLAIN\r\n")
    for response in (b"AGluZXMAY29ycmVjdCBob3JzZQ==\r\n", b"\r\n", b"*\r\n"):
        guard.continued()
        assert guard.outgoing(response) == response
    assert guard.outgoing(b"A2 CAPABILITY\r\n") == b"A2 CAPABILITY\r\n"
    with pytest.raises(ReadOnlyViolation):
        guard.outgoing(b"A3 EXPUNGE\r\n")


def test_a_sasl_response_waits_for_the_servers_challenge() -> None:
    """Before the server asks, a line after AUTHENTICATE is read as a command."""
    guard = WireGuard()
    guard.outgoing(b"A1 AUTHENTICATE PLAIN\r\n")
    with pytest.raises(ReadOnlyViolation):
        guard.outgoing(b"AGluZXM=\r\n")


def test_one_challenge_lets_one_response_through() -> None:
    """A second line after one challenge is read as a command."""
    guard = WireGuard()
    guard.outgoing(b"A1 AUTHENTICATE PLAIN\r\n")
    guard.continued()
    guard.outgoing(b"AGluZXM=\r\n")
    with pytest.raises(ReadOnlyViolation):
        guard.outgoing(b"QUJD\r\n")


@pytest.mark.parametrize(
    "line",
    [b"A2\tUID\tEXPUNGE\t1:*", b"A2\x0bEXPUNGE", b"AGluZXM= x", b"AG-lu"],
    ids=["tabs", "a vertical tab", "a space", "not base64"],
)
def test_a_sasl_response_must_be_base64(line: bytes) -> None:
    """Even after a challenge, a line that isn't base64 or ``*`` is read as a command."""
    guard = WireGuard()
    guard.outgoing(b"A1 AUTHENTICATE PLAIN\r\n")
    guard.continued()
    with pytest.raises(ReadOnlyViolation):
        guard.outgoing(line + b"\r\n")


def test_a_challenge_after_another_command_lets_nothing_through() -> None:
    """Once the client has moved on from AUTHENTICATE, a continuation request is ignored."""
    guard = WireGuard()
    guard.outgoing(b"A1 AUTHENTICATE PLAIN\r\n")
    guard.outgoing(b"A2 NOOP\r\n")
    guard.continued()
    with pytest.raises(ReadOnlyViolation):
        guard.outgoing(b"AGluZXM=\r\n")


def test_a_command_after_authenticate_is_still_checked() -> None:
    """A line with a space is a command, even straight after AUTHENTICATE."""
    guard = WireGuard()
    guard.outgoing(b"A1 AUTHENTICATE PLAIN\r\n")
    with pytest.raises(ReadOnlyViolation):
        guard.outgoing(b"A2 UID STORE 1 +FLAGS (\\Seen)\r\n")


def test_done_ends_an_idle() -> None:
    """DONE passes after IDLE, in any case."""
    guard = WireGuard()
    for done in (b"DONE\r\n", b"done\r\n"):
        assert guard.outgoing(b"A1 IDLE\r\n") == b"A1 IDLE\r\n"
        assert guard.outgoing(done) == done


def test_done_without_idle_is_refused() -> None:
    """DONE isn't a command, so it's refused anywhere but after IDLE."""
    with pytest.raises(ReadOnlyViolation):
        WireGuard().outgoing(b"DONE\r\n")


def test_a_command_instead_of_done_is_checked() -> None:
    """After IDLE, anything but DONE is read as a command."""
    guard = WireGuard()
    guard.outgoing(b"A1 IDLE\r\n")
    assert guard.outgoing(b"A2 NOOP\r\n") == b"A2 NOOP\r\n"
    guard.outgoing(b"A3 IDLE\r\n")
    with pytest.raises(ReadOnlyViolation):
        guard.outgoing(b"A4 EXPUNGE\r\n")


class _Connection(GuardedConnection, imaplib.IMAP4):
    """A guarded imaplib connection to a scripted server."""

    def __init__(self, server: ScriptedServer) -> None:
        self.server = server
        super().__init__("imap.example.test", 143)

    def _create_socket(self, timeout: float | None) -> ScriptedServer:  # type: ignore[override]
        return self.server


def _examined() -> tuple[_Connection, ScriptedServer]:
    """Connect, log in and examine INBOX, as imaplib does on its own."""
    server = ScriptedServer()
    connection = _Connection(server)
    connection.login("ines", "correct horse")
    connection.select("INBOX", readonly=True)
    return connection, server


@pytest.mark.parametrize(
    "write",
    [
        lambda c: c.store("1", "+FLAGS", "(\\Seen)"),
        lambda c: c.copy("1", "Archive"),
        lambda c: c._simple_command("MOVE", "1", "Archive"),
        lambda c: c.expunge(),
        lambda c: c.append("INBOX", "", None, b"Subject: hi\r\n\r\nHello\r\n"),
        lambda c: c.create("Projects"),
        lambda c: c.delete("Projects"),
        lambda c: c.rename("Projects", "Old"),
        lambda c: c.subscribe("Projects"),
        lambda c: c.unsubscribe("Projects"),
        lambda c: c.setacl("INBOX", "someone", "lr"),
        lambda c: c.select("INBOX"),
        lambda c: c.uid("STORE", "1", "+FLAGS", "(\\Deleted)"),
        lambda c: c.uid("COPY", "1", "Archive"),
        lambda c: c.uid("MOVE", "1", "Archive"),
        lambda c: c.uid("EXPUNGE", "1"),
        lambda c: c.fetch("1", "(RFC822)"),
        lambda c: c.uid("FETCH", "1", "(BODY[])"),
    ],
    ids=[
        "store",
        "copy",
        "move",
        "expunge",
        "append",
        "create",
        "delete",
        "rename",
        "subscribe",
        "unsubscribe",
        "setacl",
        "select",
        "uid store",
        "uid copy",
        "uid move",
        "uid expunge",
        "fetch rfc822",
        "uid fetch body[]",
    ],
)
def test_imaplib_writes_never_reach_the_socket(write: Callable[[_Connection], object]) -> None:
    """Every imaplib method that writes raises before a byte of its command is sent."""
    connection, server = _examined()
    sent = bytes(server.received)
    with pytest.raises(ReadOnlyViolation):
        write(connection)
    assert bytes(server.received) == sent


def test_imaplib_reads_get_through() -> None:
    """imaplib's read-only commands reach the server through the guard."""
    connection, server = _examined()
    connection.status("INBOX", "(MESSAGES)")
    connection.uid("SEARCH", "ALL")
    connection.noop()
    connection.logout()
    assert server.commands == ["LOGIN", "EXAMINE", "STATUS", "UID SEARCH", "NOOP", "LOGOUT"]


def test_a_literal_goes_out_when_the_server_asks_for_it() -> None:
    """imaplib's literal waits for the server's continuation, which the guard sees too."""
    server = ScriptedServer()
    connection = _Connection(server)
    connection.literal = b"correct horse"
    connection._simple_command("LOGIN", "ines")
    assert server.received.endswith(b"LOGIN ines {13}\r\ncorrect horse\r\n")


def test_after_a_refused_literal_the_next_bytes_are_checked() -> None:
    """When the server refuses a literal, what the client sends next is read as a command."""
    server = ScriptedServer(accept_literals=False)
    connection = _Connection(server)
    connection.literal = b"A9 EXPUNGE"
    typ, _ = connection._simple_command("LOGIN", "ines")
    assert typ == "NO"
    sent = bytes(server.received)
    with pytest.raises(ReadOnlyViolation):
        connection.send(b"A9 EXPUNGE\r\n")
    assert bytes(server.received) == sent


def test_the_guard_checks_the_first_command() -> None:
    """The guard exists before imaplib connects, so the opening CAPABILITY went through it."""
    server = ScriptedServer(capabilities="IMAP4rev1", greeting=b"* OK ready\r\n")
    connection = _Connection(server)
    assert server.commands == ["CAPABILITY"]
    with pytest.raises(ReadOnlyViolation):
        connection.send(b"A1 EXPUNGE\r\n")


# --- The write allowlist (#9) ------------------------------------------------------------

# Each command the writable connection may send, with the name check_command() reports.
WRITES = [
    (b'A1 SELECT "INBOX"', "SELECT"),
    (b'A1 SELECT "INBOX" (CONDSTORE)', "SELECT"),
    (b"A1 UID STORE 1:3 +FLAGS.SILENT (\\Seen)", "UID STORE"),
    (b"A1 UID STORE 7 -FLAGS.SILENT (\\Flagged)", "UID STORE"),
    (b"A1 UID STORE 7 +X-GM-LABELS.SILENT (Receipts)", "UID STORE"),
    (b'A1 UID MOVE 1:3 "Trash"', "UID MOVE"),
    (b'A1 UID COPY 1:3 "Archive"', "UID COPY"),
    (b"A1 UID EXPUNGE 1:3", "UID EXPUNGE"),
    (b'A1 APPEND "INBOX" (\\Seen) {12}', "APPEND"),
]

# The lines that stay refused on the write allowlist: a plain EXPUNGE, CLOSE, the writes by
# sequence number, the folder commands, and a FETCH that marks mail read.
STILL_REFUSED = {
    "EXPUNGE": b"A1 EXPUNGE",
    "CLOSE": b"A1 CLOSE",
    "STORE by sequence number": b"A1 STORE 1 +FLAGS (\\Deleted)",
    "COPY by sequence number": b'A1 COPY 1 "Archive"',
    "MOVE by sequence number": b'A1 MOVE 1 "Trash"',
    "DELETE": b'A1 DELETE "Projects"',
    "CREATE": b'A1 CREATE "Projects"',
    "RENAME": b'A1 RENAME "a" "b"',
    "SETACL": b'A1 SETACL "INBOX" "someone" "lrswipkxtecda"',
    "UID REPLACE": b'A1 UID REPLACE 1 "INBOX" {12}',
    "FETCH BODY[] without PEEK": b"A1 UID FETCH 1 (BODY[])",
    "FETCH RFC822": b"A1 UID FETCH 1 RFC822",
}

# Each UID-scoped write on the write allowlist, with %s where its UID set goes.
UID_WRITES = {
    "UID STORE": b"A1 UID STORE %s +FLAGS.SILENT (\\Deleted)",
    "UID MOVE": b'A1 UID MOVE %s "Trash"',
    "UID COPY": b'A1 UID COPY %s "Archive"',
    "UID EXPUNGE": b"A1 UID EXPUNGE %s",
}

# Sets that leave the server to pick the UIDs, up to every message in the folder: "*", the
# folder's last UID, anywhere in the set, or "$", a search result the server saved (RFC 5182).
EVERY_MESSAGE = [b"*", b"1:*", b"5:*", b"*:5", b"1,3:*", b"*:*", b"*,1", b"1:3,*,7", b"$"]

# Sets that name each UID: as the adapter writes them, and in the other orders RFC 9051 allows.
NAMED = [b"7", b"1:3", b"1:3,7", b"3:1", b"2,4:7,9,12", b"4294967295"]

# Sets that can't be read as a set of UIDs.
UNREADABLE = {
    "an empty set": b"",
    "zero": b"0",
    "a range from zero": b"0:3",
    "a leading zero": b"07",
    "a sign": b"+7",
    "a negative number": b"-1",
    "a range without an end": b"1:",
    "a range without a start": b":3",
    "a range of three": b"1:3:5",
    "two commas": b"1,,3",
    "a trailing comma": b"1:3,",
    "a semicolon": b"1;3",
    "$ in a list": b"1,$",
    "$ in a range": b"$:5",
    "a quoted set": b'"1:3"',
    "a parenthesized set": b"(1:3)",
    "a literal": b"{3}",
    "a search key": b"ALL",
    "a UID past 32 bits": b"4294967296",
    "a range past 32 bits": b"1:4294967296",
    "a number of 5,000 digits": b"9" * 5000,
}

# Writes whose set isn't where the guard reads it: the word after the name, followed by a space
# and the rest of the command, except in a UID EXPUNGE, which ends with it.
MISPLACED = {
    "UID EXPUNGE without a set": b"A1 UID EXPUNGE",
    "UID EXPUNGE with a word after its set": b"A1 UID EXPUNGE 1:3 *",
    "UID EXPUNGE with a space after its set": b"A1 UID EXPUNGE 1:3 ",
    "UID STORE with nothing after its set": b"A1 UID STORE 1:3",
    "UID MOVE with nothing after its set": b"A1 UID MOVE 7",
    "UID COPY without a set": b'A1 UID COPY "Archive"',
    "UID STORE with a tab after its set": b"A1 UID STORE 1:3\t+FLAGS (\\Deleted)",
    "UID MOVE with a tab in its set": b'A1 UID MOVE 1:3\t5:* "Trash"',
}

# Reads that name every message, which both allowlists still let through.
READS_OF_EVERY_MESSAGE = [
    (b"A1 UID FETCH 1:* (FLAGS)", "UID FETCH"),
    (b"A1 FETCH 1:* (FLAGS)", "FETCH"),
    (b"A1 UID FETCH * (UID)", "UID FETCH"),
    (b"A1 UID FETCH $ (FLAGS)", "UID FETCH"),
    (b"A1 UID SEARCH UID 1:*", "UID SEARCH"),
    (b"A1 UID SEARCH RETURN (SAVE) ALL", "UID SEARCH"),
]


@pytest.mark.parametrize(("line", "name"), WRITES, ids=[line.decode() for line, _ in WRITES])
def test_the_write_allowlist_passes_the_writes(line: bytes, name: str) -> None:
    """Each write the session makes passes on the write allowlist, and the guard sends it."""
    assert check_command(line, WRITE_COMMANDS) == name
    assert WireGuard(WRITE_COMMANDS).outgoing(line + b"\r\n") == line + b"\r\n"


def test_every_write_command_has_a_test() -> None:
    """The write allowlist is exactly the read-only one plus what the tests above let through."""
    assert WRITE_COMMANDS == ALLOWED_COMMANDS | {name for _, name in WRITES}


@pytest.mark.parametrize("line", STILL_REFUSED.values(), ids=STILL_REFUSED.keys())
def test_the_write_allowlist_still_refuses_the_rest(line: bytes) -> None:
    """A plain EXPUNGE, CLOSE, a write by sequence number and a FETCH that marks mail read are
    refused on the write allowlist too (D9, invariant 2)."""
    with pytest.raises(ReadOnlyViolation):
        check_command(line, WRITE_COMMANDS)
    with pytest.raises(ReadOnlyViolation):
        WireGuard(WRITE_COMMANDS).outgoing(line + b"\r\n")


def test_a_refused_expunge_says_why_it_isnt_uid_scoped() -> None:
    """The refusal names UID EXPUNGE, so a bug that sent one reads what to send instead."""
    with pytest.raises(ReadOnlyViolation, match="UID EXPUNGE"):
        check_command(b"A1 EXPUNGE", WRITE_COMMANDS)
    with pytest.raises(ReadOnlyViolation, match="expunges a folder it closes"):
        check_command(b"A1 CLOSE", WRITE_COMMANDS)


def test_every_uid_write_has_its_set_read() -> None:
    """Each UID command the write allowlist adds is one of the writes whose set is read below."""
    added = {name for name in WRITE_COMMANDS - ALLOWED_COMMANDS if name.startswith("UID ")}
    assert added == UID_WRITES.keys()


@pytest.mark.parametrize("uids", EVERY_MESSAGE, ids=[uids.decode() for uids in EVERY_MESSAGE])
@pytest.mark.parametrize(("name", "write"), UID_WRITES.items(), ids=UID_WRITES.keys())
def test_a_write_whose_set_can_name_every_message_is_refused(
    name: str, write: bytes, uids: bytes
) -> None:
    """A UID write whose set holds "*", or is "$", is refused, and the guard sends none of it
    (D9, invariant 2): UID EXPUNGE 1:* would be a plain EXPUNGE."""
    line = write % uids
    refusal = f"refused a {name} whose UID set .+, so the set can name every message"
    with pytest.raises(ReadOnlyViolation, match=refusal):
        check_command(line, WRITE_COMMANDS)
    guard = WireGuard(WRITE_COMMANDS)
    # Not even the allowed NOOP sent with it goes out, nor anything after it.
    with pytest.raises(ReadOnlyViolation, match=refusal):
        guard.outgoing(b"A0 NOOP\r\n" + line + b"\r\n")
    with pytest.raises(ReadOnlyViolation, match="anything more"):
        guard.outgoing(b"A2 NOOP\r\n")


@pytest.mark.parametrize("uids", NAMED, ids=[uids.decode() for uids in NAMED])
@pytest.mark.parametrize(("name", "write"), UID_WRITES.items(), ids=UID_WRITES.keys())
def test_a_write_that_names_its_uids_passes(name: str, write: bytes, uids: bytes) -> None:
    """The same writes with each UID named pass, and the guard sends them whole."""
    line = write % uids
    assert check_command(line, WRITE_COMMANDS) == name
    assert WireGuard(WRITE_COMMANDS).outgoing(line + b"\r\n") == line + b"\r\n"


@pytest.mark.parametrize("uids", UNREADABLE.values(), ids=UNREADABLE.keys())
@pytest.mark.parametrize(("name", "write"), UID_WRITES.items(), ids=UID_WRITES.keys())
def test_a_write_whose_set_cant_be_read_is_refused(name: str, write: bytes, uids: bytes) -> None:
    """A set that isn't a set of UIDs, as RFC 9051 writes one, is refused, so no server can read
    more into it than the guard did."""
    line = write % uids
    with pytest.raises(ReadOnlyViolation, match=f"refused a {name} whose UID set it couldn't read"):
        check_command(line, WRITE_COMMANDS)
    with pytest.raises(ReadOnlyViolation):
        WireGuard(WRITE_COMMANDS).outgoing(line + b"\r\n")


@pytest.mark.parametrize("line", MISPLACED.values(), ids=MISPLACED.keys())
def test_a_write_without_its_set_in_place_is_refused(line: bytes) -> None:
    """A write whose set is missing, or doesn't end where the command says it does, is refused."""
    with pytest.raises(ReadOnlyViolation, match="whose UID set it couldn't read"):
        check_command(line, WRITE_COMMANDS)
    with pytest.raises(ReadOnlyViolation):
        WireGuard(WRITE_COMMANDS).outgoing(line + b"\r\n")


def test_a_refused_set_says_it_can_name_every_message() -> None:
    """The refusal says why in words, and quotes nothing of the line but the command's name."""
    with pytest.raises(ReadOnlyViolation) as caught:
        check_command(b"A1 UID EXPUNGE 1:3,9:*", WRITE_COMMANDS)
    assert str(caught.value) == (
        'refused a UID EXPUNGE whose UID set holds "*": the server reads it as the folder\'s '
        "last UID, so the set can name every message; writes name their UIDs (D9)"
    )
    with pytest.raises(ReadOnlyViolation) as caught:
        check_command(b'A1 UID MOVE $ "Secret folder"', WRITE_COMMANDS)
    assert str(caught.value) == (
        'refused a UID MOVE whose UID set is "$": the server reads it as a search result it '
        "saved, so the set can name every message; writes name their UIDs (D9)"
    )


@pytest.mark.parametrize(
    "allowed", [ALLOWED_COMMANDS, WRITE_COMMANDS], ids=["read-only allowlist", "write allowlist"]
)
@pytest.mark.parametrize(
    ("line", "name"),
    READS_OF_EVERY_MESSAGE,
    ids=[line.decode() for line, _ in READS_OF_EVERY_MESSAGE],
)
def test_reads_of_every_message_still_pass(line: bytes, name: str, allowed: frozenset[str]) -> None:
    """Only writes must name their UIDs: a read of every message passes on either allowlist."""
    assert check_command(line, allowed) == name
    assert WireGuard(allowed).outgoing(line + b"\r\n") == line + b"\r\n"


class _Writable(_Connection):
    """A guarded imaplib connection on the write allowlist, as the writable session's is."""

    commands = WRITE_COMMANDS


def _selected() -> tuple[_Writable, ScriptedServer]:
    """Connect on the write allowlist, log in and select INBOX read-write."""
    server = ScriptedServer()
    connection = _Writable(server)
    connection.login("ines", "correct horse")
    connection.select("INBOX")
    return connection, server


@pytest.mark.parametrize(
    "write",
    [
        lambda c: c.uid("STORE", "1:*", "+FLAGS.SILENT", "(\\Deleted)"),
        lambda c: c.uid("MOVE", "*", '"Trash"'),
        lambda c: c.uid("COPY", "5:*", '"Archive"'),
        lambda c: c.uid("EXPUNGE", "1:*"),
        lambda c: c.uid("EXPUNGE", "$"),
    ],
    ids=["uid store 1:*", "uid move *", "uid copy 5:*", "uid expunge 1:*", "uid expunge $"],
)
def test_imaplib_writes_of_every_message_never_reach_the_socket(
    write: Callable[[_Writable], object],
) -> None:
    """On the write allowlist, imaplib's UID writes that leave the server to pick the UIDs raise
    before a byte of them is sent."""
    connection, server = _selected()
    sent = bytes(server.received)
    with pytest.raises(ReadOnlyViolation, match="can name every message"):
        write(connection)
    assert bytes(server.received) == sent
    assert server.commands == ["LOGIN", "SELECT"]


def test_imaplib_writes_that_name_their_uids_reach_the_server() -> None:
    """The same writes, with each UID named, reach the server through the guard."""
    connection, server = _selected()
    connection.uid("STORE", "1:3,7", "+FLAGS.SILENT", "(\\Deleted)")
    connection.uid("MOVE", "1:3,7", '"Trash"')
    connection.uid("COPY", "1:3,7", '"Archive"')
    connection.uid("EXPUNGE", "1:3,7")
    assert server.commands == ["LOGIN", "SELECT", *UID_WRITES]


def test_the_read_only_allowlist_is_the_default() -> None:
    """A guard built without an allowlist is the read-only one, and each refusal names it."""
    guard = WireGuard()
    assert guard.allowed is None
    assert guard.allowlist == ALLOWED_COMMANDS
    assert WireGuard(WRITE_COMMANDS).allowlist == WRITE_COMMANDS
    with pytest.raises(ReadOnlyViolation, match="read-only allowlist"):
        check_command(b"A1 XYZZY")
    with pytest.raises(ReadOnlyViolation, match="write allowlist"):
        check_command(b"A1 XYZZY", WRITE_COMMANDS)


def test_a_guarded_connection_takes_its_classs_allowlist() -> None:
    """A connection class chooses its allowlist, and writes_allowed says which it got."""

    class Writable(_Connection):
        commands = WRITE_COMMANDS

    read_only = _Connection(ScriptedServer())
    assert read_only.writes_allowed is False
    writable = Writable(ScriptedServer())
    assert writable.writes_allowed is True
    writable.send(b"A1 UID STORE 1 +FLAGS.SILENT (\\Seen)\r\n")
    with pytest.raises(ReadOnlyViolation):
        writable.send(b"A1 EXPUNGE\r\n")
