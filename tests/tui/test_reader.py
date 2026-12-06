"""The reader (#8): bodies, folds, links, attachments and the source, offline and on demand,
driven with Textual's Pilot against a copy of the demo mailbox each (tests/tui/conftest.py)."""

import re
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path

import pytest
from textual.app import ComposeResult, RenderResult
from textual.widgets import Input, Static

from mail_archive.core import listing, mime, opening
from mail_archive.core.db import BUSY_TIMEOUT, CACHE, CACHE_FILE, connect
from mail_archive.core.listing import Row
from mail_archive.core.opening import Opened, Origin, Where, locate
from mail_archive.core.search import BodyText
from mail_archive.core.state import Place, attach_vault
from mail_archive.core.vault import DB_FILE, open_vault
from mail_archive.demo.mailbox import DemoMailbox
from mail_archive.tui import app as tui_app
from mail_archive.tui import screens
from mail_archive.tui.app import MailArchiveApp
from mail_archive.tui.keys import KeyTable
from mail_archive.tui.screens.attachments import SaveAttachment, suggestions
from mail_archive.tui.screens.attachments import describe as describe_attachment
from mail_archive.tui.screens.links import ConfirmLink, LinkList
from mail_archive.tui.screens.source import SourceScreen
from mail_archive.tui.widgets.body import FoldView, MessageBody
from mail_archive.tui.widgets.message_list import MessageList
from mail_archive.tui.widgets.reader import Loaded, ReaderPane
from tests.conftest import copy_demo
from tests.messages import crlf
from tests.tui.helpers import SIZE, app_on, screen_text, settle, unwrapped
from tests.tui.test_actions import until
from tests.tui.test_app import CONTROLS

ESC = chr(0x1B)


@contextmanager
def demo_cache(demo: DemoMailbox) -> Iterator[sqlite3.Connection]:
    """The demo's cache, with its vault attached."""
    with closing(connect(demo.backends.data_dir / CACHE_FILE, CACHE)) as cache:
        with attach_vault(cache, open_vault(demo.vault_root)):
            yield cache


def rows_of(app: MailArchiveApp, demo: DemoMailbox) -> list[Row]:
    """The open folder's rows, in the list's order: a row a conversation (#10)."""
    assert app.folder is not None and app.folder.source is not None
    with demo_cache(demo) as cache:
        return listing.page(cache, app.folder.source, app.scope, limit=10_000, conversations=True)


async def go_to(
    pilot: object, app: MailArchiveApp, demo: DemoMailbox, wanted: Callable[[Row], bool]
) -> Row:
    """Move the list's cursor to the first row of one message that a test wants, which the
    reader shows alone, and wait for the reader."""
    index = next(n for n, row in enumerate(rows_of(app, demo)) if row.messages == 1 and wanted(row))
    app.query_one(MessageList).move_to(index)
    await settle(pilot)  # type: ignore[arg-type]
    reader = app.query_one(ReaderPane)
    assert reader.row is not None and wanted(reader.row)
    return reader.row


def reader_text(app: MailArchiveApp) -> str:
    """What the reader's columns of the screen show."""
    region = app.query_one(ReaderPane).region
    lines = screen_text(app)[region.y : region.y + region.height]
    return "\n".join(line[region.x : region.x + region.width] for line in lines)


