"""A conversation's messages are fetched and opened once, though a read of the conversation again
cuts its opening short (#270).

The thread view opens a conversation's messages one after another, the current one first
(#114). A read of the conversation again, as a refresh makes after a job's end, or after a poll
that finds another connection wrote (#165), starts that opening again; so does a row of the same
conversation that the list announces afresh, as after the read mark's write changed it. The
opening cut short leaves the read of the message in hand under way, and the one that follows
takes what it gives: the message is fetched from the server once, and opened once.

The tests run on tests/tui/test_conversations.py's made mailbox, a conversation of 50 messages
only on the fake server, whose fetches they count; each holds a fetch at the server, so that
the read again lands while it is under way, and the read mark's test holds the write's STORE
too, until it has seen the row unread.

A read again that cuts the opening short while the current message is being indexed for search,
after it shows and before its read mark, still has it marked read, once (#318): that test holds
the indexing on the data thread instead.
"""

import dataclasses
import sqlite3
import threading
from pathlib import Path

import pytest
from textual.worker import Worker

from mail_archive.core.opening import Origin, Where
from mail_archive.demo.fake_server import FakeImapServer
from mail_archive.tui import app as app_module
from mail_archive.tui import writing
from mail_archive.tui.app import MailArchiveApp
from mail_archive.tui.widgets.body import MessageBody
from mail_archive.tui.widgets.message_list import MessageList
from mail_archive.tui.widgets.reader import Loaded, ReaderPane
from mail_archive.tui.widgets.thread import ThreadView
from tests.tui.helpers import SIZE, settle
from tests.tui.test_conversations import LENGTH, app_of, garden_server, made_backends
from tests.tui.test_live import until
from tests.tui.test_reader_logins import fetched


def opened(reader: ReaderPane) -> list[Loaded]:
    """What the thread view's messages opened to, for those it has opened."""
    results = [reader._opened.get((one.kind, one.id)) for one in reader.members]
    return [one for one in results if isinstance(one, Loaded)]


def held_call(
    server: FakeImapServer, name: str, nth: int = 1
) -> tuple[threading.Event, threading.Event]:
    """Hold the nth call of a name the server is sent from now on, once it has taken the call,
    until the test lets it go: ``fetch_messages``, a whole message the reader fetches, or
    ``store_flags``, a write's ``STORE``.

    Returns:
        An event set once the call is held, and the one that lets it go.
    """
    reached, released = threading.Event(), threading.Event()

    def hold() -> None:  # Longer than the test waits, so that its own wait says so.
        reached.set()
        assert released.wait(60), f"the test never let {name} go"

    server.before(name, hold, nth=nth)
    return reached, released


def openings(app: MailArchiveApp) -> list[Worker[None]]:
    """The workers opening what the reader shows that are running."""
    return [one for one in app.workers if one.group == "opening" and one.is_running]


async def read_again(app: MailArchiveApp) -> None:
    """Have the app read the screen's mail again, as a poll that finds another connection wrote
    does, and wait until it has: its read of the conversation the reader shows has started the
    opening again, in place of the one under way, which it cut short."""
    before = openings(app)
    assert len(before) == 1, "an opening under way"
    app.refresh_mail()

    def done() -> bool:
        running = openings(app)
        return (
            len(running) == 1
            and running != before
            and not any(one.is_running for one in app.workers if one.group == "refresh")
            and app.data.idle
            and not app.query_one(MessageList).busy
        )

    await until(done, "the conversation read again")


@pytest.mark.parametrize("times", [1, 2], ids=["once", "again-during-the-first"])
async def test_a_read_again_while_a_fetch_is_held_takes_that_fetch(
    tmp_path: Path, times: int
) -> None:
    """The thread view opens a conversation of 50 messages, only on the server, and its third
    message's fetch is held at the server. Meanwhile the app reads the conversation again, as
    after a poll found another connection wrote, which cuts the opening short: once, or twice,
    the second during the opening the first started. Once the server answers, the message held
    is fetched once all the same, and its card shows it; so is every other message (#270)."""
    server = garden_server()
    app = app_of(made_backends(tmp_path / "garden", server))
    reached, released = held_call(server, "fetch_messages", 3)  # The current one's, next two.
    async with app.run_test(size=SIZE) as pilot:
        reader = app.query_one(ReaderPane)
        try:
            await until(reached.is_set, "the third fetch, held at the server")
            held = fetched(server)[-1]
            member = reader.opening_order[2]  # The conversation's third newest.
            for _ in range(times):
                await read_again(app)
        finally:
            released.set()
        await until(lambda: len(opened(reader)) == LENGTH, "every message opened", seconds=30)
        await settle(pilot, seconds=30)
        assert fetched(server).count(held) == 1
        assert len(fetched(server)) == len(set(fetched(server))) == LENGTH  # Each once.
        assert {one.opened.origin for one in opened(reader)} == {Origin.SERVER}
        card = reader.query_one(ThreadView).card(member)
        assert card is not None and card.filled
        text = "\n".join(block.text for block in card.query_one(MessageBody).blocks)
        assert f"Message {LENGTH - 3} of the garden plans." in text


