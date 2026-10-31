"""The scan behind test_no_unguarded_io.py: ways around the wire guard, found in syntax trees.

It parses each module it is given and never imports one. test_no_unguarded_io.py describes the
rules and holds the policy, the allowlist above all. This module holds what counts as network
I/O, and the machinery:

- :class:`_Module` indexes one module: what each name refers to through the imports, each
  node's parent and scope, and the nodes inside annotations;
- :class:`_Program` follows a name from one module into another that hands it on, as
  ``imap_adapter.imaplib`` hands on imaplib, and says which classes subclass a network class;
- :class:`_Check` applies the rules to one module. In a module on the allowlist, it also follows
  each socket to the names it is bound to, and checks what is done with it.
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
        "xmlrpc.client",
        "xmlrpc.server",
        # logging's handlers that send records over a network.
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

#: Methods that open a connection, whatever they are called on, and the module each belongs
#: to; "" for asyncio's event loop.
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
}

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
#: through file objects, as core/files.py does.
DESCRIPTOR_WRITERS = frozenset(
    {"copy_file_range", "pwrite", "pwritev", "splice", "write", "writev"}
)

#: Attributes that hold a connection's socket, a file over it, or the connection inside a
#: client. Outside the allowlist nothing reads them.
SOCKET_HANDLES = frozenset(
    {"_imap", "_imaplib_file", "_sock", "_sslobj", "sock", "socket", "sslobj", "writefile"}
)

#: Attributes that hold a socket or a file over one, for the check inside the allowlist.
SOCKET_ATTRIBUTES = frozenset(
    {"_imaplib_file", "_sock", "_sslobj", "file", "sock", "sslobj", "writefile"}
)

#: What may be read from a socket inside the allowlist: facts about its TLS.
SOCKET_FACTS = frozenset({"cipher", "context", "getpeercert", "version"})

#: Each rule, by the name a finding gives it, and what breaking it means.
RULES = {
    "import": "uses a network module outside the allowlist",
    "open": "opens a connection outside the allowlist",
    "imap": "builds an IMAP connection without the guard",
    "subclass": "subclasses a network class that GUARDED_CLASSES doesn't list",
    "guard first": "subclasses an imaplib class without GuardedConnection first",
    "past the guard": "reaches past the guard's overrides to the class beneath",
    "write": "writes around the guard",
    "socket": "reaches a connection's socket outside the allowlist",
    "socket use": "does more with a socket than check it",
    "guard state": "changes the guard, or a module on the allowlist, from outside it",
    "unreadable": "runs code, or imports a module, that the scan can't read",
    "guard write": "can't find the guard's own write",
}

_OS = frozenset({"_os", "nt", "os", "posix"})
_RUNS_CODE = frozenset({"builtins.compile", "builtins.eval", "builtins.exec"})
# Modules, and a function, that run code the scan can't read, or load it from a file.
_UNREADABLE = frozenset(
    {
        "_ctypes",
        "cffi",
        "code",
        "codeop",
        "ctypes",
        "importlib.machinery",
        "importlib.reload",
        "importlib.util",
        "runpy",
        "zipimport",
    }
)
_IMPORTERS = frozenset({"builtins.__import__", "importlib.__import__", "importlib.import_module"})
# Lookups by name, and what each does with the attribute it names.
_LOOKUPS = {
    "builtins.getattr": ast.Load,
    "builtins.setattr": ast.Store,
    "builtins.delattr": ast.Del,
}
_DUNDER_LOOKUPS = {
    "__getattribute__": ast.Load,
    "__getattr__": ast.Load,
    "__setattr__": ast.Store,
    "__delattr__": ast.Del,
}
_OPERATOR_LOOKUPS = frozenset({"operator.attrgetter", "operator.methodcaller"})
_PAST_THE_GUARD = frozenset({"__base__", "__bases__", "__mro__", "__subclasses__", "mro"})
_CHECKS = frozenset({"builtins.isinstance", "builtins.issubclass"})
_BUILTINS = frozenset(dir(builtins))
# Network modules that one module can hand to another as an attribute: email.utils.socket.
_TOP_LEVEL = frozenset(name for name in NETWORK if "." not in name)


class Policy(NamedTuple):
    """What the scan allows. test_no_unguarded_io.py sets it, and says why.

    Attributes:
        allowlist: The modules that may use network modules, by path relative to
            src/mail_archive: the network modules each may use, and why.
        guarded_classes: The classes that may subclass a network class, by path and name, and
            why each is guarded.
        guard_write: The one write to a socket allowed: the guard's module, the function it is
            in, and the call, as ``ast.unparse`` spells it.
    """

    allowlist: Mapping[str, tuple[Set[str], str]]
    guarded_classes: Mapping[tuple[str, str], str]
    guard_write: tuple[str, str, str]


class Finding(NamedTuple):
    """A way around the guard, in a module under src/.

    Attributes:
        path: The module, relative to src/mail_archive, such as ``"core/sync.py"``.
        line: The line, or 0 for something missing from the module.
        rule: The rule it breaks, a key of :data:`RULES`.
        name: What breaks it, such as ``"imaplib"`` or ``"sendall"``.
    """

    path: str
    line: int
    rule: str
    name: str

    def __str__(self) -> str:
        """Say where, why and what, as ``path:line: why: what``."""
        return f"{self.path}:{self.line}: {RULES[self.rule]}: {self.name}"


class Scan:
    """A scan of modules under src/ for ways around the guard.

    Attributes:
        findings: What was found, in order of path and line.
        imported: The network modules each module imports, by path.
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
        self.findings = sorted(found)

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


