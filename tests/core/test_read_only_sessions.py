"""Sync, archive, the watchers and the reader get only the read-only session (#9, #178, #234;
D9, invariants 1 and 7).

Phase 2 adds a session that writes, so the rule that nothing automatic can change a server
needs a test of its own, in three parts:

- **By what they are given.** The session sync and archive take is an
  :class:`~mail_archive.core.imap.ImapSession`, which has no write to call: not the fake
  server's, not the real adapter's, and not the one a run's backends hand out as
  ``open_session``, the demo's or a real run's, whose ``cli.open_session`` is checked with the
  adapter's factories stood in for. On the demo, the sessions each account's watcher and the
  reader's foreground connection open, through the openers the TUI gives them, are read-only
  ones too.
- **Refused at run time.** Should a session that can write reach them anyway, in a way the scan
  below can't see, ``sync_account()``, ``link_by_bytes()`` and ``run_archive()`` raise before
  they send or write anything, and a watcher closes one that its login returns, its own or a
  borrowing sweep's, and ends (:func:`~mail_archive.core.imap.refuse_writable`). Each is
  checked with the fake server's writable session and the real adapter's.
- **By what they can reach.** The check reads syntax trees, never importing a module, as the
  I/O scan does (``tests/core/test_no_unguarded_io.py``). It fails on:

  - a name in :data:`WRITABLE`, which leads to a session that can write, in a module of
    :data:`READ_ONLY`: those sync, archive, the watchers and the foreground connection run in,
    and those that choose their sessions' openers. Identifiers, attributes, definitions,
    parameters, keywords, imports and string literals count, and so does a string built from
    literals alone, with ``+``, an f-string or a literal's ``join``, read as the I/O scan reads
    one (``network_scan.folded``), since a lookup can reach a name through one;
  - in those modules, a lookup whose name is built from anything else, or that is handed on
    rather than called, as in ``partial(getattr, session)``: ``getattr``,
    ``operator.attrgetter`` and ``methodcaller``, ``inspect.getattr_static``, and
    ``__getattribute__`` or ``__getattr__``, bound or not. An object's namespace, ``vars(x)`` or
    ``x.__dict__``, fails when read by such a key, or put to any use but reading one key, which
    hands it on, as in ``vars(x).get(name)``. ``inspect.getmembers()`` and
    ``getmembers_static()`` fail when put to any use, since each hands out every attribute with
    its name for such a key to pick, as in ``dict(inspect.getmembers(x))[name]``. A lookup by a name
    that leads to another lookup, to a namespace or to ``getmembers``, such as
    ``getattr(x, "__dict__")``, hands that one on too;
  - anywhere under ``src/``, an argument that reaches a name in :data:`WRITABLE`, or a lookup
    like those, in a call that starts sync, archive or a watcher (:data:`ENTRIES`). An argument
    reaches what it names; what each of those names is bound to where it is used, in its
    function, the functions around it or the module, and so on; and the whole of each function
    or class of the module that it reaches by name, or of each method and class attribute
    through ``self`` or ``cls``. So a ``flags_changed`` hook that writes fails in ``cli.py`` too,
    which isn't scanned whole, as it makes the writable session's factory for the TUI.
    ``functools.partial`` of an entry counts as a call of it. Any other use of an entry fails,
    such as a thread's ``target``, since its arguments can't be read, unless it is in an
    annotation.

  A finding that reaches no write but that a rule rejects is admitted by an entry in
  :data:`EXCEPTIONS`, with the reason, as the I/O scan admits its own; the tests fail once one
  is no longer needed.

**What it can't see.** It is a tripwire, not a proof: it sees names, not values. Of what an
argument reaches, it follows no parameter of a function, no attribute other than a method or a
class attribute through ``self`` or ``cls``, nothing put into a container after it was made,
and no function of another module: a writable session that comes that way passes it, and is
refused at run time instead; a hook that comes that way passes, unless its own module is in
:data:`READ_ONLY`, or the tests by value catch it. A name built at run time fails in each
lookup and namespace above, ``vars(x)[name]``, ``x.__dict__[name]``, ``__getattribute__``,
``__getattr__`` and ``inspect.getattr_static`` among them since #235, as does
``inspect.getmembers()`` since #321; but it passes as a key of a container of an object's
attributes found by value some other way, such as ``dataclasses.asdict(x)`` or
``x.__getstate__()``. Code it can't read at all, such as ``exec``, is the I/O scan's to refuse.
"""

import argparse
import ast
import asyncio
import inspect
import socket
import sqlite3
import textwrap
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, closing
from pathlib import Path
from typing import NamedTuple

import pytest

from mail_archive import cli
from mail_archive.backends import Backends
from mail_archive.config import Account, make_account
from mail_archive.core import imap, imap_adapter
from mail_archive.core.db import CACHE, CACHE_FILE, connect
from mail_archive.core.imap import ImapLoginError, ImapSession, WritableSession, refuse_writable
from mail_archive.core.imap_adapter import (
    GuardedIMAPClient,
    PasswordLogin,
    ReadOnlyImapSession,
    WritableImapSession,
)
from mail_archive.core.jobs import run_archive, start_archive
from mail_archive.core.links import link_by_bytes
from mail_archive.core.live import Ended, Refused, Watching
from mail_archive.core.state import attach_vault
from mail_archive.core.sync import sync_account
from mail_archive.core.vault import open_vault
from mail_archive.credentials import store_password
from mail_archive.demo import MIN_SIZE
from mail_archive.demo.fake_server import FakeImapServer
from mail_archive.demo.mailbox import DemoMailbox
from tests.archiving import ACCOUNT, sync, vault_files
from tests.conftest import DEMO_SEED
from tests.core.network_scan import folded
from tests.core.test_live import watching
from tests.core.test_state import Mailbox, letter
from tests.messages import note
from tests.scripted_imap import PASSWORD, ScriptedServer
from tests.tui.helpers import SIZE
from tests.tui.test_live import live_app, started

SOURCE = Path(__file__).parents[2] / "src" / "mail_archive"

# The policy. Each entry is a deliberate change, reviewed in its pull request.

#: The modules sync, archive, the watchers and the reader's foreground connection run in, and
#: those that choose their sessions' openers: core's engines, the TUI's jobs that drive them,
#: and the app. None may name anything in WRITABLE.
READ_ONLY = (
    "core/sync.py",
    "core/jobs.py",
    "core/live.py",
    "core/links.py",  # link_by_bytes, which runs after a sweep with its session (#178).
    "core/logins.py",  # RefusedLogins.log_in, which calls every opener below (#178).
    "core/opening.py",  # Foreground, the reader's connections (#178).
    "tui/syncing.py",
    "tui/archiving.py",
    "tui/live.py",  # Logins.log_in, for the watchers, the syncs, the archive and the reader.
    "tui/app.py",  # _open_session, which it gives Foreground; it writes through tui/writing.py.
)

#: The names that lead to a session that can write. None may appear in the modules above.
WRITABLE = frozenset(
    {
        "WritableSession",
        "WritableImapSession",
        "WritableSessionOpener",
        "FakeWritableImapSession",
        "connect_writable",
        "open_writable_session",
        "store_flags",
        "store_labels",
        "append_message",
        "plain_delete",
        "change_flags",
        "move_messages",
        "Remover",  # Archive & delete's delete step, on its writable session (#14).
        "record_removed",
        "run_plain_delete",  # Bulk Delete's journaled run, through a Remover (#15).
    }
)

#: What starts sync, archive or a watcher, each of which takes a session or an opener of one.
#: Every call of one under src/ has its arguments checked. ``link_by_bytes`` is the step of a
#: sync after its sweep, with the sweep's session; ``lend`` is ``AccountWatcher``'s, which logs
#: in with the opener it is given when the watcher has no connection to lend.
#: ``run_archive_delete`` archives and verifies through its session, which must not write; the
#: delete step it is handed is the one writer, which only :data:`EXCEPTIONS` admits.
ENTRIES = frozenset(
    {
        "sync_account",
        "link_by_bytes",
        "start_archive",
        "run_archive",
        "run_archive_delete",
        "AccountWatcher",
        "lend",
    }
)

#: inspect's functions that hand out every attribute of an object with its name, for a key the
#: scan can't read to pick one, as in ``dict(inspect.getmembers(x))[name]``.
MEMBERS = frozenset({"getmembers", "getmembers_static"})

