"""What removing a message from the vault takes (#33): its files, the folders they hold it for,
and whether it is, or may be, the last copy, which takes a second confirmation; and what
removing several at once takes (#129)."""

import errno
import hashlib
import os
import shutil
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from mail_archive.core import bin as vault_bin
from mail_archive.core import removal
from mail_archive.core.db import CACHE, CACHE_FILE, transaction
from mail_archive.core.db import connect as connect_database
from mail_archive.core.listing import SERVER, VAULT
from mail_archive.core.removal import Loss, plan_removal, plan_removals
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
from tests.conftest import at_once, copy_demo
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


def twin_of(vault: Vault, row: int, folder: str | None = None) -> tuple[int, Path]:
    """Give a vault row's file a twin, as a vault from before #90 may hold one: a second file of
    the same bytes, with a row of its own. In its folder, it is under the numbers of a
    UIDVALIDITY since; in another, as a copy archived from there too (#224), under the row's own
    numbers, which no server row there has, its folder's UIDVALIDITY being another.

    Args:
        vault: The vault.
        row: The vault row.
        folder: Another folder of the row's account that the vault holds mail from, by name;
            None for the row's own folder.

    Returns:
        The twin's row, and its file.
    """
    with closing(vault.open_db()) as vault_db:
        account, folder_id, path, name, uidvalidity, uid = vault_db.execute(
            "SELECT m.account, m.folder_id, f.path, m.file_name, m.uidvalidity, m.uid "
            "FROM messages m JOIN folders f ON f.id = m.folder_id WHERE m.id = ?",
            (row,),
        ).fetchone()
        target, target_path, numbered = folder_id, path, uidvalidity + 1
        if folder is not None:
            target, target_path = vault_db.execute(
                "SELECT id, path FROM folders WHERE account = ? AND name = ?", (account, folder)
            ).fetchone()
            numbered = uidvalidity
        mail = vault.root / MAILDIR / account
        twin = mail / target_path / "cur" / f"{numbered}-{uid}:2,S.eml"
        shutil.copyfile(mail / path / "cur" / name, twin)
        with transaction(vault_db):
            made = vault_db.execute(
                "INSERT INTO messages (account, folder_id, uidvalidity, uid, message_id, "
                "identity, rfc822_size, size, sha256, file_name, internal_date, archived_at) "
                "SELECT account, ?, ?, uid, message_id, identity, "
                "rfc822_size, size, sha256, ?, internal_date, archived_at FROM messages "
                "WHERE id = ?",
                (target, numbered, twin.name, row),
            ).lastrowid
    assert made is not None
    return made, twin


