"""Gmail label moves and their undo: what their stores answer, and what is written down (#176).

On Gmail, ``m`` between two label views is up to four stores on All Mail's UIDs (D2). Under
CONDSTORE each store's reply names, with a MODSEQ, the messages it changed, and a store with
nothing to change on a message names none (RFC 7162, section 3.1.11), which the fake server
does too. ``writes._confirmed`` reads each reply; these tests hold the move and its undo to that
rule, case by case, and check that no answer, whole or partial, makes a vault copy read as only
copy while the server has the mail (D9, invariant 3). Gmail sends no such reply under
``.SILENT``, so a fetch after the stores reads what no reply named (#311); the fake stands for
that Gmail with ``silent_fetch=False``.

``m`` from All Mail itself, where a search's hit is listed, adds the target view's label and
takes none away, so no ``UID MOVE`` ever takes mail out of All Mail to put it in a view (#233).
From one view to another, the target's store goes to every message, but counts as the move's
only where the message's row lacked its label, or Starred's flag, so undo puts back only what
came off and never takes off what a message had (#268, as the owner amended it).

A label is a name, so it may hold a space, a quote or a character outside ASCII; only one that
can't be sent at all refuses the move, or the undo, before anything is sent (#232).

Every message comes from ``tests.messages``; none is real mail.
"""

import contextlib
import json
import sqlite3
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from mail_archive.core import sync as core_sync
from mail_archive.core.db import CACHE, connect
from mail_archive.core.imap import ImapCommandError, ImapConnectionError
from mail_archive.core.listing import SERVER, account_folders, server_ids
from mail_archive.core.models import FlagRow, FolderStatus, MoveResult, StoreResult
from mail_archive.core.state import (
    Detail,
    MessageState,
    Place,
    ServerGone,
    attach_vault,
    record_server_gone,
    vault_row_states,
)
from mail_archive.core.sync import sync_account
from mail_archive.core.vault import Vault, open_vault, parse_file_name
from mail_archive.core.writes import (
    FlagsChanged,
    Moved,
    MoveFolder,
    ServerCopy,
    Undoable,
    UndoStack,
    WriteRefused,
    change_flags,
    flags_for_vault,
    move_messages,
    server_copy,
    undo,
)
from mail_archive.demo.fake_server import FakeImapServer, FakeWritableImapSession
from tests.archiving import ACCOUNT, archive, sync
from tests.messages import note

WHEN = datetime(2026, 9, 24, 7, 30, tzinfo=UTC)

ALL_MAIL = "[Gmail]/All Mail"
INBOX = MoveFolder("INBOX", label="\\Inbox")
RECEIPTS = MoveFolder("Receipts", label="Receipts")
STARRED = MoveFolder("[Gmail]/Starred", special_use="\\Flagged", flag="\\Flagged")
IMPORTANT = MoveFolder("[Gmail]/Important", special_use="\\Important", label="\\Important")
TRASH = MoveFolder("[Gmail]/Trash", special_use="\\Trash")
SPAM = MoveFolder("[Gmail]/Spam", special_use="\\Junk")

#: All Mail as a move's source, as ``action_move()`` builds it (``writing.as_target()``) for a
#: search's hit or a row of All Mail opened in the sidebar: a folder sync sweeps, so it has no
#: label or flag of its own (#233).
ALL = MoveFolder(ALL_MAIL, special_use="\\All")

#: A label named with a space, a quote and an accented letter, as Gmail's web view lets a user
#: name one, and its view, whose label is its folder's name as LIST gives it, decoded (#232).
SUIVI = 'Suivi "café"'
FOLLOW_UP = MoveFolder(SUIVI, label=SUIVI)

#: A label no session can send: its name holds a line break (#232).
BROKEN = MoveFolder("Follow" + chr(10) + "up", label="Follow" + chr(10) + "up")

IN_VAULT = MessageState(Place.IN_VAULT)


@dataclass
class Gmail:
    """A Gmail account whose mail is in INBOX, synced and archived, with a writable session.

    Attributes:
        server: The fake server, in Gmail mode.
        cache: The header cache, with ``vault.db`` attached.
        vault: The vault.
        vault_db: Its ``vault.db``.
        writer: A writable session on the server.
    """

    server: FakeImapServer
    cache: sqlite3.Connection
    vault: Vault
    vault_db: sqlite3.Connection
    writer: FakeWritableImapSession

    def copies(self, *uids: int) -> list[ServerCopy]:
        """The server copies of All Mail's messages, by UID; the first when none is given."""
        found = []
        for uid in uids or (1,):
            (row,) = self.cache.execute(
                "SELECT s.id FROM server_messages s JOIN folders f ON f.id = s.folder_id "
                "WHERE f.name = ? AND s.uid = ?",
                (ALL_MAIL, uid),
            ).fetchone()
            copy = server_copy(self.cache, SERVER, row)
            assert copy is not None
            found.append(copy)
        return found

    def move(
        self, target: MoveFolder = RECEIPTS, *uids: int, source: MoveFolder | None = INBOX
    ) -> Moved:
        """Move messages out of a view, as ``m`` does from it; out of INBOX by default, and with
        None out of the folder the rows are synced from, All Mail."""
        return move_messages(self.writer, self.cache, self.copies(*uids), target, source=source)

    def lists(self, uid: int = 1) -> set[str]:
        """The folders whose lists show one All Mail message, as the sidebar's folders read
        their rows: on a view, All Mail's rows with its label or flag (D2)."""
        (row,) = self.cache.execute(
            "SELECT s.id FROM server_messages s JOIN folders f ON f.id = s.folder_id "
            "WHERE f.name = ? AND s.uid = ?",
            (ALL_MAIL, uid),
        ).fetchone()
        return {
            folder.name
            for folder in account_folders(self.cache, ACCOUNT)
            if folder.source is not None and row in server_ids(self.cache, folder.source)
        }

    def lists_of(self, gm_msgid: int | None) -> set[str]:
        """The folders whose lists show a message, by its X-GM-MSGID, whatever its UIDs."""
        rows = {
            row
            for (row,) in self.cache.execute(
                "SELECT id FROM server_messages WHERE gm_msgid = ? AND present = 1", (gm_msgid,)
            )
        }
        return {
            folder.name
            for folder in account_folders(self.cache, ACCOUNT)
            if folder.source is not None and rows & set(server_ids(self.cache, folder.source))
        }

    def copy_in(self, folder: str, uid: int) -> ServerCopy:
        """The server copy of a present row of any folder the cache has, by its UID there."""
        (row,) = self.cache.execute(
            "SELECT s.id FROM server_messages s JOIN folders f ON f.id = s.folder_id "
            "WHERE f.name = ? AND s.uid = ? AND s.present = 1",
            (folder, uid),
        ).fetchone()
        copy = server_copy(self.cache, SERVER, row)
        assert copy is not None
        return copy

    def present_in(self, folder: str) -> list[int]:
        """The UIDs of the present rows the cache holds in a folder of its own, ascending."""
        return [
            uid
            for (uid,) in self.cache.execute(
                "SELECT s.uid FROM server_messages s JOIN folders f ON f.id = s.folder_id "
                "WHERE f.name = ? AND s.present = 1 ORDER BY s.uid",
                (folder,),
            )
        ]

    def mark_read(self, uid: int) -> None:
        """Mark one message read, as opening it in the TUI does (D21)."""
        change_flags(self.writer, self.cache, self.copies(uid), add={"\\Seen"})

    def sync(self) -> None:
        """Sync as the sync job does: the vault files of the messages whose flags it found
        changed are renamed afterwards (D2)."""
        changes: list[tuple[str, int, int, frozenset[str]]] = []
        with self.server.connect() as reader:
            sync_account(
                reader,
                self.cache,
                ACCOUNT,
                flags_changed=lambda *change: changes.append(change),  # noqa: B023
            )
        flags_for_vault(self.vault, self.vault_db, self.cache, ACCOUNT, changes)

    def letters(self, uid: int = 1) -> str:
        """The flag letters in the name of the vault file one message was archived to (D2)."""
        (name,) = self.vault_db.execute(
            "SELECT file_name FROM messages WHERE gm_msgid = ?", (self.copies(uid)[0].gm_msgid,)
        ).fetchone()
        return parse_file_name(name).letters  # type: ignore[union-attr]

    def row(self, uid: int = 1) -> tuple[bool, frozenset[str], frozenset[str]]:
        """What the cache says of one message: whether it is listed, its labels, its flags."""
        present, labels, flags = self.cache.execute(
            "SELECT s.present, s.labels, s.flags FROM server_messages s JOIN folders f "
            "ON f.id = s.folder_id WHERE f.name = ? AND s.uid = ?",
            (ALL_MAIL, uid),
        ).fetchone()
        return bool(present), frozenset(json.loads(labels)), frozenset(json.loads(flags))

    def on_server(self, uid: int = 1) -> FlagRow | None:
        """One message's flags and labels on the server, or None once All Mail hasn't got it."""
        with self.server.connect() as reader:
            reader.examine(ALL_MAIL)
            rows = reader.fetch_flags([uid])
        return rows[0] if rows else None

    def labels(self, uid: int = 1) -> frozenset[str] | None:
        """One message's labels on the server, or None once All Mail hasn't got it."""
        found = self.on_server(uid)
        return None if found is None else found.gm_labels

    def relabel(self, uid: int, labels: list[str]) -> None:
        """Change one message's labels as webmail would, behind the cache's back."""
        gm_msgid = self.copies(uid)[0].gm_msgid
        assert gm_msgid is not None
        self.server.set_labels(gm_msgid, labels)

    def places(self) -> list[MessageState]:
        """Where state says each vault copy lives, oldest copy first."""
        ids = [row for (row,) in self.cache.execute("SELECT id FROM vault.messages ORDER BY id")]
        found = vault_row_states(self.cache, ids)
        return [found[row] for row in ids]

    def sweep(self) -> tuple[int, int]:
        """Whether the last sweep completed, and whether anything has dirtied it since."""
        return self.cache.execute(
            "SELECT last_complete_sweep IS NOT NULL, dirty FROM accounts WHERE id = ?",
            (ACCOUNT,),
        ).fetchone()


