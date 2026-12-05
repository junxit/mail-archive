"""Opening a message for the reader (#8): its vault copy offline, else the On Demand cache, else
the server through a foreground connection; and the cache itself."""

import os
import sqlite3
import stat
import time
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from mail_archive.core import listing
from mail_archive.core.body_cache import BodyCache
from mail_archive.core.db import CACHE, CACHE_FILE, connect
from mail_archive.core.imap import (
    ImapCommandError,
    ImapConnectionError,
    ImapLoginError,
    ImapSession,
)
from mail_archive.core.listing import SERVER, VAULT, Scope
from mail_archive.core.logins import LoginRefused
from mail_archive.core.opening import (
    Foreground,
    Origin,
    Skipped,
    Unavailable,
    Where,
    index_opened,
    locate,
    open_message,
)
from mail_archive.core.search import BodyText, search, stale_bodies
from mail_archive.core.state import Place, attach_vault
from mail_archive.core.vault import MAILDIR, open_vault, read_file
from mail_archive.demo.fake_server import FakeImapServer
from mail_archive.demo.mailbox import DemoMailbox
from tests.conftest import copy_demo
from tests.core.test_state import Mailbox
from tests.messages import crlf

HTML_ONLY = crlf(
    """\
Date: Thu, 24 Sep 2026 11:12:00 -0500
From: Dana Ortiz <dana@example.com>
To: Robin Ashdown <robin@example.org>
Subject: The offsite plan
Message-ID: <offsite@example.com>
MIME-Version: 1.0
Content-Type: text/html; charset=utf-8

<p>We'll take the <b>funicular</b> up at nine.</p>
"""
)

PLAIN = crlf(
    """\
Date: Fri, 25 Sep 2026 09:00:00 +0000
From: Sam Lee <sam@example.org>
To: Robin Ashdown <robin@example.org>
Subject: Plain words
Message-ID: <plain@example.org>
MIME-Version: 1.0
Content-Type: text/plain; charset=utf-8

Nothing but plain words.
"""
)


# --- The On Demand cache ------------------------------------------------------------------------


def test_the_cache_keeps_what_was_fetched_for_the_user_alone(tmp_path: Path) -> None:
    """A message put is read back byte for byte, from a file only the user can read, in a
    directory only the user can enter, under a name that says nothing about the mail."""
    bodies = BodyCache(tmp_path / "bodies")
    assert bodies.get("work", "INBOX", 7, 1) is None
    assert bodies.put("work", "INBOX", 7, 1, PLAIN)
    assert bodies.get("work", "INBOX", 7, 1) == PLAIN
    assert bodies.get("work", "INBOX", 8, 1) is None
    (path,) = (tmp_path / "bodies").iterdir()
    assert "INBOX" not in path.name and "work" not in path.name
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE((tmp_path / "bodies").stat().st_mode) == 0o700
    assert bodies.size() == len(PLAIN)


def test_the_least_recently_used_is_evicted_first(tmp_path: Path) -> None:
    """Past the limit the oldest use goes first: reading a message counts as a use."""
    bodies = BodyCache(tmp_path / "bodies", limit=250)
    for uid in (1, 2):
        bodies.put("work", "INBOX", 7, uid, bytes(100))
        past = time.time() - 100 + uid
        os.utime(bodies.path("work", "INBOX", 7, uid), (past, past))
    assert bodies.get("work", "INBOX", 7, 1) is not None  # Now 2 is the least recently used.
    bodies.put("work", "INBOX", 7, 3, bytes(100))
    assert bodies.get("work", "INBOX", 7, 2) is None
    assert bodies.get("work", "INBOX", 7, 1) is not None
    assert bodies.get("work", "INBOX", 7, 3) is not None
    assert bodies.size() <= 250


