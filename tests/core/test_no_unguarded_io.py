"""No code under src/ can reach a server except through the wire guard (D9, invariant 7).

Phase 1 code must be physically unable to write to a server. The wire guard, in
``core/imap_guard.py``, sits on the send path of every IMAP connection the adapter builds, and
refuses any command that could change the server. Code that opened a connection of its own,
wrote to a connection's socket some other way, started a program that connects for it, or changed
the guard, would get around it.

These tests read the syntax tree of every module under ``src/``, never importing one, and fail
on each way around the guard that the scan can see. The scan is in ``network_scan.py``, beside
this module; the policy is here: :data:`ALLOWLIST`, :data:`GUARDED_CLASSES`, :data:`GUARD_WRITE`
and :data:`EXCEPTIONS`. Code under ``tests/`` is left out: it talks to the scripted server and to
Dovecot on purpose.

**In every module**, the allowlist's included, the scan fails on:

- an IMAP connection without the guard: any use of an imaplib or IMAPClient class other than
  reading an attribute (``imaplib.IMAP4.error``) or naming it in an annotation that makes no
  call. That covers calling one under any name (``from imapclient import IMAPClient as
  Client``), binding it to another name, and handing it to other code; and IMAPClient's own
  ``_create_IMAP4``;
- a subclass of a network class that :data:`GUARDED_CLASSES` doesn't list. A listed subclass of
  an imaplib class must name ``GuardedConnection`` first, so the guard's ``send()`` is the one
  imaplib calls, and the module mustn't bind that name to anything else;
- a step past the guard's overrides to the class beneath: ``super()`` with arguments, and
  ``__bases__``, ``__mro__`` and the like;
- a write around the guard: a socket's send methods and ``makefile``, called or not
  (``w = sock.sendall``), ``os.write`` and the other writes to a descriptor, and asyncio's
  socket writes. The guard's own write, :data:`GUARD_WRITE`, is the one exception. In a module
  the allowlist gives a network module other than imaplib or IMAPClient, ``send`` counts only on
  a socket or on a network module's class, as in ``smtplib.SMTP.send``, so the module's own
  ``send()`` passes. In the adapter every ``send`` fails;
- a method or class that opens a connection, such as ``loop.create_connection``,
  ``context.wrap_socket`` or ``transport.SMTP_SSL(...)``, unless it comes from a network module
  the allowlist gives the module, and belongs to it: ``ssl.create_connection`` is socket's,
  handed on. A name of our own code's, such as an enum member ``Kind.SMTP``, passes, as does
  assigning to one;
- live objects found through gc (``gc.get_objects``, ``get_referents`` and ``get_referrers``),
  which hand out every socket;
- a change from outside to the guard or to network code: the guard's state, ``wire_guard``, or
  anything assigned to or deleted from the guard module, a module on the allowlist, their
  classes, or a guarded class (``WireGuard.outgoing = ...``,
  ``imap_adapter.verified_context = ...``), however it is spelled: ``setattr``,
  ``vars(imap_guard).update(...)`` or ``imap_guard.__dict__[...]``. Reaching into one of them
  by a name the scan can't read fails too, as does any use of its namespace other than reading
  a name it can read (``vars(imap_guard)["ALLOWED_COMMANDS"]``);
- code the scan can't read: ``exec``, ``eval``, ``compile``, an import by a name it can't read,
  code loaded from a file or from bytes (``importlib.reload``, ``importlib.util``,
  ``zipimport``, ``marshal``), a function built from a code object (``types.FunctionType``),
  the import machinery's private modules, ``ctypes``, ``code`` and ``runpy``; a function that
  looks up names, such as ``getattr``, handed to other code
  (``functools.partial(getattr, sock, "sendall")``); and a built-in looked up by a name it
  can't read, under any of the built-ins' names (``getattr(builtins, name)``,
  ``__builtins__[name]``, ``vars(builtins)[name]``), since it can be ``__import__`` or
  ``exec``, or an item of ``globals()`` by such a name, which can be ``__builtins__``.

**Outside the allowlist**, and in a module on it for what its line doesn't name, it also fails
on:

- a network module: imported under any name or with ``*``, reached through another module
  (``email.utils.socket``, ``imap_adapter.imaplib``, ``http.client`` through
  ``http.cookiejar``, or ``urllib.request`` after ``import urllib``), or named in
  ``importlib.import_module``, ``__import__``, ``pkgutil.resolve_name`` or ``sys.modules``.
  ``urllib.parse`` isn't networking, so it passes;
- another program: ``subprocess``, ``os.system`` and os's other ``spawn`` and ``exec``
  functions, asyncio's subprocess functions, ``pty``, and ``webbrowser`` or an ``open_url()``
  method such as Textual's, which opens a browser. A program can reach a server on its own, as
  ``openssl s_client`` or ``curl`` does, so a module that starts one needs its allowlist line,
  as ``credentials.py`` has for ``password_cmd``;
- a class the adapter builds connections from, such as ``GuardedIMAPClient``. Sessions come from
  ``connect()``.

**Where the allowlist gives no network module**, ``credentials.py`` included, it also fails on
a connection's socket, or the connection inside a client: ``client.socket()``, ``.sock``,
``._imap`` and the like.

**Where it gives one**, a socket may be checked, with ``isinstance`` or by reading its TLS
facts, and nothing more. So ``client.socket().write(...)``, ``sock.makefile("wb").write(...)``
and ``shutil.copyfileobj(data, sock)`` fail there too. A socket is followed to each name it is
bound to, and by attribute name to any object: after ``self._raw = client.socket()``,
``session._raw`` is a socket too.

An attribute named by a string literal counts as that attribute: ``getattr``, ``setattr``,
``delattr``, ``inspect.getattr_static``, ``operator.attrgetter`` and ``methodcaller``,
``__getattribute__`` and its kin, ``vars(x)["name"]``, ``vars(x).get("name")``,
``vars(x).update(name=...)`` and ``x.__dict__["name"]``. A name read from ``__builtins__`` or
``globals()`` counts as that name. So does a string built from literals alone, with ``+``, an
f-string or a literal's ``join``, wherever the scan reads a name, the importers and
``sys.modules`` included: ``getattr(sock, "send" + "all")`` is ``getattr(sock, "sendall")``, and
``import_module("soc" + "ket")`` imports socket.

**Exceptions.** Code that does no network I/O but that a rule rejects, such as a generator's
``send()`` or ``os.write`` on a pipe, is admitted by an entry in :data:`EXCEPTIONS`: the module,
the function it is in, the rule and the name, with the reason. Each one is reviewed in its pull
request, and the tests fail once it is no longer needed.

**What it can't see.** This is a tripwire, not a proof. A name built from literals alone counts
as the name it builds (#235), but it misses an attribute looked up by a name built any other
way at run time (``getattr(sock, name)``, ``"send%s" % "all"``), unless the lookup reaches into
the guard, the allowlist, a guarded class or, since #321, the built-ins or ``globals()``. Even
by a name it reads, it misses the built-ins, and a module's namespace, reached by a route it
doesn't read: bound to another name (``b = builtins``); through a method of ``__builtins__`` or
``globals()`` (``__builtins__.get("exec")``); through an ``operator`` lookup applied to them;
or through ``vars()`` or ``locals()`` at a module's top level, or a function's or a frame's
globals or built-ins. It misses objects found by value other than through gc (walking
``vars(x).values()``, ``inspect.getmembers(x)``, ``dir()`` or a container until a socket turns
up), ``pickle``, and native code. Its rule on writes to a descriptor is defense in depth:
``open(fd, "wb")``, ``os.fdopen`` and ``os.dup2`` pass, and bytes written straight into a TLS
connection's descriptor break its encryption rather than form an IMAP command. What keeps
sessions read-only is the guard, and the tests that drive every IMAPClient write at it; this
check catches the usual shortcuts around it.
"""

