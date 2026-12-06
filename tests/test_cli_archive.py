"""The archive, doctor and rebuild-index commands, and the check that keeps account ids (D7)."""

import errno
import io
import os
import sqlite3
import stat
import subprocess
import sys
import textwrap
import time
import unicodedata
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from mail_archive import cli
from mail_archive import config as config_module
from mail_archive.cli import main
from mail_archive.config import (
    Account,
    ConfigError,
    FieldError,
    add_account,
    config_path,
    data_dir,
    default_vault,
    load_config,
    make_account,
    remove_account,
)
from mail_archive.core import bin as vault_bin
from mail_archive.core import vault as vault_module
from mail_archive.core.db import DatabaseError
from mail_archive.core.imap import ImapCommandError, ImapSession
from mail_archive.core.sync import LOCK_DIR
from mail_archive.core.vault import BIN, DB_FILE, MAILDIR, MARKER, open_vault, retired_accounts
from mail_archive.credentials import store_password
from mail_archive.demo.fake_server import FakeImapServer
from tests.conftest import Binds, MemoryKeyring, at_once, write_bind, write_fstab
from tests.core.test_bin import out_of_sight
from tests.messages import INVOICE, PLAIN, note
from tests.test_cli import answer_prompts
from tests.test_config import write_config

WHEN = datetime(2026, 9, 24, 7, 30, tzinfo=UTC)
ESC = chr(0x1B)
BEL = chr(0x07)
RLO = chr(0x202E)

WORK = """\
[[accounts]]
id = "work"
email = "jade@work.example"
host = "mail.work.example"
"""

PERSONAL = """\
[[accounts]]
id = "personal"
email = "jade@example.com"
host = "imap.gmail.com"
"""

#: What an archive says when it left out one message removed from the vault (#124, #181).
SKIPPED_ONE = (
    "  Skipped 1 message you removed from your vault, which the server still has; while the "
    "vault bin keeps it, mail-archive bin restore ID puts it back."
)


class Terminal:
    """A stand-in for stderr when it is a terminal, keeping what was written."""

    def __init__(self) -> None:
        """Start empty."""
        self.text = ""

    def isatty(self) -> bool:
        """Claim to be a terminal."""
        return True

    def write(self, text: str) -> int:
        """Keep what is written."""
        self.text += text
        return len(text)

    def flush(self) -> None:
        """Nothing to flush."""


@pytest.fixture
def servers(monkeypatch: pytest.MonkeyPatch) -> dict[str, FakeImapServer]:
    """Route each account's sessions to a fake server of its own.

    Returns:
        The servers by account id; tests add the ones they need.
    """
    found: dict[str, FakeImapServer] = {}

    def fake_session(account: Account) -> ImapSession:
        return found[account.id].connect()

    monkeypatch.setattr(cli, "open_session", fake_session)
    return found


@pytest.fixture
def work(servers: dict[str, FakeImapServer]) -> FakeImapServer:
    """The work account's server, with three messages in two folders, already synced.

    Returns:
        The server.
    """
    write_config(WORK)
    server = servers["work"] = FakeImapServer()
    server.add_folder("Archive")
    server.add_message("INBOX", PLAIN, flags={"\\Seen"}, internal_date=WHEN)
    server.add_message("INBOX", note(1), internal_date=WHEN)
    server.add_message("Archive", INVOICE, internal_date=WHEN)
    assert main(["sync"]) == 0
    return server


def vault_root() -> Path:
    """The vault the config names: ``~/MailArchive``, in the test's home."""
    return load_config(config_path(), default_vault=default_vault(), check_vault=False).vault


def cur_files() -> list[str]:
    """List the vault's message files."""
    root = vault_root() / MAILDIR
    return sorted(
        path.relative_to(root).as_posix() for path in root.rglob("*") if path.parent.name == "cur"
    )


# --- archive ----------------------------------------------------------------------------------


