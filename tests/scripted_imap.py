"""A scripted IMAP server behind a fake socket, for testing the guarded connection offline.

imaplib reads and writes a socket. :class:`ScriptedServer` stands in for that socket: it records
every byte the client writes, and answers each command at once from a short script, so a test
runs IMAPClient end to end with no network and no threads. Commands the script doesn't know get
a plain ``OK``, so a write that got past the guard would show up in :attr:`~ScriptedServer.commands`
instead of hanging the test.

    server = ScriptedServer()
    monkeypatch.setattr(socket, "create_connection", server.accept)
    client = GuardedIMAPClient("imap.example.test", 143, ssl=False)

It speaks only enough IMAP for those tests, and no TLS.

:func:`dovecot_header_fields` and :func:`cyrus_header_fields` answer
``BODY[HEADER.FIELDS (...)]`` as those servers pick fields, so a test can check what a reader
makes of each one's answer.
"""

import base64
import binascii
import io
import re
from collections.abc import Callable, Iterable

#: What the server announces before login.
CAPABILITIES = "IMAP4rev1 LITERAL+ ID ENABLE IDLE STARTTLS AUTH=PLAIN"

#: What it announces after login.
AFTER_LOGIN = (
    "IMAP4rev1 LITERAL+ ACL CONDSTORE ENABLE ESEARCH ID IDLE MOVE MULTIAPPEND NAMESPACE QUOTA "
    "SPECIAL-USE UIDPLUS UNSELECT AUTH=PLAIN"
)

#: The password LOGIN accepts: made up, for a server that exists only in the tests.
PASSWORD = "correct horse"  # noqa: S105

#: A password outside ASCII, which only AUTHENTICATE PLAIN can carry. It holds characters that
#: take two, three and four bytes in UTF-8. AUTHENTICATE PLAIN accepts it, or :data:`PASSWORD`.
NON_ASCII_PASSWORD = "córrect hörse 馬 𝄞"  # noqa: S105

_LITERAL = re.compile(rb"~?\{([0-9]+)(\+?)\}\Z")

type Reply = Callable[[str, bytes], bytes]