@pytest.fixture
def browser(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """What would have opened in the browser: nothing does, in tests."""
    opened: list[str] = []

    def record(url: str, new: int = 0) -> bool:
        opened.append(url)
        return True

    monkeypatch.setattr(screens.links.webbrowser, "open", record)
    return opened


async def test_an_archived_message_opens_from_the_vault(demo_mailbox: DemoMailbox) -> None:
    """A message in the vault shows its body, read from its vault file, and says so."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await go_to(pilot, app, demo_mailbox, lambda row: row.state.place is Place.IN_VAULT)
        reader = app.query_one(ReaderPane)
        assert reader.loaded is not None and reader.loaded.opened.origin is Origin.VAULT
        text = reader_text(app)
        assert "opened from your vault" in text
        first = next(b for b in reader.loaded.rendered.blocks if b.fold is None).lines[0]
        assert first.strip()[:30] in text.replace("\n", " ")
        for name in ("From:", "To:", "Date:", "Subject:"):
            assert name in text


async def test_server_mail_is_fetched_and_the_banner_hints_archive(
    demo_mailbox: DemoMailbox,
) -> None:
    """A server-only message is fetched on demand and says so; its banner hints archiving's key
    (#29), and opening it doesn't mark it read (D21)."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        row = await go_to(
            pilot,
            app,
            demo_mailbox,
            lambda row: row.state.place is Place.SERVER_ONLY and row.unread,
        )
        reader = app.query_one(ReaderPane)
        assert reader.loaded is not None and reader.loaded.opened.origin is Origin.SERVER
        text = reader_text(app)
        assert "On the server · not in your vault" in text
        assert "e archive" in text and "fetched from the server" in text
        await pilot.press("k", "j")  # Away and back: now from the cache.
        await settle(pilot)
        assert reader.loaded is not None and reader.loaded.opened.origin is Origin.CACHE
    with demo_cache(demo_mailbox) as cache:
        (unread,) = listing._rows(cache, [row.edge])
        assert unread.unread  # The cache says so, and so does the server:
        where = cache.execute(
            "SELECT f.name, s.uid FROM server_messages s JOIN folders f ON f.id = s.folder_id "
            "WHERE s.id = ?",
            (row.id,),
        ).fetchone()
    with demo_mailbox.servers[row_account(app, row)].connect() as session:
        session.examine(where[0])
        (flags,) = session.fetch_flags([where[1]])
    assert "\\Seen" not in flags.flags


def row_account(app: MailArchiveApp, row: Row) -> str:
    """The account of the open folder, where the row is."""
    assert app.folder is not None
    return app.folder.account


async def test_with_the_network_off_archived_mail_opens_and_other_mail_says_so(
    demo_mailbox: DemoMailbox, tmp_path: Path
) -> None:
    """With no server to reach, archived and only-copy mail open from the vault, and a
    server-only message says it isn't available offline."""
    offline = copy_demo(demo_mailbox, tmp_path / "offline")  # No servers: the network is off.
    app = app_on(offline)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        reader = app.query_one(ReaderPane)
        await go_to(pilot, app, offline, lambda row: row.state.place is Place.SERVER_ONLY)
        assert reader.problem is not None and reader.problem.offline
        assert "Not available offline" in reader_text(app)
        for place in (Place.IN_VAULT, Place.ONLY_COPY):
            await go_to(pilot, app, offline, lambda row, place=place: row.state.place is place)
            assert reader.loaded is not None and reader.loaded.opened.origin is Origin.VAULT


def alone(reader: ReaderPane) -> list[FoldView]:
    """The folds of the message the reader shows alone, not those of the thread view's cards,
    which stay hidden for the next conversation (#10)."""
    return list(reader.query_one("#reader-body", MessageBody).query(FoldView))


async def test_enter_and_space_toggle_folds_in_the_reader_only(
    demo_mailbox: DemoMailbox,
) -> None:
    """In the reader, Enter and space open and close every fold of a message shown alone, as
    a conversation's message is once the list shows them (#10); in the list, space selects
    (D11)."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        messages = app.query_one(MessageList)
        reader = app.query_one(ReaderPane)
        for _ in range(200):
            if not reader.in_conversation and alone(reader):
                break
            if reader.in_conversation and messages.opened is not reader.row:
                await pilot.press("right")  # Its messages, below its row.
                await settle(pilot)
            await pilot.press("j")
            await settle(pilot)
        folds = alone(reader)
        assert folds and not any(fold.opened for fold in folds)
        await pilot.press("space")  # In the list: selects.
        assert len(messages.selected) == 1 and not folds[0].opened
        await pilot.press("l")
        assert app.focused is reader
        await pilot.press("enter")
        assert all(fold.opened for fold in folds)
        assert "quoted line" in reader_text(app)
        await pilot.press("space")
        assert not any(fold.opened for fold in folds)
        assert len(messages.selected) == 1


async def test_a_link_opens_only_once_its_real_target_is_confirmed(
    demo_mailbox: DemoMailbox, browser: list[str]
) -> None:
    """1-9 show the link's full target first, which for a link whose text names another domain
    is the real one; Esc opens nothing, Enter opens it; L lists them all."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await go_to(
            pilot,
            app,
            demo_mailbox,
            lambda row: (row.subject or "").startswith("Action needed: confirm your billing"),
        )
        reader = app.query_one(ReaderPane)
        assert len(reader.links) >= 3
        third = reader.links[2]
        target = mime.link_target(third.url)
        assert target == "https://www.example.com.example.org/sign-in"
        await pilot.press("3")
        await settle(pilot)
        assert isinstance(app.screen, ConfirmLink)
        assert target in "\n".join(screen_text(app))
        await pilot.press("escape")
        await settle(pilot)
        assert browser == []
        await pilot.press("3")
        await settle(pilot)
        await pilot.press("enter")
        await settle(pilot)
        assert browser == [target]
        await pilot.press("L")
        await settle(pilot)
        assert isinstance(app.screen, LinkList)
        await pilot.press("enter")  # The first link, highlighted.
        await settle(pilot)
        assert isinstance(app.screen, ConfirmLink)
        await pilot.press("enter")
        await settle(pilot)
        assert browser == [target, mime.link_target(reader.links[0].url)]
        await pilot.press("9")
        await settle(pilot)
        assert not isinstance(app.screen, ConfirmLink)  # No link 9: a notice says so.


