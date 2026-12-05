"""The TUI hands each worker a function, never a coroutine object (#276).

A worker runs what it was handed only once its task takes its first step. One cancelled before
then, as a worker added to an exclusive group cancels the group's others, and as the app
cancels every worker as it ends, runs nothing: a function is never called, but a coroutine
object, made as ``run_worker()`` was called, is left never awaited. Python warns of that as the
garbage collector frees it, in whatever test runs then, which ``uv run pytest -W error``
(CONTRIBUTING.md) fails.
"""

import ast
import gc
import textwrap
from collections.abc import Iterator
from pathlib import Path

import pytest
from textual.app import App

from mail_archive.demo.mailbox import DemoMailbox
from mail_archive.tui.work import later
from tests.tui.helpers import SIZE, app_on, settle

#: The TUI's source, which the scan for run_worker() calls reads.
SOURCE = Path(__file__).resolve().parents[2] / "src" / "mail_archive" / "tui"

#: What makes a function of a function and its arguments: a call of one is a function to hand.
MAKERS = frozenset({"partial", "later"})

#: What has names of its own: a name the code inside binds isn't the code around it's.
SCOPES = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)

#: Each way the TUI handed a worker a coroutine object until #276, in ``handed()``, and each way
#: it hands one a function, in ``fine()``: the scan's own test.
SAMPLE = """
class Sample:
    def handed(self, row):
        self.run_worker(self._read(row), group="a", exclusive=True)
        self.run_worker(work=self._read(row))

        async def keep():
            pass

        self.run_worker(keep(), group="b")
        opening = self._open(row) if row.messages > 1 else self._read(row)
        self.run_worker(opening, group="c", exclusive=True)

    def fine(self, row):
        async def keep():
            pass

        opening = self._open if row.messages > 1 else self._read
        self.run_worker(self._refresh, group="a")
        self.run_worker(keep, group="b")
        self.run_worker(later(opening, row), group="c", exclusive=True)
        self.run_worker(partial(self._read, row), thread=True)
        self.app.run_worker(functools.partial(run_body, self, row), thread=True)
"""


def _work(node: ast.AST) -> ast.expr | None:
    """Give what a ``run_worker()`` call hands Textual: its first argument, or ``work=``.

    Args:
        node: Any node.

    Returns:
        What it hands; None when the node isn't such a call.
    """
    if not (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "run_worker"
    ):
        return None
    if node.args:
        return node.args[0]
    return next((keyword.value for keyword in node.keywords if keyword.arg == "work"), None)


def _calls_now(node: ast.expr) -> bool:
    """Say whether an expression calls a function as it is evaluated, which for an ``async
    def`` makes a coroutine object: any call but a :data:`MAKERS`' one, in either branch of a
    conditional too.

    Args:
        node: The expression.

    Returns:
        True if it does.
    """
    match node:
        case ast.Call(func=ast.Name(id=name)) | ast.Call(func=ast.Attribute(attr=name)):
            return name not in MAKERS
        case ast.Call():
            return True
        case ast.IfExp(body=body, orelse=orelse):
            return _calls_now(body) or _calls_now(orelse)
        case ast.BoolOp(values=values):
            return any(_calls_now(value) for value in values)
        case ast.NamedExpr(value=value):
            return _calls_now(value)
    return False


def _own(scope: ast.AST) -> Iterator[ast.AST]:
    """Go through a module's, a class's or a function's own code, leaving out the code of each
    class and function inside it, which has names of its own.

    Args:
        scope: The module, class or function.

    Yields:
        Each node of its own code.
    """
    for node in ast.iter_child_nodes(scope):
        yield node
        if not isinstance(node, SCOPES):
            yield from _own(node)


def _assigned(node: ast.AST, name: str) -> list[ast.expr]:
    """Give what a node assigns to a name.

    Args:
        node: Any node.
        name: The name.

    Returns:
        The value, if it is an assignment to the name; else nothing.
    """
    match node:
        case ast.Assign(targets=targets, value=value):
            named = any(isinstance(target, ast.Name) and target.id == name for target in targets)
            return [value] if named else []
        case ast.AnnAssign(target=ast.Name(id=target), value=value) if value is not None:
            return [value] if target == name else []
        case ast.NamedExpr(target=ast.Name(id=target), value=value):
            return [value] if target == name else []
    return []


