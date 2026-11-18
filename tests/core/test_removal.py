"""What removing a message from the vault takes (#33): its files, the folders they hold it for,
and whether it is, or may be, the last copy, which takes a second confirmation."""

import shutil
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from mail_archive.core import bin as vault_bin
from mail_archive.core.db import CACHE, CACHE_FILE, transaction
from mail_archive.core.db import connect as connect_database
from mail_archive.core.listing import SERVER, VAULT
from mail_archive.core.removal import Loss, plan_removal
from mail_archive.core.state import (
    VAULT_SCHEMA,
    Detail,
    Place,
    attach_vault,
    server_row_states,
    vault_row_states,
)
from mail_archive.core.vault import MAILDIR, Vault, open_vault, retire_account
from mail_archive.demo.fake_server import FakeImapServer
from mail_archive.demo.mailbox import DemoMailbox
from tests.archiving import archive, sync
from tests.conftest import copy_demo
from tests.core.test_bin import Crash, crash
from tests.messages import note

WHEN = datetime(2026, 9, 24, 7, 30, tzinfo=UTC)


@pytest.fixture
def demo(demo_mailbox: DemoMailbox, tmp_path: Path) -> DemoMailbox:
    """A copy of the shared demo mailbox, which has mail of every state.

    Returns:
        The copy.
    """
    return copy_demo(demo_mailbox, tmp_path / "demo")


@contextmanager
def opened(demo: DemoMailbox) -> Iterator[sqlite3.Connection]:
    """The demo's header cache, with its vault.db attached."""
    path = demo.backends.data_dir / CACHE_FILE
    with closing(connect_database(path, CACHE)) as cache:
        with attach_vault(cache, open_vault(demo.vault_root)):
            yield cache


def vault_copies(cache: sqlite3.Connection, account: str) -> dict[tuple[Place, Detail], list[int]]:
    """An account's vault copies, by state."""
    ids = [
        row
        for (row,) in cache.execute(
            f"SELECT id FROM {VAULT_SCHEMA}.messages WHERE account = ? ORDER BY id",  # noqa: S608
            (account,),
        )
    ]
    found: dict[tuple[Place, Detail], list[int]] = {}
    for row, state in sorted(vault_row_states(cache, ids).items()):
        found.setdefault((state.place, state.detail), []).append(row)
    return found


def test_only_copy_is_the_last_copy(demo: DemoMailbox) -> None:
    """A vault copy the last complete sweep found on no folder is the last copy: its removal
    asks twice. Its file holds it for the folder it was archived from."""
    with opened(demo) as cache:
        row = vault_copies(cache, "work")[Place.ONLY_COPY, Detail.NONE][0]
        plan = plan_removal(cache, VAULT, row, demo.vault_root)
        ((name,),) = cache.execute(
            f"SELECT f.name FROM {VAULT_SCHEMA}.messages m "  # noqa: S608
            f"JOIN {VAULT_SCHEMA}.folders f ON f.id = m.folder_id WHERE m.id = ?",
            (row,),
        ).fetchall()

    assert plan is not None and [file.row for file in plan.files] == [row]
    assert (plan.loss, plan.asks_twice, plan.kept) == (Loss.LAST, True, False)
    assert plan.folders == (name,)
    assert plan.files[0].path.startswith("Maildir/work/")


def test_a_copy_the_server_has_too_asks_once(demo: DemoMailbox) -> None:
    """A vault copy whose message is on the server too loses nothing more than the vault's
    file: one confirmation."""
    with opened(demo) as cache:
        row = vault_copies(cache, "work")[Place.IN_VAULT, Detail.NONE][0]
        plan = plan_removal(cache, VAULT, row, demo.vault_root)

    assert plan is not None and (plan.loss, plan.asks_twice, plan.in_trash) == (
        Loss.NONE,
        False,
        False,
    )


def test_a_server_row_in_the_vault_takes_every_file_state_counts_for_it(demo: DemoMailbox) -> None:
    """A server row's message is removed by its vault copies, as state matches them, so that
    once they are gone the row reads server only; a server-only row has none."""
    with opened(demo) as cache:
        ids = [row for (row,) in cache.execute("SELECT id FROM server_messages WHERE present = 1")]
        states = server_row_states(cache, ids)
        archived = next(row for row in ids if states[row].place is Place.IN_VAULT)
        server_only = next(row for row in ids if states[row].place is Place.SERVER_ONLY)
        plan = plan_removal(cache, SERVER, archived, demo.vault_root)
        nothing = plan_removal(cache, SERVER, server_only, demo.vault_root)

    assert plan is not None and plan.files and plan.loss is Loss.NONE
    assert nothing is not None and nothing.files == ()


