"""The archive, doctor and rebuild-index commands, and the check that keeps account ids (D7)."""

import sqlite3
import subprocess
import sys
import textwrap
import time
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from mail_archive import cli
from mail_archive.cli import main
from mail_archive.config import Account, ConfigError, load_config, remove_account
from mail_archive.core.imap import ImapCommandError, ImapSession
from mail_archive.core.sync import LOCK_DIR
from mail_archive.core.vault import DB_FILE, MAILDIR, open_vault
from mail_archive.demo.fake_server import FakeImapServer
from tests.messages import INVOICE, PLAIN, note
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
    return load_config(check_vault=False).vault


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


def test_doctor_without_a_vault_says_so(capsys: pytest.CaptureFixture[str]) -> None:
    """doctor never makes a vault."""
    write_config(WORK)
    assert main(["doctor"]) == 1
    assert "there's no vault at" in capsys.readouterr().err
    assert not vault_root().exists()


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
        f"Rebuilt vault.db from 3 files in {vault_root()}: 3 records added, 0 updated, 0 removed.\n"
    )
    assert main(["doctor"]) == 0
    assert main(["archive", "--account", "work"]) == 0  # Nothing archived twice.
    assert len(cur_files()) == 3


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
        load_config()
    assert "account id can't change once its mail is archived" in str(raised.value)
    capsys.readouterr()
    for command in (["sync"], ["archive", "--account", "office"], ["doctor"]):
        assert main(command) == 1
        assert "holds mail archived from account 'work'" in capsys.readouterr().err
    assert main(["account", "list"]) == 0  # The account commands still work, to put it right.
    write_config(WORK)
    assert main(["doctor"]) == 0


def test_a_missing_config_file_with_a_vault_that_holds_mail_fails_too(
    work: FakeImapServer,
) -> None:
    """Deleting the config file doesn't get round the check."""
    assert main(["archive", "--account", "work"]) == 0
    load_config(check_vault=False).path.unlink()
    with pytest.raises(ConfigError, match="mail-archive account add --id work"):
        load_config()


def test_an_account_whose_mail_is_in_the_vault_cant_be_removed(
    work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """Removing it would make every later load fail, so the config keeps it."""
    assert main(["archive", "--account", "work"]) == 0
    capsys.readouterr()
    assert main(["account", "remove", "work"]) == 1
    assert "can't remove account 'work': the vault at" in capsys.readouterr().err
    with pytest.raises(ConfigError, match="holds mail archived from it"):
        remove_account("work")
    assert [account.id for account in load_config().accounts] == ["work"]


def test_a_vault_db_that_cant_be_read_fails_the_check(work: FakeImapServer) -> None:
    """The check never passes because it couldn't look."""
    assert main(["archive", "--account", "work"]) == 0
    (vault_root() / DB_FILE).write_bytes(b"not a database, but long enough to look like one" * 3)
    with pytest.raises(ConfigError, match="can't be read"):
        load_config()


def test_the_check_never_makes_a_vault_db(servers: dict[str, FakeImapServer]) -> None:
    """Loading the config only reads: a vault without vault.db stays without it."""
    write_config(WORK)
    open_vault(vault_root(), create=True)
    load_config()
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
    assert load_config().accounts[0].id == "work"
