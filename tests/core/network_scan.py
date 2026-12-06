"""The scan behind test_no_unguarded_io.py: ways around the wire guard, found in syntax trees.

It parses each module it is given and never imports one. test_no_unguarded_io.py describes the
rules and holds the policy, the allowlist above all. This module holds what counts as network
I/O, and the machinery:

- :class:`_Module` indexes one module: what each name refers to through the imports, each
  node's parent and scope, and the nodes inside annotations that make no call;
- :class:`_Program` follows a name from one module into another that hands it on, as
  ``imap_adapter.imaplib`` hands on imaplib, and says which classes subclass a network class;
- :class:`_Check` applies the rules to one module. In a module the allowlist gives a network
  module, it also follows each socket to the names it is bound to, and checks what is done
  with it.

It follows names, not values. An object found by value, by walking ``vars(x).values()``,
``dir()`` or a container until a socket turns up, is beyond a scan by name; gc, which hands out
every object, is refused instead.
"""

import ast
import builtins
from collections.abc import Iterable, Iterator, Mapping, Set
from typing import NamedTuple

#: Modules that can open a connection, and a few names that can in modules that otherwise
#: can't. A module inside one, such as imapclient.tls, counts as it.
NETWORK = frozenset(
    {
        # The standard library.
        "_socket",
        "_ssl",
        "asyncio.streams",
        "ftplib",
        "http.client",
        "http.server",
        "imaplib",
        "multiprocessing.connection",
        "poplib",
        "smtplib",
        "socket",
        "socketserver",
        "ssl",
        "urllib.request",
        "urllib.robotparser",
        "wsgiref.simple_server",
        "xmlrpc.client",
        "xmlrpc.server",
        # logging's handlers that send records over a network; and logging.config, which builds
        # handlers from names in strings, and whose listen() opens a socket.
        "logging.config",
        "logging.handlers.DatagramHandler",
        "logging.handlers.HTTPHandler",
        "logging.handlers.SMTPHandler",
        "logging.handlers.SocketHandler",
        "logging.handlers.SysLogHandler",
        # The IMAP client in use; the libraries decision D5 chose for later network features,
        # SMTP tests included; and common HTTP clients.
        "aiohttp",
        "aiosmtpd",
        "dns",
        "httpx",
        "imapclient",
        "msal",
        "requests",
        "tldextract",
        "urllib3",
    }
)

#: Modules that start another program, which can reach a server on its own.
PROCESSES = frozenset({"_posixsubprocess", "asyncio.subprocess", "pty", "subprocess", "webbrowser"})

#: os's functions that start another program, under any of os's names.
PROCESS_FUNCTIONS = frozenset(
    {
        "execl",
        "execle",
        "execlp",
        "execlpe",
        "execv",
        "execve",
        "execvp",
        "execvpe",
        "popen",
        "posix_spawn",
        "posix_spawnp",
        "spawnl",
        "spawnle",
        "spawnlp",
        "spawnlpe",
        "spawnv",
        "spawnve",
        "spawnvp",
        "spawnvpe",
        "startfile",
        "system",
    }
)

#: Methods that start another program, whatever they are called on, and what an allowlist line
#: names to allow each: asyncio's event loop's, and Textual's ``App.open_url``, which opens a
#: browser just as ``webbrowser`` does.
PROCESS_METHODS = {
    "open_url": "webbrowser",
    "subprocess_exec": "asyncio.subprocess",
    "subprocess_shell": "asyncio.subprocess",
}

#: asyncio's stream API, which asyncio re-exports from asyncio.streams.
ASYNCIO_STREAMS = frozenset(
    {
        "StreamReader",
        "StreamReaderProtocol",
        "StreamWriter",
        "open_connection",
        "open_unix_connection",
        "start_server",
        "start_unix_server",
    }
)

#: imaplib's and IMAPClient's connection classes. None of them has the guard.
IMAP_CLASSES = frozenset(
    {"IMAP4", "IMAP4_SSL", "IMAP4_stream", "IMAP4_TLS", "IMAP4WithTimeout", "IMAPClient"}
)

#: Methods and classes that open a connection, whatever they are called on, and the module each
#: belongs to; "" for asyncio's event loop. The protocol clients count by name too, so one
#: reached through a name the scan can't follow still fails. A name of our own code's, such as
#: an enum member ``Kind.SMTP``, isn't one, and nor is assigning to one.
OPENERS = {
    "_create_socket": "socket",  # imaplib's.
    "create_connection": "socket",
    "create_server": "socket",
    "fromfd": "socket",
    "fromshare": "socket",
    "socketpair": "socket",
    "get_server_certificate": "ssl",
    "wrap_bio": "ssl",
    "wrap_socket": "ssl",
    "build_opener": "urllib.request",
    "urlopen": "urllib.request",
    "urlretrieve": "urllib.request",
    "open_connection": "asyncio.streams",
    "open_unix_connection": "asyncio.streams",
    "start_server": "asyncio.streams",
    "start_unix_server": "asyncio.streams",
    "connect_accepted_socket": "",
    "create_datagram_endpoint": "",
    "create_unix_connection": "",
    "create_unix_server": "",
    "sock_connect": "",
    "FTP": "ftplib",
    "FTP_TLS": "ftplib",
    "HTTPConnection": "http.client",
    "HTTPSConnection": "http.client",
    "LMTP": "smtplib",
    "POP3": "poplib",
    "POP3_SSL": "poplib",
    "SMTP": "smtplib",
    "SMTP_SSL": "smtplib",
}

#: The calls that return a socket, a TLS object, or a stream or transport that writes to one.
#: The other openers return something else: a client, a server, a response, or a certificate.
SOCKET_MAKERS = frozenset(
    {
        "_create_socket",
        "connect_accepted_socket",
        "create_connection",
        "create_datagram_endpoint",
        "create_server",
        "create_unix_connection",
        "fromfd",
        "fromshare",
        "open_connection",
        "open_unix_connection",
        "socket",
        "socketpair",
        "wrap_bio",
        "wrap_socket",
    }
)

#: Methods that write to a socket, whatever they are called on. makefile() gives a file whose
#: write() does the same.
WRITERS = frozenset(
    {
        "makefile",
        "send",
        "sendall",
        "sendfile",
        "sendmsg",
        "sendmsg_afalg",
        "sendto",
        "sock_sendall",
        "sock_sendfile",
        "sock_sendto",
    }
)

#: The os functions that write to a descriptor, which can be a socket's. Files are written
#: through file objects, as core/files.py does. This is defense in depth: a file opened on a
#: socket's descriptor (``open(fd, "wb")``, ``os.fdopen``) passes, and bytes written straight
#: into a TLS connection break its encryption rather than form an IMAP command.
DESCRIPTOR_WRITERS = frozenset(
    {"copy_file_range", "pwrite", "pwritev", "splice", "write", "writev"}
)

#: Attributes that hold a connection's socket, a file over it, or the connection inside a
#: client. Only a module the allowlist gives a network module may read them.
SOCKET_HANDLES = frozenset(
    {"_imap", "_imaplib_file", "_sock", "_sslobj", "sock", "socket", "sslobj", "writefile"}
)

#: Attributes that hold a socket or a file over one, for the check in a module the allowlist
#: gives a network module. An attribute a socket is assigned to there joins them.
SOCKET_ATTRIBUTES = frozenset(
    {"_imaplib_file", "_sock", "_sslobj", "file", "sock", "sslobj", "writefile"}
)

#: What may be read from a socket there: facts about its TLS.
SOCKET_FACTS = frozenset({"cipher", "context", "getpeercert", "version"})

