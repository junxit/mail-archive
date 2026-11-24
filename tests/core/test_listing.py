"""The message list's pages, sizes, headers and sidebar folders (#7), against the demo mailbox.

Every page is checked against the folder's rows worked out the slow way: each row read on its
own, filtered in Python, and sorted as the list sorts.
"""

import dataclasses
import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from mail_archive.core import listing
from mail_archive.core.db import CACHE, CACHE_FILE, transaction
from mail_archive.core.db import connect as connect_database
from mail_archive.core.listing import (
    SERVER,
    VAULT,
    Edge,
    Folder,
    Scope,
    Size,
    Source,
    account_folders,
    details,
    header,
    last_page,
    page,
    retired_folders,
    size,
)
from mail_archive.core.search import search
from mail_archive.core.state import (
    Detail,
    Place,
    attach_vault,
    folder_counts,
    server_row_states,
    sweeps,
    vault_row_states,
)
from mail_archive.core.vault import open_vault, retire_account
from mail_archive.demo.mailbox import DemoMailbox
from tests.conftest import copy_demo


@pytest.fixture(scope="module")
def cache(demo_mailbox: DemoMailbox) -> Iterator[sqlite3.Connection]:
    """The demo's header cache, with its vault.db attached.

    Yields:
        The connection.
    """
    path = demo_mailbox.backends.data_dir / CACHE_FILE
    with closing(connect_database(path, CACHE)) as connection:
        with attach_vault(connection, open_vault(demo_mailbox.vault_root)):
            yield connection


@pytest.fixture(scope="module")
def folders(cache: sqlite3.Connection) -> dict[tuple[str, str], Folder]:
    """Every folder of both demo accounts, by account and name.

    Returns:
        The folders.
    """
    return {
        (folder.account, folder.name): folder
        for account in ("personal", "work")
        for folder in account_folders(cache, account)
    }


def labels_of(text: str | None) -> list[str]:
    """Read a JSON list of labels or flags, or none."""
    return json.loads(text) if text else []


def letters_of(file_name: str) -> str:
    """Read a vault file name's Maildir letters."""
    return file_name.split("2,")[-1].removesuffix(".eml")


def reference(cache: sqlite3.Connection, source: Source, scope: Scope) -> list[Edge]:
    """Work out a folder's rows the slow way, in the list's order.

    Returns:
        Their places.
    """
    edges = []
    if scope is not Scope.VAULT and source.server_folder is not None:
        for row_id, date, labels, flags in cache.execute(
            "SELECT id, internal_date, labels, flags FROM server_messages "
            "WHERE folder_id = ? AND present = 1",
            (source.server_folder,),
        ):
            if source.label is not None and source.label not in labels_of(labels):
                continue
            if source.flag is not None and source.flag not in labels_of(flags):
                continue
            edges.append(Edge(date, SERVER, row_id))
    if scope is not Scope.SERVER and source.vault_folders:
        rows = cache.execute(
            "SELECT id, internal_date, labels, file_name FROM vault.messages "
            "WHERE folder_id IN (SELECT value FROM json_each(?)) AND missing_since IS NULL",
            (json.dumps(source.vault_folders),),
        ).fetchall()
        states = vault_row_states(cache, [row[0] for row in rows])
        for row_id, date, labels, file_name in rows:
            if source.label is not None and source.label not in labels_of(labels):
                continue
            if source.flag is not None and "F" not in letters_of(file_name):
                continue
            state = states[row_id]
            off_server = (
                state.place is Place.ONLY_COPY or state.detail is Detail.SERVER_COPY_UNKNOWN
            )
            if scope is Scope.ALL and not off_server:
                continue
            edges.append(Edge(date, VAULT, row_id))
    return sorted(edges, key=lambda edge: edge.key)


def forward(cache: sqlite3.Connection, source: Source, scope: Scope, limit: int) -> list[Edge]:
    """Page through a folder from its start, each page after the last one's end."""
    found: list[Edge] = []
    edge = None
    while True:
        rows = page(cache, source, scope, after=edge, limit=limit)
        found += [row.edge for row in rows]
        if len(rows) < limit:
            return found
        edge = rows[-1].edge