class ScriptedServer:
    """A fake socket that plays an IMAP server.

    Attributes:
        received: Every byte the client has sent.
        commands: Each command the server has read, by name in uppercase, such as
            ``"UID FETCH"``.
        sasl_responses: The lines a client sent in answer to an AUTHENTICATE challenge.
        replies: Replies to use instead of the script's, by command name. Each is called with
            the command's tag and its arguments, and returns the bytes to send.
        sasl_replies: Answers to the lines a client sends during AUTHENTICATE, used in turn
            instead of the script's. Each is called with the command's tag and the line, and
            returns the bytes to send. An answer that is a continuation request (``+``) asks
            for another line.
        closed: Whether the client closed the socket.
    """

    def __init__(
        self,
        *,
        capabilities: str = CAPABILITIES,
        after_login: str = AFTER_LOGIN,
        accept_literals: bool = True,
        after_greeting: bytes = b"",
        before_starttls: bytes = b"",
        after_starttls: bytes = b"",
        greeting: bytes | None = None,
    ) -> None:
        """Start a server that has sent its greeting.

        Args:
            capabilities: What it announces before login.
            after_login: What it announces after login.
            accept_literals: Whether it asks for a ``{n}`` literal, or refuses it with ``NO``.
            after_greeting: Plain text to send right after the greeting, as a man in the middle
                would.
            before_starttls: Plain text to send before the STARTTLS reply, likewise.
            after_starttls: Plain text to send right after the STARTTLS reply, likewise.
            greeting: The greeting, if not the usual one, which announces ``capabilities``.
        """
        self.capabilities = capabilities
        self.after_login = after_login
        self.accept_literals = accept_literals
        self.before_starttls = before_starttls
        self.after_starttls = after_starttls
        self.replies: dict[str, Reply] = {}
        self.sasl_replies: list[Reply] = []
        self.received = bytearray()
        self.commands: list[str] = []
        self.sasl_responses: list[bytes] = []
        self.closed = False
        self._input = bytearray()
        if greeting is None:
            greeting = b"* OK [CAPABILITY %s] Scripted server ready\r\n" % _b(capabilities)
        self._output = bytearray(greeting + after_greeting)
        self._parts: list[bytes] = []  # the command so far: its lines and literals
        self._literal = 0  # literal bytes still to read
        self._answering: tuple[str, str] | None = None  # ("sasl" or "idle", tag)
        self._mechanism = b""  # the last AUTHENTICATE's mechanism, in uppercase
        self._logged_in = False

    # The socket's methods that imaplib and IMAPClient use.

    def accept(self, *args: object, **kwargs: object) -> ScriptedServer:
        """Stand in for ``socket.create_connection``.

        Args:
            *args: The address and timeout, ignored.
            **kwargs: Ignored.

        Returns:
            The server, as the connected socket.
        """
        return self

    def sendall(self, data: bytes) -> None:
        """Receive bytes from the client, and answer every command they complete.

        Args:
            data: The bytes.
        """
        self.received += data
        self._input += data
        self._read()

    def recv(self, size: int) -> bytes:
        """Send the client what the server has to say; nothing more means the server hung up.

        Args:
            size: The most bytes to return.

        Returns:
            The next bytes, or ``b""`` when there is nothing to say.
        """
        chunk = bytes(self._output[:size])
        del self._output[:size]
        return chunk

    def makefile(self, mode: str) -> io.BytesIO:
        """Return a file, which imaplib keeps but doesn't read.

        Args:
            mode: Ignored.

        Returns:
            An empty file.
        """
        return io.BytesIO()

    def settimeout(self, value: float | None) -> None:
        """Ignore a timeout: the server answers at once.

        Args:
            value: Ignored.
        """

    def gettimeout(self) -> float | None:
        """Report no timeout.

        Returns:
            None.
        """
        return None

    def shutdown(self, how: int) -> None:
        """Note that the client is closing.

        Args:
            how: Ignored.
        """
        self.closed = True

    def close(self) -> None:
        """Note that the client closed the socket."""
        self.closed = True

    # Reading commands.

    def _read(self) -> None:
        """Read every whole command the client has sent, and queue the replies."""
        while True:
            if self._literal:
                if len(self._input) < self._literal:
                    return
                self._parts.append(bytes(self._input[: self._literal]))
                del self._input[: self._literal]
                self._literal = 0
                continue
            end = self._input.find(b"\r\n")
            if end < 0:
                return
            line = bytes(self._input[:end])
            del self._input[: end + 2]
            if self._answering is not None:
                self._answer(line)
                continue
            self._parts.append(line)
            literal = _LITERAL.search(line)
            if literal is None:
                parts, self._parts = self._parts, []
                self._command(parts)
            elif literal[2]:
                self._literal = int(literal[1])
            elif self.accept_literals:
                self._literal = int(literal[1])
                self._output += b"+ Ready for literal data\r\n"
            else:
                tag = self._parts[0].partition(b" ")[0]
                self._parts = []
                self._output += tag + b" NO The scripted server refuses literals\r\n"

    def _command(self, parts: list[bytes]) -> None:
        """Answer one whole command.

        Args:
            parts: Its lines and literals, in order.
        """
        tag, _, rest = parts[0].partition(b" ")
        word, _, args = rest.partition(b" ")
        name = word.decode("ascii", "replace").upper()
        if name == "UID":
            word, _, args = args.partition(b" ")
            name = f"UID {word.decode('ascii', 'replace').upper()}"
        self.commands.append(name)
        reply = self.replies.get(name)
        whole = b"".join(parts)
        self._output += (reply or self._script)(tag.decode("ascii", "replace"), whole)

    def _answer(self, line: bytes) -> None:
        """Take the line a client sends in answer to a continuation request.

        Unless :attr:`sasl_replies` holds the answer, a PLAIN response logs in only with one of
        the passwords the server takes, and any other mechanism's response logs in whatever it
        holds.

        Args:
            line: The line.
        """
        assert self._answering is not None
        kind, tag = self._answering
        self._answering = None
        if kind == "sasl":
            self.sasl_responses.append(line)
            if self.sasl_replies:
                answer = self.sasl_replies.pop(0)(tag, line)
                if answer.startswith(b"+"):
                    self._answering = ("sasl", tag)
                self._output += answer
                return
            if self._mechanism == b"PLAIN" and not _plain_accepted(line):
                self._output += b"%s NO [AUTHENTICATIONFAILED] Authentication failed.\r\n" % _b(tag)
                return
            self._logged_in = True
            self._output += b"%s OK [CAPABILITY %s] Logged in\r\n" % (_b(tag), _b(self.after_login))
        elif line.upper() == b"DONE":
            self._output += b"%s OK Idle completed\r\n" % _b(tag)
        else:
            self._output += b"%s BAD Expected DONE\r\n" % _b(tag)

    def _script(self, tag: str, command: bytes) -> bytes:
        """The scripted reply to a command.

        Args:
            tag: The command's tag.
            command: The whole command, its literals included.

        Returns:
            What the server sends back.
        """
        name = self.commands[-1]
        ok = b"%s OK %s completed\r\n" % (_b(tag), _b(name))
        if name == "CAPABILITY":
            announced = self.after_login if self._logged_in else self.capabilities
            return b"* CAPABILITY %s\r\n" % _b(announced) + ok
        if name == "LOGIN":
            if b'"%s"' % _b(PASSWORD) in command:
                self._logged_in = True
                return b"%s OK [CAPABILITY %s] Logged in\r\n" % (_b(tag), _b(self.after_login))
            return b"%s NO [AUTHENTICATIONFAILED] Authentication failed.\r\n" % _b(tag)
        if name == "AUTHENTICATE":
            self._answering = ("sasl", tag)
            self._mechanism = command.partition(b" AUTHENTICATE ")[2].strip().upper()
            return b"+ \r\n"
        if name == "IDLE":
            self._answering = ("idle", tag)
            return b"+ idling\r\n"
        if name == "STARTTLS":
            return (
                self.before_starttls
                + b"%s OK Begin TLS negotiation now\r\n" % _b(tag)
                + self.after_starttls
            )
        if name == "ENABLE":
            return b"* ENABLED CONDSTORE\r\n" + ok
        if name == "LOGOUT":
            return b"* BYE Logging out\r\n" + ok
        if name == "LIST":
            return (
                b'* LIST (\\HasNoChildren) "/" INBOX\r\n'
                b'* LIST (\\HasNoChildren \\Sent) "/" Sent\r\n' + ok
            )
        if name == "STATUS":
            folder = _first_argument(command.partition(b" STATUS ")[2])
            return (
                b"* STATUS %s (MESSAGES 2 UIDNEXT 9 UIDVALIDITY 7 HIGHESTMODSEQ 40)\r\n" % (folder)
                + ok
            )
        if name == "EXAMINE":
            return (
                b"* FLAGS (\\Answered \\Flagged \\Deleted \\Seen \\Draft)\r\n"
                b"* 2 EXISTS\r\n"
                b"* OK [UIDVALIDITY 7] UIDs valid\r\n"
                b"* OK [UIDNEXT 9] Predicted next UID\r\n"
                b"* OK [HIGHESTMODSEQ 40] Highest\r\n"
                b"%s OK [READ-ONLY] Examine completed\r\n" % _b(tag)
            )
        if name == "UID SEARCH":
            if b"RETURN" in command:
                return b'* ESEARCH (TAG "%s") UID ALL 3,5:6\r\n' % _b(tag) + ok
            return b"* SEARCH 6 3 5\r\n" + ok
        return ok