#: Each rule, by the name a finding gives it, and what breaking it means.
RULES = {
    "import": "uses a network module outside the allowlist",
    "process": "starts another program outside the allowlist",
    "open": "opens a connection outside the allowlist",
    "imap": "builds an IMAP connection without the guard",
    "subclass": "subclasses a network class that GUARDED_CLASSES doesn't list",
    "guard first": "subclasses an imaplib class without GuardedConnection first",
    "past the guard": "reaches past the guard's overrides to the class beneath",
    "write": "writes around the guard",
    "socket": "reaches a connection's socket where the allowlist gives no network module",
    "socket use": "does more with a socket than check it",
    "objects": "finds live objects through gc, sockets among them",
    "guard state": (
        "changes the guard, or a module on the allowlist, from outside it, or reaches into one "
        "by a name the scan can't read"
    ),
    "unreadable": "runs code, imports a module, or looks up a name, that the scan can't read",
    "guard write": "can't find the guard's own write",
}

_OS = frozenset({"_os", "nt", "os", "posix"})
_RUNS_CODE = frozenset({"builtins.compile", "builtins.eval", "builtins.exec"})
# Classes that build a function from a code object, which may hold code the scan can't read, or
# run readable code under other names. Checking a function's type with them passes.
_BUILDS_FUNCTIONS = frozenset({"types.CodeType", "types.FunctionType", "types.LambdaType"})
# Modules, and a function, that run code the scan can't read, or load it from a file or from
# bytes; and the import machinery's private modules, which import by name.
_UNREADABLE = frozenset(
    {
        "_ctypes",
        "_frozen_importlib",
        "_frozen_importlib_external",
        "_imp",
        "cffi",
        "code",
        "codeop",
        "ctypes",
        "importlib._bootstrap",
        "importlib._bootstrap_external",
        "importlib.machinery",
        "importlib.reload",
        "importlib.util",
        "marshal",
        "runpy",
        "zipimport",
    }
)
# Imports by name, and each one's parameters.
_IMPORTERS = {
    "builtins.__import__": ("name", "globals", "locals", "fromlist", "level"),
    "importlib.__import__": ("name", "globals", "locals", "fromlist", "level"),
    "importlib.import_module": ("name", "package"),
    "pkgutil.resolve_name": ("name",),
}
# Lookups by name, and what each does with the attribute it names.
_LOOKUPS = {
    "builtins.getattr": ast.Load,
    "builtins.setattr": ast.Store,
    "builtins.delattr": ast.Del,
    "inspect.getattr_static": ast.Load,
}
# The dunder lookups: what each does with the attribute it names, and how many arguments it
# takes when bound, as in conn.__setattr__("send", f), rather than object.__setattr__(conn, ...).
_DUNDER_LOOKUPS = {
    "__getattribute__": (ast.Load, 1),
    "__getattr__": (ast.Load, 1),
    "__setattr__": (ast.Store, 2),
    "__delattr__": (ast.Del, 1),
}
_OPERATOR_LOOKUPS = frozenset({"operator.attrgetter", "operator.methodcaller"})
# The methods of an object's namespace, vars(x) or x.__dict__, that read, set or delete the
# attribute their first argument names.
_NAMESPACE_KEYS = {
    "__delitem__": ast.Del,
    "__getitem__": ast.Load,
    "__setitem__": ast.Store,
    "get": ast.Load,
    "pop": ast.Del,
    "setdefault": ast.Store,
}
_GC_FINDERS = frozenset({"gc.get_objects", "gc.get_referents", "gc.get_referrers"})
# Names asyncio re-exports from its submodules, by the submodule.
_ASYNCIO_EXPORTS = dict.fromkeys(ASYNCIO_STREAMS, "asyncio.streams") | {
    "create_subprocess_exec": "asyncio.subprocess",
    "create_subprocess_shell": "asyncio.subprocess",
}
# Nodes that run something when an annotation is evaluated, as @dataclass evaluates them.
_RUNS = (ast.Await, ast.Call, ast.Lambda, ast.NamedExpr)
_PAST_THE_GUARD = frozenset({"__base__", "__bases__", "__mro__", "__subclasses__", "mro"})
_CHECKS = frozenset({"builtins.isinstance", "builtins.issubclass"})
_BUILTINS = frozenset(dir(builtins))
_RESTRICTED = NETWORK | PROCESSES
# The modules that build IMAP connections. In a module the allowlist gives one, every send fails.
_IMAP_MODULES = frozenset({"imaplib", "imapclient"})


class Policy(NamedTuple):
    """What the scan allows. test_no_unguarded_io.py sets it, and says why.

    Attributes:
        allowlist: The modules that may use network modules or start other programs, by path
            relative to src/mail_archive: the modules, or os functions, each may use, and why.
        guarded_classes: The classes that may subclass a network class, by path and name, and
            why each is guarded.
        guard_write: The one write to a socket allowed: the guard's module, the function it is
            in, and the call, as ``ast.unparse`` spells it.
        exceptions: Findings admitted on review, by the module's path, the function the
            finding is in (``"Class.method"``, or ``""`` for the top level), the rule and the
            name, each with the reason.
    """

    allowlist: Mapping[str, tuple[Set[str], str]]
    guarded_classes: Mapping[tuple[str, str], str]
    guard_write: tuple[str, str, str]
    exceptions: Mapping[tuple[str, str, str, str], str]


class Finding(NamedTuple):
    """A way around the guard, in a module under src/.

    Attributes:
        path: The module, relative to src/mail_archive, such as ``"core/sync.py"``.
        line: The line, or 0 for something missing from the module.
        rule: The rule it breaks, a key of :data:`RULES`.
        name: What breaks it, such as ``"imaplib"`` or ``"sendall"``.
        function: The function or class it is in, such as ``"Session.run"``; ``""`` for the
            module's top level.
    """

    path: str
    line: int
    rule: str
    name: str
    function: str = ""

    @property
    def key(self) -> tuple[str, str, str, str]:
        """The entry of the policy's exceptions that would admit it."""
        return self.path, self.function, self.rule, self.name

    def __str__(self) -> str:
        """Say where, why and what, as ``path:line: why: what``, and the function it is in."""
        where = f" (in {self.function})" if self.function else ""
        return f"{self.path}:{self.line}: {RULES[self.rule]}: {self.name}{where}"


class Scan:
    """A scan of modules under src/ for ways around the guard.

    Attributes:
        findings: What was found, in order of path and line, less what the policy's exceptions
            admit.
        imported: The network and program-starting modules each module uses, by path.
        excepted: The policy's exceptions that admitted a finding.
    """

    def __init__(self, sources: Mapping[str, str], policy: Policy) -> None:
        """Scan some modules.

        Args:
            sources: Each module's source, by its path relative to src/mail_archive. A name
                imported from one of them is followed into it.
            policy: What the scan allows.
        """
        self._program = _Program((_Module(path, text) for path, text in sources.items()), policy)
        found: set[Finding] = set()
        self.imported: dict[str, set[str]] = {}
        for module in self._program.modules.values():
            check = _Check(module, self._program)
            found |= check.run()
            self.imported[module.path] = check.imported
        self.excepted = {f.key for f in found if f.key in policy.exceptions}
        self.findings = sorted(f for f in found if f.key not in policy.exceptions)

    def network_class(self, path: str, name: str) -> bool:
        """Say whether a class in a scanned module subclasses a network class.

        Args:
            path: The module's path, relative to src/mail_archive.
            name: The class's name.

        Returns:
            True if it, or a class it subclasses, has a network class as a base.
        """
        return self._program.network_class(f"{_module_name(path)}.{name}")


def _last(node: ast.AST) -> str | None:
    """The last name in a name or an attribute, such as ``IMAP4`` in ``imaplib.IMAP4``.

    Args:
        node: The node.

    Returns:
        The name, or None if the node is neither.
    """
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _dotted(node: ast.AST) -> str | None:
    """Spell a name or a chain of attributes on one, such as ``self._imap.sock``.

    Args:
        node: The node.

    Returns:
        The dotted name, or None if the node isn't one.
    """
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute) and (base := _dotted(node.value)) is not None:
        return f"{base}.{node.attr}"
    return None