@contextmanager
def gmail_account(
    tmp_path: Path, *, count: int = 2, without: frozenset[str] = frozenset()
) -> Iterator[Gmail]:
    """Build a Gmail account with ``count`` messages in INBOX, synced and archived.

    Args:
        tmp_path: Where its vault and header cache go.
        count: How many messages.
        without: Capabilities the server leaves out, such as CONDSTORE.

    Yields:
        The account.
    """
    server = FakeImapServer(gmail=True, without=without)
    for number in range(1, count + 1):
        server.add_message("INBOX", note(number), internal_date=WHEN, labels=["\\Inbox"])
    vault = open_vault(tmp_path / "vault", create=True)
    with (
        closing(connect(tmp_path / "cache.db", CACHE)) as cache,
        closing(vault.open_db()) as vault_db,
    ):
        sync(server, cache)
        with attach_vault(cache, vault), server.connect_writable() as writer:
            archive(server, cache, vault, vault_db)
            account = Gmail(server, cache, vault, vault_db, writer)
            # A complete sweep stands, so only copy is sayable at all.
            assert account.sweep() == (1, 0)
            assert account.places() == [IN_VAULT] * count
            yield account


@pytest.fixture
def gmail(tmp_path: Path) -> Iterator[Gmail]:
    """A Gmail account with two messages in INBOX, synced and archived, under CONDSTORE."""
    with gmail_account(tmp_path) as account:
        yield account


#: Where a Gmail message lives, rather than is labeled with (D2).
LOCATIONS = {ALL_MAIL, TRASH.name, SPAM.name}

#: A server that names, with a MODSEQ, each message a ``.SILENT`` store changed, as the fake
#: does by default and Dovecot does, and one that sends no untagged FETCH for it, as Gmail
#: doesn't for a store of labels or flags (#311).
SILENT = pytest.mark.parametrize("silent_fetch", [True, False], ids=["a MODSEQ reply", "no reply"])


@pytest.fixture
def moves(gmail: Gmail, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str | None, str]]:
    """Each move the writable session sends, a ``UID MOVE`` or its ``UID COPY`` fallback, as
    the folder it takes the mail out of and the one it puts it in. The call log names only the
    first, and what #233 forbids takes both: out of All Mail, into a view."""
    sent: list[tuple[str | None, str]] = []
    real = gmail.writer.move

    def move(uids: Iterable[int], folder: str) -> MoveResult:
        sent.append((gmail.writer._selected, folder))
        return real(uids, folder)

    monkeypatch.setattr(gmail.writer, "move", move)
    return sent


def into_a_view(moves: list[tuple[str | None, str]]) -> list[tuple[str | None, str]]:
    """The moves that took mail out of All Mail into a view, which no write may send (#233)."""
    return [(out, into) for out, into in moves if out == ALL_MAIL and into not in LOCATIONS]


# --- Every store named it -----------------------------------------------------------------------


def test_a_label_move_writes_the_new_labels_and_keeps_the_row_in_all_mail(gmail: Gmail) -> None:
    """Both stores named the message, so it moved. Its row takes the labels the server now has,
    so it leaves INBOX's list for Receipts' at once, and stays present: the message never left
    All Mail. So its vault copy reads as the server's, and still does after the next sweep.
    Taking the row out of the list instead, as #9 did, kept it out after every later sweep,
    which searches All Mail again only when mail arrives or leaves, so its copy read as only
    copy (D9, invariant 3)."""
    done = gmail.move()
    assert (done.how, done.uids) == ("labels", (1,))
    assert gmail.server.calls.count("UID STORE") == 2
    assert gmail.labels(1) == {"Receipts"}
    assert gmail.row(1) == (True, {"Receipts"}, frozenset())
    assert gmail.sweep() == (1, 0)  # Nothing left All Mail, so nothing dirtied the sweep.
    assert gmail.places() == [IN_VAULT, IN_VAULT]
    sync(gmail.server, gmail.cache)
    assert gmail.row(1) == (True, {"Receipts"}, frozenset())
    assert gmail.places() == [IN_VAULT, IN_VAULT]


def test_undo_reads_its_stores_by_the_same_rule_and_writes_the_labels_back(gmail: Gmail) -> None:
    """Undo stores the reverse, and its own stores name the message, so it stands: the server
    and the row have the labels they had before the move, and the undo says where it went."""
    done = gmail.move()
    (reversal,) = done.undo.reversals
    assert (reversal.add_labels, reversal.remove_labels) == ({"\\Inbox"}, {"Receipts"})
    assert undo(gmail.writer, gmail.cache, done.undo) == "Moved it back to INBOX."
    assert gmail.labels(1) == {"\\Inbox"}
    assert gmail.row(1) == (True, {"\\Inbox"}, frozenset())
    assert gmail.places() == [IN_VAULT, IN_VAULT]


# --- No store named it --------------------------------------------------------------------------


@SILENT
@pytest.mark.parametrize("since", ["deleted", "moved already"])
def test_a_label_move_no_store_names_the_message_for_writes_nothing_down(
    gmail: Gmail, since: str, silent_fetch: bool
) -> None:
    """Since the sync, another client deleted the message, or moved it to Receipts itself. A
    store names the messages it changed, and one with nothing to change on a message names
    none, so the two replies read alike: neither store named it. Nor does the fetch that
    follows show it moved, whether or not the server names what a store changed (#311): it
    shows no message under the UID, or one unchanged since the move's SELECT. Either way the
    list is out of date, so the move is refused, says so, and writes nothing: the row keeps the
    labels it had, and the sweep isn't dirtied."""
    gmail.server.silent_fetch = silent_fetch
    if since == "deleted":
        gmail.server.expunge(ALL_MAIL, [1])  # As Gmail does: to Trash.
    else:
        gmail.relabel(1, ["Receipts"])
    with pytest.raises(WriteRefused, match="changed nothing.*sync, then try again"):
        gmail.move()
    assert gmail.server.calls.count("UID STORE") == 2  # Both were sent, and both answers read,
    assert on_the_wire(gmail)[-1] == "UID FETCH"  # and so was the fetch's.
    assert gmail.row(1) == (True, {"\\Inbox"}, frozenset())
    assert gmail.sweep() == (1, 0)


# --- Some stores named it -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("webmail", "back", "said", "undone"),
    [
        # The store adding Receipts had nothing to do, so undo doesn't take Receipts away.
        (
            ["\\Inbox", "Receipts"],
            ({"\\Inbox"}, set()),
            "Moved it back to INBOX.",
            {"\\Inbox", "Receipts"},
        ),
        # The store taking \Inbox away had nothing to do, so undo doesn't put \Inbox back, and
        # doesn't say it moved the message back to INBOX either.
        ([], (set(), {"Receipts"}), "Put it back as it was.", set()),
    ],
    ids=["labeled Receipts already", "out of INBOX already"],
)
def test_a_store_with_nothing_to_change_on_the_message_still_lets_it_move(
    gmail: Gmail,
    webmail: list[str],
    back: tuple[set[str], set[str]],
    said: str,
    undone: set[str],
) -> None:
    """Webmail changed the message's labels since the sync, so one of the two stores had nothing
    to change on it and named nothing, while the other named it. The one that did shows the
    message is there, so the move stands, and the row takes the labels the server now has.
    Undo reverses only the store that named it, so the message gets back just the labels it
    had: undoing the silent one too would take away a label it had before the move, or add one
    it never had."""
    gmail.relabel(1, webmail)
    done = gmail.move()
    assert done.uids == (1,)
    assert gmail.labels(1) == {"Receipts"}
    assert gmail.row(1) == (True, {"Receipts"}, frozenset())
    (reversal,) = done.undo.reversals
    assert (reversal.add_labels, reversal.remove_labels) == back
    assert undo(gmail.writer, gmail.cache, done.undo) == said
    assert gmail.labels(1) == undone
    assert gmail.row(1) == (True, undone, frozenset())


def test_a_label_move_writes_down_only_the_messages_its_stores_named(gmail: Gmail) -> None:
    """Of two messages, another client deleted one since the sync, so the stores name only the
    other. Only it is written down, counted and undone; the deleted one's row stays as it was,
    for the next sync to settle."""
    gmail.server.expunge(ALL_MAIL, [2])
    done = gmail.move(RECEIPTS, 1, 2)
    assert done.uids == (1,)
    assert done.undo.words == "Moved it to Receipts"
    assert [reversal.uid for reversal in done.undo.reversals] == [1]
    assert gmail.row(1) == (True, {"Receipts"}, frozenset())
    assert gmail.row(2) == (True, {"\\Inbox"}, frozenset())
    undo(gmail.writer, gmail.cache, done.undo)
    assert gmail.labels(1) == {"\\Inbox"}
    assert gmail.labels(2) is None  # In Trash, untouched.


def test_a_move_into_starred_reads_its_flag_store_by_the_same_rule(gmail: Gmail) -> None:
    """Starred is a view of \\Flagged, so a move into it stores the flag, and that store's reply
    counts like a label store's. Webmail starred the message already, so only the store taking
    \\Inbox away names it: the move stands, and undo gives back only \\Inbox, leaving the star
    webmail gave it."""
    gmail.server.set_flags(ALL_MAIL, 1, ["\\Flagged"])
    done = gmail.move(STARRED)
    assert done.uids == (1,)
    (reversal,) = done.undo.reversals
    assert (reversal.add_labels, reversal.remove_flags) == ({"\\Inbox"}, frozenset())
    undo(gmail.writer, gmail.cache, done.undo)
    found = gmail.on_server(1)
    assert found is not None
    assert (found.gm_labels, found.flags) == ({"\\Inbox"}, {"\\Flagged"})


def test_a_move_into_starred_leaves_the_flag_to_the_sync_that_renames_the_file(
    gmail: Gmail,
) -> None:
    """The move writes the labels at once, but not \\Flagged: the next sync finds the flag as a
    change, and the vault file is renamed to match (D2). Written now, the sync would see no
    change, and the file would keep a name without F."""
    gmail.move(STARRED)
    assert gmail.row(1) == (True, frozenset(), frozenset())
    changes: list[tuple[str, int, int, frozenset[str]]] = []
    with gmail.server.connect() as reader:
        sync_account(
            reader,
            gmail.cache,
            ACCOUNT,
            flags_changed=lambda *change: changes.append(change),  # noqa: B023
        )
    assert [(folder, uid, flags) for folder, _, uid, flags in changes] == [
        (ALL_MAIL, 1, {"\\Flagged"})
    ]
    renamed = flags_for_vault(gmail.vault, gmail.vault_db, gmail.cache, ACCOUNT, changes)
    assert parse_file_name(renamed[0].now).letters == "F"  # type: ignore[union-attr]
    assert gmail.row(1) == (True, frozenset(), {"\\Flagged"})


