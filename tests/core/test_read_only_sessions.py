"""Sync, archive, the watchers and the reader get only the read-only session (#9, #178; D9,
invariants 1 and 7).

Phase 2 adds a session that writes, so the rule that nothing automatic can change a server
needs a test of its own, in two parts:

- **By what they are given.** The session sync and archive take is an
  :class:`~mail_archive.core.imap.ImapSession`, which has no write to call: not the fake
  server's, not the real adapter's, and not the one a run's backends hand out as
  ``open_session``. On the demo, the sessions each account's watcher and the reader's foreground
  connection open, through the openers the TUI gives them, are read-only ones too.
- **By what they can reach.** The check reads syntax trees, never importing a module, as the
  I/O scan does (``tests/core/test_no_unguarded_io.py``). It fails on:

  - a name in :data:`WRITABLE`, which leads to a session that can write, in a module of
    :data:`READ_ONLY`: those sync, archive, the watchers and the foreground connection run in,
    and those that choose their sessions' openers. Identifiers, attributes, definitions,
    parameters, keywords, imports and string literals count, and so does a string built from
    literals alone, with ``+``, an f-string or a literal's ``join``, since ``getattr`` can reach
    a name through one;
  - in those modules, a ``getattr``, ``operator.attrgetter`` or ``operator.methodcaller`` whose
    name is built from anything else, or that is handed on rather than called, as in
    ``partial(getattr, session)``;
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
and no function of another module: a writable session or a hook that comes that way passes,
unless its own module is in :data:`READ_ONLY`, or the tests by value catch it. It misses names
built at run time other than for the three lookups: ``vars(x)[name]``, ``x.__dict__[name]``,
``__getattribute__`` and ``inspect.getattr_static``. Code it can't read at all, such as
``exec``, is the I/O scan's to refuse.
"""

import ast
import asyncio
import inspect
import textwrap
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import NamedTuple

import pytest

from mail_archive.core.imap import ImapSession, WritableSession
from mail_archive.core.imap_adapter import ReadOnlyImapSession, WritableImapSession
from mail_archive.core.jobs import run_archive, start_archive
from mail_archive.core.sync import sync_account
from mail_archive.demo import MIN_SIZE
from mail_archive.demo.fake_server import FakeImapServer
from mail_archive.demo.mailbox import DemoMailbox
from tests.conftest import DEMO_SEED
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
    }
)

#: What starts sync, archive or a watcher, each of which takes a session or an opener of one.
#: Every call of one under src/ has its arguments checked. ``link_by_bytes`` is the step of a
#: sync after its sweep, with the sweep's session; ``lend`` is ``AccountWatcher``'s, which logs
#: in with the opener it is given when the watcher has no connection to lend.
ENTRIES = frozenset(
    {"sync_account", "link_by_bytes", "start_archive", "run_archive", "AccountWatcher", "lend"}
)

#: The functions that look an attribute up by a name they are given.
LOOKUPS = frozenset({"getattr", "attrgetter", "methodcaller"})

#: What a finding of each rule says.
RULES = {
    "writable": "names a session that can write",
    "computed": "looks up a name the scan can't read",
    "argument": "starts sync, archive or a watcher with what reaches a write",
    "handed on": "hands on what starts sync, archive or a watcher, so its arguments can't be read",
}

#: Findings admitted on review, by module, function (``"Class.method"``, or ``""`` for the
#: module's top level), rule and name, each with the reason it reaches no write.
EXCEPTIONS: dict[tuple[str, str, str, str], str] = {}

