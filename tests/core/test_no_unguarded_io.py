"""No code under src/ can reach a server except through the wire guard (D9, invariant 7).

Phase 1 code must be physically unable to write to a server. The wire guard, in
``core/imap_guard.py``, sits on the send path of every IMAP connection the adapter builds, and
refuses any command that could change the server. Code that opened a connection of its own,
wrote to a connection's socket some other way, or changed the guard, would get around it.

These tests read the syntax tree of every module under ``src/``, never importing one, and fail
on each way around the guard that the scan can see. The scan is in ``network_scan.py``, beside
this module; the policy is here: :data:`ALLOWLIST`, :data:`GUARDED_CLASSES` and
:data:`GUARD_WRITE`. Code under ``tests/`` is left out: it talks to the scripted server and to
Dovecot on purpose.

**In every module**, the allowlist's included, the scan fails on:

- an IMAP connection without the guard: any use of an imaplib or IMAPClient class other than
  reading an attribute (``imaplib.IMAP4.error``) or naming it in an annotation. That covers
  calling one under any name (``from imapclient import IMAPClient as Client``), binding it to
  another name, and handing it to other code; and IMAPClient's own ``_create_IMAP4``;
- a subclass of a network class that :data:`GUARDED_CLASSES` doesn't list. A listed subclass of
  an imaplib class must name ``GuardedConnection`` first, so the guard's ``send()`` is the one
  imaplib calls;
- a step past the guard's overrides to the class beneath: ``super()`` with arguments, and
  ``__bases__``, ``__mro__`` and the like;
- a write around the guard: a socket's send methods and ``makefile``, called or not
  (``w = sock.sendall``), ``os.write`` and the other writes to a descriptor, and asyncio's
  socket writes. The guard's own write, :data:`GUARD_WRITE`, is the one exception;
- a method that opens a connection, such as ``loop.create_connection`` or
  ``context.wrap_socket``, unless it comes from a network module the allowlist gives the module,
  and belongs to it: ``ssl.create_connection`` is socket's, handed on;
- a change from outside to the guard or to network code: the guard's state, ``wire_guard``, or
  anything assigned to or deleted from the guard module, a module on the allowlist, their
  classes, or a guarded class (``WireGuard.outgoing = ...``,
  ``imap_adapter.verified_context = ...``);
- code the scan can't read: ``exec``, ``eval``, ``compile``, an import by a name it can't read,
  code loaded from a file (``importlib.reload``, ``importlib.util``, ``zipimport``), and
  ``ctypes``, ``code`` and ``runpy``.

**Outside the allowlist**, it also fails on:

- a network module: imported under any name or with ``*``, reached through another module
  (``email.utils.socket``, ``imap_adapter.imaplib``, or ``urllib.request`` after
  ``import urllib``), or named in ``importlib.import_module``, ``__import__`` or
  ``sys.modules``. ``urllib.parse`` isn't networking, so it passes;
- a connection's socket, or the connection inside a client: ``client.socket()``, ``.sock``,
  ``._imap`` and the like;
- a class the adapter builds connections from, such as ``GuardedIMAPClient``. Sessions come from
  ``connect()``.

**Inside the allowlist**, a socket may be checked, with ``isinstance`` or by reading its TLS
facts, and nothing more. So ``client.socket().write(...)``, ``sock.makefile("wb").write(...)``
and ``shutil.copyfileobj(data, sock)`` fail there too.

An attribute named by a string literal counts as that attribute: ``getattr``, ``setattr``,
``delattr``, ``operator.attrgetter`` and ``methodcaller``, ``__getattribute__`` and its kin,
``vars(x)["name"]`` and ``x.__dict__["name"]``.

**What it can't see.** This is a tripwire, not a proof. It misses names built at run time
(``getattr(sock, "send" + "all")``), other processes (``subprocess``, which ``password_cmd``
needs), ``pickle``, and native code. What keeps sessions read-only is the guard, and the tests
that drive every IMAPClient write at it; this check catches the shortcuts around it.
"""

import textwrap
from pathlib import Path

import pytest

from tests.core.network_scan import Policy, Scan

SOURCE = Path(__file__).parents[2] / "src" / "mail_archive"

# The policy. Each entry is a deliberate change, reviewed in its pull request.

#: The modules under src/ that may use network modules: which ones, and why. A later network
#: feature adds its own line, in its own pull request: SMTP (#18), OAuth (#26) and server
#: auto-detection (#34).
ALLOWLIST: dict[str, tuple[set[str], str]] = {
    "core/imap_adapter.py": ({"imaplib", "imapclient", "ssl"}, "IMAP over TLS, behind the guard"),
}