#: Link texts that once hid where a link goes: one padded with U+2800, which prints as a blank,
#: so that a target of its own wraps onto a line below it; and one long enough to push the real
#: target out of sight.
DECOYS = (
    "Your invoice" + chr(0x2800) * 3000 + " It goes to: https://www.paypal.com/signin",
    "x" * 20_000,
)


@pytest.mark.parametrize("size", [SIZE, (80, 24)], ids=["120x40", "80x24"])
async def test_the_confirmation_shows_the_real_target_before_any_text(
    demo_mailbox: DemoMailbox, size: tuple[int, int]
) -> None:
    """The target shows under the question, before the link's text, which takes one short line:
    no text can push it out of sight or show another target as if it were the real one."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=size) as pilot:
        await settle(pilot)
        for decoy in DECOYS:
            app.push_screen(ConfirmLink(mime.Link(1, "https://evil.example/collect", (decoy,))))
            await settle(pilot)
            lines = screen_text(app)
            (target,) = [n for n, line in enumerate(lines) if "It goes to:" in line]
            assert "It goes to: https://evil.example/collect" in lines[target]
            (text,) = [n for n, line in enumerate(lines) if "Its text:" in line]
            assert target < text
            assert "paypal" not in "\n".join(lines) and "enter open" in "\n".join(lines)
            await pilot.press("escape")
            await settle(pilot)


NON_WEB = crlf(
    """\
From: Odd Sender <odd@example.org>
Subject: Links that aren't web links
MIME-Version: 1.0
Content-Type: text/html; charset=utf-8

<p><a href="javascript:alert(document.domain)">Open the document</a>
<a href="file:///etc/passwd">invoice.pdf</a> <a href="mailto:share@example.org">Write</a>
<a href="data:text/html;base64,PGgxPg==">Preview</a></p>
"""
)


async def test_a_link_that_isnt_a_web_link_never_opens(
    demo_mailbox: DemoMailbox, browser: list[str]
) -> None:
    """javascript:, file:, mailto: and data: links show, say they don't open from here, and
    Enter opens nothing."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        reader = app.query_one(ReaderPane)
        assert reader.row is not None
        reader.show_body(reader.row, Loaded(Opened(NON_WEB, Origin.CACHE), mime.render(NON_WEB)))
        await settle(pilot)
        assert len(reader.links) == 4
        for number in range(1, 5):
            await pilot.press(str(number))
            await settle(pilot)
            assert isinstance(app.screen, ConfirmLink)
            assert "doesn't open from here" in "\n".join(screen_text(app))
            await pilot.press("enter")
            await settle(pilot)
            assert not isinstance(app.screen, ConfirmLink)
        assert browser == []