@pytest.mark.parametrize(
    ("starred", "target", "source", "flags", "letters"),
    [
        (False, STARRED, INBOX, {"\\Flagged"}, "F"),
        (True, RECEIPTS, STARRED, set(), ""),
        (False, STARRED, ALL, {"\\Flagged"}, "F"),
    ],
    ids=["into Starred", "out of Starred", "into Starred from All Mail"],
)
def test_the_flag_left_to_sync_arrives_after_a_flag_change_made_first(
    gmail: Gmail,
    starred: bool,
    target: MoveFolder,
    source: MoveFolder,
    flags: set[str],
    letters: str,
) -> None:
    """A move into or out of Starred leaves the flag to the next sync, and another message is
    marked read before that sync, as opening it does (D21). The mark-read's MODSEQ doesn't
    become the cache's, as no write's does (#306): if it did, the next sync would take the quick
    return, every later CHANGEDSINCE would start after the move, and the flag, the Starred list
    and the vault file's F would never follow the server's (D2)."""
    if starred:
        gmail.server.set_flags(ALL_MAIL, 1, ["\\Flagged"])  # Starred in webmail, and synced.
        gmail.sync()
        assert (gmail.row(1)[2], gmail.letters(1)) == ({"\\Flagged"}, "F")
    gmail.move(target, source=source)
    gmail.mark_read(2)
    gmail.sync()
    assert gmail.row(1)[2] == flags
    assert gmail.letters(1) == letters
    gmail.sync()  # And it stays so.
    assert (gmail.row(1)[2], gmail.letters(1)) == (flags, letters)


def test_a_label_webmail_adds_before_a_stars_store_reaches_the_next_sync(gmail: Gmail) -> None:
    """Webmail labels message 1 Receipts after s's SELECT and before its store, whose reply
    names the message with one MODSEQ, above the label's. A flag change writes the message's
    flags, not its labels, so its row lacks the label. Had s moved All Mail's cached
    HIGHESTMODSEQ to its store's, the next sync would have stopped at STATUS, and the message
    would never have joined Receipts' list. The write leaves it alone, so the next sync reads
    the label, and the star back as no change (#306)."""
    gmail.server.before("store_flags", lambda: gmail.relabel(1, ["\\Inbox", "Receipts"]))
    done = change_flags(gmail.writer, gmail.cache, gmail.copies(1), add={"\\Flagged"})
    assert set(done.modseqs) == {1}
    assert gmail.row(1) == (True, {"\\Inbox"}, {"\\Flagged"})
    gmail.sync()
    assert gmail.row(1) == (True, {"\\Inbox", "Receipts"}, {"\\Flagged"})
    assert RECEIPTS.name in gmail.lists(1)


# --- Undo it refuses ----------------------------------------------------------------------------


@SILENT
@pytest.mark.parametrize("since", ["deleted", "moved back"])
def test_an_undo_none_of_whose_stores_name_the_message_is_refused(
    gmail: Gmail, since: str, silent_fetch: bool
) -> None:
    """Since the move, another client deleted the message, or moved it back to INBOX itself, so
    neither of the undo's stores names it, nor does the fetch after them show it put back since
    the undo's SELECT (#311). The undo is refused and says why, the row stays as the move left
    it, and the step is left as it was, on the stack it was read from."""
    gmail.server.silent_fetch = silent_fetch
    done = gmail.move()
    stack = UndoStack()
    stack.push(done.undo)
    if since == "deleted":
        gmail.server.expunge(ALL_MAIL, [1])
    else:
        gmail.relabel(1, ["\\Inbox"])
    step = stack.last
    assert step is not None
    with pytest.raises(WriteRefused, match="changed nothing.*sync to see where it is"):
        undo(gmail.writer, gmail.cache, step)
    assert on_the_wire(gmail)[-1] == "UID FETCH"
    assert gmail.row(1) == (True, {"Receipts"}, frozenset())
    assert (len(stack), stack.last) == (1, done.undo)
    assert step.undoable


def test_an_undo_one_of_whose_stores_names_the_message_stands(gmail: Gmail) -> None:
    """Since the move, webmail labeled the message INBOX again but left Receipts on it, so the
    undo's store adding \\Inbox names nothing; the one taking Receipts away names it, so the
    message is there and the undo stands."""
    done = gmail.move()
    gmail.relabel(1, ["\\Inbox", "Receipts"])
    undo(gmail.writer, gmail.cache, done.undo)
    assert gmail.labels(1) == {"\\Inbox"}
    assert gmail.row(1) == (True, {"\\Inbox"}, frozenset())


# --- Without CONDSTORE --------------------------------------------------------------------------


def test_a_label_move_without_condstore_stands_on_the_servers_word(tmp_path: Path) -> None:
    """Without CONDSTORE no store owes a MODSEQ, so silence says nothing and the server's word
    stands: the move is written down, even for a message another client deleted, and undo
    reverses every store. The row stays present, so its vault copy never reads as only copy,
    and the next sync finds the message in Trash (D9, invariant 3)."""
    with gmail_account(tmp_path, without=frozenset({"CONDSTORE"})) as gmail:
        gmail.server.expunge(ALL_MAIL, [1])
        done = gmail.move()
        assert done.uids == (1,)
        (reversal,) = done.undo.reversals
        assert (reversal.add_labels, reversal.remove_labels) == ({"\\Inbox"}, {"Receipts"})
        assert gmail.row(1) == (True, {"Receipts"}, frozenset())
        assert gmail.places() == [IN_VAULT, IN_VAULT]
        sync(gmail.server, gmail.cache)
        assert gmail.places() == [
            MessageState(Place.IN_VAULT, Detail.SERVER_COPY_IN_TRASH),
            IN_VAULT,
        ]


# --- A label, or a star, the message has already (#268) -----------------------------------------

#: One store the writable session sent: its item, sign and values, as they go on the wire, such
#: as ``-X-GM-LABELS (\Inbox)``, and the UIDs it named.
Sent = tuple[str, tuple[int, ...]]


def _recording(
    sent: list[Sent], real: Callable[..., StoreResult], item: str, *, names_all: bool
) -> Callable[..., StoreResult]:
    """Wrap one of the writable session's stores so that it records what it sends.

    Args:
        sent: Where each store is recorded.
        real: The session's own store.
        item: ``X-GM-LABELS`` or ``FLAGS``.
        names_all: Whether to answer as a Gmail that names every message a store is sent for.

    Returns:
        The wrapped store.
    """

    def store(uids: Iterable[int], values: Iterable[str], *, add: bool) -> StoreResult:
        wanted, given = tuple(uids), tuple(values)
        sent.append((f"{'+' if add else '-'}{item} ({' '.join(given)})", wanted))
        reply = real(wanted, given, add=add)
        # A made-up MODSEQ for each, which nothing reads: a store's reply counts by the UIDs it
        # names (writes._confirmed).
        return StoreResult(dict.fromkeys(wanted, 1)) if names_all else reply

    return store


def stores_sent(
    gmail: Gmail, monkeypatch: pytest.MonkeyPatch, *, names_all: bool = False
) -> list[Sent]:
    """Record each store the writable session sends, which the call log keeps no values for.

    Args:
        gmail: The account.
        monkeypatch: Where the session's stores are wrapped.
        names_all: Stand in for a Gmail that names, with a MODSEQ, every message a store is
            sent for, even one it had nothing to change on, as RFC 7162 section 3.1.11 lets a
            server do. The fake names only the messages a store changed, as Dovecot does.

    Returns:
        The stores, in the order sent, recorded as they go out.
    """
    sent: list[Sent] = []
    for method, item in (("store_labels", "X-GM-LABELS"), ("store_flags", "FLAGS")):
        real = getattr(gmail.writer, method)
        monkeypatch.setattr(gmail.writer, method, _recording(sent, real, item, names_all=names_all))
    return sent


#: The servers a label move's stores may meet: one without CONDSTORE, where nothing is owed and
#: every store counts as taking every message it was sent for; the fake's own, which names just
#: the messages a store changed, as Dovecot does; one that names nothing, as Gmail doesn't, so
#: that a fetch stands in for the replies (#311); and a stand-in for a Gmail that names every
#: message a store is sent for, changed or not (:func:`stores_sent`).
SERVERS = pytest.mark.parametrize(
    "server", ["no CONDSTORE", "CONDSTORE", "no reply", "names every message"]
)


@contextmanager
def account_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, server: str) -> Iterator[Gmail]:
    """Build a Gmail account, as :func:`gmail_account` does, on one of :data:`SERVERS`.

    Args:
        tmp_path: Where its vault and header cache go.
        monkeypatch: Where a sync's hourly sweep of flags and labels is made every sync's.
        server: Which server.

    Yields:
        The account.
    """
    without = frozenset()
    if server == "no CONDSTORE":
        without = frozenset({"CONDSTORE"})
        # Without CONDSTORE a sync reads flags and labels once an hour; here every sync does, so
        # a test's sync sees what webmail changed as the hourly one would.
        monkeypatch.setattr(core_sync, "FULL_FLAGS_INTERVAL", timedelta(0))
    with gmail_account(tmp_path, without=without) as gmail:
        gmail.server.silent_fetch = server != "no reply"
        yield gmail


#: Moves between two views into one whose label, or Starred's flag, the message has already:
#: the labels and flags webmail gave it before the last sync, the target's store, which changes
#: nothing on it, and the source's, whose reverse is all its undo sends (#268, as amended).
ALREADY = pytest.mark.parametrize(
    ("labels", "flags", "target", "source", "adds", "store"),
    [
        (
            ["\\Inbox", "Receipts"],
            [],
            RECEIPTS,
            INBOX,
            "+X-GM-LABELS (Receipts)",
            "X-GM-LABELS (\\Inbox)",
        ),
        (["\\Inbox"], ["\\Flagged"], STARRED, INBOX, "+FLAGS (\\Flagged)", "X-GM-LABELS (\\Inbox)"),
        (
            ["Receipts"],
            ["\\Flagged"],
            RECEIPTS,
            STARRED,
            "+X-GM-LABELS (Receipts)",
            "FLAGS (\\Flagged)",
        ),
    ],
    ids=["INBOX to a label it has", "INBOX to Starred, starred", "Starred to a label it has"],
)


