"""Per-message state: the rule as a table of scenarios, then each transition of PLAN §5.4 for real.

The rule is :func:`message_state`, a pure function, tested first on its own. The rest builds
real mailboxes: the fake server, a sync into the header cache, archiving into a vault, then
what a search shows. Unknown is never absent (decisions D9, invariant 3).
"""

import dataclasses
import hashlib
import json
import random
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from mail_archive.core.db import CACHE, connect, transaction
from mail_archive.core.imap import ImapCommandError
from mail_archive.core.jobs import ARCHIVE, run_archive, start_archive
from mail_archive.core.links import LINK, Linked, link_by_bytes
from mail_archive.core.models import HeaderRow
from mail_archive.core.search import index_vault, search
from mail_archive.core.state import (
    BACKUP_GLYPH,
    GLYPHS,
    Detail,
    Evidence,
    FolderCounts,
    MessageState,
    Place,
    ServerCopy,
    ServerGone,
    VaultCopy,
    attach_vault,
    evidence_from_copies,
    folder_counts,
    message_state,
    record_server_gone,
    server_row_states,
    sweeps,
    vault_row_states,
)
from mail_archive.core.sync import AccountResult, sync_account
from mail_archive.core.vault import MAILDIR, open_vault, rebuild_index
from mail_archive.demo.fake_server import FakeImapServer, FakeImapSession
from mail_archive.demo.generator import AccountShape
from tests.archiving import generated_server

ACCOUNT = "work"
WHEN = datetime(2026, 9, 24, 7, 30, tzinfo=UTC)

SERVER_ONLY = MessageState(Place.SERVER_ONLY)
IN_VAULT = MessageState(Place.IN_VAULT)
IN_TRASH = MessageState(Place.IN_VAULT, Detail.SERVER_COPY_IN_TRASH)
UNKNOWN = MessageState(Place.IN_VAULT, Detail.SERVER_COPY_UNKNOWN)
ONLY_COPY = MessageState(Place.ONLY_COPY)

PRESENT = ServerCopy(present=True)
IN_TRASH_COPY = ServerCopy(present=True, in_trash=True)
GONE = ServerCopy(present=False)
SUPERSEDED = ServerCopy(present=False, superseded=True)
KEPT = VaultCopy()
MISSING = VaultCopy(missing=True)
BACKED_UP = VaultCopy(backed_up=True)


# --- The rule -----------------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class Scenario:
    """What the cache and the vault hold of one message, and the state that it must get."""

    name: str
    server: list[ServerCopy]
    vault: list[VaultCopy]
    expected: MessageState | None
    swept: bool = True
    identified: bool = True
    untraceable: bool = False
    recorded_gone: bool = False


SCENARIOS = [
    Scenario("synced, not archived", [PRESENT], [], SERVER_ONLY),
    Scenario("synced before any complete sweep", [PRESENT], [], SERVER_ONLY, swept=False),
    Scenario("archived", [PRESENT], [KEPT], IN_VAULT),
    Scenario("archived, before any complete sweep", [PRESENT], [KEPT], IN_VAULT, swept=False),
    Scenario("archived twice", [PRESENT], [KEPT, KEPT], IN_VAULT),
    Scenario("removed before it was archived", [GONE], [], None),
    Scenario("on neither", [], [], None),
    Scenario("archived, gone, after a complete sweep", [GONE], [KEPT], ONLY_COPY),
    Scenario("archived, cache rebuilt, then swept", [], [KEPT], ONLY_COPY),
    Scenario("archived, gone, not swept since", [GONE], [KEPT], UNKNOWN, swept=False),
    Scenario("archived, never synced", [], [KEPT], UNKNOWN, swept=False),
    Scenario(
        "recorded gone, but not swept since",
        [GONE],
        [KEPT],
        UNKNOWN,
        swept=False,
        recorded_gone=True,
    ),
    Scenario("restored to the server", [GONE, PRESENT], [KEPT], IN_VAULT),
    Scenario("recorded gone, then restored", [PRESENT], [KEPT], IN_VAULT, recorded_gone=True),
    Scenario("moved to the server's Trash", [GONE, IN_TRASH_COPY], [KEPT], IN_TRASH),
    Scenario("in Trash and in another folder", [IN_TRASH_COPY, PRESENT], [KEPT], IN_VAULT),
    Scenario("in Trash, not archived", [IN_TRASH_COPY], [], SERVER_ONLY),
    Scenario("superseded by a UIDVALIDITY change", [SUPERSEDED], [KEPT], UNKNOWN),
    Scenario("superseded, and found again", [SUPERSEDED, PRESENT], [KEPT], IN_VAULT),
    Scenario("recorded gone, then superseded", [SUPERSEDED], [KEPT], ONLY_COPY, recorded_gone=True),
    Scenario("no identity, gone, nothing like it", [GONE], [KEPT], ONLY_COPY, identified=False),
    Scenario(
        "no identity, superseded, nothing like it",
        [SUPERSEDED],
        [KEPT],
        ONLY_COPY,
        identified=False,
    ),
    Scenario(
        "no identity, moved or renumbered: one like it",
        [GONE],
        [KEPT],
        UNKNOWN,
        identified=False,
        untraceable=True,
    ),
    Scenario(
        "no identity, recorded gone, then one like it",
        [GONE],
        [KEPT],
        UNKNOWN,
        identified=False,
        untraceable=True,
        recorded_gone=True,
    ),
    Scenario(
        "no identity, recorded gone, superseded, one like it",
        [SUPERSEDED],
        [KEPT],
        UNKNOWN,
        identified=False,
        untraceable=True,
        recorded_gone=True,
    ),
    Scenario(
        "no identity, not swept since",
        [GONE],
        [KEPT],
        UNKNOWN,
        swept=False,
        identified=False,
    ),
    Scenario("its file found missing", [PRESENT], [MISSING], SERVER_ONLY),
    Scenario("its file found missing, and gone", [GONE], [MISSING], None),
    Scenario("one file missing, another kept", [GONE], [MISSING, KEPT], ONLY_COPY),
    Scenario(
        "on the backup drive", [PRESENT], [BACKED_UP], MessageState(Place.IN_VAULT, backup=True)
    ),
    Scenario(
        "only copy, on the backup drive",
        [GONE],
        [BACKED_UP],
        MessageState(Place.ONLY_COPY, backup=True),
    ),
    Scenario(
        "in Trash, on the backup drive",
        [IN_TRASH_COPY],
        [BACKED_UP],
        MessageState(Place.IN_VAULT, Detail.SERVER_COPY_IN_TRASH, backup=True),
    ),
    Scenario(
        "unknown, on the backup drive",
        [],
        [BACKED_UP],
        MessageState(Place.IN_VAULT, Detail.SERVER_COPY_UNKNOWN, backup=True),
        swept=False,
    ),
    Scenario("its backed-up file missing", [PRESENT], [VaultCopy(True, True)], SERVER_ONLY),
]


@pytest.mark.parametrize("scenario", SCENARIOS, ids=[scenario.name for scenario in SCENARIOS])
def test_the_rule(scenario: Scenario) -> None:
    """Each scenario of PLAN §5.4 and D9 gets the state the plan gives it."""
    evidence = evidence_from_copies(
        scenario.server,
        scenario.vault,
        swept=scenario.swept,
        identified=scenario.identified,
        untraceable=scenario.untraceable,
        recorded_gone=scenario.recorded_gone,
    )
    assert message_state(evidence) == scenario.expected


@pytest.mark.parametrize("bits", range(2**8))
def test_only_a_complete_sweep_with_nothing_unknown_makes_only_copy(bits: int) -> None:
    """For every combination of evidence: "only copy" needs a vault copy, no present server
    copy, the last complete sweep standing, nothing on the server that can't be told from it,
    and either an earlier sweep's record of the message gone or no superseded row of it."""
    names = [field.name for field in dataclasses.fields(Evidence)]
    evidence = Evidence(**{name: bool(bits >> place & 1) for place, name in enumerate(names)})
    state = message_state(evidence)
    only = (
        evidence.in_vault
        and not (evidence.on_server or evidence.in_trash)
        and evidence.swept
        and not evidence.untraceable
        and (evidence.recorded_gone or not evidence.superseded)
    )
    assert (state is not None and state.place is Place.ONLY_COPY) == only
    if state is not None:
        assert state.backup == (evidence.in_vault and evidence.backed_up)
        if state.place is not Place.IN_VAULT:
            assert state.detail is Detail.NONE
    else:
        assert not (evidence.in_vault or evidence.on_server or evidence.in_trash)


def test_a_record_of_mail_gone_never_outweighs_a_message_like_it() -> None:
    """server_gone_at resolves a superseded row's doubt, never the doubt of mail without an
    identity that the server may hold under a UID the cache can't trace."""
    gone = evidence_from_copies([SUPERSEDED], [KEPT], swept=True, recorded_gone=True)
    assert message_state(gone) == ONLY_COPY
    for untraceable in (False, True):
        unidentified = evidence_from_copies(
            [SUPERSEDED],
            [KEPT],
            swept=True,
            identified=False,
            untraceable=untraceable,
            recorded_gone=True,
        )
        assert not unidentified.superseded  # Without an identity, superseded tells nothing.
        assert message_state(unidentified) == (UNKNOWN if untraceable else ONLY_COPY)


def test_each_state_has_its_glyph() -> None:
    """The glyphs of PLAN §5.4, with the backup dot after the place's."""
    assert GLYPHS == {Place.SERVER_ONLY: "☁", Place.IN_VAULT: "▣", Place.ONLY_COPY: "⊘"}
    assert MessageState(Place.ONLY_COPY, backup=True).glyph == "⊘" + BACKUP_GLYPH == "⊘•"
    assert IN_TRASH.detail == "server copy in Trash"


# --- Real mailboxes -----------------------------------------------------------------------------


def letter(token: str, *, message_id: bool = True) -> bytes:
    """Build a short message that only its token tells apart.

    Args:
        token: A word of three letters or more, in its subject and body.
        message_id: Whether it has a Message-ID.

    Returns:
        Its bytes.
    """
    lines = [
        "Date: Thu, 24 Sep 2026 10:48:00 +0200",
        "From: Ines Moreau <ines@example.com>",
        "To: Tobias Klein <tobias@example.org>",
        f"Subject: About {token}",
    ]
    if message_id:
        lines.append(f"Message-ID: <{token}@example.com>")
    lines += ["MIME-Version: 1.0", "Content-Type: text/plain; charset=utf-8", "", f"On {token}."]
    return ("\r\n".join(lines) + "\r\n").encode()