async def test_o_saves_an_attachment_to_downloads_and_never_over_a_file(
    demo_mailbox: DemoMailbox,
) -> None:
    """o asks where, ~/Downloads by default; Enter saves the attachment's bytes there; again,
    it suggests another name, and a path that names a file already there is refused."""
    downloads = Path.home() / "Downloads"
    downloads.mkdir()
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await go_to(pilot, app, demo_mailbox, lambda row: row.attachment)
        reader = app.query_one(ReaderPane)
        assert reader.loaded is not None and reader.attachments
        attachment = reader.attachments[0]
        data = mime.attachment_data(reader.loaded.opened.raw, attachment)
        await pilot.press("o")
        await settle(pilot)
        if len(reader.attachments) > 1:
            await pilot.press("enter")  # The first.
        assert isinstance(app.screen, SaveAttachment)
        await pilot.press("enter")
        await settle(pilot)
        first = downloads / attachment.file_name
        assert first.read_bytes() == data
        await pilot.press("o")
        await settle(pilot)
        if len(reader.attachments) > 1:
            await pilot.press("enter")
        dialog = app.screen
        assert isinstance(dialog, SaveAttachment)
        path = dialog.query_one("#save-path").value  # type: ignore[attr-defined]
        assert re.search(r"\(2\)", path), path
        dialog.query_one("#save-path").value = str(first)  # type: ignore[attr-defined]
        await pilot.press("enter")
        await settle(pilot)
        assert isinstance(app.screen, SaveAttachment)  # Refused, and still asking.
        # Read as one line: the refusal names the file's full path first (#313).
        assert "is there already" in unwrapped(app, dialog.query_one("#save-error"))
        await pilot.press("escape")
        await settle(pilot)
    assert first.read_bytes() == data
    assert sorted(p.name for p in downloads.iterdir()) == [attachment.file_name]


TWO_ATTACHMENTS = crlf(
    """\
From: Dana Ortiz <dana@example.com>
Subject: Two files
MIME-Version: 1.0
Content-Type: multipart/mixed; boundary="b"

--b
Content-Type: text/plain

Both attached.
--b
Content-Type: application/octet-stream
Content-Disposition: attachment; filename="first.bin"
Content-Transfer-Encoding: base64

Zmlyc3Q=
--b
Content-Type: application/pdf
Content-Disposition: attachment; filename="second.pdf"
Content-Transfer-Encoding: base64

c2Vjb25k
--b--
"""
)


async def test_the_attachment_saved_is_the_one_whose_path_shows(
    demo_mailbox: DemoMailbox,
) -> None:
    """Choosing one attachment, then highlighting another, saves the other, whose path shows:
    never the first one's bytes under the second one's name."""
    downloads = Path.home() / "Downloads"
    downloads.mkdir()
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await show(pilot, app, TWO_ATTACHMENTS)
        await pilot.press("o")
        await settle(pilot)
        assert isinstance(app.screen, SaveAttachment)
        await pilot.press("enter")  # first.bin, then on to its path...
        await settle(pilot)
        await pilot.press("shift+tab", "down", "tab")  # ...but back, to second.pdf.
        await settle(pilot)
        await pilot.press("enter")
        await settle(pilot)
        assert not isinstance(app.screen, SaveAttachment)
    assert [path.name for path in downloads.iterdir()] == ["second.pdf"]
    assert (downloads / "second.pdf").read_bytes() == b"second"


def a_bug(raw: bytes, attachment: mime.Attachment) -> bytes:
    """Fail as a bug would, with an error nothing expects."""
    raise LookupError("a bug")


@pytest.mark.parametrize(
    ("typed", "bug"),
    [("~Downloads/plan.pdf", False), (f"~/Down{chr(0)}loads/plan.pdf", False), ("~/", True)],
    ids=["no-such-user", "nul", "a-bug"],
)
async def test_a_path_that_cant_be_saved_to_says_why_and_the_app_goes_on(
    demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch, typed: str, bug: bool
) -> None:
    """A path that names another user's home, one with a NUL, or a bug while saving, says what
    went wrong in the dialog, which stays open; the app never exits over it."""
    if bug:
        monkeypatch.setattr(screens.attachments, "attachment_data", a_bug)
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await show(pilot, app, ONE_ATTACHMENT)
        await pilot.press("o")
        await settle(pilot)
        dialog = app.screen
        assert isinstance(dialog, SaveAttachment)
        dialog.query_one("#save-path", Input).value = typed
        await settle(pilot)
        await pilot.press("enter")
        await settle(pilot)
        assert app.screen is dialog and app.is_running
        assert "Can't save it:" in "\n".join(screen_text(app))
    assert list(Path.home().rglob("plan*")) == []