import textwrap
from pathlib import Path

import pytest

from tests.core.network_scan import RULES, Policy, Scan

SOURCE = Path(__file__).parents[2] / "src" / "mail_archive"

# The policy. Each entry is a deliberate change, reviewed in its pull request.

#: The modules under src/ that may use network modules, or start other programs: which ones,
#: and why. A later feature adds its own line, in its own pull request: SMTP (#18) and OAuth
#: (#26).
ALLOWLIST: dict[str, tuple[set[str], str]] = {
    "autodetect.py": (
        {"http.client", "ssl", "dns"},
        "server auto-detection, which the user starts: the Mozilla ISPDB and the provider's "
        "autoconfig server over verified HTTPS, and DNS; it reads, and sends no mail (#34, D16)",
    ),
    "core/imap_adapter.py": ({"imaplib", "imapclient", "ssl"}, "IMAP over TLS, behind the guard"),
    "core/send.py": (
        {"smtplib", "ssl"},
        "sends mail over SMTP with verified TLS, only a message the user asked to send, which "
        "the outbox staged in the vault first (#18)",
    ),
    "credentials.py": ({"subprocess"}, "runs the account's password_cmd, without a shell (D7)"),
    "tui/screens/links.py": (
        {"webbrowser"},
        "opens a web link the user chose, once its target was shown and confirmed (#8, D16)",
    ),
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
    ("core/imap_adapter.py", "_WritablePlainConnection"): (
        "#9's writable connection: _PlainConnection with WRITE_COMMANDS, so GuardedConnection "
        "still comes first and its guard still refuses a plain EXPUNGE, CLOSE, and any STORE, "
        "COPY or MOVE by sequence number (D9, invariant 2)"
    ),
    ("core/imap_adapter.py", "_WritableTLSConnection"): (
        "#9's writable connection: _TLSConnection with WRITE_COMMANDS, guarded as above"
    ),
}