class Mailbox:
    """One account: its server, its header cache, and a vault."""

    def __init__(self, root: Path, *, gmail: bool = False) -> None:
        """Start with an empty server: on Gmail its folders, else INBOX, Archive and Trash.

        Args:
            root: Where the cache and the vault go.
            gmail: Whether the server is Gmail.
        """
        self.server = FakeImapServer(gmail=gmail)
        if not gmail:
            self.server.add_folder("Archive")
            self.server.add_folder("Trash", special_use="\\Trash")
        self.cache = connect(root / "cache.db", CACHE)
        self.vault = open_vault(root / "vault", create=True)
        self.vault_db = self.vault.open_db()

    def close(self) -> None:
        """Close the databases."""
        self.cache.close()
        self.vault_db.close()

    def add(self, folder: str, raw: bytes, **options: object) -> int:
        """Deliver a message.

        Returns:
            Its UID in the folder.
        """
        return self.server.add_message(folder, raw, internal_date=WHEN, **options)

    def sync(self, folder: str | None = None) -> AccountResult:
        """Sync the account, or one folder, in a session of its own."""
        with self.server.connect() as session:
            return sync_account(session, self.cache, ACCOUNT, folder=folder)

    def archive(self, **select: object) -> None:
        """Archive what the last sync found, as the CLI does."""
        plan = start_archive(self.vault, self.vault_db, self.cache, ACCOUNT, **select)
        if plan.job is not None:
            with self.server.connect() as session:
                run_archive(session, self.vault, self.vault_db, plan)

    def link(self) -> Linked:
        """Link archived mail by its bytes, in a session of its own (#78)."""
        with self.server.connect() as session, attach_vault(self.cache, self.vault):
            return link_by_bytes(session, self.cache, self.vault_db, ACCOUNT)

    def sweep(self) -> Linked:
        """Sync the account, which must complete a sweep, and link archived mail by its bytes in
        the same session, as the CLI's sync does.

        Returns:
            What the link did.
        """
        with self.server.connect() as session:
            assert sync_account(session, self.cache, ACCOUNT).swept
            with attach_vault(self.cache, self.vault):
                return link_by_bytes(session, self.cache, self.vault_db, ACCOUNT)

    def hits(self, query: str) -> list[tuple[str, str, str, str]]:
        """Search, as the CLI does: archived mail is indexed first.

        Returns:
            Each hit's kind, folder, glyph and detail.
        """
        with attach_vault(self.cache, self.vault):
            index_vault(self.cache, self.vault)
            return [
                (hit.kind, hit.folder, hit.state.glyph, str(hit.state.detail))
                for hit in search(self.cache, query).hits
            ]

    def record_gone(self) -> ServerGone:
        """Record which vault copies the server no longer has, as the CLI's sync does."""
        with attach_vault(self.cache, self.vault):
            return record_server_gone(self.cache, self.vault_db, ACCOUNT)

    def gone_at(self) -> list[int | None]:
        """Read each vault row's ``server_gone_at``, by row."""
        return [at for (at,) in self.vault_db.execute("SELECT server_gone_at FROM messages")]

    def counts(self) -> dict[str, FolderCounts]:
        """Count each folder's mail, by folder name."""
        with attach_vault(self.cache, self.vault):
            return {counts.folder: counts for counts in folder_counts(self.cache, ACCOUNT)}


@pytest.fixture
def mailbox(tmp_path: Path) -> Iterator[Mailbox]:
    """A plain IMAP account.

    Yields:
        The mailbox.
    """
    box = Mailbox(tmp_path)
    yield box
    box.close()


@pytest.fixture
def gmail(tmp_path: Path) -> Iterator[Mailbox]:
    """A Gmail account.

    Yields:
        The mailbox.
    """
    box = Mailbox(tmp_path, gmail=True)
    yield box
    box.close()


SERVER = ("server", "INBOX", "☁", "")
VAULT = ("server", "INBOX", "▣", "")


def test_a_synced_message_is_server_only(mailbox: Mailbox) -> None:
    """[*] -> server only: header synced."""
    mailbox.add("INBOX", letter("alpha"))
    mailbox.sync()

    assert mailbox.hits("alpha") == [SERVER]


def test_archiving_puts_it_in_your_vault(mailbox: Mailbox) -> None:
    """Server only -> in your vault: archived, which fetches, writes and verifies."""
    mailbox.add("INBOX", letter("alpha"))
    mailbox.sync()
    mailbox.archive()

    assert mailbox.hits("alpha") == [VAULT]


def test_mail_removed_before_it_was_archived_disappears(mailbox: Mailbox) -> None:
    """Server only -> [*]: removed on the server before it was archived."""
    uid = mailbox.add("INBOX", letter("alpha"))
    mailbox.sync()
    mailbox.server.expunge("INBOX", [uid])
    mailbox.sync()

    assert mailbox.hits("alpha") == []


def test_a_complete_sweep_that_finds_no_server_copy_makes_only_copy(mailbox: Mailbox) -> None:
    """In your vault -> only copy, recorded in vault.db as of the sweep (server_gone_at)."""
    uid = mailbox.add("INBOX", letter("alpha"))
    mailbox.add("INBOX", letter("bravo"))
    mailbox.sync()
    mailbox.archive()
    mailbox.server.expunge("INBOX", [uid])
    assert mailbox.sync().swept

    assert mailbox.hits("alpha") == [("vault", "INBOX", "⊘", "")]
    assert mailbox.hits("bravo") == [VAULT]
    assert mailbox.record_gone() == ServerGone(gone=1)
    swept_at = sweeps(mailbox.cache)[ACCOUNT].completed_at
    assert swept_at is not None
    assert sorted(mailbox.gone_at(), key=str) == [swept_at, None]
    assert mailbox.record_gone() == ServerGone()  # Already recorded: nothing changes.


def test_a_restored_message_is_in_your_vault_again(mailbox: Mailbox) -> None:
    """Only copy -> in your vault: restored to the server, or reappears; and so recorded."""
    uid = mailbox.add("INBOX", letter("alpha"))
    mailbox.sync()
    mailbox.archive()
    mailbox.server.expunge("INBOX", [uid])
    mailbox.sync()
    mailbox.record_gone()
    mailbox.add("Archive", letter("alpha"))  # Another client appends it again.
    mailbox.sync()

    assert mailbox.hits("alpha") == [("server", "Archive", "▣", "")]
    assert mailbox.record_gone() == ServerGone(back=1)
    assert mailbox.gone_at() == [None]


def test_a_partial_sweep_never_yields_only_copy(mailbox: Mailbox) -> None:
    """A single-folder sync, then a sweep with a failing folder, keep the copy unknown."""
    uid = mailbox.add("INBOX", letter("alpha"))
    mailbox.sync()
    mailbox.archive()
    mailbox.server.expunge("INBOX", [uid])

    assert not mailbox.sync("INBOX").swept  # It saw the expunge: the account is dirty.
    unknown = [("vault", "INBOX", "▣", "server copy unknown")]
    assert mailbox.hits("alpha") == unknown
    assert mailbox.hits("state:only") == []
    assert mailbox.record_gone() == ServerGone()

    mailbox.server.fail("STATUS", folder="Trash", error=ImapCommandError)  # A NO for one folder.
    assert not mailbox.sync().swept
    assert mailbox.hits("alpha") == unknown
    assert mailbox.gone_at() == [None]

    assert mailbox.sync().swept
    assert mailbox.hits("alpha") == [("vault", "INBOX", "⊘", "")]


def test_before_any_complete_sweep_a_vault_copy_is_unknown(mailbox: Mailbox) -> None:
    """A vault copy the cache has never seen, as after cache.db was deleted, isn't only copy."""
    uid = mailbox.add("INBOX", letter("alpha"))
    mailbox.sync()
    mailbox.archive()
    mailbox.server.expunge("INBOX", [uid])
    with transaction(mailbox.cache):  # As a fresh cache would be: no sweep yet.
        mailbox.cache.execute("DELETE FROM accounts")

    assert mailbox.hits("alpha") == [("vault", "INBOX", "▣", "server copy unknown")]


def test_a_uidvalidity_reset_makes_no_duplicates_and_keeps_state(mailbox: Mailbox) -> None:
    """After a reset, each message shows once, as before, and no vault file changes. The only
    copy stays one: the sweep that found it gone was recorded, as sync records it."""
    mailbox.add("INBOX", letter("alpha"))
    gone = mailbox.add("INBOX", letter("bravo"))
    mailbox.add("INBOX", letter("charlie"))
    mailbox.sync()
    mailbox.archive()
    mailbox.server.expunge("INBOX", [gone])
    mailbox.add("INBOX", letter("delta"))  # Not archived.
    mailbox.sync()
    assert mailbox.record_gone() == ServerGone(gone=1)
    files = sorted(path.name for path in (mailbox.vault.root / MAILDIR).rglob("*.eml"))
    tokens = ("alpha", "bravo", "charlie", "delta")
    before = {token: mailbox.hits(token) for token in tokens}
    assert before == {
        "alpha": [VAULT],
        "bravo": [("vault", "INBOX", "⊘", "")],
        "charlie": [VAULT],
        "delta": [SERVER],
    }

    mailbox.server.reset_uidvalidity("INBOX")
    assert mailbox.sync().swept

    assert {token: mailbox.hits(token) for token in tokens} == before
    assert mailbox.record_gone() == ServerGone()
    assert sorted(path.name for path in (mailbox.vault.root / MAILDIR).rglob("*.eml")) == files


def test_a_reset_before_the_gone_mail_was_recorded_leaves_it_unknown(mailbox: Mailbox) -> None:
    """Without a recorded sweep that found it gone, the superseded row of a gone message can't
    be told from one still on the server under its new UID: unknown, never absent."""
    gone = mailbox.add("INBOX", letter("bravo"))
    mailbox.sync()
    mailbox.archive()
    mailbox.server.expunge("INBOX", [gone])
    mailbox.server.reset_uidvalidity("INBOX")
    assert mailbox.sync().swept

    assert mailbox.hits("bravo") == [("vault", "INBOX", "▣", "server copy unknown")]
    assert mailbox.record_gone() == ServerGone()


def test_mid_reset_a_superseded_copy_is_unknown_not_absent(mailbox: Mailbox) -> None:
    """A row superseded by a reset, and not found again, never counts as absent."""
    mailbox.add("INBOX", letter("alpha"))
    mailbox.sync()
    mailbox.archive()
    with transaction(mailbox.cache):  # As sync leaves a folder whose fetch after a reset failed.
        mailbox.cache.execute("UPDATE server_messages SET present = 0, superseded = 1")

    assert mailbox.hits("alpha") == [("vault", "INBOX", "▣", "server copy unknown")]
    assert mailbox.record_gone() == ServerGone()


