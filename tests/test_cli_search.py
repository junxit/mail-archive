"""The search command, and what sync and archive do for state and search (#6).

Every string from mail goes through safe_line() before it reaches the terminal (D20).
"""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from mail_archive import cli
from mail_archive.cli import main
from mail_archive.config import Account, data_dir, load_config
from mail_archive.core import vault as vault_module
from mail_archive.core.db import CACHE, CACHE_FILE, connect
from mail_archive.core.imap import ImapSession
from mail_archive.core.vault import DB_FILE, MARKER
from mail_archive.demo.fake_server import FakeImapServer
from tests.messages import INVOICE, PLAIN, crlf, note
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


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> FakeImapServer:
    """The work account's server, with three messages in two folders, synced once.

    Returns:
        The server.
    """
    write_config(WORK)
    fake = FakeImapServer()

    def fake_session(account: Account) -> ImapSession:
        return fake.connect()

    monkeypatch.setattr(cli, "open_session", fake_session)
    fake.add_folder("Archive")
    fake.add_message("INBOX", PLAIN, flags={"\\Seen"}, internal_date=WHEN)
    fake.add_message("INBOX", note(1), internal_date=WHEN + timedelta(hours=1))
    fake.add_message("Archive", INVOICE, internal_date=WHEN - timedelta(days=1))
    assert main(["sync"]) == 0
    return fake


def local(moment: datetime) -> str:
    """Write a time as search prints it: the local date and minute."""
    return moment.astimezone().strftime("%Y-%m-%d %H:%M")


