"""Conversations (#10): the JWZ algorithm, as table tests, and the threads sync keeps in the header
cache, vault copies' threads by their own files included (#103).

The tables cover what the ticket names: missing parents, reference cycles, duplicate Message-IDs
and messages arriving out of order, beside replies, pruning and the subject fallback. A thread
is written as a nested tuple, ``(key, children...)``, with None for the stand-in that holds
replies whose parent never arrived.
"""

import dataclasses
import hashlib
import itertools
import logging
import random
import sqlite3
from collections.abc import Collection, Iterable, Iterator, Sequence
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from mail_archive.core import conversations
from mail_archive.core.conversations import (
    MAX_REFERENCES,
    VAULT_THREAD,
    Message,
    Node,
    Thread,
    Threaded,
    ThreadKey,
    base_subject,
    parent_ids,
    rethread,
    thread,
    thread_of,
    update,
    update_indexed,
)
from mail_archive.core.db import CACHE, connect, load_migrations, migrate
from mail_archive.core.identity import message_identity
from mail_archive.core.imap import first_message_id
from mail_archive.core.models import HeaderRow, IdentityRow
from mail_archive.core.search import BodyKey, index_body, index_vault, read_document
from mail_archive.core.state import attach_vault
from mail_archive.core.sync import HEADER_RETRY_INTERVAL, sync_account
from mail_archive.core.vault import message_id_of, open_vault
from mail_archive.demo.fake_server import FakeImapServer, FakeImapSession
from mail_archive.demo.generator import AccountShape, GeneratedMessage, generate
from tests.archiving import archive, generated_server
from tests.messages import crlf

ACCOUNT = "work"
WHEN = datetime(2026, 9, 21, 8, 0, tzinfo=UTC)


# --- The algorithm ------------------------------------------------------------------------------


def shape(node: Node) -> tuple[object, ...]:
    """Write a thread's tree as nested tuples of keys, None for a stand-in."""
    key = node.message.key if node.message is not None else None
    return (key, *(shape(child) for child in node.children))


def shapes(threads: Sequence[Thread]) -> list[tuple[object, ...]]:
    """Write each thread's tree."""
    return [shape(each.root) for each in threads]


def m(key: str, *references: str, date: int | None = None, subject: str | None = None) -> Message:
    """A message whose Message-ID is its key, with references by key."""
    return Message(
        key,
        f"<{key}>",
        tuple(f"<{reference}>" for reference in references),
        subject,
        date if date is not None else ord(key[0]),
    )


@pytest.mark.parametrize(
    ("messages", "expected"),
    [
        pytest.param([m("a")], [("a",)], id="one message"),
        pytest.param([m("a"), m("b", "a"), m("c", "a", "b")], [("a", ("b", ("c",)))], id="a chain"),
        pytest.param(
            [m("a"), m("c", "a", date=300), m("b", "a", date=200)],
            [("a", ("b",), ("c",))],
            id="siblings by date",
        ),
        pytest.param(
            [m("b", "a"), m("c", "a"), m("d")],
            [(None, ("b",), ("c",)), ("d",)],
            id="missing parent: a stand-in holds its replies",
        ),
        pytest.param(
            [m("b", "a")], [("b",)], id="missing parent of one reply: the reply is the root"
        ),
        pytest.param(
            [m("c", "a", "b")],
            [("c",)],
            id="missing parent and grandparent: their places are pruned",
        ),
        pytest.param(
            [m("x", "a", "b"), m("y", "a", "c")],
            [(None, ("x",), ("y",))],
            id="missing root, different missing parents: one stand-in, at the top",
        ),
        pytest.param(
            [m("p", "1", "2", "3"), m("q", "1", "3")],
            [(None, ("p",), ("q",))],
            id="References that disagree, as the description's example",
        ),
        pytest.param(
            [m("a"), m("c", "a", "b"), m("b", "a")],
            [("a", ("b", ("c",)))],
            id="a parent that arrives after its reply takes its place",
        ),
        pytest.param(
            [m("x", "y"), m("y", "x")],
            [("y", ("x",))],
            id="cycle of two: each the other's parent",
        ),
        pytest.param(
            [m("a", "c"), m("b", "a"), m("c", "b")],
            [("c", ("a", ("b",)))],
            id="cycle of three",
        ),
        pytest.param([m("a", "a")], [("a",)], id="cycle: a message that names itself"),
        pytest.param(
            [m("a"), m("b", "a", "b", "a")],
            [("a", ("b",))],
            id="cycle in References: a message named twice",
        ),
        pytest.param(
            [m("a"), m("b", "a"), m("c", "b"), m("a2", "c")],
            [("a", ("b", ("c", ("a2",))))],
            id="a reply to a reply",
        ),
    ],
)
def test_jwz_threads_messages(messages: list[Message], expected: list[tuple[object, ...]]) -> None:
    """Each table's messages make the threads written beside them."""
    assert shapes(thread(messages)) == expected


def test_duplicate_message_ids_keep_both_messages() -> None:
    """A message whose Message-ID another holds gets a place of its own (RFC 5256), by its own
    References, and a reply to the ID goes to the older one."""
    first = Message("first", "<a>", (), date=1)
    copy = Message("copy", "<a>", ("<p>",), date=2)
    parent = Message("p", "<p>", (), date=0)
    reply = Message("reply", "<r>", ("<a>",), date=3)
    other = Message("other", "<a>", (), date=4)

    found = shapes(thread([reply, copy, other, first, parent]))

    assert found == [("p", ("copy",)), ("first", ("reply",)), ("other",)]


def test_messages_without_a_message_id_thread_by_their_references() -> None:
    """A message without a Message-ID can't be replied to, but its References place it."""
    messages = [
        Message("a", "<a>", (), date=1),
        Message("loose", None, ("<a>",), date=2),
        Message("alone", None, (), date=3),
    ]

    assert shapes(thread(messages)) == [("a", ("loose",)), ("alone",)]


def test_messages_arriving_out_of_order_thread_the_same() -> None:
    """Whatever order a conversation's messages arrive in, as they reach folders one by one,
    the threads are the same; and a reply dated before its parent, as a wrong clock dates it,
    still goes under it."""
    messages = [
        m("a", date=10),
        m("b", "a", date=20),
        m("c", "a", "b", date=30),
        m("d", "a", date=25),
        m("e", "z", date=40),
        m("f", "z", date=50),
    ]
    expected = shapes(thread(messages))
    assert expected == [("a", ("b", ("c",)), ("d",)), (None, ("e",), ("f",))]
    for order in itertools.permutations(messages):
        assert shapes(thread(order)) == expected

    early = [m("parent", date=100), m("reply", "parent", date=50)]
    assert shapes(thread(early)) == [("parent", ("reply",))]


def test_every_message_is_in_exactly_one_thread_whatever_the_references() -> None:
    """Random References over a few IDs, with cycles, duplicates, gaps and messages without an
    ID: threading ends, and every message is in exactly one thread, once."""
    pool = [f"<id{n}>" for n in range(12)]
    for seed in range(200):
        r = random.Random(seed)  # noqa: S311 - test data
        messages = []
        for number in range(r.randint(1, 14)):
            own = r.choice([*pool, None])
            references = tuple(r.choice(pool) for _ in range(r.randint(0, 6)))
            messages.append(Message(f"m{number}", own, references, date=r.randint(0, 5)))
        found = thread(messages)
        keys = [message.key for each in found for message in each.messages]
        assert sorted(keys) == sorted(message.key for message in messages), seed
        nodes = [id(node) for each in found for node in each.root.walk()]
        assert len(nodes) == len(set(nodes)), seed


def test_a_deep_conversation_threads_without_recursion() -> None:
    """Thousands of replies, each to the one before, thread without Python's recursion limit."""
    messages = [Message("m0", "<m0>", (), date=0)]
    for number in range(1, 5_000):
        messages.append(Message(f"m{number}", f"<m{number}>", (f"<m{number - 1}>",), date=number))

    (found,) = thread(messages)

    assert [message.key for message in found.messages] == [message.key for message in messages]
    assert found.started == 0


def test_a_thread_knows_every_id_its_messages_name() -> None:
    """A thread's IDs are its messages' own and every one they refer to, for the next sync."""
    (found,) = thread([m("b", "a"), m("c", "a", "b")])

    assert found.ids == {"<a>", "<b>", "<c>"}


@pytest.mark.parametrize(
    ("messages", "expected"),
    [
        pytest.param(
            [m("a", subject="Plans"), m("b", subject="Re: Plans")],
            [("a", ("b",))],
            id="a reply without References goes under its original",
        ),
        pytest.param(
            [m("b", subject="RE[2]: re: Plans"), m("a", subject="plans")],
            [("a", ("b",))],
            id="reply prefixes, in any case and repeated, are set aside",
        ),
        pytest.param(
            [m("a", subject="Re: Plans"), m("b", subject="Re: Plans")],
            [(None, ("a",), ("b",))],
            id="two replies are siblings under a stand-in",
        ),
        pytest.param(
            [
                m("x", "gone", subject="Plans"),
                m("y", "gone", subject="Plans"),
                m("z", subject="Re: plans"),
            ],
            [(None, ("x",), ("y",), ("z",))],
            id="a stand-in takes another root with its subject",
        ),
        pytest.param(
            [m("a", subject=""), m("b", subject="")],
            [("a",), ("b",)],
            id="no subject joins nothing",
        ),
    ],
)
def test_the_subject_fallback_joins_roots_by_subject(
    messages: list[Message], expected: list[tuple[object, ...]]
) -> None:
    """With the subject fallback on, roots with the same subject join, as step 5 says."""
    assert shapes(thread(messages, subjects=True)) == expected