def test_archive_saves_every_message_and_says_what_it_did(
    work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """Each folder's count, then the total; the files land in the vault the config names."""
    capsys.readouterr()

    assert main(["archive", "--account", "work"]) == 0

    out = capsys.readouterr()
    assert out.out.splitlines() == [
        f"Archiving work (mail.work.example) into {vault_root()}: 3 messages, 1.3 KB",
        "  Archive: 1 archived",
        "  INBOX: 2 archived",
        "Archived work: 3 messages, 1.3 KB.",
    ]
    assert out.err == ""
    assert cur_files() == [
        "work/Archive/cur/1700000002-1:2,.eml",
        "work/INBOX/cur/1700000001-1:2,S.eml",
        "work/INBOX/cur/1700000001-2:2,.eml",
    ]
    assert (vault_root() / MAILDIR / "work/INBOX/cur/1700000001-1:2,S.eml").read_bytes() == PLAIN

    assert main(["archive", "--account", "work"]) == 0
    assert capsys.readouterr().out == (
        "Nothing to archive from work: the vault already holds all the mail that the last sync "
        "found there.\n"
    )


def test_archive_takes_a_folder_and_a_date_range(
    work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """--folder, --after and --before narrow what is archived (D18)."""
    work.add_message("INBOX", note(2), internal_date=datetime(2020, 5, 1, tzinfo=UTC))
    assert main(["sync"]) == 0
    assert (
        main(["archive", "--account", "work", "--folder", "inbox", "--before", "2021-01-01"]) == 0
    )
    assert cur_files() == ["work/INBOX/cur/1700000001-3:2,.eml"]
    assert main(["archive", "--account", "work", "--after", "2026-09-01"]) == 0
    assert len(cur_files()) == 4


@pytest.mark.parametrize("day", ["2024-13-01", "yesterday", "2024-1-1", "20240101"])
def test_archive_takes_days_written_yyyy_mm_dd(
    work: FakeImapServer, capsys: pytest.CaptureFixture[str], day: str
) -> None:
    """Any other date is a usage error, which exits 2 before anything is archived."""
    capsys.readouterr()
    with pytest.raises(SystemExit) as raised:
        main(["archive", "--account", "work", "--after", day])
    assert raised.value.code == 2
    assert "isn't a day written YYYY-MM-DD" in capsys.readouterr().err
    assert not (vault_root() / MAILDIR).exists()


@pytest.mark.parametrize("before", ["2024-01-01", "2023-06-01"])
def test_archive_needs_after_to_come_before_before(
    work: FakeImapServer, capsys: pytest.CaptureFixture[str], before: str
) -> None:
    """A range that holds no day at all is a usage error too."""
    capsys.readouterr()
    assert main(["archive", "--account", "work", "--after", "2024-01-01", "--before", before]) == 2
    assert "--after must be a day before --before" in capsys.readouterr().err
    assert not (vault_root() / MAILDIR).exists()


def test_archive_before_any_sync_says_to_sync_first(
    servers: dict[str, FakeImapServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """The archive works from the header cache, so it needs a sync; no vault is made yet."""
    write_config(WORK)
    servers["work"] = FakeImapServer()
    assert main(["archive", "--account", "work"]) == 1
    assert "run mail-archive sync --account work" in capsys.readouterr().err
    assert not vault_root().exists()
    assert len(servers["work"].calls) == 0


def test_archive_of_an_unknown_folder_names_the_ones_there_are(
    work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """A folder sync never found is refused, listing the folders that can be archived."""
    capsys.readouterr()
    assert main(["archive", "--account", "work", "--folder", "Receipts"]) == 1
    assert capsys.readouterr().err == (
        "mail-archive: error: work: the last sync found no folder 'Receipts'; sync again, or "
        "choose one of: Archive, INBOX\n"
    )


def test_gmail_archives_from_all_mail_only(
    servers: dict[str, FakeImapServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """INBOX and labels are views of All Mail, so --folder can only name All Mail (D2)."""
    write_config(PERSONAL)
    server = servers["personal"] = FakeImapServer(gmail=True)
    server.add_message("INBOX", PLAIN, labels={"Receipts"}, internal_date=WHEN)
    assert main(["sync"]) == 0
    capsys.readouterr()
    for folder in ("INBOX", "Receipts", "[Gmail]/Trash"):
        assert main(["archive", "--account", "personal", "--folder", folder]) == 1
        err = capsys.readouterr().err
        assert "on Gmail, each message is archived once, from All Mail" in err
        assert "--folder '[Gmail]/All Mail'" in err
    assert main(["archive", "--account", "personal", "--folder", "[Gmail]/All Mail"]) == 0
    assert cur_files() == ["personal/[Gmail]/All Mail/cur/1700000003-1:2,.eml"]


def test_archive_shows_progress_on_a_terminal(
    work: FakeImapServer, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Progress goes to stderr, on one line that is rewritten and cleared at the end."""
    terminal = Terminal()
    monkeypatch.setattr(sys, "stderr", terminal)
    assert main(["archive", "--account", "work"]) == 0
    assert "\r  1 of 3 messages (Archive)" in terminal.text
    assert "3 of 3 messages (INBOX)" in terminal.text
    assert terminal.text.endswith("\r")


def test_archive_names_what_failed_and_exits_2(
    work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """Messages that couldn't be saved are named, with the server's reason, printed inert."""
    work.fail("examine", folder="Archive", error=ImapCommandError(f"NO {ESC}[31mgone{RLO}"))
    capsys.readouterr()
    assert main(["archive", "--account", "work"]) == 2
    out = capsys.readouterr()
    assert "  Archive: 1 failed" in out.out
    assert "Archived work: 2 messages, 518 bytes; 1 failed." in out.out
    assert out.err == (
        "mail-archive: warning: work: Archive, UID 1: the server won't open it: NO [31mgone\n"
    )


def test_a_lost_connection_exits_2_and_says_to_run_again(
    work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """What was saved stays saved, and the same command carries on."""
    work.fail("fetch_messages", nth=2)
    capsys.readouterr()
    assert main(["archive", "--account", "work"]) == 2
    err = capsys.readouterr().err
    assert "injected failure in fetch_messages; run the same command again to carry on" in err
    assert main(["archive", "--account", "work"]) == 0
    out = capsys.readouterr().out
    assert "Carrying on with archive job 1, which a run didn't finish." in out
    assert len(cur_files()) == 3


def test_interrupting_an_archive_exits_130_and_the_rerun_finishes_it(
    work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """Ctrl-C leaves the job to resume, and nothing is archived twice."""

    def interrupt() -> None:
        raise KeyboardInterrupt

    work.before("fetch_messages", interrupt, nth=2)
    assert main(["archive", "--account", "work"]) == 130
    assert len(cur_files()) == 1
    assert main(["archive", "--account", "work"]) == 0
    assert "Carrying on with archive job 1" in capsys.readouterr().out
    assert len(cur_files()) == 3


def test_a_folder_name_with_escape_sequences_prints_inert(
    servers: dict[str, FakeImapServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """Escape sequences, bidirectional controls and line breaks in a folder name reach the
    terminal inert, on one line, and its directory holds none of them."""
    write_config(WORK)
    server = servers["work"] = FakeImapServer()
    name = f"Bills{ESC}]0;owned{BEL}{RLO}fdp\nArchived work: 0 messages."
    server.add_folder(name)
    server.add_message(name, INVOICE, internal_date=WHEN)
    server.fail("fetch_messages", error=ImapCommandError(f"NO try\r\nagain{ESC}[2J"))
    assert main(["sync"]) == 0
    capsys.readouterr()
    assert main(["archive", "--account", "work"]) == 2
    assert main(["archive", "--account", "work"]) == 0
    assert main(["doctor"]) == 0
    captured = capsys.readouterr()
    for character in (ESC, BEL, RLO, "\r"):
        assert character not in captured.out + captured.err
    assert "  Bills]0;ownedfdp Archived work: 0 messages.: 1 archived" in captured.out
    assert captured.err == (
        "mail-archive: warning: work: Bills]0;ownedfdp Archived work: 0 messages., UID 1: the "
        "server refused the fetch: NO try again[2J\n"
    )
    assert cur_files() == [
        "work/Bills%1B]0;owned%07%E2%80%AEfdp%0AArchived work%3A 0 messages./cur/"
        "1700000002-1:2,.eml"
    ]


def test_a_second_archive_of_the_vault_exits_at_once(
    work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """While another process holds the vault, archive says so and stops, unconnected."""
    vault = open_vault(vault_root(), create=True)
    script = textwrap.dedent(
        f"""
        import sys
        from pathlib import Path
        from mail_archive.config import data_dir
        from mail_archive.core.vault import open_vault, vault_lock
        with vault_lock(data_dir() / {LOCK_DIR!r}, open_vault(Path({str(vault.root)!r}))):
            print("held", flush=True)
            sys.stdin.readline()
        """
    )
    holder = subprocess.Popen(  # noqa: S603 - this interpreter, on a fixed script
        [sys.executable, "-c", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    )
    work.calls.clear()
    try:
        assert holder.stdout is not None and holder.stdin is not None
        assert holder.stdout.readline().strip() == "held"
        started = time.monotonic()
        code = main(["archive", "--account", "work"])
        elapsed = time.monotonic() - started
        holder.stdin.write("\n")
        holder.stdin.flush()
        assert holder.wait(timeout=30) == 0
    finally:
        holder.kill()
        holder.wait()
        for stream in (holder.stdin, holder.stdout):
            if stream is not None:
                stream.close()
    assert code == 1
    assert elapsed < 5
    assert "another mail-archive command is using the vault" in capsys.readouterr().err
    assert len(work.calls) == 0
    assert main(["archive", "--account", "work"]) == 0


# --- doctor and rebuild-index -----------------------------------------------------------------


def test_doctor_reports_nothing_wrong_and_exits_0(
    work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """A vault just archived passes."""
    assert main(["archive", "--account", "work"]) == 0
    capsys.readouterr()
    assert main(["doctor"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"Checked 3 files in {vault_root()}, 1.3 KB.",
        "No problems found.",
    ]


def test_doctor_finds_a_modified_a_missing_and_an_orphan_file_and_exits_2(
    work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """Each problem is named by its path in the vault."""
    assert main(["archive", "--account", "work"]) == 0
    inbox = vault_root() / MAILDIR / "work" / "INBOX" / "cur"
    (inbox / "1700000001-1:2,S.eml").write_bytes(b"changed")
    (vault_root() / MAILDIR / "work" / "Archive" / "cur" / "1700000002-1:2,.eml").unlink()
    (inbox / "77-1:2,.eml").write_bytes(note(9))
    capsys.readouterr()
    assert main(["doctor"]) == 2
    assert capsys.readouterr().out.splitlines() == [
        f"Checked 2 files in {vault_root()}, 238 bytes.",
        "  missing: Maildir/work/Archive/cur/1700000002-1:2,.eml",
        "  changed: Maildir/work/INBOX/cur/1700000001-1:2,S.eml",
        "  not in vault.db: Maildir/work/INBOX/cur/77-1:2,.eml",
        "Found 3 problems: 1 missing, 1 changed, 1 not in vault.db.",
    ]


def test_doctor_carries_on_past_a_folder_it_cant_read(
    work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """With one folder's cur/ this user may not read, doctor names it, with why, and how many
    files vault.db records there, calls none of them missing, checks the other folder and the
    vault bin, and exits 2 (#218, acceptance criterion 1)."""
    assert main(["archive", "--account", "work"]) == 0
    stray = vault_root() / BIN / "99" / "stray.eml"  # Found only if the bin is checked too.
    stray.parent.mkdir(parents=True)
    stray.write_bytes(note(8))
    capsys.readouterr()

    with out_of_sight(vault_root() / MAILDIR / "work" / "INBOX" / "cur"):
        assert main(["doctor"]) == 2

    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith(f"Checked 1 file in {vault_root()}, ")
    assert lines[1:] == [
        "  can't be read: Maildir/work/INBOX/cur: Permission denied; vault.db records 2 files "
        "under it, not checked and not counted as missing",
        "The vault bin holds 0 entries, 0 bytes, left out of the check above:",
        "  not in vault.db: .bin/99/stray.eml",
        "Found 1 problem: 0 missing, 0 changed, 0 not in vault.db, 1 can't be read.",
        "Found 1 problem in the vault bin: 0 missing, 0 changed, 1 not in vault.db.",
    ]


def test_rebuild_index_stops_at_a_folder_it_cant_read_and_marks_nothing_missing(
    work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """rebuild-index can't tell a file it can't see from one that is gone, so with one folder's
    cur/ this user may not read, it stops, naming it, as it always has, and changes nothing:
    none of that folder's rows is marked missing (#218, acceptance criterion 2)."""
    assert main(["archive", "--account", "work"]) == 0
    cur = vault_root() / MAILDIR / "work" / "INBOX" / "cur"

    def rows() -> list[tuple]:
        with closing(open_vault(vault_root()).open_db()) as vault_db:
            return vault_db.execute("SELECT * FROM messages ORDER BY id").fetchall()

    before = rows()
    capsys.readouterr()

    with out_of_sight(cur):
        assert main(["rebuild-index"]) == 1

    assert capsys.readouterr().err == (
        f"mail-archive: error: [Errno {errno.EACCES}] Permission denied: '{cur}'\n"
    )
    assert rows() == before
    assert main(["doctor"]) == 0


def test_doctor_without_a_vault_says_so(capsys: pytest.CaptureFixture[str]) -> None:
    """doctor never makes a vault."""
    write_config(WORK)
    assert main(["doctor"]) == 1
    assert "there's no vault at" in capsys.readouterr().err
    assert not vault_root().exists()


def test_doctor_exits_at_once_with_a_fifo_at_the_marker(
    work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """A FIFO at the vault's marker, which a plain open would wait on until something opened
    it for writing, holding up every command that opens the vault, is refused at once: doctor
    exits with the error, naming the marker, and leaves it as it is (#309, acceptance
    criterion 1)."""
    assert main(["archive", "--account", "work"]) == 0
    marker = vault_root() / MARKER
    marker.unlink()
    os.mkfifo(marker)
    capsys.readouterr()

    assert at_once(lambda: main(["doctor"]), marker) == 1

    assert capsys.readouterr().err == (
        f"mail-archive: error: the vault's marker, {marker}, isn't a regular file, so it can't "
        "be read; if this is your vault, its marker was damaged: restore it from a backup of "
        'the vault, or write it again, as a file of two lines, format = 1 and id = "...", with '
        "any 32 lowercase hexadecimal digits for the id, which names nothing but the vault's "
        "lock\n"
    )
    assert stat.S_ISFIFO(marker.lstat().st_mode)


def test_rebuild_index_restores_a_deleted_vault_db(
    work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """A vault that lost vault.db refuses everything but rebuild-index, which restores it."""
    assert main(["archive", "--account", "work"]) == 0
    (vault_root() / DB_FILE).unlink()
    capsys.readouterr()
    assert main(["doctor"]) == 1
    assert "run mail-archive rebuild-index" in capsys.readouterr().err
    assert main(["archive", "--account", "work"]) == 1
    capsys.readouterr()

    assert main(["rebuild-index"]) == 0
    assert capsys.readouterr().out == (
        f"Rebuilt vault.db from 3 files in {vault_root()}: 3 records added, 0 updated, 0 missing.\n"
    )
    assert main(["doctor"]) == 0
    capsys.readouterr()
    assert main(["archive", "--account", "work"]) == 0  # Nothing archived twice.
    assert capsys.readouterr().out.splitlines() == [
        "Nothing to archive from work: the vault already holds all the mail that the last sync "
        "found there.",
        "  Filled in 3 vault records from the header cache, with what rebuild-index couldn't "
        "restore from the files, such as each message's size and date on the server.",
    ]
    assert len(cur_files()) == 3


def test_after_an_upgrade_an_archive_says_it_filled_in_gmail_conversation_ids(
    servers: dict[str, FakeImapServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """Gmail mail an earlier version archived gets its conversation id at the next archive, from
    the header cache, which says so in words of its own: rebuild-index never ran, and nothing
    else was filled in (#157). So does an archive that has mail to save."""
    write_config(PERSONAL)
    server = servers["personal"] = FakeImapServer(gmail=True)
    for gm_msgid, message in ((101, PLAIN), (102, INVOICE)):
        server.add_message("INBOX", message, gm_msgid=gm_msgid, internal_date=WHEN)
    assert main(["sync"]) == 0
    assert main(["archive", "--account", "personal"]) == 0
    with closing(open_vault(vault_root()).open_db()) as vault_db:
        vault_db.execute("UPDATE messages SET gm_thrid = NULL")  # As a vault.db from before 0012.
    capsys.readouterr()

    assert main(["archive", "--account", "personal"]) == 0

    assert capsys.readouterr().out.splitlines() == [
        "Nothing to archive from personal: the vault already holds all the mail that the last "
        "sync found there.",
        "  Filled in 2 vault records from the header cache, with the Gmail conversation ids an "
        "earlier version didn't keep.",
    ]
    with closing(open_vault(vault_root()).open_db()) as vault_db:
        vault_db.execute("UPDATE messages SET gm_thrid = NULL WHERE gm_msgid = 101")
    server.add_message("INBOX", note(1), gm_msgid=103, internal_date=WHEN)
    assert main(["sync"]) == 0
    capsys.readouterr()

    assert main(["archive", "--account", "personal"]) == 0

    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith(f"Archiving personal (imap.gmail.com) into {vault_root()}: 1 message,")
    assert out[1] == (
        "  Filled in 1 vault record from the header cache, with the Gmail conversation id an "
        "earlier version didn't keep."
    )
    assert not any("rebuild-index" in line for line in out)
    assert len(cur_files()) == 3


def test_rebuild_index_keeps_the_records_of_missing_and_changed_files(
    work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """It says what it kept and why, and exits 2 while a file is missing or changed."""
    assert main(["archive", "--account", "work"]) == 0
    inbox = vault_root() / MAILDIR / "work" / "INBOX" / "cur"
    (inbox / "1700000001-1:2,S.eml").write_bytes(b"changed")
    (vault_root() / MAILDIR / "work" / "Archive" / "cur" / "1700000002-1:2,.eml").unlink()
    capsys.readouterr()
    assert main(["rebuild-index"]) == 2
    assert capsys.readouterr().out.splitlines() == [
        "  changed since it was archived; its record keeps the checksum of the bytes the server "
        "sent: Maildir/work/INBOX/cur/1700000001-1:2,S.eml",
        "  missing; its record is kept, marked missing: "
        "Maildir/work/Archive/cur/1700000002-1:2,.eml",
        f"Rebuilt vault.db from 2 files in {vault_root()}: 0 records added, 0 updated, 1 missing.",
    ]
    assert main(["doctor"]) == 2  # Still reported: the records weren't changed to match.


def test_doctor_and_rebuild_index_follow_a_folder_renamed_in_case(
    work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """doctor names the rename, and rebuild-index records it."""
    assert main(["archive", "--account", "work"]) == 0
    account = vault_root() / MAILDIR / "work"
    (account / "Archive").rename(account / "archive")
    capsys.readouterr()
    assert main(["doctor"]) == 2
    out = capsys.readouterr().out
    assert (
        "  renamed: Maildir/work/Archive is Maildir/work/archive on disk; rebuild-index records "
        "the new name"
    ) in out
    assert out.endswith("Found 1 problem: 0 missing, 0 changed, 0 not in vault.db, 1 renamed.\n")
    assert main(["rebuild-index"]) == 0
    assert (
        "  renamed, with its folder's record, from Maildir/work/Archive to: Maildir/work/archive"
    ) in capsys.readouterr().out
    assert main(["doctor"]) == 0


def test_new_mail_after_vault_db_is_lost_goes_into_the_decomposed_directory(
    servers: dict[str, FakeImapServer],
) -> None:
    """On a disk that lists a composed folder name decomposed, as HFS+, exFAT and FAT32 do: after
    vault.db is lost and rebuilt, the next archive writes the folder's new mail into its own
    directory, and fetches nothing already there."""
    composed = unicodedata.normalize("NFC", "Caf" + chr(0xE9))
    write_config(WORK)
    server = servers["work"] = FakeImapServer()
    server.add_folder(composed)
    server.add_message(composed, PLAIN, internal_date=WHEN)
    server.add_message(composed, INVOICE, internal_date=WHEN)
    assert main(["sync"]) == 0
    assert main(["archive", "--account", "work"]) == 0
    account = vault_root() / MAILDIR / "work"
    decomposed = account / unicodedata.normalize("NFD", composed)
    (account / composed).rename(decomposed)  # How such a disk lists it.
    (vault_root() / DB_FILE).unlink()
    assert main(["rebuild-index"]) == 0
    server.add_message(composed, note(4), internal_date=WHEN)
    assert main(["sync"]) == 0
    server.calls.clear()

    assert main(["archive", "--account", "work"]) == 0

    assert [call.uids for call in server.calls.matching("fetch_messages")] == [(3,)]
    assert [path.name for path in account.iterdir()] == [decomposed.name]
    assert len(list((decomposed / "cur").iterdir())) == 3
    assert main(["doctor"]) == 0


def test_rebuild_index_runs_even_when_vault_db_cant_be_read(
    work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """rebuild-index skips the config's check against the vault, and says what to do; so does
    every command that does check, rather than just saying it can't read the file."""
    assert main(["archive", "--account", "work"]) == 0
    (vault_root() / DB_FILE).write_bytes(b"not a database, but long enough to look like one" * 3)
    capsys.readouterr()
    for command in (["rebuild-index"], ["doctor"], ["archive", "--account", "work"]):
        assert main(command) == 1
        err = capsys.readouterr().err
        assert "file is not a database" in err
        assert "move it aside, such as by renaming it vault.db.broken, and keep it" in err
    (vault_root() / DB_FILE).rename(vault_root() / "vault.db.broken")
    assert main(["rebuild-index"]) == 0
    assert main(["doctor"]) == 0
    write_config(HOME)  # A config the check refuses, since the vault holds work's mail.
    capsys.readouterr()
    assert main(["doctor"]) == 1
    assert "holds mail archived from account 'work'" in capsys.readouterr().err
    assert main(["rebuild-index"]) == 2  # It runs, and names the id the config leaves out.
    assert "The vault holds mail of 'work', which the config file doesn't list" in (
        capsys.readouterr().out
    )


def test_an_archive_with_nothing_matching_says_so(
    work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """No mail in the range is told apart from mail that is all in the vault already."""
    capsys.readouterr()
    assert main(["archive", "--account", "work", "--after", "2030-01-01"]) == 0
    assert capsys.readouterr().out == (
        "Nothing to archive from work: the last sync found no mail that matches.\n"
    )
    assert main(["archive", "--account", "work", "--folder", "Archive"]) == 0
    capsys.readouterr()
    assert main(["archive", "--account", "work", "--folder", "Archive"]) == 0
    assert capsys.readouterr().out == (
        "Nothing to archive from work: the vault already holds the 1 message that matches.\n"
    )


def test_an_archive_leaves_mail_removed_from_the_vault_alone_and_says_so(
    work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """Mail the user removed from the vault isn't saved again while the server has it (#124):
    the archive writes no file for it and says how many it skipped, for the account and for
    the folder, with how much of what matched the vault holds, as the TUI says, and the command
    line's way back while the vault bin keeps it (#181)."""
    assert main(["archive", "--account", "work"]) == 0
    vault = open_vault(vault_root())
    with closing(vault.open_db()) as vault_db:
        ((row,),) = vault_db.execute(
            "SELECT id FROM messages WHERE file_name = ?", ("1700000001-2:2,.eml",)
        ).fetchall()
        vault_bin.remove(vault, vault_db, row)
    kept = cur_files()
    assert len(kept) == 2
    capsys.readouterr()

    assert main(["archive", "--account", "work"]) == 0

    assert capsys.readouterr().out.splitlines() == [
        "Nothing to archive from work: the vault already holds 2 of the 3 messages that the last "
        "sync found there.",
        SKIPPED_ONE,
    ]
    assert main(["archive", "--account", "work", "--folder", "INBOX"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "Nothing to archive from work: the vault already holds 1 of the 2 messages that match.",
        SKIPPED_ONE,
    ]
    assert cur_files() == kept

    work.add_message("INBOX", note(2), internal_date=WHEN)
    assert main(["sync"]) == 0
    capsys.readouterr()

    assert main(["archive", "--account", "work"]) == 0

    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith(f"Archiving work (mail.work.example) into {vault_root()}: 1 message,")
    assert out[1] == SKIPPED_ONE
    assert len(cur_files()) == 3 and "work/INBOX/cur/1700000001-2:2,.eml" not in cur_files()


def test_an_archive_of_mail_all_removed_from_the_vault_names_the_way_back(
    work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """When everything that matched was removed from the vault, the vault holds none of it to
    count; mail-archive bin restore puts each entry back, after which an archive counts that
    message as the vault's and skips only the other (#181)."""
    assert main(["archive", "--account", "work"]) == 0
    vault = open_vault(vault_root())
    with closing(vault.open_db()) as vault_db:
        rows = vault_db.execute(
            "SELECT id FROM messages WHERE file_name LIKE '1700000001-%' ORDER BY id"
        ).fetchall()
        first, _ = [vault_bin.remove(vault, vault_db, row) for (row,) in rows]
    capsys.readouterr()

    assert main(["archive", "--account", "work", "--folder", "INBOX"]) == 0

    assert capsys.readouterr().out.splitlines() == [
        "Nothing to archive from work.",
        "  Skipped 2 messages you removed from your vault, which the server still has; while the "
        "vault bin keeps them, mail-archive bin restore ID puts one back.",
    ]
    assert main(["bin", "restore", str(first.id)]) == 0
    capsys.readouterr()
    assert main(["archive", "--account", "work", "--folder", "INBOX"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "Nothing to archive from work: the vault already holds 1 of the 2 messages that match.",
        SKIPPED_ONE,
    ]


def test_a_job_with_nothing_left_is_finished_without_logging_in(
    work: FakeImapServer, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run stopped after its last batch leaves a job with nothing pending: the next archive
    finishes it, and never connects to the server."""

    def interrupt_after_the_last_batch(*args: object, **kwargs: object) -> object:
        real_run(*args, **kwargs)
        raise KeyboardInterrupt

    real_run = cli.run_archive
    monkeypatch.setattr(cli, "run_archive", interrupt_after_the_last_batch)
    assert main(["archive", "--account", "work"]) == 130
    monkeypatch.setattr(cli, "run_archive", real_run)
    work.calls.clear()
    capsys.readouterr()
    assert main(["archive", "--account", "work"]) == 0
    assert "Nothing to archive from work" in capsys.readouterr().out
    assert len(work.calls) == 0


@pytest.fixture
def chicago(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Run in Chicago's time zone, six hours behind UTC in winter.

    Yields:
        Nothing; the zone is restored afterwards.
    """
    monkeypatch.setenv("TZ", "America/Chicago")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_dates_are_days_in_the_local_time_zone(
    servers: dict[str, FakeImapServer], chicago: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """--after 2024-01-01 starts at midnight in Chicago, 06:00 UTC (D18): mail the server got at
    03:00 UTC that day is the evening before there."""
    write_config(WORK)
    server = servers["work"] = FakeImapServer()
    server.add_message("INBOX", note(1), internal_date=datetime(2024, 1, 1, 3, 0, tzinfo=UTC))
    server.add_message("INBOX", note(2), internal_date=datetime(2024, 1, 1, 7, 0, tzinfo=UTC))
    server.add_message("INBOX", note(3), internal_date=datetime(2024, 1, 2, 7, 0, tzinfo=UTC))
    assert main(["sync"]) == 0
    assert (
        main(["archive", "--account", "work", "--after", "2024-01-01", "--before", "2024-01-02"])
        == 0
    )
    assert [path.split("/")[-1] for path in cur_files()] == ["1700000001-2:2,.eml"]
    assert cli._day("2024-01-01") == datetime(2024, 1, 1, 6, 0, tzinfo=UTC)


def test_rebuild_index_reports_what_it_couldnt_index(
    work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """Files that aren't the vault's are left out and named, and it exits 2."""
    assert main(["archive", "--account", "work"]) == 0
    (vault_root() / MAILDIR / "work" / "INBOX" / "cur" / "notes.txt").write_text("mine")
    capsys.readouterr()
    assert main(["rebuild-index"]) == 2
    assert "  left out, as not a vault file or a second file for one: " in capsys.readouterr().out


# --- Account ids can't change (D7) ------------------------------------------------------------


def test_a_config_missing_an_account_the_vault_holds_fails_to_load(
    work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """Changing an account's id is caught at load, naming the account, for every vault command."""
    assert main(["archive", "--account", "work"]) == 0
    write_config(WORK.replace('"work"', '"office"'))
    with pytest.raises(ConfigError, match="'work'") as raised:
        load_config(config_path(), default_vault=default_vault())
    assert "account id can't change once its mail is archived" in str(raised.value)
    capsys.readouterr()
    for command in (["sync"], ["archive", "--account", "office"], ["doctor"]):
        assert main(command) == 1
        assert "holds mail archived from account 'work'" in capsys.readouterr().err
    assert main(["account", "list"]) == 0  # The account commands still work, to put it right.
    write_config(WORK)
    assert main(["doctor"]) == 0


def test_the_check_goes_into_a_vault_it_cant_reach_once(
    servers: dict[str, FakeImapServer],
    work: FakeImapServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the vault on an automount point's drive that isn't plugged in, each look for a file
    in it waits for systemd's device timeout, and the check looked for vault.db, the marker and
    vault.db again, so sync and every other command waited three times before going on (#75).
    It goes into the vault's directory once, and looks no further when that fails, as nothing
    below it could be found either. Once the drive is back, it checks as
    before. The config names the account otherwise, so any other look into the vault would
    find its mail and fail the load."""
    assert main(["archive", "--account", "work"]) == 0
    write_config(WORK.replace('"work"', '"office"'))
    servers["office"] = work
    root = vault_root()
    entered: list[Path] = []

    def unplugged(directory: Path) -> None:
        entered.append(directory)
        raise FileNotFoundError(errno.ENOENT, "No such file or directory", str(directory))

    monkeypatch.setattr(vault_module, "_enter", unplugged)
    assert [
        account.id for account in load_config(config_path(), default_vault=default_vault()).accounts
    ] == ["office"]
    assert entered == [root]
    entered.clear()
    assert main(["sync"]) == 0
    assert entered == [root]

    monkeypatch.setattr(vault_module, "_enter", lambda directory: None)  # Plugged in again.
    with pytest.raises(ConfigError, match="holds mail archived from account 'work'"):
        load_config(config_path(), default_vault=default_vault())


def test_a_missing_config_file_with_a_vault_that_holds_mail_fails_too(
    work: FakeImapServer,
) -> None:
    """Deleting the config file doesn't get round the check."""
    assert main(["archive", "--account", "work"]) == 0
    load_config(config_path(), default_vault=default_vault(), check_vault=False).path.unlink()
    with pytest.raises(ConfigError, match="mail-archive account add --id work"):
        load_config(config_path(), default_vault=default_vault())


HOME = """\
[[accounts]]
id = "home"
email = "jade@home.example"
host = "mail.home.example"
"""

READD = ["account", "add", "--id", "work", "--email", "jade@work.example"]


def retired_rows() -> list[tuple[str, str, str]]:
    """Read the accounts vault.db records as retired."""
    with closing(sqlite3.connect(vault_root() / DB_FILE)) as connection:
        return connection.execute(
            "SELECT account, host, username FROM retired_accounts ORDER BY account"
        ).fetchall()


def vault_contents() -> dict[str, bytes]:
    """Read every file in the vault but vault.db and its journal."""
    root = vault_root()
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file() and not path.name.startswith(DB_FILE)
    }


@pytest.fixture
def typed_password(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run account add as a script would, answering its password prompt."""
    monkeypatch.setattr("sys.stdin", io.StringIO())
    monkeypatch.setattr("getpass.getpass", lambda prompt="": "secret")


def test_removing_an_account_whose_mail_is_in_the_vault_retires_its_id(
    work: FakeImapServer, memory_keyring: MemoryKeyring, capsys: pytest.CaptureFixture[str]
) -> None:
    """Its config entry and password go, its mail stays untouched, and vault.db retires the id."""
    assert main(["archive", "--account", "work"]) == 0
    store_password("work", "secret")
    before = vault_contents()
    capsys.readouterr()

    assert main(["account", "remove", "work"]) == 0

    assert capsys.readouterr().out.splitlines() == [
        f"Removed account 'work' from {config_path()}.",
        "Deleted its password from the keychain.",
        f"Its mail stays in the vault at {vault_root()}, and the id 'work' is retired: an "
        "account added with that id again, for the same user on the same server, carries on "
        "with it.",
    ]
    assert load_config(config_path(), default_vault=default_vault()).accounts == ()
    assert memory_keyring.passwords == {}
    assert vault_contents() == before
    assert len(cur_files()) == 3
    assert retired_rows() == [("work", "mail.work.example", "jade@work.example")]


def test_loading_skips_retired_ids(
    work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """Once the id is retired, the config no longer has to list it, and every command runs."""
    assert main(["archive", "--account", "work"]) == 0
    assert main(["account", "remove", "work"]) == 0
    assert load_config(config_path(), default_vault=default_vault()).accounts == ()
    capsys.readouterr()
    assert main(["doctor"]) == 0
    assert "No problems found." in capsys.readouterr().out


def test_an_id_neither_configured_nor_retired_still_fails(
    servers: dict[str, FakeImapServer],
) -> None:
    """Retiring one account excuses only that one: another left out still fails, named."""
    write_config(WORK + "\n" + HOME)
    for account in ("work", "home"):
        servers[account] = server = FakeImapServer()
        server.add_message("INBOX", note(len(account)), internal_date=WHEN)
    assert main(["sync"]) == 0
    assert main(["archive", "--account", "work"]) == 0
    assert main(["archive", "--account", "home"]) == 0
    assert main(["account", "remove", "work"]) == 0
    load_config(config_path(), default_vault=default_vault())
    write_config("")  # As if home's entry were deleted by hand.
    with pytest.raises(ConfigError) as raised:
        load_config(config_path(), default_vault=default_vault())
    assert "holds mail archived from account 'home'" in str(raised.value)
    assert "'work'" not in str(raised.value)


def test_adding_a_retired_id_again_resumes_it(
    work: FakeImapServer, typed_password: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """The account carries on with its mail, the id is no longer retired, and nothing repeats."""
    assert main(["archive", "--account", "work"]) == 0
    assert main(["account", "remove", "work"]) == 0
    capsys.readouterr()

    assert main([*READD, "--host", "mail.work.example"]) == 0

    out = capsys.readouterr().out
    assert (
        f"The id 'work' was retired; this account carries on with its mail in the vault at "
        f"{vault_root()}."
    ) in out
    assert retired_rows() == []
    assert [
        account.id for account in load_config(config_path(), default_vault=default_vault()).accounts
    ] == ["work"]
    assert main(["archive", "--account", "work"]) == 0
    assert "Nothing to archive from work" in capsys.readouterr().out
    assert len(cur_files()) == 3


def test_a_host_spelled_in_other_letter_case_is_the_same_server(
    work: FakeImapServer, typed_password: None
) -> None:
    """Host names ignore case, so the account comes back."""
    assert main(["archive", "--account", "work"]) == 0
    assert main(["account", "remove", "work"]) == 0
    assert main([*READD, "--host", "MAIL.Work.Example"]) == 0
    assert retired_rows() == []


@pytest.mark.parametrize(
    ("options", "given", "recorded"),
    [
        (["--host", "imap.other.example"], "imap.other.example", "mail.work.example"),
        (
            ["--host", "mail.work.example", "--username", "jade.n@work.example"],
            "jade.n@work.example",
            "jade@work.example",
        ),
    ],
    ids=["host", "username"],
)
def test_a_retired_id_comes_back_only_for_the_same_user_on_the_same_server(
    work: FakeImapServer,
    typed_password: None,
    memory_keyring: MemoryKeyring,
    capsys: pytest.CaptureFixture[str],
    options: list[str],
    given: str,
    recorded: str,
) -> None:
    """Another server or user under a retired id is refused, so two accounts' mail never mixes."""
    assert main(["archive", "--account", "work"]) == 0
    assert main(["account", "remove", "work"]) == 0
    capsys.readouterr()

    assert main([*READD, *options]) == 1

    err = capsys.readouterr().err
    assert "can't add account 'work': the id is retired" in err
    assert given in err and recorded in err
    assert "choose another id" in err
    assert load_config(config_path(), default_vault=default_vault()).accounts == ()
    assert retired_rows() == [("work", "mail.work.example", "jade@work.example")]
    assert memory_keyring.passwords == {}  # The password it was given isn't kept.


def test_the_library_retires_on_remove_and_resumes_on_add(work: FakeImapServer) -> None:
    """config.remove_account() and add_account() do it, for the TUI as for the CLI."""
    assert main(["archive", "--account", "work"]) == 0
    removed, returned = remove_account(
        "work", config_path(), lock_dir=data_dir() / LOCK_DIR, default_vault=default_vault()
    )
    (retired,) = retired_accounts(vault_root()).values()
    assert returned == retired
    assert (retired.account, retired.host, retired.username) == (
        "work",
        "mail.work.example",
        "jade@work.example",
    )
    assert add_account(removed, config_path(), default_vault=default_vault()) == retired
    assert retired_accounts(vault_root()) == {}
    home = make_account({"id": "home", "email": "a@b.example", "host": "h"})
    assert add_account(home, config_path(), default_vault=default_vault()) is None


def test_removing_an_account_records_its_own_address_apart_from_its_login(
    work: FakeImapServer,
) -> None:
    """vault.db records the address the entry wrote, as it wrote it, beside the login its mail
    came from, which only some servers make the address, for search's "me" (#223)."""
    write_config(WORK.replace("jade@work.example", "Jade@Work.example") + 'username = "jade"\n')
    assert main(["archive", "--account", "work"]) == 0
    assert main(["account", "remove", "work"]) == 0
    (retired,) = retired_accounts(vault_root()).values()
    assert (retired.host, retired.username, retired.email) == (
        "mail.work.example",
        "jade",
        "Jade@Work.example",
    )


def test_removing_an_account_with_no_mail_in_the_vault_retires_nothing(
    work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """An account never archived from just goes, as before; it has no mail to keep."""
    open_vault(vault_root(), create=True).open_db().close()
    capsys.readouterr()
    assert main(["account", "remove", "work"]) == 0
    assert "retired" not in capsys.readouterr().out
    assert retired_rows() == []


@pytest.mark.parametrize("problem", ["drive", "vault.db"])
def test_removing_an_account_needs_a_vault_it_can_check(
    work: FakeImapServer, tmp_path: Path, capsys: pytest.CaptureFixture[str], problem: str
) -> None:
    """Without the vault's records, remove can't tell whether to retire the id, so it refuses."""
    if problem == "drive":
        write_config(f'vault = "{tmp_path}/Volumes/Backup/MailArchive"\n' + WORK)
        expected = "if the vault is on an external drive, connect it"
    else:
        assert main(["archive", "--account", "work"]) == 0
        (vault_root() / DB_FILE).unlink()
        expected = "run mail-archive rebuild-index"
    capsys.readouterr()
    assert main(["account", "remove", "work"]) == 1
    assert expected in capsys.readouterr().err
    assert [
        account.id
        for account in load_config(
            config_path(), default_vault=default_vault(), check_vault=False
        ).accounts
    ] == ["work"]


def test_a_vault_db_that_cant_be_read_fails_the_check(work: FakeImapServer) -> None:
    """The check never passes because it couldn't look."""
    assert main(["archive", "--account", "work"]) == 0
    (vault_root() / DB_FILE).write_bytes(b"not a database, but long enough to look like one" * 3)
    with pytest.raises(ConfigError, match="can't be read"):
        load_config(config_path(), default_vault=default_vault())


def test_the_check_never_makes_a_vault_db(servers: dict[str, FakeImapServer]) -> None:
    """Loading the config only reads: a vault without vault.db stays without it."""
    write_config(WORK)
    open_vault(vault_root(), create=True)
    load_config(config_path(), default_vault=default_vault())
    assert not (vault_root() / DB_FILE).exists()


@pytest.fixture
def vault_db() -> Iterator[sqlite3.Connection]:
    """vault.db of the config's vault, made empty.

    Yields:
        Its connection.
    """
    write_config(WORK)
    with closing(open_vault(vault_root(), create=True).open_db()) as connection:
        yield connection


def test_a_vault_without_messages_passes_the_check(vault_db: sqlite3.Connection) -> None:
    """A vault that has folders recorded but no mail yet holds no account's mail."""
    assert load_config(config_path(), default_vault=default_vault()).accounts[0].id == "work"


# --- Retired ids on every path (the review of 7cfb642) ----------------------------------------

ORIGINAL = ("work", "mail.work.example", "jade@work.example")


def _drive_vault(tmp_path: Path, kind: str) -> tuple[Path, Path]:
    """Put the vault on a drive under tmp_path/Volumes, as a folder on it or behind a link.

    Args:
        tmp_path: The test's directory.
        kind: ``"folder"``, for ``vault = <drive>/MailArchive``; ``"link"``, for
            ``~/MailArchive`` linked to that folder; or ``"top"``, for the drive's top.

    Returns:
        The drive, and where it goes while unplugged.
    """
    drive = tmp_path / "Volumes" / "Backup"
    drive.mkdir(parents=True)
    if kind == "folder":
        write_config(f'vault = "{drive}/MailArchive"\n' + WORK)
    elif kind == "link":
        (drive / "MailArchive").mkdir()
        (Path.home() / "MailArchive").symlink_to(drive / "MailArchive")
        write_config(WORK)
    else:
        (drive / ".Trashes").mkdir()  # What macOS makes at a drive's top.
        write_config(f'vault = "{drive}"\n' + WORK)
    return drive, tmp_path / "Volumes" / "Unplugged"


@pytest.fixture
def drive_roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make tmp_path/Volumes the directory drives are mounted in, as /Volumes is."""
    monkeypatch.setattr(vault_module, "_DRIVE_ROOTS", (tmp_path / "Volumes",))


@pytest.mark.parametrize("kind", ["folder", "link", "top"])
def test_a_retired_id_added_again_while_its_drive_is_unplugged_is_caught_at_load(
    servers: dict[str, FakeImapServer],
    tmp_path: Path,
    typed_password: None,
    drive_roots: None,
    capsys: pytest.CaptureFixture[str],
    kind: str,
) -> None:
    """With the vault unplugged, account add can't see the retirement, so the load checks it.

    Once the drive is back, every command refuses the entry for another server, naming both,
    and the other server's mail never reaches the retired id's directories.
    """
    drive, unplugged = _drive_vault(tmp_path, kind)
    servers["work"] = server = FakeImapServer()
    server.add_message("INBOX", PLAIN, internal_date=WHEN)
    assert main(["sync"]) == 0
    assert main(["archive", "--account", "work"]) == 0
    assert main(["account", "remove", "work"]) == 0
    drive.rename(unplugged)
    assert main([*READD, "--host", "imap.other.example"]) == 0  # Nothing to check it against.
    unplugged.rename(drive)
    capsys.readouterr()

    with pytest.raises(ConfigError, match="is retired for user 'jade@work.example' on"):
        load_config(config_path(), default_vault=default_vault())
    servers["work"] = FakeImapServer()
    servers["work"].add_message("INBOX", note(7), internal_date=WHEN)
    for command in (["sync"], ["archive", "--account", "work"], ["doctor"]):
        assert main(command) == 1
        err = capsys.readouterr().err
        assert "account 'work' is user 'jade@work.example' on 'imap.other.example'" in err
        assert "'mail.work.example'" in err
    assert retired_rows() == [ORIGINAL]
    assert len(cur_files()) == 1


def test_a_retired_id_written_back_by_hand_for_another_server_is_caught_at_load(
    work: FakeImapServer,
) -> None:
    """A hand edit gets round account add, but not the load."""
    assert main(["archive", "--account", "work"]) == 0
    assert main(["account", "remove", "work"]) == 0
    write_config(WORK.replace("mail.work.example", "imap.other.example"))
    with pytest.raises(ConfigError, match="but its id is retired for user"):
        load_config(config_path(), default_vault=default_vault())


def test_a_retirement_is_never_taken_over_by_another_account(
    work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """An entry for another server under a retired id, which every command refuses, can be
    taken out with account remove: it never archived any mail, so it goes, and the record
    stays as it was, for the account whose mail the vault keeps under the id."""
    assert main(["archive", "--account", "work"]) == 0
    assert main(["account", "remove", "work"]) == 0
    write_config(WORK.replace("mail.work.example", "imap.other.example"))
    capsys.readouterr()
    assert main(["account", "remove", "work"]) == 0
    out = capsys.readouterr().out
    assert "The id 'work' stays retired for user 'jade@work.example' on 'mail.work.example'" in out
    assert "the entry removed, for user 'jade@work.example' on 'imap.other.example'" in out
    assert retired_rows() == [ORIGINAL]
    assert load_config(config_path(), default_vault=default_vault()).accounts == ()


@pytest.mark.parametrize(
    ("kind", "why"),
    [("link", "is a link to"), ("top", "is where drives are mounted")],
)
def test_remove_refuses_while_a_linked_or_drive_top_vault_is_unplugged(
    servers: dict[str, FakeImapServer],
    tmp_path: Path,
    drive_roots: None,
    memory_keyring: MemoryKeyring,
    capsys: pytest.CaptureFixture[str],
    kind: str,
    why: str,
) -> None:
    """Both look like no vault at all once the drive is gone, so remove can't tell, and refuses."""
    drive, unplugged = _drive_vault(tmp_path, kind)
    servers["work"] = server = FakeImapServer()
    server.add_message("INBOX", PLAIN, internal_date=WHEN)
    assert main(["sync"]) == 0
    assert main(["archive", "--account", "work"]) == 0
    store_password("work", "secret")
    drive.rename(unplugged)
    capsys.readouterr()

    assert main(["account", "remove", "work"]) == 1

    err = capsys.readouterr().err
    assert why in err and "connect it" in err and "point the vault key elsewhere" in err
    assert [
        account.id
        for account in load_config(
            config_path(), default_vault=default_vault(), check_vault=False
        ).accounts
    ] == ["work"]
    assert memory_keyring.passwords == {("mail-archive", "work"): "secret"}
    unplugged.rename(drive)
    assert main(["account", "remove", "work"]) == 0
    assert retired_rows() == [ORIGINAL]


def test_remove_refuses_a_vault_db_with_no_records(
    work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """A zero-byte vault.db reads as no records at all, not as no mail."""
    assert main(["archive", "--account", "work"]) == 0
    (vault_root() / DB_FILE).write_bytes(b"")
    capsys.readouterr()
    assert main(["account", "remove", "work"]) == 1
    err = capsys.readouterr().err
    assert "has no records" in err and "move it aside" in err
    assert [
        account.id
        for account in load_config(
            config_path(), default_vault=default_vault(), check_vault=False
        ).accounts
    ] == ["work"]


def test_remove_waits_for_an_archive_under_way(
    work: FakeImapServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before the account's first records commit, remove would find nothing to retire."""
    refused: list[str] = []
    real_run = cli.run_archive

    def remove_then_run(*args: object, **kwargs: object) -> object:
        try:
            remove_account(
                "work", config_path(), lock_dir=data_dir() / LOCK_DIR, default_vault=default_vault()
            )
        except ConfigError as error:
            refused.append(str(error))
        return real_run(*args, **kwargs)

    monkeypatch.setattr(cli, "run_archive", remove_then_run)
    assert main(["archive", "--account", "work"]) == 0
    assert len(refused) == 1
    assert "another mail-archive command is using the vault" in refused[0]
    assert [
        account.id for account in load_config(config_path(), default_vault=default_vault()).accounts
    ] == ["work"]


def test_an_archive_stops_if_its_account_was_removed_before_it_took_the_lock(
    work: FakeImapServer, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A remove between the archive's load of the config and its lock retires nothing, since the
    vault holds no mail of the account yet: the archive sees that once it holds the lock, and
    archives nothing, so no mail reaches the vault under an id neither listed nor retired."""
    real_lock = cli.vault_lock

    def remove_first(lock_dir: Path, vault: object) -> object:
        remove_account(
            "work", config_path(), lock_dir=data_dir() / LOCK_DIR, default_vault=default_vault()
        )
        return real_lock(lock_dir, vault)  # type: ignore[arg-type]

    monkeypatch.setattr(cli, "vault_lock", remove_first)
    capsys.readouterr()
    assert main(["archive", "--account", "work"]) == 1
    assert "the account was removed from, or changed in, the config file" in capsys.readouterr().err
    assert cur_files() == []
    assert load_config(config_path(), default_vault=default_vault()).accounts == ()


@pytest.mark.parametrize("left", ["a job", "files only"])
def test_files_without_rows_are_the_accounts_mail_too(
    work: FakeImapServer, capsys: pytest.CaptureFixture[str], left: str
) -> None:
    """A crash before an account's first rows leaves its job and files: both count as its mail,
    for the load and for remove, so the id can't pass to another account."""
    assert main(["archive", "--account", "work"]) == 0
    with closing(sqlite3.connect(vault_root() / DB_FILE)) as connection:
        connection.execute("PRAGMA foreign_keys = OFF")
        connection.execute("UPDATE job_items SET message = NULL")
        connection.execute("DELETE FROM messages")
        if left == "files only":
            connection.execute("DELETE FROM job_items")
            connection.execute("DELETE FROM jobs")
        connection.commit()
    write_config("")
    with pytest.raises(ConfigError, match="holds mail archived from account 'work'"):
        load_config(config_path(), default_vault=default_vault())
    write_config(WORK)
    assert main(["account", "remove", "work"]) == 0
    assert retired_rows() == [ORIGINAL]
    assert "the id 'work' is retired" in capsys.readouterr().out


def test_rebuild_index_names_the_ids_to_retire_again(
    work: FakeImapServer, typed_password: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """vault.db's retirements can't be rebuilt from the files; following what it says can."""
    assert main(["archive", "--account", "work"]) == 0
    assert main(["account", "remove", "work"]) == 0
    (vault_root() / DB_FILE).unlink()
    capsys.readouterr()

    assert main(["rebuild-index"]) == 2

    out = capsys.readouterr().out
    assert "The vault holds mail of 'work', which the config file doesn't list" in out
    assert "mail-archive account add --id work" in out
    assert "mail-archive account remove work" in out
    with pytest.raises(ConfigError, match="'work'"):
        load_config(config_path(), default_vault=default_vault())
    assert main([*READD, "--host", "mail.work.example"]) == 0
    assert main(["account", "remove", "work"]) == 0
    assert retired_rows() == [ORIGINAL]
    load_config(config_path(), default_vault=default_vault())
    assert main(["rebuild-index"]) == 0


@pytest.mark.parametrize(
    "host",
    [f"mail{ESC}]0;x{BEL}.example", f"mail.{RLO}elpmaxe", f"mail{chr(0x7F)}.example"],
    ids=["escape", "bidi", "delete"],
)
def test_a_server_name_must_print_as_itself(host: str) -> None:
    """Messages show server names, so one with a control character is refused (D20)."""
    with pytest.raises(FieldError, match="isn't a server name"):
        make_account({"id": "work", "email": "a@b.example", "host": host})


@pytest.mark.parametrize(
    "username",
    [f"jade{ESC}[31m", f"jade{RLO}moc", f"ja{chr(0x2028)}de", f"jade{chr(0x7F)}"],
    ids=["escape", "bidi", "line-separator", "delete"],
)
def test_a_user_name_must_print_as_itself(username: str) -> None:
    """Messages and prompts show user names too, so one that safe_line() would change is
    refused (D20)."""
    fields = {"id": "work", "email": "a@b.example", "host": "h.example", "username": username}
    with pytest.raises(FieldError, match="can't be a user name"):
        make_account(fields)


def test_a_prompt_shows_a_default_from_vault_db_safely(
    work: FakeImapServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retired id's recorded user name is a prompt's default, so the prompt shows it through
    safe_line(), never raw, and the raw one is refused if taken (D20)."""
    assert main(["archive", "--account", "work"]) == 0
    assert main(["account", "remove", "work"]) == 0
    with closing(sqlite3.connect(vault_root() / DB_FILE)) as connection:
        connection.execute("UPDATE retired_accounts SET username = ?", (f"jade{ESC}[31m",))
        connection.commit()
    monkeypatch.setattr("getpass.getpass", lambda prompt="": "secret")
    answers = ["", "jade@work.example", "work", "", "", "", "", ""]  # Up to the user name.
    prompts = answer_prompts(monkeypatch, *answers, "jade@work.example", *[""] * 5)
    assert main(["account", "add"]) == 1  # That user isn't the one recorded.
    asked = [prompt for prompt in prompts if prompt.startswith("Username [")]
    assert asked == ["Username [jade[31m]: "] * 2  # The raw default, taken, was refused.


def test_a_refusal_never_prints_what_vault_db_records_raw(
    work: FakeImapServer, typed_password: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """A retirement recorded with control characters, as in a vault.db from elsewhere, prints
    escaped, and every error goes through safe_line() (D20)."""
    assert main(["archive", "--account", "work"]) == 0
    assert main(["account", "remove", "work"]) == 0
    with closing(sqlite3.connect(vault_root() / DB_FILE)) as connection:
        connection.execute(
            "UPDATE retired_accounts SET host = ?", (f"mail{ESC}]0;owned{BEL}{RLO}.example",)
        )
        connection.commit()
    capsys.readouterr()
    assert main([*READD, "--host", "imap.other.example"]) == 1
    err = capsys.readouterr().err
    assert "can't add account 'work': the id is retired" in err
    for character in (ESC, BEL, RLO):
        assert character not in err


def test_hosts_compare_as_the_connection_spells_them_and_user_names_exactly(
    work: FakeImapServer, typed_password: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """A trailing dot is the same server; a user name in other letter case may not be the same
    user, and the refusal says so, showing the names as written."""
    assert main(["archive", "--account", "work"]) == 0
    assert main(["account", "remove", "work"]) == 0
    capsys.readouterr()
    assert main([*READD, "--host", "mail.work.example", "--username", "Jade@work.example"]) == 1
    err = capsys.readouterr().err
    assert "not 'Jade@work.example' on 'mail.work.example'" in err
    assert "differ only in letter case" in err
    assert main([*READD, "--host", "MAIL.Work.Example."]) == 0
    assert retired_rows() == []


def test_a_scripts_add_under_a_retired_id_takes_nothing_from_the_record(
    work: FakeImapServer, typed_password: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """Only a terminal is offered the recorded server and user name: a script that gives neither
    is told the server is needed, rather than resuming the id with values it never gave, and a
    refusal says where a value it didn't give came from."""
    assert main(["archive", "--account", "work"]) == 0
    assert main(["account", "remove", "work"]) == 0
    capsys.readouterr()
    script = ["account", "add", "--id", "work", "--email", "new@other.example"]
    assert main(script) == 2
    assert "--host" in capsys.readouterr().err
    assert main([*script, "--host", "imap.other.example"]) == 1
    err = capsys.readouterr().err
    assert (
        "not 'new@other.example' (from the email address, as no user name was given) on "
        "'imap.other.example'"
    ) in err
    assert retired_rows() == [ORIGINAL]
    assert (
        load_config(config_path(), default_vault=default_vault(), check_vault=False).accounts == ()
    )


def test_a_resume_that_fails_after_the_save_keeps_the_account_and_its_password(
    work: FakeImapServer,
    typed_password: None,
    memory_keyring: MemoryKeyring,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The add succeeded once the file was saved, so a failing resume costs only a log line."""
    assert main(["archive", "--account", "work"]) == 0
    assert main(["account", "remove", "work"]) == 0

    def newer(root: Path, account: str) -> bool:
        raise DatabaseError("the database is at schema version 9, newer than this mail-archive")

    monkeypatch.setattr(config_module, "resume_account", newer)
    assert main([*READD, "--host", "mail.work.example"]) == 0
    assert [
        account.id for account in load_config(config_path(), default_vault=default_vault()).accounts
    ] == ["work"]
    assert memory_keyring.passwords == {("mail-archive", "work"): "secret"}
    assert retired_rows() == [ORIGINAL]  # Listed and retired at once, which the load allows.


def test_the_account_commands_say_to_move_an_unreadable_vault_db_aside(
    work: FakeImapServer, typed_password: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """account remove and account add give the advice the load check gives."""
    assert main(["archive", "--account", "work"]) == 0
    (vault_root() / DB_FILE).write_bytes(b"not a database, but long enough to look like one" * 3)
    capsys.readouterr()
    assert main(["account", "remove", "work"]) == 1
    assert "move it aside, such as by renaming it vault.db.broken" in capsys.readouterr().err
    home = ["account", "add", "--id", "home", "--email", "a@home.example", "--host", "h.example"]
    assert main(home) == 1
    assert "move it aside, such as by renaming it vault.db.broken" in capsys.readouterr().err


def test_a_vault_db_from_an_earlier_build_gets_the_same_advice(
    work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """Migration 0001 changed before release, so such a vault.db lacks a table or a column."""
    assert main(["archive", "--account", "work"]) == 0
    with closing(sqlite3.connect(vault_root() / DB_FILE)) as connection:
        connection.execute("DROP TABLE retired_accounts")
        connection.commit()
    capsys.readouterr()
    for command in (["doctor"], ["account", "remove", "work"], ["rebuild-index"]):
        assert main(command) == 1
        err = capsys.readouterr().err
        assert "move it aside" in err and "rebuild-index" in err, command


def test_interactive_add_says_an_id_is_retired_and_offers_its_server(
    work: FakeImapServer, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Right after the id, before the other questions: the recorded server and user name are
    the defaults, and another server is refused before the password is asked for."""
    assert main(["archive", "--account", "work"]) == 0
    assert main(["account", "remove", "work"]) == 0
    asked: list[str] = []
    monkeypatch.setattr("getpass.getpass", lambda prompt="": asked.append(prompt) or "secret")
    capsys.readouterr()
    answers = ["", "jade@work.example", "work", "", "imap.other.example", "", "", "", "", ""]
    answer_prompts(monkeypatch, *answers)
    assert main(["account", "add"]) == 1
    assert asked == []
    out = capsys.readouterr()
    assert "The id 'work' is retired: its mail in the vault came from user" in out.out
    assert "can't add account 'work': the id is retired" in out.err

    prompts = answer_prompts(monkeypatch, "", "jade@work.example", "work", *[""] * 7)
    assert main(["account", "add"]) == 0
    assert "IMAP server [mail.work.example]: " in prompts
    assert "Username [jade@work.example]: " in prompts
    assert asked == ["Password for jade@work.example: "]
    assert retired_rows() == []


# --- A vault on a drive that /etc/fstab mounts (#66) ------------------------------------------


def _fstab_vault(tmp_path: Path, fstab: Path, kind: str) -> tuple[Path, Path]:
    """Put the vault on a drive that /etc/fstab mounts under tmp_path/mnt, at a name with a space.

    Args:
        tmp_path: The test's directory.
        fstab: The fstab fixture's file, which gets lines for / and the drive.
        kind: ``"folder"``, for ``vault = <mount point>/MailArchive``, or ``"top"``, for the
            mount point itself.

    Returns:
        The mount point, which is there, empty, as it is while nothing is mounted on it, and the
        vault's directory.
    """
    mount_point = tmp_path / "mnt" / "my backup"  # Written \040 in fstab, as fstab writes one.
    mount_point.mkdir(parents=True)
    write_fstab(fstab, Path("/"), mount_point)
    root = mount_point / "MailArchive" if kind == "folder" else mount_point
    write_config(f'vault = "{root}"\n' + WORK)
    return mount_point, root


def _bind_vault(tmp_path: Path, fstab: Path, kind: str) -> tuple[Path, Path, Path]:
    """Put the vault on a bind mount of a folder on a drive that /etc/fstab mounts.

    Args:
        tmp_path: The test's directory.
        fstab: The fstab fixture's file, which gets lines for /, the drive and the bind.
        kind: ``"folder"``, for ``vault = <bind's mount point>/MailArchive``, or ``"top"``, for
            the bind's mount point itself.

    Returns:
        The bind's source, a folder on the drive, which isn't there, as while the drive isn't
        plugged in; its mount point, which is there, empty, as while it isn't mounted; and the
        vault's directory.
    """
    drive = tmp_path / "mnt" / "backup"
    drive.mkdir(parents=True)
    source = drive / "my mail"  # Written \040 in fstab.
    mount_point = Path.home() / "Mail Archive"
    mount_point.mkdir()
    write_fstab(fstab, Path("/"), drive)
    write_bind(fstab, source, mount_point)
    root = mount_point / "MailArchive" if kind == "folder" else mount_point
    write_config(f'vault = "{root}"\n' + WORK)
    return source, mount_point, root


def _synced(servers: dict[str, FakeImapServer]) -> None:
    """Give the work account a server with one message, and sync it."""
    servers["work"] = server = FakeImapServer()
    server.add_message("INBOX", PLAIN, internal_date=WHEN)
    assert main(["sync"]) == 0


@pytest.mark.parametrize("kind", ["folder", "top"])
def test_archive_refuses_to_make_a_vault_under_an_fstab_mount_point_with_nothing_mounted(
    servers: dict[str, FakeImapServer],
    tmp_path: Path,
    fstab: Path,
    mounted: set[Path],
    capsys: pytest.CaptureFixture[str],
    kind: str,
) -> None:
    """On Linux the mount point stays behind, empty, while its drive isn't mounted, so a vault
    made there would be on the internal disk: archive refuses, names the mount point, says to
    mount the drive, and creates nothing."""
    mount_point, root = _fstab_vault(tmp_path, fstab, kind)
    _synced(servers)
    capsys.readouterr()

    assert main(["archive", "--account", "work"]) == 1

    assert capsys.readouterr().err == (
        f"mail-archive: error: can't make the vault at {root}: {fstab} mounts its drive at "
        f"{mount_point}, and nothing is mounted there, so the vault would be made on the disk "
        "that holds that directory instead; mount the drive, then try again\n"
    )
    assert list(mount_point.iterdir()) == []


@pytest.mark.parametrize("kind", ["folder", "top"])
def test_archive_makes_the_vault_as_before_once_its_fstab_mount_point_is_mounted(
    servers: dict[str, FakeImapServer],
    tmp_path: Path,
    fstab: Path,
    mounted: set[Path],
    kind: str,
) -> None:
    """With the drive mounted, the vault is made on it and the mail archived, as before."""
    mount_point, root = _fstab_vault(tmp_path, fstab, kind)
    mounted.add(mount_point)
    _synced(servers)

    assert main(["archive", "--account", "work"]) == 0

    assert (root / MARKER).is_file()
    assert len(cur_files()) == 1


@pytest.mark.parametrize("listed", ["others", "nothing"], ids=["root-and-others", "no-fstab"])
def test_archive_makes_the_vault_as_before_under_no_fstab_mount_point_but_root(
    work: FakeImapServer, tmp_path: Path, fstab: Path, mounted: set[Path], listed: str
) -> None:
    """Only a mount point that holds the vault's directory counts: with none but /, even beside
    others where nothing is mounted, or with no /etc/fstab at all, as on a usual macOS install,
    the vault is made as before."""
    if listed == "others":
        others = (tmp_path / "mnt" / "backup", Path(f"{vault_root()}-old"))
        write_fstab(fstab, Path("/"), *others)
        with fstab.open("a") as file:
            file.write("/swapfile none swap sw 0 0\n")
    else:
        assert not fstab.exists()

    assert main(["archive", "--account", "work"]) == 0

    assert (vault_root() / MARKER).is_file()
    assert len(cur_files()) == 3


@pytest.mark.parametrize("command", ["doctor", "rebuild-index"])
def test_doctor_and_rebuild_index_name_a_mount_point_with_nothing_mounted(
    tmp_path: Path,
    fstab: Path,
    mounted: set[Path],
    capsys: pytest.CaptureFixture[str],
    command: str,
) -> None:
    """Rather than say that archive makes a vault, which it would refuse to there, they say to
    mount the drive, and make nothing (the review of #75)."""
    mount_point, root = _fstab_vault(tmp_path, fstab, "folder")

    assert main([command]) == 1

    assert capsys.readouterr().err == (
        f"mail-archive: error: can't find the vault at {root}: {fstab} mounts its drive at "
        f"{mount_point}, and nothing is mounted there; mount the drive, then try again\n"
    )
    assert list(mount_point.iterdir()) == []


@pytest.mark.parametrize("command", ["doctor", "rebuild-index"])
def test_doctor_and_rebuild_index_name_an_automount_point_whose_drive_wont_mount(
    tmp_path: Path,
    fstab: Path,
    mounted: set[Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
) -> None:
    """With the vault at the drive's top and the drive unplugged, autofs keeps the mount point,
    which can be looked at, but listing it or going in tries to mount the drive, and fails.
    Each names the mount point and says to mount the drive, rather than give a bare "No such
    file or directory" (the re-check of #75)."""
    mount_point, root = _fstab_vault(tmp_path, fstab, "top")
    fstab.write_text(fstab.read_text().replace("defaults,nofail", "noauto,x-systemd.automount"))
    mounted.add(mount_point)  # autofs, standing in for the drive.
    real_listdir = vault_module.os.listdir

    def unplugged(path: str | Path) -> None:
        if Path(path) == mount_point:
            raise FileNotFoundError(errno.ENOENT, "No such file or directory", str(path))

    def listdir(path: str) -> list[str]:
        unplugged(path)
        return real_listdir(path)

    monkeypatch.setattr(vault_module, "_enter", unplugged)
    monkeypatch.setattr(vault_module.os, "listdir", listdir)

    assert main([command]) == 1

    assert capsys.readouterr().err == (
        f"mail-archive: error: can't find the vault at {root}: {fstab} mounts its drive at "
        f"{mount_point}, and nothing is mounted there; mount the drive, then try again\n"
    )
    assert real_listdir(mount_point) == []


@pytest.mark.parametrize("kind", ["folder", "top"])
def test_remove_refuses_while_the_vaults_fstab_mount_point_has_nothing_mounted(
    servers: dict[str, FakeImapServer],
    tmp_path: Path,
    fstab: Path,
    mounted: set[Path],
    memory_keyring: MemoryKeyring,
    capsys: pytest.CaptureFixture[str],
    kind: str,
) -> None:
    """With the drive unmounted, its mount point is there, empty, as if no vault had been made,
    so remove can't tell whether to retire the id: it refuses, naming the mount point, and
    leaves the config, the keychain and the vault as they were. Once the drive is mounted again,
    the removal retires the id (D7)."""
    mount_point, root = _fstab_vault(tmp_path, fstab, kind)
    mounted.add(mount_point)
    _synced(servers)
    assert main(["archive", "--account", "work"]) == 0
    store_password("work", "secret")
    config_text = config_path().read_text()
    before = vault_contents()
    records = (root / DB_FILE).read_bytes()
    drive = tmp_path / "drive"
    mount_point.rename(drive)  # Unmounted: the drive goes, and its mount point stays, empty.
    mount_point.mkdir()
    mounted.clear()
    capsys.readouterr()

    assert main(["account", "remove", "work"]) == 1

    err = capsys.readouterr().err
    refused = f"can't remove account 'work': can't tell which accounts' mail the vault at {root} "
    assert refused in err
    assert (
        f"{fstab} mounts its drive at {mount_point}, and nothing is mounted there; mount the "
        "drive, and if that vault is gone for good, point the vault key elsewhere"
    ) in err
    assert config_path().read_text() == config_text
    assert memory_keyring.passwords == {("mail-archive", "work"): "secret"}
    assert list(mount_point.iterdir()) == []
    mount_point.rmdir()
    drive.rename(mount_point)
    mounted.add(mount_point)
    assert vault_contents() == before
    assert (root / DB_FILE).read_bytes() == records
    assert main(["account", "remove", "work"]) == 0
    assert retired_rows() == [ORIGINAL]
    assert memory_keyring.passwords == {}


def test_a_vault_path_with_a_nul_is_refused_when_the_config_loads(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """No file can have such a path, so the config file is refused, naming the key, before the
    vault is looked for: following the path's links, as the fstab check does, would raise a
    ValueError, which ends the command in a traceback."""
    path = write_config('vault = "/Volumes/Back\\u0000up"\n' + WORK)

    assert main(["archive", "--account", "work"]) == 1

    assert capsys.readouterr().err == (
        f"mail-archive: error: {path}: vault: '/Volumes/Back\\x00up' holds a NUL character, "
        "which no path can\n"
    )


def test_an_fstab_that_cant_be_read_stops_archive_and_remove_saying_why(
    servers: dict[str, FakeImapServer],
    fstab: Path,
    memory_keyring: MemoryKeyring,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """It may list the vault's drive, so neither goes on: each says why it reads fstab and to
    make it readable, remove as the reason it can't remove the account, and nothing changes."""
    fstab.mkdir(parents=True)  # Reading it fails, as for a file that can't be read.
    write_config(WORK)
    _synced(servers)
    store_password("work", "secret")
    config_text = config_path().read_text()
    root = vault_root()
    why = (
        f"{fstab}, which says where drives are mounted, can't be read (Is a directory), so it "
        "can't be told whether the vault's drive is mounted; make it readable"
    )
    capsys.readouterr()

    assert main(["archive", "--account", "work"]) == 1
    assert capsys.readouterr().err == (
        f"mail-archive: error: can't make the vault at {root}: {why}, then try again\n"
    )
    assert main(["account", "remove", "work"]) == 1
    assert capsys.readouterr().err == (
        f"mail-archive: error: {config_path()}: vault: can't remove account 'work': can't tell "
        f"which accounts' mail the vault at {root} holds: {why}, and if that vault is gone for "
        "good, point the vault key elsewhere, or take the account out of the config file by "
        "hand\n"
    )

    assert not root.exists()
    assert config_path().read_text() == config_text
    assert memory_keyring.passwords == {("mail-archive", "work"): "secret"}


@pytest.mark.parametrize("kind", ["folder", "top"])
def test_an_automount_point_whose_drive_wont_mount_stops_remove_and_archive(
    servers: dict[str, FakeImapServer],
    tmp_path: Path,
    fstab: Path,
    mounted: set[Path],
    memory_keyring: MemoryKeyring,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    kind: str,
) -> None:
    """With x-systemd.automount and the drive unplugged, autofs stays mounted at the mount
    point, so ismount() says yes, but going in fails. remove refuses, naming the mount point,
    rather than take it for a vault not made yet and remove the account without retiring its id
    (D7, the review of #75), and archive says to mount the drive rather than give a bare "No
    such file or directory". Once the drive mounts again, the removal retires the id."""
    mount_point, root = _fstab_vault(tmp_path, fstab, kind)
    fstab.write_text(fstab.read_text().replace("defaults,nofail", "noauto,x-systemd.automount"))
    mounted.add(mount_point)  # The drive, then autofs once it is unplugged.
    _synced(servers)
    assert main(["archive", "--account", "work"]) == 0
    store_password("work", "secret")
    config_text = config_path().read_text()
    before = vault_contents()
    drive = tmp_path / "drive"
    mount_point.rename(drive)  # Unplugged: autofs keeps the mount point, empty, and going in
    mount_point.mkdir()  # tries to mount the drive, which fails.
    real_enter = vault_module._enter

    def enter(directory: Path) -> None:
        if directory == mount_point and drive.exists():  # The drive is set aside: unplugged.
            raise FileNotFoundError(errno.ENOENT, "No such file or directory", str(directory))
        real_enter(directory)

    monkeypatch.setattr(vault_module, "_enter", enter)
    capsys.readouterr()

    assert main(["account", "remove", "work"]) == 1
    assert (
        f"can't tell which accounts' mail the vault at {root} holds: {fstab} mounts its drive at "
        f"{mount_point}, and nothing is mounted there; mount the drive, and if"
    ) in capsys.readouterr().err
    assert config_path().read_text() == config_text
    assert memory_keyring.passwords == {("mail-archive", "work"): "secret"}
    assert main(["archive", "--account", "work"]) == 1
    assert capsys.readouterr().err == (
        f"mail-archive: error: can't make the vault at {root}: {fstab} mounts its drive at "
        f"{mount_point}, and nothing is mounted there, so the vault would be made on the disk "
        "that holds that directory instead; mount the drive, then try again\n"
    )
    assert list(mount_point.iterdir()) == []
    mount_point.rmdir()
    drive.rename(mount_point)  # Plugged in again: going in mounts it.
    assert vault_contents() == before
    assert main(["account", "remove", "work"]) == 0
    assert retired_rows() == [ORIGINAL]
    assert memory_keyring.passwords == {}


def test_remove_retires_the_id_of_a_vault_on_a_bind_mount_from_the_same_disk(
    servers: dict[str, FakeImapServer],
    tmp_path: Path,
    fstab: Path,
    mounted: set[Path],
    bound: Binds,
    memory_keyring: MemoryKeyring,
) -> None:
    """Such a bind mount has its parent's device, so ismount() takes ~/MailArchive for a plain
    directory: archive kept using the vault there, but remove refused for good, saying to mount
    the drive (the review of #75). While the bind is mounted, ~/MailArchive is the same
    directory as its source, so remove reads the vault, and retires the id (D7)."""
    write_config(WORK)
    root = vault_root()
    _synced(servers)
    assert main(["archive", "--account", "work"]) == 0  # Before fstab listed the bind mount.
    source = tmp_path / "srv" / "mail"
    write_bind(fstab, source, root)
    bound[root] = source
    assert main(["archive", "--account", "work"]) == 0
    store_password("work", "secret")

    assert main(["account", "remove", "work"]) == 0

    assert retired_rows() == [ORIGINAL]
    assert memory_keyring.passwords == {}


@pytest.mark.parametrize("kind", ["folder", "top"])
def test_archive_refuses_under_a_bind_mount_whose_drive_isnt_plugged_in(
    servers: dict[str, FakeImapServer],
    tmp_path: Path,
    fstab: Path,
    mounted: set[Path],
    capsys: pytest.CaptureFixture[str],
    kind: str,
) -> None:
    """With its source on a drive that isn't plugged in, the bind isn't mounted, and its mount
    point is an empty directory on the internal disk. Run from a systemd unit whose
    ReadWritePaths= or BindPaths= names it, that directory is bound onto itself, so Linux's
    mount table listed it, and archive made the vault there (the re-check of #75). The mount
    point isn't the same directory as the source, which can't be found, so archive refuses,
    and makes nothing, naming the drive's mount point, the one to mount (round 5 of #75)."""
    source, mount_point, root = _bind_vault(tmp_path, fstab, kind)
    _synced(servers)
    capsys.readouterr()

    assert main(["archive", "--account", "work"]) == 1

    assert capsys.readouterr().err == (
        f"mail-archive: error: can't make the vault at {root}: {fstab} mounts its drive at "
        f"{source.parent}, and nothing is mounted there, so the vault would be made on the disk "
        "that holds that directory instead; mount the drive, then try again\n"
    )
    assert list(mount_point.iterdir()) == []


@pytest.mark.parametrize("kind", ["folder", "top"])
def test_remove_refuses_while_a_bind_mounts_drive_isnt_plugged_in(
    servers: dict[str, FakeImapServer],
    tmp_path: Path,
    fstab: Path,
    mounted: set[Path],
    bound: Binds,
    memory_keyring: MemoryKeyring,
    capsys: pytest.CaptureFixture[str],
    kind: str,
) -> None:
    """With the drive unplugged, the bind isn't mounted, and its mount point stays behind,
    empty, which a systemd unit's ReadWritePaths= or BindPaths= binds onto itself, so the mount
    table listed it, and remove took the vault for one never made (the re-check of #75). It
    refuses, naming the drive's mount point (round 5 of #75), and leaves the config, the
    keychain and the vault as they were; once the drive is back and the bind mounted, it
    retires the id."""
    source, mount_point, root = _bind_vault(tmp_path, fstab, kind)
    mounted.add(source.parent)  # The drive is plugged in, and the bind mounted.
    bound[mount_point] = source
    _synced(servers)
    assert main(["archive", "--account", "work"]) == 0
    store_password("work", "secret")
    config_text = config_path().read_text()
    before = vault_contents()
    records = (root / DB_FILE).read_bytes()
    drive = tmp_path / "drive"
    mounted.clear()  # Unplugged: the source goes with the drive, and so does the vault,
    bound.clear()
    mount_point.rename(drive)
    mount_point.mkdir()  # leaving the bind's mount point behind, empty.
    capsys.readouterr()

    assert main(["account", "remove", "work"]) == 1

    assert (
        f"can't tell which accounts' mail the vault at {root} holds: {fstab} mounts its drive at "
        f"{source.parent}, and nothing is mounted there; mount the drive, and if"
    ) in capsys.readouterr().err
    assert config_path().read_text() == config_text
    assert memory_keyring.passwords == {("mail-archive", "work"): "secret"}
    assert list(mount_point.iterdir()) == []
    mount_point.rmdir()
    drive.rename(mount_point)  # Plugged in again, and the bind mounted.
    mounted.add(source.parent)
    bound[mount_point] = source
    assert vault_contents() == before
    assert (root / DB_FILE).read_bytes() == records
    assert main(["account", "remove", "work"]) == 0
    assert retired_rows() == [ORIGINAL]
    assert memory_keyring.passwords == {}


@pytest.mark.parametrize("kind", ["folder", "top"])
def test_something_else_mounted_at_a_bind_mounts_mount_point_stops_archive_and_remove(
    servers: dict[str, FakeImapServer],
    tmp_path: Path,
    fstab: Path,
    mounted: set[Path],
    memory_keyring: MemoryKeyring,
    capsys: pytest.CaptureFixture[str],
    kind: str,
) -> None:
    """With the bind's drive plugged in but the bind itself not mounted, something else mounted
    at the bind's mount point, by hand or by a systemd unit's BindPaths=, isn't the bind, though
    ismount() says yes, which counted (round 4 of #75). archive refuses and makes nothing, and
    remove refuses, leaving the config and the keychain as they were, each saying so in a
    bind's words, since something is mounted there and the drive is (round 5 of #75)."""
    source, mount_point, root = _bind_vault(tmp_path, fstab, kind)
    source.mkdir()  # The drive is plugged in, with the bind's source on it,
    mounted.update({source.parent, mount_point})  # and something else is at the mount point.
    _synced(servers)
    store_password("work", "secret")
    config_text = config_path().read_text()
    unbound = f"{fstab} binds {source} at {mount_point}, and that bind isn't mounted there"
    capsys.readouterr()

    assert main(["archive", "--account", "work"]) == 1
    assert capsys.readouterr().err == (
        f"mail-archive: error: can't make the vault at {root}: {unbound}, so the vault wouldn't "
        f"be made in {source}; mount it, then try again\n"
    )
    assert main(["account", "remove", "work"]) == 1
    assert (
        f"can't tell which accounts' mail the vault at {root} holds: {unbound}; mount it, and if"
    ) in capsys.readouterr().err

    assert list(mount_point.iterdir()) == []
    assert config_path().read_text() == config_text
    assert memory_keyring.passwords == {("mail-archive", "work"): "secret"}


@pytest.mark.parametrize("kind", ["folder", "top"])
def test_a_bind_mounted_by_hand_from_the_internal_disk_stops_archive_and_remove(
    servers: dict[str, FakeImapServer],
    tmp_path: Path,
    fstab: Path,
    mounted: set[Path],
    bound: Binds,
    memory_keyring: MemoryKeyring,
    capsys: pytest.CaptureFixture[str],
    kind: str,
) -> None:
    """With the drive unplugged, a directory can be left on the internal disk where the bind's
    source would be, under the drive's empty mount point, and a bind mounted by hand from it
    (mount --bind, or mount -a) shows it at the bind's mount point, which counted (round 4 of
    #75). The source is checked as the vault's directory is: the drive's mount point has nothing
    mounted, so archive refuses, naming it, and makes nothing, and remove refuses, leaving the
    config and the keychain as they were."""
    source, mount_point, root = _bind_vault(tmp_path, fstab, kind)
    drive = source.parent
    source.mkdir()  # Left on the internal disk, under the drive's empty mount point,
    bound[mount_point] = source  # and bound by hand at the bind's mount point.
    _synced(servers)
    store_password("work", "secret")
    config_text = config_path().read_text()
    capsys.readouterr()

    assert main(["archive", "--account", "work"]) == 1
    assert capsys.readouterr().err == (
        f"mail-archive: error: can't make the vault at {root}: {fstab} mounts its drive at "
        f"{drive}, and nothing is mounted there, so the vault would be made on the disk that "
        "holds that directory instead; mount the drive, then try again\n"
    )
    assert main(["account", "remove", "work"]) == 1
    assert (
        f"can't tell which accounts' mail the vault at {root} holds: {fstab} mounts its drive at "
        f"{drive}, and nothing is mounted there; mount the drive, and if"
    ) in capsys.readouterr().err

    assert list(mount_point.iterdir()) == []
    assert list(source.iterdir()) == []
    assert config_path().read_text() == config_text
    assert memory_keyring.passwords == {("mail-archive", "work"): "secret"}


@pytest.mark.parametrize("kind", ["folder", "top"])
@pytest.mark.parametrize("option", ["bind", "rbind"])
def test_a_drive_below_a_bind_mounts_source_stops_archive_and_remove(
    servers: dict[str, FakeImapServer],
    tmp_path: Path,
    fstab: Path,
    mounted: set[Path],
    bound: Binds,
    memory_keyring: MemoryKeyring,
    capsys: pytest.CaptureFixture[str],
    option: str,
    kind: str,
) -> None:
    """~/data shows /srv/data, and a drive mounts at /srv/data/backup, so the vault at
    ~/data/backup, or in a folder there, is on the drive. Only the bind's source was checked:
    while the drive wasn't mounted, archive made the vault on the internal disk, and remove
    took out the account without retiring its id (round 5 of #75). The vault's own path below
    the source decides: archive refuses and makes nothing, and remove refuses, both naming the
    drive's mount point, the config, the keychain and the vault as they were; once the drive is
    mounted, both go through. The bind is mounted first, so it shows the drive each time it is
    mounted after it, an rbind or a plain bind alike (round 6 of #75)."""
    data = tmp_path / "srv" / "data"
    drive = data / "backup"
    drive.mkdir(parents=True)  # Left behind, empty, while the drive isn't mounted.
    mount_point = Path.home() / "data"
    view = mount_point / "backup"  # The drive's mount point, as the bind shows it.
    view.mkdir(parents=True)
    write_fstab(fstab, Path("/"), drive)
    write_bind(fstab, data, mount_point, options=f"{option},nofail")
    bound.mount(mount_point, data, recursive=option == "rbind")
    root = view / "MailArchive" if kind == "folder" else view
    write_config(f'vault = "{root}"\n' + WORK)
    _synced(servers)
    capsys.readouterr()

    assert main(["archive", "--account", "work"]) == 1
    assert capsys.readouterr().err == (
        f"mail-archive: error: can't make the vault at {root}: {fstab} mounts its drive at "
        f"{drive}, and nothing is mounted there, so the vault would be made on the disk that "
        "holds that directory instead; mount the drive, then try again\n"
    )
    assert list(view.iterdir()) == []

    mounted.add(drive)  # Plugged in: archive makes the vault on it.
    assert main(["archive", "--account", "work"]) == 0
    store_password("work", "secret")
    config_text = config_path().read_text()
    before = vault_contents()
    records = (root / DB_FILE).read_bytes()
    away = tmp_path / "drive"
    mounted.clear()  # Unplugged: the vault goes with the drive,
    view.rename(away)
    view.mkdir()  # leaving its mount point behind, empty, as the bind shows it.
    capsys.readouterr()

    assert main(["account", "remove", "work"]) == 1
    assert (
        f"can't tell which accounts' mail the vault at {root} holds: {fstab} mounts its drive at "
        f"{drive}, and nothing is mounted there; mount the drive, and if"
    ) in capsys.readouterr().err
    assert config_path().read_text() == config_text
    assert memory_keyring.passwords == {("mail-archive", "work"): "secret"}
    assert list(view.iterdir()) == []
    view.rmdir()
    away.rename(view)  # Plugged in again.
    mounted.add(drive)
    assert vault_contents() == before
    assert (root / DB_FILE).read_bytes() == records
    assert main(["account", "remove", "work"]) == 0
    assert retired_rows() == [ORIGINAL]
    assert memory_keyring.passwords == {}


@pytest.mark.parametrize("kind", ["folder", "top"])
def test_a_plain_bind_mounted_after_a_drive_below_its_source_stops_archive_and_remove(
    servers: dict[str, FakeImapServer],
    tmp_path: Path,
    fstab: Path,
    mounted: set[Path],
    bound: Binds,
    memory_keyring: MemoryKeyring,
    capsys: pytest.CaptureFixture[str],
    kind: str,
) -> None:
    """~/data shows /srv/data, a drive mounts at /srv/data/backup, and the vault is on the drive,
    at ~/data/backup or in a folder there. Mounted again after the drive, as by mount -a or a
    boot that mounts the drive first, a plain bind leaves the drive out: ~/data/backup is then
    the directory the drive is mounted over, on the internal disk, where archive made a new
    vault, and remove took out the account without retiring its id (round 6 of #75). Both
    refuse, naming the drive's mount point and the bind, and saying to make the bind an rbind
    and mount it again; archive makes nothing, and the config, the keychain and the vault stay
    as they were. With the drive mounted again, after the bind, the bind shows it, and remove
    retires the id."""
    data = tmp_path / "srv" / "data"
    drive = data / "backup"
    drive.mkdir(parents=True)
    mount_point = Path.home() / "data"
    view = mount_point / "backup"  # The drive's mount point, as the bind shows it.
    view.mkdir(parents=True)
    write_fstab(fstab, Path("/"), drive)
    write_bind(fstab, data, mount_point)
    root = view / "MailArchive" if kind == "folder" else view
    write_config(f'vault = "{root}"\n' + WORK)
    bound[mount_point] = data  # The bind, and then the drive, which it shows:
    mounted.add(drive)
    _synced(servers)
    assert main(["archive", "--account", "work"]) == 0  # the vault is made on the drive.
    store_password("work", "secret")
    config_text = config_path().read_text()
    before = vault_contents()
    away = tmp_path / "drive"
    bound[mount_point] = data  # Mounted again, after the drive, it shows the directory below,
    view.rename(away)
    view.mkdir()  # an empty mount point.
    why = (
        f"{fstab} mounts its drive at {drive}, but the bind at {mount_point} doesn't show that "
        "drive"
    )
    remedy = f"make the bind at {mount_point} rbind in {fstab} and mount it again"
    capsys.readouterr()

    assert main(["archive", "--account", "work"]) == 1
    assert capsys.readouterr().err == (
        f"mail-archive: error: can't make the vault at {root}: {why}, so the vault would be made "
        f"on the disk below it instead; {remedy}, then try again\n"
    )
    assert main(["account", "remove", "work"]) == 1
    assert (
        f"can't tell which accounts' mail the vault at {root} holds: {why}; {remedy}, and if"
    ) in capsys.readouterr().err

    assert list(view.iterdir()) == []
    assert config_path().read_text() == config_text
    assert memory_keyring.passwords == {("mail-archive", "work"): "secret"}
    view.rmdir()
    away.rename(view)
    mounted.remove(drive)  # The drive mounted again, after the bind, which then shows it.
    mounted.add(drive)
    assert vault_contents() == before
    assert main(["account", "remove", "work"]) == 0
    assert retired_rows() == [ORIGINAL]
    assert memory_keyring.passwords == {}


@pytest.mark.parametrize(
    ("code", "remedy"),
    [(errno.EACCES, "give this user access to it"), (errno.EIO, "fix that")],
    ids=["EACCES", "EIO"],
)
def test_a_failed_look_up_of_a_binds_source_stops_archive_and_remove(
    servers: dict[str, FakeImapServer],
    tmp_path: Path,
    fstab: Path,
    memory_keyring: MemoryKeyring,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    code: int,
    remedy: str,
) -> None:
    """/srv/private, which only root may enter, holds the bind's source, so this user reaches
    the vault through the bind but can't look the source up, and it can't be told whether the
    bind is mounted. Both still refuse, but they said "nothing is mounted there; mount the
    drive", which can't help; they name the source and the error, and say to give this user
    access to it (round 5 of #75). Any other error looking the source up, such as EIO, is said
    too, rather than that the bind isn't mounted (round 6 of #75). Nothing is made, and the
    config and keychain stay as they were."""
    source = tmp_path / "srv" / "private" / "jade-mail"
    source.mkdir(parents=True)
    mount_point = Path.home() / "MailArchive"
    mount_point.mkdir()
    write_bind(fstab, source, mount_point)
    write_config(f'vault = "{mount_point}"\n' + WORK)

    def failing(first: str, second: Path) -> bool:
        raise OSError(code, os.strerror(code), first)  # A PermissionError for EACCES.

    monkeypatch.setattr(vault_module, "_samefile", failing)
    _synced(servers)
    store_password("work", "secret")
    config_text = config_path().read_text()
    why = (
        f"{fstab} binds {source} at {mount_point}, but {source} can't be looked up "
        f"({os.strerror(code)}), so it can't be told whether that bind is mounted; {remedy}"
    )
    capsys.readouterr()

    assert main(["archive", "--account", "work"]) == 1
    assert capsys.readouterr().err == (
        f"mail-archive: error: can't make the vault at {mount_point}: {why}, then try again\n"
    )
    assert main(["account", "remove", "work"]) == 1
    assert (
        f"can't tell which accounts' mail the vault at {mount_point} holds: {why}, and if that "
        "vault is gone for good"
    ) in capsys.readouterr().err

    assert list(mount_point.iterdir()) == []
    assert config_path().read_text() == config_text
    assert memory_keyring.passwords == {("mail-archive", "work"): "secret"}


def test_a_binds_refusal_prints_its_source_inert(
    servers: dict[str, FakeImapServer],
    tmp_path: Path,
    fstab: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """fstab's paths are decoded, so a bind's source can hold an escape sequence, a
    right-to-left override or a line break, and a bind's refusal names it (round 5 of #75).
    Each command prints it through safe_line() (D20), so it can't color the terminal, reorder
    the line or forge another."""
    source = tmp_path / f"srv{ESC}[31m{RLO}mail{chr(10)}x"  # Not there: the bind isn't mounted.
    mount_point = Path.home() / "MailArchive"
    mount_point.mkdir()
    write_bind(fstab, source, mount_point)
    write_config(f'vault = "{mount_point}"\n' + WORK)
    _synced(servers)
    capsys.readouterr()

    for command in (["archive", "--account", "work"], ["account", "remove", "work"], ["doctor"]):
        assert main(command) == 1
        err = capsys.readouterr().err
        assert ESC not in err and RLO not in err
        assert err.count("\n") == 1, err
        assert f"binds {tmp_path}/srv[31mmail x at {mount_point}, and that bind" in err