def test_nothing_bigger_than_the_limit_is_kept_and_nothing_else_is_evicted(
    tmp_path: Path,
) -> None:
    """A message past the limit isn't kept, a limit of 0 keeps nothing, and eviction never
    touches a file of another name in the directory."""
    directory = tmp_path / "bodies"
    directory.mkdir()
    tripwire = directory / "notes.txt"
    tripwire.write_bytes(bytes(1000))
    bodies = BodyCache(directory, limit=150)
    assert not bodies.put("work", "INBOX", 7, 1, bytes(151))
    assert bodies.put("work", "INBOX", 7, 2, bytes(100))
    assert bodies.put("work", "INBOX", 7, 3, bytes(100))
    assert tripwire.read_bytes() == bytes(1000)
    assert not BodyCache(tmp_path / "none", limit=0).put("work", "INBOX", 7, 1, b"x")


def test_a_symbolic_link_in_the_cache_is_never_read_through(tmp_path: Path) -> None:
    """A link where a cached file would be reads as not cached."""
    bodies = BodyCache(tmp_path / "bodies")
    bodies.put("work", "INBOX", 7, 9, PLAIN)
    secret = tmp_path / "secret"
    secret.write_bytes(b"not mail")
    path = bodies.path("work", "INBOX", 7, 1)
    path.symlink_to(secret)
    assert bodies.get("work", "INBOX", 7, 1) is None


# --- Locating, on the demo ----------------------------------------------------------------------


@pytest.fixture
def demo(demo_mailbox: DemoMailbox, tmp_path: Path) -> DemoMailbox:
    """A copy of the shared demo, whose sessions reach the shared demo's servers."""
    return copy_demo(demo_mailbox, tmp_path / "demo", servers=True)


@pytest.fixture
def cache(demo: DemoMailbox) -> Iterator[sqlite3.Connection]:
    """The demo copy's cache, with its vault attached."""
    with closing(connect(demo.backends.data_dir / CACHE_FILE, CACHE)) as connection:
        with attach_vault(connection, open_vault(demo.vault_root)):
            yield connection


def every_row(cache: sqlite3.Connection, account: str) -> list[listing.Row]:
    """Every row of every folder of an account, in the All scope."""
    rows = []
    for folder in listing.account_folders(cache, account):
        if folder.source is not None:
            rows += listing.page(cache, folder.source, Scope.ALL, limit=10_000)
    return rows


def test_every_archived_row_opens_from_its_vault_copy(
    demo: DemoMailbox, cache: sqlite3.Connection
) -> None:
    """A row that reads in your vault or only copy has a vault file that is there, and a
    server-only row has none; each server row can be fetched by its folder and UID."""
    maildir = demo.vault_root / MAILDIR
    places = set()
    for account in ("personal", "work"):
        for row in every_row(cache, account):
            where = locate(cache, row.kind, row.id)
            assert where is not None and where.account == account
            places.add(row.state.place)
            if row.state.place is Place.SERVER_ONLY:
                assert where.vault_file is None, row
            else:
                assert where.vault_file is not None, row
                assert read_file(maildir / where.vault_file)
            if row.kind == SERVER:
                assert None not in (where.folder, where.uidvalidity, where.uid)
            assert where.key is not None
    assert places == set(Place)


def test_a_row_that_is_gone_locates_nowhere(cache: sqlite3.Connection) -> None:
    """A row id that isn't there gives None."""
    assert locate(cache, SERVER, 10**9) is None
    assert locate(cache, VAULT, 10**9) is None


# --- Opening ------------------------------------------------------------------------------------


def first(cache: sqlite3.Connection, place: Place) -> listing.Row:
    """The first row of the work account in a place."""
    return next(row for row in every_row(cache, "work") if row.state.place is place)


def test_archived_mail_opens_offline_from_the_vault(
    demo: DemoMailbox, cache: sqlite3.Connection, tmp_path: Path
) -> None:
    """With nothing to fetch with, archived and only-copy mail open from their files."""
    for place in (Place.IN_VAULT, Place.ONLY_COPY):
        row = first(cache, place)
        where = locate(cache, row.kind, row.id)
        assert where is not None
        opened = open_message(
            where,
            maildir=demo.vault_root / MAILDIR,
            bodies=BodyCache(tmp_path / "bodies"),
            fetch=None,
        )
        assert opened.origin is Origin.VAULT
        assert where.vault_file is not None
        assert opened.raw == (demo.vault_root / MAILDIR / where.vault_file).read_bytes()