def test_search_prints_each_message_on_a_line(
    server: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """Date, account, folder, state, sender and subject, newest first, aligned."""
    capsys.readouterr()

    assert main(["search", "example"]) == 0

    out = capsys.readouterr()
    rows = [
        (WHEN + timedelta(hours=1), "INBOX", "Ines Moreau", "Note 1"),
        (WHEN, "INBOX", "Ines Moreau", "Lunch on Friday?"),
        (WHEN - timedelta(days=1), "Archive", "Larkspur Utilities", "Invoice LU-2026-0917"),
    ]
    assert out.out.splitlines() == [
        f"{local(when)}  work  {folder:<7}  ☁  {sender:<18}  {subject}"
        for when, folder, sender, subject in rows
    ]
    assert out.err == ""  # Not a terminal: no legend.


def test_search_says_when_nothing_matches(
    server: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """No match is no error."""
    capsys.readouterr()
    assert main(["search", "zeppelin"]) == 0
    assert capsys.readouterr().out == "No messages match.\n"


def test_the_query_can_be_given_in_parts(
    server: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """The arguments are joined with spaces, as the shell split them, negated terms included,
    which argparse would take for options."""
    capsys.readouterr()
    assert main(["search", "from:ines", '"lunch on"', "-is:unread"]) == 0
    (line,) = capsys.readouterr().out.splitlines()
    assert line.endswith("Lunch on Friday?")
    assert main(["search", "-is:read", "--limit", "5", "-has:attachment"]) == 0
    (line,) = capsys.readouterr().out.splitlines()
    assert line.endswith("Note 1")
    with pytest.raises(SystemExit) as refused:  # Still an unknown option, as argparse says.
        main(["search", "--bogus", "lunch"])
    assert refused.value.code == 2
    assert "unrecognized arguments: --bogus" in capsys.readouterr().err
    with pytest.raises(SystemExit) as helped:
        main(["search", "-h"])
    assert helped.value.code == 0
    assert "-term                 leave out what the term matches" in capsys.readouterr().out
    assert main(["search"]) == 2
    assert "search needs a query" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("query", "problem"),
    [
        ("re:lunch", "there's no operator re:"),
        ('"lunch', "the quote at character 1 has no closing quote"),
        ("is:unred", "it takes is:unread, is:read, is:starred"),
        ("after:2026-13-01", "after: needs a day written YYYY-MM-DD"),
    ],
)
def test_a_query_that_cant_be_read_is_a_usage_error(
    server: FakeImapServer, capsys: pytest.CaptureFixture[str], query: str, problem: str
) -> None:
    """Exit 2, saying what is wrong with the query."""
    capsys.readouterr()
    assert main(["search", query]) == 2
    err = capsys.readouterr().err
    assert err.startswith("mail-archive: error: can't read the query: ")
    assert problem in err


def test_limit_shows_the_newest_and_says_more_match(
    server: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """--limit keeps the newest; stderr says there are more."""
    capsys.readouterr()
    assert main(["search", "--limit", "1", "example"]) == 0
    out = capsys.readouterr()
    assert [line.rsplit("  ", 1)[-1] for line in out.out.splitlines()] == ["Note 1"]
    assert "Showing the newest 1; more match" in out.err
    assert main(["search", "--limit", "0", "x"]) == 2


def test_an_unknown_account_is_an_error(
    server: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """--account must name an account."""
    capsys.readouterr()
    assert main(["search", "--account", "nobody", "lunch"]) == 1
    assert "there's no account with the id 'nobody'" in capsys.readouterr().err
    assert main(["search", "--account", "work", "lunch"]) == 0


def test_mail_text_reaches_the_terminal_inert(
    server: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """Escape sequences, bidirectional controls and line breaks in a subject and sender print
    as plain text, on the hit's own line (D20)."""
    hostile = crlf(
        "Date: Thu, 24 Sep 2026 10:48:00 +0200\n"
        f"From: =?UTF-8?B?{_b64(f'Evil{ESC}[31m Corp')}?= <evil@example.com>\n"
        "To: tobias@example.org\n"
        f"Subject: =?UTF-8?B?{_b64(f'Pay {ESC}]0;owned{BEL} now{RLO}fdp.exe\nForged')}?=\n"
        "Message-ID: <evil@example.com>\n"
        "\n"
        "Body.\n"
    )
    server.add_message("INBOX", hostile, internal_date=WHEN + timedelta(days=1))
    assert main(["sync"]) == 0
    capsys.readouterr()

    assert main(["search", "evil"]) == 0

    out = capsys.readouterr().out
    (line,) = out.splitlines()
    assert ESC not in out and BEL not in out and RLO not in out
    assert "Pay ]0;owned nowfdp.exe Forged" in line
    assert "Evil[31m Corp" in line


def _b64(text: str) -> str:
    """Base64 for an encoded word."""
    import base64

    return base64.b64encode(text.encode()).decode()


def test_archived_mail_is_found_by_its_body(
    server: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """archive indexes what it saved, so its bodies are searched; the state shows ▣."""
    assert main(["search", "river"]) == 0
    assert capsys.readouterr().out == "No messages match.\n"  # The body isn't indexed yet.

    assert main(["archive", "--account", "work", "--folder", "INBOX"]) == 0
    with closing(connect(data_dir() / CACHE_FILE, CACHE)) as cache:
        assert cache.execute("SELECT count(*) FROM bodies").fetchone() == (2,)
    capsys.readouterr()

    assert main(["search", "river"]) == 0
    (line,) = capsys.readouterr().out.splitlines()
    assert "  ▣  Ines Moreau" in line and line.endswith("Lunch on Friday?")


def test_search_indexes_archived_mail_it_finds_unindexed(
    server: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """Archived mail indexed by nothing yet, as after cache.db was deleted, is indexed first."""
    assert main(["archive", "--account", "work"]) == 0
    (data_dir() / CACHE_FILE).unlink()
    for leftover in data_dir().glob(f"{CACHE_FILE}-*"):
        leftover.unlink()
    capsys.readouterr()

    assert main(["search", "river"]) == 0
    (line,) = capsys.readouterr().out.splitlines()
    assert line.endswith("Lunch on Friday?  [server copy unknown]")  # Not synced since.


def test_sync_records_archived_mail_gone_from_the_server(
    server: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """A complete sweep that finds an archived message on no folder says so, records it in
    vault.db, and search shows it as only copy."""
    assert main(["archive", "--account", "work"]) == 0
    server.expunge("INBOX", [1])
    capsys.readouterr()

    assert main(["sync"]) == 0

    out = capsys.readouterr().out
    assert (
        "  1 archived message is no longer on the server, so it is only in your vault now."
        in out.splitlines()
    )
    vault_db = load_config(check_vault=False).vault / DB_FILE
    with closing(sqlite3.connect(vault_db)) as connection:
        gone = connection.execute(
            "SELECT message_id FROM messages WHERE server_gone_at IS NOT NULL"
        ).fetchall()
    assert gone == [("<lunch-friday@example.com>",)]
    assert main(["search", "state:only"]) == 0
    (line,) = capsys.readouterr().out.splitlines()
    assert "  work  INBOX  ⊘  Ines Moreau  Lunch on Friday?" in line

    assert main(["sync"]) == 0  # Recorded already: nothing more to say.
    assert "only in your vault" not in capsys.readouterr().out


def test_a_partial_sync_leaves_gone_mail_unknown(
    server: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """A one-folder sync that sees an expunge can't make an only copy: search says why."""
    assert main(["archive", "--account", "work"]) == 0
    server.expunge("INBOX", [1])
    assert main(["sync", "--account", "work", "--folder", "INBOX"]) == 0
    capsys.readouterr()

    assert main(["search", "lunch"]) == 0

    out = capsys.readouterr()
    (line,) = out.out.splitlines()
    assert line.endswith("Lunch on Friday?  [server copy unknown]")
    assert "work: mail has left the server since its last full sync" in out.err
    assert "run mail-archive sync" in out.err


def test_without_a_vault_search_shows_server_mail_only(
    server: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """Before the first archive, there's no vault: nothing is made, and all is server only."""
    capsys.readouterr()
    assert main(["search", "lunch"]) == 0
    assert "  ☁  " in capsys.readouterr().out
    assert not (load_config(check_vault=False).vault / MARKER).exists()


def test_search_refuses_a_vault_on_a_drive_that_isnt_connected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """It can't tell what the vault holds, so it won't show archived mail as server only."""
    monkeypatch.setattr(vault_module, "_DRIVE_ROOTS", (tmp_path / "Volumes",))
    (tmp_path / "Volumes").mkdir()
    write_config(f'vault = "{tmp_path / "Volumes" / "Backup"}"\n' + WORK)

    assert main(["search", "lunch"]) == 1
    assert "where drives are mounted" in capsys.readouterr().err


def test_on_a_terminal_search_explains_the_glyphs(
    server: FakeImapServer, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The legend, and when each account's states date from, go to stderr."""
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    capsys.readouterr()
    assert main(["search", "lunch"]) == 0
    err = capsys.readouterr().err
    assert "☁ server only  ▣ in your vault  ⊘ only copy  • on backup drive" in err
    assert "As of the last full sync of work at " in err