def test_a_row_that_is_gone_has_no_plan(demo: DemoMailbox) -> None:
    """A row gone since the list read it gives no plan; a kind that is neither is refused."""
    with opened(demo) as cache:
        assert plan_removal(cache, VAULT, 10**9, demo.vault_root) is None
        assert plan_removal(cache, SERVER, 10**9, demo.vault_root) is None
        with pytest.raises(ValueError, match="SERVER or VAULT"):
            plan_removal(cache, 7, 1, demo.vault_root)


def test_a_retired_accounts_server_copy_counts_as_unknown(demo: DemoMailbox) -> None:
    """A retired account's copies keep the state its last sync saw (#92), and its server isn't
    checked any more: a server copy it shows may be gone, so it may be the last copy, and asks
    twice. Only copy stays the last copy."""
    retire_account(demo.vault_root, "work", host="imap.fennick.test", username="robin")
    with opened(demo) as cache:
        copies = vault_copies(cache, "work")
        on_server = plan_removal(
            cache, VAULT, copies[Place.IN_VAULT, Detail.NONE][0], demo.vault_root
        )
        only = plan_removal(cache, VAULT, copies[Place.ONLY_COPY, Detail.NONE][0], demo.vault_root)

    assert on_server is not None and (on_server.loss, on_server.asks_twice) == (Loss.RETIRED, True)
    assert only is not None and only.loss is Loss.LAST


def test_a_server_copy_unknown_may_be_the_last_copy(demo: DemoMailbox) -> None:
    """Once a sync has marked mail gone without a complete sweep, only copy reads as server copy
    unknown, never absent (D9): it may be the last copy, and asks twice."""
    with opened(demo) as cache:
        row = vault_copies(cache, "work")[Place.ONLY_COPY, Detail.NONE][0]
    path = demo.backends.data_dir / CACHE_FILE
    with closing(connect_database(path, CACHE)) as cache, transaction(cache):
        cache.execute("UPDATE accounts SET dirty = 1 WHERE id = 'work'")
    with opened(demo) as cache:
        plan = plan_removal(cache, VAULT, row, demo.vault_root)

    assert plan is not None and (plan.loss, plan.asks_twice) == (Loss.UNKNOWN, True)


def twin_of(vault: Vault, row: int) -> tuple[int, Path]:
    """Give a vault row's file a twin, as a vault from before #90 may hold one: a second file of
    the same bytes in its folder, under the numbers of a UIDVALIDITY since, with a row of its own.

    Returns:
        The twin's row, and its file.
    """
    with closing(vault.open_db()) as vault_db:
        account, path, name, uidvalidity, uid = vault_db.execute(
            "SELECT m.account, f.path, m.file_name, m.uidvalidity, m.uid FROM messages m "
            "JOIN folders f ON f.id = m.folder_id WHERE m.id = ?",
            (row,),
        ).fetchone()
        folder = vault.root / MAILDIR / account / path / "cur"
        twin = folder / f"{uidvalidity + 1}-{uid}:2,S.eml"
        shutil.copyfile(folder / name, twin)
        with transaction(vault_db):
            made = vault_db.execute(
                "INSERT INTO messages (account, folder_id, uidvalidity, uid, message_id, "
                "identity, rfc822_size, size, sha256, file_name, internal_date, archived_at) "
                "SELECT account, folder_id, uidvalidity + 1, uid, message_id, identity, "
                "rfc822_size, size, sha256, ?, internal_date, archived_at FROM messages "
                "WHERE id = ?",
                (twin.name, row),
            ).lastrowid
    assert made is not None
    return made, twin


def test_another_file_with_the_same_bytes_keeps_the_message(demo: DemoMailbox) -> None:
    """A vault from before #90 may hold a second file of the same bytes: the message stays in the
    vault, so removing the one isn't removing the last copy."""
    with opened(demo) as cache:
        row = vault_copies(cache, "work")[Place.ONLY_COPY, Detail.NONE][0]
    twin_of(open_vault(demo.vault_root), row)
    with opened(demo) as cache:
        plan = plan_removal(cache, VAULT, row, demo.vault_root)

    assert plan is not None and plan.loss is Loss.LAST
    assert (plan.kept, plan.asks_twice) == (True, False)


@pytest.mark.parametrize("left", ["gone", "shorter"])
def test_a_file_with_the_same_bytes_keeps_nothing_once_it_isnt_whole_on_the_disk(
    left: str, demo: DemoMailbox
) -> None:
    """The other file keeps the message only while it is on the disk, as long as its row says:
    once it is gone, or shorter, as a file deleted or cut short by hand is, the vault's copy is
    the last again, and its removal asks twice."""
    with opened(demo) as cache:
        row = vault_copies(cache, "work")[Place.ONLY_COPY, Detail.NONE][0]
    _, twin = twin_of(open_vault(demo.vault_root), row)
    if left == "gone":
        twin.unlink()
    else:
        twin.write_bytes(twin.read_bytes()[:-1])
    with opened(demo) as cache:
        plan = plan_removal(cache, VAULT, row, demo.vault_root)

    assert plan is not None
    assert (plan.loss, plan.kept, plan.asks_twice) == (Loss.LAST, False, True)