#: The classes that may subclass a network class, and why each is guarded.
GUARDED_CLASSES: dict[tuple[str, str], str] = {
    ("core/imap_adapter.py", "GuardedIMAPClient"): (
        "_create_IMAP4 builds one of the two classes below, and __init__ refuses a connection "
        "without the guard"
    ),
    ("core/imap_adapter.py", "_PlainConnection"): (
        "GuardedConnection comes first, so its send() is the one imaplib calls"
    ),
    ("core/imap_adapter.py", "_TLSConnection"): (
        "GuardedConnection comes first, so its send() is the one imaplib calls"
    ),
}

#: The one write allowed: the module, the function, and the call. GuardedConnection.send passes
#: on only the bytes that WireGuard.outgoing returned.
GUARD_WRITE = ("core/imap_guard.py", "GuardedConnection.send", "super().send(ready)")

POLICY = Policy(ALLOWLIST, GUARDED_CLASSES, GUARD_WRITE)

OUTSIDE = "core/sync.py"  # Any module that isn't on the allowlist, like #3's sync engine.
ADAPTER = "core/imap_adapter.py"  # On the allowlist.
GUARD = "core/imap_guard.py"


def _sources() -> dict[str, str]:
    """Read every module under src/mail_archive.

    Returns:
        Each module's source, by its path relative to src/mail_archive.
    """
    return {
        path.relative_to(SOURCE).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(SOURCE.rglob("*.py"))
    }


def _scan_one(path: str, source: str, policy: Policy = POLICY) -> list[tuple[int, str, str]]:
    """Scan one module beside the real adapter and guard, and report only its findings.

    Args:
        path: The module's path, relative to src/mail_archive. A path of the adapter's or the
            guard's puts the source in its place.
        source: Its source.
        policy: What the scan allows.

    Returns:
        ``(line, rule, name)`` for each finding in the module.
    """
    sources = {p: s for p, s in _sources().items() if p in (ADAPTER, GUARD)}
    sources[path] = textwrap.dedent(source)
    return [(f.line, f.rule, f.name) for f in Scan(sources, policy).findings if f.path == path]


def test_src_has_no_way_around_the_guard() -> None:
    """Every module under src/ passes, and the scan reached the adapter and the guard."""
    sources = _sources()
    assert {ADAPTER, GUARD} <= sources.keys()
    assert [str(finding) for finding in Scan(sources, POLICY).findings] == []


def test_the_policy_says_why_and_is_current() -> None:
    """Each entry has a reason, names a module or class that exists, and is still needed."""
    sources = _sources()
    scan = Scan(sources, POLICY)
    for path, (allowed, reason) in ALLOWLIST.items():
        assert path in sources, path
        assert reason, path
        assert allowed, path
        assert allowed <= scan.imported[path], (path, allowed - scan.imported[path])
    for (path, name), reason in GUARDED_CLASSES.items():
        assert reason, name
        assert scan.network_class(path, name), name
    assert GUARD_WRITE[2] in sources[GUARD_WRITE[0]]


def test_a_network_feature_needs_only_its_allowlist_line() -> None:
    """A module that sends mail, as #18's will, passes once it has its line, and not before."""
    source = """
        import smtplib, ssl
        with smtplib.SMTP_SSL(host, 465, context=ssl.create_default_context()) as smtp:
            smtp.login(username, password)
            smtp.send_message(message)
        """
    assert _scan_one("core/send.py", source) == [(2, "import", "smtplib"), (2, "import", "ssl")]
    line = {"core/send.py": ({"smtplib", "ssl"}, "sends mail over SMTP (#18)")}
    policy = POLICY._replace(allowlist=ALLOWLIST | line)
    assert _scan_one("core/send.py", source, policy) == []


