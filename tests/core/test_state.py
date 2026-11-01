"""Per-message state: the rule as a table of scenarios, then each transition of PLAN §5.4 for real.

The rule is :func:`message_state`, a pure function, tested first on its own. The rest builds
real mailboxes: the fake server, a sync into the header cache, archiving into a vault, then
what a search shows. Unknown is never absent (decisions D9, invariant 3).
"""

import dataclasses
import json
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from mail_archive.core.db import CACHE, connect, transaction
from mail_archive.core.imap import ImapCommandError
from mail_archive.core.jobs import run_archive, start_archive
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
from mail_archive.demo.fake_server import FakeImapServer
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
    Scenario("no identity, folder renumbered", [GONE], [KEPT], UNKNOWN, untraceable=True),
    Scenario(
        "no identity, recorded gone, then renumbered",
        [GONE],
        [KEPT],
        ONLY_COPY,
        untraceable=True,
        recorded_gone=True,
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
        untraceable=scenario.untraceable,
        recorded_gone=scenario.recorded_gone,
    )
    assert message_state(evidence) == scenario.expected


@pytest.mark.parametrize("bits", range(2**8))
def test_only_a_complete_sweep_with_nothing_unknown_makes_only_copy(bits: int) -> None:
    """For every combination of evidence: "only copy" needs a vault copy, no present server
    copy, the last complete sweep standing, and either an earlier sweep's record of the message
    gone or nothing that could hide a server copy."""
    names = [field.name for field in dataclasses.fields(Evidence)]
    evidence = Evidence(**{name: bool(bits >> place & 1) for place, name in enumerate(names)})
    state = message_state(evidence)
    only = (
        evidence.in_vault
        and not (evidence.on_server or evidence.in_trash)
        and evidence.swept
        and (evidence.recorded_gone or not (evidence.superseded or evidence.untraceable))
    )
    assert (state is not None and state.place is Place.ONLY_COPY) == only
    if state is not None:
        assert state.backup == (evidence.in_vault and evidence.backed_up)
        if state.place is not Place.IN_VAULT:
            assert state.detail is Detail.NONE
    else:
        assert not (evidence.in_vault or evidence.on_server or evidence.in_trash)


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
    message without a Message-ID, so its server copy stays unknown."""
    uid = mailbox.add("INBOX", letter("alpha", message_id=False))
    mailbox.sync()
    mailbox.archive()
    mailbox.server.expunge("INBOX", [uid])
    mailbox.sync()
    with transaction(mailbox.vault_db):
        mailbox.vault_db.execute("UPDATE folders SET name = NULL")

    assert mailbox.hits("alpha") == [("vault", "INBOX", "▣", "server copy unknown")]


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
    """Over a generated mailbox, archived, with mail gone, some in Trash and some renumbered,
    state: finds exactly the hits whose state says so, and every message appears once."""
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