def test_a_file_with_the_same_bytes_keeps_nothing_while_a_move_to_the_bin_names_it(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A removal a crash cut short leaves its file in the vault or in the bin, with its row,
    until the next bin operation settles it: meanwhile the file keeps nothing, even while it is
    still in the vault, and once the move is undone it keeps the message again."""
    with opened(demo) as cache:
        row = vault_copies(cache, "work")[Place.ONLY_COPY, Detail.NONE][0]
    vault = open_vault(demo.vault_root)
    twin, path = twin_of(vault, row)
    with closing(vault.open_db()) as vault_db:
        with monkeypatch.context() as patch:
            patch.setattr(vault_bin, "_settle_now", lambda *args: None)  # Dead: nothing settles.
            patch.setattr(vault_bin, "_make_directories", crash)  # Before the rename.
            with pytest.raises(Crash):
                vault_bin.remove(vault, vault_db, twin)
        assert path.is_file() and [entry.state for entry in vault_bin.entries(vault_db)] == [
            vault_bin.MOVING
        ]
        with opened(demo) as cache:
            cut_short = plan_removal(cache, VAULT, row, demo.vault_root)

        vault_bin.recover(vault, vault_db)

    with opened(demo) as cache:
        undone = plan_removal(cache, VAULT, row, demo.vault_root)
    assert cut_short is not None and (cut_short.kept, cut_short.asks_twice) == (False, True)
    assert undone is not None and (undone.kept, undone.asks_twice) == (True, False)


# --- On a server of the tests' own ------------------------------------------------------------


@pytest.fixture
def cache(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    """An empty header cache.

    Yields:
        Its connection.
    """
    connection = connect_database(tmp_path / "cache.db", CACHE)
    yield connection
    connection.close()


@pytest.fixture
def vault(tmp_path: Path) -> Vault:
    """A new, empty vault.

    Returns:
        The vault.
    """
    return open_vault(tmp_path / "vault", create=True)


def plain_server() -> FakeImapServer:
    """A server with one note in INBOX, an Archive folder and a Trash."""
    server = FakeImapServer()
    server.add_folder("Archive")
    server.add_folder("Trash", special_use="\\Trash")
    server.add_message("INBOX", note(1), internal_date=WHEN)
    return server


def server_row(cache: sqlite3.Connection, folder: str) -> int:
    """The id of a folder's one present server row."""
    ((row,),) = cache.execute(
        "SELECT s.id FROM server_messages s JOIN folders f ON f.id = s.folder_id "
        "WHERE f.name = ? AND s.present = 1",
        (folder,),
    ).fetchall()
    return row


def test_a_file_that_holds_two_folders_copies_says_so(
    cache: sqlite3.Connection, vault: Vault
) -> None:
    """A message another client copied to another folder is linked to the file that holds its
    bytes (D2): from either folder, the plan takes that one file, which holds it for both."""
    server = plain_server()
    with closing(vault.open_db()) as vault_db:
        sync(server, cache)
        archive(server, cache, vault, vault_db)
        server.add_message("Archive", note(1), internal_date=WHEN + timedelta(days=1))
        sync(server, cache)
        archive(server, cache, vault, vault_db)
    with attach_vault(cache, vault):
        from_inbox = plan_removal(cache, SERVER, server_row(cache, "INBOX"), vault.root)
        from_archive = plan_removal(cache, SERVER, server_row(cache, "Archive"), vault.root)

    assert from_inbox is not None and from_archive is not None
    assert from_inbox.files == from_archive.files and len(from_inbox.files) == 1
    assert from_inbox.folders == ("INBOX", "Archive")


def test_a_server_copy_only_in_trash_is_said(cache: sqlite3.Connection, vault: Vault) -> None:
    """Mail whose only server copy is in Trash still counts as on the server (D9, invariant 3):
    one confirmation, which says the server empties Trash in time."""
    server = plain_server()
    with closing(vault.open_db()) as vault_db:
        sync(server, cache)
        archive(server, cache, vault, vault_db)
        ((row,),) = vault_db.execute("SELECT id FROM messages").fetchall()
    server.add_message("Trash", note(1), internal_date=WHEN)
    server.expunge("INBOX", [1])
    sync(server, cache)
    with attach_vault(cache, vault):
        plan = plan_removal(cache, VAULT, row, vault.root)

    assert plan is not None
    assert (plan.loss, plan.in_trash, plan.asks_twice) == (Loss.NONE, True, False)