#: The functions that look an attribute up by a name they are given: the built-in, operator's,
#: inspect's and an object's own; ``vars``, whose namespace's keys are names; and MEMBERS.
LOOKUPS = frozenset(
    {
        "getattr",
        "attrgetter",
        "methodcaller",
        "getattr_static",
        "__getattribute__",
        "__getattr__",
        "vars",
        *MEMBERS,
    }
)

#: What a name looked up can lead to that looks names up in turn: a lookup, or a namespace.
LOOKS_UP = LOOKUPS | {"__dict__"}

#: What a finding of each rule says.
RULES = {
    "writable": "names a session that can write",
    "computed": "looks up a name the scan can't read",
    "argument": "starts sync, archive or a watcher with what reaches a write",
    "handed on": "hands on what starts sync, archive or a watcher, so its arguments can't be read",
}

#: Findings admitted on review, by module, function (``"Class.method"``, or ``""`` for the
#: module's top level), rule and name, each with the reason it reaches no write. An argument's
#: name carries the start and the argument it reaches (:attr:`Finding.key`), so that the same
#: name handed to another start, or as another argument, isn't admitted.
EXCEPTIONS: dict[tuple[str, str, str, str], str] = {
    ("cli.py", "_delete_with", "argument", "Remover in run_archive_delete's argument 5"): (
        "archive & delete's delete step (#14): the one writer run_archive_delete is handed, on "
        "the job's own writable session, which only sends the delete of what the run verified; "
        "the run's archive and verify steps take the read-only session, as refuse_writable "
        "checks when it starts"
    ),
    (
        "cli.py",
        "_delete_with",
        "argument",
        "open_writable_session in run_archive_delete's argument 5",
    ): (
        "the writable session the delete step above takes mail off the server through, opened "
        "for the job alone and logged out at its end (D6)"
    ),
    ("tui/clearing.py", "_delete_with", "argument", "Remover in run_archive_delete's argument 5"): (
        "the TUI's archive & delete (#15), as cli._delete_with's: the one writer "
        "run_archive_delete is handed, on the job's own writable session from the same account, "
        "which only sends the delete of what the run verified; the run's archive and verify "
        "steps take the read-only session, as refuse_writable checks when it starts"
    ),
}

#: The writes a read-only session must not have.
WRITES = ("select", "store_flags", "store_labels", "move", "expunge", "append", "why_no_move")

SCANNED = "core/sync.py"  # Any module of READ_ONLY.
UNSCANNED = "cli.py"  # A module that isn't, whose starts of sync and archive are checked.

_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)


class Finding(NamedTuple):
    """A way to a session that can write, in a module under src/.

    Attributes:
        path: The module, relative to src/mail_archive, such as ``"core/sync.py"``.
        line: The line.
        rule: The rule it breaks, a key of :data:`RULES`.
        name: What breaks it, such as ``"store_flags"`` or ``"getattr"``.
        function: The function or class it is in, such as ``"Logins.log_in"``; ``""`` for the
            module's top level.
        slot: For the argument rule, the start and the argument the name reaches, such as
            ``"run_archive_delete's argument 5"`` or ``"sync_account's flags_changed="``.
    """

    path: str
    line: int
    rule: str
    name: str
    function: str = ""
    slot: str = ""

    @property
    def key(self) -> tuple[str, str, str, str]:
        """The entry of :data:`EXCEPTIONS` that would admit it: an argument's name with its
        slot, so that an exception admits it in that argument of that start alone."""
        name = f"{self.name} in {self.slot}" if self.slot else self.name
        return self.path, self.function, self.rule, name

    def __str__(self) -> str:
        """Say where, why and what, as ``path:line: why: what``, and the function it is in."""
        what = f"{self.name}, as {self.slot}" if self.slot else self.name
        where = f" (in {self.function})" if self.function else ""
        return f"{self.path}:{self.line}: {RULES[self.rule]}: {what}{where}"


class Scan:
    """A scan of modules under src/ for a way to a session that can write.

    Attributes:
        findings: What was found, in order of path and line, less what the exceptions admit.
        excepted: The exceptions that admitted a finding.
        started: The entries each module calls, by ``(path, entry)``, whose arguments the scan
            read.
    """

    def __init__(
        self,
        sources: Mapping[str, str],
        exceptions: Mapping[tuple[str, str, str, str], str] = EXCEPTIONS,
    ) -> None:
        """Scan some modules.

        Args:
            sources: Each module's source, by its path relative to src/mail_archive.
            exceptions: The findings to admit, as :data:`EXCEPTIONS` has them.
        """
        found: set[Finding] = set()
        self.started: set[tuple[str, str]] = set()
        for path, source in sources.items():
            module = _Module(path, source)
            if path in READ_ONLY:
                found.update(module.named())
            found.update(module.handed())
            self.started |= {(path, entry) for entry in module.started}
        self.excepted = {f.key for f in found if f.key in exceptions}
        self.findings = sorted(f for f in found if f.key not in exceptions)