def _literal(node: ast.AST | None) -> str | None:
    """Read a string literal.

    Args:
        node: The node, or None.

    Returns:
        The string, or None if the node isn't a string literal.
    """
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _module_name(path: str) -> str:
    """Name a module under src/mail_archive by its path.

    Args:
        path: The path, such as ``"core/sync.py"`` or ``"core/__init__.py"``.

    Returns:
        Its dotted name, such as ``"mail_archive.core.sync"`` or ``"mail_archive.core"``.
    """
    parts = ["mail_archive", *path.removesuffix(".py").split("/")]
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _unreadable(name: str) -> str | None:
    """Find the module that runs code the scan can't read, if a qualified name is in one.

    Args:
        name: The name, such as ``"importlib.util.spec_from_file_location"``.

    Returns:
        The entry of ``_UNREADABLE`` it is in, such as ``"importlib.util"``; or None.
    """
    for entry in _UNREADABLE:
        if name == entry or name.startswith(f"{entry}."):
            return entry
    return None


def _root(name: str) -> str | None:
    """Find the network module a qualified name is in, if any.

    Args:
        name: The name, such as ``"imapclient.tls.IMAP4_TLS"``.

    Returns:
        The innermost entry of :data:`NETWORK` that the name is in, such as ``"socket"`` for
        ``"ssl.socket.create_connection"``, which ssl hands on; or None.
    """
    parts = name.split(".")
    if parts[0] == "mail_archive":
        return None
    found = None
    for end in range(1, len(parts) + 1):
        if (prefix := ".".join(parts[:end])) in NETWORK:
            found = prefix
        elif end > 1 and parts[end - 1] in _TOP_LEVEL:
            found = parts[end - 1]
    return found