@SERVERS
@ALREADY
def test_a_move_to_a_view_the_message_is_in_already_is_undone_by_the_sources_store_alone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    server: str,
    labels: list[str],
    flags: list[str],
    target: MoveFolder,
    source: MoveFolder,
    adds: str,
    store: str,
) -> None:
    """Webmail gave the message the target's label, or starred it, and the last sync saw it, so
    the target's list shows it already. m from the source to the target sends the target's
    store all the same, which changes nothing on it, and the source's taken away: it leaves the
    source as asked, keeps the label, or the star, and the note says it moved. The target's
    store doesn't count as m's, since the row said the message had it, so u sends the source's
    reverse alone: the message is back in the source and still has the label, or the star, as
    before m, and the next sync agrees. Counted as m's, a server with no CONDSTORE to tell, a
    Gmail that names a store with nothing to change, or the fetch that stands in for a reply
    that names nothing, had u take away a label, or a star, the message had before m (#268)."""
    with account_on(tmp_path, monkeypatch, server) as gmail:
        gmail.relabel(1, labels)
        if flags:
            gmail.server.set_flags(ALL_MAIL, 1, flags)
        gmail.sync()
        sent = stores_sent(gmail, monkeypatch, names_all=server == "names every message")
        done = gmail.move(target, source=source)
        assert sent == [(adds, (1,)), (f"-{store}", (1,))]
        assert (done.uids, done.undo.words) == ((1,), f"Moved it to {target.name}")
        found = gmail.on_server(1)
        assert found is not None
        assert (found.gm_labels, found.flags) == (
            set(labels) - {source.label},
            set(flags) - {source.flag},
        )
        sent.clear()
        assert undo(gmail.writer, gmail.cache, done.undo) == f"Moved it back to {source.name}."
        assert sent == [(f"+{store}", (1,))]
        found = gmail.on_server(1)
        assert found is not None
        assert (found.gm_labels, found.flags) == (set(labels), set(flags))
        gmail.sync()
        assert gmail.row(1) == (True, set(labels), set(flags))
        assert gmail.places() == [IN_VAULT, IN_VAULT]


@SERVERS
def test_a_message_without_the_targets_label_still_gets_both_stores_and_both_reverses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, server: str
) -> None:
    """Of two messages in INBOX, webmail labeled the first Receipts before the last sync. m of
    both to Receipts sends Receipts to both, which changes nothing on the first, and takes
    INBOX's label off both. u puts INBOX's label back on both, and takes Receipts off the
    second alone, the one it counts as m's: the first keeps the label it had before m, and the
    second is as it was (#268)."""
    with account_on(tmp_path, monkeypatch, server) as gmail:
        gmail.relabel(1, ["\\Inbox", "Receipts"])
        gmail.sync()
        sent = stores_sent(gmail, monkeypatch, names_all=server == "names every message")
        done = gmail.move(RECEIPTS, 1, 2)
        assert sent == [("+X-GM-LABELS (Receipts)", (1, 2)), ("-X-GM-LABELS (\\Inbox)", (1, 2))]
        assert (done.uids, done.undo.words) == ((1, 2), "Moved 2 messages to Receipts")
        assert (gmail.labels(1), gmail.labels(2)) == ({"Receipts"}, {"Receipts"})
        assert (gmail.row(1)[1], gmail.row(2)[1]) == ({"Receipts"}, {"Receipts"})
        sent.clear()
        assert undo(gmail.writer, gmail.cache, done.undo) == "Moved them back to INBOX."
        assert sent == [
            ("+X-GM-LABELS (\\Inbox)", (1,)),
            ("+X-GM-LABELS (\\Inbox)", (2,)),
            ("-X-GM-LABELS (Receipts)", (2,)),
        ]
        assert (gmail.labels(1), gmail.labels(2)) == ({"\\Inbox", "Receipts"}, {"\\Inbox"})
        assert (gmail.row(1)[1], gmail.row(2)[1]) == ({"\\Inbox", "Receipts"}, {"\\Inbox"})


@SERVERS
@pytest.mark.parametrize(
    "case", ["a label webmail took off", "a star webmail took off", "a star this app took off"]
)
def test_a_row_out_of_date_about_the_target_still_lands_the_message_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, server: str, case: str
) -> None:
    """The row says the message is in the target's view already, but the server says it isn't:
    webmail took the label, or the star, off since the last sync, or this app's own m took the
    message out of Starred, whose flag the row keeps until the next sync writes it (D2). m sends
    the target's store all the same, so the message lands in the target's view, as its note
    says, rather than in no view at all. That store doesn't count as m's, since the row said
    the message had the label, or the star: u takes away only the source's, so it puts the
    message back where it was and leaves the target's on (#268, as the owner amended it)."""
    with account_on(tmp_path, monkeypatch, server) as gmail:
        stores_sent(gmail, monkeypatch, names_all=server == "names every message")
        if case == "a label webmail took off":
            gmail.relabel(1, ["\\Inbox", "Receipts"])
            gmail.sync()
            gmail.relabel(1, ["\\Inbox"])
            target, source = RECEIPTS, INBOX
            moved, undone = ({"Receipts"}, set()), ({"\\Inbox", "Receipts"}, set())
            assert "Receipts" in gmail.row(1)[1]
        else:
            gmail.server.set_flags(ALL_MAIL, 1, ["\\Flagged"])
            gmail.sync()
            if case == "a star webmail took off":
                gmail.server.set_flags(ALL_MAIL, 1, [])
                target, source = STARRED, INBOX
                moved, undone = (set(), {"\\Flagged"}), ({"\\Inbox"}, {"\\Flagged"})
            else:
                gmail.move(RECEIPTS, source=STARRED)  # The row keeps \Flagged until a sync.
                target, source = STARRED, RECEIPTS
                moved = ({"\\Inbox"}, {"\\Flagged"})
                undone = ({"\\Inbox", "Receipts"}, {"\\Flagged"})
            assert "\\Flagged" in gmail.row(1)[2]
        done = gmail.move(target, source=source)
        assert (done.uids, done.undo.words) == ((1,), f"Moved it to {target.name}")
        found = gmail.on_server(1)
        assert found is not None
        assert (found.gm_labels, found.flags) == moved
        assert undo(gmail.writer, gmail.cache, done.undo) == f"Moved it back to {source.name}."
        found = gmail.on_server(1)
        assert found is not None
        assert (found.gm_labels, found.flags) == undone
        assert gmail.places() == [IN_VAULT, IN_VAULT]


# --- Flags, on a Gmail that sends no FETCH for a .SILENT store (#203) ---------------------------


def test_u_s_and_their_undo_follow_a_gmail_that_names_nothing_under_silent(gmail: Gmail) -> None:
    """The owner's check on Gmail, against a Gmail that sends no untagged FETCH for a .SILENT
    store, which its answer may be (#203). U on an unread message, then s: each is written
    down at once, and still shows after a sync. u takes back the s, then the U, and the next
    sync agrees. A fetch confirms each one, the vault file's name follows, and the message
    stays in All Mail, so its vault copy reads as the server's throughout (D9, invariant 3)."""
    gmail.server.silent_fetch = False
    held = {"vault": gmail.vault, "vault_db": gmail.vault_db}

    def flag(added: str) -> FlagsChanged:
        return change_flags(gmail.writer, gmail.cache, gmail.copies(1), add={added}, **held)

    def back(step: Undoable) -> str:
        return undo(gmail.writer, gmail.cache, step, **held)

    read = flag("\\Seen")
    assert read.undo.words == "Marked it read"
    assert (gmail.row(1)[2], gmail.letters(1)) == ({"\\Seen"}, "S")
    starred = flag("\\Flagged")
    assert starred.undo.words == "Starred it"
    gmail.sync()
    assert (gmail.row(1)[2], gmail.letters(1)) == ({"\\Seen", "\\Flagged"}, "FS")
    assert back(starred.undo) == "Unstarred it."
    assert back(read.undo) == "Marked it unread."
    assert (gmail.row(1)[2], gmail.letters(1)) == (frozenset(), "")
    gmail.sync()
    found = gmail.on_server(1)
    assert found is not None
    assert (found.flags, gmail.row(1)[2], gmail.letters(1)) == (frozenset(), frozenset(), "")
    assert gmail.places() == [IN_VAULT, IN_VAULT]


# --- Label moves, on a Gmail that sends no FETCH for a .SILENT store (#311) ---------------------

#: Another label of the user's, as its view.
TRAVEL = MoveFolder("Travel", label="Travel")

#: The label moves of #311's criteria, each from a message with these labels and flags, which
#: the last sync saw: where it goes and where from, how many stores each way, and the labels
#: and flags the move leaves it with.
LABEL_MOVES = pytest.mark.parametrize(
    ("labels", "flags", "target", "source", "stores", "moved"),
    [
        (["\\Inbox"], [], RECEIPTS, INBOX, 2, ({"Receipts"}, set())),
        (["Receipts"], [], TRAVEL, RECEIPTS, 2, ({"Travel"}, set())),
        (["\\Inbox"], [], RECEIPTS, ALL, 1, ({"\\Inbox", "Receipts"}, set())),
        (["\\Inbox"], [], STARRED, INBOX, 2, (set(), {"\\Flagged"})),
        (["\\Inbox"], ["\\Flagged"], RECEIPTS, STARRED, 2, ({"\\Inbox", "Receipts"}, set())),
        (["\\Inbox"], [], STARRED, ALL, 1, ({"\\Inbox"}, {"\\Flagged"})),
    ],
    ids=[
        "INBOX to a label",
        "a label to another",
        "All Mail to a label",
        "into Starred",
        "out of Starred",
        "All Mail into Starred",
    ],
)

#: What the log says of each fetch that stands in for a label move's replies, for the owner.
FETCHED = "a label move's stores didn't name 1 of its messages; a fetch showed 1 of those moved"


def cached_highest_modseq(gmail: Gmail) -> int | None:
    """All Mail's HIGHESTMODSEQ in the header cache, which only a sync moves (#306)."""
    (found,) = gmail.cache.execute(
        "SELECT highest_modseq FROM folders WHERE name = ?", (ALL_MAIL,)
    ).fetchone()
    return found


def the_next_sync(gmail: Gmail) -> int:
    """Sync, and say how many of All Mail's rows the sync rewrote: none where the cache holds
    what the server has."""
    with gmail.server.connect() as reader:
        synced = sync_account(reader, gmail.cache, ACCOUNT)
    (found,) = [folder for folder in synced.folders if folder.folder == ALL_MAIL]
    return found.changed