#: The one write allowed: the module, the function, and the call. GuardedConnection.send passes
#: on only the bytes that WireGuard.outgoing returned.
GUARD_WRITE = ("core/imap_guard.py", "GuardedConnection.send", "super().send(ready)")

#: Findings admitted on review, by module, function (``"Class.method"``, or ``""`` for the
#: module's top level), rule and name, each with the reason it does no network I/O.
EXCEPTIONS: dict[tuple[str, str, str, str], str] = {
    ("core/send.py", "connect_smtp", "socket use", "settimeout"): (
        "once logged in, gives the SMTP connection's socket the timeout a big message's handing "
        "over needs, after connecting and logging in under CONNECT_TIMEOUT; it reads and writes "
        "nothing (#461)"
    ),
}

POLICY = Policy(ALLOWLIST, GUARDED_CLASSES, GUARD_WRITE, EXCEPTIONS)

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


def _scan(path: str, source: str, policy: Policy = POLICY) -> Scan:
    """Scan one module beside the real adapter and guard.

    Args:
        path: The module's path, relative to src/mail_archive. A path of the adapter's or the
            guard's puts the source in its place.
        source: Its source.
        policy: What the scan allows.

    Returns:
        The scan.
    """
    sources = {p: s for p, s in _sources().items() if p in (ADAPTER, GUARD)}
    sources[path] = textwrap.dedent(source)
    return Scan(sources, policy)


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
    findings = _scan(path, source, policy).findings
    return [(f.line, f.rule, f.name) for f in findings if f.path == path]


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
    for key, reason in EXCEPTIONS.items():
        path, _, rule, _ = key
        assert reason, key
        assert path in sources, key
        assert rule in RULES, key
        assert key in scan.excepted, key
    assert GUARD_WRITE[2] in sources[GUARD_WRITE[0]]


