"""Gmail label moves and their undo: what their stores answer, and what is written down (#176).

On Gmail, ``m`` between two label views is up to four stores on All Mail's UIDs (D2). Under
CONDSTORE each store's reply names, with a MODSEQ, the messages it changed, and a store with
nothing to change on a message names none (RFC 7162, section 3.1.11), which the fake server
does too. ``writes._confirmed`` reads each reply; these tests hold the move and its undo to that
rule, case by case, and check that no answer, whole or partial, makes a vault copy read as only
copy while the server has the mail (D9, invariant 3).

Every message comes from ``tests.messages``; none is real mail.
"""

import contextlib
import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pytest

from mail_archive.core.db import CACHE, connect
from mail_archive.core.listing import SERVER
from mail_archive.core.models import FlagRow
from mail_archive.core.state import Detail, MessageState, Place, attach_vault, vault_row_states
from mail_archive.core.sync import sync_account
from mail_archive.core.vault import Vault, open_vault, parse_file_name
from mail_archive.core.writes import (
    Moved,
    MoveFolder,
    ServerCopy,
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

    def move(self, target: MoveFolder = RECEIPTS, *uids: int, source: MoveFolder = INBOX) -> Moved:
        """Move messages out of a view, as ``m`` does from it; out of INBOX by default."""
        return move_messages(self.writer, self.cache, self.copies(*uids), target, source=source)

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


@pytest.mark.parametrize("since", ["deleted", "moved already"])
def test_a_label_move_no_store_names_the_message_for_writes_nothing_down(
    gmail: Gmail, since: str
) -> None:
    """Since the sync, another client deleted the message, or moved it to Receipts itself. A
    store names the messages it changed, and one with nothing to change on a message names
    none, so the two replies read alike: neither store named it. Either way the list is out of
    date, so the move is refused, says so, and writes nothing: the row keeps the labels it had,
    and the sweep isn't dirtied."""
    if since == "deleted":
        gmail.server.expunge(ALL_MAIL, [1])  # As Gmail does: to Trash.
    else:
        gmail.relabel(1, ["Receipts"])
    with pytest.raises(WriteRefused, match="changed nothing.*sync, then try again"):
        gmail.move()
    assert gmail.server.calls.count("UID STORE") == 2  # Both were sent, and both answers read.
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
    ],
    ids=["into Starred", "out of Starred"],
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
    marked read before that sync, as opening it does (D21). The server changed since the cache
    last read it, so the mark-read's SELECT finds the cache behind, and its MODSEQ doesn't
    become the cache's: if it did, the next sync would take the quick return, every later
    CHANGEDSINCE would start after the move, and the flag, the Starred list and the vault
    file's F would never follow the server's (D2)."""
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


# --- Undo it refuses ----------------------------------------------------------------------------


@pytest.mark.parametrize("since", ["deleted", "moved back"])
def test_an_undo_none_of_whose_stores_name_the_message_is_refused(gmail: Gmail, since: str) -> None:
    """Since the move, another client deleted the message, or moved it back to INBOX itself, so
    neither of the undo's stores names it. The undo is refused and says why, the row stays as
    the move left it, and the step is left as it was, on the stack it was read from."""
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


SCENARIOS: dict[str, Callable[[Gmail], None]] = {
    "moved": _moved,
    "moved and undone": _moved_and_undone,
    "moved where it was already": _moved_where_it_was_already,
    "one store idle": _moved_with_one_store_idle,
    "deleted before the move": _deleted_before_the_move,
    "deleted between the stores": _deleted_between_the_stores,
    "deleted before the undo": _deleted_before_the_undo,
    "into Starred and back": _moved_into_starred_and_back,
}


@pytest.mark.parametrize("condstore", [True, False], ids=["CONDSTORE", "no CONDSTORE"])
@pytest.mark.parametrize("scenario", sorted(SCENARIOS))
def test_no_answer_makes_a_vault_copy_read_as_only_copy(
    tmp_path: Path, scenario: str, condstore: bool
) -> None:
    """Whatever the stores answer, whole or partial, and whatever undo then does, the message is
    still on the server, in All Mail or in Trash, so its vault copy never reads as only copy:
    not after the write, and not after the sweep that follows it (D9, invariant 3)."""
    without = frozenset() if condstore else frozenset({"CONDSTORE"})
    with gmail_account(tmp_path, without=without) as gmail:
        with contextlib.suppress(WriteRefused):
            SCENARIOS[scenario](gmail)
        assert Place.ONLY_COPY not in {state.place for state in gmail.places()}
        sync(gmail.server, gmail.cache)
        assert gmail.sweep() == (1, 0)
        assert Place.ONLY_COPY not in {state.place for state in gmail.places()}