# Each way around the guard: the module it is in, its source, and what the scan reports, as
# (line, rule, name). The sources are only parsed, never run, so exec and eval below are text.
BYPASSES = [
    # Network modules, imported outside the allowlist under any name.
    pytest.param(OUTSIDE, "import imaplib as lib", [(1, "import", "imaplib")], id="aliased-import"),
    pytest.param(
        OUTSIDE,
        "from imapclient import IMAPClient as Client",
        [(1, "import", "imapclient")],
        id="aliased-from-import",
    ),
    pytest.param(
        OUTSIDE,
        """
        from urllib import request
        from http import client
        import http.client, smtplib
        from socket import *
        """,
        [
            (2, "import", "urllib.request"),
            (3, "import", "http.client"),
            (4, "import", "http.client"),
            (4, "import", "smtplib"),
            (5, "import", "socket"),
        ],
        id="submodules-and-star",
    ),
    pytest.param(
        OUTSIDE,
        """
        import poplib, ftplib, socketserver, xmlrpc.client
        from multiprocessing.connection import Client
        import requests, httpx, dns.resolver, msal
        """,
        [
            (2, "import", "ftplib"),
            (2, "import", "poplib"),
            (2, "import", "socketserver"),
            (2, "import", "xmlrpc.client"),
            (3, "import", "multiprocessing.connection"),
            (4, "import", "dns"),
            (4, "import", "httpx"),
            (4, "import", "msal"),
            (4, "import", "requests"),
        ],
        id="other-network-modules",
    ),
    pytest.param(
        OUTSIDE,
        """
        import logging.handlers
        from logging.handlers import SocketHandler
        logging.handlers.SMTPHandler("mail.example.test", "a@example.test", [], "subject")
        """,
        [
            (3, "import", "logging.handlers.SocketHandler"),
            (4, "import", "logging.handlers.SMTPHandler"),
        ],
        id="network-log-handlers",
    ),
    # Network modules reached without importing them.
    pytest.param(
        OUTSIDE,
        """
        import urllib.parse
        urllib.request.urlopen("https://example.test")
        """,
        [(3, "import", "urllib.request")],
        id="urllib-request-after-urllib-parse",
    ),
    pytest.param(
        OUTSIDE,
        """
        import email.utils
        email.utils.socket.create_connection(("imap.example.test", 993))
        """,
        [(3, "import", "socket")],
        id="socket-through-another-module",
    ),
    pytest.param(
        OUTSIDE,
        """
        import importlib, sys
        importlib.import_module("socket")
        __import__("ssl")
        sys.modules["imaplib"]
        sys.modules.get("smtplib")
        importlib.import_module(name)
        """,
        [
            (3, "import", "socket"),
            (4, "import", "ssl"),
            (5, "import", "imaplib"),
            (6, "import", "smtplib"),
            (7, "unreadable", "import_module"),
        ],
        id="imported-by-name",
    ),
    pytest.param(
        OUTSIDE,
        """
        from mail_archive.core.imap_adapter import imaplib
        from mail_archive.core import imap_adapter
        from .imap_adapter import imapclient_tls, GuardedIMAPClient
        imap_adapter.ssl.create_default_context()
        imap_adapter._TLSConnection("imap.example.test", 993, None, 30)
        class Client(GuardedIMAPClient):
            pass
        """,
        [
            (2, "import", "imaplib"),
            (4, "import", "imapclient"),
            (4, "open", "GuardedIMAPClient"),
            (5, "import", "ssl"),
            (6, "open", "_TLSConnection"),
            (7, "subclass", "Client"),
        ],
        id="handed-on-by-the-adapter",
    ),
    pytest.param(
        OUTSIDE,
        "from mail_archive.core.imap_adapter import *",
        [
            (1, "import", "imapclient"),
            (1, "import", "imaplib"),
            (1, "import", "ssl"),
            (1, "open", "GuardedIMAPClient"),
        ],
        id="star-import-from-the-adapter",
    ),
    # IMAP connections without the guard, in the adapter itself.
    pytest.param(
        ADAPTER,
        """
        from imapclient import IMAPClient as Client
        Client("imap.example.test").expunge()
        """,
        [(3, "imap", "imapclient.IMAPClient")],
        id="aliased-imap-class",
    ),
    pytest.param(
        ADAPTER,
        """
        import functools, imaplib
        imaplib.IMAP4_SSL("imap.example.test")
        Open = imaplib.IMAP4_SSL
        functools.partial(imaplib.IMAP4_stream, "openssl s_client")
        imaplib.IMAP4.__init__(connection, "imap.example.test")
        """,
        [
            (3, "imap", "imaplib.IMAP4_SSL"),
            (4, "imap", "imaplib.IMAP4_SSL"),
            (5, "imap", "imaplib.IMAP4_stream"),
            (6, "imap", "imaplib.IMAP4"),
        ],
        id="imap-class-called-bound-handed-on",
    ),
    # Subclasses, and steps past the guard's overrides.
    pytest.param(
        ADAPTER,
        """
        import imaplib, ssl
        from imapclient import IMAPClient as Base
        class Plain(imaplib.IMAP4_SSL):
            pass
        class Client(Base):
            pass
        class Lax(ssl.SSLContext):
            pass
        Plain("imap.example.test").xatom("EXPUNGE")
        """,
        [(4, "subclass", "Plain"), (6, "subclass", "Client"), (8, "subclass", "Lax")],
        id="subclass",
    ),
    pytest.param(
        ADAPTER,
        """
        import imaplib
        from mail_archive.core.imap_guard import GuardedConnection
        class _TLSConnection(imaplib.IMAP4_SSL, GuardedConnection):
            pass
        class _PlainConnection(imaplib.IMAP4):
            pass
        class Loose(_TLSConnection):
            pass
        """,
        [
            (4, "guard first", "_TLSConnection"),
            (6, "guard first", "_PlainConnection"),
            (8, "subclass", "Loose"),
        ],
        id="guard-not-first",
    ),
    pytest.param(
        ADAPTER,
        """
        import imapclient
        class GuardedIMAPClient(imapclient.IMAPClient):
            pass
        super(GuardedIMAPClient, client)._create_IMAP4().xatom("EXPUNGE")
        GuardedIMAPClient.__mro__[1]("imap.example.test")
        imapclient.IMAPClient._create_IMAP4(client)
        type(client).__bases__
        """,
        [
            (5, "imap", "_create_IMAP4"),
            (5, "past the guard", "super"),
            (6, "past the guard", "__mro__"),
            (7, "imap", "_create_IMAP4"),
            (8, "past the guard", "__bases__"),
        ],
        id="past-the-guards-overrides",
    ),
    # Writes around the guard, in any module.
    pytest.param(
        OUTSIDE, "sock.sendall(b'A1 EXPUNGE\\r\\n')", [(1, "write", "sendall")], id="send"
    ),
    pytest.param(
        OUTSIDE,
        """
        write = sock.sendall
        write(b"A1 EXPUNGE\\r\\n")
        """,
        [(2, "write", "sendall")],
        id="bound-method",
    ),
    pytest.param(
        ADAPTER,
        """
        import imaplib
        write = client.socket().sendall
        imaplib.IMAP4.send(connection, b"A1 EXPUNGE\\r\\n")
        """,
        [(3, "write", "sendall"), (4, "write", "send")],
        id="bound-method-in-the-adapter",
    ),
    pytest.param(
        OUTSIDE,
        """
        import operator
        getattr(sock, "sendall")(b"A1 EXPUNGE\\r\\n")
        operator.methodcaller("send", b"A1 EXPUNGE\\r\\n")(sock)
        setattr(connection, "send", print)
        connection.__getattribute__("send")(b"A1 EXPUNGE\\r\\n")
        type(connection).__dict__["send"](connection, b"A1 EXPUNGE\\r\\n")
        vars(client)["_imap"]
        """,
        [
            (3, "write", "sendall"),
            (4, "write", "send"),
            (5, "write", "send"),
            (6, "write", "send"),
            (7, "write", "send"),
            (8, "socket", "_imap"),
        ],
        id="named-by-a-string",
    ),
    pytest.param(
        OUTSIDE,
        "sock.makefile('wb').write(b'A1 EXPUNGE\\r\\n')",
        [(1, "write", "makefile")],
        id="makefile-write",
    ),
    pytest.param(
        OUTSIDE,
        """
        import os, shutil, posix
        import os as system
        from os import write as put
        os.write(sock.fileno(), b"A1 EXPUNGE\\r\\n")
        system.writev(descriptor, [b"A1 EXPUNGE\\r\\n"])
        put(descriptor, b"A1 EXPUNGE\\r\\n")
        shutil.os.pwrite(descriptor, b"A1 EXPUNGE\\r\\n", 0)
        posix.write(descriptor, b"A1 EXPUNGE\\r\\n")
        getattr(os, "write")(descriptor, b"A1 EXPUNGE\\r\\n")
        """,
        [
            (5, "write", "os.write"),
            (6, "write", "os.writev"),
            (7, "write", "os.write"),
            (8, "write", "os.pwrite"),
            (9, "write", "os.write"),
            (10, "write", "os.write"),
        ],
        id="os-write",
    ),
    pytest.param(
        OUTSIDE,
        """
        import asyncio
        async def main(loop):
            reader, writer = await asyncio.open_connection("imap.example.test", 993)
            writer.write(b"A1 EXPUNGE\\r\\n")
            await loop.create_connection(Protocol, "imap.example.test", 993)
            await loop.sock_sendall(sock, b"A1 EXPUNGE\\r\\n")
        """,
        [
            (4, "import", "asyncio.streams"),
            (6, "open", "create_connection"),
            (7, "write", "sock_sendall"),
        ],
        id="asyncio-stream",
    ),
    pytest.param(
        ADAPTER,
        """
        import asyncio
        from asyncio import streams
        async def main():
            reader, writer = await asyncio.open_connection("imap.example.test", 993)
            writer.write(b"A1 EXPUNGE\\r\\n")
        """,
        [(3, "import", "asyncio.streams"), (6, "socket use", "write")],
        id="asyncio-stream-in-the-adapter",
    ),
    # A connection's socket.
    pytest.param(
        OUTSIDE,
        """
        client.socket().write(b"A1 EXPUNGE\\r\\n")
        session._client._imap.sock.sendall(b"A1 EXPUNGE\\r\\n")
        connection.sslobj.write(b"A1 EXPUNGE\\r\\n")
        """,
        [
            (2, "socket", "socket"),
            (3, "socket", "_imap"),
            (3, "write", "sendall"),
            (4, "socket", "sslobj"),
        ],
        id="socket-outside-the-allowlist",
    ),
    pytest.param(
        ADAPTER,
        """
        import os, shutil, ssl
        client.socket().write(b"A1 EXPUNGE\\r\\n")
        sock = client.socket()
        sock.write(b"A1 EXPUNGE\\r\\n")
        shutil.copyfileobj(data, sock)
        os.write(sock.fileno(), b"A1 EXPUNGE\\r\\n")
        self._imap.file.raw.write(b"A1 EXPUNGE\\r\\n")
        get = client.socket
        def raw(self):
            return self._imap.sock
        getattr(client, "socket")().write(b"A1 EXPUNGE\\r\\n")
        getattr(self._imap, "sock").write(b"A1 EXPUNGE\\r\\n")
        """,
        [
            (3, "socket use", "write"),
            (5, "socket use", "write"),
            (6, "socket use", "handed to copyfileobj"),
            (7, "socket use", "fileno"),
            (7, "write", "os.write"),
            (8, "socket use", "raw"),
            (9, "socket use", "socket"),
            (11, "socket use", "return"),
            (12, "socket use", "socket"),
            (13, "socket use", "handed to getattr"),
        ],
        id="socket-in-the-adapter",
    ),
    pytest.param(
        ADAPTER,
        """
        import imaplib, ssl
        ssl.socket.create_connection(("imap.example.test", 993))
        ssl.create_connection(("imap.example.test", 993))
        imaplib.IMAP4._create_socket(connection, 30)
        context.wrap_socket(raw, server_hostname="imap.example.test")
        """,
        [
            (3, "import", "socket"),
            (4, "open", "create_connection"),
            (5, "open", "_create_socket"),
            (6, "open", "wrap_socket"),
        ],
        id="sockets-a-listed-module-hands-on",
    ),
    # Changes to the guard, and its one write.
    pytest.param(
        OUTSIDE,
        """
        import sys
        from mail_archive.core import imap_guard
        from mail_archive.core.imap_guard import WireGuard
        connection.wire_guard.continued()
        getattr(connection, "wire_guard")._literal = 1000
        WireGuard.outgoing = lambda self, data: data
        imap_guard.ALLOWED_COMMANDS = frozenset({"STORE"})
        setattr(imap_guard, "check_command", print)
        sys.modules["mail_archive.core.imap_guard"].FETCH_ITEMS |= {"RFC822"}
        from mail_archive.core import imap_adapter
        imap_adapter.verified_context = lambda cafile=None: None
        """,
        [
            (5, "guard state", "wire_guard"),
            (6, "guard state", "wire_guard"),
            (7, "guard state", "outgoing"),
            (8, "guard state", "ALLOWED_COMMANDS"),
            (9, "guard state", "check_command"),
            (10, "guard state", "FETCH_ITEMS"),
            (12, "guard state", "verified_context"),
        ],
        id="changing-the-guard",
    ),
    pytest.param(
        OUTSIDE,
        """
        from mail_archive.core.imap_guard import GuardedConnection
        GuardedConnection.send = print
        del GuardedConnection.send
        GuardedConnection._get_response = print
        """,
        [(3, "write", "send"), (4, "write", "send"), (5, "guard state", "_get_response")],
        id="replacing-the-guards-methods",
    ),
    pytest.param(
        ADAPTER,
        """
        import imapclient
        class GuardedIMAPClient(imapclient.IMAPClient):
            pass
        GuardedIMAPClient.has_capability = lambda self, name: True
        """,
        [(5, "guard state", "has_capability")],
        id="changing-a-guarded-class",
    ),
    pytest.param(
        GUARD,
        """
        class GuardedConnection:
            def send(self, data):
                ready = self.wire_guard.outgoing(data)
                super().send(ready)
                super().send(data)
                super().send(ready)

            def _get_response(self):
                super().send(b"A1 EXPUNGE\\r\\n")
        """,
        [(6, "write", "send"), (7, "write", "send"), (10, "write", "send")],
        id="only-the-guards-own-write",
    ),
    pytest.param(
        GUARD,
        """
        class GuardedConnection:
            def send(self, data):
                super().send(data)
        """,
        [(0, "guard write", "super().send(ready)"), (4, "write", "send")],
        id="guard-write-missing",
    ),
    # Code the scan can't read.
    pytest.param(
        OUTSIDE,
        """
        import builtins, ctypes, runpy
        import importlib, zipimport
        exec("import socket")
        eval(source)
        compile(source, "<input>", "exec")
        builtins.exec(source)
        importlib.reload(module)
        importlib.util.spec_from_file_location("written_at_run_time", path)
        """,
        [
            (2, "unreadable", "ctypes"),
            (2, "unreadable", "runpy"),
            (3, "unreadable", "zipimport"),
            (4, "unreadable", "exec"),
            (5, "unreadable", "eval"),
            (6, "unreadable", "compile"),
            (7, "unreadable", "exec"),
            (8, "unreadable", "importlib.reload"),
            (9, "unreadable", "importlib.util"),
        ],
        id="unreadable-code",
    ),
]