@SILENT
@LABEL_MOVES
def test_m_and_u_on_gmail_stand_on_a_fetch_where_no_store_names_the_message(
    gmail: Gmail,
    caplog: pytest.LogCaptureFixture,
    labels: list[str],
    flags: list[str],
    target: MoveFolder,
    source: MoveFolder,
    stores: int,
    moved: tuple[set[str], set[str]],
    silent_fetch: bool,
) -> None:
    """The owner's check of 2026-12-11 found Gmail sends no untagged FETCH for a .SILENT store
    of labels or flags, so each label move said the server changed nothing though Gmail made
    it. Now, where no store names the message, a fetch of its labels, flags and MODSEQ follows:
    it shows the move made since the move's SELECT, so the move stands, the note says so, and
    the row takes the labels the fetch shows; u is read the same way and puts the message back.
    The log says each fetch, for the owner's check, and the next sync finds nothing to change.
    Where the stores name the message, as Dovecot's and the fake's own do, nothing is fetched.
    No MODSEQ moves the cache's HIGHESTMODSEQ, and nothing reads as only copy (#311)."""
    gmail.relabel(1, labels)
    if flags:
        gmail.server.set_flags(ALL_MAIL, 1, flags)
    gmail.sync()
    highest = cached_highest_modseq(gmail)
    gmail.server.silent_fetch = silent_fetch
    if source is ALL:
        words, back = f"Labeled it {target.name}", f"Took the {target.name} label off it."
    else:
        words, back = f"Moved it to {target.name}", f"Moved it back to {source.name}."
    fetch = [] if silent_fetch else ["UID FETCH"]
    gmail.server.calls.clear()
    with caplog.at_level("INFO", logger="mail_archive.core.writes"):
        done = gmail.move(target, source=source)
        assert on_the_wire(gmail) == ["SELECT", *["UID STORE"] * stores, *fetch]
        assert (done.uids, done.undo.words) == ((1,), words)
        found = gmail.on_server(1)
        assert found is not None
        assert (found.gm_labels, found.flags) == moved
        # The row's labels are the server's; a flag, as Starred's, is the next sync's to write.
        assert gmail.row(1) == (True, moved[0], set(flags))
        gmail.server.calls.clear()
        assert undo(gmail.writer, gmail.cache, done.undo) == back
        assert on_the_wire(gmail) == ["SELECT", *["UID STORE"] * stores, *fetch]
    assert caplog.messages.count(FETCHED) == (0 if silent_fetch else 2)
    found = gmail.on_server(1)
    assert found is not None
    assert (found.gm_labels, found.flags) == (set(labels), set(flags))
    assert gmail.row(1) == (True, set(labels), set(flags))
    assert cached_highest_modseq(gmail) == highest
    assert the_next_sync(gmail) == 0
    assert gmail.places() == [IN_VAULT, IN_VAULT]


def test_the_row_takes_the_labels_the_fetch_shows(gmail: Gmail) -> None:
    """Webmail labeled the message Travel since the last sync, so its row lacks the label. The
    fetch that confirms m from INBOX to Receipts shows the server's labels, Travel and all, and
    those are what the row takes, rather than the row's with the move made. Webmail labels it
    Work too before u, whose own fetch shows that as well, so the row takes it with the rest.
    u takes away only what m changed (#311)."""
    gmail.server.silent_fetch = False
    gmail.relabel(1, ["\\Inbox", "Travel"])
    done = gmail.move()
    assert gmail.row(1) == (True, {"Receipts", "Travel"}, frozenset())
    gmail.relabel(1, ["Receipts", "Travel", "Work"])
    assert undo(gmail.writer, gmail.cache, done.undo) == "Moved it back to INBOX."
    assert gmail.labels(1) == {"\\Inbox", "Travel", "Work"}
    assert gmail.row(1) == (True, {"\\Inbox", "Travel", "Work"}, frozenset())


def test_only_the_messages_a_fetch_shows_moved_are_written_down(gmail: Gmail) -> None:
    """Of two messages, another client deleted one since the sync, so the fetch shows only the
    other moved: only it is written down, counted and undone, and the deleted one's row stays as
    it was, for the next sync to settle (#311)."""
    gmail.server.silent_fetch = False
    gmail.server.expunge(ALL_MAIL, [2])
    done = gmail.move(RECEIPTS, 1, 2)
    assert (done.uids, done.undo.words) == ((1,), "Moved it to Receipts")
    assert [reversal.uid for reversal in done.undo.reversals] == [1]
    assert gmail.row(1) == (True, {"Receipts"}, frozenset())
    assert gmail.row(2) == (True, {"\\Inbox"}, frozenset())
    undo(gmail.writer, gmail.cache, done.undo)
    assert gmail.labels(1) == {"\\Inbox"}
    assert gmail.labels(2) is None  # In Trash, untouched.


@pytest.mark.parametrize(
    ("way", "since"),
    [("the move", ["\\Inbox"]), ("the move", ["\\Inbox", "Receipts"]), ("its undo", ["Receipts"])],
    ids=["the move", "the move, INBOX's label put back", "its undo"],
)
def test_a_change_another_client_takes_back_before_the_fetch_is_refused(
    gmail: Gmail, way: str, since: list[str]
) -> None:
    """The stores went through, and another client put the labels back before the fetch, all of
    them or INBOX's alone. The fetch shows a new MODSEQ, but not the move, or the undo, made, so
    nothing is written down for it: m is refused and the row keeps its labels, or u is refused
    and the row stays as m left it. The refusal says the message changed since, but not as
    asked, rather than that the server changed nothing, which it did (#311, #429's review)."""
    gmail.server.silent_fetch = False
    if way == "the move":
        gmail.server.before("fetch_flags", lambda: gmail.relabel(1, since))
        with pytest.raises(WriteRefused) as refused:
            gmail.move()
        assert str(refused.value) == (
            "the server shows it changed since the move began, but not as moved: another client "
            "may have changed it meanwhile; sync, then try again."
        )
        assert gmail.row(1) == (True, {"\\Inbox"}, frozenset())
    else:
        done = gmail.move()
        gmail.server.before("fetch_flags", lambda: gmail.relabel(1, since))
        with pytest.raises(WriteRefused) as refused:
            undo(gmail.writer, gmail.cache, done.undo)
        assert str(refused.value) == (
            "the server shows it changed since the undo began, but not as put back: another "
            "client may have changed it meanwhile; sync to see where it is."
        )
        assert gmail.row(1) == (True, {"Receipts"}, frozenset())


@pytest.mark.parametrize(
    "error", [ImapCommandError, ImapConnectionError], ids=["refused", "connection dropped"]
)
def test_a_label_move_whose_fetch_fails_is_left_for_the_next_sync(
    gmail: Gmail, error: type[Exception]
) -> None:
    """The stores went through, but the fetch that checks them failed, so nothing shows what
    they changed: nothing is written down, the refusal says the move may be on the server, and
    the next sync brings it (#311)."""
    gmail.server.silent_fetch = False
    gmail.server.fail("fetch_flags", error=error)
    with pytest.raises(WriteRefused, match="the fetch that checks what it changed failed"):
        gmail.move()
    assert gmail.row(1) == (True, {"\\Inbox"}, frozenset())
    gmail.sync()
    assert gmail.row(1) == (True, {"Receipts"}, frozenset())


def test_an_undo_whose_fetch_fails_is_left_for_the_next_sync(gmail: Gmail) -> None:
    """The undo's stores went through, but the fetch that checks them failed: nothing is written
    down, the row stays as the move left it, the refusal says the undo may be on the server,
    and the next sync brings it (#311)."""
    gmail.server.silent_fetch = False
    done = gmail.move()
    gmail.server.fail("fetch_flags", error=ImapCommandError)
    with pytest.raises(WriteRefused, match="the fetch that checks what it changed failed"):
        undo(gmail.writer, gmail.cache, done.undo)
    assert gmail.row(1) == (True, {"Receipts"}, frozenset())
    gmail.sync()
    assert gmail.row(1) == (True, {"\\Inbox"}, frozenset())


@pytest.mark.parametrize(
    ("target", "source"), [(RECEIPTS, INBOX), (STARRED, ALL)], ids=["a label", "Starred"]
)
def test_a_fetch_that_shows_no_labels_confirms_nothing(
    gmail: Gmail, monkeypatch: pytest.MonkeyPatch, target: MoveFolder, source: MoveFolder
) -> None:
    """A fetch row without labels, as for a message whose X-GM-LABELS the adapter couldn't read,
    has no labels for the row to take, so the move is refused and nothing is written down: even
    into Starred from All Mail, whose one store is of a flag (#311)."""
    gmail.server.silent_fetch = False
    real = gmail.writer.fetch_flags

    def fetch_flags(uids: Iterable[int]) -> list[FlagRow]:
        return [replace(row, gm_labels=None) for row in real(uids)]

    monkeypatch.setattr(gmail.writer, "fetch_flags", fetch_flags)
    with pytest.raises(WriteRefused, match="changed nothing"):
        gmail.move(target, source=source)
    assert gmail.row(1) == (True, {"\\Inbox"}, frozenset())