def dovecot_header_fields(raw: bytes, names: Iterable[str]) -> bytes:
    """Answer ``BODY[HEADER.FIELDS (...)]`` as Dovecot 2.4.5 picks fields, read from its source.

    Its header parser (``src/lib-mail/message-header-parser.c``) names a field by the bytes
    before its line's first colon, less the spaces and tabs just before that colon, and gives a
    line without a colon no name. Its header filter compares names as C strings, without regard
    to case, so a NUL ends a name. A line that starts with a space or a tab continues its field,
    and the first empty line ends the header. The answer holds each field picked, with its
    folding, in order, then the blank line that ends a header, which Dovecot adds when the
    message lacks it. Every line ends in CRLF, and a NUL goes out as 0x80, as Dovecot sends it.

    Args:
        raw: The message.
        names: The field names asked for.

    Returns:
        The section.
    """
    wanted = {name.lower().encode() for name in names}
    picked: list[bytes] = []
    matched = False
    for line in _header_lines(raw):
        if line[:1] in (b" ", b"\t"):
            if matched:
                picked.append(line)
            continue
        name, colon, _ = line.partition(b":")
        matched = bool(colon) and name.rstrip(b" \t").split(bytes([0]))[0].lower() in wanted
        if matched:
            picked.append(line)
    sent = (line.replace(bytes([0]), bytes([0x80])) for line in picked)
    return b"".join(line + b"\r\n" for line in sent) + b"\r\n"