# Code that must pass: the module it is in, and its source.
ALLOWED = [
    pytest.param(
        OUTSIDE,
        """
        import urllib.parse
        from urllib.parse import quote
        from . import socket
        urllib.parse.quote("a b")
        """,
        id="urllib-parse-and-a-sibling-module",
    ),
    pytest.param(
        OUTSIDE,
        """
        import importlib.metadata, importlib.resources, os, re
        with open(path, "wb") as file:
            file.write(data)
        os.fdopen(descriptor, "wb").write(data)
        re.compile("send")
        importlib.metadata.version("mail-archive")
        importlib.resources.files("mail_archive.core").joinpath("migrations")
        importlib.import_module("json")
        """,
        id="files-and-strings",
    ),
    pytest.param(
        OUTSIDE,
        """
        import asyncio
        from logging.handlers import TimedRotatingFileHandler
        from mail_archive.core.imap_adapter import PasswordLogin, connect
        from mail_archive.core.imap_guard import ReadOnlyViolation
        async def tick():
            await asyncio.sleep(1)
        def compile(text):
            return text
        compile("x")
        with connect(host, login=PasswordLogin(username, password)) as session:
            session.examine("INBOX")
        """,
        id="a-session-from-connect",
    ),
    pytest.param(
        ADAPTER,
        """
        import imaplib, ssl
        sock = client.socket()
        if sock is None or not isinstance(sock, ssl.SSLSocket):
            raise ValueError(sock.version())
        context = sock.context
        try:
            pass
        except (OSError, imaplib.IMAP4.error, imaplib.IMAP4.abort):
            pass
        def _create_IMAP4(self) -> imaplib.IMAP4:
            return _TLSConnection(self.host, self.port, self.ssl_context, 30)
        """,
        id="the-adapter-checks-a-socket-and-names-imap4",
    ),
    pytest.param(
        ADAPTER,
        """
        import imapclient
        from imapclient import imap4
        from mail_archive.core.imap_guard import GuardedConnection
        class _PlainConnection(GuardedConnection, imap4.IMAP4WithTimeout):
            pass
        class GuardedIMAPClient(imapclient.IMAPClient):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self._imap.debug = 0
        """,
        id="listed-guarded-classes",
    ),
]


@pytest.mark.parametrize(("path", "source", "expected"), BYPASSES)
def test_each_way_around_the_guard_is_caught(
    path: str, source: str, expected: list[tuple[int, str, str]]
) -> None:
    """The scan reports each bypass, and nothing else in its module."""
    assert _scan_one(path, source) == expected


@pytest.mark.parametrize(("path", "source"), ALLOWED)
def test_what_the_guard_allows_passes(path: str, source: str) -> None:
    """The scan leaves alone what doesn't get around the guard."""
    assert _scan_one(path, source) == []