def test_mail_without_a_message_id_is_matched_where_it_came_from(mailbox: Mailbox) -> None:
    """By folder, UIDVALIDITY and UID: in your vault, then only copy once it is gone."""
    uid = mailbox.add("INBOX", letter("alpha", message_id=False))
    mailbox.sync()
    mailbox.archive()
    assert mailbox.hits("alpha") == [VAULT]

    mailbox.server.expunge("INBOX", [uid])
    mailbox.sync()
    assert mailbox.hits("alpha") == [("vault", "INBOX", "⊘", "")]


def test_mail_without_a_message_id_in_a_renumbered_folder_is_unknown(mailbox: Mailbox) -> None:
    """Without an identity, a new UIDVALIDITY hides which UID the message has now: unknown,
    never only copy. Archiving the folder again finds the copy by its bytes, and it shows once."""
    mailbox.add("INBOX", letter("alpha", message_id=False))
    mailbox.sync()
    mailbox.archive()
    mailbox.server.reset_uidvalidity("INBOX")
    mailbox.sync()

    hits = mailbox.hits("alpha")
    assert ("vault", "INBOX", "▣", "server copy unknown") in hits
    assert all(glyph != "⊘" for _, _, glyph, _ in hits)

    mailbox.archive()
    assert mailbox.hits("alpha") == [VAULT]


def report_other_sizes(monkeypatch: pytest.MonkeyPatch) -> None:
    """From now on, have the fake server report another RFC822.SIZE in each header row it sends,
    as a server that rebuilt a folder might for what it renumbered (PLAN §5.4). A sync fetches
    the header rows of a renumbered folder again, and of no message that hasn't changed."""
    fetch_headers = FakeImapSession.fetch_headers

    def resized(session: FakeImapSession, uids: Iterable[int]) -> list[HeaderRow]:
        return [dataclasses.replace(row, size=row.size + 7) for row in fetch_headers(session, uids)]

    monkeypatch.setattr(FakeImapSession, "fetch_headers", resized)


@pytest.mark.parametrize("fresh", [False, True], ids=["cache", "fresh-cache"])
def test_mail_without_a_message_id_renumbered_under_new_sizes_is_unknown(
    mailbox: Mailbox, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fresh: bool
) -> None:
    """The server renumbers the folder a copy without a Message-ID came from, and reports another
    size for what it renumbered, so nothing of the copy's size is left: unknown, never only
    copy, as for any renumbering. A cache synced afresh, with no row from before, tells it by
    the folder's UIDVALIDITY alone."""
    mailbox.add("INBOX", letter("alpha", message_id=False))
    mailbox.sync()
    mailbox.archive()
    mailbox.server.reset_uidvalidity("INBOX")
    report_other_sizes(monkeypatch)
    if fresh:  # As after cache.db was deleted.
        mailbox.cache.close()
        mailbox.cache = connect(tmp_path / "fresh.db", CACHE)
    assert mailbox.sync().swept

    assert sorted(mailbox.hits("alpha")) == [SERVER, ("vault", "INBOX", "▣", "server copy unknown")]
    assert mailbox.record_gone() == ServerGone()


@pytest.mark.parametrize("message_id", [False, True], ids=["no-id", "id"])
def test_mail_moved_to_a_folder_renumbered_under_new_sizes_is_not_only_copy(
    mailbox: Mailbox, monkeypatch: pytest.MonkeyPatch, message_id: bool
) -> None:
    """Another client moves a message to Archive, and a sweep sees it there. The server then
    renumbers Archive, and reports another size for what it renumbered. The copy, archived from
    INBOX, stays unknown, and nothing is recorded gone: with an identity, by the superseded row;
    without a Message-ID, since a message of its size was in a folder renumbered since, so any
    message without one could be it now."""
    raw = letter("alpha", message_id=message_id)
    uid = mailbox.add("INBOX", raw)
    mailbox.sync()
    mailbox.archive()
    mailbox.server.expunge("INBOX", [uid])
    mailbox.add("Archive", raw)  # Another client's MOVE.
    assert mailbox.sync().swept
    assert mailbox.record_gone() == ServerGone()

    mailbox.server.reset_uidvalidity("Archive")
    report_other_sizes(monkeypatch)
    assert mailbox.sync().swept

    assert where_it_is(mailbox, raw) is not None
    assert sorted(mailbox.hits("alpha")) == [
        ("server", "Archive", "☁", ""),
        ("vault", "INBOX", "▣", "server copy unknown"),
    ]
    assert mailbox.record_gone() == ServerGone()


@pytest.mark.parametrize("message_id", [False, True], ids=["no-id", "id"])
def test_mail_moved_to_a_folder_renumbered_before_a_sync_saw_it_shows_in_your_vault(
    mailbox: Mailbox, monkeypatch: pytest.MonkeyPatch, message_id: bool
) -> None:
    """Another client moves a message to an empty Archive, and the server renumbers Archive under
    new sizes before any sync sees the move, so no row of the message, superseded or present,
    has the copy's size or identity. Its new row could still be the copy: with its Message-ID,
    of any size; without one, as a row sync fetched after a renumbering. So the copy is unknown,
    never only copy, and not recorded gone, until a link proves it by its bytes: then it shows
    once, in your vault (#78)."""
    raw = letter("alpha", message_id=message_id)
    uid = mailbox.add("INBOX", raw)
    mailbox.sync()
    mailbox.archive()
    mailbox.server.expunge("INBOX", [uid])
    mailbox.add("Archive", raw)  # Another client's MOVE...
    mailbox.server.reset_uidvalidity("Archive")  # ...and a renumbering before a sync sees it.
    report_other_sizes(monkeypatch)
    assert mailbox.sync().swept

    assert sorted(mailbox.hits("alpha")) == [
        ("server", "Archive", "☁", ""),
        ("vault", "INBOX", "▣", "server copy unknown"),
    ]
    assert mailbox.record_gone() == ServerGone()

    assert mailbox.link().copies == 1
    assert mailbox.hits("alpha") == [("server", "Archive", "▣", "")]
    assert mailbox.record_gone() == ServerGone()


