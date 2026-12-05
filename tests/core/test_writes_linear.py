"""Large writes in time that grows with their size, not with its square (#231).

A move, a plain delete and a Gmail label move each look every message's UID up in what the
server answered, or in what the move wrote down. Made once, the set or mapping each looks in
answers every lookup in the same short time however many messages there are; made again for
each message, or scanned, it made each lookup take time growing with their number, and so the
whole write with its square. Nothing sends that many messages yet, but #14's engine and #15's
bulk operations will send whole selections through these paths.

Each check times one write at a size where the old lookups took many seconds, against a bound
far from both: on a Mac the old code took more than ten times the bound, and the fix less than
a tenth of it, as each bound's docstring says, so that neither a loaded runner nor a regression
can cross it. The time is the thread's own CPU time, which other work on a busy machine doesn't
add to.

The move runs on the real adapter, over the scripted server's wire (``tests/scripted_imap.py``).
The plain delete and the label move run on a session that answers every write at once, with a
header cache that holds none of the rows, so what is timed is their own bookkeeping: what a
real server and the rows' writes would add grows with the number of messages alone, and is
left to ``tests/core/test_writes.py``, ``tests/core/test_writes_gmail.py`` and the contract
suite, which check what each write sends and writes down.

Every message here is a list row made up on the spot; none is real mail.
"""

import socket
import sqlite3
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import closing
from pathlib import Path

import pytest

from mail_archive.core import writes
from mail_archive.core.db import CACHE, connect
from mail_archive.core.imap_adapter import GuardedIMAPClient, WritableImapSession
from mail_archive.core.models import CopiedUids, MoveResult, SelectInfo, StoreResult
from mail_archive.core.vault import open_vault
from mail_archive.core.writes import (
    Moved,
    MoveFolder,
    ServerCopy,
    move_messages,
    plain_delete,
)
from tests.scripted_imap import AFTER_LOGIN, PASSWORD, ScriptedServer

ACCOUNT = "work"
UIDVALIDITY = 7

#: Where the rows' ids start: apart from the UIDs, so a lookup of one by the other shows.
ROWS = 1_000_000

#: Where the UIDs a move gives its messages in the folder it moves them to start.
NEW_UIDS = 5_000_000

#: Where the deleted-mail bin's row ids start, likewise.
BIN_ROWS = 9_000_000

TRASH = MoveFolder("Trash", special_use="\\Trash")
ALL_MAIL = "[Gmail]/All Mail"
INBOX_VIEW = MoveFolder("INBOX", label="\\Inbox")
RECEIPTS = MoveFolder("Receipts", label="Receipts")

#: How many consecutive UIDs the move names: one range, which ``_uid_batches()`` keeps whole,
#: so one batch, and one ``COPYUID`` that names them all.
MOVED = 50_000

#: The bound on that move's CPU time. Before #231 it took 11.6 s on a Mac, with ``UID MOVE``
#: and with the ``UID COPY`` fallback alike, ``_copy()`` making a set of the batch's 50,000
#: UIDs for each UID the ``COPYUID`` named; with the set made once, 0.01 s.
MOVE_BOUND = 0.5

#: How many messages the plain delete names.
DELETED = 80_000

#: The bound on that delete's CPU time. Before #231 it took 105 s on a Mac: a set of every UID
#: that moved, made for each message, and two scans of every message for each reversal's old
#: UID, 38 s and 95 s each alone; with the set and a mapping of rows to UIDs made once, 0.39 s.
DELETE_BOUND = 7.0

#: How many messages the Gmail label move names.
LABELED = 160_000

#: The bound on that move's CPU time. Before #231 it took 221 s on a Mac, working out what
#: each of its two stores took, a new set of every UID the store named, once for each message;
#: worked out once for the move, 0.61 s.
LABEL_BOUND = 11.0

#: A read-write SELECT's reply, which the scripted server's own script doesn't cover.
SELECTED = (
    b"* 0 EXISTS\r\n"
    b"* OK [UIDVALIDITY 7] UIDs valid\r\n"
    b"* OK [UIDNEXT 1] Predicted next UID\r\n"
    b"* OK [HIGHESTMODSEQ 40] Highest\r\n"
    b"%s OK [READ-WRITE] Select completed\r\n"
)