def test_a_folder_whose_select_reports_no_highestmodseq_fetches_nothing(
    gmail: Gmail, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A SELECT that reports no HIGHESTMODSEQ, as for a folder with NOMODSEQ, leaves no MODSEQ
    to tell this move's change from an older one, so nothing is fetched, and a move no store
    names is refused, as for a flag change (#203, #311)."""
    gmail.server.silent_fetch = False
    real = gmail.writer.select
    monkeypatch.setattr(
        gmail.writer, "select", lambda folder: replace(real(folder), highest_modseq=None)
    )
    gmail.server.calls.clear()
    with pytest.raises(WriteRefused, match="changed nothing"):
        gmail.move()
    assert on_the_wire(gmail) == ["SELECT", "UID STORE", "UID STORE"]
    assert gmail.row(1) == (True, {"\\Inbox"}, frozenset())


# --- From All Mail itself (#233) ----------------------------------------------------------------


def on_the_wire(gmail: Gmail) -> list[str]:
    """The IMAP commands the sessions have sent since the calls were last cleared."""
    return [call.command for call in gmail.server.calls if call.command is not None]


@pytest.mark.parametrize("source", [ALL, None], ids=["All Mail", "the rows' own folder"])
@pytest.mark.parametrize(
    ("target", "store", "labels", "flags"),
    [
        (RECEIPTS, "store_labels", {"\\Inbox", "Receipts"}, set()),
        (IMPORTANT, "store_labels", {"\\Inbox", "\\Important"}, set()),
        (STARRED, "store_flags", {"\\Inbox"}, {"\\Flagged"}),
    ],
    ids=["a label", "a system label", "Starred"],
)
def test_m_from_all_mail_adds_the_views_label_and_takes_nothing_away(
    gmail: Gmail,
    source: MoveFolder | None,
    target: MoveFolder,
    store: str,
    labels: set[str],
    flags: set[str],
) -> None:
    """A search's hit is listed under All Mail, the folder sync sweeps (D2), as is a row of All
    Mail opened in the sidebar, so it has no view to leave. m to a label view is one store on
    All Mail, of the view's label or, for Starred, its flag, and never a UID MOVE or UID COPY
    out of All Mail, which Gmail might take as a delete. The message keeps INBOX, its row stays
    present with its new labels, and the note says it was labeled, not moved."""
    gmail.server.calls.clear()
    done = gmail.move(target, source=source)
    assert on_the_wire(gmail) == ["SELECT", "UID STORE"]
    (stored,) = gmail.server.calls.matching("UID STORE")
    assert (stored.method, stored.folder, stored.uids) == (store, ALL_MAIL, (1,))
    assert (done.how, done.uids, done.target) == ("labels", (1,), target.name)
    assert done.undo.words == f"Labeled it {target.name}"
    found = gmail.on_server(1)
    assert found is not None
    assert (found.gm_labels, found.flags) == (labels, flags)
    # A flag, as Starred's, is the next sync's to write, as after any move into Starred.
    assert gmail.row(1) == (True, labels, frozenset())
    assert gmail.sweep() == (1, 0)
    assert gmail.places() == [IN_VAULT, IN_VAULT]


@pytest.mark.parametrize("target", [RECEIPTS, STARRED], ids=["a label", "Starred"])
def test_undo_takes_the_label_away_and_nothing_else(gmail: Gmail, target: MoveFolder) -> None:
    """Undo is the one store's reverse, on All Mail, where the message stayed: the label, or
    Starred's flag, comes off, nothing is moved or put back, and the message and its row are
    as they were, in INBOX."""
    done = gmail.move(target, source=ALL)
    (reversal,) = done.undo.reversals
    assert (reversal.folder, reversal.uid, reversal.move_to) == (ALL_MAIL, 1, None)
    assert (reversal.relabeled, reversal.present_again) == (True, False)
    assert (reversal.add_labels, reversal.add_flags) == (frozenset(), frozenset())
    assert reversal.remove_labels | reversal.remove_flags == {target.label or target.flag}
    gmail.server.calls.clear()
    assert undo(gmail.writer, gmail.cache, done.undo) == f"Took the {target.name} label off it."
    assert on_the_wire(gmail) == ["SELECT", "UID STORE"]
    found = gmail.on_server(1)
    assert found is not None
    assert (found.gm_labels, found.flags) == ({"\\Inbox"}, frozenset())
    assert gmail.row(1) == (True, {"\\Inbox"}, frozenset())
    assert gmail.places() == [IN_VAULT, IN_VAULT]


@pytest.mark.parametrize(
    ("target", "labeled", "synced", "undone"),
    [
        (RECEIPTS, {"Receipts"}, {"Receipts"}, set()),
        # A flag, as Starred's, is left to the next sync both ways, as for a move into Starred.
        (STARRED, set(), {"[Gmail]/Starred"}, {"[Gmail]/Starred"}),
    ],
    ids=["a label", "Starred"],
)
def test_the_lists_keep_it_where_it_was_and_add_the_view_it_was_labeled_with(
    gmail: Gmail, target: MoveFolder, labeled: set[str], synced: set[str], undone: set[str]
) -> None:
    """The message stays in every list it was in, All Mail's and INBOX's, and joins the target
    view's: a label's at once, Starred's after the next sync, which agrees. Undo takes it out
    of the target's list alone."""
    gmail.server.add_folder("Receipts")  # A label with no mail yet, which the sidebar lists.
    gmail.sync()
    was = {ALL_MAIL, "INBOX"}
    assert gmail.lists() == was
    done = gmail.move(target, source=ALL)
    assert gmail.lists() == was | labeled
    gmail.sync()
    assert gmail.lists() == was | synced
    undo(gmail.writer, gmail.cache, done.undo)
    assert gmail.lists() == was | undone
    gmail.sync()
    assert gmail.lists() == was


@pytest.mark.parametrize("target", [INBOX, STARRED], ids=["INBOX", "Starred"])
def test_m_from_all_mail_to_a_view_the_list_shows_it_in_already_sends_nothing(
    gmail: Gmail, target: MoveFolder
) -> None:
    """The last sync saw the message in that view already, so its label would change nothing.
    Nothing is sent, not even a SELECT, and the refusal says why. Sent, the store might still
    be answered with the message's MODSEQ, and undo would then take away a label the message
    had before m."""
    if target is STARRED:
        gmail.server.set_flags(ALL_MAIL, 1, ["\\Flagged"])  # Starred in webmail, and synced.
        gmail.sync()
    gmail.server.calls.clear()
    with pytest.raises(WriteRefused) as refused:
        gmail.move(target, source=ALL)
    assert str(refused.value) == (
        f"it is in {target.name} already, as far as the list knows, so nothing was changed; "
        "if it isn't, sync, then try again."
    )
    assert on_the_wire(gmail) == []
    assert gmail.row(1)[:2] == (True, {"\\Inbox"})


def test_a_view_the_list_is_out_of_date_about_is_refused_until_a_sync(gmail: Gmail) -> None:
    """Webmail took the message out of INBOX since the last sync, so the list still shows it
    there and m to INBOX is refused, as the list has it; the refusal says to sync, as the other
    refusals of a list out of date do, and after a sync the same m labels it."""
    gmail.relabel(1, [])
    with pytest.raises(WriteRefused, match="sync, then try again"):
        gmail.move(INBOX, source=ALL)
    gmail.sync()
    assert gmail.move(INBOX, source=ALL).undo.words == "Labeled it INBOX"
    assert gmail.labels(1) == {"\\Inbox"}


@pytest.mark.parametrize("source", [ALL, INBOX], ids=["from All Mail", "from INBOX"])
def test_a_folder_that_is_no_label_on_the_server_is_refused_with_nothing_sent(
    gmail: Gmail, source: MoveFolder
) -> None:
    """The picker lists the folders only the vault has, such as All Mail's old name after a
    change of Gmail's language. Such a folder is no place and no view, so there is no label to
    add, and m to it is refused before anything is sent: from All Mail, where only a SELECT
    went out and the note was wrong, and from a view, where the store taking the view's label
    away went out alone and the message left INBOX for no other view."""
    old = MoveFolder("[Gmail]/Tous les messages")  # Only the vault's: no label, flag or use.
    gmail.server.calls.clear()
    with pytest.raises(WriteRefused) as refused:
        gmail.move(old, source=source)
    assert str(refused.value) == (
        "[Gmail]/Tous les messages isn't a label on the server, so nothing was changed."
    )
    assert on_the_wire(gmail) == []
    assert gmail.labels(1) == {"\\Inbox"}
    assert gmail.row(1)[:2] == (True, {"\\Inbox"})


def test_m_from_all_mail_leaves_out_a_message_the_list_shows_in_the_view_already(
    gmail: Gmail,
) -> None:
    """Of two messages, the last sync saw the second in Receipts already: only the first is
    stored, counted, written down and undone, so undo never takes Receipts off the second."""
    gmail.relabel(2, ["\\Inbox", "Receipts"])
    gmail.sync()
    gmail.server.calls.clear()
    done = gmail.move(RECEIPTS, 1, 2, source=ALL)
    assert [call.uids for call in gmail.server.calls.matching("UID STORE")] == [(1,)]
    assert (done.uids, done.undo.words) == ((1,), "Labeled it Receipts")
    assert [reversal.uid for reversal in done.undo.reversals] == [1]
    undo(gmail.writer, gmail.cache, done.undo)
    assert (gmail.labels(1), gmail.labels(2)) == ({"\\Inbox"}, {"\\Inbox", "Receipts"})
    assert (gmail.row(1)[1], gmail.row(2)[1]) == ({"\\Inbox"}, {"\\Inbox", "Receipts"})


def test_a_label_the_server_has_behind_the_lists_back_is_refused(gmail: Gmail) -> None:
    """Webmail labeled the message Receipts since the sync, so the list can't know: the store
    goes out and names nothing under CONDSTORE. The fetch that follows shows the label, but
    with the MODSEQ webmail's change gave the message before the move's SELECT, so the store
    changed nothing, and the move is refused as #176's label moves are, with nothing written
    down and nothing to undo (#311)."""
    gmail.relabel(1, ["\\Inbox", "Receipts"])
    gmail.server.calls.clear()
    with pytest.raises(WriteRefused, match="changed nothing.*sync, then try again"):
        gmail.move(RECEIPTS, source=ALL)
    assert on_the_wire(gmail) == ["SELECT", "UID STORE", "UID FETCH"]
    assert gmail.row(1) == (True, {"\\Inbox"}, frozenset())
    assert gmail.labels(1) == {"\\Inbox", "Receipts"}


@pytest.mark.parametrize(
    "error", [ImapCommandError, ImapConnectionError], ids=["refused", "connection dropped"]
)
def test_a_label_from_all_mail_that_fails_leaves_everything_as_it_was(
    gmail: Gmail, error: type[Exception]
) -> None:
    """The store fails, refused or with the connection gone: m says why and writes nothing
    down, so the row keeps its labels, as the server does, and nothing is left to undo."""
    gmail.server.fail("store_labels", error=error)
    with pytest.raises(WriteRefused, match="the server refused the label change"):
        gmail.move(RECEIPTS, source=ALL)
    assert gmail.row(1) == (True, {"\\Inbox"}, frozenset())
    assert gmail.labels(1) == {"\\Inbox"}
    assert gmail.places() == [IN_VAULT, IN_VAULT]


def test_an_undo_whose_store_fails_leaves_the_label_on(gmail: Gmail) -> None:
    """Undo's own store is refused: undo says why, and the row keeps the label m gave it, as
    the server does, rather than read as put back."""
    done = gmail.move(RECEIPTS, source=ALL)
    gmail.server.fail("store_labels", error=ImapCommandError)
    with pytest.raises(WriteRefused, match="refused to put it back"):
        undo(gmail.writer, gmail.cache, done.undo)
    assert gmail.row(1) == (True, {"\\Inbox", "Receipts"}, frozenset())
    assert gmail.labels(1) == {"\\Inbox", "Receipts"}


@pytest.mark.parametrize("target", [TRASH, SPAM], ids=["Trash", "Spam"])
def test_a_move_to_trash_or_spam_from_all_mail_is_still_a_move(
    gmail: Gmail, target: MoveFolder
) -> None:
    """Trash and Spam are where a Gmail message lives, not labels (D2), so a move there from a
    search's hit stays a real UID MOVE out of All Mail, as # sends one, and labels nothing."""
    gmail.server.calls.clear()
    done = gmail.move(target, source=ALL)
    assert (done.how, done.undo.words) == ("move", f"Moved it to {target.name}")
    assert [call.folder for call in gmail.server.calls.matching("UID MOVE")] == [ALL_MAIL]
    assert gmail.server.calls.count("UID STORE") == 0
    assert gmail.labels(1) is None  # Out of All Mail.


# --- Out of Trash or Spam into a view, and back (#233) ------------------------------------------

#: Out of Trash or Spam into a view: a real move, as Gmail restores mail.
RESTORES = pytest.mark.parametrize(
    ("place", "view"),
    [(TRASH, RECEIPTS), (SPAM, INBOX), (TRASH, INBOX)],
    ids=["Trash to a label", "Spam to INBOX", "Trash to INBOX"],
)


def restored(gmail: Gmail, place: MoveFolder, view: MoveFolder) -> tuple[ServerCopy, Moved]:
    """Move the first message to Trash or Spam, then out of it into a view, as ``m`` does
    from that folder's list.

    Returns:
        Its copy in Trash or Spam, and what the second move did.
    """
    gmail.server.add_folder("Receipts")  # A label the sidebar lists, with no mail yet.
    gmail.sync()
    out = gmail.move(place, source=ALL)
    copy = gmail.copy_in(place.name, out.new_uids[1])
    return copy, move_messages(gmail.writer, gmail.cache, [copy], view, source=place)


@RESTORES
def test_a_move_out_of_trash_or_spam_into_a_view_keeps_the_mail_reading_as_the_servers(
    gmail: Gmail, moves: list[tuple[str | None, str]], place: MoveFolder, view: MoveFolder
) -> None:
    """Out of Trash or Spam into a view is a real move. Its row goes into the view's own folder,
    under the UID COPYUID gave it there, though sync never sweeps that folder: no list of the
    view reads it, but until the next sync, which drops it and finds the mail in All Mail, it
    is the message's one present row, so its vault copy reads as the server's (D9, invariant
    3). The account is marked dirty too, as after any move."""
    copy, moved = restored(gmail, place, view)
    assert moved.how == "move"
    assert moves[-1] == (place.name, view.name)
    assert gmail.present_in(view.name) == list(moved.new_uids.values())
    assert gmail.sweep() == (1, 1)
    assert gmail.places() == [IN_VAULT, IN_VAULT]
    gmail.sync()
    assert gmail.present_in(view.name) == []
    assert gmail.sweep() == (1, 0)
    assert gmail.places() == [IN_VAULT, IN_VAULT]
    assert {ALL_MAIL, view.name} <= gmail.lists_of(copy.gm_msgid)
    assert into_a_view(moves) == []


@pytest.mark.parametrize("place", [TRASH, SPAM], ids=["Trash", "Spam"])
def test_a_sweep_that_ends_just_after_a_move_out_of_trash_or_spam_leaves_the_mail_on_the_server(
    gmail: Gmail, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, place: MoveFolder
) -> None:
    """A sweep runs on a connection of its own while m moves a message out of Trash or Spam into
    INBOX, as the TUI's live sweeps run beside its writes. The sweep's last round reads the
    source folder's STATUS just before the move, so it sees nothing move, and completes after
    the move is written down. It began before the move, so it keeps the dirty mark the move set
    (#265), and the row the move wrote in INBOX's own folder says where the message is. Before
    #265 the sweep cleared the mark, and the row alone kept the message on the server: without
    it, its vault copy read as only copy, and was recorded gone, while Gmail had the mail (D9,
    invariant 3). The next sweep began after the move, and clears the mark."""
    out = gmail.move(place, source=INBOX)
    gmail.sync()
    assert gmail.sweep() == (1, 0)
    copy = gmail.copy_in(place.name, out.new_uids[1])
    moved: list[Moved] = []
    with (
        closing(connect(tmp_path / "cache.db", CACHE)) as writing,
        gmail.server.connect() as reader,
    ):
        real = reader.status

        def status(name: str) -> FolderStatus:
            found = real(name)
            if name == place.name and not moved:  # Just after the sweep read its STATUS.
                moved.append(move_messages(gmail.writer, writing, [copy], INBOX, source=place))
            return found

        monkeypatch.setattr(reader, "status", status)
        assert sync_account(reader, gmail.cache, ACCOUNT).swept
    assert moved
    assert gmail.sweep() == (1, 1)  # Begun before the move, the sweep kept the move's mark.
    assert gmail.places() == [IN_VAULT, IN_VAULT]
    assert record_server_gone(gmail.cache, gmail.vault_db, ACCOUNT) == ServerGone()
    gmail.sync()
    assert gmail.sweep() == (1, 0)
    assert gmail.places() == [IN_VAULT, IN_VAULT]


@RESTORES
def test_its_undo_puts_the_mail_back_from_the_views_folder(
    gmail: Gmail, moves: list[tuple[str | None, str]], place: MoveFolder, view: MoveFolder
) -> None:
    """Its undo moves the mail out of the view's folder, by the UID the move's COPYUID gave it
    there, back into Trash or Spam: never out of All Mail. Its row there is listed again, under
    the UID it came back under, and the one in the view's folder is taken out."""
    copy, moved = restored(gmail, place, view)
    assert undo(gmail.writer, gmail.cache, moved.undo) == f"Moved it back to {place.name}."
    assert moves[-1] == (view.name, place.name)
    assert gmail.present_in(place.name) == [gmail.server._by_msgid[copy.gm_msgid].uids[place.name]]
    assert gmail.present_in(view.name) == []
    assert into_a_view(moves) == []


@RESTORES
def test_undo_never_moves_mail_out_of_all_mail_into_a_view(
    gmail: Gmail, moves: list[tuple[str | None, str]], place: MoveFolder, view: MoveFolder
) -> None:
    """The row a move out of Trash or Spam wrote in a view's own folder is there until the next
    sync, and a search finds it, listed in the view. m from it to All Mail is a real move, out
    of the view's folder. Undoing it would move the mail back out of All Mail into the view,
    which Gmail might take as a delete (D9, invariant 1), so the undo is refused, with nothing
    sent, and says why."""
    _, moved = restored(gmail, place, view)
    (in_view,) = moved.new_uids.values()
    archived = move_messages(
        gmail.writer, gmail.cache, [gmail.copy_in(view.name, in_view)], ALL, source=view
    )
    assert moves[-1] == (view.name, ALL_MAIL)
    gmail.server.calls.clear()
    with pytest.raises(WriteRefused) as refused:
        undo(gmail.writer, gmail.cache, archived.undo)
    assert str(refused.value) == (
        f"putting it back would move it out of [Gmail]/All Mail into {view.name}, which "
        "mail-archive never does on Gmail; nothing was changed."
    )
    assert on_the_wire(gmail) == []
    assert into_a_view(moves) == []


# --- Labels named with a space, a quote or an accent (#232) -------------------------------------


def test_m_between_inbox_and_a_label_named_with_a_space_a_quote_and_an_accent(
    gmail: Gmail,
) -> None:
    """m from INBOX to a label named with a space, a quote and an accented letter, then u; m to
    it again, then from it back to INBOX, then u. Each m moves the message, on the server and in
    the lists, and each u puts it back. #9's check took a label for a flag: it refused such a
    label as a ValueError no caller expected, before the move into it sent anything, and after
    the move out of it had added INBOX's label, leaving the message in both views with nothing
    to undo."""
    gmail.server.add_folder(SUIVI)  # A label of the user's, with no mail yet.
    gmail.sync()

    def where() -> tuple[frozenset[str] | None, set[str]]:
        return gmail.labels(1), gmail.lists()

    in_inbox = ({"\\Inbox"}, {ALL_MAIL, "INBOX"})
    in_the_label = ({SUIVI}, {ALL_MAIL, SUIVI})
    there = gmail.move(FOLLOW_UP)
    assert (there.uids, there.undo.words) == ((1,), f"Moved it to {SUIVI}")
    assert where() == in_the_label
    assert undo(gmail.writer, gmail.cache, there.undo) == "Moved it back to INBOX."
    assert where() == in_inbox
    gmail.move(FOLLOW_UP)
    back = gmail.move(INBOX, source=FOLLOW_UP)
    assert (back.uids, back.undo.words) == ((1,), "Moved it to INBOX")
    assert where() == in_inbox
    assert undo(gmail.writer, gmail.cache, back.undo) == f"Moved it back to {SUIVI}."
    assert where() == in_the_label
    assert gmail.places() == [IN_VAULT, IN_VAULT]


def test_the_cache_holds_such_a_label_as_the_next_sync_writes_it(gmail: Gmail) -> None:
    """The header cache keeps labels decoded, as sync writes them; only the wire spelling
    changes. After a move into the label, its undo, a move out of it and that move's undo, the
    row's labels read back exactly as the next sync writes them, so it finds All Mail changed,
    by the stores, and writes no message's flags or labels (#232)."""
    gmail.server.add_folder(SUIVI)
    gmail.sync()

    def the_next_sync() -> tuple[bool, int]:
        """Whether STATUS showed All Mail unchanged, and how many rows the sync rewrote."""
        with gmail.server.connect() as reader:
            synced = sync_account(reader, gmail.cache, ACCOUNT)
        (found,) = [folder for folder in synced.folders if folder.folder == ALL_MAIL]
        return found.unchanged, found.changed

    there = gmail.move(FOLLOW_UP)
    assert gmail.row(1) == (True, {SUIVI}, frozenset())
    assert the_next_sync() == (False, 0)
    undo(gmail.writer, gmail.cache, there.undo)
    assert the_next_sync() == (False, 0)
    gmail.move(FOLLOW_UP)
    back = gmail.move(INBOX, source=FOLLOW_UP)
    assert gmail.row(1) == (True, {"\\Inbox"}, frozenset())
    assert the_next_sync() == (False, 0)
    undo(gmail.writer, gmail.cache, back.undo)
    assert gmail.row(1) == (True, {SUIVI}, frozenset())
    assert the_next_sync() == (False, 0)


#: What a move, or an undo, says when a label it would store can't be sent at all (#232).
CANT_BE_SENT = (
    f"the label {BROKEN.label} can't be sent to the server, since a label's name can't hold a "
    "control character, a line break or invalid Unicode; nothing was changed."
)


@pytest.mark.parametrize("way", ["into it", "out of it"])
def test_a_label_that_cant_be_sent_refuses_the_move_before_anything_is_sent(
    gmail: Gmail, way: str
) -> None:
    """A label no session can send, as one whose name holds a line break, refuses the whole move
    before anything is sent, not even its SELECT, and the refusal says why. Out of such a label,
    each store checked only as it went out, the store adding INBOX's label went first, and the
    one taking the label away was refused after it. Nothing is written down, and there is
    nothing to undo (#232)."""
    if way == "into it":
        target, source, labels = BROKEN, INBOX, {"\\Inbox"}
    else:
        gmail.relabel(1, [BROKEN.label])  # As Gmail could have it, and the last sync saw.
        gmail.sync()
        target, source, labels = INBOX, BROKEN, {BROKEN.label}
    gmail.server.calls.clear()
    with pytest.raises(WriteRefused) as refused:
        gmail.move(target, source=source)
    assert str(refused.value) == CANT_BE_SENT
    assert on_the_wire(gmail) == []
    assert gmail.labels(1) == labels
    assert gmail.row(1) == (True, labels, frozenset())


def test_a_label_that_cant_be_sent_refuses_the_undo_before_anything_is_sent(gmail: Gmail) -> None:
    """An undo is checked as a move is: every value its stores will send, for every message,
    before anything is sent. No move leaves one whose label can't be sent, since the move's own
    stores were checked first; one that held such a label anyway, for its second message, is
    refused whole, with nothing sent, not even a SELECT, rather than stopping after putting the
    first message back. The refusal says why, and both rows stay as the move left them."""
    done = gmail.move(RECEIPTS, 1, 2)
    first, second = done.undo.reversals
    step = replace(
        done.undo, reversals=(first, replace(second, add_labels=frozenset({BROKEN.label})))
    )
    gmail.server.calls.clear()
    with pytest.raises(WriteRefused) as refused:
        undo(gmail.writer, gmail.cache, step)
    assert str(refused.value) == CANT_BE_SENT
    assert on_the_wire(gmail) == []
    assert (gmail.labels(1), gmail.labels(2)) == ({"Receipts"}, {"Receipts"})
    assert (gmail.row(1)[1], gmail.row(2)[1]) == ({"Receipts"}, {"Receipts"})


# --- Only copy, in no case ----------------------------------------------------------------------


def _moved(gmail: Gmail) -> None:
    gmail.move()


def _moved_and_undone(gmail: Gmail) -> None:
    undo(gmail.writer, gmail.cache, gmail.move().undo)


def _moved_where_it_was_already(gmail: Gmail) -> None:
    gmail.relabel(1, ["Receipts"])
    gmail.move()


def _moved_with_one_store_idle(gmail: Gmail) -> None:
    gmail.relabel(1, ["\\Inbox", "Receipts"])
    undo(gmail.writer, gmail.cache, gmail.move().undo)


def _deleted_before_the_move(gmail: Gmail) -> None:
    gmail.server.expunge(ALL_MAIL, [1])
    gmail.move(RECEIPTS, 1, 2)


def _deleted_between_the_stores(gmail: Gmail) -> None:
    gmail.server.before("store_labels", lambda: gmail.server.expunge(ALL_MAIL, [1]), nth=2)
    done = gmail.move()
    undo(gmail.writer, gmail.cache, done.undo)


def _deleted_before_the_undo(gmail: Gmail) -> None:
    done = gmail.move()
    gmail.server.expunge(ALL_MAIL, [1])
    undo(gmail.writer, gmail.cache, done.undo)


def _moved_into_starred_and_back(gmail: Gmail) -> None:
    undo(gmail.writer, gmail.cache, gmail.move(STARRED).undo)


def _labeled_from_all_mail(gmail: Gmail) -> None:
    gmail.move(RECEIPTS, source=ALL)


def _labeled_from_all_mail_and_undone(gmail: Gmail) -> None:
    undo(gmail.writer, gmail.cache, gmail.move(RECEIPTS, source=ALL).undo)


def _starred_from_all_mail_and_undone(gmail: Gmail) -> None:
    undo(gmail.writer, gmail.cache, gmail.move(STARRED, source=ALL).undo)


def _labeled_from_all_mail_where_it_was_already(gmail: Gmail) -> None:
    gmail.relabel(1, ["\\Inbox", "Receipts"])
    gmail.move(RECEIPTS, source=ALL)


def _deleted_before_the_label(gmail: Gmail) -> None:
    gmail.server.expunge(ALL_MAIL, [1])
    gmail.move(RECEIPTS, 1, 2, source=ALL)


def _deleted_before_the_label_comes_off(gmail: Gmail) -> None:
    done = gmail.move(RECEIPTS, source=ALL)
    gmail.server.expunge(ALL_MAIL, [1])
    undo(gmail.writer, gmail.cache, done.undo)


def _trashed_from_all_mail_and_back(gmail: Gmail) -> None:
    undo(gmail.writer, gmail.cache, gmail.move(TRASH, source=ALL).undo)


def _moved_into_a_label_named_with_a_space_and_back(gmail: Gmail) -> None:
    undo(gmail.writer, gmail.cache, gmail.move(FOLLOW_UP).undo)


def _refused_for_a_label_that_cant_be_sent(gmail: Gmail) -> None:
    gmail.move(BROKEN)


def _moved_to_a_label_it_has_already_and_back(gmail: Gmail) -> None:
    gmail.relabel(1, ["\\Inbox", "Receipts"])
    gmail.sync()
    undo(gmail.writer, gmail.cache, gmail.move().undo)


def _moved_into_starred_starred_already_and_back(gmail: Gmail) -> None:
    gmail.server.set_flags(ALL_MAIL, 1, ["\\Flagged"])
    gmail.sync()
    undo(gmail.writer, gmail.cache, gmail.move(STARRED).undo)


def _moved_to_a_label_webmail_took_off_and_back(gmail: Gmail) -> None:
    gmail.relabel(1, ["\\Inbox", "Receipts"])
    gmail.sync()
    gmail.relabel(1, ["\\Inbox"])
    undo(gmail.writer, gmail.cache, gmail.move().undo)


def _fetch_fails(gmail: Gmail) -> None:
    """Have the next fetch fail, where one follows a store: under CONDSTORE, on a server that
    names nothing. Armed elsewhere, nothing would take it but the sync after the scenario."""
    if "CONDSTORE" in gmail.server.capabilities:
        gmail.server.silent_fetch = False
        gmail.server.fail("fetch_flags", error=ImapCommandError)


def _moved_with_its_fetch_failing(gmail: Gmail) -> None:
    _fetch_fails(gmail)
    gmail.move()


def _moved_and_undone_with_its_fetch_failing(gmail: Gmail) -> None:
    done = gmail.move()
    _fetch_fails(gmail)
    undo(gmail.writer, gmail.cache, done.undo)


SCENARIOS: dict[str, Callable[[Gmail], None]] = {
    "moved": _moved,
    "moved and undone": _moved_and_undone,
    "moved where it was already": _moved_where_it_was_already,
    "one store idle": _moved_with_one_store_idle,
    "deleted before the move": _deleted_before_the_move,
    "deleted between the stores": _deleted_between_the_stores,
    "deleted before the undo": _deleted_before_the_undo,
    "into Starred and back": _moved_into_starred_and_back,
    "labeled from All Mail": _labeled_from_all_mail,
    "labeled from All Mail and undone": _labeled_from_all_mail_and_undone,
    "starred from All Mail and undone": _starred_from_all_mail_and_undone,
    "labeled from All Mail where it was already": _labeled_from_all_mail_where_it_was_already,
    "deleted before the label": _deleted_before_the_label,
    "deleted before the label comes off": _deleted_before_the_label_comes_off,
    "trashed from All Mail and back": _trashed_from_all_mail_and_back,
    "into a label named with a space and back": _moved_into_a_label_named_with_a_space_and_back,
    "refused for a label that can't be sent": _refused_for_a_label_that_cant_be_sent,
    "to a label it has already and back": _moved_to_a_label_it_has_already_and_back,
    "into Starred, starred already, and back": _moved_into_starred_starred_already_and_back,
    "to a label webmail took off, and back": _moved_to_a_label_webmail_took_off_and_back,
    "its fetch failing": _moved_with_its_fetch_failing,
    "undone, its fetch failing": _moved_and_undone_with_its_fetch_failing,
}


@pytest.mark.parametrize(
    ("condstore", "silent_fetch"),
    [(True, True), (False, True), (True, False)],
    ids=["CONDSTORE", "no CONDSTORE", "CONDSTORE, no reply"],
)
@pytest.mark.parametrize("scenario", sorted(SCENARIOS))
def test_no_answer_makes_a_vault_copy_read_as_only_copy(
    tmp_path: Path, scenario: str, condstore: bool, silent_fetch: bool
) -> None:
    """Whatever the stores answer, whole or partial, or none at all as from Gmail, whatever the
    fetch after them shows (#311), and whatever undo then does, the message is still on the
    server, in All Mail or in Trash, so its vault copy never reads as only copy: not after the
    write, and not after the sweep that follows it (D9, invariant 3)."""
    without = frozenset() if condstore else frozenset({"CONDSTORE"})
    with gmail_account(tmp_path, without=without) as gmail:
        gmail.server.silent_fetch = silent_fetch
        with contextlib.suppress(WriteRefused):
            SCENARIOS[scenario](gmail)
        assert Place.ONLY_COPY not in {state.place for state in gmail.places()}
        sync(gmail.server, gmail.cache)
        assert gmail.sweep() == (1, 0)
        assert Place.ONLY_COPY not in {state.place for state in gmail.places()}