def test_mail_with_a_message_id_renumbered_under_new_sizes_into_a_new_cache_is_unknown(
    mailbox: Mailbox, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The server renumbers INBOX under new sizes, and cache.db is new, so no superseded row
    tells of it, and the copy's identity, which holds its old size, matches nothing. A present
    message with its Message-ID, of another size, could be it: unknown, not only copy, until a
    link proves it by its bytes (#78)."""
    mailbox.add("INBOX", letter("alpha"))
    mailbox.sync()
    mailbox.archive()
    mailbox.server.reset_uidvalidity("INBOX")
    report_other_sizes(monkeypatch)
    mailbox.cache.close()
    mailbox.cache = connect(tmp_path / "fresh.db", CACHE)
    assert mailbox.sync().swept

    assert sorted(mailbox.hits("alpha")) == [SERVER, ("vault", "INBOX", "▣", "server copy unknown")]
    assert mailbox.record_gone() == ServerGone()

    assert mailbox.link().copies == 1
    assert mailbox.hits("alpha") == [VAULT]


@pytest.mark.parametrize("message_id", [False, True], ids=["no-id", "id"])
def test_mail_moved_to_a_folder_renumbered_under_new_sizes_into_a_new_cache_is_linked(
    mailbox: Mailbox, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, message_id: bool
) -> None:
    """A sweep sees another client move a message to Archive; then cache.db is deleted, and the
    server renumbers Archive under new sizes. The new cache has no row from before, but the
    vault's copy of Archive's own mail came from under its old UIDVALIDITY: so the link after
    the next sweep fetches Archive's mail, finds the moved message by its bytes, and links it,
    and nothing is recorded gone (#78)."""
    raw = letter("alpha", message_id=message_id)
    uid = mailbox.add("INBOX", raw)
    mailbox.add("Archive", letter("bravo"))
    mailbox.sync()
    mailbox.archive()
    mailbox.server.expunge("INBOX", [uid])
    mailbox.add("Archive", raw)  # Another client's MOVE, which a sweep sees.
    assert mailbox.sync().swept
    mailbox.cache.close()
    mailbox.cache = connect(tmp_path / "fresh.db", CACHE)
    mailbox.server.reset_uidvalidity("Archive")
    report_other_sizes(monkeypatch)

    linked = mailbox.sweep()

    assert linked.copies == 2  # alpha, and Archive's own bravo, under its new size.
    assert mailbox.hits("alpha") == [("server", "Archive", "▣", "")]
    assert mailbox.hits("bravo") == [("server", "Archive", "▣", "")]
    assert mailbox.record_gone() == ServerGone()


def test_only_the_bytes_settle_whether_a_message_like_the_copy_is_it(mailbox: Mailbox) -> None:
    """A message without a Message-ID of the copy's size keeps it unknown until its bytes are
    known. Once they are, as link_by_bytes() stores them, other bytes no longer keep it so, and
    the copy's own keep it unknown until a link records them (#78)."""
    raw = letter("alpha", message_id=False)
    lookalike = raw.replace(b"alpha", b"bravo")  # Another message, of the same size.
    uid = mailbox.add("INBOX", raw)
    mailbox.sync()
    mailbox.archive()
    mailbox.server.expunge("INBOX", [uid])
    mailbox.add("Archive", lookalike)
    assert mailbox.sync().swept
    unknown = [("vault", "INBOX", "▣", "server copy unknown")]
    assert mailbox.hits("alpha") == unknown

    def known_bytes(data: bytes) -> None:
        with transaction(mailbox.cache):
            mailbox.cache.execute(
                "UPDATE server_messages SET sha256 = ? WHERE present = 1",
                (hashlib.sha256(data).hexdigest(),),
            )

    known_bytes(lookalike)
    assert mailbox.hits("alpha") == [("vault", "INBOX", "⊘", "")]
    known_bytes(raw)  # As if Archive's message held the copy's bytes.
    assert mailbox.hits("alpha") == unknown
    assert mailbox.record_gone() == ServerGone()


@pytest.mark.parametrize("target", ["Trash", "Archive"])
def test_mail_without_a_message_id_moved_by_another_client_is_not_only_copy(
    mailbox: Mailbox, target: str
) -> None:
    """Moved by another client, it has a new UID in another folder, which nothing links to the
    copy: unknown while the server has a message like it, and nothing is recorded gone."""
    uid = mailbox.add("INBOX", letter("alpha", message_id=False))
    mailbox.sync()
    mailbox.archive()
    mailbox.server.expunge("INBOX", [uid])  # Another client's MOVE: a new UID in the target.
    mailbox.add(target, letter("alpha", message_id=False))
    assert mailbox.sync().swept

    assert sorted(mailbox.hits("alpha")) == [
        ("server", target, "☁", ""),
        ("vault", "INBOX", "▣", "server copy unknown"),
    ]
    assert mailbox.hits("state:only") == []
    assert mailbox.record_gone() == ServerGone()
    assert mailbox.counts()["INBOX"].unconfirmed == 1


def test_mail_without_a_message_id_moved_back_is_not_only_copy(mailbox: Mailbox) -> None:
    """Moved to Trash, then back to INBOX under a new UID: never only copy on the way."""
    uid = mailbox.add("INBOX", letter("alpha", message_id=False))
    mailbox.sync()
    mailbox.archive()
    mailbox.server.expunge("INBOX", [uid])
    in_trash = mailbox.add("Trash", letter("alpha", message_id=False))
    assert mailbox.sync().swept
    assert mailbox.record_gone() == ServerGone()

    mailbox.server.expunge("Trash", [in_trash])
    mailbox.add("INBOX", letter("alpha", message_id=False))
    assert mailbox.sync().swept
    assert sorted(mailbox.hits("alpha")) == [SERVER, ("vault", "INBOX", "▣", "server copy unknown")]
    assert mailbox.record_gone() == ServerGone()


def test_mail_without_a_message_id_gone_then_back_is_unknown_again(mailbox: Mailbox) -> None:
    """Recorded gone, it stays only copy through a renumbering while nothing like it is on the
    server; restored there, it is unknown again, whatever was recorded."""
    uid = mailbox.add("INBOX", letter("alpha", message_id=False))
    mailbox.add("INBOX", letter("bravo"))
    mailbox.sync()
    mailbox.archive()
    mailbox.server.expunge("INBOX", [uid])
    assert mailbox.sync().swept
    assert mailbox.record_gone() == ServerGone(gone=1)

    mailbox.server.reset_uidvalidity("INBOX")
    assert mailbox.sync().swept
    assert mailbox.hits("alpha") == [("vault", "INBOX", "⊘", "")]

    mailbox.add("INBOX", letter("alpha", message_id=False))  # Restored from a backup.
    assert mailbox.sync().swept
    assert sorted(mailbox.hits("alpha")) == [SERVER, ("vault", "INBOX", "▣", "server copy unknown")]
    assert mailbox.record_gone() == ServerGone()


def test_a_missing_file_is_never_recorded_as_only_in_your_vault(mailbox: Mailbox) -> None:
    """A row whose file rebuild-index found missing is no copy, so its message leaving the
    server is no news to record: it is in neither place."""
    uid = mailbox.add("INBOX", letter("alpha"))
    mailbox.sync()
    mailbox.archive()
    for path in (mailbox.vault.root / MAILDIR).rglob("*.eml"):
        path.unlink()
    rebuild_index(mailbox.vault, mailbox.vault_db)
    mailbox.server.expunge("INBOX", [uid])
    assert mailbox.sync().swept

    assert mailbox.record_gone() == ServerGone()
    assert mailbox.gone_at() == [None]


@pytest.mark.parametrize("gmail_account", [False, True], ids=["imap", "gmail"])
def test_a_rebuilt_copy_whose_message_moved_is_found_by_message_id(
    tmp_path: Path, gmail_account: bool
) -> None:
    """vault.db rebuilt, so a copy's size and X-GM-MSGID aren't known, and cache.db deleted, so
    the fill-in can't find them: its message, moved meanwhile, is matched by its Message-ID and
    length, and shows once, in your vault."""
    box = Mailbox(tmp_path, gmail=gmail_account)
    try:
        source = "[Gmail]/All Mail" if gmail_account else "INBOX"
        ids = iter(range(101, 110))

        def deliver(folder: str, token: str) -> int:
            gmail = {"gm_msgid": next(ids)} if gmail_account else {}
            return box.add(folder, letter(token), **gmail)

        uid = deliver(source, "alpha")
        deliver(source, "bravo")
        box.sync()
        box.archive()
        box.vault_db.close()
        box.vault.db_path.unlink()
        box.vault = open_vault(box.vault.root, rebuilding=True)
        box.vault_db = box.vault.open_db()
        rebuild_index(box.vault, box.vault_db)
        box.server.expunge(source, [uid])  # On Gmail, to Trash.
        if not gmail_account:
            deliver("Archive", "alpha")  # Another client's MOVE.
        deliver(source, "charlie")
        box.cache.close()
        for path in tmp_path.glob("cache.db*"):
            path.unlink()
        box.cache = connect(tmp_path / "cache.db", CACHE)
        assert box.sync().swept
        box.archive(folder=source)  # Confirms the folder; alpha's row stays without identity.
        (identity,) = box.vault_db.execute(
            "SELECT identity FROM messages WHERE message_id = ?", ("<alpha@example.com>",)
        ).fetchone()
        assert identity is None

        if gmail_account:
            assert box.hits("alpha") == [("server", "[Gmail]/Trash", "▣", "server copy in Trash")]
        else:
            assert box.hits("alpha") == [("server", "Archive", "▣", "")]
        assert box.record_gone() == ServerGone()
    finally:
        box.close()


def test_a_rebuilt_copy_whose_message_id_has_another_size_is_unknown(mailbox: Mailbox) -> None:
    """Another message with the same Message-ID, as some senders reuse one, isn't taken for the
    copy's: a copy without an identity is unknown while the server has its Message-ID."""
    mailbox.add("INBOX", letter("alpha"))
    mailbox.sync()
    mailbox.archive()
    with transaction(mailbox.vault_db):  # As rebuild-index leaves a copy whose size isn't known.
        mailbox.vault_db.execute("UPDATE messages SET identity = NULL, rfc822_size = NULL")
    mailbox.add("Archive", letter("alpha").replace(b"On alpha.", b"On alpha, and more besides."))
    mailbox.server.expunge("INBOX", [1])
    assert mailbox.sync().swept

    assert sorted(mailbox.hits("alpha")) == [
        ("server", "Archive", "☁", ""),
        ("vault", "INBOX", "▣", "server copy unknown"),
    ]
    assert mailbox.record_gone() == ServerGone()


def test_a_copy_found_again_under_another_size_shows_once(
    mailbox: Mailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A server that reports another size after a reset gives the message another identity, so
    only its bytes link the two: the next archive finds them in the vault and journals the new
    UID against the copy, which then shows once, in your vault."""
    mailbox.add("INBOX", letter("alpha"))
    mailbox.sync()
    mailbox.archive()
    mailbox.server.reset_uidvalidity("INBOX")
    report_other_sizes(monkeypatch)
    assert mailbox.sync().swept
    assert sorted(mailbox.hits("alpha")) == [SERVER, ("vault", "INBOX", "▣", "server copy unknown")]

    mailbox.archive()
    assert mailbox.hits("alpha") == [VAULT]
    assert mailbox.vault_db.execute("SELECT count(*) FROM messages").fetchone() == (1,)


def test_a_copy_without_a_uid_is_matched_by_its_message_id(mailbox: Mailbox) -> None:
    """A vault copy with no server UID, as an import will be (Phase 3), starts as only copy,
    unless the server has its Message-ID, or, without one, a message it can't be told from."""
    mailbox.add("INBOX", letter("alpha"))
    mailbox.sync()
    mailbox.archive()
    (folder_id,) = mailbox.vault_db.execute("SELECT folder_id FROM messages").fetchone()

    def imported(token: str, *, message_id: bool = True) -> int:
        raw = letter(token, message_id=message_id)
        digest = hashlib.sha256(raw).hexdigest()
        with transaction(mailbox.vault_db):
            row_id = mailbox.vault_db.execute(
                "INSERT INTO messages (account, folder_id, message_id, size, sha256, file_name, "
                "archived_at) VALUES (?, ?, ?, ?, ?, ?, 0)",
                (
                    ACCOUNT,
                    folder_id,
                    f"<{token}@example.com>" if message_id else None,
                    len(raw),
                    digest,
                    f"L{digest[:16]}:2,.eml",
                ),
            ).lastrowid
        assert row_id is not None
        return row_id

    alpha, bravo, charlie = (
        imported("alpha"),
        imported("bravo"),
        imported("charlie", message_id=False),
    )

    def states() -> dict[int, MessageState]:
        with attach_vault(mailbox.cache, mailbox.vault):
            return vault_row_states(mailbox.cache, [alpha, bravo, charlie])

    assert states() == {alpha: IN_VAULT, bravo: ONLY_COPY, charlie: ONLY_COPY}
    mailbox.add("Archive", letter("delta", message_id=False))  # One charlie can't be told from.
    assert mailbox.sync().swept
    assert states() == {alpha: IN_VAULT, bravo: ONLY_COPY, charlie: UNKNOWN}


# --- Linking by bytes (#78) ---------------------------------------------------------------------


def journal(box: Mailbox) -> list[tuple[str, str, int]]:
    """Read each job's kind and state, and how many done items it holds, oldest first."""
    return box.vault_db.execute(
        "SELECT j.kind, j.state, count(i.id) FROM jobs j "
        "LEFT JOIN job_items i ON i.job_id = j.id AND i.state = 'done' GROUP BY j.id ORDER BY j.id"
    ).fetchall()


def vault_files(box: Mailbox) -> dict[str, bytes]:
    """Read every file under the vault's Maildir, by its path there."""
    root = box.vault.root / MAILDIR
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


def custody(box: Mailbox) -> list[list[tuple[object, ...]]]:
    """Read every row of vault.db but the journal's: its folders, messages and retired accounts."""
    return [
        box.vault_db.execute(statement).fetchall()
        for statement in (
            "SELECT * FROM folders ORDER BY id",
            "SELECT * FROM messages ORDER BY id",
            "SELECT * FROM retired_accounts ORDER BY account",
        )
    ]


def server_mail(box: Mailbox) -> dict[tuple[str, int], tuple[frozenset[str], bytes]]:
    """Read every message the fake server holds: its flags and bytes, by folder and UID."""
    with box.server.connect() as session:
        mail = {}
        for folder in FOLDERS:
            session.examine(folder)
            for raw in session.fetch_messages(session.search_all_uids()):
                mail[(folder, raw.uid)] = (frozenset(raw.flags), raw.data)
    return mail


@pytest.mark.parametrize("resized", [False, True], ids=["same-sizes", "new-sizes"])
def test_after_a_renumbering_mail_without_a_message_id_shows_once_with_no_archive(
    mailbox: Mailbox, monkeypatch: pytest.MonkeyPatch, resized: bool
) -> None:
    """The server renumbers INBOX, reporting the sizes it did or new ones. The next complete
    sweep links the archived message without a Message-ID to its new UID by its bytes, with no
    archive run: it shows once, in your vault, and nothing is recorded gone. A message of the
    same size that was never archived is fetched to tell, and isn't linked."""
    mailbox.add("INBOX", letter("alpha", message_id=False))
    mailbox.sync()
    mailbox.archive()
    mailbox.add("INBOX", letter("bravo", message_id=False))  # Never archived.
    mailbox.server.reset_uidvalidity("INBOX")
    if resized:
        report_other_sizes(monkeypatch)
    files = vault_files(mailbox)

    linked = mailbox.sweep()

    assert (linked.copies, linked.links, linked.fetched) == (1, 1, 2)
    assert mailbox.hits("alpha") == [VAULT]
    assert mailbox.hits("bravo") == [SERVER]
    assert mailbox.record_gone() == ServerGone()
    assert journal(mailbox) == [(ARCHIVE, "done", 1), (LINK, "done", 1)]
    assert vault_files(mailbox) == files


@pytest.mark.parametrize(
    ("target", "detail"), [("Archive", ""), ("Trash", "server copy in Trash")], ids=str
)
def test_mail_without_a_message_id_moved_by_another_client_shows_once_with_no_archive(
    mailbox: Mailbox, target: str, detail: str
) -> None:
    """Another client moves an archived message without a Message-ID to another folder, or to
    Trash. The next complete sweep links the copy to the message there by its bytes, so it shows
    once, in your vault, with "server copy in Trash" in Trash. Archiving the folder it moved to
    then finds it in the vault, and writes no second file."""
    raw = letter("alpha", message_id=False)
    uid = mailbox.add("INBOX", raw)
    mailbox.sync()
    mailbox.archive()
    mailbox.server.expunge("INBOX", [uid])  # Another client's MOVE: a new UID in the target.
    mailbox.add(target, raw)
    files = vault_files(mailbox)

    assert mailbox.sweep().copies == 1

    moved = [("server", target, "▣", detail)]
    assert mailbox.hits("alpha") == moved
    assert mailbox.counts()["INBOX"].unconfirmed == 0
    assert mailbox.record_gone() == ServerGone()
    mailbox.archive(folder=target)
    assert vault_files(mailbox) == files
    assert mailbox.hits("alpha") == moved
    assert [kind for kind, _, _ in journal(mailbox)] == [ARCHIVE, LINK]


@pytest.mark.parametrize("renumbered", [False, True], ids=["deleted", "renumbered"])
def test_a_message_that_only_shares_the_size_is_never_linked(
    mailbox: Mailbox, renumbered: bool
) -> None:
    """The archived message without a Message-ID is gone, and two others of its size are left,
    one in its folder and one in another, before or after the server renumbers its folder. Their
    bytes are fetched, once, and are other messages', so neither is linked, and nothing like the
    copy is left on the server: it is only copy, and recorded so."""
    raw = letter("alpha", message_id=False)
    uid = mailbox.add("INBOX", raw)
    mailbox.sync()
    mailbox.archive()
    mailbox.server.expunge("INBOX", [uid])
    mailbox.add("INBOX", raw.replace(b"alpha", b"bravo"))
    mailbox.add("Archive", raw.replace(b"alpha", b"delta"))
    if renumbered:
        mailbox.server.reset_uidvalidity("INBOX")

    linked = mailbox.sweep()

    assert (linked.copies, linked.links, linked.fetched) == (0, 0, 2)
    assert mailbox.hits("alpha") == [("vault", "INBOX", "⊘", "")]
    assert mailbox.hits("bravo") == [SERVER]
    assert mailbox.hits("delta") == [("server", "Archive", "☁", "")]
    assert journal(mailbox) == [(ARCHIVE, "done", 1)]
    assert mailbox.record_gone() == ServerGone(gone=1)


def test_a_link_changes_nothing_on_the_server_and_only_the_journal_in_the_vault(
    mailbox: Mailbox,
) -> None:
    """A link of a renumbered message and of one moved to Trash sends only read-only commands,
    and fetches with BODY.PEEK[], so no flag changes, \\Seen included. In the vault, only the
    journal changes: every file, and every other row of vault.db, stays as it was."""
    mailbox.add("INBOX", letter("alpha", message_id=False))
    uid = mailbox.add("Archive", letter("charlie", message_id=False))
    mailbox.sync()
    mailbox.archive()
    mailbox.server.reset_uidvalidity("INBOX")
    mailbox.server.expunge("Archive", [uid])
    mailbox.add("Trash", letter("charlie", message_id=False))
    assert mailbox.sync().swept
    mail, files, rows = server_mail(mailbox), vault_files(mailbox), custody(mailbox)
    jobs = mailbox.vault_db.execute("SELECT max(id) FROM jobs").fetchone()[0]
    mailbox.server.calls.clear()

    assert mailbox.link().copies == 2

    methods = {call.method for call in mailbox.server.calls}
    assert methods <= {"examine", "fetch_messages", "logout"}, methods
    assert server_mail(mailbox) == mail
    assert vault_files(mailbox) == files
    assert custody(mailbox) == rows
    added = mailbox.vault_db.execute(
        "SELECT j.kind, j.state, i.state, i.message IS NOT NULL FROM jobs j "
        "JOIN job_items i ON i.job_id = j.id WHERE j.id > ?",
        (jobs,),
    ).fetchall()
    assert added == [(LINK, "done", "done", 1)] * 2


def test_a_sweep_with_nothing_to_link_costs_one_status_per_folder(mailbox: Mailbox) -> None:
    """A message of a gone copy's size, without a Message-ID either, is fetched once, to learn
    that its bytes are another's. After that, a quiet sweep and its link send LIST, one STATUS
    per folder and LOGOUT, and nothing else: no candidate is fetched again (D15)."""
    raw = letter("alpha", message_id=False)
    mailbox.add("INBOX", letter("bravo"))
    uid = mailbox.add("INBOX", raw)
    mailbox.sync()
    mailbox.archive()
    mailbox.server.expunge("INBOX", [uid])
    mailbox.add("Archive", raw.replace(b"alpha", b"delta"))  # Of the gone copy's size.
    mailbox.server.calls.clear()

    assert mailbox.sweep().fetched == 1
    assert [call.uids for call in mailbox.server.calls.matching("fetch_messages")] == [(1,)]

    for _ in range(2):
        mailbox.server.calls.clear()
        assert mailbox.sweep() == Linked(ACCOUNT)
        commands = [call.command for call in mailbox.server.calls if call.command is not None]
        assert commands == ["LIST", *["STATUS"] * len(FOLDERS), "LOGOUT"]


def test_a_link_skips_a_folder_the_server_wont_open_and_tries_again(mailbox: Mailbox) -> None:
    """A folder the server won't open is left for the next sweep, whose link fetches it: the
    copy stays unknown meanwhile, never only copy, and isn't recorded gone."""
    raw = letter("alpha", message_id=False)
    uid = mailbox.add("INBOX", raw)
    mailbox.sync()
    mailbox.archive()
    mailbox.server.expunge("INBOX", [uid])
    mailbox.add("Archive", raw)
    assert mailbox.sync().swept
    mailbox.server.fail("examine", folder="Archive", error=ImapCommandError)

    linked = mailbox.link()

    assert (linked.copies, linked.fetched) == (0, 0)
    assert [folder for folder, _ in linked.skipped] == ["Archive"]
    assert ("vault", "INBOX", "▣", "server copy unknown") in mailbox.hits("alpha")
    assert mailbox.record_gone() == ServerGone()
    assert mailbox.link().copies == 1
    assert mailbox.hits("alpha") == [("server", "Archive", "▣", "")]


def test_a_message_the_server_refuses_ends_no_later_batch_of_its_folder(mailbox: Mailbox) -> None:
    """In a folder's first batch, the server refuses one message and sends the other; the next
    batch's messages left the folder after the sync, so it sends nothing of them, and refuses
    nothing. That ends neither the folder nor its link: the batch after holds the copy's bytes,
    and is linked, and the folder is left in part for the next sweep, for the refusal."""
    raw = letter("alpha", message_id=False)
    uid = mailbox.add("INBOX", raw)
    mailbox.sync()
    mailbox.archive()
    mailbox.server.expunge("INBOX", [uid])
    for token in ("bravo", "delta", "gamma", "kappa"):  # Of the copy's size, without an id.
        mailbox.add("Archive", raw.replace(b"alpha", token.encode()))
    mailbox.add("Archive", raw)
    assert mailbox.sync().swept
    mailbox.server.expunge("Archive", [3, 4])  # Gone since the sync.
    for nth in (1, 2):  # The first batch, then its first message alone.
        mailbox.server.fail("fetch_messages", folder="Archive", nth=nth, error=ImapCommandError)

    with mailbox.server.connect() as session, attach_vault(mailbox.cache, mailbox.vault):
        linked = link_by_bytes(session, mailbox.cache, mailbox.vault_db, ACCOUNT, batch_size=2)

    assert (linked.copies, linked.fetched) == (1, 2)
    assert [(folder, why.partition(":")[0]) for folder, why in linked.skipped] == [
        ("Archive", "the server refused to send some of them")
    ]
    assert mailbox.hits("alpha") == [("server", "Archive", "▣", "")]


# --- Archiving bytes the vault holds in another folder (#90) -------------------------------------


@pytest.mark.parametrize("message_id", [True, False], ids=["message-id", "no-message-id"])
@pytest.mark.parametrize(
    ("target", "detail"), [("Archive", ""), ("Trash", "server copy in Trash")], ids=str
)
def test_archiving_the_folder_another_client_moved_mail_to_links_it_with_no_second_file(
    mailbox: Mailbox, target: str, detail: str, message_id: bool
) -> None:
    """Another client moves an archived message to another folder, or to Trash, and no link by
    bytes runs. Archiving the folder it moved to writes no file: it journals a done item that
    links the message's new UID to its vault copy, so it shows once, in your vault, and nothing
    is left to archive. Mail with a Message-ID keeps its identity, so it showed so before."""
    raw = letter("alpha", message_id=message_id)
    uid = mailbox.add("INBOX", raw)
    mailbox.sync()
    mailbox.archive()
    mailbox.server.expunge("INBOX", [uid])  # Another client's MOVE: a new UID in the target.
    moved = mailbox.add(target, raw)
    assert mailbox.sync().swept
    files = vault_files(mailbox)
    ((copy,),) = mailbox.vault_db.execute("SELECT id FROM messages").fetchall()
    shown = [("server", target, "▣", detail)]
    if message_id:
        assert mailbox.hits("alpha") == shown

    mailbox.archive(folder=target)

    assert vault_files(mailbox) == files
    items = mailbox.vault_db.execute(
        "SELECT folder, uidvalidity, uid, state, message FROM job_items "
        "WHERE job_id = (SELECT max(id) FROM jobs)"
    ).fetchall()
    ((uidvalidity,),) = mailbox.cache.execute(
        "SELECT uidvalidity FROM folders WHERE name = ?", (target,)
    ).fetchall()
    assert items == [(target, uidvalidity, moved, "done", copy)]
    assert mailbox.hits("alpha") == shown
    assert journal(mailbox) == [(ARCHIVE, "done", 1), (ARCHIVE, "done", 1)]
    plan = start_archive(mailbox.vault, mailbox.vault_db, mailbox.cache, ACCOUNT, folder=target)
    assert (plan.job, plan.matched) == (None, 1)


def test_an_archive_that_links_by_bytes_changes_nothing_on_the_server_nor_any_file(
    mailbox: Mailbox,
) -> None:
    """Archiving a message another client moved, with a Message-ID, and one it copied, without
    one, sends only read-only commands and fetches with BODY.PEEK[], so no flag changes, \\Seen
    included. No vault file is written, renamed or removed, and no vault row changes: only the
    journal does, with a done item for each that links it to its copy (#90)."""
    alpha, bravo = letter("alpha"), letter("bravo", message_id=False)
    uid = mailbox.add("INBOX", alpha)
    mailbox.add("INBOX", bravo)
    mailbox.sync()
    mailbox.archive()
    mailbox.server.expunge("INBOX", [uid])
    mailbox.add("Archive", alpha)  # Moved.
    mailbox.add("Archive", bravo)  # Copied: still in INBOX too.
    assert mailbox.sync().swept
    mail, files = server_mail(mailbox), vault_files(mailbox)
    messages = mailbox.vault_db.execute("SELECT * FROM messages ORDER BY id").fetchall()
    jobs = mailbox.vault_db.execute("SELECT max(id) FROM jobs").fetchone()[0]
    mailbox.server.calls.clear()

    mailbox.archive(folder="Archive")

    methods = {call.method for call in mailbox.server.calls}
    assert methods <= {"examine", "fetch_messages", "logout"}, methods
    assert server_mail(mailbox) == mail
    assert vault_files(mailbox) == files
    assert mailbox.vault_db.execute("SELECT * FROM messages ORDER BY id").fetchall() == messages
    added = mailbox.vault_db.execute(
        "SELECT j.kind, j.state, i.state, i.message FROM jobs j "
        "JOIN job_items i ON i.job_id = j.id WHERE j.id > ? ORDER BY i.uid",
        (jobs,),
    ).fetchall()
    assert added == [(ARCHIVE, "done", "done", row) for row, *_ in messages]
    assert mailbox.hits("alpha") == [("server", "Archive", "▣", "")]
    assert sorted(mailbox.hits("bravo")) == [("server", "Archive", "▣", ""), VAULT]


# --- Ground truth: only copy against what the server holds --------------------------------------

#: The folders of the mailbox the ground-truth test moves mail between.
FOLDERS = ("INBOX", "Archive", "Trash")


def on_the_server(box: Mailbox) -> set[str]:
    """Read the sha256 of every message the fake server holds, in any folder."""
    found: set[str] = set()
    with box.server.connect() as session:
        for folder in FOLDERS:
            session.examine(folder)
            uids = session.search_all_uids()
            found |= {hashlib.sha256(raw.data).hexdigest() for raw in session.fetch_messages(uids)}
    return found


def where_it_is(box: Mailbox, raw: bytes) -> tuple[str, int] | None:
    """Find a message on the fake server by its bytes: its folder and UID, or None."""
    with box.server.connect() as session:
        for folder in FOLDERS:
            session.examine(folder)
            for message in session.fetch_messages(session.search_all_uids()):
                if message.data == raw:
                    return folder, message.uid
    return None


def shuffled_by_another_client(box: Mailbox, messages: list[bytes], rng: random.Random) -> None:
    """Move, trash, delete or leave each message at random, as another mail client would."""
    for raw in messages:
        action = rng.choice(("stay", "move", "trash", "delete", "back", "stay"))
        place = where_it_is(box, raw)
        if place is None or action == "stay":
            continue
        folder, uid = place
        box.server.expunge(folder, [uid])
        if action == "move":
            box.add(rng.choice([name for name in ("INBOX", "Archive") if name != folder]), raw)
        elif action == "trash":
            box.add("Trash", raw)
        elif action == "back":
            box.add(rng.choice(("INBOX", "Archive")), raw)


def recorded_gone(box: Mailbox) -> set[int]:
    """Record which vault copies the server no longer has, as the CLI's sync does.

    Returns:
        The vault rows it recorded gone that weren't before.
    """

    def gone() -> set[int]:
        return {
            row_id
            for row_id, at in box.vault_db.execute("SELECT id, server_gone_at FROM messages")
            if at is not None
        }

    before = gone()
    box.record_gone()
    return gone() - before


def only_copies_hold_up(box: Mailbox, recorded: Iterable[int] = ()) -> int:
    """Check every vault copy shown as only copy, and each just recorded gone, against the fake
    server's own contents.

    Args:
        box: The mailbox.
        recorded: The vault rows the last record_server_gone() recorded gone (recorded_gone()).

    Returns:
        How many only copies there are.
    """
    truth = on_the_server(box)
    rows = box.vault_db.execute(
        "SELECT id, sha256 FROM messages WHERE missing_since IS NULL"
    ).fetchall()
    with attach_vault(box.cache, box.vault):
        states = vault_row_states(box.cache, [row_id for row_id, _ in rows])
        listed = {hit.id for hit in search(box.cache, "state:only", limit=1000).hits}
    only = {row_id for row_id, _ in rows if states[row_id].place is Place.ONLY_COPY}
    on_server = {row_id for row_id, digest in rows if digest in truth}
    assert only & on_server == set()
    assert set(recorded) & on_server == set()
    assert listed == only
    return len(only)


@pytest.mark.parametrize("seed", range(8))
def test_only_copy_agrees_with_what_the_server_holds(tmp_path: Path, seed: int) -> None:
    """Ground truth for D9, invariant 3: after another client moves, trashes and deletes mail at
    random, with and without Message-IDs, across a renumbering and archives in between, no
    message the server holds, byte for byte, ever shows as only copy."""
    rng = random.Random(seed)  # noqa: S311 - test data, not secrets
    box = Mailbox(tmp_path)
    try:
        # Lengths in three groups, so that some messages without a Message-ID look alike.
        messages = [
            letter(f"m{seed:02d}x{number:02d}" + "z" * (number % 3), message_id=number % 2 == 0)
            for number in range(14)
        ]
        for raw in messages:
            box.add(rng.choice(("INBOX", "Archive")), raw)
        box.sync()
        box.archive()
        gone = where_it_is(box, messages[0])  # It has a Message-ID: only copy, once gone.
        assert gone is not None
        box.server.expunge(gone[0], [gone[1]])
        found = 0
        for round_number in range(3):
            shuffled_by_another_client(box, messages[1:], rng)
            if round_number == 1:
                box.server.reset_uidvalidity(rng.choice(FOLDERS))
            assert box.sync().swept
            found += only_copies_hold_up(box, recorded_gone(box))
            if rng.random() < 0.5:
                box.archive()
                found += only_copies_hold_up(box)
        assert found
    finally:
        box.close()


@pytest.mark.parametrize("seed", range(8))
def test_only_copy_agrees_with_the_server_when_a_reset_changes_sizes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seed: int
) -> None:
    """Ground truth again, on a server that reports another size for what it renumbered: another
    client moves, trashes and deletes mail at random, and a sweep sees it, twice; then the server
    renumbers one folder. No message it holds shows as only copy, or is recorded gone."""
    rng = random.Random(seed)  # noqa: S311 - test data, not secrets
    box = Mailbox(tmp_path)
    try:
        messages = [
            letter(f"r{seed:02d}x{number:02d}" + "z" * (number % 3), message_id=number % 2 == 0)
            for number in range(14)
        ]
        for raw in messages:
            box.add(rng.choice(("INBOX", "Archive")), raw)
        box.sync()
        box.archive()
        for _ in range(2):
            shuffled_by_another_client(box, messages, rng)
            assert box.sync().swept
            only_copies_hold_up(box, recorded_gone(box))
        box.server.reset_uidvalidity(rng.choice(FOLDERS))
        report_other_sizes(monkeypatch)
        assert box.sync().swept
        only_copies_hold_up(box, recorded_gone(box))
    finally:
        box.close()


def report_new_sizes_for(monkeypatch: pytest.MonkeyPatch, subjects: set[str]) -> None:
    """From now on, have the fake server report another RFC822.SIZE in the header rows of the
    messages with these subjects only, as a server that renumbered their folder might."""
    fetch_headers = FakeImapSession.fetch_headers

    def resized(session: FakeImapSession, uids: Iterable[int]) -> list[HeaderRow]:
        return [
            dataclasses.replace(row, size=row.size + 7) if row.envelope.subject in subjects else row
            for row in fetch_headers(session, uids)
        ]

    monkeypatch.setattr(FakeImapSession, "fetch_headers", resized)


@pytest.mark.parametrize("seed", range(6))
@pytest.mark.parametrize("when", ["seen", "unseen", "new-cache"])
def test_linked_mail_agrees_with_what_the_server_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str, seed: int
) -> None:
    """Ground truth for #78: another client moves, trashes and deletes mail at random, half of it
    without a Message-ID; then the server renumbers one folder, and reports new sizes for what
    it renumbered: after a sweep saw the moves, before any did, or with cache.db new, for a
    folder some of whose own mail is in the vault, which tells of the renumbering. After the
    next sweep and its link, every archived message the server holds shows once, in your vault,
    and no copy it holds is only copy, or recorded gone."""
    rng = random.Random(seed)  # noqa: S311 - test data, not secrets
    box = Mailbox(tmp_path)
    try:
        messages = {}
        for number in range(14):
            token = f"k{seed:02d}x{number:02d}" + "z" * (number % 3)
            messages[token] = letter(token, message_id=number % 2 == 0)
            home = FOLDERS[number] if number < 2 else rng.choice(FOLDERS[:2])  # Both have mail.
            box.add(home, messages[token])
        box.sync()
        box.archive()
        shuffled_by_another_client(box, list(messages.values()), rng)
        if when != "unseen":
            box.sweep()
            only_copies_hold_up(box, recorded_gone(box))
        folder = rng.choice(FOLDERS if when != "new-cache" else FOLDERS[:2])
        places = {token: where_it_is(box, raw) for token, raw in messages.items()}
        renumbered = {f"About {token}" for token, at in places.items() if at and at[0] == folder}
        box.server.reset_uidvalidity(folder)
        report_new_sizes_for(monkeypatch, renumbered)
        if when == "new-cache":
            box.cache.close()
            box.cache = connect(tmp_path / "new.db", CACHE)

        box.sweep()

        only_copies_hold_up(box, recorded_gone(box))
        for token, at in places.items():
            if at is not None:
                detail = "server copy in Trash" if at[0] == "Trash" else ""
                assert box.hits(token) == [("server", at[0], "▣", detail)], (token, folder)
    finally:
        box.close()


def test_a_gmail_label_removal_is_not_only_copy(gmail: Mailbox) -> None:
    """Removing INBOX's label leaves the message in All Mail: still in your vault."""
    gmail.add("INBOX", letter("alpha"), gm_msgid=101, labels={"Receipts"})
    gmail.sync()
    gmail.archive()
    all_mail = ("server", "[Gmail]/All Mail", "▣", "")
    assert gmail.hits("alpha") == [all_mail]

    gmail.server.set_labels(101, [])
    assert gmail.sync().swept

    assert gmail.hits("alpha") == [all_mail]
    assert gmail.hits("in:inbox alpha") == []
    assert gmail.hits("state:only") == []


def test_mail_moved_to_trash_stays_in_your_vault(mailbox: Mailbox) -> None:
    """In the server's Trash, still on the server: in your vault, server copy in Trash. Once
    Trash is emptied, a complete sweep makes it only copy."""
    uid = mailbox.add("INBOX", letter("alpha"))
    mailbox.sync()
    mailbox.archive()
    mailbox.server.expunge("INBOX", [uid])  # Another client moves it to Trash.
    in_trash = mailbox.add("Trash", letter("alpha"))
    assert mailbox.sync().swept

    assert mailbox.hits("alpha") == [("server", "Trash", "▣", "server copy in Trash")]
    assert mailbox.record_gone() == ServerGone()

    mailbox.server.expunge("Trash", [in_trash])
    assert mailbox.sync().swept
    assert mailbox.hits("alpha") == [("vault", "INBOX", "⊘", "")]


def test_gmail_mail_moved_to_trash_stays_in_your_vault(gmail: Mailbox) -> None:
    """Gmail moves a deleted message from All Mail to Trash, which sync sweeps."""
    uid = gmail.add("[Gmail]/All Mail", letter("alpha"), gm_msgid=101)
    gmail.sync()
    gmail.archive()
    gmail.server.expunge("[Gmail]/All Mail", [uid])  # Gmail's delete: to Trash.
    assert gmail.sync().swept

    assert gmail.hits("alpha") == [("server", "[Gmail]/Trash", "▣", "server copy in Trash")]

    with gmail.server.connect() as session:
        session.examine("[Gmail]/Trash")
        (trash_uid,) = session.search_all_uids()
    gmail.server.expunge("[Gmail]/Trash", [trash_uid])  # Trash emptied.
    assert gmail.sync().swept
    assert gmail.hits("alpha") == [("vault", "[Gmail]/All Mail", "⊘", "")]


def test_a_message_in_trash_and_another_folder_has_no_trash_detail(mailbox: Mailbox) -> None:
    """A copy outside Trash means the server has it: each copy shows plainly in your vault."""
    mailbox.add("INBOX", letter("alpha"))
    mailbox.add("Trash", letter("alpha"))
    mailbox.sync()
    mailbox.archive(folder="INBOX")

    assert sorted(mailbox.hits("alpha")) == [VAULT, ("server", "Trash", "▣", "")]


def test_an_account_that_expunges_makes_only_copy_at_once(mailbox: Mailbox) -> None:
    """Mail expunged without going through Trash is only copy after the next complete sweep."""
    uid = mailbox.add("INBOX", letter("alpha"))
    mailbox.sync()
    mailbox.archive()
    mailbox.server.expunge("INBOX", [uid])
    mailbox.sync()

    assert mailbox.hits("alpha") == [("vault", "INBOX", "⊘", "")]


def test_a_vault_copy_whose_file_is_missing_is_no_copy(mailbox: Mailbox) -> None:
    """rebuild-index's missing_since: the server's copy is server only, and once that is gone
    too, the message shows nowhere."""
    uid = mailbox.add("INBOX", letter("alpha"))
    mailbox.sync()
    mailbox.archive()
    for path in (mailbox.vault.root / MAILDIR).rglob("*.eml"):
        path.unlink()
    rebuild_index(mailbox.vault, mailbox.vault_db)

    assert mailbox.hits("alpha") == [SERVER]
    mailbox.server.expunge("INBOX", [uid])
    mailbox.sync()
    assert mailbox.hits("alpha") == []


def test_the_backup_flag_marks_any_place(mailbox: Mailbox) -> None:
    """A verified backup copy (•, set by #16) shows beside in your vault and only copy."""
    mailbox.add("INBOX", letter("alpha"))
    gone = mailbox.add("INBOX", letter("bravo"))
    mailbox.add("INBOX", letter("charlie"))
    mailbox.sync()
    mailbox.archive()
    mailbox.server.expunge("INBOX", [gone])
    mailbox.sync()
    with transaction(mailbox.vault_db):
        mailbox.vault_db.execute(
            "UPDATE messages SET backed_up_at = 1 WHERE message_id IN (?, ?)",
            ("<alpha@example.com>", "<bravo@example.com>"),
        )

    assert mailbox.hits("alpha") == [("server", "INBOX", "▣•", "")]
    assert mailbox.hits("bravo") == [("vault", "INBOX", "⊘•", "")]
    assert mailbox.hits("charlie") == [VAULT]
    assert sorted(mailbox.hits("state:backup")) == [
        ("server", "INBOX", "▣•", ""),
        ("vault", "INBOX", "⊘•", ""),
    ]
    assert mailbox.counts()["INBOX"].backed_up == 1


def test_an_unconfirmed_folder_hides_mail_without_an_identity(mailbox: Mailbox) -> None:
    """A directory rebuild-index recorded, that no server folder has confirmed, can't trace a
    message without a Message-ID: its server copy is unknown while the server has any message
    without one, of any size, and only copy once it has none."""
    uid = mailbox.add("INBOX", letter("alpha", message_id=False))
    other = mailbox.add("Archive", letter("unrelated-and-longer", message_id=False))
    mailbox.sync()
    mailbox.archive(folder="INBOX")
    mailbox.server.expunge("INBOX", [uid])
    mailbox.sync()
    with transaction(mailbox.vault_db):
        mailbox.vault_db.execute("UPDATE folders SET name = NULL")

    assert mailbox.hits("alpha") == [("vault", "INBOX", "▣", "server copy unknown")]
    assert mailbox.record_gone() == ServerGone()

    mailbox.server.expunge("Archive", [other])
    assert mailbox.sync().swept
    assert mailbox.hits("alpha") == [("vault", "INBOX", "⊘", "")]


def test_folder_counts_say_how_much_is_in_your_vault(mailbox: Mailbox) -> None:
    """Per folder: on the server, how many of those in the vault, and the vault's only copies
    and unknowns, each counted with set-based SQL."""
    uids = [mailbox.add("INBOX", letter(token)) for token in ("alpha", "bravo", "charlie")]
    mailbox.add("INBOX", letter("delta"))
    mailbox.add("Archive", letter("echo"))
    mailbox.sync()
    mailbox.archive(folder="INBOX")
    mailbox.server.expunge("INBOX", uids[:1])
    mailbox.add("INBOX", letter("foxtrot"))
    mailbox.sync()

    counts = mailbox.counts()
    swept = sweeps(mailbox.cache)[ACCOUNT].completed_at
    assert counts["INBOX"] == FolderCounts(
        ACCOUNT, "INBOX", messages=4, in_vault=3, only_copy=1, as_of=swept
    )
    assert counts["INBOX"].server_only == 1
    assert counts["Archive"] == FolderCounts(ACCOUNT, "Archive", messages=1, as_of=swept)
    assert counts["Trash"].messages == 0

    mailbox.server.expunge("INBOX", uids[1:2])
    mailbox.sync("INBOX")  # Dirty: the copies with no server copy are unknown, not only copy.
    counts = mailbox.counts()["INBOX"]
    assert (counts.messages, counts.in_vault, counts.only_copy, counts.unconfirmed) == (3, 2, 0, 2)


def test_state_rows_come_with_their_sweep(mailbox: Mailbox) -> None:
    """States are as of the last sweep: each account's time, and whether it still stands."""
    uid = mailbox.add("INBOX", letter("alpha"))
    assert sweeps(mailbox.cache) == {}
    mailbox.sync()
    sweep = sweeps(mailbox.cache)[ACCOUNT]
    assert sweep.complete and sweep.completed_at is not None

    mailbox.server.expunge("INBOX", [uid])
    mailbox.sync("INBOX")
    later = sweeps(mailbox.cache)[ACCOUNT]
    assert (later.completed_at, later.dirty, later.complete) == (sweep.completed_at, True, False)


def test_row_states_skip_rows_that_have_none(mailbox: Mailbox) -> None:
    """A row no longer present, or a vault row whose file is missing, has no state of its own."""
    uid = mailbox.add("INBOX", letter("alpha"))
    mailbox.add("INBOX", letter("bravo"))
    mailbox.sync()
    mailbox.archive()
    mailbox.server.expunge("INBOX", [uid])
    mailbox.sync()
    server_ids = [row_id for (row_id,) in mailbox.cache.execute("SELECT id FROM server_messages")]
    vault_ids = [row_id for (row_id,) in mailbox.vault_db.execute("SELECT id FROM messages")]
    with attach_vault(mailbox.cache, mailbox.vault):
        assert list(server_row_states(mailbox.cache, server_ids).values()) == [IN_VAULT]
        states = vault_row_states(mailbox.cache, vault_ids)
    assert sorted(states.values(), key=str) == [IN_VAULT, ONLY_COPY]


def test_without_a_vault_every_message_is_server_only(tmp_path: Path) -> None:
    """Before the first archive there's no vault: an empty one stands in."""
    server = FakeImapServer()
    server.add_message("INBOX", letter("alpha"), internal_date=WHEN)
    cache = connect(tmp_path / "cache.db", CACHE)
    try:
        with server.connect() as session:
            sync_account(session, cache, ACCOUNT)
        with attach_vault(cache, None):
            assert [hit.state for hit in search(cache, "alpha").hits] == [SERVER_ONLY]
            assert folder_counts(cache, ACCOUNT)[0].in_vault == 0
        schemas = {name for _, name, _ in cache.execute("PRAGMA database_list")}
        assert "vault" not in schemas  # Detached again.
    finally:
        cache.close()


# --- The SQL agrees with the rule ---------------------------------------------------------------


def generated_mailbox(root: Path, shape: AccountShape, *, seed: int) -> Mailbox:
    """A mailbox filled with the demo generator's mail, synced and archived whole.

    Args:
        root: Where its cache and vault go.
        shape: The account's shape.
        seed: The generator's seed.

    Returns:
        The mailbox.
    """
    box = Mailbox(root)
    box.server, _ = generated_server(shape, seed=seed)
    box.sync()
    box.archive()
    return box


@pytest.mark.parametrize("shape", list(AccountShape), ids=str)
def test_state_filters_agree_with_each_hits_state(tmp_path: Path, shape: AccountShape) -> None:
    """Over a generated mailbox, archived, with mail gone, some in Trash, and a folder
    renumbered, state: finds exactly the hits whose state says so, and every message appears
    once."""
    box = generated_mailbox(tmp_path, shape, seed=11)
    try:
        rows = box.cache.execute(
            "SELECT f.name, s.uid FROM server_messages s JOIN folders f ON f.id = s.folder_id "
            "WHERE f.special_use IS NOT '\\Trash' ORDER BY s.id"
        ).fetchall()
        for name, uid in rows[::7]:
            box.server.expunge(name, [uid])  # On Gmail, from All Mail to Trash.
        for name, uid in rows[3::50]:
            box.add(name, letter(f"later{uid}"))  # Not archived.
        assert box.sync().swept
        trash = box.server.special_folder("\\Trash")
        with box.server.connect() as session:
            session.examine(trash)
            emptied = session.search_all_uids()[::2]
        box.server.expunge(trash, emptied)  # Deleted for good.
        assert box.sync().swept
        box.record_gone()  # As the CLI's sync does after each complete sweep.
        box.server.reset_uidvalidity(rows[1][0])  # Renumbered, after some of it left.
        assert box.sync().swept
        box.record_gone()
        with transaction(box.vault_db):
            box.vault_db.execute("UPDATE messages SET backed_up_at = 1 WHERE id % 5 = 0")

        with attach_vault(box.cache, box.vault):
            index_vault(box.cache, box.vault)
            every = search(box.cache, "-zzzzqqqq", limit=100_000)
            assert not every.more
            hits = {(hit.kind, hit.id): hit.state for hit in every.hits}
            assert len(hits) == len(every.hits)
            for place in Place:
                found = search(box.cache, f"state:{place}", limit=100_000).hits
                found_keys = {(hit.kind, hit.id) for hit in found}
                assert found_keys == {key for key, state in hits.items() if state.place is place}
            backed = search(box.cache, "state:backup", limit=100_000).hits
            assert {(hit.kind, hit.id) for hit in backed} == {
                key for key, state in hits.items() if state.backup
            }
        assert {state.place for state in hits.values()} == set(Place)
        (present,) = box.cache.execute(
            "SELECT count(*) FROM server_messages WHERE present = 1"
        ).fetchone()
        assert sum(kind == "server" for kind, _ in hits) == present
    finally:
        box.close()


def test_server_gone_matches_only_copy(tmp_path: Path) -> None:
    """After a complete sweep, server_gone_at is set on exactly the vault rows shown as only
    copy, at the sweep's time."""
    box = generated_mailbox(tmp_path, AccountShape.IMAP, seed=5)
    try:
        rows = box.cache.execute(
            "SELECT f.name, s.uid FROM server_messages s JOIN folders f ON f.id = s.folder_id "
            "ORDER BY s.id"
        ).fetchall()
        for name, uid in rows[::9]:
            box.server.expunge(name, [uid])
        assert box.sync().swept

        gone = box.record_gone()
        with attach_vault(box.cache, box.vault):
            only = {hit.id for hit in search(box.cache, "state:only", limit=100_000).hits}
        marked = {
            row_id
            for (row_id,) in box.vault_db.execute(
                "SELECT id FROM messages WHERE server_gone_at IS NOT NULL"
            )
        }
        assert gone.gone == len(only) > 0
        assert marked == only
        stamps = {at for (at,) in box.vault_db.execute("SELECT server_gone_at FROM messages")}
        assert stamps == {None, sweeps(box.cache)[ACCOUNT].completed_at}
    finally:
        box.close()


def test_the_sql_fragments_are_never_null(mailbox: Mailbox) -> None:
    """Each state fragment says yes or no for every row, so a negated state: never hides a row."""
    mailbox.add("INBOX", letter("alpha"))
    mailbox.add("INBOX", letter("bravo", message_id=False))
    mailbox.sync()
    mailbox.archive()
    from mail_archive.core import state

    fragments = {
        name: getattr(state, name)
        for name in dir(state)
        if name.startswith(("SERVER_", "VAULT_"))
        and name != "VAULT_SCHEMA"
        and name != "VAULT_FOLDER_NAME"
        and name != "VAULT_PAGES_KIB"
    }
    with attach_vault(mailbox.cache, mailbox.vault):
        for name, sql in fragments.items():
            if name.startswith("SERVER_"):
                values = mailbox.cache.execute(
                    f"SELECT {sql} FROM server_messages s JOIN folders f ON f.id = s.folder_id"  # noqa: S608
                ).fetchall()
            else:
                values = mailbox.cache.execute(
                    f"SELECT {sql} FROM vault.messages v "  # noqa: S608
                    "JOIN vault.folders vf ON vf.id = v.folder_id"
                ).fetchall()
            assert values and all(value in (0, 1) for (value,) in values), name
    assert json.dumps(sorted(fragments))  # Every fragment was checked.


#: The ways a vault copy of a server row is found, in the order state's builder gives them.
WAYS = ("identity", "provenance", "journal", "message-id")


def found_by(mailbox: Mailbox) -> dict[int, tuple[tuple[int, ...], frozenset[str]]]:
    """Test each of INBOX's present server rows for a vault copy by the List's test, by its
    orders Explorer reads a level by, and by each of its ways on its own.

    Returns:
        For each row, by its UID: what SERVER_IN_VAULT, SERVER_IN_VAULT_PROVENANCE_FIRST and
        SERVER_IN_VAULT_IDENTITY_FIRST say, and the ways that find a copy.
    """
    from mail_archive.core import state

    ways = state._server_copy_ways("v.missing_since IS NULL")
    orders = (
        state.SERVER_IN_VAULT,
        state.SERVER_IN_VAULT_PROVENANCE_FIRST,
        state.SERVER_IN_VAULT_IDENTITY_FIRST,
    )
    assert ways[:2] == (state.SERVER_IN_VAULT_BY_IDENTITY, state.SERVER_IN_VAULT_BY_PROVENANCE)
    statement = (
        f"SELECT s.uid, {', '.join([*orders, *ways])} "  # noqa: S608
        "FROM server_messages s JOIN folders f ON f.id = s.folder_id "
        "WHERE f.name = 'INBOX' AND s.present = 1"
    )
    with attach_vault(mailbox.cache, mailbox.vault):
        rows = mailbox.cache.execute(statement).fetchall()
    return {
        uid: (
            tuple(each[: len(orders)]),
            frozenset(way for way, hit in zip(WAYS, each[len(orders) :], strict=True) if hit),
        )
        for uid, *each in rows
    }


def test_explorers_orders_of_the_in_vault_test_find_what_the_lists_does(mailbox: Mailbox) -> None:
    """Explorer's orders of the in-vault test (#227), provenance or identity first, say what the
    List's says for every server row: one whose copy only its identity finds, only provenance,
    only the journal or only its Message-ID; one that several ways find; one whose copy's file
    is missing; and one with no copy. So they do while the vault holds no copy that only a
    Message-ID can find, when that way's lookup is skipped, and once it holds one."""
    tokens = ("identity", "provenance", "journal", "message-id", "several", "missing")
    uids = {token: mailbox.add("INBOX", letter(token)) for token in tokens}
    mailbox.sync()
    mailbox.archive()
    uids["none"] = mailbox.add("INBOX", letter("none"))
    assert mailbox.sync().swept
    copies = dict(mailbox.vault_db.execute("SELECT uid, id FROM messages"))
    copy = {token: copies[uid] for token, uid in uids.items() if uid in copies}

    def change(token: str, columns: str, *, keep_item: bool = False) -> None:
        mailbox.vault_db.execute(
            f"UPDATE messages SET {columns} WHERE id = ?",  # noqa: S608 - the test's own
            (copy[token],),
        )
        if not keep_item:  # The archive's item would find it by its UID, as provenance does.
            mailbox.vault_db.execute("DELETE FROM job_items WHERE message = ?", (copy[token],))

    # Away from its UID, provenance can't find a copy; without its item, nor the journal;
    # without an identity, nor the identity; and without a Message-ID, nor that.
    with transaction(mailbox.vault_db):
        change("identity", "uid = uid + 1000")
        change("provenance", "identity = NULL, message_id = NULL")
        change("journal", "identity = NULL, message_id = NULL, uid = uid + 1000", keep_item=True)
        change("missing", "missing_since = 1", keep_item=True)
    expected = {
        "identity": {"identity"},
        "provenance": {"provenance"},
        "journal": {"journal"},
        "message-id": {"identity", "provenance", "journal"},
        "several": {"identity", "provenance", "journal"},
        "missing": set(),
        "none": set(),
    }
    found = found_by(mailbox)
    assert {token: set(found[uid][1]) for token, uid in uids.items()} == expected
    assert all(says == (bool(ways),) * 3 for says, ways in found.values())

    with transaction(mailbox.vault_db):  # A copy that only its Message-ID finds.
        change("message-id", "identity = NULL, uid = uid + 1000")
    expected["message-id"] = {"message-id"}
    found = found_by(mailbox)
    assert {token: set(found[uid][1]) for token, uid in uids.items()} == expected
    assert all(says == (bool(ways),) * 3 for says, ways in found.values())