def backward(cache: sqlite3.Connection, source: Source, scope: Scope, limit: int) -> list[Edge]:
    """Page through a folder from its end, each page before the last one's start."""
    rows = last_page(cache, source, scope, limit=limit)
    found = [row.edge for row in rows]
    while len(rows) == limit:
        rows = page(cache, source, scope, before=found[0], limit=limit)
        found = [row.edge for row in rows] + found
    return found


def sources(folders: dict[tuple[str, str], Folder]) -> list[Source]:
    """Every folder that holds mail of its own."""
    return [folder.source for folder in folders.values() if folder.source is not None]


@pytest.mark.parametrize("scope", list(Scope))
@pytest.mark.parametrize("limit", [1, 7, 50])
def test_pages_read_every_row_once_in_order(
    cache: sqlite3.Connection,
    folders: dict[tuple[str, str], Folder],
    scope: Scope,
    limit: int,
) -> None:
    """Paging forward from the start, or back from the end, reads each folder's rows once, in
    the list's order, for every folder and Gmail view, in every scope."""
    for source in sources(folders):
        wanted = reference(cache, source, scope)
        assert forward(cache, source, scope, limit) == wanted, source
        assert backward(cache, source, scope, limit) == wanted, source


@pytest.mark.parametrize("scope", list(Scope))
def test_a_page_at_an_offset_is_the_same_as_paging_there(
    cache: sqlite3.Connection, folders: dict[tuple[str, str], Folder], scope: Scope
) -> None:
    """A jump reads the same rows as paging there would, and the size is the rows' count."""
    for source in sources(folders):
        wanted = reference(cache, source, scope)
        known = size(cache, source, scope)
        assert known == Size(len(wanted), sum(edge.date is not None for edge in wanted))
        for offset in range(0, len(wanted) + 3, 5):
            rows = page(cache, source, scope, offset=offset, size=known, limit=7)
            assert [row.edge for row in rows] == wanted[offset : offset + 7], (source, offset)


def test_the_scope_switch_shows_the_right_rows_for_each_state(
    cache: sqlite3.Connection, folders: dict[tuple[str, str], Folder]
) -> None:
    """In folders with archived and only-copy mail: All shows all three states; Server shows
    only what the server has, server only and in your vault; Vault shows only what the vault
    has, in your vault and only copy. All is Server and the vault's copies the server hasn't."""
    checked = 0
    for source in sources(folders):
        rows = {scope: forward(cache, source, scope, 50) for scope in Scope}
        states = {
            scope: {(row.state.place) for row in page(cache, source, scope, limit=1000)}
            for scope in Scope
        }
        assert states[Scope.SERVER] <= {Place.SERVER_ONLY, Place.IN_VAULT}
        assert states[Scope.VAULT] <= {Place.IN_VAULT, Place.ONLY_COPY}
        assert set(rows[Scope.SERVER]) <= set(rows[Scope.ALL])
        off_server = [edge for edge in rows[Scope.ALL] if edge.kind == VAULT]
        assert set(off_server) <= set(rows[Scope.VAULT])
        assert len(rows[Scope.ALL]) == len(rows[Scope.SERVER]) + len(off_server)
        if states[Scope.ALL] == set(Place):
            checked += 1
    assert checked >= 4  # INBOX and All Mail on Gmail, INBOX and Sent on IMAP, among others.


def test_gmail_folders_are_views_of_all_mail(folders: dict[tuple[str, str], Folder]) -> None:
    """On Gmail, the folders sync doesn't sweep list All Mail's mail by label or flag (D2)."""
    all_mail = folders["personal", "[Gmail]/All Mail"].source
    assert all_mail is not None and all_mail.label is None
    views = {
        "INBOX": ("\\Inbox", None),
        "[Gmail]/Sent Mail": ("\\Sent", None),
        "[Gmail]/Drafts": ("\\Draft", None),
        "[Gmail]/Important": ("\\Important", None),
        "[Gmail]/Starred": (None, "\\Flagged"),
        "Receipts": ("Receipts", None),
        "Projects/Garden": ("Projects/Garden", None),
    }
    for name, (label, flag) in views.items():
        source = folders["personal", name].source
        assert source is not None
        assert (source.server_folder, source.vault_folders) == (
            all_mail.server_folder,
            all_mail.vault_folders,
        )
        assert (source.label, source.flag) == (label, flag), name
    assert folders["personal", "[Gmail]"].source is None  # \Noselect: a level, with no mail.
    trash = folders["personal", "[Gmail]/Trash"].source
    assert trash is not None and trash.server_folder != all_mail.server_folder
    inbox = folders["work", "INBOX"].source
    assert inbox is not None and inbox.label is None and inbox.flag is None