def test_the_subject_fallback_is_off_by_default() -> None:
    """Mail without References stays apart by default, whatever its subject (#10)."""
    messages = [m("a", subject="Plans"), m("b", subject="Re: Plans")]

    assert shapes(thread(messages)) == [("a",), ("b",)]
    assert base_subject("Re: Re[4]:  Lunch  Friday") == ("lunch friday", True)
    assert base_subject(None) == ("", False)


@pytest.mark.parametrize(
    ("references", "in_reply_to", "expected"),
    [
        pytest.param(None, None, (), id="none"),
        pytest.param("<a@x> <b@x>", None, ("<a@x>", "<b@x>"), id="references"),
        pytest.param("<a@x>\r\n\t<b@\r\n x>", None, ("<a@x>", "<b@x>"), id="folded"),
        pytest.param("<a@x>", "<b@x>", ("<a@x>", "<b@x>"), id="in-reply-to added"),
        pytest.param("<a@x> <b@x>", "<b@x>", ("<a@x>", "<b@x>"), id="in-reply-to already last"),
        pytest.param(
            None,
            "Dana's message of Tue, 1 Sep 2026 <b@x> <c@x>",
            ("<b@x>",),
            id="in-reply-to: the first ID, among other text",
        ),
        pytest.param(None, "thirty-five ham and cheese sandwiches", (), id="in-reply-to: no ID"),
        pytest.param("<> <a@x> <a@x>", "<>", ("<a@x>",), id="empty and repeated IDs"),
    ],
)
def test_parent_ids_read_references_then_in_reply_to(
    references: str | None, in_reply_to: str | None, expected: tuple[str, ...]
) -> None:
    """A message's ancestors: its References, then the first ID in its In-Reply-To."""
    assert parent_ids(references, in_reply_to) == expected


def test_parent_ids_keep_the_first_and_the_nearest_of_a_long_references() -> None:
    """Past the cap, the root and the nearest ancestors are kept, so a crafted References costs
    no more than the cap."""
    references = " ".join(f"<r{n}@x>" for n in range(MAX_REFERENCES * 3))

    found = parent_ids(references, None)

    assert len(found) == MAX_REFERENCES
    assert found[0] == "<r0@x>"
    assert found[-1] == f"<r{MAX_REFERENCES * 3 - 1}@x>"


# --- Threads in the header cache ----------------------------------------------------------------