def test_server_mail_is_fetched_then_cached_and_never_marked_read(
    demo: DemoMailbox, cache: sqlite3.Connection, tmp_path: Path
) -> None:
    """A server-only message is fetched through the foreground connection once, with
    BODY.PEEK (D21: in Phase 1 opening doesn't mark it read), then opens from the cache; and
    the cache never makes it a vault copy."""
    row = next(
        row
        for row in every_row(cache, "work")
        if row.state.place is Place.SERVER_ONLY and row.unread
    )
    where = locate(cache, row.kind, row.id)
    assert where is not None and where.folder is not None and where.uid is not None
    server = demo.servers["work"]
    server.calls.clear()
    foreground = Foreground(lambda account: demo.servers[account].connect())
    bodies = BodyCache(tmp_path / "bodies")
    fetched = open_message(
        where, maildir=demo.vault_root / MAILDIR, bodies=bodies, fetch=foreground.fetch
    )
    assert fetched.origin is Origin.SERVER
    again = open_message(where, maildir=demo.vault_root / MAILDIR, bodies=bodies, fetch=None)
    assert (again.origin, again.raw) == (Origin.CACHE, fetched.raw)
    foreground.close()
    assert [call.command for call in server.calls if call.command] == [
        "EXAMINE",
        "UID FETCH",
        "LOGOUT",
    ]
    with server.connect() as session:
        session.examine(where.folder)
        (flags,) = session.fetch_flags([where.uid])
    assert "\\Seen" not in flags.flags
    after = locate(cache, row.kind, row.id)
    assert after is not None and after.vault_file is None
    (state,) = listing._rows(cache, [row.edge])
    assert state.state.place is Place.SERVER_ONLY


def test_offline_mail_that_isnt_archived_says_so(
    demo: DemoMailbox, cache: sqlite3.Connection, tmp_path: Path
) -> None:
    """With the server out of reach, a server-only message that isn't cached isn't available
    offline; one that isn't anywhere says so plainly."""
    row = first(cache, Place.SERVER_ONLY)
    where = locate(cache, row.kind, row.id)
    assert where is not None

    def unreachable(account: str) -> ImapSession:
        raise ImapConnectionError("connection refused")

    with pytest.raises(Unavailable) as caught:
        open_message(
            where,
            maildir=demo.vault_root / MAILDIR,
            bodies=BodyCache(tmp_path / "bodies"),
            fetch=Foreground(unreachable).fetch,
        )
    assert caught.value.offline
    assert "can't be reached" in str(caught.value)
    with pytest.raises(Unavailable) as nothing:
        open_message(where, maildir=None, bodies=BodyCache(tmp_path / "b"), fetch=None)
    assert nothing.value.offline
    nowhere = Where("work", None, None, None, None, None)
    with pytest.raises(Unavailable, match="in no folder on the server") as lost:
        open_message(nowhere, maildir=None, bodies=BodyCache(tmp_path / "b"), fetch=None)
    assert not lost.value.offline


def test_a_vault_file_that_cant_be_read_falls_back_to_the_server(
    demo: DemoMailbox, cache: sqlite3.Connection, tmp_path: Path
) -> None:
    """An archived row whose file is unreadable, as on a drive that went away, is fetched
    instead, while the server still has it."""
    row = next(
        row
        for row in every_row(cache, "work")
        if row.state.place is Place.IN_VAULT and row.kind == SERVER
    )
    where = locate(cache, row.kind, row.id)
    assert where is not None
    foreground = Foreground(lambda account: demo.servers[account].connect())
    opened = open_message(
        where,
        maildir=tmp_path / "unplugged",
        bodies=BodyCache(tmp_path / "b"),
        fetch=foreground.fetch,
    )
    assert opened.origin is Origin.SERVER