def test_folders_are_listed_inbox_first_then_by_name(cache: sqlite3.Connection) -> None:
    """The sidebar's order: INBOX, then each level by name, bracketed names last."""
    names = [folder.name for folder in account_folders(cache, "work")]
    assert names[0] == "INBOX"
    assert names.index("Clients") < names.index("Clients.Café Rosière") < names.index("Drafts")
    personal = [folder.name for folder in account_folders(cache, "personal")]
    assert personal[0] == "INBOX"
    assert personal.index("Travel") < personal.index("[Gmail]") < personal.index("[Gmail]/Trash")


def test_unread_counts_are_the_servers_unread_mail(
    cache: sqlite3.Connection, folders: dict[tuple[str, str], Folder]
) -> None:
    """Each folder's unread count is how many of its server rows lack \\Seen."""
    for folder in folders.values():
        if folder.source is None:
            assert folder.unread == 0
            continue
        unread = 0
        for edge in reference(cache, folder.source, Scope.SERVER):
            (flags,) = cache.execute(
                "SELECT flags FROM server_messages WHERE id = ?", (edge.id,)
            ).fetchone()
            unread += flags is not None and "\\Seen" not in labels_of(flags)
        assert folder.unread == unread, folder.name
    assert folders["personal", "INBOX"].unread > 0
    assert folders["work", "INBOX"].unread > 0


def test_headers_count_as_folder_counts_does(
    cache: sqlite3.Connection, folders: dict[tuple[str, str], Folder]
) -> None:
    """For a folder sync sweeps, the header's counts are folder_counts()'s; for a Gmail view,
    the same counts over the view's rows; and the demo's states are fresh."""
    for account in ("personal", "work"):
        for counts in folder_counts(cache, account):
            source = folders[account, counts.folder].source
            assert source is not None
            assert header(cache, source).counts == counts
    inbox = folders["personal", "INBOX"].source
    assert inbox is not None
    shown = header(cache, inbox)
    rows = page(cache, inbox, Scope.ALL, limit=1000)
    assert shown.counts.messages == sum(row.kind == SERVER for row in rows)
    in_vault = [row for row in rows if row.kind == SERVER and row.state.place is Place.IN_VAULT]
    assert shown.counts.in_vault == len(in_vault)
    assert shown.counts.only_copy == sum(row.state.place is Place.ONLY_COPY for row in rows)
    assert not shown.stale


def test_rows_say_who_what_and_when(
    cache: sqlite3.Connection, folders: dict[tuple[str, str], Folder]
) -> None:
    """Rows carry their sender, subject, date and flags, server rows and vault copies alike,
    and their states are state.py's."""
    source = folders["work", "INBOX"].source
    assert source is not None
    rows = page(cache, source, Scope.ALL, limit=1000)
    assert {row.kind for row in rows} == {SERVER, VAULT}
    assert all(row.from_address and row.date for row in rows)
    assert any(row.unread for row in rows) and any(not row.unread for row in rows)
    assert any(row.attachment for row in rows)
    server = server_row_states(cache, [row.id for row in rows if row.kind == SERVER])
    vault = vault_row_states(cache, [row.id for row in rows if row.kind == VAULT])
    for row in rows:
        assert row.state == (server if row.kind == SERVER else vault)[row.id]
    for row in rows[:20]:
        shown = details(cache, row.kind, row.id)
        assert shown is not None
        assert (shown.from_address, shown.subject) == (row.from_address, row.subject)
        assert shown.to


def test_starred_views_and_rows_agree(
    cache: sqlite3.Connection, folders: dict[tuple[str, str], Folder]
) -> None:
    """Gmail's Starred lists only starred rows, server rows and vault copies alike."""
    source = folders["personal", "[Gmail]/Starred"].source
    assert source is not None
    for scope in Scope:
        rows = page(cache, source, scope, limit=1000)
        assert rows and all(row.starred for row in rows), scope