class Answering:
    """A writable session that answers every write at once, as a server that took every UID
    would: a move's ``COPYUID`` maps each UID to one from :data:`NEW_UIDS` on, and a store
    names each UID with a MODSEQ, except those ``unnamed`` leaves out of its stores that take
    something away. It holds no mail, so a check can name as many messages as it likes.

    Only what the writes here call is offered.
    """

    def __init__(self, *extra: str, unnamed: frozenset[int] = frozenset()) -> None:
        """Make a session.

        Args:
            *extra: Capabilities beyond MOVE, UIDPLUS and CONDSTORE, such as ``X-GM-EXT-1``.
            unnamed: UIDs a store that takes something away leaves out of its reply.
        """
        self._capabilities = frozenset({"IMAP4REV1", "MOVE", "UIDPLUS", "CONDSTORE", *extra})
        self._unnamed = unnamed

    def capabilities(self) -> frozenset[str]:
        """What the server announced."""
        return self._capabilities

    def why_no_move(self) -> str | None:
        """Nothing stops a move."""
        return None

    def select(self, folder: str) -> SelectInfo:
        """Open a folder read-write, under :data:`UIDVALIDITY`."""
        return SelectInfo(
            exists=0, uidvalidity=UIDVALIDITY, uidnext=None, highest_modseq=40, read_only=False
        )

    def move(self, uids: Iterable[int], folder: str) -> MoveResult:
        """Move every UID."""
        wanted = tuple(uids)
        return MoveResult("move", wanted, CopiedUids(9, {uid: NEW_UIDS + uid for uid in wanted}))

    def store_labels(self, uids: Iterable[int], labels: Iterable[str], *, add: bool) -> StoreResult:
        """Store Gmail labels on every UID."""
        return self._stored(uids, add=add)

    def store_flags(self, uids: Iterable[int], flags: Iterable[str], *, add: bool) -> StoreResult:
        """Store flags on every UID."""
        return self._stored(uids, add=add)

    def _stored(self, uids: Iterable[int], *, add: bool) -> StoreResult:
        """Name each UID a store took with a MODSEQ."""
        left_out = frozenset() if add else self._unnamed
        return StoreResult({uid: 41 for uid in uids if uid not in left_out})


def made_copies(count: int, folder: str, special_use: str | None = None) -> list[ServerCopy]:
    """List rows for ``count`` messages of one folder, UIDs 1 on, whose rows the header cache
    doesn't hold, so the writes to them find nothing to change."""
    return [
        ServerCopy(
            row=ROWS + uid,
            account=ACCOUNT,
            folder=folder,
            delimiter="/",
            special_use=special_use,
            uidvalidity=UIDVALIDITY,
            uid=uid,
            flags=frozenset(),
            labels=None,
            message_id=None,
            identity=None,
            gm_msgid=None,
            size=None,
            internal_date=None,
            subject=None,
            from_name=None,
            from_address=None,
        )
        for uid in range(1, count + 1)
    ]


def tagged(text: bytes) -> Callable[[str, bytes], bytes]:
    """A scripted reply that is only a tagged OK carrying a response code."""

    def answer(tag: str, command: bytes) -> bytes:
        return b"%s OK %s\r\n" % (tag.encode(), text)

    return answer