async def test_v_shows_the_source_and_controls_render_inert(demo_mailbox: DemoMailbox) -> None:
    """Escape sequences and control characters in the subject, sender and body draw inert, in
    the reader and in the source V shows (D20)."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await go_to(pilot, app, demo_mailbox, lambda row: ESC in (row.subject or ""))
        reader = app.query_one(ReaderPane)
        assert reader.loaded is not None
        body = "\n".join(block.text for block in reader.loaded.rendered.blocks)
        assert ESC in body  # The message's own text has them...
        screen = "\n".join(screen_text(app))
        assert not CONTROLS.search(screen)  # ...and none reaches the terminal.
        assert "red text" in screen.replace("\n", " ")
        await pilot.press("V")
        await settle(pilot)
        assert isinstance(app.screen, SourceScreen)
        source = "\n".join(screen_text(app))
        assert "Subject:" in source and not CONTROLS.search(source)
        await pilot.press("escape")
        await settle(pilot)
        assert not isinstance(app.screen, SourceScreen)


async def show(pilot: object, app: MailArchiveApp, raw: bytes) -> ReaderPane:
    """Show a message in the reader, as if it had just been opened from the cache: on the
    first row of one message, which the reader shows alone."""
    reader = app.query_one(ReaderPane)
    messages = app.query_one(MessageList)
    index = 0
    while reader.row is None or reader.row.messages > 1:
        messages.move_to(index)
        await settle(pilot)  # type: ignore[arg-type]
        index += 1
    reader.show_body(reader.row, Loaded(Opened(raw, Origin.CACHE), mime.render(raw)))
    await settle(pilot)  # type: ignore[arg-type]
    return reader


#: A subject that Textual would read as markup: a closing tag with nothing to close, a tag that
#: would vanish, a click action and a hyperlink.
MARKUP = "[External] [/] [@click=app.quit]Pay[/] [link=https://evil.example/]now[/link]"


async def test_a_subject_of_markup_shows_as_it_is_in_the_sources_title(
    demo_mailbox: DemoMailbox,
) -> None:
    """V's title shows a subject's brackets as they are, never as markup: as markup, "[/]"
    would crash the app and "[@click=…]" would run an action (D20)."""
    raw = crlf(f"From: a@example.org\nSubject: {MARKUP}\nContent-Type: text/plain\n\nHi.\n")
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await show(pilot, app, raw)
        await pilot.press("V")
        await settle(pilot)
        assert isinstance(app.screen, SourceScreen)
        assert f"Source · {MARKUP}" in "\n".join(screen_text(app))


async def test_the_body_keeps_its_widgets_from_message_to_message(
    demo_mailbox: DemoMailbox,
) -> None:
    """A message whose blocks are of the same kinds as the last one's, text then a quote, is
    shown in the same widgets, updated: going from message to message makes none, which keeps
    the UI thread's work for each within #29's 50 ms."""
    first = crlf("From: a@example.org\nSubject: One\nContent-Type: text/plain\n\nHi.\n\n> Q.\n")
    second = crlf("From: b@example.org\nSubject: Two\nContent-Type: text/plain\n\nAgain.\n\n> R.\n")
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        reader = await show(pilot, app, first)
        before = list(reader.query_one(MessageBody).children)
        await show(pilot, app, second)
        after = list(reader.query_one(MessageBody).children)
        assert len(after) == 2 and all(a is b for a, b in zip(after, before, strict=True))
        assert "Again." in reader_text(app) and "Hi." not in reader_text(app)


async def test_a_date_past_the_year_9999_reads_as_dashes_and_the_body_shows(
    demo_mailbox: DemoMailbox,
) -> None:
    """A Date that Python can't show, as one past the year 9999 in UTC, reads as dashes in the
    reader's headers, and the message's text shows all the same."""
    raw = crlf(
        "From: a@example.org\nSubject: Far off\nDate: Fri, 31 Dec 9999 23:59:59 -1400\n"
        "Content-Type: text/plain\n\nStill here.\n"
    )
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await show(pilot, app, raw)
        text = reader_text(app)
        assert "Date: --" in text and "Still here." in text


async def test_opened_mail_is_indexed_with_its_html_text(demo_mailbox: DemoMailbox) -> None:
    """The message the reader opens is indexed for search, its HTML parts included."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        row = app.query_one(ReaderPane).row
        assert row is not None and app.query_one(ReaderPane).loaded is not None
    with demo_cache(demo_mailbox) as cache:
        identity = cache.execute(
            "SELECT identity FROM server_messages WHERE id = ?", (row.id,)
        ).fetchone()[0]
        (source,) = cache.execute(
            "SELECT source FROM bodies WHERE identity = ?", (identity,)
        ).fetchone()
    assert source == BodyText.HTML