def test_a_folder_the_server_no_longer_lists_shows_its_vault_copies(
    demo_mailbox: DemoMailbox, tmp_path: Path
) -> None:
    """A folder the server dropped stays in the sidebar while the vault has mail from it, its
    copies only on the vault side."""
    demo = copy_demo(demo_mailbox, tmp_path / "demo")
    path = demo.backends.data_dir / CACHE_FILE
    with closing(connect_database(path, CACHE)) as cache:
        with transaction(cache):
            cache.execute("UPDATE folders SET listed = 0 WHERE account = 'work' AND name = 'Sent'")
        with attach_vault(cache, open_vault(demo.vault_root)):
            (sent,) = [f for f in account_folders(cache, "work") if f.name == "Sent"]
            assert sent.source is not None and sent.source.server_folder is None
            assert sent.path == ("Sent",)
            rows = page(cache, sent.source, Scope.VAULT, limit=1000)
            assert rows and all(row.kind == VAULT for row in rows)
            assert page(cache, sent.source, Scope.SERVER) == []


def retired_states(
    cache: sqlite3.Connection, folders: list[Folder]
) -> dict[tuple[Place, Detail], int]:
    """Count a retired account's rows in All, by place and detail, checking each folder's
    header against them as it goes.

    Returns:
        The counts.
    """
    counted: dict[tuple[Place, Detail], int] = {}
    sweep = sweeps(cache).get("work")
    for folder in folders:
        assert folder.source is not None
        rows = page(cache, folder.source, Scope.ALL, limit=1000)
        states = [(row.state.place, row.state.detail) for row in rows]
        for state in states:
            counted[state] = counted.get(state, 0) + 1
        counts = header(cache, folder.source).counts
        assert counts.messages == counts.in_vault == len(rows)
        assert counts.only_copy == states.count((Place.ONLY_COPY, Detail.NONE))
        assert counts.unconfirmed == states.count((Place.IN_VAULT, Detail.SERVER_COPY_UNKNOWN))
        assert counts.stale and counts.as_of == (sweep.completed_at if sweep else None)
    return counted


def test_a_retired_accounts_folders_list_its_vault_copies_alone(
    demo_mailbox: DemoMailbox, tmp_path: Path
) -> None:
    """A retired account's folders are those the vault holds its mail from: each lists every
    copy whose file is there, in All as in Vault, and nothing in Server, since its server is
    never read (D7)."""
    demo = copy_demo(demo_mailbox, tmp_path / "demo")
    retire_account(demo.vault_root, "work", host="imap.fennick.test", username="robin")
    path = demo.backends.data_dir / CACHE_FILE
    with closing(connect_database(path, CACHE)) as cache:
        with attach_vault(cache, open_vault(demo.vault_root)):
            ((retired, folders),) = retired_folders(cache)
            assert (retired.account, retired.host) == ("work", "imap.fennick.test")
            held = {
                folder.name
                for folder in account_folders(cache, "work")
                if folder.source is not None and folder.source.vault_folders
            }
            assert [folder.name for folder in folders][0] == "INBOX"
            assert {folder.name for folder in folders} == held
            copies = dict(
                cache.execute(
                    "SELECT vf.name, count(*) FROM vault.messages v "
                    "JOIN vault.folders vf ON vf.id = v.folder_id "
                    "WHERE v.account = 'work' AND v.missing_since IS NULL GROUP BY vf.name"
                ).fetchall()
            )
            for folder in folders:
                source = folder.source
                assert source is not None and source.retired and source.server_folder is None
                assert folder.unread == 0
                every = page(cache, source, Scope.ALL, limit=1000)
                assert every == page(cache, source, Scope.VAULT, limit=1000)
                assert len(every) == copies[folder.name] == size(cache, source, Scope.ALL).rows
                assert all(row.kind == VAULT for row in every)
                # Its conversations are those copies' too, each once (#116).
                grouped = page(cache, source, Scope.ALL, limit=1000, conversations=True)
                assert grouped and all(row.kind == VAULT for row in grouped)
                assert len(grouped) <= len(every)
                assert size(cache, source, Scope.ALL, conversations=True).rows == len(grouped)
                assert page(cache, source, Scope.SERVER) == []
                assert size(cache, source, Scope.SERVER).rows == 0
            assert any(  # Some of its folders hold a conversation of more than one copy.
                len(page(cache, folder.source, Scope.ALL, limit=1000, conversations=True))
                < len(page(cache, folder.source, Scope.ALL, limit=1000))
                for folder in folders
                if folder.source is not None
            )