class _Module:
    """A module's syntax tree, and what its names refer to.

    Attributes:
        path: The module's path, relative to src/mail_archive.
        name: Its dotted name, such as ``"mail_archive.core.sync"``.
        tree: Its syntax tree.
        parent: Each node's parent.
        scope: The classes and functions each node is in, such as ``("Session", "run")``.
        annotations: The nodes inside annotations, which never open or write a connection.
        bindings: Each name an import binds, and what it names, such as ``"Client"`` to
            ``"imapclient.IMAPClient"``.
        classes: The classes defined at the top level, by name.
        defined: Every name the module defines or assigns, so a local ``compile`` isn't taken
            for the built-in one.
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

    def _index(self, node: ast.AST, scope: tuple[str, ...]) -> None:
        """Note what one node binds, defines or annotates.

        Args:
            node: The node.
            scope: The classes and functions it is in.
        """
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    self.bindings[alias.asname] = alias.name
                else:
                    top = alias.name.partition(".")[0]
                    self.bindings[top] = top
        elif isinstance(node, ast.ImportFrom):
            base = self.imported_from(node)
            for alias in node.names:
                if alias.name != "*":
                    self.bindings[alias.asname or alias.name] = f"{base}.{alias.name}"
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
                    self.annotations.update(ast.walk(annotation))
        elif isinstance(node, ast.AnnAssign):
            self.annotations.update(ast.walk(node.annotation))
        elif isinstance(node, ast.TypeAlias):
            self.annotations.update(ast.walk(node.value))
        elif isinstance(node, ast.arg):
            self.defined.add(node.arg)
        elif isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            self.defined.add(node.id)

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

    def qualified(self, node: ast.AST) -> str | None:
        """Say what a name or a chain of attributes refers to, through the imports.

        Args:
            node: The node, such as ``lib.IMAP4`` after ``import imaplib as lib``.

        Returns:
            The qualified name, such as ``"imaplib.IMAP4"``: a class defined here gets this
            module's name, an unbound built-in gets ``builtins``, and a module named by a
            literal in ``sys.modules`` or ``import_module`` gets that name. None if the node
            doesn't start from one of those.
        """
        if isinstance(node, ast.Name):
            if node.id in self.bindings:
                return self.bindings[node.id]
            if node.id in self.classes:
                return f"{self.name}.{node.id}"
            if node.id in _BUILTINS and node.id not in self.defined:
                return f"builtins.{node.id}"
            return None
        if isinstance(node, ast.Attribute):
            base = self.qualified(node.value)
            return None if base is None else f"{base}.{node.attr}"
        if isinstance(node, ast.Subscript) and self.qualified(node.value) == "sys.modules":
            return _literal(node.slice)
        if isinstance(node, ast.Call) and node.args and (name := _literal(node.args[0])):
            function = self.qualified(node.func)
            if function == "importlib.import_module":
                return name
            if function in ("builtins.__import__", "importlib.__import__"):
                return name.partition(".")[0]
        return None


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
        if head == "asyncio" and tail.partition(".")[0] in ASYNCIO_STREAMS:
            name = f"asyncio.streams.{tail}"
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
        return _root(name) is not None or self.network_class(name)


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
        self.listed = entry is not None
        self.allowed = frozenset(entry[0]) if entry else frozenset()
        self.imported: set[str] = set()  # The network modules this module imports.
        self.unreadable: set[str] = set()  # The modules it imports that the scan can't read.
        self.exempt: set[ast.AST] = set()
        self.looked_up: list[ast.Attribute] = []  # Attributes named by strings, as getattr does.
        self.found: set[Finding] = set()

    def run(self) -> set[Finding]:
        """Check the module.

        Returns:
            What was found.
        """
        nodes = list(ast.walk(self.module.tree))
        self._find_guard_write(nodes)
        for node in nodes:
            if isinstance(node, ast.Import | ast.ImportFrom):
                self._check_import(node)
        for node in nodes:
            if isinstance(node, ast.ClassDef):
                self._check_class(node)
            elif isinstance(node, ast.Name | ast.Attribute):
                self._check_reference(node)
        if self.listed:
            self._check_sockets(nodes)
        return self.found

    def _add(self, node: ast.AST, rule: str, name: str) -> None:
        """Note a finding.

        Args:
            node: Where it is.
            rule: The rule it breaks.
            name: What breaks it.
        """
        self.found.add(Finding(self.module.path, getattr(node, "lineno", 0), rule, name))

    def _canonical(self, node: ast.AST) -> str | None:
        """Say what a node names, followed through every module that hands it on.

        Args:
            node: The node.

        Returns:
            The qualified name, or None.
        """
        return self.program.canonical(self.module.qualified(node))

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
                self._add(node, "import", root)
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
        if (
            imaplib.intersection(names)
            and self._canonical(node.bases[0]) != self.program.guard_class
        ):
            self._add(node, "guard first", node.name)

    def _check_reference(self, node: ast.Name | ast.Attribute) -> None:
        """Check one name or attribute, wherever it appears.

        Args:
            node: The node.
        """
        if node in self.module.annotations or node in self.exempt:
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

    def _rule(
        self,
        node: ast.Name | ast.Attribute,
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
        if canonical in _RUNS_CODE:
            return "unreadable", name
        if name in WRITERS:
            return "write", name
        if name in DESCRIPTOR_WRITERS and self._is_os(node, canonical):
            return "write", f"os.{name}"
        if name == "wire_guard" or self._changes_the_guard(node):
            return None if self.module.path == self.policy.guard_write[0] else ("guard state", name)
        if name in _PAST_THE_GUARD or (canonical == "builtins.super" and call and call.args):
            return "past the guard", name
        if name == "_create_IMAP4":
            return "imap", name
        if self._is_imap_class(name, canonical) and not self._reads_attribute_of(node):
            return "imap", canonical or name
        if name in OPENERS and self._opens(canonical, name):
            return "open", name
        return None

    def _check_attribute(self, node: ast.Attribute, canonical: str | None) -> None:
        """Check an attribute for a network module, a network class, or a socket.

        Args:
            node: The attribute.
            canonical: What it names, if that can be followed.
        """
        if canonical is None:
            if not self.listed and node.attr in SOCKET_HANDLES and not self._handle_below(node):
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
                self._add(node, "import", root)
        elif self._foreign_class(canonical):
            self._add(node, "open", node.attr)

    def _check_lookup_by_name(
        self,
        node: ast.Name | ast.Attribute,
        canonical: str | None,
        name: str,
        call: ast.Call | None,
    ) -> bool:
        """Check a module or an attribute named by a string, as ``getattr`` names one.

        Args:
            node: The name or attribute that does the lookup, such as ``getattr``.
            canonical: What it names, if that can be followed.
            name: The last part of what it names.
            call: The call it is the function of, if any.

        Returns:
            True if the node looks something up by name, whether or not the name can be read.
        """
        parent = self.module.parent.get(node)
        if canonical == "sys.modules":
            self._check_named_module(node, self._module_key(node))
        elif canonical in _IMPORTERS:
            self._check_named_module(node, call.args[0] if call and call.args else None)
        elif canonical in _LOOKUPS:
            if call is not None and len(call.args) > 1:
                self._check_lookup(call, call.args[0], call.args[1], _LOOKUPS[canonical]())
        elif canonical in _OPERATOR_LOOKUPS:
            if call is not None and call.args:
                self._check_lookup(call, None, call.args[0], ast.Load())
        elif canonical == "builtins.vars":
            subscript = self.module.parent.get(call) if call is not None else None
            if isinstance(subscript, ast.Subscript) and subscript.value is call and call.args:
                self._check_lookup(subscript, call.args[0], subscript.slice, subscript.ctx)
        elif isinstance(node, ast.Attribute) and name == "__dict__":
            if isinstance(parent, ast.Subscript) and parent.value is node:
                self._check_lookup(parent, node.value, parent.slice, parent.ctx)
        elif isinstance(node, ast.Attribute) and name in _DUNDER_LOOKUPS and call is not None:
            if len(call.args) > 1 and _literal(call.args[1]) is not None:
                owner, key = call.args[0], call.args[1]  # object.__setattr__(conn, "send", f)
            else:
                owner, key = node.value, call.args[0] if call.args else None
            self._check_lookup(call, owner, key, _DUNDER_LOOKUPS[name]())
        else:
            return False
        return True

    def _check_named_module(self, node: ast.AST, key: ast.AST | None) -> None:
        """Check a module named by a string, as ``import_module`` or ``sys.modules`` name one.

        Args:
            node: Where it is named.
            key: The name given, or None if there is none to read.
        """
        if (target := _literal(key)) is not None:
            self._check_imported(node, target)
        else:
            self._add(node, "unreadable", _last(node) or "")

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

    def _check_lookup(
        self, where: ast.AST, owner: ast.expr | None, key: ast.AST | None, context: ast.expr_context
    ) -> None:
        """Check an attribute looked up by name, as ``getattr(sock, "sendall")`` looks one up.

        Args:
            where: The lookup.
            owner: What the attribute is read from, or None when the lookup doesn't say, as in
                ``operator.methodcaller("sendall")``.
            key: The attribute's name. A name built at run time can't be checked.
            context: Whether the attribute is read, assigned or deleted.
        """
        if (attribute := _literal(key)) is None:
            return
        for part in attribute.split("."):
            # An owner the lookup doesn't name gets a name no import or built-in can have.
            value = owner if owner is not None else ast.Name(id="?", ctx=ast.Load())
            node = ast.copy_location(ast.Attribute(value=value, attr=part, ctx=context), where)
            self.module.parent[node] = where
            self.looked_up.append(node)
            self._check_reference(node)

    def _is_os(self, node: ast.Name | ast.Attribute, canonical: str | None) -> bool:
        """Say whether a write function belongs to os, under any name.

        Args:
            node: The name or attribute, such as ``write`` or ``shutil.os.write``.
            canonical: What it names, if that can be followed.

        Returns:
            True for ``os.write``, ``posix.write``, ``from os import write`` and the like.
        """
        if canonical is not None and canonical.partition(".")[0] in _OS:
            return canonical.count(".") == 1
        return isinstance(node, ast.Attribute) and _last(node.value) in _OS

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

    def _opens(self, canonical: str | None, name: str) -> bool:
        """Say whether a method that opens a connection is used where it may not be.

        Args:
            canonical: What it names, if that can be followed.
            name: The method's name, a key of :data:`OPENERS`.

        Returns:
            True for one called on an object, or reached through a module that isn't networking,
            such as ``loop.create_connection``; or for one a listed module hands on from a module
            this one may not use, such as ``ssl.create_connection``. False for one in a network
            module this module may not use, which the import check reports instead.
        """
        root = _root(canonical) if canonical is not None else None
        if root is None:
            return True
        return root in self.allowed and OPENERS[name] not in self.allowed

    def _changes_the_guard(self, node: ast.Name | ast.Attribute) -> bool:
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
        owner = self._canonical(node.value) or ""
        for module in self.program.protected:
            if owner == module or owner.startswith(f"{module}."):
                return True
        return self.program.network_class(owner)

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
        """Check that each socket, in a module on the allowlist, is only checked.

        Args:
            nodes: The module's nodes. Attributes named by strings are checked too.
        """
        sockets = self._socket_names(nodes)
        for node in [*nodes, *self.looked_up]:
            if isinstance(node, ast.Attribute) and node.attr == "socket":
                parent = self.module.parent.get(node)
                if not (isinstance(parent, ast.Call) and parent.func is node):
                    if self._canonical(node) is None:
                        self._add(node, "socket use", "socket")
                continue
            if not isinstance(node, ast.expr) or not self._is_socket(node, sockets):
                continue
            if isinstance(node, ast.Name | ast.Attribute) and not isinstance(node.ctx, ast.Load):
                continue
            if (use := self._socket_use(node)) is not None:
                self._add(node, "socket use", use)

    def _socket_names(self, nodes: list[ast.AST]) -> set[str]:
        """Find the names a socket is bound to, as ``sock`` in ``sock = client.socket()``.

        Args:
            nodes: The module's nodes.

        Returns:
            The dotted names, such as ``"sock"`` or ``"self._sock"``.
        """
        names: set[str] = set()
        while True:
            before = len(names)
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
                    if self._is_socket(value, names):
                        names.update(_targets(target))
            if len(names) == before:
                return names

    def _is_socket(self, node: ast.expr, names: set[str]) -> bool:
        """Say whether an expression is a socket, or a file over one.

        Args:
            node: The expression.
            names: The names known to hold a socket.

        Returns:
            True for a socket attribute such as ``conn.sock``, a call that returns a socket,
            such as ``client.socket()`` or ``create_connection(...)``, or a name bound to one.
        """
        while isinstance(node, ast.Await):
            node = node.value
        if isinstance(node, ast.Attribute) and node.attr in SOCKET_ATTRIBUTES:
            return self._canonical(node) is None
        if isinstance(node, ast.Call):
            function = _last(node.func)
            if function == "socket" or function in OPENERS:
                return True
        return _dotted(node) in names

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