# Later features' modules: the module, its source, what the scan reports before it has its
# allowlist line, and the line. #18's core/send.py, the first, has its line in ALLOWLIST now.
FEATURES = [
    pytest.param(
        "core/compose.py",
        """
        import smtplib
        class Composer:
            def send(self, message):
                with smtplib.SMTP_SSL(self.host, 465) as smtp:
                    smtp.send_message(message)
        def on_send(composer, message, callback):
            composer.send(message)
            callback.send(message)
        """,
        [(2, "import", "smtplib"), (8, "write", "send"), (9, "write", "send")],
        ({"smtplib"}, "sends the mail the user composed (#19)"),
        id="a-method-named-send",
    ),
    pytest.param(
        "core/autodetect.py",
        """
        import urllib.request
        import dns.resolver
        def autoconfig(domain):
            url = f"https://autoconfig.{domain}/mail/config-v1.1.xml"
            with urllib.request.urlopen(url, timeout=10) as response:
                return response.read()
        def services(domain):
            return dns.resolver.resolve(f"_imaps._tcp.{domain}", "SRV")
        """,
        [(2, "import", "urllib.request"), (3, "import", "dns")],
        ({"urllib.request", "dns"}, "finds a provider's servers over HTTPS and DNS (#34)"),
        id="server-auto-detection",
    ),
    pytest.param(
        "tui/reader.py",
        """
        from textual.widgets import Static
        class Reader(Static):
            def open_link(self, url):
                self.app.open_url(url)
        """,
        [(5, "process", "open_url")],
        ({"webbrowser"}, "opens a link the user chooses in their browser (#8, D16)"),
        id="a-link-opened-in-a-browser",
    ),
]


@pytest.mark.parametrize(("path", "source", "before", "line"), FEATURES)
def test_a_network_feature_needs_only_its_allowlist_line(
    path: str,
    source: str,
    before: list[tuple[int, str, str]],
    line: tuple[set[str], str],
) -> None:
    """A later feature's module fails without its allowlist line, and passes with only that."""
    assert _scan_one(path, source) == before
    policy = POLICY._replace(allowlist=ALLOWLIST | {path: line})
    assert _scan_one(path, source, policy) == []