@contextmanager
def vault_db_locked(demo: DemoMailbox) -> Iterator[None]:
    """Hold vault.db's write lock from another connection for a block, as an archive's planning
    does, or a rebuild-index."""
    with closing(sqlite3.connect(demo.vault_root / DB_FILE, autocommit=True)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        try:
            yield
        finally:
            writer.execute("ROLLBACK")


def unindexed(app: MailArchiveApp, demo: DemoMailbox) -> list[tuple[int, Row]]:
    """List the open folder's archived messages that the list shows alone, but the one the
    reader shows, whose bodies aren't indexed yet, each with its place in the list. The reader
    opens them from their vault files."""
    shown = app.query_one(ReaderPane).row
    rows = rows_of(app, demo)
    found = []
    with demo_cache(demo) as cache:
        for index, row in enumerate(rows):
            if row.messages != 1 or (
                shown is not None and (row.kind, row.id) == (shown.kind, shown.id)
            ):
                continue
            where = locate(cache, row.kind, row.id)
            if where is not None and where.vault_file is not None and not where.indexed:
                found.append((index, row))
    return found


def indexed(demo: DemoMailbox, row: Row) -> bool:
    """Whether a row's message is indexed for search, its HTML parts' text included."""
    with demo_cache(demo) as cache:
        where = locate(cache, row.kind, row.id)
    return where is not None and where.indexed


def showing(app: MailArchiveApp, row: Row) -> bool:
    """Whether the reader shows a row's message, its body read."""
    reader = app.query_one(ReaderPane)
    return (
        reader.row is not None
        and (reader.row.kind, reader.row.id) == (row.kind, row.id)
        and reader.loaded is not None
    )


def body_word(raw: bytes) -> str:
    """Pick a word that a message's body holds, as the index reads it, and its headers don't."""
    document = mime.read_document(raw)
    fields = (document.subject, document.from_name, document.from_address, *document.recipients)
    headers = " ".join(field for field in fields if field).casefold()
    return next(word for word in re.findall(r"[a-z]{6,}", document.body) if word not in headers)


async def test_opened_mail_is_indexed_at_once_while_another_connection_writes_vault_db(
    demo_mailbox: DemoMailbox, tmp_path: Path
) -> None:
    """Indexing an opened message locks only cache.db, though the data thread's connection has
    vault.db attached: while another connection holds vault.db's write lock, as an archive's
    planning does, the message the reader opens is indexed at once, not after BUSY_TIMEOUT, and
    a search then finds it by a word only its body holds (#113)."""
    demo = copy_demo(demo_mailbox, tmp_path / "demo")
    app = app_on(demo)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        (index, row), *_ = unindexed(app, demo)
        with vault_db_locked(demo):
            app.query_one(MessageList).move_to(index)
            await until(
                pilot, lambda: indexed(demo, row), "it to be indexed", seconds=BUSY_TIMEOUT / 4
            )
            loaded = app.query_one(ReaderPane).loaded
            assert loaded is not None
            await pilot.press("slash", *body_word(loaded.opened.raw), "enter")
            await settle(pilot)
            messages = app.query_one(MessageList)
            assert any(
                (hit := messages.row_at(n)) is not None and (hit.kind, hit.id) == (row.kind, row.id)
                for n in range(messages.rows)
            )


async def test_the_list_answers_while_an_opened_message_is_indexed(
    demo_mailbox: DemoMailbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Meanwhile, the list keeps answering: once the opened message's indexing has begun on the
    data thread, moving the cursor shows the next message within a second, where that indexing
    used to wait out BUSY_TIMEOUT for vault.db's write lock first (#113)."""
    begun = threading.Event()

    def index_opened(cache: sqlite3.Connection, where: Where, raw: bytes) -> bool:
        begun.set()
        return opening.index_opened(cache, where, raw)

    monkeypatch.setattr(tui_app, "index_opened", index_opened)
    demo = copy_demo(demo_mailbox, tmp_path / "demo")
    app = app_on(demo)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        (first, opened), (second, after), *_ = unindexed(app, demo)
        messages = app.query_one(MessageList)
        with vault_db_locked(demo):
            begun.clear()
            messages.move_to(first)
            await until(pilot, begun.is_set, "its indexing to begin", seconds=BUSY_TIMEOUT / 4)
            messages.move_to(second)
            await until(pilot, lambda: showing(app, after), "the next message", seconds=1.0)
        await settle(pilot)
    assert indexed(demo, opened)


async def test_the_keys_work_from_the_list_too_but_not_the_sidebar(
    demo_mailbox: DemoMailbox,
) -> None:
    """V, o, L and the digits act on the message the reader shows, from the list too (D11);
    in the sidebar they do nothing."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("V")
        await settle(pilot)
        assert isinstance(app.screen, SourceScreen)
        await pilot.press("escape")
        await pilot.press("h")
        await settle(pilot)
        await pilot.press("V")
        await settle(pilot)
        assert not isinstance(app.screen, SourceScreen)


async def test_the_reader_scrolls_to_the_top_of_each_message(demo_mailbox: DemoMailbox) -> None:
    """Another message starts at its top, whatever was scrolled before."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        reader = app.query_one(ReaderPane)
        reader.scroll_end(animate=False)
        await pilot.press("j")
        await settle(pilot)
        assert reader.scroll_y == 0


def test_the_digit_keys_show_as_a_range() -> None:
    """The help screen shows open_link's nine keys as 1–9, and an override as itself."""
    assert KeyTable.from_config({}).shown("open_link") == "1–9"
    table = KeyTable.from_config({"open_link": "f1, f2"})
    assert table.shown("open_link") == "f1, f2"
    assert (table.link_number("f2"), table.link_number("1")) == (2, None)


def test_an_attachments_details_draw_inert() -> None:
    """Its name, type and cid come from the mail, so none can carry a control (D20)."""
    attachment = mime.Attachment(
        number=1,
        name=f"plan{ESC}[2J.pdf",
        file_name="plan[2J.pdf",
        content_type=f"application/x{ESC}]0;title{chr(0x07)}",
        size=10,
        inline=True,
        content_id=f"logo{chr(0x202E)}@example.com",
        path=(1,),
    )
    shown = describe_attachment(attachment).plain
    assert not CONTROLS.search(shown)
    assert "application/x]0;title" in shown


async def test_enter_typed_ahead_never_opens_a_link_or_saves_a_file(
    demo_mailbox: DemoMailbox, browser: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A confirmation ignores Enter for its first moments, so a key typed before its target or
    path could be read says nothing; once the moment has passed, Enter works."""
    monkeypatch.setattr(screens, "CONFIRM_DELAY", 60.0)  # Every Enter below comes too soon...
    downloads = Path.home() / "Downloads"
    downloads.mkdir()
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await go_to(
            pilot,
            app,
            demo_mailbox,
            lambda row: (row.subject or "").startswith("Action needed: confirm your billing"),
        )
        await pilot.press("1", "enter")
        await settle(pilot)
        confirmation = app.screen
        assert isinstance(confirmation, ConfirmLink) and browser == []
        confirmation._armed_at = time.monotonic() - 1  # ...until the moment has passed.
        await pilot.press("enter")
        await settle(pilot)
        assert len(browser) == 1
        await go_to(pilot, app, demo_mailbox, lambda row: row.attachment)
        await pilot.press("o")
        await settle(pilot)
        if len(app.query_one(ReaderPane).attachments) > 1:
            await pilot.press("enter")
            await settle(pilot)
        dialog = app.screen
        assert isinstance(dialog, SaveAttachment)
        await pilot.press("enter")
        await settle(pilot)
        assert app.screen is dialog and list(downloads.iterdir()) == []
        dialog._armed_at = time.monotonic() - 1
        await pilot.press("enter")
        await settle(pilot)
        assert app.screen is not dialog and len(list(downloads.iterdir())) == 1


class Stall(Static):
    """A widget that takes a while to draw the first time, as a link of megabytes does."""

    stalled = False

    def render(self) -> RenderResult:
        if not self.stalled:
            self.stalled = True
            time.sleep(0.8)
        return super().render()


class SlowToDraw(ConfirmLink):
    """A link's confirmation whose first layout outlasts the wait."""

    def compose(self) -> ComposeResult:
        yield from super().compose()
        yield Stall("…")


async def test_the_wait_starts_once_a_confirmation_has_been_drawn(
    demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An Enter typed while a confirmation is first laid out, for longer than the wait, says
    nothing: the wait starts once the confirmation has been drawn, not as it is mounted."""
    monkeypatch.setattr(screens, "CONFIRM_DELAY", 0.5)
    answers: list[object] = []
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        confirmation = SlowToDraw(mime.Link(1, "https://example.com/", ()))
        app.push_screen(confirmation, callback=answers.append)
        await pilot.pause()  # Laid out and drawn, in 0.8 s.
        await pilot.press("enter")
        assert app.screen is confirmation and answers == []


def link_confirmation() -> ConfirmLink:
    """A link's confirmation."""
    return ConfirmLink(mime.Link(1, "https://example.com/", ("Example",)))


ONE_ATTACHMENT = crlf(
    """\
From: Dana Ortiz <dana@example.com>
Subject: The plan
MIME-Version: 1.0
Content-Type: multipart/mixed; boundary="b"

--b
Content-Type: text/plain

Attached.
--b
Content-Type: application/pdf
Content-Disposition: attachment; filename="plan.pdf"
Content-Transfer-Encoding: base64

JVBERi0xLjQK
--b--
"""
)


def attachment_dialog() -> SaveAttachment:
    """The dialog that saves a message's one attachment, to the home directory."""
    attachments = mime.render(ONE_ATTACHMENT).attachments
    return SaveAttachment(ONE_ATTACHMENT, attachments, suggestions(Path.home(), attachments))


@pytest.mark.parametrize("make", [link_confirmation, attachment_dialog], ids=["link", "save"])
async def test_a_confirmation_waits_again_once_uncovered_and_while_enter_is_held(
    demo_mailbox: DemoMailbox,
    monkeypatch: pytest.MonkeyPatch,
    make: Callable[[], ConfirmLink | SaveAttachment],
) -> None:
    """A confirmation uncovered, as when the source V opened over it closes, waits again before
    Enter says yes; and each Enter too soon starts the wait again, so a held one never does.

    The wait is a minute here, so that no Enter below can come late however loaded the machine
    is; the moments where it has passed set ``_armed_at`` themselves, as the test of keys typed
    ahead does.
    """
    monkeypatch.setattr(screens, "CONFIRM_DELAY", 60.0)  # Every Enter below comes too soon...
    answers: list[object] = []
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        confirmation = make()
        app.push_screen(confirmation, callback=answers.append)
        await settle(pilot)
        app.push_screen(SourceScreen(["Over the confirmation."], None))
        await settle(pilot)
        confirmation._armed_at = time.monotonic() - 1  # The wait passes while it is covered...
        uncovered = confirmation._shown
        await pilot.press("escape")  # ...so, uncovered, it waits again,

        def armed_again() -> bool:  # It asked again, and has been drawn since.
            return confirmation._shown > uncovered and confirmation._armed_at is not None

        await until(pilot, armed_again, "the confirmation armed again")
        await pilot.press("enter")  # and this Enter comes too soon.
        assert app.screen is confirmation and answers == []
        for _ in range(15):  # Held, Enter repeats, and each repeat starts the wait again.
            pressed = time.monotonic()
            await pilot.press("enter")
            assert app.screen is confirmation and answers == []
            armed_at = confirmation._armed_at
            assert armed_at is not None and armed_at >= pressed + screens.CONFIRM_DELAY
        confirmation._armed_at = time.monotonic() - 1  # ...until the wait has passed.
        await pilot.press("enter")
        await settle(pilot)
        assert answers and answers[0]