@pytest.fixture
def cache(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    """A header cache that holds no rows."""
    with closing(connect(tmp_path / "cache.db", CACHE)) as connection:
        yield connection


@pytest.mark.parametrize("command", ["MOVE", "COPY"], ids=["uid-move", "uid-copy-fallback"])
def test_a_copyuid_naming_50000_consecutive_uids_is_read_in_linear_time(
    monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    """A move of :data:`MOVED` consecutive UIDs sends them as one range, one command a step,
    and ``_copy()`` reads the ``COPYUID`` that names them all within :data:`MOVE_BOUND`, with
    ``UID MOVE`` and with the ``UID COPY`` fallback alike, keeping where each went."""
    server = ScriptedServer()
    if command == "COPY":
        server.after_login = AFTER_LOGIN.replace(" MOVE", "")
    server.replies["SELECT"] = lambda tag, sent: SELECTED % tag.encode()
    server.replies[f"UID {command}"] = tagged(
        b"[COPYUID 9 1:%d %d:%d] Done" % (MOVED, NEW_UIDS + 1, NEW_UIDS + MOVED)
    )
    monkeypatch.setattr(socket, "create_connection", server.accept)
    client = GuardedIMAPClient("imap.example.test", 143, ssl=False, writable=True)
    client.login("ines", PASSWORD)
    with WritableImapSession(client) as writer:
        writer.select("INBOX")
        started = time.thread_time()
        result = writer.move(range(1, MOVED + 1), "Trash")
        spent = time.thread_time() - started
    assert result.copied is not None
    assert result.copied.uids == {uid: NEW_UIDS + uid for uid in range(1, MOVED + 1)}
    sent = bytes(server.received)
    assert b'UID %s 1:%d "Trash"\r\n' % (command.encode(), MOVED) in sent
    if command == "MOVE":
        assert server.commands == ["LOGIN", "ENABLE", "SELECT", "UID MOVE", "LOGOUT"]
    else:
        assert server.commands == [
            "LOGIN",
            "ENABLE",
            "SELECT",
            "UID COPY",
            "UID STORE",
            "UID EXPUNGE",
            "LOGOUT",
        ]
        assert b"UID STORE 1:%d +FLAGS.SILENT (\\Deleted)\r\n" % MOVED in sent
        assert b"UID EXPUNGE 1:%d\r\n" % MOVED in sent
    assert spent < MOVE_BOUND, f"{MOVED:,} UIDs took {spent:.2f} s against {MOVE_BOUND} s"


def test_a_plain_delete_of_80000_messages_writes_down_what_moved_in_linear_time(
    tmp_path: Path, cache: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plain delete of :data:`DELETED` messages works out what moved, and each reversal's
    message by the UID it had before the move, within :data:`DELETE_BOUND`, the move's own
    bookkeeping included. The deleted-mail bin's rows are stood in for: written one by one,
    they take about as long as all the rest, which would halve the margin, and
    ``tests/core/test_writes.py`` checks what they hold."""
    given = made_copies(DELETED, "INBOX")
    recorded: dict[int, int] = {}

    def record_deletes(
        vault_db: sqlite3.Connection,
        copies: Sequence[ServerCopy],
        trash: MoveFolder,
        moved: Moved,
        kept: Mapping[int, int],
        when: int,
    ) -> dict[int, int]:
        recorded.update({copy.uid: BIN_ROWS + copy.uid for copy in copies})
        return recorded

    monkeypatch.setattr(writes, "_record_deletes", record_deletes)
    vault = open_vault(tmp_path / "vault", create=True)
    with closing(vault.open_db()) as vault_db:
        started = time.thread_time()
        done = plain_delete(Answering(), cache, vault, vault_db, given, TRASH)
        spent = time.thread_time() - started
    assert done.uids == tuple(range(1, DELETED + 1))
    assert len(recorded) == DELETED
    assert [
        (reversal.uid, reversal.cache_row, reversal.deleted_row) for reversal in done.undo.reversals
    ] == [(NEW_UIDS + uid, ROWS + uid, BIN_ROWS + uid) for uid in range(1, DELETED + 1)]
    assert spent < DELETE_BOUND, f"{DELETED:,} messages took {spent:.2f} s against {DELETE_BOUND} s"


def test_a_gmail_label_move_of_160000_messages_works_out_its_undo_in_linear_time(
    cache: sqlite3.Connection,
) -> None:
    """A Gmail label move of :data:`LABELED` messages out of a view works out each message's
    undo within :data:`LABEL_BOUND`, by what each of its two stores took: every message that
    both stores named gets both put back, and one the store taking the view's label away left
    out, as when it had lost the label already, only the other."""
    unnamed = frozenset(range(1_000, LABELED + 1, 1_000))
    given = made_copies(LABELED, ALL_MAIL, special_use="\\All")
    session = Answering("X-GM-EXT-1", unnamed=unnamed)
    started = time.thread_time()
    done = move_messages(session, cache, given, RECEIPTS, source=INBOX_VIEW)
    spent = time.thread_time() - started
    assert done.how == "labels"
    assert done.uids == tuple(range(1, LABELED + 1))
    reversals = done.undo.reversals
    assert [reversal.uid for reversal in reversals] == list(done.uids)
    assert all(reversal.remove_labels == {"Receipts"} for reversal in reversals)
    assert [reversal.uid for reversal in reversals if not reversal.add_labels] == sorted(unnamed)
    assert all(reversal.add_labels <= {"\\Inbox"} for reversal in reversals)
    assert spent < LABEL_BOUND, f"{LABELED:,} messages took {spent:.2f} s against {LABEL_BOUND} s"