# --- The foreground connection ------------------------------------------------------------------


@pytest.fixture
def server() -> FakeImapServer:
    """A server with one message in INBOX."""
    fake = FakeImapServer()
    fake.add_message("INBOX", PLAIN)
    return fake


def uidvalidity(server: FakeImapServer) -> int:
    """INBOX's UIDVALIDITY."""
    with server.connect() as session:
        return session.examine("INBOX").uidvalidity


def test_one_session_is_kept_per_account(server: FakeImapServer) -> None:
    """Two fetches share one login and one EXAMINE."""
    opened: list[str] = []

    def open_session(account: str) -> ImapSession:
        opened.append(account)
        return server.connect()

    foreground = Foreground(open_session)
    valid = uidvalidity(server)
    assert foreground.fetch("work", "INBOX", valid, 1) == PLAIN
    assert foreground.fetch("work", "INBOX", valid, 1) == PLAIN
    assert opened == ["work"]
    assert server.calls.count("examine") == 2  # uidvalidity()'s, then the one kept.
    foreground.close()


def test_a_kept_session_the_server_closed_is_opened_again_once(server: FakeImapServer) -> None:
    """An idle session the server dropped is replaced for the fetch that found it gone."""
    foreground = Foreground(lambda account: server.connect())
    valid = uidvalidity(server)
    foreground.fetch("work", "INBOX", valid, 1)
    server.fail("fetch_messages")
    assert foreground.fetch("work", "INBOX", valid, 1) == PLAIN
    server.fail("fetch_messages")
    server.fail("examine")
    with pytest.raises(Unavailable) as caught:
        foreground.fetch("work", "INBOX", valid, 1)
    assert caught.value.offline


def test_a_renumbered_folder_or_a_message_gone_fetches_nothing(server: FakeImapServer) -> None:
    """A UID under another UIDVALIDITY may name another message; one gone can't be had."""
    foreground = Foreground(lambda account: server.connect())
    valid = uidvalidity(server)
    with pytest.raises(Unavailable, match="renumbered its folder") as renumbered:
        foreground.fetch("work", "INBOX", valid + 1, 1)
    assert not renumbered.value.offline
    with pytest.raises(Unavailable, match="isn't on the server any more"):
        foreground.fetch("work", "INBOX", valid, 99)
    server.fail("examine", error=ImapCommandError)
    with pytest.raises(Unavailable, match="the server refused"):
        foreground.fetch("work", "Gone", valid, 1)


def test_a_login_that_cant_be_made_says_why(server: FakeImapServer) -> None:
    """A password that can't be had isn't "offline"; a refused connection is."""

    def no_password(account: str) -> ImapSession:
        raise LookupError("the keychain is locked")

    with pytest.raises(Unavailable, match="can't log in: the keychain is locked") as caught:
        Foreground(no_password).fetch("work", "INBOX", 1, 1)
    assert not caught.value.offline


class Locked(Exception):
    """A password that can't be had, of a kind the caller names, as the TUI names its
    ``CredentialError``, which core doesn't import."""


def test_a_password_that_cant_be_had_is_said_apart_from_other_failed_logins(
    server: FakeImapServer,
) -> None:
    """An opener that raises one of the errors the foreground connection was told say a
    password can't be had leaves the fetch Unavailable with no_password set, in the same words
    as any other error it raises, neither offline nor refused, and keeps no session: the next
    fetch asks the opener again. Another error isn't one, nor is that one where none is named
    (#266)."""
    failures: list[Exception] = [Locked("the keychain is locked"), LookupError("no such account")]
    asked: list[str] = []

    def open_session(account: str) -> ImapSession:
        asked.append(account)
        if failures:
            raise failures.pop(0)
        return server.connect()

    foreground = Foreground(open_session, no_password=(Locked,))
    valid = uidvalidity(server)
    said = []
    for _ in range(2):
        with pytest.raises(Unavailable) as caught:
            foreground.fetch("work", "INBOX", valid, 1)
        assert not caught.value.offline and not caught.value.refused
        said.append((caught.value.no_password, str(caught.value)))
    assert said == [
        (True, "can't log in: the keychain is locked"),
        (False, "can't log in: no such account"),
    ]
    assert foreground.fetch("work", "INBOX", valid, 1) == PLAIN
    assert asked == ["work"] * 3
    foreground.close()

    def locked(account: str) -> ImapSession:
        raise Locked("the keychain is locked")

    with pytest.raises(Unavailable, match="can't log in: the keychain is locked") as caught:
        Foreground(locked).fetch("work", "INBOX", valid, 1)
    assert not caught.value.no_password