def coroutine_workers(tree: ast.Module) -> list[ast.expr]:
    """Find what each ``run_worker()`` call in a module hands that is a coroutine object: a
    call, or a name the code around the call assigns one to, as ``_open_again()`` did.

    Args:
        tree: The module's code.

    Returns:
        What each such call hands, in the order of the calls.
    """
    found = []
    for scope in ast.walk(tree):
        if not isinstance(scope, SCOPES):
            continue
        own = list(_own(scope))
        for node in own:
            work = _work(node)
            if work is None:
                continue
            values = (
                [value for each in own for value in _assigned(each, work.id)]
                if isinstance(work, ast.Name)
                else []
            )
            if _calls_now(work) or any(_calls_now(value) for value in values):
                found.append(work)
    return sorted(found, key=lambda work: (work.lineno, work.col_offset))


def test_every_worker_in_the_tui_is_handed_a_function() -> None:
    """No ``run_worker()`` call in the TUI hands Textual a coroutine object, what calling an
    ``async def`` returns at once: each hands a function, which a worker calls once it starts,
    such as a method as itself, or what ``later()`` or ``partial()`` makes of one and its
    arguments.

    A tripwire for calls added later. It reads what each call hands, and what the code around
    the call assigns to a name it hands, so it can't see a coroutine object made elsewhere and
    passed in.
    """
    offenders = []
    starting = set()
    for path in sorted(SOURCE.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        where = path.relative_to(SOURCE.parent).as_posix()
        if any(_work(node) is not None for node in ast.walk(tree)):
            starting.add(where)
        offenders += [
            f"{where}:{work.lineno} {ast.unparse(work)}" for work in coroutine_workers(tree)
        ]

    assert offenders == []
    # The scan reads the modules that start workers.
    assert {"tui/app.py", "tui/widgets/message_list.py", "tui/widgets/explorer.py"} <= starting
    # And it catches each way the TUI handed a coroutine object, and passes each way it hands a
    # function.
    sample = coroutine_workers(ast.parse(textwrap.dedent(SAMPLE)))
    assert [ast.unparse(work) for work in sample] == [
        "self._read(row)",
        "self._read(row)",
        "keep()",
        "opening",
    ]


@pytest.mark.filterwarnings("error")
async def test_a_worker_replaced_before_it_starts_leaves_no_coroutine_never_awaited(
    demo_mailbox: DemoMailbox,
) -> None:
    """Two reads of the screen in one callback, as a job's end and a look for changes can ask
    for, replace the first's worker before it starts: it runs nothing, and leaves nothing that
    the garbage collector warns of as it frees it. With warnings as errors, as this test runs,
    "coroutine 'MailArchiveApp._refresh' was never awaited" failed whatever test ran then. The
    worker keeps its name and group."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        app.refresh_mail()
        first = [worker for worker in app.workers if worker.group == "refresh"]
        app.refresh_mail()  # Before the first worker's task has taken its first step.
        assert [worker.is_cancelled for worker in first] == [True]
        await settle(pilot)
        assert [worker.name for worker in first] == ["_refresh"]
        del first
        gc.collect()  # The replaced worker is in a reference cycle: freed here, not later.


class Reader(App[None]):
    """An app with a coroutine function to hand a worker, for :func:`later`'s test."""

    async def read(self, hits: object) -> object:
        """Give back what it was given.

        Args:
            hits: Anything.

        Returns:
            It.
        """
        return hits


class Hits:
    """What a search finds, for :func:`later`'s test: its repr is long, as 400 rows' is."""

    def __repr__(self) -> str:
        """Write it out at length."""
        return "HITS " * 10_000


async def test_later_names_the_worker_as_its_coroutine_did_and_leaves_its_arguments_out() -> None:
    """A worker handed ``later()``'s function is named after the function, as one handed its
    coroutine object is, and is described as briefly, by the function: its arguments, such as
    a search's hits, aren't written out on the UI thread as it starts."""
    app = Reader()
    hits = Hits()
    async with app.run_test():
        worker = app.run_worker(later(app.read, hits), group="read")
        assert await worker.wait() is hits
        coroutine = app.run_worker(app.read(hits), group="read")
        assert await coroutine.wait() is hits
    assert worker.name == coroutine.name == "read"
    assert "Reader.read" in worker.description
    assert "HITS" not in worker.description