@pytest.fixture
def hashed(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Count what plans hash: each file :func:`plan_removal` reads to hash, each time, in order.
    One that isn't a regular file, or not of the length its row records, isn't read (#215).

    Returns:
        The files, a list that grows as they are hashed.
    """
    files: list[Path] = []
    hash_file = removal.sha256_file

    def counting(path: Path, **options: int) -> str | None:
        digest = hash_file(path, **options)
        if digest is not None:
            files.append(path)
        return digest

    monkeypatch.setattr(removal, "sha256_file", counting)
    return files


def rewrite(path: Path, at: int) -> None:
    """Rewrite a file to other bytes of the same length, as another program, a sync tool or a
    disk fault may: one byte changed, at an offset from its start, or from its end if negative."""
    data = bytearray(path.read_bytes())
    data[at] ^= 0x01
    path.write_bytes(bytes(data))


def test_another_file_with_the_same_bytes_keeps_the_message(
    demo: DemoMailbox, hashed: list[Path]
) -> None:
    """A vault from before #90 may hold a second file of the same bytes: the message stays in the
    vault, so removing the one isn't removing the last copy, and the removal asks once. The other
    file is hashed to tell, once (#150)."""
    with opened(demo) as cache:
        row = vault_copies(cache, "work")[Place.ONLY_COPY, Detail.NONE][0]
    _, twin = twin_of(open_vault(demo.vault_root), row)
    with opened(demo) as cache:
        plan = plan_removal(cache, VAULT, row, demo.vault_root)

    assert plan is not None and plan.loss is Loss.LAST
    assert (plan.kept, plan.asks_twice) == (True, False)
    assert hashed == [twin]


@pytest.mark.parametrize("left", ["gone", "shorter", "longer", "linked"])
def test_a_file_with_the_same_bytes_keeps_nothing_once_it_isnt_whole_on_the_disk(
    left: str, demo: DemoMailbox, hashed: list[Path]
) -> None:
    """The other file keeps the message only while it is on the disk, as long as its row says:
    once it is gone, shorter or longer, as a file deleted, cut short or added to by hand is, or
    a symbolic link to the file removed, as a tool that deduplicates files may leave, the
    vault's copy is the last again, and its removal asks twice. Such a file is never read
    (#150)."""
    with opened(demo) as cache:
        row = vault_copies(cache, "work")[Place.ONLY_COPY, Detail.NONE][0]
        alone = plan_removal(cache, VAULT, row, demo.vault_root)
    assert alone is not None
    _, twin = twin_of(open_vault(demo.vault_root), row)
    if left == "gone":
        twin.unlink()
    elif left == "shorter":
        twin.write_bytes(twin.read_bytes()[:-1])
    elif left == "longer":
        twin.write_bytes(twin.read_bytes() + b"\r\n")
    else:
        twin.unlink()
        twin.symlink_to(demo.vault_root / alone.files[0].path)
    with opened(demo) as cache:
        plan = plan_removal(cache, VAULT, row, demo.vault_root)

    assert plan is not None
    assert (plan.loss, plan.kept, plan.asks_twice) == (Loss.LAST, False, True)
    assert hashed == []


@pytest.mark.parametrize("at", [0, -1], ids=["first byte", "last byte"])
@pytest.mark.parametrize("place", [Place.ONLY_COPY, Place.IN_VAULT], ids=["only copy", "in vault"])
def test_a_file_rewritten_to_other_bytes_of_the_same_length_keeps_nothing(
    place: Place, at: int, demo: DemoMailbox, hashed: list[Path]
) -> None:
    """Another file of the same length but other bytes, as another program, a sync tool or a
    disk fault may leave though the app never rewrites a file (D2), doesn't hold the message's
    bytes, so it keeps nothing (#150): for the last copy, the removal asks twice. A copy the
    server has too still asks once, kept by nothing either."""
    with opened(demo) as cache:
        row = vault_copies(cache, "work")[place, Detail.NONE][0]
    _, twin = twin_of(open_vault(demo.vault_root), row)
    with opened(demo) as cache:
        whole = plan_removal(cache, VAULT, row, demo.vault_root)
    length, digest = twin.stat().st_size, hashlib.sha256(twin.read_bytes()).hexdigest()
    rewrite(twin, at)
    assert twin.stat().st_size == length
    assert hashlib.sha256(twin.read_bytes()).hexdigest() != digest
    with opened(demo) as cache:
        plan = plan_removal(cache, VAULT, row, demo.vault_root)

    assert whole is not None and (whole.kept, whole.asks_twice) == (True, False)
    assert plan is not None and plan.files == whole.files and not plan.kept
    if place is Place.ONLY_COPY:
        assert (plan.loss, plan.asks_twice) == (Loss.LAST, True)
    else:
        assert (plan.loss, plan.asks_twice) == (Loss.NONE, False)
    assert hashed == [twin, twin]  # Once a plan.


def test_one_whole_file_among_rewritten_ones_keeps_the_message(
    demo: DemoMailbox, hashed: list[Path]
) -> None:
    """Of several other files of the same bytes, one that still holds them keeps the message,
    whatever the others hold now. A plan hashes each at most once, and stops at the first that
    holds them, in whatever order it looks (#150)."""
    with opened(demo) as cache:
        row = vault_copies(cache, "work")[Place.ONLY_COPY, Detail.NONE][0]
    vault = open_vault(demo.vault_root)
    twins: list[Path] = []
    last = row
    for _ in range(3):  # Each under the numbers of the UIDVALIDITY after the last's.
        last, made = twin_of(vault, last)
        twins.append(made)
    rewritten, whole = twins[:1], twins[1:]
    rewrite(rewritten[0], -1)
    with opened(demo) as cache:
        plan = plan_removal(cache, VAULT, row, demo.vault_root)
    looked, hashed[:] = list(hashed), []
    for twin in whole:
        rewrite(twin, 0)
    with opened(demo) as cache:
        none = plan_removal(cache, VAULT, row, demo.vault_root)

    assert plan is not None and (plan.kept, plan.asks_twice) == (True, False)
    assert looked[-1] in whole and all(twin in rewritten for twin in looked[:-1])
    assert none is not None and (none.kept, none.asks_twice) == (False, True)
    assert sorted(hashed) == sorted(twins)


def test_nothing_is_hashed_for_a_plan_whose_files_have_no_twin(
    demo: DemoMailbox, hashed: list[Path]
) -> None:
    """The demo holds one file for the same bytes (D2, #90): no plan of any of its rows, in the
    vault or on a server, of any state, hashes a file (#150)."""
    with opened(demo) as cache:
        twins = cache.execute(
            f"SELECT account, sha256 FROM {VAULT_SCHEMA}.messages "  # noqa: S608 - a constant
            "GROUP BY account, sha256 HAVING count(*) > 1"
        ).fetchall()
        vault_rows = [
            row
            for (row,) in cache.execute(f"SELECT id FROM {VAULT_SCHEMA}.messages")  # noqa: S608
        ]
        server_rows = [row for (row,) in cache.execute("SELECT id FROM server_messages")]
        plans = [plan_removal(cache, VAULT, row, demo.vault_root) for row in vault_rows]
        plans += [plan_removal(cache, SERVER, row, demo.vault_root) for row in server_rows]

    assert twins == [] and vault_rows and server_rows
    assert all(plan is not None and not plan.kept for plan in plans)
    losses = {plan.loss for plan in plans if plan is not None and plan.files}
    assert {Loss.NONE, Loss.LAST} <= losses
    assert hashed == []


@pytest.mark.parametrize("why", ["EACCES", "EIO"])
def test_a_file_whose_bytes_cant_be_read_keeps_nothing(
    why: str, demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another file of the same length whose bytes can't be read, as one this user may not read
    (EACCES) or one on a failing disk (EIO), counts as not there, as a file that can't be looked
    at does: it keeps nothing, and the removal asks twice (#150). Once it can be read, it keeps
    the message again."""
    with opened(demo) as cache:
        row = vault_copies(cache, "work")[Place.ONLY_COPY, Detail.NONE][0]
    _, twin = twin_of(open_vault(demo.vault_root), row)
    tried: list[Path] = []
    hash_file = removal.sha256_file

    def failing(path: Path, **options: int) -> str | None:
        tried.append(path)
        if why == "EIO":
            raise OSError(errno.EIO, os.strerror(errno.EIO))  # No path: a read that failed.
        return hash_file(path, **options)

    mode = stat.S_IMODE(twin.lstat().st_mode)
    with monkeypatch.context() as patch:
        patch.setattr(removal, "sha256_file", failing)
        if why == "EACCES":
            twin.chmod(0o000)
        try:
            if why == "EACCES" and os.access(twin, os.R_OK):
                pytest.skip("this user can read a file it has no permission for")
            with opened(demo) as cache:
                plan = plan_removal(cache, VAULT, row, demo.vault_root)
        finally:
            twin.chmod(mode)
    with opened(demo) as cache:
        readable = plan_removal(cache, VAULT, row, demo.vault_root)

    assert plan is not None
    assert (plan.loss, plan.kept, plan.asks_twice) == (Loss.LAST, False, True)
    assert tried == [twin]
    assert readable is not None and (readable.kept, readable.asks_twice) == (True, False)


def test_a_fifo_put_where_a_file_with_the_same_bytes_was_is_never_waited_on(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another file of the same bytes swapped for a FIFO just after a plan looked at it, as
    #207's review swapped one in: the plan answers at once, as for any file that isn't a regular
    one, rather than wait for something to open the FIFO for writing, which held up the thread
    that plans, and a removal's job with the vault's lock. It keeps nothing, so the removal asks
    twice (#215, acceptance criterion 2)."""
    with opened(demo) as cache:
        row = vault_copies(cache, "work")[Place.ONLY_COPY, Detail.NONE][0]
    _, twin = twin_of(open_vault(demo.vault_root), row)
    looked = twin.lstat()  # What a look by its name found: the whole file.
    twin.unlink()
    os.mkfifo(twin)
    lstat = os.lstat

    def as_it_was(path: str | Path, *args: object, **options: object) -> os.stat_result:
        return looked if Path(os.fsdecode(path)) == twin else lstat(path, *args, **options)

    def plan() -> removal.RemovalPlan | None:
        with opened(demo) as cache:
            return plan_removal(cache, VAULT, row, demo.vault_root)

    monkeypatch.setattr(os, "lstat", as_it_was)  # The look saw the file; the FIFO came after.
    planned = at_once(plan, twin)

    assert planned is not None
    assert (planned.loss, planned.kept, planned.asks_twice) == (Loss.LAST, False, True)
    assert stat.S_ISFIFO(lstat(twin).st_mode)  # Left as it is.


def test_vault_db_can_be_written_while_a_plan_hashes(
    demo: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plan hashes the other files once its read is over: vault.db, which a read holds
    share-locked, can be written meanwhile, as an archive writes it, without waiting (#150)."""
    with opened(demo) as cache:
        row = vault_copies(cache, "work")[Place.ONLY_COPY, Detail.NONE][0]
    vault = open_vault(demo.vault_root)
    twin_row, twin = twin_of(vault, row)
    hash_file = removal.sha256_file
    wrote: list[Path] = []

    def writing(path: Path, **options: int) -> str | None:
        with closing(sqlite3.connect(vault.db_path, timeout=0, isolation_level=None)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute(
                "UPDATE messages SET archived_at = archived_at + 1 WHERE id = ?", (twin_row,)
            )
            writer.execute("COMMIT")  # Refused at once while a read holds vault.db.
        wrote.append(path)
        return hash_file(path, **options)

    monkeypatch.setattr(removal, "sha256_file", writing)
    with opened(demo) as cache:
        plan = plan_removal(cache, VAULT, row, demo.vault_root)

    assert plan is not None and (plan.kept, plan.asks_twice) == (True, False)
    assert wrote == [twin]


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


# --- Several at once (#129) -------------------------------------------------------------------


def test_plans_read_together_are_each_as_read_alone(demo: DemoMailbox) -> None:
    """Several rows' plans, read in one go, are each the plan :func:`plan_removal` reads alone
    when no file of theirs holds another's bytes: each row once, in the order given, and none
    for a row that is gone."""
    with opened(demo) as cache:
        copies = vault_copies(cache, "work")
        ids = [row for (row,) in cache.execute("SELECT id FROM server_messages WHERE present = 1")]
        states = server_row_states(cache, ids)
        archived = next(row for row in ids if states[row].place is Place.IN_VAULT)
        server_only = next(row for row in ids if states[row].place is Place.SERVER_ONLY)
        keys = [
            (VAULT, copies[Place.ONLY_COPY, Detail.NONE][0]),
            (SERVER, archived),
            (VAULT, 10**9),
            (SERVER, server_only),
            (VAULT, copies[Place.IN_VAULT, Detail.NONE][0]),
        ]
        together = plan_removals(cache, [*keys, keys[1]], demo.vault_root)
        alone = {key: plan_removal(cache, *key, demo.vault_root) for key in keys}

    assert list(together) == keys
    assert together == alone
    assert together[VAULT, 10**9] is None and together[SERVER, server_only] is not None
    assert [plan.loss for plan in together.values() if plan is not None and plan.files] == [
        Loss.LAST,
        Loss.NONE,
        Loss.NONE,
    ]


def test_a_file_the_removal_takes_too_keeps_nothing(demo: DemoMailbox, hashed: list[Path]) -> None:
    """Two files of the same bytes, as a vault from before #90 may hold, each keep the other's
    message while only one is removed; removed together, both go, so neither keeps the other:
    each is the last copy, and asks twice, and neither is read to tell. A third file of the same
    bytes, which the removal doesn't take, keeps them both again."""
    with opened(demo) as cache:
        row = vault_copies(cache, "work")[Place.ONLY_COPY, Detail.NONE][0]
    vault = open_vault(demo.vault_root)
    twin, _ = twin_of(vault, row)
    keys = [(VAULT, row), (VAULT, twin)]
    with opened(demo) as cache:
        alone = [plan_removal(cache, *key, demo.vault_root) for key in keys]
        hashed.clear()
        together = plan_removals(cache, keys, demo.vault_root)

    assert [(plan.kept, plan.asks_twice) for plan in alone if plan is not None] == [
        (True, False),
        (True, False),
    ]
    assert [
        (plan.loss, plan.kept, plan.asks_twice) for plan in together.values() if plan is not None
    ] == [(Loss.LAST, False, True), (Loss.LAST, False, True)]
    assert hashed == []

    _, third = twin_of(vault, twin)
    with opened(demo) as cache:
        kept = plan_removals(cache, keys, demo.vault_root)
    assert [(plan.kept, plan.asks_twice) for plan in kept.values() if plan is not None] == [
        (True, False),
        (True, False),
    ]
    assert hashed == [third]  # Read once, though it keeps both.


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