def _targets(node: ast.AST) -> Iterator[str]:
    """List the dotted names an assignment target binds.

    Args:
        node: The target.

    Yields:
        Each name, such as ``sock`` or ``self._sock``.
    """
    if isinstance(node, ast.Tuple | ast.List):
        for element in node.elts:
            yield from _targets(element)
    elif isinstance(node, ast.Starred):
        yield from _targets(node.value)
    elif (dotted := _dotted(node)) is not None:
        yield dotted


def folded(node: ast.AST | None) -> str | None:
    """Read a string built from string literals alone, wherever a name is given as a string.

    A literal counts, and so do ``+`` of two, an f-string of them, and a literal's ``join`` of a
    list or tuple of them: ``getattr(sock, "send" + "all")`` names ``sendall``, as
    ``getattr(sock, "sendall")`` does. The read-only scan, in test_read_only_sessions.py, reads
    the names it is given with this too.

    Args:
        node: The node, or None.

    Returns:
        The string, or None if the node is built from anything else, such as a variable.
    """
    match node:
        case ast.Constant(value=str() as text):
            return text
        case ast.BinOp(left=left, op=ast.Add(), right=right):
            parts = [folded(left), folded(right)]
        case ast.JoinedStr(values=values):
            parts = [folded(value) for value in values]
        case ast.FormattedValue(value=value, conversion=-1, format_spec=None):
            return folded(value)
        case ast.Call(
            func=ast.Attribute(value=glue, attr="join"),
            args=[ast.List(elts=elts) | ast.Tuple(elts=elts)],
            keywords=[],
        ):
            joiner = folded(glue)
            parts = [folded(elt) for elt in elts]
            texts = [part for part in parts if part is not None]
            return None if joiner is None or len(texts) < len(parts) else joiner.join(texts)
        case _:
            return None
    texts = [part for part in parts if part is not None]
    return None if len(texts) < len(parts) else "".join(texts)


def _module_name(path: str) -> str:
    """Name a module under src/mail_archive by its path.

    Args:
        path: The path, such as ``"core/sync.py"`` or ``"core/__init__.py"``.

    Returns:
        Its dotted name, such as ``"mail_archive.core.sync"`` or ``"mail_archive.core"``.
    """
    parts = ["mail_archive", *path.removesuffix(".py").split("/")]
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _absolute(name: str, package: str) -> str | None:
    """Resolve a relative module name, such as ``".imap_adapter"``, as an import in a package.

    Args:
        name: The name, with a dot for each level up, starting from the package itself.
        package: The package, such as ``"mail_archive.core"``.

    Returns:
        The absolute name, such as ``"mail_archive.core.imap_adapter"``; or None if it climbs
        above the top-level package.
    """
    rest = name.lstrip(".")
    level = len(name) - len(rest)
    base = package.split(".") if package else []
    if level > len(base):
        return None
    base = base[: len(base) - level + 1]
    return ".".join([*base, rest] if rest else base)


def _arguments(call: ast.Call, parameters: tuple[str, ...]) -> dict[str, ast.expr] | None:
    """Match a call's arguments to a function's parameters.

    Args:
        call: The call.
        parameters: The function's parameters, in order.

    Returns:
        Each argument given, by its parameter's name; or None if one is unpacked, as with
        ``*args`` or ``**kwargs``, so the scan can't tell which is which.
    """
    if any(isinstance(arg, ast.Starred) for arg in call.args):
        return None
    if any(keyword.arg is None for keyword in call.keywords):
        return None
    arguments = dict(zip(parameters, call.args, strict=False))
    arguments.update((str(keyword.arg), keyword.value) for keyword in call.keywords)
    return arguments


def _level(node: ast.expr | None) -> int | None:
    """Read ``__import__``'s level: 0 for an absolute import, or how many levels up.

    Args:
        node: The argument, or None if it isn't given.

    Returns:
        The level, or None if it isn't a literal.
    """
    if node is None:
        return 0
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return node.value
    return None


def _non_empty(node: ast.expr | None) -> bool | None:
    """Say whether ``__import__``'s fromlist names anything, which makes it return the module.

    Args:
        node: The argument, or None if it isn't given.

    Returns:
        Whether it holds anything, or None if that can't be read.
    """
    if node is None or (isinstance(node, ast.Constant) and node.value is None):
        return False
    if isinstance(node, ast.Tuple | ast.List):
        return bool(node.elts)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return bool(node.value)
    return None


def _unreadable(name: str) -> str | None:
    """Find the module that runs code the scan can't read, if a qualified name is in one.

    Args:
        name: The name, such as ``"importlib.util.spec_from_file_location"``, or
            ``"importlib.abc._bootstrap_external"``, which importlib.abc hands on.

    Returns:
        The entry of ``_UNREADABLE`` it is in, such as ``"importlib.util"``; or None.
    """
    for entry in _UNREADABLE:
        if name == entry or name.startswith(f"{entry}."):
            return entry
    # Handed on by another module. A one-part entry such as "code" counts only at the start,
    # since an attribute can have its name, as HTTPError.code does.
    return _root(name, {entry for entry in _UNREADABLE if "." in entry})


def _is(name: str | None, entries: Set[str]) -> str | None:
    """Say which entry a qualified name names, directly or as another module hands it on.

    Args:
        name: The name, such as ``"importlib.metadata.import_module"``, or None.
        entries: What to look for, such as ``_IMPORTERS``.

    Returns:
        The entry the name ends in, such as ``"importlib.import_module"``; or None.
    """
    if name is None:
        return None
    parts = name.split(".")
    found = [(where, entry) for entry in entries if (where := _match(entry, parts)) is not None]
    found = [(where, entry) for where, entry in found if where[0] == len(parts)]
    return max(found)[1] if found else None


def _match(entry: str, parts: list[str]) -> tuple[int, int, int] | None:
    """Find an entry's parts among a name's, in order, each as late as it can be.

    Args:
        entry: The entry, such as ``"http.client"``.
        parts: The name's parts, such as ``["http", "cookiejar", "http", "client"]``.

    Returns:
        Where the entry's last part ends, how many of its parts run together up to there, and
        how many parts it has, such as ``(4, 2, 2)``; or None if its parts aren't there in
        order.
    """
    positions: list[int] = []
    position = len(parts)
    for part in reversed(entry.split(".")):
        position = next((i for i in range(position - 1, -1, -1) if parts[i] == part), -1)
        if position < 0:
            return None
        positions.append(position)
    run = 1
    while run < len(positions) and positions[run] == positions[run - 1] - 1:
        run += 1
    return positions[0] + 1, run, len(positions)


def _root(name: str, entries: Set[str] = _RESTRICTED) -> str | None:
    """Find the network module, or the module that starts programs, that a qualified name is in.

    A module can hand on another as an attribute: ``email.utils.socket`` is socket, and
    ``http.cookiejar.http.client`` is http.client. So an entry's parts count wherever they
    appear in order, as ``multiprocessing.managers.connection`` reaches
    ``multiprocessing.connection``.

    Args:
        name: The name, such as ``"imapclient.tls.IMAP4_TLS"``.
        entries: What to look for; by default, :data:`NETWORK` and :data:`PROCESSES`.

    Returns:
        The innermost entry the name is in, the one whose last part comes latest, such as
        ``"socket"`` for ``"ssl.socket.create_connection"``, which ssl hands on; or None. Of
        two that end together, the one whose parts run together further wins, then the longer:
        ``"asyncio.subprocess"`` over ``"subprocess"``.
    """
    parts = name.split(".")
    if parts[0] == "mail_archive":
        return None
    found = [(where, entry) for entry in entries if (where := _match(entry, parts)) is not None]
    return max(found)[1] if found else None


def _restricted_rule(root: str) -> str:
    """Name the rule that using a module, outside the modules that may, breaks.

    Args:
        root: An entry of :data:`NETWORK` or :data:`PROCESSES`.

    Returns:
        ``"process"`` for a module that starts programs, else ``"import"``.
    """
    return "process" if root in PROCESSES else "import"