def cyrus_header_fields(raw: bytes, names: Iterable[str]) -> bytes:
    """Answer ``BODY[HEADER.FIELDS (...)]`` as Cyrus picks fields, read from its source.

    ``message_pruneheader()`` in ``imap/message.c`` keeps a field only when the bytes before
    its line's first colon are a name asked for, exactly, without regard to case. A line that
    starts with a space or a tab continues its field, and one that starts with CR ends the
    header. The answer holds each field kept, with its folding, in order, then CRLF, the blank
    line that ends a header. Every line ends in CRLF, as Cyrus stores them.

    Args:
        raw: The message.
        names: The field names asked for.

    Returns:
        The section.
    """
    wanted = {name.lower().encode() for name in names}
    picked: list[bytes] = []
    matched = False
    for line in _header_lines(raw):
        if line[:1] == b"\r":
            break
        if line[:1] in (b" ", b"\t"):
            if matched:
                picked.append(line)
            continue
        name, colon, _ = line.partition(b":")
        matched = bool(colon) and name.lower() in wanted
        if matched:
            picked.append(line)
    return b"".join(line + b"\r\n" for line in picked) + b"\r\n"


def _header_lines(raw: bytes) -> list[bytes]:
    """Split a message's header into lines, as Dovecot and Cyrus read them.

    Args:
        raw: The message.

    Returns:
        Each line before the first empty one, without its LF or the CR before it.
    """
    lines = []
    for line in raw.split(b"\n"):
        line = line.removesuffix(b"\r")
        if not line:
            break
        lines.append(line)
    return lines


def _plain_accepted(response: bytes) -> bool:
    """Say whether an AUTHENTICATE PLAIN response holds a password the server takes.

    Args:
        response: The line the client sent.

    Returns:
        True if it is base64 for an authorization identity, a username and a password,
        separated by NULs (RFC 4616), with :data:`PASSWORD` or :data:`NON_ASCII_PASSWORD`.
    """
    try:
        message = base64.b64decode(response, validate=True)
    except binascii.Error:
        return False
    parts = message.split(b"\0")
    return len(parts) == 3 and parts[2] in (PASSWORD.encode(), NON_ASCII_PASSWORD.encode())


def _first_argument(args: bytes) -> bytes:
    """Take a command's first argument, as it was written: a quoted string or an atom.

    Args:
        args: The arguments.

    Returns:
        The first one, its quotes included.
    """
    if not args.startswith(b'"'):
        return args.partition(b" ")[0]
    end = 1
    while end < len(args) and args[end : end + 1] != b'"':
        end += 2 if args[end : end + 1] == b"\\" else 1
    return args[: end + 1]


def _b(text: str) -> bytes:
    """Encode text for the wire.

    Args:
        text: ASCII text.

    Returns:
        Its bytes.
    """
    return text.encode("ascii")