# Each way around the guard: the module it is in, its source, and what the scan reports, as
# (line, rule, name). The sources are only parsed, never run, so exec, eval, os.system and the
# other calls below are text.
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
    pytest.param(
        OUTSIDE,
        """
        import logging.config, urllib.robotparser, wsgiref.simple_server
        logging.config.dictConfig({"handlers": {"h": {"class": "logging.handlers.SMTPHandler"}}})
        """,
        [
            (2, "import", "logging.config"),
            (2, "import", "urllib.robotparser"),
            (2, "import", "wsgiref.simple_server"),
        ],
        id="more-network-modules",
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
        import importlib, sys
        importlib.import_module("soc" + "ket")
        __import__(f"{'ssl'}")
        sys.modules["imap" + "lib"]
        sys.modules.get("".join(["smtp", "lib"]))
        __builtins__["__imp" + "ort__"]("http." + "client").client.HTTPSConnection(host, 993)
        importlib.import_module(".imap_adapter", "mail_" + "archive.core").GuardedIMAPClient(h)
        """,
        [
            (3, "import", "socket"),
            (4, "import", "ssl"),
            (5, "import", "imaplib"),
            (6, "import", "smtplib"),
            (7, "import", "http.client"),
            (8, "open", "GuardedIMAPClient"),
        ],
        id="imported-by-a-name-built-from-literals",
    ),
    pytest.param(
        OUTSIDE,
        """
        import http.cookiejar as cj
        import multiprocessing.managers
        cj.http.client.HTTPSConnection(host, 993).request("GET", "/", headers=login)
        cj.urllib.request.HTTPSHandler().https_open(request)
        multiprocessing.managers.connection.Client((host, 993))
        __builtins__["__import__"]("http.client").client.HTTPSConnection(host, 993)
        globals()["__builtins__"]["__import__"]("smtplib").SMTP_SSL(host, 465)
        def send(transport):
            transport.SMTP_SSL(host, 465)
            transport.HTTPSConnection(host, 993)
        """,
        [
            (4, "import", "http.client"),
            (5, "import", "urllib.request"),
            (6, "import", "multiprocessing.connection"),
            (7, "import", "http.client"),
            (8, "import", "smtplib"),
            (10, "open", "SMTP_SSL"),
            (11, "open", "HTTPSConnection"),
        ],
        id="network-modules-by-other-routes",
    ),
    pytest.param(
        OUTSIDE,
        """
        import functools, importlib, inspect, pkgutil
        pkgutil.resolve_name("http.client:HTTPSConnection")(host, 993)
        importlib._bootstrap._gcd_import("smtplib")
        importlib.import_module(".imap_adapter", "mail_archive.core").GuardedIMAPClient(host)
        inspect.getattr_static(sock, "sendall")(b"A1 EXPUNGE\\r\\n")
        vars(sock).get("sendall")(b"A1 EXPUNGE\\r\\n")
        functools.partial(getattr, sock, "sendall")
        """,
        [
            (3, "import", "http.client"),
            (4, "unreadable", "importlib._bootstrap"),
            (5, "open", "GuardedIMAPClient"),
            (6, "write", "sendall"),
            (7, "write", "sendall"),
            (8, "unreadable", "getattr"),
        ],
        id="more-lookups-by-name",
    ),
    pytest.param(
        OUTSIDE,
        """
        import importlib.abc, importlib.metadata, os
        importlib.metadata.import_module("mail_archive.core.imap_guard").ALLOWED_COMMANDS = None
        os.sys.modules["mail_archive.core.imap_guard"].FETCH_ITEMS = None
        os.__builtins__["__import__"]("socket").create_connection((host, 993))
        importlib.abc._bootstrap_external.SourceFileLoader("x", path)
        """,
        [
            (3, "guard state", "ALLOWED_COMMANDS"),
            (4, "guard state", "FETCH_ITEMS"),
            (5, "import", "socket"),
            (6, "unreadable", "importlib._bootstrap_external"),
        ],
        id="lookups-handed-on-by-other-modules",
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
    pytest.param(
        ADAPTER,
        """
        import imaplib
        def _create_IMAP4(self) -> imaplib.IMAP4:
            pass
        class Settings:
            connection: imaplib.IMAP4_SSL("imap.example.test").xatom("EXPUNGE")
            factory: (lambda: imaplib.IMAP4_SSL)()
        """,
        [(6, "imap", "imaplib.IMAP4_SSL"), (7, "imap", "imaplib.IMAP4_SSL")],
        id="imap-class-built-in-an-annotation",
    ),
    pytest.param(
        ADAPTER,
        """
        import imaplib
        vars(imaplib).get("IMAP4_SSL")("imap.example.test").xatom("EXPUNGE")
        """,
        [(3, "imap", "imaplib.IMAP4_SSL")],
        id="imap-class-looked-up-in-a-namespace",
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
        from imapclient import tls as imapclient_tls
        from mail_archive.core.imap_guard import GuardedConnection
        class GuardedConnection:
            pass
        class _TLSConnection(GuardedConnection, imapclient_tls.IMAP4_TLS):
            pass
        """,
        [(6, "guard first", "_TLSConnection")],
        id="a-local-class-shadows-the-guard",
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
        """
        import operator
        getattr(sock, "send" + "all")(b"A1 EXPUNGE\\r\\n")
        getattr(sock, f"send{'all'}")(b"A1 EXPUNGE\\r\\n")
        getattr(sock, "".join(["send", "all"]))(b"A1 EXPUNGE\\r\\n")
        vars(sock)["send" + "all"](b"A1 EXPUNGE\\r\\n")
        operator.methodcaller("se" + "nd", b"A1 EXPUNGE\\r\\n")(sock)
        connection.__getattribute__(f"{'send'}")(b"A1 EXPUNGE\\r\\n")
        type(connection).__dict__["".join(("se", "nd"))](connection, b"A1 EXPUNGE\\r\\n")
        """,
        [
            (3, "write", "sendall"),
            (4, "write", "sendall"),
            (5, "write", "sendall"),
            (6, "write", "sendall"),
            (7, "write", "send"),
            (8, "write", "send"),
            (9, "write", "send"),
        ],
        id="named-by-a-string-built-from-literals",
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
        from os import *
        write(descriptor, b"A1 EXPUNGE\\r\\n")
        system("curl https://example.test")
        """,
        [(3, "write", "os.write"), (4, "process", "os.system")],
        id="os-star-import",
    ),
    pytest.param(
        OUTSIDE,
        """
        import email.utils
        from dataclasses import dataclass
        @dataclass
        class Settings:
            x: email.utils.socket.create_connection((host, 993)).sendall(b"A1 EXPUNGE\\r\\n")
        """,
        [(6, "import", "socket"), (6, "write", "sendall")],
        id="code-in-an-annotation",
    ),
    pytest.param(
        ADAPTER,
        """
        from imapclient import tls as imapclient_tls
        sock = client.socket()
        sock.send(b"A1 EXPUNGE\\r\\n")
        imapclient_tls.IMAP4_TLS.send(connection, b"A1 EXPUNGE\\r\\n")
        def push(stream, data):
            stream.send(data)
        """,
        [(4, "write", "send"), (5, "write", "send"), (7, "write", "send")],
        id="send-in-the-adapter",
    ),
    pytest.param(
        OUTSIDE,
        """
        from enum import Enum
        class Kind(Enum):
            SMTP = 1
            POP3 = 2
        def kind_of(account):
            return Kind.SMTP if account.smtp else Kind.POP3
        def connect(transport):
            transport.SMTP_SSL(host, 465)
        """,
        [(9, "open", "SMTP_SSL")],
        id="names-of-our-own-that-name-a-client",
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
        class Holder:
            def __init__(self, client):
                self._raw = client.socket()
        def leak(session):
            session._raw.write(b"A1 EXPUNGE\\r\\n")
        """,
        [(6, "socket use", "write")],
        id="a-socket-kept-on-another-object",
    ),
    pytest.param(
        OUTSIDE,
        """
        import gc
        from gc import get_referents as referents
        for obj in gc.get_objects():
            if type(obj).__name__ == "SSLSocket":
                obj.write(b"Z1 SELECT INBOX\\r\\n")
        referents(session)
        gc.get_referrers(connection)
        """,
        [
            (4, "objects", "get_objects"),
            (7, "objects", "get_referents"),
            (8, "objects", "get_referrers"),
        ],
        id="objects-found-through-gc",
    ),
    pytest.param(
        ADAPTER,
        """
        import gc
        gc.get_objects()
        """,
        [(3, "objects", "get_objects")],
        id="objects-found-through-gc-in-the-adapter",
    ),
    # Other programs, which can reach a server on their own.
    pytest.param(
        OUTSIDE,
        """
        import asyncio, os, pty, subprocess, webbrowser
        from os import posix_spawn
        subprocess.run(["openssl", "s_client", "-connect", "imap.example.test:993"], input=data)
        os.system("curl https://example.test")
        os.execvp("nc", ["nc", "imap.example.test", "993"])
        posix_spawn("/usr/bin/nc", ["nc", "imap.example.test", "993"], {})
        async def main(loop):
            await asyncio.create_subprocess_exec("nc", "imap.example.test", "993")
            await loop.subprocess_shell(Protocol, "nc imap.example.test 993")
        webbrowser.open("https://example.test")
        """,
        [
            (2, "process", "pty"),
            (2, "process", "subprocess"),
            (2, "process", "webbrowser"),
            (5, "process", "os.system"),
            (6, "process", "os.execvp"),
            (7, "process", "os.posix_spawn"),
            (9, "process", "asyncio.subprocess"),
            (10, "process", "subprocess_shell"),
        ],
        id="other-programs",
    ),
    pytest.param(
        "credentials.py",
        """
        import subprocess
        subprocess.run(argv, capture_output=True, check=False)
        session._client._imap.send(b"A1 EXPUNGE\\r\\n")
        """,
        [(4, "socket", "_imap"), (4, "write", "send")],
        id="a-socket-where-only-programs-are-allowed",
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
        from mail_archive.core import imap_guard
        vars(imap_guard).update(ALLOWED_COMMANDS=imap_guard.ALLOWED_COMMANDS | {"SELECT"})
        imap_guard.__dict__.update({"FETCH_ITEMS": frozenset({"RFC822"})})
        vars(imap_guard).__setitem__("check_command", print)
        for name, value in replacements.items():
            setattr(imap_guard, name, value)
        vars(imap_guard).update(replacements)
        namespace = imap_guard.__dict__
        vars(connection).update(wire_guard=None)
        vars(imap_guard)["ALLOWED_COMMANDS"]
        vars(imap_guard).get("FETCH_ITEMS")
        """,
        [
            (3, "guard state", "ALLOWED_COMMANDS"),
            (4, "guard state", "FETCH_ITEMS"),
            (5, "guard state", "check_command"),
            (7, "guard state", "imap_guard"),
            (8, "guard state", "imap_guard"),
            (9, "guard state", "imap_guard"),
            (10, "guard state", "wire_guard"),
        ],
        id="changing-the-guard-through-its-namespace",
    ),
    pytest.param(
        OUTSIDE,
        """
        import importlib
        importlib.import_module(".imap_guard", "mail_archive.core").ALLOWED_COMMANDS = None
        __import__("imap_guard", globals(), None, ["WireGuard"], 1).FETCH_ITEMS = None
        __import__("mail_archive.core.imap_guard", fromlist=["x"]).check_command = print
        importlib.import_module(".imap_adapter", package).verified_context = None
        getattr(importlib.import_module("mail_archive.core.imap_adapter"), name)
        """,
        [
            (3, "guard state", "ALLOWED_COMMANDS"),
            (4, "guard state", "FETCH_ITEMS"),
            (5, "guard state", "check_command"),
            (6, "unreadable", "import_module"),
            (7, "guard state", "imap_adapter"),
        ],
        id="the-guard-imported-by-a-relative-name",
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
    pytest.param(
        OUTSIDE,
        """
        import marshal, types
        types.FunctionType(marshal.loads(blob), globals())()
        types.FunctionType(handler.__code__, {"session": raw_session})()
        isinstance(handler, types.FunctionType)
        """,
        [
            (2, "unreadable", "marshal"),
            (3, "unreadable", "FunctionType"),
            (4, "unreadable", "FunctionType"),
        ],
        id="code-from-bytes",
    ),
    pytest.param(
        OUTSIDE,
        """
        import builtins, inspect
        def load(name):
            getattr(builtins, name)("socket")
            __builtins__[name]("socket")
            vars(builtins)[name]("socket")
            builtins.__dict__[name]("socket")
            setattr(builtins, name, print)
            delattr(builtins, name)
            inspect.getattr_static(builtins, name)("socket")
        """,
        [
            (4, "unreadable", "builtins"),
            (5, "unreadable", "builtins"),
            (6, "unreadable", "builtins"),
            (7, "unreadable", "builtins"),
            (8, "unreadable", "builtins"),
            (9, "unreadable", "builtins"),
            (10, "unreadable", "builtins"),
        ],
        id="a-built-in-looked-up-by-a-name-passed-in",
    ),
    pytest.param(
        OUTSIDE,
        """
        import builtins as b
        import os
        def load(name, names):
            os.__builtins__[name]("socket")
            globals()["__builtins__"][name]("socket")
            b.__getattribute__(name)("socket")
            object.__getattribute__(b, name)("socket")
            vars(b).get(name)("socket")
            b.__dict__.update(names)
            globals()[name]["__import__"]("socket")
            globals()[name] = print
        """,
        [
            (5, "unreadable", "builtins"),
            (6, "unreadable", "builtins"),
            (7, "unreadable", "builtins"),
            (8, "unreadable", "builtins"),
            (9, "unreadable", "builtins"),
            (10, "unreadable", "builtins"),
            (11, "unreadable", "globals"),
            (12, "unreadable", "globals"),
        ],
        id="the-built-ins-by-other-names-and-globals-by-a-name-passed-in",
    ),
    pytest.param(
        OUTSIDE,
        """
        import builtins
        getattr(builtins, "__im" + "port__")("socket")
        vars(builtins)["ex" + "ec"](source)
        builtins.__dict__.get(f"{'ev'}al")(source)
        """,
        [(3, "unreadable", "__import__"), (4, "unreadable", "exec"), (5, "unreadable", "eval")],
        id="a-built-in-named-by-literals-fails-as-what-it-names",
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
        import importlib
        from mail_archive.core import imap_guard
        importlib.import_module("js" + "on")
        vars(imap_guard)["ALLOWED_" + "COMMANDS"]
        """,
        id="names-built-from-literals-as-their-literals",
    ),
    pytest.param(
        OUTSIDE,
        """
        import builtins, inspect, os
        import builtins as b
        getattr(builtins, "len")(items)
        getattr(b, "le" + "n")(items)
        __builtins__["len"](items)
        os.__builtins__[f"{'len'}"](items)
        vars(builtins)["".join(["l", "en"])](items)
        builtins.__dict__.get("len")(items)
        inspect.getattr_static(b, "len")
        globals()["__name__"]
        """,
        id="built-ins-by-names-the-scan-reads-as-what-they-name",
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


# Code that does no network I/O but that a rule rejects, in a module outside the allowlist: what
# the scan reports, and the exception that admits it, as (function, rule, name).
REVIEWED = [
    pytest.param(
        """
        def prime(consumer):
            next(consumer)
            consumer.send(b"first")
        """,
        (4, "write", "send"),
        ("prime", "write", "send"),
        id="a-generators-send",
    ),
    pytest.param(
        """
        import os
        def wake():
            read_end, write_end = os.pipe()
            os.write(write_end, b"x")
        """,
        (5, "write", "os.write"),
        ("wake", "write", "os.write"),
        id="os-write-on-a-pipe",
    ),
    pytest.param(
        """
        import sys
        this = sys.modules[__name__]
        """,
        (3, "unreadable", "modules"),
        ("", "unreadable", "modules"),
        id="this-module-in-sys-modules",
    ),
    pytest.param(
        """
        import sys
        def has_tui():
            return "textual" in sys.modules
        """,
        (4, "unreadable", "modules"),
        ("has_tui", "unreadable", "modules"),
        id="a-module-loaded-yet",
    ),
    pytest.param(
        """
        import importlib.util
        HAS_KEYRING = importlib.util.find_spec("keyring") is not None
        """,
        (2, "unreadable", "importlib.util"),
        ("", "unreadable", "importlib.util"),
        id="find-spec",
    ),
    pytest.param(
        """
        class Widget(Base):
            def __init__(self):
                super(Widget, self).__init__()
        """,
        (4, "past the guard", "super"),
        ("Widget.__init__", "past the guard", "super"),
        id="super-with-arguments",
    ),
    pytest.param(
        """
        class SyncEngine:
            def __init__(self, session):
                self._imap = session
        """,
        (4, "socket", "_imap"),
        ("SyncEngine.__init__", "socket", "_imap"),
        id="a-session-kept-as-imap",
    ),
    pytest.param(
        """
        from typing import TYPE_CHECKING
        if TYPE_CHECKING:
            import ssl
        def wrap(context: ssl.SSLContext) -> None:
            pass
        """,
        (4, "import", "ssl"),
        ("", "import", "ssl"),
        id="an-import-for-type-checking",
    ),
]


@pytest.mark.parametrize(("source", "finding", "exception"), REVIEWED)
def test_an_exception_admits_a_reviewed_finding(
    source: str, finding: tuple[int, str, str], exception: tuple[str, str, str]
) -> None:
    """Each is rejected without its exception, and passes with only that."""
    assert _scan_one(OUTSIDE, source) == [finding]
    policy = POLICY._replace(exceptions={(OUTSIDE, *exception): "does no network I/O"})
    assert _scan_one(OUTSIDE, source, policy) == []


def test_an_exception_admits_only_its_function_rule_and_name() -> None:
    """An exception admits what it names and nothing else, and the scan says which it used."""
    source = """
        def prime(consumer):
            consumer.send(b"first")
            consumer.sendall(b"A1 EXPUNGE\\r\\n")
        def write(sock):
            sock.send(b"A1 EXPUNGE\\r\\n")
        """
    used = (OUTSIDE, "prime", "write", "send")
    unused = (OUTSIDE, "prime", "write", "makefile")
    policy = POLICY._replace(exceptions={used: "a generator", unused: "no longer needed"})
    scan = _scan(OUTSIDE, source, policy)
    assert [(f.line, f.rule, f.name) for f in scan.findings if f.path == OUTSIDE] == [
        (4, "write", "sendall"),
        (6, "write", "send"),
    ]
    assert scan.excepted == {used}
