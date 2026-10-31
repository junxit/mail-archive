"""A tripwire for code under src/ that opens or writes a connection around the wire guard.

The guard sits on the guarded connections' send path (D9, invariant 7). It would be bypassed by
code that built a plain ``imapclient.IMAPClient`` or ``imaplib.IMAP4``, opened a socket, or
wrote to one. These tests read every module's syntax tree and fail on:

- an import of a module that can open a connection, such as socket, ssl, imaplib or imapclient,
  outside the modules allowed to import it;
- a call, by its plain name, that opens a connection or writes to one, except the one write the
  guard makes itself after checking the bytes.

They are a tripwire, not a proof: they catch direct, unaliased uses. They miss, for example, a
method bound to another name (``write = sock.sendall``), an alias or a subclass inside a module
that may import the network modules, ``client.socket().write``, ``makefile().write``,
``os.write`` on a socket's descriptor, asyncio streams, and a module imported through
importlib. Calls are allowed per module, too: once a name is allowed in a module, any call by
that name there passes. What keeps sessions read-only is the guard, and the tests that drive
every IMAPClient write at it; these catch the plain mistakes. A ticket that needs another
connection, such as Phase 4's SMTP, adds it here on purpose.
"""

import ast
from pathlib import Path

SOURCE = Path(__file__).parents[2] / "src" / "mail_archive"

# Modules that can open a connection, and the modules under src/ that may import them.
NETWORK_MODULES = frozenset(
    {"socket", "ssl", "imaplib", "imapclient", "smtplib", "http.client", "urllib.request"}
)
ALLOWED_IMPORTS = {
    # The adapter builds the guarded connections, over IMAPClient and imaplib, with TLS.
    "core/imap_adapter.py": frozenset({"imaplib", "imapclient", "ssl"}),
}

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


def _network_imports(path: Path) -> list[tuple[str, int]]:
    """List a module's imports of the modules that can open a connection.

    Args:
        path: The module.

    Returns:
        ``(module, line)`` for each, with the module as :data:`NETWORK_MODULES` names it.
    """
    found = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names = [node.module] + [f"{node.module}.{alias.name}" for alias in node.names]
        else:
            continue
        for name in names:
            for module in NETWORK_MODULES:
                if name == module or name.startswith(f"{module}."):
                    found.add((module, node.lineno))
    return sorted(found, key=lambda imported: (imported[1], imported[0]))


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


def test_only_allowed_modules_import_what_can_open_a_connection() -> None:
    """Under src/, socket, ssl, imaplib, imapclient and the like are imported only where allowed."""
    unexpected = []
    for path in sorted(SOURCE.rglob("*.py")):
        relative = path.relative_to(SOURCE).as_posix()
        allowed = ALLOWED_IMPORTS.get(relative, frozenset())
        unexpected += [
            f"{relative}:{line}: {module}"
            for module, line in _network_imports(path)
            if module not in allowed
        ]
    assert unexpected == []


def test_nothing_opens_or_writes_a_connection_around_the_guard() -> None:
    """Every call that opens or writes a connection under src/ is on the allowed list."""
    unguarded = [
        f"{path.relative_to(SOURCE).as_posix()}:{line}: {name}()"
        for path in sorted(SOURCE.rglob("*.py"))
        for name, line in _calls(path)
        if (path.relative_to(SOURCE).as_posix(), name) not in ALLOWED
    ]
    assert unguarded == []


def test_the_import_check_finds_what_it_looks_for(tmp_path: Path) -> None:
    """The scan catches an aliased import and a submodule, and leaves urllib.parse alone."""
    module = tmp_path / "bad.py"
    module.write_text(
        "from imapclient import IMAPClient as Client\n"
        "import imaplib as lib\n"
        "from urllib import request\n"
        "from urllib.parse import quote\n"
        "import http.client, os\n"
        "from . import socket\n"
    )
    assert _network_imports(module) == [
        ("imapclient", 1),
        ("imaplib", 2),
        ("urllib.request", 3),
        ("http.client", 5),
    ]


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