#: The writes a read-only session must not have.
WRITES = ("select", "store_flags", "store_labels", "move", "append", "why_no_move")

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
    """

    path: str
    line: int
    rule: str
    name: str
    function: str = ""

    @property
    def key(self) -> tuple[str, str, str, str]:
        """The entry of :data:`EXCEPTIONS` that would admit it."""
        return self.path, self.function, self.rule, self.name

    def __str__(self) -> str:
        """Say where, why and what, as ``path:line: why: what``, and the function it is in."""
        where = f" (in {self.function})" if self.function else ""
        return f"{self.path}:{self.line}: {RULES[self.rule]}: {self.name}{where}"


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
            for argument in [*arguments, *(keyword.value for keyword in call.keywords)]:
                names, lookups = self.reach(argument)
                for name in names & WRITABLE:
                    yield self.finding(argument, "argument", name)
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
                return {part for arg in args if (text := _folded(arg)) for part in text.split(".")}
            case ast.Constant() | ast.BinOp() | ast.JoinedStr() | ast.Call():
                text = _folded(node)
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

    def computed(self, node: ast.AST) -> str | None:
        """The lookup a node makes by a name the scan can't read: a call of one whose name isn't
        built from string literals alone, or one handed on rather than called.

        Returns:
            ``"getattr"``, ``"attrgetter"`` or ``"methodcaller"``; None for any other node.
        """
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

    def finding(self, node: ast.AST, rule: str, name: str) -> Finding:
        """A finding at a node, with the functions and classes it is in."""
        names = []
        up = self.parent.get(node)
        while up is not None:
            if isinstance(up, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                names.append(up.name)
            up = self.parent.get(up)
        return Finding(self.path, getattr(node, "lineno", 0), rule, name, ".".join(names[::-1]))


def _folded(node: ast.AST) -> str | None:
    """The string an expression builds from string literals alone: a literal, ``+`` of two, an
    f-string of them, or a literal's ``join`` of a list or tuple of them.

    Returns:
        The string; None if the expression is built from anything else.
    """
    match node:
        case ast.Constant(value=str() as text):
            return text
        case ast.BinOp(left=left, op=ast.Add(), right=right):
            parts = [_folded(left), _folded(right)]
        case ast.JoinedStr(values=values):
            parts = [_folded(value) for value in values]
        case ast.FormattedValue(value=value, conversion=-1, format_spec=None):
            return _folded(value)
        case ast.Call(
            func=ast.Attribute(value=glue, attr="join"),
            args=[ast.List(elts=elts) | ast.Tuple(elts=elts)],
            keywords=[],
        ):
            joiner = _folded(glue)
            parts = [_folded(elt) for elt in elts]
            texts = [part for part in parts if part is not None]
            return None if joiner is None or len(texts) < len(parts) else joiner.join(texts)
        case _:
            return None
    texts = [part for part in parts if part is not None]
    return None if len(texts) < len(parts) else "".join(texts)


def _readable(lookup: str, call: ast.Call) -> bool:
    """Whether each name a lookup's call looks up is built from string literals alone."""
    if lookup == "getattr":
        head, names = call.args[:2], call.args[1:2]
    elif lookup == "methodcaller":  # Its keywords are the method's.
        head, names = call.args[:1], call.args[:1]
    else:  # attrgetter, which takes names alone.
        head, names = call.args, call.args
    if not names or any(isinstance(arg, ast.Starred) for arg in head):
        return False
    if lookup != "methodcaller" and call.keywords:
        return False
    return all(_folded(name) is not None for name in names)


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
    from mail_archive.core import imap, imap_adapter, writes
    from mail_archive.demo import fake_server

    where = (backends, imap, imap_adapter, writes, fake_server)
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
        "Foreground(self._open_session)",
        "Foreground(self.backends.open_writable_session)",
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
]


@pytest.mark.parametrize(("source", "expected"), LOOKED_UP)
def test_a_name_built_in_pieces_is_caught(source: str, expected: list[object]) -> None:
    """A write reached through a name built from literals is seen; one built from anything else
    fails as a name the scan can't read."""
    assert _scan_one(SCANNED, source) == expected


@pytest.mark.parametrize(
    "source",
    [
        'getattr(event, "folder", None)',
        'getattr(session, "exam" + "ine")("INBOX")',
        'operator.attrgetter("account.id", "folder")(event)',
        'operator.methodcaller("examine", "INBOX")(session)',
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
        def run(backends, account, cache):
            with backends.open_writable_session(account) as session:
                sync_account(session, cache, account.id)
        """,
        [(5, "argument", "open_writable_session")],
        id="a-writable-session",
    ),
    pytest.param(
        """
        from functools import partial
        from mail_archive.core.sync import sync_account
        def run(app, backends, account, cache):
            session = backends.open_writable_session(account)
            app.run_worker(partial(sync_account, session, cache, account.id), thread=True)
        """,
        [(6, "argument", "open_writable_session")],
        id="through-partial",
    ),
    pytest.param(
        """
        from mail_archive.core.sync import sync_account as sweep
        def run(backends, account, cache):
            sweep(backends.open_writable_session(account), cache, account.id)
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
        def sweep(watcher, backends, account):
            with watcher.lend(lambda: backends.open_writable_session(account)) as session:
                return session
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
    account = next(iter(demo_mailbox.servers))
    with backends.open_session(_account(demo_mailbox, account)) as session:
        assert not isinstance(session, WritableSession)
    with backends.open_writable_session(_account(demo_mailbox, account)) as writer:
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