def _namespace_keys(
    method: str, call: ast.Call
) -> tuple[ast.expr_context, list[ast.expr | None]] | None:
    """Read the attributes that a method of an object's namespace reads, sets or deletes.

    Args:
        method: The method, such as ``"update"`` in ``vars(x).update(name=value)``.
        call: Its call.

    Returns:
        What it does with them, and each attribute's name as given, None for one the scan can't
        read; or None for a method that hands out or changes the whole namespace, such as
        ``values``.
    """
    if method in _NAMESPACE_KEYS:
        return _NAMESPACE_KEYS[method](), [call.args[0] if call.args else None]
    if method == "update":
        keys: list[ast.expr | None] = []
        for argument in call.args:
            if isinstance(argument, ast.Dict):
                keys += argument.keys
            else:
                keys.append(None)
        keys += [None if k.arg is None else ast.Constant(k.arg) for k in call.keywords]
        return ast.Store(), keys
    return None


class _Module:
    """A module's syntax tree, and what its names refer to.

    Attributes:
        path: The module's path, relative to src/mail_archive.
        name: Its dotted name, such as ``"mail_archive.core.sync"``.
        tree: Its syntax tree.
        parent: Each node's parent.
        scope: The classes and functions each node is in, such as ``("Session", "run")``.
        annotations: The nodes inside annotations that make no call, which may name an IMAP
            class without building one. Annotations run when they are evaluated, as
            ``@dataclass`` evaluates them, so every other rule applies to them.
        bindings: Each name an import binds, and what it names, such as ``"Client"`` to
            ``"imapclient.IMAPClient"``.
        classes: The classes defined at the top level, by name.
        defined: Every name the module defines or assigns, so a local ``compile`` isn't taken
            for the built-in one.
        star_imports: The modules imported with ``*`` that the scan doesn't read, such as
            ``"os"``.
        shadowed: The names an import binds that something else binds too, such as a class of
            the same name, so that they may not name what the import does.
    """

    def __init__(self, path: str, source: str) -> None:
        """Parse a module and index its names.

        Args:
            path: The module's path, relative to src/mail_archive.
            source: Its source.
        """
        self.path = path
        self.name = _module_name(path)
        package = path.endswith("__init__.py")
        self._package = self.name if package else self.name.rpartition(".")[0]
        self.tree = ast.parse(source, filename=path)
        self.parent: dict[ast.AST, ast.AST] = {}
        self.scope: dict[ast.AST, tuple[str, ...]] = {}
        self.annotations: set[ast.AST] = set()
        self.bindings: dict[str, str] = {}
        self.classes: dict[str, ast.ClassDef] = {}
        self.defined: set[str] = set()
        self.star_imports: set[str] = set()
        self.shadowed: set[str] = set()
        stack: list[tuple[ast.AST, tuple[str, ...]]] = [(self.tree, ())]
        while stack:
            node, scope = stack.pop()
            self._index(node, scope)
            if isinstance(node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
                scope = (*scope, node.name)
            for child in ast.iter_child_nodes(node):
                self.parent[child] = node
                self.scope[child] = scope
                stack.append((child, scope))
        self.shadowed |= self.bindings.keys() & self.defined

    def _index(self, node: ast.AST, scope: tuple[str, ...]) -> None:
        """Note what one node binds, defines or annotates.

        Args:
            node: The node.
            scope: The classes and functions it is in.
        """
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    self._bind(alias.asname, alias.name)
                else:
                    top = alias.name.partition(".")[0]
                    self._bind(top, top)
        elif isinstance(node, ast.ImportFrom):
            base = self.imported_from(node)
            for alias in node.names:
                if alias.name == "*":
                    self.star_imports.add(base)
                else:
                    self._bind(alias.asname or alias.name, f"{base}.{alias.name}")
        elif isinstance(node, ast.ClassDef):
            self.defined.add(node.name)
            if not scope:
                self.classes[node.name] = node
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            self.defined.add(node.name)
            arguments = node.args
            every = [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]
            every += [arg for arg in (arguments.vararg, arguments.kwarg) if arg is not None]
            for annotation in [node.returns, *(arg.annotation for arg in every)]:
                if annotation is not None:
                    self._annotation(annotation)
        elif isinstance(node, ast.AnnAssign):
            self._annotation(node.annotation)
        elif isinstance(node, ast.TypeAlias):
            self._annotation(node.value)
        elif isinstance(node, ast.arg):
            self.defined.add(node.arg)
        elif isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            self.defined.add(node.id)

    def _bind(self, name: str, target: str) -> None:
        """Note what an import binds a name to.

        Args:
            name: The name, such as ``"Client"``.
            target: What it names, such as ``"imapclient.IMAPClient"``.
        """
        if self.bindings.get(name, target) != target:
            self.shadowed.add(name)
        self.bindings[name] = target

    def _annotation(self, annotation: ast.expr) -> None:
        """Note the nodes of an annotation, if it makes no call.

        Args:
            annotation: The annotation.
        """
        nodes = list(ast.walk(annotation))
        if not any(isinstance(node, _RUNS) for node in nodes):
            self.annotations.update(nodes)

    def imported_from(self, node: ast.ImportFrom) -> str:
        """Name the module a ``from ... import`` reads, resolving a relative import.

        Args:
            node: The import.

        Returns:
            The module's dotted name, such as ``"mail_archive.core.imap_adapter"``.
        """
        if not node.level:
            return node.module or ""
        base = self._package.split(".")
        base = base[: len(base) - node.level + 1]
        return ".".join([*base, node.module] if node.module else base)

    def imported_by(self, function: str, call: ast.Call) -> tuple[str | None, str | None]:
        """Read an import by name, such as ``importlib.import_module("socket")``.

        Args:
            function: The importer, a key of ``_IMPORTERS``.
            call: The call.

        Returns:
            The module or name it imports, and what the call returns, both qualified: for
            ``__import__("http.client")``, ``"http.client"`` and ``"http"``. ``(None, None)``
            if the scan can't tell.
        """
        arguments = _arguments(call, _IMPORTERS[function])
        name = folded(arguments.get("name")) if arguments is not None else None
        if arguments is None or name is None:
            return None, None
        if function == "pkgutil.resolve_name":
            name = name.replace(":", ".")
            return name, name
        if function == "importlib.import_module":
            if name.startswith("."):
                package = self._package_named(arguments.get("package"))
                name = None if package is None else _absolute(name, package)
            return name, name
        level, fromlist = _level(arguments.get("level")), _non_empty(arguments.get("fromlist"))
        if level is None or fromlist is None:
            return None, None
        imported = _absolute("." * level + name, self._package) if level else name
        if fromlist or imported is None:
            return imported, imported
        top = name.partition(".")[0]
        return imported, _absolute("." * level + top, self._package) if level else top

    def _package_named(self, node: ast.expr | None) -> str | None:
        """Read the package a relative ``import_module`` resolves its name against.

        Args:
            node: The argument, or None if it isn't given.

        Returns:
            The package, or None if it can't be read.
        """
        if isinstance(node, ast.Name) and node.id == "__package__" and node.id not in self.defined:
            return self._package
        return folded(node)

    def qualified(self, node: ast.AST) -> str | None:
        """Say what a name or a chain of attributes refers to, through the imports.

        Args:
            node: The node, such as ``lib.IMAP4`` after ``import imaplib as lib``.

        Returns:
            The qualified name, such as ``"imaplib.IMAP4"``: a class defined here gets this
            module's name, an unbound built-in gets ``builtins``, as does ``__builtins__``, a
            name read from ``__builtins__`` or ``globals()`` by a string :func:`folded` reads
            is that name, and a module named so in ``sys.modules`` or an import by name gets
            that name. None if the node doesn't start from one of those.
        """
        if isinstance(node, ast.Name):
            if node.id in self.bindings:
                return self.bindings[node.id]
            if node.id in self.classes:
                return f"{self.name}.{node.id}"
            if node.id == "__builtins__" and node.id not in self.defined:
                return "builtins"
            if node.id in _BUILTINS and node.id not in self.defined:
                return f"builtins.{node.id}"
            return None
        if isinstance(node, ast.Attribute):
            base = self.qualified(node.value)
            if base is not None and node.attr == "__builtins__":
                return "builtins"  # Every module's __builtins__ is the same.
            return None if base is None else f"{base}.{node.attr}"
        if isinstance(node, ast.Subscript) and (key := folded(node.slice)) is not None:
            if self._globals(node.value):
                return self.qualified(ast.Name(id=key, ctx=ast.Load()))
            base = self.qualified(node.value)
            if _is(base, {"sys.modules"}):
                return key
            return f"builtins.{key}" if base == "builtins" else None
        if isinstance(node, ast.Call):
            if importer := _is(self.qualified(node.func), _IMPORTERS.keys()):
                return self.imported_by(importer, node)[1]
        return None

    def _globals(self, node: ast.AST) -> bool:
        """Say whether a node is ``globals()``, this module's namespace.

        Args:
            node: The node.

        Returns:
            True for a call of the built-in ``globals`` with no arguments.
        """
        return (
            isinstance(node, ast.Call)
            and not node.args
            and self.qualified(node.func) == "builtins.globals"
        )


class _Program:
    """Every module scanned, so that a name can be followed from one into another.

    Attributes:
        modules: The modules, by dotted name.
        policy: What the scan allows.
        guard_module: The guard's module, by dotted name.
        guard_class: The guard's class, ``GuardedConnection``, by qualified name.
        protected: The guard's module and the modules on the allowlist, by dotted name, which
            no other module may change.
    """

    def __init__(self, modules: Iterable[_Module], policy: Policy) -> None:
        """Index the modules by name.

        Args:
            modules: The modules.
            policy: What the scan allows.
        """
        self.modules = {module.name: module for module in modules}
        self.policy = policy
        path, function, _ = policy.guard_write
        self.guard_module = _module_name(path)
        self.guard_class = f"{self.guard_module}.{function.partition('.')[0]}"
        self.protected = {self.guard_module, *map(_module_name, policy.allowlist)}
        self._network_classes: dict[str, bool] = {}

    def canonical(self, name: str | None) -> str | None:
        """Follow a name through the modules that hand it on, to what it names.

        Args:
            name: A qualified name, such as ``"mail_archive.core.imap_adapter.imaplib.IMAP4"``.

        Returns:
            What it names, such as ``"imaplib.IMAP4"``; or None for None.
        """
        if name is None:
            return None
        for _ in range(len(self.modules) + 1):
            module, attribute, rest = self.split(name)
            if module is None or attribute not in module.bindings:
                break
            name = module.bindings[attribute] + rest
        head, _, tail = name.partition(".")
        if head == "asyncio" and (submodule := _ASYNCIO_EXPORTS.get(tail.partition(".")[0])):
            name = f"{submodule}.{tail}"
        return name

    def split(self, name: str) -> tuple[_Module | None, str, str]:
        """Split a name into a scanned module, the name in it, and the rest.

        Args:
            name: A qualified name, such as ``"mail_archive.core.imap_adapter.imaplib.IMAP4"``.

        Returns:
            The module, ``"imaplib"`` and ``".IMAP4"``; or ``(None, "", "")`` if the name isn't
            in a scanned module.
        """
        parts = name.split(".")
        for end in range(len(parts) - 1, 0, -1):
            if (module := self.modules.get(".".join(parts[:end]))) is not None:
                return module, parts[end], "".join(f".{part}" for part in parts[end + 1 :])
        return None, "", ""

    def network_class(self, name: str) -> bool:
        """Say whether a class defined in a scanned module subclasses a network class.

        Args:
            name: Its qualified name, such as ``"mail_archive.core.imap_adapter._TLSConnection"``.

        Returns:
            True if it, or a class it subclasses, has a network class as a base.
        """
        if name not in self._network_classes:
            self._network_classes[name] = False  # Until known, which also ends a cycle.
            module, attribute, rest = self.split(name)
            if module is not None and not rest and attribute in module.classes:
                bases = module.classes[attribute].bases
                self._network_classes[name] = any(self.network_base(module, b) for b in bases)
        return self._network_classes[name]

    def network_base(self, module: _Module, base: ast.expr) -> bool:
        """Say whether a base class is a network class.

        Args:
            module: The module the class is defined in.
            base: The base, as written.

        Returns:
            True for a class in a network module, an IMAP class by any name, or a class in a
            scanned module that subclasses one of those.
        """
        name = self.canonical(module.qualified(base))
        if name is None:
            return _last(base) in IMAP_CLASSES
        return _root(name, NETWORK) is not None or self.network_class(name)


class _Check:
    """The checks on one module."""

    def __init__(self, module: _Module, program: _Program) -> None:
        """Get ready to check a module.

        Args:
            module: The module.
            program: Every module scanned.
        """
        self.module = module
        self.program = program
        self.policy = program.policy
        entry = self.policy.allowlist.get(module.path)
        self.allowed = frozenset(entry[0]) if entry else frozenset()
        # A module the allowlist gives a network module may hold a socket: each one is followed,
        # and may only be checked. Elsewhere, reaching one at all fails.
        self.networked = bool(self.allowed & NETWORK)
        self.imported: set[str] = set()  # The network modules this module imports.
        self.unreadable: set[str] = set()  # The modules it imports that the scan can't read.
        self.exempt: set[ast.AST] = set()
        self.looked_up: list[ast.Attribute] = []  # Attributes named by strings, as getattr does.
        self.socket_names: set[str] = set()  # In a networked module, names that hold a socket.
        self.socket_attributes: set[str] = set(SOCKET_ATTRIBUTES)
        self.found: set[Finding] = set()

    def run(self) -> set[Finding]:
        """Check the module.

        Returns:
            What was found.
        """
        nodes = list(ast.walk(self.module.tree))
        self._find_guard_write(nodes)
        if self.networked:
            self._find_sockets(nodes)
        for node in nodes:
            if isinstance(node, ast.Import | ast.ImportFrom):
                self._check_import(node)
        for node in nodes:
            if isinstance(node, ast.ClassDef):
                self._check_class(node)
            elif isinstance(node, ast.Name | ast.Attribute):
                self._check_reference(node)
            elif isinstance(node, ast.Subscript):
                self._check_item(node)
        if self.networked:
            self._check_sockets(nodes)
        return self.found

    def _add(self, node: ast.AST, rule: str, name: str) -> None:
        """Note a finding.

        Args:
            node: Where it is.
            rule: The rule it breaks.
            name: What breaks it.
        """
        function = ".".join(self.module.scope.get(node, ()))
        line = getattr(node, "lineno", 0)
        self.found.add(Finding(self.module.path, line, rule, name, function))

    def _canonical(self, node: ast.AST) -> str | None:
        """Say what a node names, followed through every module that hands it on.

        Args:
            node: The node.

        Returns:
            The qualified name, or None.
        """
        return self.program.canonical(self.module.qualified(node))

    def _in_the_guard(self) -> bool:
        """Say whether this module is the guard's own.

        Returns:
            True for the module :data:`Policy.guard_write` names.
        """
        return self.module.path == self.policy.guard_write[0]

    def _foreign_class(self, name: str) -> bool:
        """Say whether a name is another module's network class.

        Args:
            name: A qualified name.

        Returns:
            True for a class like ``GuardedIMAPClient``, named from outside its own module.
        """
        module, _, rest = self.program.split(name)
        return module not in (None, self.module) and not rest and self.program.network_class(name)

    def _find_guard_write(self, nodes: list[ast.AST]) -> None:
        """Exempt the guard's own write, the first call the policy's ``guard_write`` describes.

        Args:
            nodes: The module's nodes.
        """
        path, function, call = self.policy.guard_write
        if self.module.path != path:
            return
        for node in nodes:
            if (
                isinstance(node, ast.Call)
                and ".".join(self.module.scope.get(node, ())) == function
                and ast.unparse(node) == call
            ):
                self.exempt.add(node.func)
                return
        self.found.add(Finding(path, 0, "guard write", call))

    def _check_import(self, node: ast.Import | ast.ImportFrom) -> None:
        """Check what an import brings in.

        Args:
            node: The import.
        """
        if isinstance(node, ast.Import):
            targets = [alias.name for alias in node.names]
        else:
            base = self.module.imported_from(node)
            targets = []
            for alias in node.names:
                if alias.name != "*":
                    targets.append(f"{base}.{alias.name}")
                elif (module := self.program.modules.get(base)) is not None:
                    # Every public name a scanned module has, its own imports included.
                    names = [*module.bindings, *module.classes]
                    targets += [f"{base}.{name}" for name in names if not name.startswith("_")]
                else:
                    targets.append(base)
        for target in targets:
            self._check_imported(node, target)

    def _check_imported(self, node: ast.AST, target: str) -> None:
        """Check one module or name brought in, by an import or by its name.

        Args:
            node: Where it is brought in.
            target: Its qualified name.
        """
        name = self.program.canonical(target) or target
        if (unreadable := _unreadable(name)) is not None:
            self.unreadable.add(unreadable)
            self._add(node, "unreadable", unreadable)
        elif (root := _root(name)) is not None:
            self.imported.add(root)
            if root not in self.allowed:
                self._add(node, _restricted_rule(root), root)
        elif self._foreign_class(name):
            self._add(node, "open", name.rpartition(".")[2])

    def _check_class(self, node: ast.ClassDef) -> None:
        """Check a class: a subclass of a network class must be listed, with the guard first.

        Args:
            node: The class.
        """
        bases = [base for base in node.bases if self.program.network_base(self.module, base)]
        if not bases:
            return
        if (self.module.path, node.name) not in self.policy.guarded_classes:
            self._add(node, "subclass", node.name)
            return
        imaplib = IMAP_CLASSES - {"IMAPClient"}
        names = [(self._canonical(base) or _last(base) or "").rpartition(".")[2] for base in bases]
        first = node.bases[0]
        if imaplib.intersection(names) and (
            self._canonical(first) != self.program.guard_class or self._shadowed(first)
        ):
            self._add(node, "guard first", node.name)

    def _shadowed(self, node: ast.expr) -> bool:
        """Say whether the name a chain of attributes starts from is bound twice in the module.

        Args:
            node: The chain, such as ``GuardedConnection`` or ``imap_guard.GuardedConnection``.

        Returns:
            True if an import binds its first name, and something else binds it too, such as a
            class of the same name.
        """
        while isinstance(node, ast.Attribute):
            node = node.value
        return isinstance(node, ast.Name) and node.id in self.module.shadowed

    def _check_reference(self, node: ast.Name | ast.Attribute | ast.Subscript) -> None:
        """Check one name or attribute, wherever it appears.

        Args:
            node: The node, or an item of ``__builtins__`` or ``globals()`` named by a string
                :func:`folded` reads.
        """
        if node in self.exempt:
            return
        canonical = self._canonical(node)
        # What is named, not what it is called here: "write" for put after `from os import write
        # as put`.
        name = canonical.rpartition(".")[2] if canonical else _last(node) or ""
        parent = self.module.parent.get(node)
        call = parent if isinstance(parent, ast.Call) and parent.func is node else None
        if self._check_lookup_by_name(node, canonical, name, call):
            return
        if (found := self._rule(node, canonical, name, call)) is not None:
            self._add(node, *found)
        elif isinstance(node, ast.Attribute):
            self._check_attribute(node, canonical)

    def _check_item(self, node: ast.Subscript) -> None:
        """Check an item, such as one of ``__builtins__`` or ``globals()``.

        An item the scan names, by a key :func:`folded` reads, is checked as that name:
        ``__builtins__["__import__"]`` as ``__import__``. An item of ``__builtins__`` or
        ``globals()`` by any other key fails as unreadable, since it can be any built-in,
        ``__import__`` and ``exec`` among them: ``globals()`` holds ``__builtins__``.

        Args:
            node: The item.
        """
        if self.module.qualified(node) is not None:
            self._check_reference(node)  # __builtins__["__import__"], globals()["x"]
        elif folded(node.slice) is None:
            if self.module._globals(node.value):
                self._add(node, "unreadable", "globals")
            elif self._canonical(node.value) == "builtins":
                self._add(node, "unreadable", "builtins")

    def _rule(
        self,
        node: ast.Name | ast.Attribute | ast.Subscript,
        canonical: str | None,
        name: str,
        call: ast.Call | None,
    ) -> tuple[str, str] | None:
        """Find the rule a name or an attribute breaks by what it names, if any.

        Args:
            node: The node.
            canonical: What it names, if that can be followed.
            name: The last part of what it names.
            call: The call it is the function of, if any.

        Returns:
            The rule and what breaks it, or None.
        """
        if _is(canonical, _RUNS_CODE) or (_is(canonical, _BUILDS_FUNCTIONS) and call is not None):
            return "unreadable", name
        if _is(canonical, _GC_FINDERS):
            return "objects", name
        if name in WRITERS and not self._own_send(node, canonical, name):
            return "write", name
        if name in DESCRIPTOR_WRITERS and self._is_os(node, canonical):
            return "write", f"os.{name}"
        if name in PROCESS_FUNCTIONS and self._is_os(node, canonical):
            return self._starts(f"os.{name}", f"os.{name}")
        if name in PROCESS_METHODS and _root(canonical or "") is None:
            return self._starts(PROCESS_METHODS[name], name)
        if name == "wire_guard" or self._changes_the_guard(node):
            return None if self._in_the_guard() else ("guard state", name)
        if name in _PAST_THE_GUARD or (canonical == "builtins.super" and call and call.args):
            return "past the guard", name
        if name == "_create_IMAP4":
            return "imap", name
        if (
            self._is_imap_class(name, canonical)
            and not self._reads_attribute_of(node)
            and node not in self.module.annotations
        ):
            return "imap", canonical or name
        if name in OPENERS and self._opens(node, canonical, name):
            return "open", name
        return None

    def _starts(self, entry: str, name: str) -> tuple[str, str] | None:
        """Note a way to start another program, and find it unless the module may.

        Args:
            entry: What the module needs on its allowlist line, such as ``"os.system"``.
            name: What starts the program, as a finding names it.

        Returns:
            The rule and what breaks it, or None if the allowlist gives the module the entry.
        """
        self.imported.add(entry)
        return None if entry in self.allowed else ("process", name)

    def _check_attribute(self, node: ast.Attribute, canonical: str | None) -> None:
        """Check an attribute for a network module, a network class, or a socket.

        Args:
            node: The attribute.
            canonical: What it names, if that can be followed.
        """
        if canonical is None:
            if not self.networked and node.attr in SOCKET_HANDLES and not self._handle_below(node):
                self._add(node, "socket", node.attr)
            return
        # Each is reported once: where the chain first reaches it, unless an import did.
        below = self._canonical(node.value) or ""
        if (unreadable := _unreadable(canonical)) is not None:
            if unreadable != _unreadable(below) and unreadable not in self.unreadable:
                self._add(node, "unreadable", unreadable)
        elif (root := _root(canonical)) is not None:
            first = _root(below) != root
            if first and root not in self.allowed and root not in self.imported:
                self._add(node, _restricted_rule(root), root)
        elif self._foreign_class(canonical):
            self._add(node, "open", node.attr)

    def _check_lookup_by_name(
        self,
        node: ast.Name | ast.Attribute | ast.Subscript,
        canonical: str | None,
        name: str,
        call: ast.Call | None,
    ) -> bool:
        """Check a module or an attribute named by a string, as ``getattr`` names one.

        A function that looks up names, handed to other code rather than called, as in
        ``functools.partial(getattr, sock, "sendall")``, looks up names the scan can't read.

        Args:
            node: The name or attribute that does the lookup, such as ``getattr``.
            canonical: What it names, if that can be followed.
            name: The last part of what it names.
            call: The call it is the function of, if any.

        Returns:
            True if the node looks something up by name, whether or not the name can be read.
        """
        if _is(canonical, {"sys.modules"}):
            self._check_named_module(node, folded(self._module_key(node)), name)
        elif importer := _is(canonical, _IMPORTERS.keys()):
            imported = None if call is None else self.module.imported_by(importer, call)[0]
            self._check_named_module(node, imported, name)
        elif lookup := _is(canonical, _LOOKUPS.keys()):
            if self._readable(call, 2):
                self._check_lookup(call, call.args[0], call.args[1], _LOOKUPS[lookup]())
            else:
                self._add(node, "unreadable", name)
        elif _is(canonical, _OPERATOR_LOOKUPS):
            if self._readable(call, 1):
                self._check_lookup(call, None, call.args[0], ast.Load())
            else:
                self._add(node, "unreadable", name)
        elif _is(canonical, {"builtins.vars"}):
            if call is None or not self._readable(call, len(call.args)):
                self._add(node, "unreadable", name)
            elif call.args:
                self._check_namespace(call, call.args[0])
        elif isinstance(node, ast.Attribute) and name == "__dict__":
            self._check_namespace(node, node.value)
        elif (
            isinstance(node, ast.Attribute)
            and name in _DUNDER_LOOKUPS
            and isinstance(node.ctx, ast.Load)
        ):
            context, bound = _DUNDER_LOOKUPS[name]
            if not self._readable(call, bound):
                self._add(node, "unreadable", name)
            elif len(call.args) > bound:  # object.__setattr__(conn, "send", f)
                self._check_lookup(call, call.args[0], call.args[1], context())
            else:  # conn.__setattr__("send", f)
                self._check_lookup(call, node.value, call.args[0], context())
        else:
            return False
        return True

    def _readable(self, call: ast.Call | None, count: int) -> bool:
        """Say whether a lookup's call gives the arguments it needs, none of them unpacked.

        Args:
            call: The call, or None if the lookup isn't called.
            count: How many arguments it needs.

        Returns:
            True if the call has that many positional arguments, and none is ``*args``.
        """
        return (
            call is not None
            and len(call.args) >= count
            and not any(isinstance(arg, ast.Starred) for arg in call.args)
        )

    def _check_named_module(self, node: ast.AST, target: str | None, name: str) -> None:
        """Check a module named by a string, as ``import_module`` or ``sys.modules`` name one.

        Args:
            node: Where it is named.
            target: The module named, or None if there is none to read.
            name: What names it, such as ``"import_module"``.
        """
        if target is not None:
            self._check_imported(node, target)
        else:
            self._add(node, "unreadable", name)

    def _module_key(self, node: ast.AST) -> ast.AST | None:
        """Find the name ``sys.modules`` is read with: ``sys.modules[...]`` or ``.get(...)``.

        Args:
            node: The ``sys.modules`` node.

        Returns:
            The key, or None if it is used some other way.
        """
        parent = self.module.parent.get(node)
        if isinstance(parent, ast.Subscript) and parent.value is node:
            return parent.slice
        if isinstance(parent, ast.Attribute) and parent.attr == "get":
            call = self.module.parent.get(parent)
            if isinstance(call, ast.Call) and call.func is parent and call.args:
                return call.args[0]
        return None

    def _check_namespace(self, namespace: ast.expr, owner: ast.expr) -> None:
        """Check what is done with an object's namespace, ``vars(x)`` or ``x.__dict__``.

        An attribute read, set or deleted by a string :func:`folded` reads counts as that
        attribute, as in ``vars(x)["send"]`` or ``vars(x).update(send=f)``. Any other use hands
        out or changes every attribute at once, which fails for the guard's module and the
        allowlist's.

        Args:
            namespace: The namespace, as written.
            owner: The object it belongs to.
        """
        parent = self.module.parent.get(namespace)
        if isinstance(parent, ast.Subscript) and parent.value is namespace:
            self._check_lookup(parent, owner, parent.slice, parent.ctx)
            return
        call = self.module.parent.get(parent) if parent is not None else None
        if (
            isinstance(parent, ast.Attribute)
            and parent.value is namespace
            and isinstance(call, ast.Call)
            and call.func is parent
            and (keys := _namespace_keys(parent.attr, call)) is not None
        ):
            context, names = keys
            for key in names:
                self._check_lookup(call, owner, key, context)
            return
        if self._protected(owner) and not self._in_the_guard():
            self._add(namespace, "guard state", self._owner_name(owner))

    def _check_lookup(
        self, where: ast.AST, owner: ast.expr | None, key: ast.AST | None, context: ast.expr_context
    ) -> None:
        """Check an attribute looked up by name, as ``getattr(sock, "sendall")`` looks one up.

        Args:
            where: The lookup.
            owner: What the attribute is read from, or None when the lookup doesn't say, as in
                ``operator.methodcaller("sendall")``.
            key: The attribute's name. One built from literals alone counts as the name it
                builds. One built from anything else can't be checked: it fails as guard state
                on the guard's module, the allowlist's, and their classes, and as unreadable on
                the built-ins, which hold ``__import__`` and ``exec``.
            context: Whether the attribute is read, assigned or deleted.
        """
        if (attribute := folded(key)) is None:
            if owner is not None and self._protected(owner) and not self._in_the_guard():
                self._add(where, "guard state", self._owner_name(owner))
            elif owner is not None and self._canonical(owner) == "builtins":
                self._add(where, "unreadable", "builtins")
            return
        for part in attribute.split("."):
            # An owner the lookup doesn't name gets a name no import or built-in can have.
            value = owner if owner is not None else ast.Name(id="?", ctx=ast.Load())
            node = ast.copy_location(ast.Attribute(value=value, attr=part, ctx=context), where)
            self.module.parent[node] = where
            self.module.scope[node] = self.module.scope.get(where, ())
            self.looked_up.append(node)
            self._check_reference(node)

    def _protected(self, owner: ast.expr) -> bool:
        """Say whether something belongs to the guard, or to a module on the allowlist.

        Args:
            owner: What an attribute belongs to, as written.

        Returns:
            True for the guard module, a module on the allowlist, anything in them, or a
            guarded class.
        """
        name = self._canonical(owner) or ""
        for module in self.program.protected:
            if name == module or name.startswith(f"{module}."):
                return True
        return self.program.network_class(name)

    def _owner_name(self, owner: ast.expr) -> str:
        """Name what an attribute belongs to, for a finding.

        Args:
            owner: What it belongs to, as written.

        Returns:
            The last part of its name, such as ``"imap_guard"``.
        """
        return (self._canonical(owner) or _dotted(owner) or "?").rpartition(".")[2]

    def _is_os(self, node: ast.Name | ast.Attribute | ast.Subscript, canonical: str | None) -> bool:
        """Say whether a function belongs to os, under any name.

        Args:
            node: The name or attribute, such as ``write`` or ``shutil.os.write``.
            canonical: What it names, if that can be followed.

        Returns:
            True for ``os.write``, ``posix.write``, ``from os import write`` and the like, and
            for a name the module doesn't define after ``from os import *``.
        """
        if canonical is not None and canonical.partition(".")[0] in _OS:
            return canonical.count(".") == 1
        if isinstance(node, ast.Attribute):
            return _last(node.value) in _OS
        return (
            isinstance(node, ast.Name)
            and canonical is None
            and node.id not in self.module.defined
            and bool(self.module.star_imports & _OS)
        )

    def _is_imap_class(self, name: str, canonical: str | None) -> bool:
        """Say whether a name is one of imaplib's or IMAPClient's connection classes.

        Args:
            name: The last part of what it names.
            canonical: What it names, if that can be followed.

        Returns:
            True for an IMAP class under any name.
        """
        if name not in IMAP_CLASSES:
            return False
        return canonical is None or _root(canonical) in ("imaplib", "imapclient")

    def _reads_attribute_of(self, node: ast.AST) -> bool:
        """Say whether a class is only read from, as in ``imaplib.IMAP4.error``, or subclassed.

        Args:
            node: Where the class is named.

        Returns:
            True if an attribute other than a dunder is read from it, or it is a base of a
            class, which the subclass check covers.
        """
        parent = self.module.parent.get(node)
        if isinstance(parent, ast.Attribute) and parent.value is node:
            return not (parent.attr.startswith("__") and parent.attr.endswith("__"))
        return isinstance(parent, ast.ClassDef) and node in parent.bases

    def _opens(
        self, node: ast.Name | ast.Attribute | ast.Subscript, canonical: str | None, name: str
    ) -> bool:
        """Say whether a method that opens a connection is used where it may not be.

        Args:
            node: The name or attribute.
            canonical: What it names, if that can be followed.
            name: The method's name, a key of :data:`OPENERS`.

        Returns:
            True for one called on an object, or reached through a module that isn't networking,
            such as ``loop.create_connection``; or for one a listed module hands on from a module
            this one may not use, such as ``ssl.create_connection``. False for one in a network
            module this module may not use, which the import check reports instead; for a name
            of our own code's, such as an enum member ``Kind.SMTP``, whose definition the scan
            reads where it is; and for a name assigned to, which opens nothing.
        """
        if isinstance(node, ast.Name | ast.Attribute) and not isinstance(node.ctx, ast.Load):
            return False
        if canonical is not None and canonical.startswith("mail_archive."):
            return False
        root = _root(canonical) if canonical is not None else None
        if root is None:
            return True
        return root in self.allowed and OPENERS[name] not in self.allowed

    def _own_send(
        self, node: ast.Name | ast.Attribute | ast.Subscript, canonical: str | None, name: str
    ) -> bool:
        """Say whether a ``send`` in a module allowed a network module is the module's own.

        Such a module may define and call a ``send()`` of its own, as #19's composer will,
        since the scan follows its sockets. One on a socket, or on a network module's class, as
        in ``imaplib.IMAP4.send``, still writes around the guard. So does every ``send`` in a
        module allowed imaplib or IMAPClient, such as the adapter: a socket that reached it by
        a route the scan doesn't follow, such as a callback's argument, would otherwise pass.

        Args:
            node: The name or attribute.
            canonical: What it names, if that can be followed.
            name: The last part of what it names.

        Returns:
            True for a ``send`` in a module allowed a network module, but not imaplib or
            IMAPClient, that is on neither.
        """
        if name != "send" or not self.networked or self.allowed & _IMAP_MODULES:
            return False
        if canonical is not None and _root(canonical, NETWORK) is not None:
            return False
        return not (isinstance(node, ast.Attribute) and self._is_socket(node.value))

    def _changes_the_guard(self, node: ast.Name | ast.Attribute | ast.Subscript) -> bool:
        """Say whether an attribute assignment or deletion changes the guard or network code.

        Args:
            node: The attribute.

        Returns:
            True if it is assigned to or deleted from the guard module, a module on the
            allowlist, anything in them, or a guarded class, as in ``WireGuard.outgoing = ...``
            or ``imap_adapter.verified_context = ...``.
        """
        if not isinstance(node, ast.Attribute) or isinstance(node.ctx, ast.Load):
            return False
        return self._protected(node.value)

    def _handle_below(self, node: ast.Attribute) -> bool:
        """Say whether an attribute chain already reached a socket before this attribute.

        Args:
            node: The attribute, such as ``.sock`` in ``client._imap.sock``.

        Returns:
            True if the chain under it holds a socket handle, which is reported instead.
        """
        current = node.value
        while isinstance(current, ast.Attribute | ast.Call):
            if isinstance(current, ast.Call):
                current = current.func
            elif current.attr in SOCKET_HANDLES:
                return True
            else:
                current = current.value
        return False

    def _check_sockets(self, nodes: list[ast.AST]) -> None:
        """Check that a module the allowlist gives a network module only checks its sockets.

        Args:
            nodes: The module's nodes. Attributes named by strings are checked too.
        """
        for node in [*nodes, *self.looked_up]:
            if isinstance(node, ast.Attribute) and node.attr == "socket":
                parent = self.module.parent.get(node)
                if not (isinstance(parent, ast.Call) and parent.func is node):
                    if self._canonical(node) is None:
                        self._add(node, "socket use", "socket")
                continue
            if not isinstance(node, ast.expr) or not self._is_socket(node):
                continue
            if isinstance(node, ast.Name | ast.Attribute) and not isinstance(node.ctx, ast.Load):
                continue
            if (use := self._socket_use(node)) is not None:
                self._add(node, "socket use", use)

    def _find_sockets(self, nodes: list[ast.AST]) -> None:
        """Find the names a socket is bound to, and the attributes it is kept in.

        After ``sock = client.socket()`` the name ``sock`` holds a socket; after
        ``self._raw = client.socket()``, both ``self._raw`` and any attribute named ``_raw``.

        Args:
            nodes: The module's nodes.
        """
        while True:
            before = len(self.socket_names), len(self.socket_attributes)
            for node in nodes:
                if isinstance(node, ast.Assign):
                    pairs = [(target, node.value) for target in node.targets]
                elif isinstance(node, ast.AnnAssign | ast.NamedExpr) and node.value is not None:
                    pairs = [(node.target, node.value)]
                elif isinstance(node, ast.withitem) and node.optional_vars is not None:
                    pairs = [(node.optional_vars, node.context_expr)]
                else:
                    continue
                for target, value in pairs:
                    if self._is_socket(value):
                        for name in _targets(target):
                            self.socket_names.add(name)
                            if "." in name:
                                self.socket_attributes.add(name.rpartition(".")[2])
            if (len(self.socket_names), len(self.socket_attributes)) == before:
                return

    def _is_socket(self, node: ast.expr) -> bool:
        """Say whether an expression is a socket, or a file over one.

        Args:
            node: The expression.

        Returns:
            True for a socket attribute such as ``conn.sock``, a call that returns a socket,
            such as ``client.socket()`` or ``create_connection(...)``, or a name bound to one.
        """
        while isinstance(node, ast.Await):
            node = node.value
        if isinstance(node, ast.Attribute) and node.attr in self.socket_attributes:
            return self._canonical(node) is None
        if isinstance(node, ast.Call):
            return _last(node.func) in SOCKET_MAKERS
        return _dotted(node) in self.socket_names

    def _socket_use(self, node: ast.expr) -> str | None:
        """Say what is done with a socket, if it is more than checking it.

        Args:
            node: The socket.

        Returns:
            None if the socket is bound to a name, checked with ``isinstance``, compared with
            ``is``, or asked for a TLS fact. Otherwise what is done: the attribute used, the
            call it is handed to, or the statement it is in.
        """
        parent = self.module.parent.get(node)
        if isinstance(parent, ast.Attribute):
            return None if parent.attr in SOCKET_FACTS | WRITERS else parent.attr
        if isinstance(parent, ast.Call):
            if parent.args[:1] == [node] and self._canonical(parent.func) in _CHECKS:
                return None
            return f"handed to {_last(parent.func) or 'a call'}"
        if isinstance(parent, ast.Compare):
            identity = all(isinstance(op, ast.Is | ast.IsNot) for op in parent.ops)
            return None if identity else "compare"
        if isinstance(parent, ast.Assign | ast.AnnAssign | ast.NamedExpr) and parent.value is node:
            targets = parent.targets if isinstance(parent, ast.Assign) else [parent.target]
            return None if all(list(_targets(target)) for target in targets) else "stored"
        if isinstance(parent, ast.withitem) and parent.context_expr is node:
            return None
        if isinstance(parent, ast.Await | ast.Expr):
            return None
        return type(parent).__name__.lower()
