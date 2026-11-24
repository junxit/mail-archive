"""Sync and archive get only the read-only session (#9, D9, invariants 1 and 7).

Phase 2 adds a session that writes, so the rule that nothing automatic can change a server
needs a test of its own, in two parts:

- **By what they are given.** The session sync and archive take is an
  :class:`~mail_archive.core.imap.ImapSession`, which has no write to call: not the fake
  server's, not the real adapter's, and not the one a run's backends hand out as
  ``open_session``.
- **By what they can reach.** The modules that sync and archive run in never name the writable
  session, its factories, or the backends' ``open_writable_session``, so no change to them can
  quietly pick one up. The check reads their syntax trees, as the I/O scan does
  (``tests/core/test_no_unguarded_io.py``), and it is a tripwire, not a proof: it sees names,
  not values.
"""

import ast
import inspect
from pathlib import Path

import pytest

from mail_archive.core.imap import ImapSession, WritableSession
from mail_archive.core.imap_adapter import ReadOnlyImapSession, WritableImapSession
from mail_archive.core.jobs import run_archive, start_archive
from mail_archive.core.sync import sync_account
from mail_archive.demo.fake_server import FakeImapServer
from mail_archive.demo.mailbox import DemoMailbox

SOURCE = Path(__file__).parents[2] / "src" / "mail_archive"

#: The modules sync and archive run in: core's engines, and the TUI's jobs that drive them.
AUTOMATIC = (
    "core/sync.py",
    "core/jobs.py",
    "core/live.py",
    "tui/syncing.py",
    "tui/archiving.py",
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

#: The writes a read-only session must not have.
WRITES = ("select", "store_flags", "store_labels", "move", "append", "why_no_move")


def _named(path: str) -> set[str]:
    """Every name a module's syntax tree holds: identifiers, attributes and string literals.

    String literals count because a name can be reached through ``getattr``, as the I/O scan's
    rule says.

    Args:
        path: The module, relative to ``src/mail_archive``.

    Returns:
        The names.
    """
    tree = ast.parse((SOURCE / path).read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            found.add(node.id)
        elif isinstance(node, ast.Attribute):
            found.add(node.attr)
        elif isinstance(node, ast.alias):
            found.update((node.name, node.asname or node.name))
            found.update(node.name.split("."))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            found.add(node.value)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.update(node.module.split("."))
    return found


@pytest.mark.parametrize("path", AUTOMATIC)
def test_the_automatic_modules_cant_name_a_writable_session(path: str) -> None:
    """Sync, archive and the watchers never name the writable session or its factories."""
    assert (SOURCE / path).is_file(), path
    assert WRITABLE & _named(path) == set(), path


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
        assert isinstance(session, ImapSession)
        assert not isinstance(session, WritableSession)
        for name in WRITES:
            assert not hasattr(session, name), name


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