class _Module:
    """One module's syntax tree, and what the scan finds in it.

    Attributes:
        started: The entries it calls, whose arguments :meth:`handed` read.
    """

    def __init__(self, path: str, source: str) -> None:
        """Parse a module.

        Args:
            path: Its path, relative to src/mail_archive.
            source: Its source.
        """
        self.path = path
        self.tree = ast.parse(source)
        self.parent: dict[ast.AST, ast.AST] = {}
        for node in ast.walk(self.tree):
            for child in ast.iter_child_nodes(node):
                self.parent[child] = node
        imported = [
            alias
            for node in ast.walk(self.tree)
            if isinstance(node, ast.Import | ast.ImportFrom)
            for alias in node.names
            if alias.asname
        ]
        # What a lookup or an entry is called here, under its own name or an import's.
        self.lookups = {name: name for name in LOOKUPS}
        self.entries = {name: name for name in ENTRIES}
        for alias in imported:
            name = alias.name.rpartition(".")[2]
            if name in LOOKUPS:
                self.lookups[alias.asname] = name
            if name in ENTRIES:
                self.entries[alias.asname] = name
        self.annotated = {node for each in _annotations(self.tree) for node in ast.walk(each)}
        self.started: set[str] = set()
        self._bound: dict[ast.AST, dict[str, list[ast.AST]]] = {}

    # --- The rules ---------------------------------------------------------------------------

    def named(self) -> Iterator[Finding]:
        """Each name in WRITABLE the module holds, and each lookup by a name the scan can't
        read: for a module of READ_ONLY."""
        for node in ast.walk(self.tree):
            for name in self.holds(node) & WRITABLE:
                yield self.finding(node, "writable", name)
            lookup = self.computed(node)
            if lookup is not None:
                yield self.finding(node, "computed", lookup)

    def handed(self) -> Iterator[Finding]:
        """Each argument of a start of sync, archive or a watcher that reaches a write, or a
        lookup by a name the scan can't read; and each use of an entry that isn't a call."""
        for node in ast.walk(self.tree):
            entry = self.entry(node)
            if entry is None or node in self.annotated:
                continue
            call = self.parent.get(node)
            if not isinstance(call, ast.Call):
                yield self.finding(node, "handed on", entry)
                continue
            if call.func is node:
                arguments = call.args
            elif _is_partial(call.func) and call.args and call.args[0] is node:
                arguments = call.args[1:]
            else:
                yield self.finding(node, "handed on", entry)
                continue
            self.started.add(entry)
            slots = [
                *(f"argument {position}" for position in range(1, len(arguments) + 1)),
                *(f"{keyword.arg}=" if keyword.arg else "**" for keyword in call.keywords),
            ]
            values = [*arguments, *(keyword.value for keyword in call.keywords)]
            for slot, argument in zip(slots, values, strict=True):
                names, lookups = self.reach(argument)
                for name in names & WRITABLE:
                    yield self.finding(argument, "argument", name, f"{entry}'s {slot}")
                for lookup in lookups:
                    yield self.finding(lookup, "computed", self.computed(lookup) or "")

    # --- What a node holds -------------------------------------------------------------------

    def holds(self, node: ast.AST) -> set[str]:
        """The names one node holds: an identifier, an attribute, a definition's or a
        parameter's name, a keyword, an import, a string literal or a string built from literals
        alone, and each part of a dotted name that ``attrgetter`` is given."""
        match node:
            case ast.Name(id=name) | ast.Attribute(attr=name) | ast.arg(arg=name):
                return {name}
            case ast.FunctionDef(name=name) | ast.AsyncFunctionDef(name=name):
                return {name}
            case ast.ClassDef(name=name) | ast.keyword(arg=str() as name):
                return {name}
            case ast.alias(name=name, asname=asname):
                return {name, asname or name, *name.split(".")}
            case ast.ImportFrom(module=str() as module):
                return set(module.split("."))
            case ast.Call(func=func, args=args) if self.lookup(func) == "attrgetter":
                return {part for arg in args if (text := folded(arg)) for part in text.split(".")}
            case ast.Constant() | ast.BinOp() | ast.JoinedStr() | ast.Call():
                text = folded(node)
                return set() if text is None else {text}
        return set()

    def lookup(self, node: ast.AST) -> str | None:
        """The lookup a node names, under any name the module imports it as."""
        match node:
            case ast.Name(id=name) if name in self.lookups:
                return self.lookups[name]
            case ast.Attribute(attr=name) if name in LOOKUPS:
                return name
        return None

    def namespace(self, node: ast.AST) -> str | None:
        """The namespace a node is, whose keys are an object's attributes' names: a call of
        ``vars``, under any name the module imports it as, or an object's ``__dict__``."""
        match node:
            case ast.Call(func=func) if self.lookup(func) == "vars":
                return "vars"
            case ast.Attribute(attr="__dict__"):
                return "__dict__"
        return None

    def computed(self, node: ast.AST) -> str | None:
        """The lookup a node makes by a name the scan can't read: a call of one whose name isn't
        built from string literals alone, or one handed on rather than called; or an object's
        namespace read by such a key, or put to any use but reading one key, which hands it on.

        Returns:
            One of :data:`LOOKUPS`, or ``"__dict__"``; None for any other node.
        """
        if (namespace := self.namespace(node)) is not None:
            item = self.parent.get(node)
            if isinstance(item, ast.Subscript) and item.value is node:
                return None if _readable_name(item.slice) else namespace
            return namespace
        if isinstance(node, ast.Call) and (lookup := self.lookup(node.func)) is not None:
            return None if _readable(lookup, node) else lookup
        lookup = self.lookup(node)
        call = self.parent.get(node)
        if lookup is None or (isinstance(call, ast.Call) and call.func is node):
            return None  # Not a lookup, or a call of one, which the call itself answers for.
        return lookup

    def entry(self, node: ast.AST) -> str | None:
        """The entry a node names, under any name the module imports it as."""
        match node:
            case ast.Name(id=name, ctx=ast.Load()) if name in self.entries:
                return self.entries[name]
            case ast.Attribute(attr=name, ctx=ast.Load()) if name in ENTRIES:
                return name
        return None

    # --- What an argument reaches ------------------------------------------------------------

    def reach(self, argument: ast.AST) -> tuple[set[str], set[ast.AST]]:
        """What an argument reaches: the names it holds, and the lookups it makes by a name the
        scan can't read; then the same of what each name it holds is bound to, of each function
        or class of the module it names, and of each method it names through ``self`` or
        ``cls``, and so on.

        Returns:
            The names, and the lookups.
        """
        names: set[str] = set()
        lookups: set[ast.AST] = set()
        seen: set[ast.AST] = set()
        stack = [argument]
        while stack:
            node = stack.pop()
            if node in seen:
                continue
            seen.add(node)
            names |= self.holds(node)
            if self.computed(node) is not None:
                lookups.add(node)
            match node:
                case ast.Name(ctx=ast.Load()):
                    stack.extend(self.bound(node))
                case ast.Attribute(value=ast.Name(id="self" | "cls")):
                    stack.extend(self.members(node))
            stack.extend(ast.iter_child_nodes(node))
        return names, lookups

    def bound(self, node: ast.Name) -> list[ast.AST]:
        """What a name is bound to where it is used, in the innermost function that binds it,
        else the module: each value assigned to it, ``with`` context or ``for`` iterable, the
        function or class it names, or its import. A parameter is bound to nothing the scan can
        follow."""
        for scope in self._scopes(node):
            found = self._bindings(scope).get(node.id)
            if found is not None:
                return found
        return []

    def members(self, node: ast.Attribute) -> list[ast.AST]:
        """What ``self.name`` or ``cls.name`` can be: the methods and class attributes by that
        name of the class the node is in."""
        up = self.parent.get(node)
        while up is not None and not isinstance(up, ast.ClassDef):
            up = self.parent.get(up)
        if up is None:
            return []
        return [value for each in up.body for name, value in _binds(each) if name == node.attr]

    def _scopes(self, node: ast.AST) -> Iterator[ast.AST]:
        """The functions a name in a node is looked up in, innermost first, then the module:
        not a class's body, which Python skips too."""
        up = self.parent.get(node)
        while up is not None:
            if isinstance(up, _SCOPES):
                yield up
            up = self.parent.get(up)
        yield self.tree

    def _bindings(self, scope: ast.AST) -> dict[str, list[ast.AST]]:
        """The names a function, or the module, binds, each with what it is bound to."""
        found = self._bound.get(scope)
        if found is not None:
            return found
        found = {}
        if isinstance(scope, _SCOPES):
            given = scope.args
            for arg in (*given.posonlyargs, *given.args, *given.kwonlyargs):
                found[arg.arg] = []
            for arg in (given.vararg, given.kwarg):
                if arg is not None:
                    found[arg.arg] = []
        stack: list[ast.AST] = [scope.body] if isinstance(scope, ast.Lambda) else [*scope.body]
        while stack:
            node = stack.pop()
            for name, value in _binds(node):
                found.setdefault(name, []).append(value)
            if not isinstance(node, (*_SCOPES, ast.ClassDef)):  # Their bodies are their own.
                stack.extend(ast.iter_child_nodes(node))
        self._bound[scope] = found
        return found

    def finding(self, node: ast.AST, rule: str, name: str, slot: str = "") -> Finding:
        """A finding at a node, with the functions and classes it is in, and for an argument,
        the start and the argument it reaches."""
        names = []
        up = self.parent.get(node)
        while up is not None:
            if isinstance(up, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                names.append(up.name)
            up = self.parent.get(up)
        function = ".".join(names[::-1])
        return Finding(self.path, getattr(node, "lineno", 0), rule, name, function, slot)


def _readable(lookup: str, call: ast.Call) -> bool:
    """Whether each name a lookup's call looks up is one the scan reads (:func:`_readable_name`):
    never for :data:`MEMBERS`, which name none and hand out every attribute."""
    if lookup in MEMBERS:
        return False
    if lookup in ("getattr", "getattr_static"):
        head, names = call.args[:2], call.args[1:2]
    elif lookup in ("__getattribute__", "__getattr__"):  # Bound, or a class's: (x, name).
        head, names = call.args, call.args[-1:]
    elif lookup == "methodcaller":  # Its keywords are the method's.
        head, names = call.args[:1], call.args[:1]
    else:  # attrgetter, which takes names alone.
        head, names = call.args, call.args
    if not names or any(isinstance(arg, ast.Starred) for arg in head):
        return False
    if lookup != "methodcaller" and call.keywords:
        return False
    return all(_readable_name(name) for name in names)


def _readable_name(node: ast.AST) -> bool:
    """Whether a name given as a string is built from string literals alone (``folded()``, as
    the I/O scan reads one), and leads to nothing that looks names up in turn, as
    ``getattr(x, "__dict__")`` would: a lookup it reaches by name is handed on."""
    text = folded(node)
    return text is not None and not LOOKS_UP.intersection(text.split("."))


def _is_partial(node: ast.AST) -> bool:
    """Whether a call's function is ``functools.partial``, by its usual names."""
    match node:
        case ast.Name(id="partial") | ast.Attribute(attr="partial"):
            return True
    return False


def _binds(node: ast.AST) -> Iterator[tuple[str, ast.AST]]:
    """The names a node binds, each with what it binds it to: the value assigned, the context
    manager of a ``with``, the iterable of a ``for``, the function or class defined, or the
    import."""
    match node:
        case ast.Assign(targets=targets, value=value):
            for target in targets:
                yield from ((name, value) for name in _targets(target))
        case (
            ast.AnnAssign(target=target, value=value)
            | ast.AugAssign(target=target, value=value)
            | ast.NamedExpr(target=target, value=value)
        ) if value is not None:
            yield from ((name, value) for name in _targets(target))
        case ast.With(items=items) | ast.AsyncWith(items=items):
            for item in items:
                if item.optional_vars is not None:
                    yield from ((name, item.context_expr) for name in _targets(item.optional_vars))
        case (
            ast.For(target=target, iter=source)
            | ast.AsyncFor(target=target, iter=source)
            | ast.comprehension(target=target, iter=source)
        ):
            yield from ((name, source) for name in _targets(target))
        case ast.FunctionDef(name=name) | ast.AsyncFunctionDef(name=name) | ast.ClassDef(name=name):
            yield name, node
        case ast.Import(names=aliases) | ast.ImportFrom(names=aliases):
            for alias in aliases:
                yield alias.asname or alias.name.partition(".")[0], alias
        case ast.ExceptHandler(name=str() as name, type=kind) if kind is not None:
            yield name, kind


def _targets(target: ast.AST) -> Iterator[str]:
    """The names an assignment's target binds: none for an attribute or an item."""
    match target:
        case ast.Name(id=name):
            yield name
        case ast.Tuple(elts=elts) | ast.List(elts=elts):
            for elt in elts:
                yield from _targets(elt)
        case ast.Starred(value=value):
            yield from _targets(value)


def _annotations(tree: ast.AST) -> Iterator[ast.AST]:
    """Each annotation in a tree: a parameter's, a return's, an annotated assignment's and a
    type alias's value."""
    for node in ast.walk(tree):
        match node:
            case ast.arg(annotation=ast.AST() as annotation) | ast.AnnAssign(annotation=annotation):
                yield annotation
            case (
                ast.FunctionDef(returns=ast.AST() as returns)
                | ast.AsyncFunctionDef(returns=ast.AST() as returns)
            ):
                yield returns
            case ast.TypeAlias(value=value):
                yield value


def _sources() -> dict[str, str]:
    """Read every module under src/mail_archive.

    Returns:
        Each module's source, by its path relative to src/mail_archive.
    """
    return {
        path.relative_to(SOURCE).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(SOURCE.rglob("*.py"))
    }


def _scan_one(
    path: str,
    source: str,
    exceptions: Mapping[tuple[str, str, str, str], str] = EXCEPTIONS,
) -> list[tuple[int, str, str]]:
    """Scan one module, written for a test, as if it were at a path.

    Returns:
        ``(line, rule, name)`` for each finding.
    """
    scan = Scan({path: textwrap.dedent(source)}, exceptions)
    return [(finding.line, finding.rule, finding.name) for finding in scan.findings]


def _changed(path: str, old: str, new: str) -> str:
    """A scratch copy of a module under src/, with one piece of it changed, never written.

    Raises:
        AssertionError: If the module doesn't hold the piece exactly once.
    """
    source = (SOURCE / path).read_text(encoding="utf-8")
    assert source.count(old) == 1, (path, old)
    return source.replace(old, new)


def _line(source: str, text: str) -> int:
    """The line a piece of a source ends on, which it holds once."""
    assert source.count(text) == 1, text
    return source[: source.index(text) + len(text)].count("\n") + 1


# --- The tree as it is -------------------------------------------------------------------------


@pytest.fixture(scope="module")
def src() -> dict[str, str]:
    """Every module under src/mail_archive as it is, read once for the tests that scan it."""
    return _sources()


@pytest.fixture(scope="module")
def src_scan(src: dict[str, str]) -> Scan:
    """The scan of src/ as it is, made once for the tests that read it."""
    return Scan(src)


def test_src_passes_the_tripwire(src: dict[str, str], src_scan: Scan) -> None:
    """Every module under src/ passes: those of READ_ONLY whole, and every start of sync,
    archive or a watcher by what its arguments reach."""
    assert set(READ_ONLY) <= src.keys()
    assert [str(finding) for finding in src_scan.findings] == []


@pytest.mark.parametrize("path", READ_ONLY)
def test_the_read_only_modules_cant_name_a_writable_session(path: str) -> None:
    """Sync, archive, the watchers, the foreground connection and what chooses their openers
    never name the writable session or its factories, nor look up a name the scan can't read."""
    source = (SOURCE / path).read_text(encoding="utf-8")
    assert [str(finding) for finding in Scan({path: source}).findings] == []


def test_the_write_names_are_the_ones_that_exist() -> None:
    """The list above names what is really there, so it can't go stale and pass by accident."""
    from mail_archive import backends
    from mail_archive.core import clearing, imap, imap_adapter, writes
    from mail_archive.demo import fake_server

    where = (backends, clearing, imap, imap_adapter, writes, fake_server)
    holders = (imap.WritableSession, imap_adapter.WritableImapSession)
    fields = set(backends.Backends.__dataclass_fields__)
    for name in WRITABLE:
        assert name in fields or any(hasattr(each, name) for each in (*where, *holders)), name
    assert "open_writable_session" in fields


def test_the_entries_are_the_ones_that_exist(src_scan: Scan) -> None:
    """Each entry is what starts sync, archive or a watcher, and the scan reads the arguments
    of a call of each under src/, cli.py's sync and archive among them, so the list can't go
    stale and pass by accident."""
    from mail_archive.core import jobs, links, live, sync

    holders = {
        "sync_account": sync,
        "link_by_bytes": links,
        "start_archive": jobs,
        "run_archive": jobs,
        "run_archive_delete": jobs,
        "AccountWatcher": live,
        "lend": live.AccountWatcher,
    }
    assert holders.keys() == ENTRIES
    for name, holder in holders.items():
        assert callable(getattr(holder, name)), name
    assert {entry for _, entry in src_scan.started} == ENTRIES
    assert {
        ("cli.py", "sync_account"),
        ("cli.py", "link_by_bytes"),
        ("cli.py", "start_archive"),
        ("cli.py", "run_archive"),
        ("cli.py", "run_archive_delete"),
        ("tui/syncing.py", "sync_account"),
        ("tui/syncing.py", "link_by_bytes"),
        ("tui/archiving.py", "run_archive"),
        ("tui/live.py", "AccountWatcher"),
        ("tui/live.py", "lend"),
    } <= src_scan.started


def test_the_exceptions_say_why_and_are_current(src: dict[str, str], src_scan: Scan) -> None:
    """Each exception has a reason, names a module and a rule that exist, and is still needed."""
    for key, reason in EXCEPTIONS.items():
        path, _, rule, _ = key
        assert reason, key
        assert path in src, key
        assert rule in RULES, key
        assert key in src_scan.excepted, key


# --- Scratch copies with their opener changed to the writable one ------------------------------

# A module that chooses an opener: what it says, and the change to it.
OPENERS = [
    pytest.param(
        "tui/live.py",
        "partial(_open_with, backends.open_session, account)",
        "partial(_open_with, backends.open_writable_session, account)",
        id="the-watchers-and-the-readers-logins",
    ),
    pytest.param(
        "core/opening.py",
        "session = self.open_session(account)",
        "session = self.open_writable_session(account)",
        id="the-foregrounds-fetch",
    ),
    pytest.param(
        "tui/app.py",
        "return self.logins.log_in(account)",
        "return self.backends.open_writable_session(account)",
        id="the-apps-foreground-opener",
    ),
    pytest.param(
        "tui/app.py",
        "Foreground(self._open_session, no_password=NO_PASSWORD)",
        "Foreground(self.backends.open_writable_session, no_password=NO_PASSWORD)",
        id="what-the-app-gives-foreground",
    ),
]


@pytest.mark.parametrize(("path", "old", "new"), OPENERS)
def test_an_opener_changed_to_the_writable_one_fails(path: str, old: str, new: str) -> None:
    """A scratch copy of the module with its opener changed fails the tripwire, on that line."""
    changed = _changed(path, old, new)
    findings = Scan({path: changed}).findings
    assert [(f.line, f.rule, f.name) for f in findings] == [
        (_line(changed, new), "writable", "open_writable_session")
    ]


# --- Names built in pieces ---------------------------------------------------------------------

# A module of READ_ONLY that looks a name up, and what the scan reports.
LOOKED_UP = [
    pytest.param(
        """
        def mark(session, uids):
            getattr(session, "store_" + "flags")(uids, set())
        """,
        [(3, "writable", "store_flags")],
        id="plus",
    ),
    pytest.param(
        """
        def mark(session, uids):
            getattr(session, f"store_{'flags'}")(uids, set())
        """,
        [(3, "writable", "store_flags")],
        id="an-f-string",
    ),
    pytest.param(
        """
        def mark(session, uids):
            getattr(session, "".join(["store", "_", "flags"]))(uids, set())
        """,
        [(3, "writable", "store_flags")],
        id="join",
    ),
    pytest.param(
        """
        def mark(session, uids):
            getattr(session, "_".join(("store", "flags")))(uids, set())
        """,
        [(3, "writable", "store_flags")],
        id="join-with-a-separator",
    ),
    pytest.param(
        """
        import operator
        def mark(session, uids):
            operator.methodcaller("store_" + "flags", uids, set())(session)
        """,
        [(4, "writable", "store_flags")],
        id="methodcaller",
    ),
    pytest.param(
        """
        from operator import attrgetter
        def mark(job, uids):
            attrgetter("session.store_flags")(job)(uids, set())
        """,
        [(4, "writable", "store_flags")],
        id="attrgetter-of-a-dotted-name",
    ),
    pytest.param(
        """
        def mark(session, uids, kind):
            getattr(session, "store_" + kind)(uids, set())
        """,
        [(3, "computed", "getattr")],
        id="a-name-built-from-a-variable",
    ),
    pytest.param(
        """
        def mark(session, uids, name):
            getattr(session, name)(uids, set())
        """,
        [(3, "computed", "getattr")],
        id="a-name-passed-in",
    ),
    pytest.param(
        """
        PREFIX = "store_"
        def mark(session, uids):
            getattr(session, f"{PREFIX}flags")(uids, set())
        """,
        [(4, "computed", "getattr")],
        id="an-f-string-of-a-constant",
    ),
    pytest.param(
        """
        def mark(session, uids, parts):
            getattr(session, "".join(parts))(uids, set())
        """,
        [(3, "computed", "getattr")],
        id="join-of-parts-passed-in",
    ),
    pytest.param(
        """
        import operator
        def mark(session, names):
            operator.attrgetter(*names)(session)
        """,
        [(4, "computed", "attrgetter")],
        id="attrgetter-of-names-passed-in",
    ),
    pytest.param(
        """
        from operator import methodcaller as call
        def mark(session, uids, name):
            call(name, uids)(session)
        """,
        [(4, "computed", "methodcaller")],
        id="methodcaller-under-another-name",
    ),
    pytest.param(
        """
        from functools import partial
        def marker(session):
            return partial(getattr, session)
        """,
        [(4, "computed", "getattr")],
        id="getattr-handed-on",
    ),
    pytest.param(
        """
        def opener(backends, key):
            return vars(backends)[key]
        """,
        [(3, "computed", "vars")],
        id="vars-by-a-key-passed-in",
    ),
    pytest.param(
        """
        def opener(backends, key):
            return backends.__dict__[key]
        """,
        [(3, "computed", "__dict__")],
        id="dict-by-a-key-passed-in",
    ),
    pytest.param(
        """
        def opener(backends, key):
            return backends.__getattribute__(key)
        """,
        [(3, "computed", "__getattribute__")],
        id="getattribute-by-a-key-passed-in",
    ),
    pytest.param(
        """
        import inspect
        def opener(backends, key):
            return inspect.getattr_static(backends, key)
        """,
        [(4, "computed", "getattr_static")],
        id="getattr-static-by-a-key-passed-in",
    ),
    pytest.param(
        """
        def opener(backends, wrapper, key):
            object.__getattribute__(backends, key)
            return wrapper.__getattr__(key)
        """,
        [(3, "computed", "__getattribute__"), (4, "computed", "__getattr__")],
        id="a-classs-getattribute-and-a-wrappers-getattr",
    ),
    pytest.param(
        """
        def opener(backends, key):
            namespace = vars(backends)
            return backends.__dict__.get(key) or namespace[key]
        """,
        [(3, "computed", "vars"), (4, "computed", "__dict__")],
        id="a-namespace-handed-on",
    ),
    pytest.param(
        """
        import builtins
        def opener(backends, key):
            getattr(backends, "__dict__")[key]
            return vars(builtins)["get" + "attr"](backends, key)
        """,
        [(4, "computed", "getattr"), (5, "computed", "vars")],
        id="a-namespace-or-a-lookup-reached-by-name",
    ),
    pytest.param(
        """
        import inspect
        def opener(backends, key):
            return dict(inspect.getmembers(backends))[key]
        """,
        [(4, "computed", "getmembers")],
        id="getmembers-by-a-key-passed-in",
    ),
    pytest.param(
        """
        import inspect
        from inspect import getmembers_static as members
        def opener(backends):
            find = inspect.getmembers
            getattr(inspect, "get" + "members")(backends)
            for name, value in members(backends):
                if name.endswith("_session"):
                    return value
        """,
        [
            (5, "computed", "getmembers"),
            (6, "computed", "getattr"),
            (7, "computed", "getmembers_static"),
        ],
        id="getmembers-handed-on-reached-by-name-or-walked",
    ),
]


@pytest.mark.parametrize(("source", "expected"), LOOKED_UP)
def test_a_name_built_in_pieces_is_caught(source: str, expected: list[object]) -> None:
    """A write reached through a name built from literals is seen; one built from anything else
    fails as a name the scan can't read, in each lookup and namespace, as does a lookup or a
    namespace handed on, or reached by name, and ``inspect.getmembers()`` put to any use."""
    assert _scan_one(SCANNED, source) == expected


@pytest.mark.parametrize(
    "source",
    [
        'getattr(event, "folder", None)',
        'getattr(session, "exam" + "ine")("INBOX")',
        'operator.attrgetter("account.id", "folder")(event)',
        'operator.methodcaller("examine", "INBOX")(session)',
        'vars(backends)["open_session"]',
        'vars(backends)["open_" + "session"]',
        'backends.__dict__["open_session"]',
        'backends.__getattribute__("open_session")',
        'object.__getattribute__(backends, "open_" + "session")',
        'inspect.getattr_static(backends, "open_session")',
    ],
)
def test_a_lookup_by_a_name_the_scan_reads_passes(source: str) -> None:
    """A lookup by a name built from literals alone, which names no write, passes."""
    assert _scan_one(SCANNED, source) == []


def test_an_exception_admits_a_reviewed_finding() -> None:
    """A lookup by a name passed in fails without its exception, and passes with only that."""
    source = """
        def field(event, name):
            return getattr(event, name)
        """
    assert _scan_one(SCANNED, source) == [(3, "computed", "getattr")]
    exceptions = {(SCANNED, "field", "computed", "getattr"): "reads a field of an event"}
    assert _scan_one(SCANNED, source, exceptions) == []


def test_an_exception_admits_only_its_function_rule_and_name() -> None:
    """An exception admits what it names and nothing else, and the scan says which it used."""
    source = """
        def field(event, name):
            return getattr(event, name)
        def mark(session, name):
            getattr(session, name)([1], set())
        """
    used = (SCANNED, "field", "computed", "getattr")
    unused = (SCANNED, "field", "computed", "methodcaller")
    exceptions = {used: "reads a field of an event", unused: "no longer needed"}
    scan = Scan({SCANNED: textwrap.dedent(source)}, exceptions)
    assert [(f.line, f.rule, f.name) for f in scan.findings] == [(5, "computed", "getattr")]
    assert scan.excepted == {used}


#: The start in cli._delete_with that its two exceptions admit the writable session to.
DELETE_STEP = (
    "return run_archive_delete(session, vault, vault_db, plan, remover, progress=progress)"
)


@pytest.mark.parametrize(
    ("new", "slot"),
    [
        pytest.param(
            DELETE_STEP.replace("(session,", "(writer,"),
            "run_archive_delete's argument 1",
            id="the writer as the read-only session",
        ),
        pytest.param(
            f"run_archive(writer, vault, vault_db, plan)\n            {DELETE_STEP}",
            "run_archive's argument 1",
            id="the writer handed to another start",
        ),
    ],
)
def test_the_delete_steps_exceptions_admit_the_writer_as_the_delete_step_alone(
    new: str, slot: str
) -> None:
    """cli._delete_with's exceptions admit its writable session in run_archive_delete's delete
    step, and nowhere else: handed in as the read-only session there, or to another start in the
    same function, it fails the scan, as refuse_writable would at run time."""
    scan = Scan({"cli.py": _changed("cli.py", DELETE_STEP, new)})

    found = [(f.rule, f.name, f.slot) for f in scan.findings]
    assert found == [("argument", "open_writable_session", slot)]
    assert len(scan.excepted) == 2


# --- What sync, archive and the watchers are handed --------------------------------------------

# A scratch copy of a module that starts sync or archive: what it says, the change to it, and
# what the scan reports, as the piece of the copy whose last line it is on, the rule and the
# name.
HOOKS = [
    pytest.param(
        "cli.py",
        "changes.append((folder, uidvalidity, uid, flags))",
        "changes.append((folder, uidvalidity, uid, flags)) or writer.store_flags([uid], flags)",
        [("flags_changed=partial(_flag_changed, changes)", "argument", "store_flags")],
        id="clis-flags-changed-hook-writes",
    ),
    pytest.param(
        "cli.py",
        "flags_changed=partial(_flag_changed, changes)",
        "flags_changed=lambda *change: backends.open_writable_session(account)",
        [("flags_changed=lambda", "argument", "open_writable_session")],
        id="clis-hook-a-lambda-that-opens-a-writer",
    ),
    pytest.param(
        "cli.py",
        "with backends.open_session(account) as session:\n"
        "                result = sync_account(\n"
        "                    session,",
        "with backends.open_writable_session(account) as session:\n"
        "                result = sync_account(\n"
        "                    session,",
        [
            (
                "result = sync_account(\n                    session,",
                "argument",
                "open_writable_session",
            )
        ],
        id="clis-sync-with-a-writable-session",
    ),
    pytest.param(
        "cli.py",
        "with backends.open_session(account) as session:\n"
        "                    result = run_archive(",
        "with backends.open_writable_session(account) as session:\n"
        "                    result = run_archive(",
        [("result = run_archive(", "argument", "open_writable_session")],
        id="clis-archive-with-a-writable-session",
    ),
    pytest.param(
        "tui/syncing.py",
        "changes.append((folder, uidvalidity, uid, flags))",
        "changes.append((folder, uidvalidity, uid, flags)) or writer.store_flags([uid], flags)",
        [
            ("flags_changed=partial(_collect, changes)", "argument", "store_flags"),
            ("writer.store_flags", "writable", "store_flags"),
        ],
        id="the-tuis-flags-changed-hook-writes",
    ),
    pytest.param(
        "tui/live.py",
        "flags_changed=partial(\n"
        "                syncing.rename_for_watcher, app.backends, app.config.vault, account.id\n"
        "            ),",
        "flags_changed=lambda changes: app.backends.open_writable_session(account),",
        [
            ("flags_changed=lambda", "argument", "open_writable_session"),
            ("app.backends.open_writable_session", "writable", "open_writable_session"),
        ],
        id="the-watchers-flags-changed-hook-writes",  # A watcher's renames (#400).
    ),
]


@pytest.mark.parametrize(("path", "old", "new", "expected"), HOOKS)
def test_a_start_handed_a_write_fails(
    path: str, old: str, new: str, expected: list[tuple[str, str, str]]
) -> None:
    """A scratch copy that hands sync or archive a hook that writes, or a writable session,
    fails the tripwire: from cli.py, which isn't scanned whole, as from a module that is."""
    changed = _changed(path, old, new)
    findings = Scan({path: changed}).findings
    assert [(f.line, f.rule, f.name) for f in findings] == sorted(
        (_line(changed, piece), rule, name) for piece, rule, name in expected
    )


# A module that isn't scanned whole, that starts sync, archive or a watcher, and what the scan
# reports.
STARTS = [
    pytest.param(
        """
        from mail_archive.core.sync import sync_account
        def run(backends, account, cache, password):
            with backends.open_writable_session(account, password=password) as session:
                sync_account(session, cache, account.id)
        """,
        [(5, "argument", "open_writable_session")],
        id="a-writable-session",
    ),
    pytest.param(
        """
        from functools import partial
        from mail_archive.core.sync import sync_account
        def run(app, backends, account, cache, password):
            session = backends.open_writable_session(account, password=password)
            app.run_worker(partial(sync_account, session, cache, account.id), thread=True)
        """,
        [(6, "argument", "open_writable_session")],
        id="through-partial",
    ),
    pytest.param(
        """
        from mail_archive.core.sync import sync_account as sweep
        def run(backends, account, cache, password):
            sweep(backends.open_writable_session(account, password=password), cache, account.id)
        """,
        [(4, "argument", "open_writable_session")],
        id="under-another-name",
    ),
    pytest.param(
        """
        import threading
        from mail_archive.core.sync import sync_account
        def run(session, cache, account):
            threading.Thread(target=sync_account, args=(session, cache, account.id)).start()
        """,
        [(5, "handed on", "sync_account")],
        id="a-threads-target",
    ),
    pytest.param(
        """
        from functools import partial
        from mail_archive.core.sync import sync_account
        def _apply(writer, uid, flags):
            writer.store_flags([uid], flags)
        def _note(writer, folder, uidvalidity, uid, flags):
            _apply(writer, uid, flags)
        def run(session, cache, account, writer):
            hook = partial(_note, writer)
            sync_account(session, cache, account.id, flags_changed=hook)
        """,
        [(10, "argument", "store_flags")],
        id="a-hook-bound-first-whose-helper-writes",
    ),
    pytest.param(
        """
        from mail_archive.core.sync import sync_account
        class Syncer:
            def note(self, folder, uidvalidity, uid, flags):
                self.writer.store_flags([uid], flags)
            def run(self, session, cache, account):
                sync_account(session, cache, account.id, flags_changed=self.note)
        """,
        [(7, "argument", "store_flags")],
        id="a-method-through-self",
    ),
    pytest.param(
        """
        from mail_archive.core.jobs import run_archive
        class Progress:
            def __init__(self, writer):
                self.writer = writer
            def __call__(self, event):
                self.writer.move_messages([event.uid], "Archive")
        def run(session, vault, vault_db, plan, writer):
            run_archive(session, vault, vault_db, plan, progress=Progress(writer))
        """,
        [(9, "argument", "move_messages")],
        id="a-progress-object-that-writes",
    ),
    pytest.param(
        """
        from functools import partial
        from mail_archive.core.live import AccountWatcher
        def watch(backends, account, data_dir, report):
            opener = partial(backends.open_writable_session, account)
            return AccountWatcher(account.id, opener, data_dir, report)
        """,
        [(6, "argument", "open_writable_session")],
        id="a-watcher-that-logs-in-to-write",
    ),
    pytest.param(
        """
        def sweep(watcher, backends, account, password):
            with watcher.lend(lambda: backends.open_writable_session(account, password=password)):
                return None
        """,
        [(3, "argument", "open_writable_session")],
        id="a-sweep-that-logs-in-to-write",
    ),
    pytest.param(
        """
        from mail_archive.core.sync import sync_account
        def run(session, cache, account, writer, name):
            sync_account(session, cache, account.id, flags_changed=getattr(writer, name))
        """,
        [(4, "computed", "getattr")],
        id="a-hook-looked-up-by-a-name-built-at-run-time",
    ),
    pytest.param(
        """
        from mail_archive.core.sync import sync_account
        def run(session, cache, account, writer, name):
            sync_account(session, cache, account.id, flags_changed=vars(writer)[name])
        """,
        [(4, "computed", "vars")],
        id="a-hook-read-from-a-namespace-by-a-name-built-at-run-time",
    ),
    pytest.param(
        """
        import inspect
        from mail_archive.core.sync import sync_account
        def run(session, cache, account, writer, name):
            hooks = dict(inspect.getmembers(writer))
            sync_account(session, cache, account.id, flags_changed=hooks[name])
        """,
        [(5, "computed", "getmembers")],
        id="a-hook-found-among-an-objects-members",
    ),
]


@pytest.mark.parametrize(("source", "expected"), STARTS)
def test_each_way_to_hand_a_start_a_write_is_caught(source: str, expected: list[object]) -> None:
    """A start of sync, archive or a watcher fails when what it is handed reaches a write, in
    whatever shape, or when it is handed on so its arguments can't be read."""
    assert _scan_one(UNSCANNED, source) == expected


def test_a_start_handed_only_reads_passes() -> None:
    """In a module that isn't scanned whole, a start whose arguments reach no write passes,
    whatever else the module names; so does an entry in an annotation."""
    source = """
        from functools import partial
        from mail_archive.core.imap import WritableSession
        from mail_archive.core.live import AccountWatcher
        from mail_archive.core.sync import sync_account
        def _note(changes, folder, uidvalidity, uid, flags):
            changes.append((folder, uidvalidity, uid, flags))
        def run(backends, account, cache, writer: WritableSession):
            changes = []
            with backends.open_session(account) as session:
                sync_account(session, cache, account.id, flags_changed=partial(_note, changes))
        def kept(watcher: AccountWatcher) -> AccountWatcher:
            return watcher
        """
    assert _scan_one(UNSCANNED, source) == []


# --- By what they are given --------------------------------------------------------------------


def test_sync_and_archive_take_only_a_read_only_session() -> None:
    """Their signatures name ImapSession, which has no write: a writable one is another type."""
    for function in (sync_account, run_archive):
        annotations = inspect.get_annotations(function)
        assert annotations.get("session") is ImapSession, function.__name__
    assert "session" not in inspect.signature(start_archive).parameters


def test_the_fake_servers_plain_session_has_no_writes() -> None:
    """connect() gives a session with no write to call; connect_writable() is the other one."""
    server = FakeImapServer()
    with server.connect() as session:
        _assert_read_only(session)


def test_the_adapters_classes_are_apart() -> None:
    """The read-only adapter has no write; the writable one has every one of them."""
    for name in WRITES:
        assert not hasattr(ReadOnlyImapSession, name), name
        assert hasattr(WritableImapSession, name), name


def test_the_demos_session_factories_are_apart(demo_mailbox: DemoMailbox) -> None:
    """A demo run hands out the same two factories, so what holds for a real run holds here."""
    backends = demo_mailbox.backends
    account = _account(demo_mailbox, next(iter(demo_mailbox.servers)))
    with backends.open_session(account) as session:
        assert not isinstance(session, WritableSession)
    password = backends.read_password(account)  # Handed to it, as the TUI's writes hand it (#320).
    with backends.open_writable_session(account, password=password) as writer:
        assert isinstance(writer, WritableSession)


async def test_the_watchers_and_the_foreground_open_read_only_sessions(tmp_path: Path) -> None:
    """On the demo, each account's watcher, and the reader's foreground connection, open
    read-only sessions through the openers the TUI gives them (tui/live.py, tui/app.py): by
    value, as the test above checks the factories."""
    demo = DemoMailbox(tmp_path / "demo", size=MIN_SIZE, seed=DEMO_SEED)
    demo.build()
    app = live_app(demo)
    # No poll: one that finds the watchers' writes as the test ends would start a refresh that
    # the closing app never runs, which -W error fails on.
    app.poll_seconds = 3600.0
    live = app.live
    assert live is not None
    opened: list[object] = []

    def open_each() -> None:  # Off the UI thread, as the app's own logins are (D6).
        for account in app.config.accounts:
            with live.sessions(account, automatic=True) as lent:  # The watcher's own.
                opened.append(lent)
            with app.foreground.open_session(account.id) as session:
                opened.append(session)

    async with app.run_test(size=SIZE) as pilot:
        await started(pilot, app)  # Every account watched, each through its watcher's login.
        await asyncio.to_thread(open_each)
    assert app.config.accounts
    assert len(opened) == 2 * len(app.config.accounts)
    for session in opened:
        _assert_read_only(session)


def _assert_read_only(session: object) -> None:
    """Check that a session is a read-only one, with no write to call."""
    assert isinstance(session, ImapSession)
    assert not isinstance(session, WritableSession)
    for name in WRITES:
        assert not hasattr(session, name), name


def _account(demo: DemoMailbox, account_id: str) -> object:
    """One of the demo's accounts, by its id."""
    from mail_archive.config import load_config

    config = load_config(
        demo.backends.config_path,
        default_vault=demo.backends.default_vault,
        required=True,
        check_vault=False,
    )
    return next(account for account in config.accounts if account.id == account_id)


# --- Refused at run time (#234) ----------------------------------------------------------------

#: A server that only the scripted sockets stand in for.
HOST = "imap.example.test"

#: The sessions that can write that each refusal is checked with: the fake server's, and the
#: real adapter's class on a scripted socket.
KINDS = ["fake", "adapter"]

#: What a session has sent since it was opened, oldest first.
type Sent = Callable[[], list[str]]


@pytest.fixture
def scripted(monkeypatch: pytest.MonkeyPatch) -> list[ScriptedServer]:
    """Stand a new scripted server in for each socket opened (``tests/scripted_imap.py``), so
    the real adapter's sessions run with no network.

    Returns:
        The servers, in the order they were opened.
    """
    opened: list[ScriptedServer] = []

    def accept(*args: object, **kwargs: object) -> ScriptedServer:
        opened.append(ScriptedServer())
        return opened[-1]

    monkeypatch.setattr(socket, "create_connection", accept)
    return opened


def _adapter[S: ReadOnlyImapSession](
    kind: type[S], scripted: list[ScriptedServer]
) -> tuple[S, Sent]:
    """Open a session of one of the real adapter's classes, logged in on a scripted socket, in
    plain text, as only a test may.

    Returns:
        The session, and the commands it has sent since it was opened.
    """
    client = GuardedIMAPClient(HOST, 143, ssl=False, writable=kind is WritableImapSession)
    client.login("ines", PASSWORD)
    session = kind(client)
    wire = scripted[-1]
    opened = len(wire.commands)
    return session, lambda: wire.commands[opened:]


def _writer(
    kind: str, server: FakeImapServer, scripted: list[ScriptedServer]
) -> tuple[WritableSession, Sent]:
    """Open a session that can write, of a kind: the fake server's, on ``server``, or the real
    adapter's, on a scripted socket.

    Returns:
        The session, and the commands it has sent since it was opened, with each call of the
        fake's that sends none, such as ``capabilities``, by its method's name.
    """
    if kind == "adapter":
        return _adapter(WritableImapSession, scripted)
    session = server.connect_writable()
    calls = server.calls
    return session, lambda: [c.command or c.method for c in calls.matching(session=session.number)]


def _two_notes() -> FakeImapServer:
    """A plain server with two notes in INBOX."""
    server = FakeImapServer()
    for number in (1, 2):
        server.add_message("INBOX", note(number))
    return server


def _dump(database: sqlite3.Connection) -> list[str]:
    """Everything a database holds, as the SQL that would make it again."""
    return list(database.iterdump())


@pytest.mark.parametrize("kind", KINDS)
def test_sync_refuses_a_session_that_can_write(
    kind: str, tmp_path: Path, scripted: list[ScriptedServer]
) -> None:
    """sync_account() handed a writable session raises before it sends anything, and leaves the
    cache as it was; a read-only session then syncs the same account."""
    server = _two_notes()
    writer, sent = _writer(kind, server, scripted)
    with closing(connect(tmp_path / CACHE_FILE, CACHE)) as cache:
        before = _dump(cache)
        with pytest.raises(TypeError, match="^sync takes only a read-only session"):
            sync_account(writer, cache, ACCOUNT)
        assert sent() == []
        assert _dump(cache) == before
        with server.connect() as session:  # The oracle: what the refusal kept from happening.
            assert sync_account(session, cache, ACCOUNT).swept
        assert _dump(cache) != before


@pytest.mark.parametrize("kind", KINDS)
def test_a_link_by_bytes_refuses_a_session_that_can_write(
    kind: str, tmp_path: Path, scripted: list[ScriptedServer]
) -> None:
    """link_by_bytes() handed a writable session raises before it sends anything, and leaves the
    cache and vault.db as they were; a read-only session then fetches the message the server
    renumbered, and links it to its vault copy."""
    box = Mailbox(tmp_path)
    try:
        box.add("INBOX", letter("alpha", message_id=False))
        box.sync()
        box.archive()
        box.server.reset_uidvalidity("INBOX")
        assert box.sync().swept
        writer, sent = _writer(kind, box.server, scripted)
        before = _dump(box.cache), _dump(box.vault_db)
        with (
            attach_vault(box.cache, box.vault),
            pytest.raises(TypeError, match="^a link by bytes takes only a read-only session"),
        ):
            link_by_bytes(writer, box.cache, box.vault_db, ACCOUNT)
        assert sent() == []
        assert (_dump(box.cache), _dump(box.vault_db)) == before
        assert box.link().copies == 1  # The oracle: what the refusal kept from happening.
    finally:
        box.close()


@pytest.mark.parametrize("kind", KINDS)
def test_an_archive_refuses_a_session_that_can_write(
    kind: str, tmp_path: Path, scripted: list[ScriptedServer]
) -> None:
    """run_archive() handed a writable session raises before it sends anything, and leaves the
    vault and vault.db as they were; a read-only session then archives the plan's messages."""
    server = _two_notes()
    vault = open_vault(tmp_path / "vault", create=True)
    with (
        closing(connect(tmp_path / CACHE_FILE, CACHE)) as cache,
        closing(vault.open_db()) as vault_db,
    ):
        sync(server, cache)
        plan = start_archive(vault, vault_db, cache, ACCOUNT)
        assert plan.job is not None
        writer, sent = _writer(kind, server, scripted)
        before = _dump(vault_db), vault_files(vault)
        with pytest.raises(TypeError, match="^an archive takes only a read-only session"):
            run_archive(writer, vault, vault_db, plan)
        assert sent() == []
        assert (_dump(vault_db), vault_files(vault)) == before
        with server.connect() as session:  # The oracle: what the refusal kept from happening.
            run_archive(session, vault, vault_db, plan)
        assert len(vault_files(vault)) == 2


@pytest.mark.parametrize("kind", KINDS)
def test_a_watcher_refuses_its_own_login_that_can_write(
    kind: str, tmp_path: Path, scripted: list[ScriptedServer]
) -> None:
    """A watcher whose opener returns a writable session closes it, sending nothing but the
    LOGOUT that closes it, and ends, saying why, without logging in again."""
    server = _two_notes()
    opened: list[Sent] = []

    def log_in() -> ImapSession:
        writer, sent = _writer(kind, server, scripted)
        opened.append(sent)
        return writer

    with watching(log_in, tmp_path) as (_, events):
        (ended,) = events.wait_for(Ended)
        time.sleep(0.3)  # Several of the watcher's waits before reconnecting.
    assert ended.reason is not None
    assert ended.reason.startswith("watching for new mail takes only a read-only session")
    assert [sent() for sent in opened] == [["LOGOUT"]]
    assert events.of(Watching) == []
    assert [call.method for call in server.calls] == (["logout"] if kind == "fake" else [])


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("opener", ["the-watchers", "the-sweeps"])
def test_a_watcher_refuses_a_sweeps_login_that_can_write(
    kind: str, opener: str, tmp_path: Path, scripted: list[ScriptedServer]
) -> None:
    """A watcher waiting for a sweep's login, after its own was refused, closes a writable
    session that lend() opens for the sweep, with the watcher's opener or the sweep's own,
    sending nothing but its LOGOUT; the sweep gets the error, and the watcher ends, saying why,
    with no login of its own."""
    server = _two_notes()
    opened: list[Sent] = []
    tries = 0

    def log_in_to_write() -> ImapSession:
        writer, sent = _writer(kind, server, scripted)
        opened.append(sent)
        return writer

    def watchers() -> ImapSession:  # Refused, then, the second time, a session that can write.
        nonlocal tries
        tries += 1
        if tries == 1 or opener == "the-sweeps":
            raise ImapLoginError("the server refused the login")
        return log_in_to_write()

    with watching(watchers, tmp_path) as (watcher, events):
        events.wait_for(Refused)
        lent = watcher.lend() if opener == "the-watchers" else watcher.lend(log_in_to_write)
        with pytest.raises(TypeError, match="^watching for new mail takes only"), lent:
            pytest.fail("the sweep was lent a session that can write")
        (ended,) = events.wait_for(Ended)
        time.sleep(0.3)  # Several of the watcher's waits before reconnecting.
    assert ended.reason is not None
    assert ended.reason.startswith("watching for new mail takes only a read-only session")
    assert [sent() for sent in opened] == [["LOGOUT"]]
    assert tries == (2 if opener == "the-watchers" else 1)
    assert events.of(Watching) == []


class _PassedOn:
    """A session wrapped as the suite's doctored sessions are, passing every call on."""

    def __init__(self, session: object) -> None:
        """Wrap a session."""
        self._session = session

    def __getattr__(self, name: str) -> object:
        """Pass a call on."""
        return getattr(self._session, name)


class _StoresFlags(_PassedOn):
    """A read-only session with one write of its own: still one that can write."""

    def store_flags(self, uids: object, flags: object, *, add: bool) -> None:
        """A write, never called."""
        raise AssertionError("a write was called")


def test_only_a_session_that_can_write_is_refused(scripted: list[ScriptedServer]) -> None:
    """The read-only sessions pass, the fake server's and the real adapter's, as they are or
    passed on through a wrapper. Each that can write is refused: the fake server's and the
    adapter's, as they are or through a wrapper, which isinstance() alone misses, and one with
    a single write. The check sends nothing."""
    server = FakeImapServer()
    reader, writer = server.connect(), server.connect_writable()
    adapter_reader, read_sent = _adapter(ReadOnlyImapSession, scripted)
    adapter_writer, write_sent = _adapter(WritableImapSession, scripted)
    for session in (reader, adapter_reader, _PassedOn(reader), _PassedOn(adapter_reader)):
        refuse_writable(session, "sync")
    wrapped = _PassedOn(writer)
    for session in (
        writer,
        adapter_writer,
        wrapped,
        _PassedOn(adapter_writer),
        _StoresFlags(reader),
    ):
        name = type(session).__name__
        with pytest.raises(TypeError, match=f"was handed a {name}, which can write"):
            refuse_writable(session, "sync")
    assert not isinstance(wrapped, WritableSession)  # What isinstance() alone would let by.
    assert list(server.calls) == []
    assert read_sent() == write_sent() == []


def test_the_methods_refused_are_the_ones_the_writable_session_adds() -> None:
    """refuse_writable() looks for each method WritableSession adds to ImapSession, read from
    the protocols, which are the writes this file's checks by value look for too."""
    assert imap._WRITES == set(WRITES)


# --- A real run's backends (#234) --------------------------------------------------------------

#: cli.py's two openers, as it has them, which no test stands in for before this is read.
OPEN_SESSION, OPEN_WRITABLE_SESSION = cli.open_session, cli.open_writable_session


def _stand_in[S: ReadOnlyImapSession](kind: type[S], opened: list[str]) -> Callable[..., S]:
    """Stand in for one of the adapter's factories, connect() or connect_writable(), whichever
    opens a session of a class: one logged in on a scripted socket, in plain text.

    Args:
        kind: The class.
        opened: Where to note each session's class, as it is opened.

    Returns:
        The factory.
    """

    def factory(host: str, port: int | None = None, *, login: PasswordLogin, **_: object) -> S:
        opened.append(kind.__name__)
        client = GuardedIMAPClient(host, 143, ssl=False, writable=kind is WritableImapSession)
        client.login(login.username, login.password)
        return kind(client)

    return factory


@pytest.fixture
def stood_in(monkeypatch: pytest.MonkeyPatch, scripted: list[ScriptedServer]) -> list[str]:
    """The adapter's two factories stood in for on scripted sockets, and the account's password
    in the test's keychain.

    Returns:
        The class of each session they opened, in order.
    """
    opened: list[str] = []
    monkeypatch.setattr(imap_adapter, "connect", _stand_in(ReadOnlyImapSession, opened))
    monkeypatch.setattr(imap_adapter, "connect_writable", _stand_in(WritableImapSession, opened))
    store_password(ACCOUNT, PASSWORD)
    return opened


def _real_account() -> Account:
    """An account of a run that isn't a demo, on a server only the scripted sockets answer."""
    return make_account({"id": ACCOUNT, "email": "ines@example.test", "host": HOST})


def _check_backends(
    backends: Callable[[argparse.Namespace], AbstractContextManager[Backends]],
) -> None:
    """Check what a run that isn't a demo hands out: cli.py's two openers, the read-only one as
    ``open_session``, and by value, a session that can't write from it.

    Args:
        backends: What sets the run up, as ``cli._backends`` does.
    """
    account = _real_account()
    with backends(argparse.Namespace(demo=False, verbose=False)) as run:
        assert run.open_session is OPEN_SESSION, "open_session isn't cli.open_session"
        assert run.open_writable_session is OPEN_WRITABLE_SESSION
        with run.open_session(account) as session:
            _assert_read_only(session)
            refuse_writable(session, "sync")
        with run.open_writable_session(account, password=PASSWORD) as writer:  # Handed (#320).
            assert isinstance(writer, WritableSession)


def test_a_real_runs_backends_hand_out_the_read_only_opener(
    stood_in: list[str], scripted: list[ScriptedServer]
) -> None:
    """A run that isn't a demo gets cli.open_session from _backends() as open_session, and
    cli.open_writable_session as open_writable_session; cli.open_session opens a session that
    can't write, through the adapter's connect(), stood in for, so no socket opens."""
    _check_backends(cli._backends)
    assert stood_in == ["ReadOnlyImapSession", "WritableImapSession"]
    assert len(scripted) == 2  # Each socket was a scripted one.


def test_the_backends_check_fails_with_the_writable_opener_as_open_session(
    stood_in: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run whose _backends() hands out the writable opener as open_session, as #208's review
    tried, fails the check above, which the scan let by."""
    monkeypatch.setattr(cli, "open_session", cli.open_writable_session)
    with pytest.raises(AssertionError, match="open_session isn't cli.open_session"):
        _check_backends(cli._backends)
    assert stood_in == []