async def test_an_unread_conversation_fetches_each_message_once_though_its_read_mark_reads_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The thread view opens a conversation of 50 messages, all only on the server, whose
    current message, the row's own, is unread, with mark_read_on_open on. Opening that message
    marks it read (D21), and the end of the write reads the conversation again, and the list
    announces the row afresh, now read: each starts the opening again while the next message's
    fetch is held at the server. Each message is fetched once all the same, and the current one
    is marked read once (#270).

    The write's STORE is held at the server too, until the test has seen the row unread: the
    write waits for nothing of the fetch held, and the row reads as read once it ends, so a
    test that looked only after a slow wake-up would see the row read already."""
    server = garden_server()
    app = app_of(made_backends(tmp_path / "garden", server))
    app.config = dataclasses.replace(app.config, mark_read_on_open=True)
    reached, released = held_call(server, "fetch_messages", 2)  # The next after the current.
    marking, marked = held_call(server, "store_flags")  # The current one's read mark.
    reread, rereads = app._reread_conversation, []

    def counted() -> None:
        rereads.append(reached.is_set() and not released.is_set())
        reread()

    monkeypatch.setattr(app, "_reread_conversation", counted)

    def stored() -> list[tuple[int, ...]]:
        return [call.uids for call in server.calls.matching("store_flags")]

    async with app.run_test(size=SIZE) as pilot:
        reader = app.query_one(ReaderPane)
        try:
            await until(reached.is_set, "the second fetch, held at the server")
            await until(marking.is_set, "the read mark, held at the server")
            first, current = reader.row, reader.current
            assert first is not None and first.unread and current is not None
            marked.set()  # The write ends, and the row reads as read.
            await until(lambda: writing.KIND not in app.jobs and bool(stored()), "the read mark")
            await until(lambda: any(rereads), "the conversation read again")
            await until(lambda: reader.row is not first, "the row announced afresh")
            assert reader.row is not None and reader.row.thread == first.thread
            assert not reader.row.unread and reader.current is not None
            assert (reader.current.kind, reader.current.id) == (current.kind, current.id)
        finally:
            marked.set()
            released.set()
        await until(lambda: len(opened(reader)) == LENGTH, "every message opened", seconds=30)
        await until(lambda: not app.jobs, "the jobs")
        await settle(pilot, seconds=30)
        assert len(fetched(server)) == len(set(fetched(server))) == LENGTH  # Each once.
        assert len(stored()) == 1  # The current message, marked read once.
        assert {one.opened.origin for one in opened(reader)} == {Origin.SERVER}
        assert all(card.filled for card in reader.query_one(ThreadView).cards)


async def test_a_read_again_while_the_current_message_is_indexed_still_marks_it_read_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The thread view opens a conversation of 50 messages, all only on the server, whose
    current message, the row's own, is unread, with mark_read_on_open on; its indexing for
    search is held on the data thread. Meanwhile the app reads the conversation again, as after
    a poll found another connection wrote, which cuts the opening short after the message shows
    and before its read mark. Once the indexing is let go, the message is marked read all the
    same, once: one UID STORE, of its UID, and none for the conversation's other messages
    (#318)."""
    server = garden_server()
    app = app_of(made_backends(tmp_path / "garden", server))
    app.config = dataclasses.replace(app.config, mark_read_on_open=True)
    index, held = app_module.index_opened, []
    reached, released = threading.Event(), threading.Event()

    def indexed(cache: sqlite3.Connection, where: Where, raw: bytes) -> bool:
        if not held:  # The first, the current message's, as it is opened first (#114).
            held.append(where)
            reached.set()
            assert released.wait(60), "the test never let the indexing go"
        return index(cache, where, raw)

    monkeypatch.setattr(app_module, "index_opened", indexed)  # By the name the app calls.

    def stored() -> list[tuple[int, ...]]:
        return [call.uids for call in server.calls.matching("store_flags")]

    async with app.run_test(size=SIZE) as pilot:
        reader = app.query_one(ReaderPane)
        try:
            await until(reached.is_set, "the current message's indexing, held")
            current = reader.current
            assert current is not None and current.unread and reader.loaded is not None
            before = openings(app)
            assert len(before) == 1, "an opening under way"
            app.refresh_mail()  # As a poll that finds another connection wrote does (#165).
            await until(
                lambda: not any(one.is_running for one in before) and len(openings(app)) == 1,
                "the opening cut short, and begun again",
            )
            assert stored() == []
        finally:
            released.set()
        await until(lambda: len(opened(reader)) == LENGTH, "every message opened", seconds=30)
        await until(lambda: bool(stored()) and not app.jobs, "the read mark", seconds=30)
        await settle(pilot, seconds=30)
        (where,) = held
        assert stored() == [(where.uid,)]  # The current message's, once; no other's.
        assert len(fetched(server)) == len(set(fetched(server))) == LENGTH  # Each once.