@pytest.fixture
def cache(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    """A new header cache.

    Yields:
        The connection.
    """
    connection = connect(tmp_path / "cache.db", CACHE)
    try:
        yield connection
    finally:
        connection.close()


def note(
    name: str,
    *,
    references: Sequence[str] = (),
    in_reply_to: str | None = None,
    subject: str = "Plans for Friday",
    message_id: bool = True,
) -> bytes:
    """A short message whose Message-ID is ``<name@example.com>``, with References by name."""
    lines = [
        "Date: Mon, 21 Sep 2026 08:00:00 +0000",
        "From: Ines Moreau <ines@example.com>",
        "To: Tobias Klein <tobias@example.org>",
        f"Subject: {subject}",
    ]
    if message_id:
        lines.append(f"Message-ID: <{name}@example.com>")
    if references:
        lines.append("References: " + " ".join(f"<{ref}@example.com>" for ref in references))
    if in_reply_to is not None:
        lines.append(f"In-Reply-To: <{in_reply_to}@example.com>")
    lines += ["MIME-Version: 1.0", "Content-Type: text/plain; charset=utf-8", "", f"{name}.", ""]
    return crlf("\n".join(lines))


def plain_server() -> FakeImapServer:
    """A plain IMAP server with INBOX, Archive and Sent."""
    server = FakeImapServer()
    server.add_folder("Archive")
    server.add_folder("Sent", special_use="\\Sent")
    return server


def deliver(
    server: FakeImapServer, folder: str, raw: bytes, minutes: int, **options: object
) -> int:
    """Deliver a message, received some minutes after :data:`WHEN`."""
    when = WHEN + timedelta(minutes=minutes)
    return server.add_message(folder, raw, internal_date=when, **options)  # type: ignore[arg-type]


class Unreadable:
    """A fake session that can't read the header rows of some messages, as the adapter leaves
    out a reply it can't parse, so that sync gives each a minimal row from the minimal fetch;
    nor, on Gmail, the X-GM-THRID of some, as the adapter leaves one out that it can't read."""

    def __init__(
        self,
        session: FakeImapSession,
        message_ids: Collection[str],
        *,
        threadless: Collection[str] = (),
    ) -> None:
        """Wrap a session.

        Args:
            session: The fake session.
            message_ids: The Message-IDs, as written, of the messages whose header rows can't
                be read.
            threadless: The Message-IDs, as written, of the messages whose X-GM-THRID the
                minimal fetch can't read.
        """
        self._session = session
        self._unreadable = set(message_ids)
        self._threadless = set(threadless)

    def __getattr__(self, name: str) -> object:
        """Pass any other call to the fake session.

        Args:
            name: The attribute.

        Returns:
            The fake session's attribute.
        """
        return getattr(self._session, name)

    def fetch_headers(self, uids: Iterable[int]) -> list[HeaderRow]:
        """Fetch header rows, leaving out those that can't be read.

        Args:
            uids: The UIDs.

        Returns:
            The rows.
        """
        rows = self._session.fetch_headers(uids)
        return [row for row in rows if row.message_id not in self._unreadable]

    def fetch_identities(self, uids: Iterable[int]) -> list[IdentityRow]:
        """Fetch identity rows, leaving out the X-GM-THRIDs that can't be read.

        Args:
            uids: The UIDs.

        Returns:
            The rows.
        """
        return [
            dataclasses.replace(row, gm_thrid=None) if row.message_id in self._threadless else row
            for row in self._session.fetch_identities(uids)
        ]


def unreadable(*names: str) -> set[str]:
    """The Message-IDs of :func:`note`'s messages of some names."""
    return {f"<{name}@example.com>" for name in names}


def sync(
    server: FakeImapServer,
    cache: sqlite3.Connection,
    *,
    unreadable: Collection[str] = (),
    threadless: Collection[str] = (),
) -> None:
    """Sweep the account, as sync does, threading as it goes.

    Args:
        server: The fake server.
        cache: The header cache.
        unreadable: The Message-IDs, as written, of the messages whose header rows can't be
            read, which get minimal rows.
        threadless: The Message-IDs, as written, of the messages whose X-GM-THRID the minimal
            fetch can't read.
    """
    with server.connect() as session:
        reading = Unreadable(session, unreadable, threadless=threadless) if unreadable else session
        assert sync_account(reading, cache, ACCOUNT).swept  # type: ignore[arg-type]


def threads_by_message(cache: sqlite3.Connection) -> dict[str, int]:
    """Each present message's thread, by its Message-ID's name."""
    found = {}
    for message_id, thread_id in cache.execute(
        "SELECT message_id, thread FROM server_messages WHERE present = 1 ORDER BY id"
    ):
        name = message_id.removeprefix("<").split("@")[0]
        found[name] = thread_id
    return found


def partition(cache: sqlite3.Connection) -> set[frozenset[int]]:
    """The account's rows, grouped by thread."""
    groups: dict[int | None, set[int]] = {}
    for row_id, thread_id in cache.execute("SELECT id, thread FROM server_messages"):
        groups.setdefault(thread_id, set()).add(row_id)
    return {frozenset(group) for group in groups.values()}


def test_a_reply_filed_in_sent_joins_its_conversation_in_inbox(
    cache: sqlite3.Connection,
) -> None:
    """Threads span the account's folders: a reply in Sent, and the answer to it in INBOX, are
    one conversation with the message they answer (#10)."""
    server = plain_server()
    deliver(server, "INBOX", note("question"), 0)
    deliver(server, "Sent", note("answer", references=["question"]), 5)
    deliver(server, "INBOX", note("thanks", references=["question", "answer"]), 9)
    deliver(server, "INBOX", note("other", subject="Something else"), 3)

    sync(server, cache)

    found = threads_by_message(cache)
    assert found["question"] == found["answer"] == found["thanks"] is not None
    assert found["other"] != found["question"]
    assert thread_of(cache, 1) == ThreadKey(ACCOUNT, found["question"])


def test_gmail_threads_by_x_gm_thrid(cache: sqlite3.Connection) -> None:
    """On Gmail, a message's X-GM-THRID is its conversation, whatever its References say."""
    server = FakeImapServer(gmail=True)
    deliver(server, "INBOX", note("first"), 0, gm_thrid=7)
    deliver(server, "INBOX", note("later", subject="New subject"), 4, gm_thrid=7)
    deliver(server, "INBOX", note("apart", references=["first"]), 6, gm_thrid=9)

    sync(server, cache)

    found = threads_by_message(cache)
    assert found["first"] == found["later"] != found["apart"]
    gm_thrids = dict(cache.execute("SELECT id, gm_thrid FROM threads"))
    assert gm_thrids[found["first"]] == 7 and gm_thrids[found["apart"]] == 9


def test_thread_ids_stay_the_same_across_syncs(cache: sqlite3.Connection) -> None:
    """A sync with nothing new changes no thread; a reply takes its conversation's id; a
    message moved to another folder keeps its own."""
    server = plain_server()
    uid = deliver(server, "INBOX", note("start"), 0)
    deliver(server, "INBOX", note("aside", subject="Other plans"), 1)
    sync(server, cache)
    before = threads_by_message(cache)

    sync(server, cache)
    assert threads_by_message(cache) == before

    deliver(server, "INBOX", note("reply", references=["start"]), 10)
    server.add_message("Archive", note("start"), internal_date=WHEN)
    server.expunge("INBOX", [uid])
    sync(server, cache)

    after = threads_by_message(cache)
    assert after["start"] == after["reply"] == before["start"]
    assert after["aside"] == before["aside"]


def test_when_jwz_joins_two_threads_the_older_roots_id_is_kept(
    cache: sqlite3.Connection,
) -> None:
    """A message that names both of two conversations joins them, and the joined thread keeps
    the id of the one whose root is older, even when the newer one's root becomes the root."""
    server = plain_server()
    deliver(server, "INBOX", note("older"), 0)
    deliver(server, "INBOX", note("older-reply", references=["older"]), 2)
    deliver(server, "INBOX", note("newer"), 30)
    sync(server, cache)
    before = threads_by_message(cache)
    assert before["older"] != before["newer"]

    # Its References put "newer" first, so "newer" becomes the root of the joined thread.
    deliver(server, "INBOX", note("bridge", references=["newer", "older"]), 40)
    sync(server, cache)

    after = threads_by_message(cache)
    assert len(set(after.values())) == 1
    assert after["bridge"] == before["older"]
    (threads,) = cache.execute("SELECT count(*) FROM threads").fetchone()
    assert threads == 1


def test_the_id_of_a_thread_a_join_removes_is_never_given_again(
    cache: sqlite3.Connection,
) -> None:
    """A join that removes the newest thread leaves its id unused: the next conversation gets
    one of its own, since anything still holding the old id would then name another."""
    server = plain_server()
    deliver(server, "INBOX", note("older"), 0)
    sync(server, cache)
    deliver(server, "INBOX", note("newer"), 30)
    sync(server, cache)
    before = threads_by_message(cache)
    assert before["newer"] > before["older"]

    deliver(server, "INBOX", note("bridge", references=["newer", "older"]), 40)
    sync(server, cache)
    deliver(server, "INBOX", note("later", subject="Something else"), 50)
    sync(server, cache)

    after = threads_by_message(cache)
    assert after["newer"] == after["bridge"] == before["older"]
    assert after["later"] not in before.values()


def test_mail_that_arrives_before_its_parent_joins_it_when_it_comes(
    cache: sqlite3.Connection,
) -> None:
    """Replies synced before the message they answer, as when Sent syncs first, are one
    conversation already, and the message joins it when it arrives, keeping its id."""
    server = plain_server()
    deliver(server, "Sent", note("reply-one", references=["original"]), 10)
    deliver(server, "INBOX", note("reply-two", references=["original"]), 20)
    sync(server, cache)
    before = threads_by_message(cache)
    assert before["reply-one"] == before["reply-two"]

    deliver(server, "Archive", note("original"), 0)
    sync(server, cache)

    after = threads_by_message(cache)
    assert after["original"] == after["reply-one"] == after["reply-two"] == before["reply-one"]


def test_a_row_whose_headers_are_read_again_is_threaded_again(cache: sqlite3.Connection) -> None:
    """A row written again under its UID, as a message back in a folder is, or a minimal row
    whose headers the daily retry reads, loses its thread until the next update threads it
    again with what its headers say, and it gets its own thread back: in a conversation, and
    alone, when no other row holds the thread's id."""
    server = plain_server()
    deliver(server, "INBOX", note("start"), 0)
    deliver(server, "INBOX", note("reply", references=["start"]), 5)
    deliver(server, "INBOX", note("alone", subject="Something else"), 9)
    sync(server, cache)
    before = threads_by_message(cache)
    cache.execute(
        "UPDATE server_messages SET thread = NULL "
        "WHERE message_id LIKE '<reply@%' OR message_id LIKE '<alone@%'"
    )

    found = update(cache, ACCOUNT)

    assert found.rows == 2
    assert threads_by_message(cache) == before


def test_an_update_with_nothing_new_does_nothing(cache: sqlite3.Connection) -> None:
    """With every row threaded and no vault copy waiting, an update reads two indexes and
    writes nothing."""
    server = plain_server()
    deliver(server, "INBOX", note("start"), 0)
    sync(server, cache)

    assert update(cache, ACCOUNT) == conversations.Threaded()


def test_threading_that_fails_never_fails_the_sync(
    cache: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Should threading fail, the sync still completes; the rows wait, and the log says why by
    its kind alone, never quoting a message."""
    server = plain_server()
    deliver(server, "INBOX", note("secret-plans"), 0)

    def broken(cache: sqlite3.Connection, account: str) -> object:
        raise KeyError("<secret-plans@example.com>")

    monkeypatch.setattr(conversations, "update", broken)
    with caplog.at_level(logging.WARNING, logger="mail_archive"):
        sync(server, cache)

    assert "couldn't thread work's new mail into conversations (KeyError)" in caplog.text
    assert "secret" not in caplog.text
    (unthreaded,) = cache.execute(
        "SELECT count(*) FROM server_messages WHERE thread IS NULL"
    ).fetchone()
    assert unthreaded == 1


def server_for(messages: Sequence[GeneratedMessage]) -> FakeImapServer:
    """A plain IMAP server with every folder the generator's messages are in, and none yet."""
    server = FakeImapServer(delimiter=".")
    folders = sorted({message.folder for message in messages} - {"INBOX"})
    for folder in folders:
        special = {"Sent": "\\Sent", "Trash": "\\Trash", "Junk": "\\Junk"}.get(folder)
        if folder.split(".")[0] != folder:
            continue  # A child folder: its parent is made with it.
        server.add_folder(folder, special_use=special)
    for folder in folders:
        if "." in folder:
            server.add_folder(folder)
    return server


@pytest.fixture(params=[None, 7], ids=["update-in-one-transaction", "update-7-rows-a-transaction"])
def thread_batch(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Thread each sync's mail as it comes in one transaction, as these tests' syncs bring fewer
    rows than THREAD_BATCH, or in transactions of 7 rows and 7 copies each, as a sync of a big
    folder does (#241)."""
    if request.param is not None:
        monkeypatch.setattr(conversations, "THREAD_BATCH", request.param)


@pytest.mark.usefixtures("thread_batch")
@pytest.mark.parametrize("unreadable_share", [0, 0.25], ids=["header-rows", "minimal-rows-too"])
def test_threading_as_mail_arrives_gives_what_threading_it_all_at_once_does(
    cache: sqlite3.Connection, unreadable_share: float
) -> None:
    """The demo generator's mail, conversations across folders, duplicate Message-IDs and all,
    delivered in a shuffled order over several syncs: each sync threads only what it touches,
    and the threads are those that threading all of it at once finds, with the same ids. That
    holds too when some of the header rows can't be read, and those messages thread by their
    minimal rows' own headers (#136)."""
    messages = list(generate(AccountShape.IMAP, seed=3, size=400))
    r = random.Random(10)  # noqa: S311 - test data
    r.shuffle(messages)
    ids = sorted({each for message in messages if (each := first_message_id(message.raw))})
    unread = set(r.sample(ids, int(len(ids) * unreadable_share)))
    server = server_for(messages)
    start = 0
    while start < len(messages):
        batch = messages[start : start + r.randint(20, 90)]
        for message in batch:
            server.add_message(
                message.folder,
                message.raw,
                flags=message.flags,
                internal_date=message.internal_date,
            )
        start += len(batch)
        sync(server, cache, unreadable=unread)

    before = partition(cache)
    threads = {thread_id for (thread_id,) in cache.execute("SELECT thread FROM server_messages")}
    assert None not in threads
    assert len(threads) < len(messages)  # Conversations hold more than one message.
    (minimal,) = cache.execute(
        "SELECT count(*) FROM server_messages WHERE unreadable_headers = 1"
    ).fetchone()
    assert (minimal > 0) == bool(unread)

    again = rethread(cache, ACCOUNT)

    assert again.rows == 0  # Every row keeps its thread id.
    assert partition(cache) == before


def test_an_update_threads_a_batch_of_rows_a_transaction(
    tmp_path: Path, cache: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An update threads THREAD_BATCH rows a transaction, so that it holds cache.db's write lock
    no longer at a time than a sync's batch of new header rows does. A read between two of its
    transactions finds the rows of those before in threads that are there, and the rest in none
    yet, each a conversation of its own; and the threads it ends with are those that threading
    it all at once finds, with the same ids (#241)."""
    messages = list(generate(AccountShape.IMAP, seed=3, size=150))
    server = server_for(messages)
    for message in messages:
        server.add_message(
            message.folder, message.raw, flags=message.flags, internal_date=message.internal_date
        )
    with monkeypatch.context() as patched:
        patched.setattr(conversations, "update", lambda *args, **kwargs: Threaded())
        sync(server, cache)  # Every row written, and none threaded yet.
    (rows,) = cache.execute("SELECT count(*) FROM server_messages").fetchone()
    assert rows > 100
    monkeypatch.setattr(conversations, "THREAD_BATCH", 20)
    seen: list[tuple[int, int]] = []

    def look(statement: str) -> None:
        """As each transaction begins, read what the ones before it committed."""
        if statement == "BEGIN IMMEDIATE":
            seen.append(
                other.execute(
                    "SELECT count(thread), coalesce(sum(thread IS NOT NULL "
                    "AND thread NOT IN (SELECT id FROM threads)), 0) FROM server_messages"
                ).fetchone()
            )

    with closing(sqlite3.connect(tmp_path / "cache.db")) as other:
        cache.set_trace_callback(look)
        try:
            done = update(cache, ACCOUNT)
        finally:
            cache.set_trace_callback(None)

    assert done.rows == rows
    assert [threaded for threaded, _ in seen] == list(range(0, rows + 1, 20))
    assert [dangling for _, dangling in seen] == [0] * len(seen)  # No row's thread is gone.
    assert recomputed_alike(cache)


# --- Minimal rows, threaded by their own header (#136) -----------------------------------------


def minimal(cache: sqlite3.Connection, name: str) -> bool:
    """Say whether a message's present row, by its Message-ID's name, is a minimal row."""
    (flag,) = cache.execute(
        "SELECT unreadable_headers FROM server_messages WHERE present = 1 AND message_id = ?",
        (f"<{name}@example.com>",),
    ).fetchone()
    return bool(flag)


def recomputed_alike(cache: sqlite3.Connection) -> bool:
    """Say whether a full recompute finds the threads the updates made, with the same ids."""
    before = partition(cache)
    return rethread(cache, ACCOUNT).rows == 0 and partition(cache) == before


@pytest.mark.parametrize(
    ("reply", "order"),
    [
        pytest.param(note("answer", references=["question"]), "after", id="references"),
        pytest.param(note("answer", in_reply_to="question"), "after", id="in-reply-to"),
        pytest.param(note("answer", references=["question"]), "together", id="one-sync"),
        pytest.param(note("answer", references=["question"]), "before", id="before-its-parent"),
    ],
)
def test_a_reply_whose_header_row_cant_be_read_joins_its_conversation(
    cache: sqlite3.Connection, reply: bytes, order: str
) -> None:
    """A reply whose header row can't be read gets a minimal row, which threads by what its
    own header names, References or In-Reply-To: it is in the conversation it answers after
    the sync, whether that sync reads the message it answers too, or one before or after it
    does, and a full recompute finds the same threads, with the same ids."""
    server = plain_server()
    deliver(server, "INBOX", note("other", subject="Something else"), 1)
    if order != "before":
        deliver(server, "INBOX", note("question"), 0)
    if order == "after":
        sync(server, cache)
    deliver(server, "Sent", reply, 5)
    sync(server, cache, unreadable=unreadable("answer"))
    if order == "before":
        deliver(server, "INBOX", note("question"), 0)
        sync(server, cache, unreadable=unreadable("answer"))

    assert minimal(cache, "answer") and not minimal(cache, "question")
    found = threads_by_message(cache)
    assert found["answer"] == found["question"] != found["other"]
    assert recomputed_alike(cache)


#: A reply whose References and In-Reply-To name no ID that can be read.
NAMES_NO_ID = crlf(
    "Date: Mon, 21 Sep 2026 08:00:00 +0000\n"
    "From: Ines Moreau <ines@example.com>\n"
    "Subject: Re: Plans for Friday\n"
    "Message-ID: <answer@example.com>\n"
    "References: question@example.com <>\n"
    "In-Reply-To: Tobias's message of Monday\n"
    "\n"
    "answer.\n"
)


@pytest.mark.parametrize(
    "reply",
    [note("answer", subject="Re: Plans for Friday"), NAMES_NO_ID],
    ids=["names-none", "names-none-readable"],
)
def test_a_minimal_row_whose_header_names_no_id_is_a_conversation_of_its_own(
    cache: sqlite3.Connection, reply: bytes
) -> None:
    """A minimal row whose header has no References or In-Reply-To, or none that holds an ID
    that can be read, is a conversation of its own, as every minimal row was before #136, its
    subject a reply's though it is."""
    server = plain_server()
    deliver(server, "INBOX", note("question"), 0)
    deliver(server, "INBOX", reply, 5)

    sync(server, cache, unreadable=unreadable("answer"))

    assert minimal(cache, "answer")
    found = threads_by_message(cache)
    assert found["answer"] != found["question"]
    (rows,) = cache.execute(
        "SELECT count(*) FROM server_messages WHERE thread = ?", (found["answer"],)
    ).fetchone()
    assert rows == 1
    assert recomputed_alike(cache)


def test_once_the_retry_reads_a_minimal_replys_header_row_its_thread_is_unchanged(
    cache: sqlite3.Connection,
) -> None:
    """The daily retry's header row takes over from what the minimal fetch read: the reply,
    threaded again by its header row, stays in its conversation, with the same thread id, and
    keeps none of what the minimal fetch read. Its parent's thread is unchanged, and so is that
    of a reply to it, which named both."""
    server = plain_server()
    deliver(server, "INBOX", note("question"), 0)
    deliver(server, "INBOX", note("answer", references=["question"]), 5)
    deliver(server, "INBOX", note("thanks", references=["question", "answer"]), 9)
    sync(server, cache, unreadable=unreadable("answer"))
    before = threads_by_message(cache)
    assert minimal(cache, "answer")
    assert before["question"] == before["answer"] == before["thanks"]

    deliver(server, "INBOX", note("later", subject="Something else"), 20)  # INBOX is examined.
    sync(server, cache)

    assert not minimal(cache, "answer")
    held = cache.execute(
        "SELECT minimal_in_reply_to, minimal_refs, minimal_date FROM server_messages "
        "WHERE message_id = '<answer@example.com>'"
    ).fetchone()
    assert held == (None, None, None)
    after = threads_by_message(cache)
    assert after["question"] == after["answer"] == after["thanks"] == before["question"]
    assert after["later"] != before["question"]
    assert recomputed_alike(cache)


# --- Minimal rows on Gmail, and those cached before (#242) -------------------------------------


def gmail_thread(cache: sqlite3.Connection, thread_id: int) -> int | None:
    """The X-GM-THRID a thread keeps: Gmail's conversation, or None for a thread JWZ made."""
    (thrid,) = cache.execute("SELECT gm_thrid FROM threads WHERE id = ?", (thread_id,)).fetchone()
    return thrid


def cached_before(cache: sqlite3.Connection, version: int) -> None:
    """Leave the header cache's minimal rows as a cache.db made before some migration holds
    them once migrated, threaded as they were then: 9 for one cached before 0010 kept their
    headers, 10 for one cached before 0011 kept their X-GM-THRID. The cache goes back to that
    version, which drops what the later migrations added, and forward again, which adds it
    empty, as it does to a cache.db that never had it; the rows whose threads that cleared are
    then threaded by what they hold, as sync threaded them in that version."""
    migrations = load_migrations(CACHE)
    migrate(cache, migrations, version)
    migrate(cache, migrations)
    update(cache, ACCOUNT)


def a_day_later(cache: sqlite3.Connection) -> None:
    """Move each folder's last retry a day back, as a day passing would: its retry is due."""
    cache.execute(
        "UPDATE folders SET last_header_retry = last_header_retry - ?",
        (int(HEADER_RETRY_INTERVAL.total_seconds()),),
    )


@pytest.mark.parametrize(
    "reply",
    [note("answer", references=["question"]), note("answer", subject="Re: Plans for Friday")],
    ids=["names-its-parent", "names-nothing"],
)
def test_on_gmail_a_minimal_reply_joins_its_conversation_by_its_x_gm_thrid(
    cache: sqlite3.Connection, reply: bytes
) -> None:
    """On Gmail a conversation is Gmail's X-GM-THRID, which the minimal fetch reads too (#242):
    a reply whose header row can't be read joins the conversation Gmail puts it in, by that
    alone, whatever its header names, as its header row will once the retry reads it; a
    message that names the same parent but is in another of Gmail's conversations stays apart.
    A full recompute finds the same threads, with the same ids."""
    server = FakeImapServer(gmail=True)
    deliver(server, "INBOX", note("question"), 0, gm_thrid=7)
    deliver(server, "INBOX", note("aside", references=["question"]), 3, gm_thrid=9)
    deliver(server, "INBOX", reply, 5, gm_thrid=7)

    sync(server, cache, unreadable=unreadable("answer"))

    assert minimal(cache, "answer")
    found = threads_by_message(cache)
    assert found["answer"] == found["question"] != found["aside"]
    assert gmail_thread(cache, found["answer"]) == 7
    assert recomputed_alike(cache)


def test_on_gmail_a_minimal_reply_whose_x_gm_thrid_cant_be_read_threads_as_before(
    cache: sqlite3.Connection,
) -> None:
    """A Gmail minimal row whose X-GM-THRID can't be read is kept without it, and threads as
    every Gmail minimal row did before #242: apart from Gmail's conversations, by JWZ with the
    account's other rows that have none. A full recompute finds the same threads."""
    server = FakeImapServer(gmail=True)
    deliver(server, "INBOX", note("question"), 0, gm_thrid=7)
    deliver(server, "INBOX", note("answer", references=["question"]), 5, gm_thrid=7)

    sync(server, cache, unreadable=unreadable("answer"), threadless=unreadable("answer"))

    assert minimal(cache, "answer")
    found = threads_by_message(cache)
    assert found["answer"] != found["question"]
    assert gmail_thread(cache, found["answer"]) is None
    assert recomputed_alike(cache)


def test_on_gmail_once_the_retry_reads_a_minimal_replys_header_row_its_thread_is_unchanged(
    cache: sqlite3.Connection,
) -> None:
    """The daily retry's header row, with its own X-GM-THRID, takes over from what the minimal
    fetch read: the reply stays in Gmail's conversation, with the same thread id, and keeps
    none of what the minimal fetch read. A full recompute finds the same threads."""
    server = FakeImapServer(gmail=True)
    deliver(server, "INBOX", note("question"), 0, gm_thrid=7)
    deliver(server, "INBOX", note("answer", references=["question"]), 5, gm_thrid=7)
    sync(server, cache, unreadable=unreadable("answer"))
    before = threads_by_message(cache)
    assert minimal(cache, "answer") and before["answer"] == before["question"]

    deliver(server, "INBOX", note("later", subject="Something else"), 20)  # All Mail is examined.
    sync(server, cache)

    assert not minimal(cache, "answer")
    held = cache.execute(
        "SELECT gm_thrid, minimal_gm_thrid, minimal_fetch FROM server_messages "
        "WHERE message_id = '<answer@example.com>'"
    ).fetchone()
    assert held == (7, None, None)
    after = threads_by_message(cache)
    assert after["question"] == after["answer"] == before["question"]
    assert after["later"] != before["question"]
    assert recomputed_alike(cache)


def test_a_minimal_reply_cached_before_0010_joins_its_conversation_once_fetched_again(
    cache: sqlite3.Connection,
) -> None:
    """A minimal row cached before 0010 kept nothing of its header, so a reply threaded by its
    Message-ID alone, apart from the conversation it answers. The daily retry fetches it again
    with the minimal fetch, since its header row still can't be read, and it joins that
    conversation, without a new cache.db (#242); a day later, once the retry reads its header
    row, its thread is unchanged. A full recompute finds the same threads each time."""
    server = plain_server()
    deliver(server, "INBOX", note("question"), 0)
    deliver(server, "INBOX", note("answer", references=["question"]), 5)
    sync(server, cache, unreadable=unreadable("answer"))
    cached_before(cache, 9)
    apart = threads_by_message(cache)
    assert minimal(cache, "answer") and apart["answer"] != apart["question"]

    deliver(server, "INBOX", note("later", subject="Something else"), 20)  # INBOX is examined.
    sync(server, cache, unreadable=unreadable("answer"))

    assert minimal(cache, "answer")
    joined = threads_by_message(cache)
    assert joined["answer"] == joined["question"] == apart["question"] != joined["later"]
    assert recomputed_alike(cache)

    a_day_later(cache)
    deliver(server, "INBOX", note("next", subject="Another thing"), 30)
    sync(server, cache)

    assert not minimal(cache, "answer")
    after = threads_by_message(cache)
    assert after["answer"] == after["question"] == joined["question"]
    assert recomputed_alike(cache)


def test_on_gmail_a_minimal_reply_cached_before_0011_joins_its_conversation_once_fetched_again(
    cache: sqlite3.Connection,
) -> None:
    """A Gmail minimal row cached before 0011 kept no X-GM-THRID, so it threaded by JWZ, apart
    from Gmail's conversation. The daily retry fetches it again with the minimal fetch, and it
    joins that conversation (#242). A full recompute finds the same threads."""
    server = FakeImapServer(gmail=True)
    deliver(server, "INBOX", note("question"), 0, gm_thrid=7)
    deliver(server, "INBOX", note("answer", references=["question"]), 5, gm_thrid=7)
    sync(server, cache, unreadable=unreadable("answer"))
    cached_before(cache, 10)
    apart = threads_by_message(cache)
    assert minimal(cache, "answer") and apart["answer"] != apart["question"]

    deliver(server, "INBOX", note("later", subject="Something else"), 20)  # All Mail is examined.
    sync(server, cache, unreadable=unreadable("answer"))

    assert minimal(cache, "answer")
    joined = threads_by_message(cache)
    assert joined["answer"] == joined["question"] == apart["question"]
    assert gmail_thread(cache, joined["answer"]) == 7
    assert recomputed_alike(cache)


@pytest.mark.parametrize("how", ["header-row", "minimal-fetch"])
def test_a_row_that_leaves_jwz_for_gmails_conversation_has_its_thread_worked_out_again(
    cache: sqlite3.Connection, how: str
) -> None:
    """On Gmail, minimal rows whose X-GM-THRID can't be read thread by JWZ, together where
    their headers say so. One that gets its X-GM-THRID, as the retry's header row gives it, or
    the minimal fetch once the retry fetches again a row cached before it read one (#242), joins
    Gmail's conversation; and since it held the others together, the JWZ thread it left is
    worked out again without it, as a full recompute would: here the reply between two others,
    each then a conversation of its own, the oldest keeping the thread's id."""
    server = FakeImapServer(gmail=True)
    deliver(server, "INBOX", note("first"), 0, gm_thrid=7)
    deliver(server, "INBOX", note("middle", references=["first"]), 5, gm_thrid=7)
    deliver(server, "INBOX", note("last", in_reply_to="middle"), 9, gm_thrid=7)
    rows = unreadable("first", "middle", "last")
    sync(server, cache, unreadable=rows, threadless=rows)
    before = threads_by_message(cache)
    assert before["first"] == before["middle"] == before["last"]
    assert gmail_thread(cache, before["first"]) is None
    if how == "minimal-fetch":
        cache.execute(  # As a row cached before 0011 holds it.
            "UPDATE server_messages SET minimal_fetch = NULL "
            "WHERE message_id = '<middle@example.com>'"
        )
    else:
        rows = unreadable("first", "last")

    deliver(server, "INBOX", note("later", subject="Something else"), 20)  # All Mail is examined.
    sync(server, cache, unreadable=rows, threadless=unreadable("first", "last"))

    assert minimal(cache, "middle") == (how == "minimal-fetch")
    after = threads_by_message(cache)
    assert gmail_thread(cache, after["middle"]) == 7
    assert len({after["first"], after["middle"], after["last"]}) == 3
    assert after["first"] == before["first"]
    assert recomputed_alike(cache)


# --- Mail only in the vault (#103) --------------------------------------------------------------


def archived(cache: sqlite3.Connection, raw: bytes, *, identity: str | None = None) -> None:
    """Index a message's bytes as indexing indexes a vault file: a vault copy, which the header
    cache may have no row for, as when its message left the server before this cache.db was
    made. It is keyed by its identity, as the server's rows of it are, else by its bytes."""
    if identity is None:
        identity = message_identity(gm_msgid=None, message_id=message_id_of(raw), size=len(raw))
    sha256 = hashlib.sha256(raw).hexdigest()
    key = BodyKey.of(identity=identity, folder=None, uidvalidity=None, uid=None, sha256=sha256)
    assert key is not None
    index_body(cache, ACCOUNT, key, read_document(raw))


def copy_threads(cache: sqlite3.Connection) -> dict[str, int | None]:
    """Each vault copy's thread by its own file, by its Message-ID's name: None for one in the
    thread of its message's rows in the header cache. None is left waiting to be threaded."""
    found: dict[str, int | None] = {}
    for message_id, thread_id, waiting in cache.execute(
        "SELECT message_id, thread, to_thread FROM bodies ORDER BY id"
    ):
        assert not waiting, message_id
        found[message_id.removeprefix("<").split("@")[0]] = thread_id
    return found


def everything(cache: sqlite3.Connection) -> set[frozenset[tuple[str, int]]]:
    """The account's rows, and the vault copies threaded by their own files, grouped by thread."""
    groups: dict[int | None, set[tuple[str, int]]] = {}
    for row_id, thread_id in cache.execute("SELECT id, thread FROM server_messages"):
        groups.setdefault(thread_id, set()).add(("row", row_id))
    for body_id, thread_id in cache.execute(
        "SELECT id, thread FROM bodies WHERE thread IS NOT NULL"
    ):
        groups.setdefault(thread_id, set()).add(("copy", body_id))
    return {frozenset(group) for group in groups.values()}


def test_a_vault_copy_the_header_cache_has_no_row_for_joins_its_conversation(
    cache: sqlite3.Connection,
) -> None:
    """A reply only in the vault, which left the server before this cache.db was made, is
    threaded by its own file's headers into the conversation of the mail still on the server,
    which it joins: the answer to it names it alone. Mail of another conversation stays apart,
    and a sync with nothing new changes no thread (#103)."""
    server = plain_server()
    deliver(server, "INBOX", note("start"), 0)
    deliver(server, "INBOX", note("answer", in_reply_to="reply"), 20)
    deliver(server, "INBOX", note("other", subject="Something else"), 3)
    archived(cache, note("reply", references=["start"]))
    archived(cache, note("aside", subject="Other plans"))

    sync(server, cache)

    found = threads_by_message(cache)
    copies = copy_threads(cache)
    assert copies["reply"] == found["start"] == found["answer"] is not None
    assert len({copies["aside"], found["start"], found["other"]}) == 3
    assert None not in copies.values()
    sync(server, cache)
    assert (threads_by_message(cache), copy_threads(cache)) == (found, copies)


def test_a_conversation_only_in_the_vault_is_one_thread_once_its_account_is_swept(
    cache: sqlite3.Connection,
) -> None:
    """With a new cache.db, an archived conversation whose mail all left the server is one
    thread, by its files' headers. Threading what indexing read waits for the account's first
    complete sweep, which threads it, and not for a sync of one folder, which can't tell its
    copies from those of mail in other folders; after it, a copy indexed later joins its
    conversation with no sync (#103)."""
    archived(cache, note("question"))
    archived(cache, note("answer", references=["question"]))
    archived(cache, note("thanks", references=["question", "answer"]))
    archived(cache, note("aside", subject="Other plans"))
    server = plain_server()

    assert update_indexed(cache) == Threaded()  # The cache doesn't know the account yet.
    with server.connect() as session:
        assert not sync_account(session, cache, ACCOUNT, folder="INBOX").swept
    assert update_indexed(cache) == Threaded()
    (waiting,) = cache.execute("SELECT count(*) FROM bodies WHERE to_thread = 1").fetchone()
    assert waiting == 4

    sync(server, cache)

    copies = copy_threads(cache)
    assert copies["question"] == copies["answer"] == copies["thanks"] is not None
    assert copies["aside"] not in (None, copies["question"])
    archived(cache, note("later", references=["question", "answer", "thanks"]))
    assert update_indexed(cache).copies == 1
    assert copy_threads(cache) == {**copies, "later": copies["question"]}
    assert update_indexed(cache) == Threaded()


def test_a_copy_of_mail_the_header_cache_has_a_row_for_is_in_that_rows_thread(
    cache: sqlite3.Connection,
) -> None:
    """A copy whose message the header cache has a row for, gone from the server or not, is in
    that row's thread, and isn't threaded itself, so that JWZ never sees its message twice."""
    server = plain_server()
    start = note("start")
    uid = deliver(server, "INBOX", start, 0)
    deliver(server, "INBOX", note("reply", references=["start"]), 5)
    sync(server, cache)
    server.expunge("INBOX", [uid])
    sync(server, cache)  # Its row stays, no longer present.
    archived(cache, start)

    assert update(cache, ACCOUNT) == Threaded()

    assert copy_threads(cache) == {"start": None}


def test_a_copy_whose_message_the_header_cache_gets_a_row_for_leaves_its_thread(
    cache: sqlite3.Connection,
) -> None:
    """Once a sync writes a row of a copy's message, as when it is back on the server, the row
    is threaded in the copy's place, which leaves the thread; and the thread keeps its id, in a
    conversation and alone (#103)."""
    server = plain_server()
    deliver(server, "INBOX", note("answer", references=["start"]), 20)
    start, alone = note("start"), note("alone", subject="Other plans")
    archived(cache, start)
    archived(cache, alone)
    sync(server, cache)
    before = copy_threads(cache)
    assert before["start"] == threads_by_message(cache)["answer"]

    deliver(server, "Archive", start, 0)
    deliver(server, "Archive", alone, 1)
    sync(server, cache)

    assert copy_threads(cache) == {"start": None, "alone": None}
    found = threads_by_message(cache)
    assert found["start"] == found["answer"] == before["start"]
    assert found["alone"] == before["alone"]
    (threads,) = cache.execute("SELECT count(*) FROM threads").fetchone()
    assert threads == 2


def test_a_copy_is_one_message_with_the_rows_that_hold_its_message_id(
    cache: sqlite3.Connection,
) -> None:
    """A copy the header cache has no row of by identity, though rows hold its Message-ID, as
    when the server reports another size for its message, is one message with them: dated by
    its Date header, before their INTERNALDATE, it would take their replies from them (#103)."""
    server = plain_server()
    deliver(server, "INBOX", note("start"), 60)
    deliver(server, "INBOX", note("reply", references=["start"]), 70)
    archived(cache, note("start", subject="Plans for Friday, as first sent"))

    sync(server, cache)

    found = threads_by_message(cache)
    assert copy_threads(cache)["start"] == found["start"] == found["reply"] is not None
    (threads,) = cache.execute("SELECT count(*) FROM threads").fetchone()
    assert threads == 1


def test_on_gmail_copies_only_in_the_vault_thread_by_their_files(
    cache: sqlite3.Connection,
) -> None:
    """On Gmail, whose X-GM-THRID threads the server's mail, copies the header cache has no row
    for are threaded by their files' headers all the same (#103)."""
    server = FakeImapServer(gmail=True)
    deliver(server, "INBOX", note("first"), 0, gm_thrid=7)
    archived(cache, note("question"), identity="gm:101")
    archived(cache, note("answer", references=["question"]), identity="gm:102")

    sync(server, cache)

    copies = copy_threads(cache)
    assert copies["question"] == copies["answer"] is not None


@pytest.mark.usefixtures("thread_batch")
def test_threading_vault_copies_as_they_come_gives_what_threading_it_all_at_once_does(
    cache: sqlite3.Connection,
) -> None:
    """The demo generator's mail, shuffled, over several syncs: a third of it only in the vault,
    indexed before each sync, some of that back on the server later, and some both. Each sync
    threads only what it touches, the copies indexed since included, and threading it all at
    once finds the same threads, with the same ids, the copies' too (#103)."""
    messages = list(generate(AccountShape.IMAP, seed=5, size=400))
    r = random.Random(12)  # noqa: S311 - test data
    r.shuffle(messages)
    server = server_for(messages)
    held: list[GeneratedMessage] = []  # Only in the vault, so far.

    def place(message: GeneratedMessage) -> None:
        server.add_message(
            message.folder, message.raw, flags=message.flags, internal_date=message.internal_date
        )

    start = 0
    while start < len(messages):
        batch = messages[start : start + r.randint(20, 90)]
        start += len(batch)
        for message in batch:
            chance = r.random()
            if chance < 0.4:
                archived(cache, message.raw)
            if chance < 0.3:
                held.append(message)
            else:
                place(message)
        for _ in range(min(len(held), r.randint(0, 4))):
            place(held.pop(r.randrange(len(held))))  # Back on the server.
        sync(server, cache)

    before = everything(cache)
    (waiting,) = cache.execute("SELECT count(*) FROM bodies WHERE to_thread = 1").fetchone()
    assert waiting == 0
    (unthreaded,) = cache.execute(
        "SELECT count(*) FROM server_messages WHERE thread IS NULL"
    ).fetchone()
    assert unthreaded == 0
    mixed = [group for group in before if {kind for kind, _ in group} == {"row", "copy"}]
    assert mixed  # Conversations of mail on the server and mail only in the vault.

    again = rethread(cache, ACCOUNT)

    assert (again.rows, again.copies) == (0, 0)  # Every row and copy keeps its thread id.
    assert everything(cache) == before


# --- A retired account threaded again (#224) ---------------------------------------------------


def test_threading_a_retired_account_again_keeps_its_copies_in_their_conversations(
    cache: sqlite3.Connection,
) -> None:
    """With a new cache.db, which holds no row of a retired account's mail, its copies are
    threaded by their own files without waiting for a sweep, since none will ever come (D7,
    #116). Threading the account again keeps them in their conversations, with the same ids,
    rather than dropping every thread it had, and threads a copy indexed since (#224)."""
    archived(cache, note("question"))
    archived(cache, note("answer", references=["question"]))
    archived(cache, note("aside", subject="Other plans"))
    assert update_indexed(cache, retired=[ACCOUNT]).copies == 3
    before = copy_threads(cache)
    assert before["question"] == before["answer"] != before["aside"]
    archived(cache, note("thanks", references=["question", "answer"]))

    again = rethread(cache, ACCOUNT, retired=True)

    assert (again.rows, again.copies) == (0, 1)  # Only the copy indexed since gets one.
    assert copy_threads(cache) == {**before, "thanks": before["question"]}
    assert rethread(cache, ACCOUNT, retired=True) == Threaded(threads=2)


def test_threading_a_retired_account_again_threads_copies_no_update_has(
    cache: sqlite3.Connection,
) -> None:
    """With a new cache.db that no update has threaded yet, threading a retired account again
    threads its copies by their own files, as the update would, writing the account's row that
    its threads belong to (#224)."""
    archived(cache, note("question"))
    archived(cache, note("answer", references=["question"]))

    assert rethread(cache, ACCOUNT, retired=True).copies == 2

    copies = copy_threads(cache)
    assert copies["question"] == copies["answer"] is not None
    assert update_indexed(cache, retired=[ACCOUNT]) == Threaded()


def test_threading_a_listed_account_again_leaves_its_copies_waiting_for_a_sweep(
    cache: sqlite3.Connection,
) -> None:
    """A listed account's copies still wait for its first complete sweep when it is threaded
    again, as they do for an update: before it, the header cache can't tell them from copies of
    mail in a folder not synced yet (#103). The sweep threads them, and threading the account
    again then keeps them (#224)."""
    archived(cache, note("question"))
    archived(cache, note("answer", references=["question"]))
    server = plain_server()
    with server.connect() as session:
        assert not sync_account(session, cache, ACCOUNT, folder="INBOX").swept

    assert rethread(cache, ACCOUNT) == Threaded()

    waiting = cache.execute(
        "SELECT count(*) FROM bodies WHERE thread IS NULL AND to_thread = 1"
    ).fetchone()
    assert waiting == (2,)
    sync(server, cache)
    copies = copy_threads(cache)
    assert copies["question"] == copies["answer"] is not None
    assert rethread(cache, ACCOUNT) == Threaded(threads=1)
    assert copy_threads(cache) == copies


# --- On Gmail, copies threaded by the X-GM-THRID vault.db keeps (#157) -------------------------


def gmail_copy(
    cache: sqlite3.Connection, raw: bytes, gm_msgid: int, gm_thrid: int | None = None
) -> None:
    """Index a Gmail vault copy as indexing does: keyed by its X-GM-MSGID's identity, and with
    the X-GM-THRID vault.db records for it, when it records one, which indexing keeps in its
    row of bodies, to thread it again (``search.index_vault``)."""
    identity = message_identity(gm_msgid=gm_msgid, message_id=None, size=0)
    archived(cache, raw, identity=identity)
    if gm_thrid is not None:
        give_gm_thrid(cache, gm_msgid, gm_thrid)


def give_gm_thrid(cache: sqlite3.Connection, gm_msgid: int, gm_thrid: int) -> None:
    """Give an indexed Gmail copy the X-GM-THRID vault.db has recorded for it since, as indexing
    does without reading its file again."""
    identity = message_identity(gm_msgid=gm_msgid, message_id=None, size=0)
    cache.execute(
        "UPDATE bodies SET gm_thrid = ?, to_thread = 1 WHERE identity = ?", (gm_thrid, identity)
    )


def copies_threaded_alike(cache: sqlite3.Connection) -> bool:
    """Say whether a full recompute finds the threads the updates made, the copies' included,
    with the same ids."""
    before = everything(cache)
    again = rethread(cache, ACCOUNT)
    return (again.rows, again.copies) == (0, 0) and everything(cache) == before


def test_on_gmail_a_copy_only_in_the_vault_joins_its_conversation_by_its_x_gm_thrid(
    cache: sqlite3.Connection,
) -> None:
    """A Gmail copy the header cache has no row for, whose X-GM-THRID vault.db records, is in
    Gmail's conversation with the mail of it still on Gmail, though its headers name none of
    that mail, and whatever its References name: Gmail's conversations aren't JWZ's (#157)."""
    server = FakeImapServer(gmail=True)
    deliver(server, "INBOX", note("question"), 0, gm_thrid=7)
    deliver(server, "INBOX", note("aside", subject="Other plans"), 5, gm_thrid=9)
    gmail_copy(cache, note("answer", subject="Re: Plans for Friday"), 201, gm_thrid=7)
    gmail_copy(cache, note("more", references=["question"]), 202, gm_thrid=9)

    sync(server, cache)

    found = threads_by_message(cache)
    copies = copy_threads(cache)
    assert copies["answer"] == found["question"] and gmail_thread(cache, found["question"]) == 7
    assert copies["more"] == found["aside"] and gmail_thread(cache, found["aside"]) == 9
    (threads,) = cache.execute("SELECT count(*) FROM threads").fetchone()
    assert threads == 2
    assert copies_threaded_alike(cache)


@pytest.mark.parametrize("retired", [False, True], ids=["swept", "retired"])
def test_on_gmail_a_conversation_that_left_gmail_whole_is_one_thread(
    cache: sqlite3.Connection, retired: bool
) -> None:
    """With a new cache.db, a Gmail conversation whose mail has all left Gmail is one thread, by
    the X-GM-THRID vault.db records for its copies, though their headers name none of the
    others, once the account is swept, or at once when it is retired; its thread keeps Gmail's
    X-GM-THRID beside its id, as a Gmail row's does (#157)."""
    gmail_copy(cache, note("question"), 201, gm_thrid=7)
    gmail_copy(cache, note("answer", subject="Re: Plans for Friday"), 202, gm_thrid=7)
    gmail_copy(cache, note("aside", subject="Re: Plans for Friday"), 203, gm_thrid=9)

    if retired:
        assert update_indexed(cache, retired=[ACCOUNT]).copies == 3
    else:
        assert update_indexed(cache) == Threaded()  # It waits for a sweep.
        sync(FakeImapServer(gmail=True), cache)

    copies = copy_threads(cache)
    assert copies["question"] == copies["answer"] != copies["aside"]
    assert gmail_thread(cache, copies["question"]) == 7
    assert gmail_thread(cache, copies["aside"]) == 9
    assert update_indexed(cache, retired=[ACCOUNT] if retired else ()) == Threaded()


def test_on_gmail_a_copy_with_no_x_gm_thrid_recorded_threads_by_its_own_headers(
    cache: sqlite3.Connection,
) -> None:
    """A Gmail copy whose X-GM-THRID nothing recorded, as one archived before vault.db kept it
    whose message left Gmail before this cache.db was made, threads by its own file's headers,
    as #103 left it: with the copy it answers, by JWZ, and never into a Gmail conversation, even
    one its References name; while a copy with one recorded is in Gmail's (#157)."""
    server = FakeImapServer(gmail=True)
    deliver(server, "INBOX", note("first"), 0, gm_thrid=7)
    gmail_copy(cache, note("question", subject="Other plans"), 201)
    gmail_copy(cache, note("answer", references=["question"]), 202)
    gmail_copy(cache, note("later", references=["first"]), 203)
    gmail_copy(cache, note("noted", subject="Re: Plans for Friday"), 204, gm_thrid=7)

    sync(server, cache)

    found = threads_by_message(cache)
    copies = copy_threads(cache)
    assert copies["question"] == copies["answer"] is not None
    assert gmail_thread(cache, copies["question"]) is None
    assert copies["later"] not in (None, found["first"], copies["question"])
    assert gmail_thread(cache, copies["later"]) is None
    assert copies["noted"] == found["first"]
    assert copies_threaded_alike(cache)


def test_on_gmail_a_copy_that_gets_its_x_gm_thrid_leaves_its_jwz_thread(
    cache: sqlite3.Connection,
) -> None:
    """A copy threaded by its own headers before vault.db recorded its X-GM-THRID, as one whose
    id an archive filled in since, joins Gmail's conversation once indexing gives its row the
    id, and leaves its JWZ thread, which it held together and which is worked out again without
    it: the update and a full recompute agree (#157)."""
    server = FakeImapServer(gmail=True)
    deliver(server, "INBOX", note("start"), 0, gm_thrid=7)
    gmail_copy(cache, note("first"), 201)
    gmail_copy(cache, note("middle", references=["first"]), 202)
    gmail_copy(cache, note("last", in_reply_to="middle"), 203)
    sync(server, cache)
    before = copy_threads(cache)
    assert before["first"] == before["middle"] == before["last"] is not None

    give_gm_thrid(cache, 202, 7)
    done = update_indexed(cache)

    assert done.copies >= 1
    after = copy_threads(cache)
    assert after["middle"] == threads_by_message(cache)["start"]
    assert None not in (after["first"], after["last"])
    assert after["first"] != after["last"]  # Nothing holds them together now.
    assert before["first"] in (after["first"], after["last"])  # One part keeps the id.
    assert copies_threaded_alike(cache)


def test_on_gmail_a_copy_whose_message_gets_a_row_leaves_gmails_conversation_as_it_was(
    cache: sqlite3.Connection,
) -> None:
    """Once a sync writes a row of a Gmail copy's message, as when it is back on Gmail, the row
    is threaded in the copy's place, in the same conversation, which keeps its id, and no JWZ
    thread is worked out for it (#157)."""
    server = FakeImapServer(gmail=True)
    deliver(server, "INBOX", note("question"), 0, gm_thrid=7)
    answer = note("answer", subject="Re: Plans for Friday")
    gmail_copy(cache, answer, 201, gm_thrid=7)
    sync(server, cache)
    before = copy_threads(cache)

    deliver(server, "INBOX", answer, 5, gm_msgid=201, gm_thrid=7)
    sync(server, cache)

    assert copy_threads(cache) == {"answer": None}
    found = threads_by_message(cache)
    assert found["answer"] == found["question"] == before["answer"] is not None
    (threads,) = cache.execute("SELECT count(*) FROM threads").fetchone()
    assert threads == 1
    assert copies_threaded_alike(cache)


@pytest.mark.usefixtures("thread_batch")
def test_threading_gmail_copies_as_they_come_gives_what_threading_it_all_at_once_does(
    cache: sqlite3.Connection,
) -> None:
    """The demo generator's Gmail mail, shuffled, over several syncs: a third only in the vault,
    most of it with its X-GM-THRID recorded, some given it only later, as an archive fills it
    in, and some back on Gmail later. Each sync threads only what it touches, and threading it
    all at once finds the same threads, with the same ids, the copies' too (#157)."""
    messages = list(generate(AccountShape.GMAIL, seed=5, size=400))
    r = random.Random(14)  # noqa: S311 - test data
    r.shuffle(messages)
    server = FakeImapServer(gmail=True)
    held: list[GeneratedMessage] = []  # Only in the vault, so far.
    later: list[GeneratedMessage] = []  # Copies whose X-GM-THRID vault.db records later.

    def place(message: GeneratedMessage) -> None:
        server.add_message(
            message.folder,
            message.raw,
            flags=message.flags,
            internal_date=message.internal_date,
            labels=message.gm_labels,
            gm_msgid=message.gm_msgid,
            gm_thrid=message.gm_thrid,
        )

    start = 0
    while start < len(messages):
        batch = messages[start : start + r.randint(20, 90)]
        start += len(batch)
        for message in batch:
            assert message.gm_msgid is not None and message.gm_thrid is not None
            chance = r.random()
            if chance < 0.4:
                recorded = r.random() < 0.6
                gmail_copy(
                    cache, message.raw, message.gm_msgid, message.gm_thrid if recorded else None
                )
                if not recorded and r.random() < 0.5:
                    later.append(message)
            if chance < 0.3:
                held.append(message)
            else:
                place(message)
        for _ in range(min(len(held), r.randint(0, 4))):
            place(held.pop(r.randrange(len(held))))  # Back on Gmail.
        for _ in range(min(len(later), r.randint(0, 4))):
            message = later.pop(r.randrange(len(later)))
            assert message.gm_msgid is not None and message.gm_thrid is not None
            give_gm_thrid(cache, message.gm_msgid, message.gm_thrid)
        sync(server, cache)

    before = everything(cache)
    (waiting,) = cache.execute("SELECT count(*) FROM bodies WHERE to_thread = 1").fetchone()
    assert waiting == 0
    gmail_copies = cache.execute(
        "SELECT count(*) FROM bodies b JOIN threads t ON t.id = b.thread "
        "WHERE b.gm_thrid IS NOT NULL AND t.gm_thrid = b.gm_thrid"
    ).fetchone()
    assert gmail_copies[0] > 0  # Copies in Gmail's conversations.
    mixed = [group for group in before if {kind for kind, _ in group} == {"row", "copy"}]
    assert mixed  # Conversations of mail on Gmail and mail only in the vault.
    jwz = cache.execute(
        "SELECT count(*) FROM bodies b JOIN threads t ON t.id = b.thread "
        "WHERE b.gm_thrid IS NULL AND t.gm_thrid IS NULL"
    ).fetchone()
    assert jwz[0] > 0  # Copies threaded by their own headers.

    again = rethread(cache, ACCOUNT)

    assert (again.rows, again.copies) == (0, 0)  # Every row and copy keeps its thread id.
    assert everything(cache) == before


def messages_on(server: FakeImapServer) -> dict[tuple[str, int], str]:
    """Each message the server holds, by its folder and UID, as the sha256 of its bytes, which
    names it whatever cache.db, if any, has a row of it."""
    found: dict[tuple[str, int], str] = {}
    with server.connect() as session:
        for folder in session.list_folders():
            if folder.selectable:
                session.examine(folder.name)
                for raw in session.fetch_messages(session.search_all_uids()):
                    found[(folder.name, raw.uid)] = hashlib.sha256(raw.data).hexdigest()
    return found


def conversations_of(cache: sqlite3.Connection, server: FakeImapServer) -> set[frozenset[str]]:
    """The account's conversations, each as its messages' sha256s: its rows of mail on the
    server, each in its thread, and its vault copies of mail the server no longer has, each in
    its copy's (:data:`VAULT_THREAD`); a message without a thread is one of its own."""
    on_server = messages_on(server)
    groups: dict[object, set[str]] = {}
    for name, uid, thread_id in cache.execute(
        "SELECT f.name, s.uid, s.thread FROM server_messages s "
        "JOIN folders f ON f.id = s.folder_id WHERE s.present = 1"
    ):
        key = thread_id if thread_id is not None else ("row", name, uid)
        groups.setdefault(key, set()).add(on_server[(name, uid)])
    held = set(on_server.values())
    for vault_id, sha256, thread_id in cache.execute(
        f"SELECT v.id, v.sha256, {VAULT_THREAD} FROM vault.messages v "  # noqa: S608
        "JOIN vault.folders vf ON vf.id = v.folder_id WHERE v.missing_since IS NULL"
    ):
        if sha256 not in held:  # Else a row of its message stands for it.
            key = thread_id if thread_id is not None else ("copy", vault_id)
            groups.setdefault(key, set()).add(sha256)
    return {frozenset(group) for group in groups.values()}


def take_off(server: FakeImapServer, gone: dict[tuple[str, int], str]) -> None:
    """Delete messages from the server for good, by their folders and UIDs, each with the
    sha256 of its bytes: on Gmail, from All Mail, then from Trash, where Gmail's delete puts
    them, leaving the rest of Trash there."""
    for folder in sorted({name for name, _ in gone}):
        server.expunge(folder, [uid for name, uid in gone if name == folder])
    if server.gmail:
        shas = set(gone.values())
        with server.connect() as session:
            session.examine("[Gmail]/Trash")
            trashed = [
                raw.uid
                for raw in session.fetch_messages(session.search_all_uids())
                if hashlib.sha256(raw.data).hexdigest() in shas
            ]
        assert len(trashed) == len(gone)
        server.expunge("[Gmail]/Trash", trashed)


@pytest.mark.parametrize("shape", [AccountShape.IMAP, AccountShape.GMAIL], ids=["imap", "gmail"])
def test_with_a_new_cache_db_an_accounts_conversations_are_the_ones_it_had(
    tmp_path: Path, shape: AccountShape
) -> None:
    """The demo generator's mail, all archived, half of it then gone from the server for good,
    and cache.db deleted: once a sync and the indexing have run, the account's conversations
    are the ones it had, message for message, its mail only in the vault in them. Off Gmail
    they are JWZ's over the messages' own headers, as #103 made them, and nothing records an
    X-GM-THRID; on Gmail they are Gmail's, by the X-GM-THRID the vault kept (#157). A message
    whose Message-ID another message has stays on the server: how its copy threads is #103's
    matter, not this."""
    server, _ = generated_server(shape, seed=11, size=200)
    vault = open_vault(tmp_path / "vault", create=True)
    path = tmp_path / "cache.db"
    gmail = shape is AccountShape.GMAIL
    with closing(connect(path, CACHE)) as cache, closing(vault.open_db()) as vault_db:
        sync(server, cache)
        archive(server, cache, vault, vault_db)
        with attach_vault(cache, vault):
            before = conversations_of(cache, server)
        shared = {
            message_id
            for (message_id,) in cache.execute(
                "SELECT message_id FROM server_messages WHERE message_id IS NOT NULL "
                "GROUP BY message_id HAVING count(DISTINCT identity) > 1"
            )
        }
        archived = cache.execute(
            "SELECT f.name, s.uid, s.message_id FROM server_messages s "
            "JOIN folders f ON f.id = s.folder_id WHERE ? = 0 OR f.special_use = ?",
            (int(gmail), "\\All"),
        ).fetchall()
    r = random.Random(16)  # noqa: S311 - test data
    placed = messages_on(server)
    gone = {
        (name, uid): placed[(name, uid)]
        for name, uid, message_id in sorted(archived, key=lambda each: each[:2])
        if message_id not in shared and r.random() < 0.5
    }
    take_off(server, gone)
    for each in tmp_path.glob("cache.db*"):
        each.unlink()  # Disposable (D8).

    with closing(connect(path, CACHE)) as cache:
        sync(server, cache)
        with attach_vault(cache, vault):
            assert index_vault(cache, vault).indexed > len(gone)
        update_indexed(cache)
        with attach_vault(cache, vault):
            after = conversations_of(cache, server)
            recorded = [
                cache.execute(statement).fetchone()[0]
                for statement in (
                    "SELECT count(*) FROM vault.messages WHERE gm_thrid IS NOT NULL",
                    "SELECT count(*) FROM vault.job_items WHERE gm_thrid IS NOT NULL",
                    "SELECT count(*) FROM bodies WHERE gm_thrid IS NOT NULL",
                    "SELECT count(*) FROM threads WHERE gm_thrid IS NOT NULL",
                )
            ]

    assert after == before
    only_in_vault = set(gone.values())
    mixed = [group for group in after if len(group) > 1 and group & only_in_vault]
    assert mixed and any(group - only_in_vault for group in mixed)  # Some with mail on the server.
    if gmail:
        assert all(recorded)
    else:
        assert recorded == [0, 0, 0, 0]