def test_a_retired_accounts_copies_read_only_copy_only_while_a_complete_sweep_stands(
    demo_mailbox: DemoMailbox, tmp_path: Path
) -> None:
    """A retired account's copies read as the cache last saw its server, which retiring it
    leaves as it was: only copy where its last complete sweep found them nowhere. Once that
    sweep no longer stands, or with a new cache.db, they read in your vault with the server
    copy unknown, never only copy (D9, invariant 3; D10). Each folder's header counts them."""
    demo = copy_demo(demo_mailbox, tmp_path / "demo")
    retire_account(demo.vault_root, "work", host="imap.fennick.test", username="robin")
    path = demo.backends.data_dir / CACHE_FILE
    vault = open_vault(demo.vault_root)

    def counted() -> dict[tuple[Place, Detail], int]:
        with closing(connect_database(path, CACHE)) as cache:
            with attach_vault(cache, vault):
                ((_, folders),) = retired_folders(cache)
                return retired_states(cache, folders)

    swept = counted()
    assert swept[Place.ONLY_COPY, Detail.NONE] and swept[Place.IN_VAULT, Detail.NONE]
    assert all(place is not Place.SERVER_ONLY for place, _ in swept)
    unknown = sum(n for (place, _), n in swept.items() if place is Place.ONLY_COPY)
    unknown += swept.get((Place.IN_VAULT, Detail.SERVER_COPY_UNKNOWN), 0)
    with closing(connect_database(path, CACHE)) as cache, transaction(cache):
        cache.execute("UPDATE accounts SET dirty = 1 WHERE id = 'work'")
    dirty = counted()
    assert all(place is not Place.ONLY_COPY for place, _ in dirty)
    assert dirty[Place.IN_VAULT, Detail.SERVER_COPY_UNKNOWN] == unknown
    path.unlink()  # A new cache.db knows nothing of the server.
    for suffix in ("-wal", "-shm"):
        path.with_name(path.name + suffix).unlink(missing_ok=True)
    fresh = counted()
    assert fresh == {(Place.IN_VAULT, Detail.SERVER_COPY_UNKNOWN): sum(swept.values())}


def test_undated_rows_come_last_and_page_like_the_rest(
    demo_mailbox: DemoMailbox, tmp_path: Path
) -> None:
    """Rows without an INTERNALDATE, a minimal row and a vault copy, come after every dated
    row, server rows first, newest row first, and every way of paging reads them in order."""
    demo = copy_demo(demo_mailbox, tmp_path / "demo")
    path = demo.backends.data_dir / CACHE_FILE
    vault = open_vault(demo.vault_root)
    with closing(connect_database(path, CACHE)) as cache:
        (folder_id,) = cache.execute(
            "SELECT id FROM folders WHERE account = 'work' AND name = 'INBOX'"
        ).fetchone()
        with transaction(cache):
            for uid in (900001, 900002, 900003):
                cache.execute(
                    "INSERT INTO server_messages (account, folder_id, uidvalidity, uid, size, "
                    "unreadable_headers) "
                    "SELECT 'work', id, uidvalidity, ?, 1234, 1 FROM folders WHERE id = ?",
                    (uid, folder_id),
                )
        with closing(vault.open_db()) as vault_db, transaction(vault_db):
            vault_db.execute(
                "UPDATE messages SET internal_date = NULL WHERE id IN ("
                "SELECT v.id FROM messages v JOIN folders vf ON vf.id = v.folder_id "
                "WHERE vf.account = 'work' AND vf.name = 'INBOX' ORDER BY v.id LIMIT 2)"
            )
        with attach_vault(cache, vault):
            (inbox,) = [f for f in account_folders(cache, "work") if f.name == "INBOX"]
            assert inbox.source is not None
            for scope in Scope:
                wanted = reference(cache, inbox.source, scope)
                undated = [edge for edge in wanted if edge.date is None]
                assert undated, scope
                assert wanted[-len(undated) :] == undated
                for limit in (1, 2, 3, 50):
                    assert forward(cache, inbox.source, scope, limit) == wanted
                    assert backward(cache, inbox.source, scope, limit) == wanted
                known = size(cache, inbox.source, scope)
                for offset in range(len(wanted) + 1):
                    rows = page(cache, inbox.source, scope, offset=offset, size=known, limit=3)
                    assert [row.edge for row in rows] == wanted[offset : offset + 3]