def test_a_refused_login_is_unavailable_and_the_next_fetch_asks_again(
    server: FakeImapServer,
) -> None:
    """A login the opener says was refused, now or with the same password before, leaves the
    fetch Unavailable, refused and not offline, saying what the opener said, and keeps no
    session, so the next fetch asks the opener again; a failure only for now is no refusal
    (#125)."""
    failures: list[Exception] = [
        LoginRefused("imap.example.test refused the login: [AUTHENTICATIONFAILED] no", tried=True),
        LoginRefused("the server refused this password before", tried=False),
        ImapLoginError("imap.example.test refused the login: [UNAVAILABLE] try later"),
    ]
    asked: list[str] = []

    def open_session(account: str) -> ImapSession:
        asked.append(account)
        if failures:
            raise failures.pop(0)
        return server.connect()

    foreground = Foreground(open_session)
    valid = uidvalidity(server)
    said = []
    for _ in range(3):
        with pytest.raises(Unavailable) as caught:
            foreground.fetch("work", "INBOX", valid, 1)
        assert not caught.value.offline
        said.append((caught.value.refused, str(caught.value)))
    assert said == [
        (True, "imap.example.test refused the login: [AUTHENTICATIONFAILED] no"),
        (True, "the server refused this password before"),
        (
            False,
            "the server refused the login: imap.example.test refused the login: [UNAVAILABLE] "
            "try later",
        ),
    ]
    assert foreground.fetch("work", "INBOX", valid, 1) == PLAIN
    assert asked == ["work"] * 4
    foreground.close()


def test_a_fetch_no_longer_wanted_is_skipped(server: FakeImapServer) -> None:
    """Once the session is free, a fetch whose reader moved on isn't made."""
    foreground = Foreground(lambda account: server.connect())
    server.calls.clear()
    with pytest.raises(Skipped):
        foreground.fetch("work", "INBOX", 1, 1, wanted=lambda: False)
    assert len(server.calls) == 0


# --- Indexing what opened -----------------------------------------------------------------------


def test_opened_mail_is_found_by_words_only_in_its_html(tmp_path: Path) -> None:
    """Opening an HTML message indexes its HTML part's text, so a search finds it; opening it
    again indexes nothing more; and an archived body indexed from text/plain alone is indexed
    again when opened."""
    box = Mailbox(tmp_path)
    try:
        box.add("INBOX", HTML_ONLY)
        box.add("INBOX", PLAIN)
        box.sync()
        with attach_vault(box.cache, box.vault):
            rows = {row.subject: row for row in every_row(box.cache, "work")}
            row = rows["The offsite plan"]
            assert search(box.cache, "funicular").hits == []
            where = locate(box.cache, row.kind, row.id)
            assert where is not None and not where.indexed
            opened = open_message(
                where,
                maildir=box.vault.maildir,
                bodies=BodyCache(tmp_path / "bodies"),
                fetch=Foreground(lambda account: box.server.connect()).fetch,
            )
            assert index_opened(box.cache, where, opened.raw)
            assert [hit.subject for hit in search(box.cache, "funicular").hits] == [
                "The offsite plan"
            ]
            again = locate(box.cache, row.kind, row.id)
            assert again is not None and again.indexed
            assert not index_opened(box.cache, again, opened.raw)
            assert stale_bodies(box.cache, BodyText.HTML) == []
    finally:
        box.close()
