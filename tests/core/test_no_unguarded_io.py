"""No code under src/ can open a connection to a server, or write to one, around the wire guard.

The guard sits on the guarded connections' send path (D9, invariant 7). It would be bypassed by
code that built a plain ``imapclient.IMAPClient`` or ``imaplib.IMAP4``, opened a socket, or
wrote to one. This test reads every module's syntax tree and fails on any such call, except
the one write the guard makes itself after checking the bytes. A ticket that needs another, such
as Phase 4's SMTP, adds it here on purpose.
"""

import ast
from pathlib import Path

SOURCE = Path(__file__).parents[2] / "src" / "mail_archive"

# Calls that open a connection: IMAP clients, sockets, and other protocols' clients.
OPENERS = frozenset(
    {
        "IMAPClient",
        "IMAP4",
        "IMAP4_SSL",
        "IMAP4_stream",
        "IMAP4_TLS",
        "IMAP4WithTimeout",
        "create_connection",
        "socketpair",
        "fromfd",
        "wrap_socket",
        "SMTP",
        "SMTP_SSL",
        "HTTPConnection",
        "HTTPSConnection",
        "urlopen",
    }
)

# Methods that write to a socket or a connection.
WRITERS = frozenset({"send", "sendall", "sendto", "sendmsg", "sendfile"})

# (module, call) pairs allowed, with the reason.
ALLOWED = {
    # GuardedConnection.send passes on only the bytes WireGuard.outgoing returned.
    ("core/imap_guard.py", "send"),
}


def _calls(path: Path) -> list[tuple[str, int]]:
    """List the calls in a module that open or write a connection.

    Args:
        path: The module.

    Returns:
        ``(name, line)`` for each.
    """
    found = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
        if not isinstance(node, ast.Call):
            continue
        function = node.func
        if isinstance(function, ast.Name):
            name = function.id
        elif isinstance(function, ast.Attribute):
            name = function.attr
            # socket.socket(...), but not client.socket(), which returns one.
            if name == "socket" and isinstance(function.value, ast.Name):
                name = "socket.socket" if function.value.id == "socket" else name
        else:
            continue
        if name in OPENERS or name in WRITERS or name == "socket.socket":
            found.append((name, node.lineno))
    return sorted(found, key=lambda call: call[1])


def test_nothing_opens_or_writes_a_connection_around_the_guard() -> None:
    """Every call that opens or writes a connection under src/ is on the allowed list."""
    unguarded = [
        f"{path.relative_to(SOURCE).as_posix()}:{line}: {name}()"
        for path in sorted(SOURCE.rglob("*.py"))
        for name, line in _calls(path)
        if (path.relative_to(SOURCE).as_posix(), name) not in ALLOWED
    ]
    assert unguarded == []


def test_the_check_finds_what_it_looks_for(tmp_path: Path) -> None:
    """The scan itself catches a plain IMAPClient, a socket and a direct write."""
    module = tmp_path / "bad.py"
    module.write_text(
        "import imapclient, socket\n"
        "client = imapclient.IMAPClient('imap.example.test')\n"
        "raw = socket.socket()\n"
        "raw.sendall(b'A1 EXPUNGE\\r\\n')\n"
        "connection = socket.create_connection(('imap.example.test', 993))\n"
        "ok = client.socket()\n"
    )
    assert _calls(module) == [
        ("IMAPClient", 2),
        ("socket.socket", 3),
        ("sendall", 4),
        ("create_connection", 5),
    ]