def test_a_page_asks_for_one_start_at_most(
    cache: sqlite3.Connection, folders: dict[tuple[str, str], Folder]
) -> None:
    """A page starts after an edge, ends before one, or is at an offset: one of them."""
    source = folders["work", "INBOX"].source
    assert source is not None
    edge = Edge(1, SERVER, 1)
    with pytest.raises(ValueError, match="one"):
        page(cache, source, Scope.ALL, after=edge, before=edge)
    with pytest.raises(ValueError, match="limit"):
        page(cache, source, Scope.ALL, limit=0)
    with pytest.raises(ValueError, match="offset"):
        page(cache, source, Scope.ALL, offset=-1)


def test_the_list_never_reads_a_whole_folder(
    cache: sqlite3.Connection, folders: dict[tuple[str, str], Folder]
) -> None:
    """A page after an edge reads about a page of rows from each side, not the folder: SQLite
    walks the indexes by date, which the plans name, rather than sorting every row."""
    source = folders["personal", "INBOX"].source
    assert source is not None
    for side in listing._sides(source, Scope.ALL):
        a = side.alias
        statement = (
            f"EXPLAIN QUERY PLAN SELECT {a}.id FROM {side.rows} WHERE {side.where} "  # noqa: S608
            f"AND {a}.internal_date <= 1 ORDER BY {a}.internal_date DESC, {a}.id DESC LIMIT 5"
        )
        plan = " ".join(row[-1] for row in cache.execute(statement, side.params))
        assert "TEMP B-TREE" not in plan, plan
        index = "server_messages_by_date" if side.kind == SERVER else "messages_by_folder_date"
        assert index in plan, plan


def test_rows_read_any_rows_by_their_places(
    cache: sqlite3.Connection, folders: dict[tuple[str, str], Folder]
) -> None:
    """rows() reads rows of both sides, in the order asked, as a page does; one that is gone is
    left out."""
    source = folders["work", "INBOX"].source
    assert source is not None
    listed = page(cache, source, Scope.ALL, limit=1000)
    picked = listed[::-7]
    gone = Edge(1, SERVER, 10**9)
    assert listing.rows(cache, [*(row.edge for row in picked), gone]) == picked
    assert listing.rows(cache, []) == []


def test_server_ids_are_the_folders_server_rows(
    cache: sqlite3.Connection, folders: dict[tuple[str, str], Folder]
) -> None:
    """A folder's server ids are its list's server rows: on Gmail, All Mail's rows with the
    view's label or flag, by which #29 archives a Gmail view."""
    for key in (("work", "INBOX"), ("personal", "INBOX"), ("personal", "[Gmail]/Starred")):
        source = folders[key].source
        assert source is not None
        server = [edge.id for edge in reference(cache, source, Scope.SERVER)]
        assert server and listing.server_ids(cache, source) == sorted(server), key
    source = folders["work", "INBOX"].source
    assert source is not None
    assert listing.server_ids(cache, dataclasses.replace(source, server_folder=None)) == []


def test_found_reads_a_searchs_hits_as_rows(cache: sqlite3.Connection) -> None:
    """found() gives a search's hits as the list's rows, in its order, with each one's account
    and folder, and says when more match."""
    results = search(cache, "is:unread", limit=30)
    found = listing.found(cache, "is:unread", limit=30)
    assert found.more == results.more and len(found.rows) == len(results.hits) == 30
    kinds = {"server": SERVER, "vault": VAULT}
    assert [(row.kind, row.id) for row in found.rows] == [
        (kinds[hit.kind], hit.id) for hit in results.hits
    ]
    assert all(row.unread for row in found.rows)
    for hit in results.hits:
        assert found.places[kinds[hit.kind], hit.id] == (hit.account, hit.folder)
        row = next(row for row in found.rows if row.id == hit.id and row.kind == kinds[hit.kind])
        assert (row.subject, row.state) == (hit.subject, hit.state)
    only = listing.found(cache, "state:only", account="work", limit=1000)
    assert only.rows and not only.more
    assert all(row.kind == VAULT and row.state.place is Place.ONLY_COPY for row in only.rows)
    assert {place[0] for place in only.places.values()} == {"work"}
