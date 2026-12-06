"""The search command, and what sync and archive do for state and search (#6); and how it
gathers a conversation's matches, as the TUI's list gathers its rows (#158).

Every string from mail goes through safe_line() before it reaches the terminal (D20).
"""

import argparse
import hashlib
import logging
import sqlite3
import tempfile
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from mail_archive import cli
from mail_archive.cli import main
from mail_archive.config import (
    Account,
    add_account,
    config_path,
    data_dir,
    default_vault,
    load_config,
    remove_account,
)
from mail_archive.core import listing
from mail_archive.core import vault as vault_module
from mail_archive.core.db import CACHE, CACHE_FILE, connect, load_migrations, migrate, transaction
from mail_archive.core.db import VAULT as VAULT_DB
from mail_archive.core.imap import ImapSession
from mail_archive.core.listing import SERVER, VAULT, Scope, account_folders, gathered
from mail_archive.core.models import HeaderRow
from mail_archive.core.search import index_vault, search
from mail_archive.core.state import attach_vault
from mail_archive.core.sync import LOCK_DIR
from mail_archive.core.vault import (
    DB_FILE,
    MAILDIR,
    MARKER,
    Vault,
    message_file_name,
    open_vault,
    retire_account,
    vault_lock,
)
from mail_archive.demo.fake_server import FakeImapServer, FakeImapSession
from mail_archive.demo.mailbox import TEMPORARY_PREFIX, VAULT_DIR
from tests.conftest import write_fstab
from tests.messages import INVOICE, PLAIN, crlf, note, with_message_ids
from tests.test_config import write_config

WHEN = datetime(2026, 9, 24, 7, 30, tzinfo=UTC)
ESC = chr(0x1B)
BEL = chr(0x07)
RLO = chr(0x202E)

#: The repository's root, whose README.md documents the command.
ROOT = Path(__file__).resolve().parents[1]

WORK = """\
[[accounts]]
id = "work"
email = "jade@work.example"
host = "mail.work.example"
"""


def configured_vault() -> Path:
    """The vault the test's config file names, or the default one."""
    return load_config(config_path(), default_vault=default_vault(), check_vault=False).vault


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


def test_me_is_each_accounts_address_in_the_config_file(
    server: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """to:me takes the config file's account addresses as me, in any case (#12)."""
    capsys.readouterr()
    assert main(["search", "to:me"]) == 0
    assert capsys.readouterr().out == "No messages match.\n"  # Not to jade@work.example.
    write_config(WORK.replace("jade@work.example", "Tobias@Example.org"))
    assert main(["search", "to:me"]) == 0
    lines = capsys.readouterr().out.splitlines()
    subjects = ("Note 1", "Lunch on Friday?", "Invoice LU-2026-0917")
    assert all(map(str.endswith, lines, subjects, strict=True))
    assert main(["search", "from:me"]) == 0
    assert capsys.readouterr().out == "No messages match.\n"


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


def test_a_limit_past_any_mailbox_shows_every_match(
    server: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """A --limit too big for SQLite's integers, even SQLite's largest, which leaves no room for
    the one more a search reads, is the same as every match."""
    capsys.readouterr()
    assert main(["search", "example"]) == 0
    every = capsys.readouterr().out
    for limit in (2**63 - 1, 10**30):
        assert main(["search", "--limit", str(limit), "example"]) == 0
        out = capsys.readouterr()
        assert out.out == every
        assert "more match" not in out.err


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


def test_a_retired_accounts_mail_is_searched_from_its_vault_copies_alone(
    server: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """Once the id is retired (D7), search lists the account's archived mail as its vault
    copies, in your vault, and none of its mail only on its server, which nothing can open.
    Listing the id again brings its server's rows back (#116)."""
    assert main(["archive", "--account", "work", "--folder", "INBOX"]) == 0
    removed, retirement = remove_account(
        "work",
        config_path(),
        lock_dir=data_dir() / LOCK_DIR,
        default_vault=default_vault(),
    )
    assert retirement is not None
    capsys.readouterr()

    assert main(["search", "example"]) == 0
    retired_lines = capsys.readouterr().out.splitlines()
    # INBOX's two, each archived; the invoice in Archive, which was never archived, is gone.
    subjects = ("Note 1", "Lunch on Friday?")
    assert all(map(str.endswith, retired_lines, subjects, strict=True))
    assert all("  ▣  " in line for line in retired_lines)
    assert main(["search", "state:server"]) == 0
    assert capsys.readouterr().out == "No messages match.\n"

    add_account(removed, config_path(), default_vault=default_vault())
    assert main(["search", "example"]) == 0
    listed = capsys.readouterr().out.splitlines()
    assert all(map(str.endswith, listed, (*subjects, "Invoice LU-2026-0917"), strict=True))
    assert main(["search", "state:server"]) == 0
    (line,) = capsys.readouterr().out.splitlines()
    assert "  ☁  " in line and line.endswith("Invoice LU-2026-0917")


#: My reply to Ines's lunch question (PLAIN), in its conversation by its References.
LUNCH_REPLY = crlf(
    """\
Date: Thu, 24 Sep 2026 11:30:00 +0200
From: Tobias Klein <tobias@example.org>
To: Ines Moreau <ines@example.com>
Subject: Re: Lunch on Friday?
Message-ID: <lunch-reply@example.org>
In-Reply-To: <lunch-friday@example.com>
References: <lunch-friday@example.com>
MIME-Version: 1.0
Content-Type: text/plain; charset=utf-8

Friday works.
"""
)


def retire_tobias(server: FakeImapServer) -> Account:
    """Give work the address its mail is to, add my reply to the lunch question to its INBOX,
    sync, archive INBOX, and take work out of the config file, as account remove does: its id
    is retired, with its address (#223).

    Returns:
        work's config entry, as it was removed.
    """
    write_config(WORK.replace("jade@work.example", "Tobias@Example.org"))
    server.add_message("INBOX", LUNCH_REPLY, internal_date=WHEN + timedelta(hours=2))
    assert main(["sync"]) == 0
    assert main(["archive", "--account", "work", "--folder", "INBOX"]) == 0
    removed, retirement = remove_account(
        "work", config_path(), lock_dir=data_dir() / LOCK_DIR, default_vault=default_vault()
    )
    assert retirement is not None and retirement.email == "Tobias@Example.org"
    return removed


def found_subjects(capsys: pytest.CaptureFixture[str], query: str) -> list[str]:
    """Search, a message a line, and give each hit's subject, newest first."""
    capsys.readouterr()
    assert main(["search", "--flat", query]) == 0
    lines = capsys.readouterr().out.splitlines()
    if lines == ["No messages match."]:
        return []
    return [line.rsplit("  ", 1)[-1] for line in lines]


def test_a_retired_accounts_own_address_is_still_me(
    server: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """Once the id is retired (D7), its address is still me, as account remove recorded it
    (#223): to:me finds its archived mail to it, from:me what it sent, and is:needs-reply the
    mail to it that no later message from me answers. An id the config file lists again is its
    entry's account, whose address alone is mine, whatever vault.db still records."""
    removed = retire_tobias(server)

    assert found_subjects(capsys, "to:me") == ["Note 1", "Lunch on Friday?"]
    assert found_subjects(capsys, "from:me") == ["Re: Lunch on Friday?"]
    assert found_subjects(capsys, "is:needs-reply") == ["Note 1"]

    add_account(removed, config_path(), default_vault=default_vault())
    retire_account(  # As a resume that didn't finish leaves it, with another address.
        configured_vault(),
        "work",
        host=removed.host,
        username=removed.username,
        email="ines@example.com",
    )
    assert found_subjects(capsys, "from:me") == ["Re: Lunch on Friday?"]
    assert found_subjects(capsys, "to:me") == ["Note 1", "Lunch on Friday?", "Invoice LU-2026-0917"]


def test_a_retirement_recorded_before_addresses_were_kept_searches_as_before(
    server: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """A vault.db made before vault migration 0013, whose retirement records no address, loads,
    and search reads it and migrates it: that account's mail is nobody's, as before #223, so
    to:me, from:me and is:needs-reply find none of it, while the rest of search finds it."""
    retire_tobias(server)
    path = configured_vault() / DB_FILE
    migrations = load_migrations(VAULT_DB)
    (number,) = [each.number for each in migrations if each.name == "retired_addresses"]
    with closing(connect(path, VAULT_DB)) as vault_db:
        migrate(vault_db, migrations, number - 1)

    for query in ("to:me", "from:me", "is:needs-reply"):
        assert found_subjects(capsys, query) == []
    assert found_subjects(capsys, "lunch") == ["Re: Lunch on Friday?", "Lunch on Friday?"]
    with closing(connect(path, VAULT_DB)) as vault_db:
        records = vault_db.execute("SELECT account, email FROM retired_accounts").fetchall()
    assert records == [("work", None)]


HTML_MENU = crlf(
    """\
Date: Thu, 24 Sep 2026 09:00:00 +0000
From: Ines Moreau <ines@example.com>
To: Jade <jade@work.example>
Subject: The offsite menu
Message-ID: <menu-html@example.com>
MIME-Version: 1.0
Content-Type: multipart/alternative; boundary="menu"

--menu
Content-Type: text/plain; charset=utf-8

See the menu.
--menu
Content-Type: text/html; charset=utf-8

<p>See the menu: a <b>persimmon</b> tart.</p>
--menu--
"""
)


def test_archived_mail_is_found_by_words_only_in_its_html(
    server: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """archive indexes HTML parts' text too (#8); and mail indexed before from its text/plain
    parts alone is indexed again by the next search."""
    server.add_message("INBOX", HTML_MENU, internal_date=WHEN + timedelta(hours=2))
    assert main(["sync"]) == 0
    assert main(["archive", "--account", "work", "--folder", "INBOX"]) == 0
    capsys.readouterr()
    assert main(["search", "persimmon"]) == 0
    (line,) = capsys.readouterr().out.splitlines()
    assert line.endswith("The offsite menu")

    (data_dir() / CACHE_FILE).unlink()
    for leftover in data_dir().glob(f"{CACHE_FILE}-*"):
        leftover.unlink()
    assert main(["sync"]) == 0
    vault = open_vault(configured_vault())
    with closing(connect(data_dir() / CACHE_FILE, CACHE)) as cache:
        with attach_vault(cache, vault):
            index_vault(cache, vault)  # As before #8: the text/plain parts alone.
            assert search(cache, "persimmon").hits == []
    capsys.readouterr()
    assert main(["search", "persimmon"]) == 0
    (line,) = capsys.readouterr().out.splitlines()
    assert line.endswith("The offsite menu")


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
    vault_db = configured_vault() / DB_FILE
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


def test_sync_links_archived_mail_another_client_moved_by_its_bytes(
    server: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """Another client moves an archived message without a Message-ID to Archive. The sync after
    it fetches the message there, finds the copy's bytes, and says so: search shows the message
    once, in your vault, where it is now. The next sync fetches nothing (#78)."""
    raw = with_message_ids("Without an id")
    uid = server.add_message("INBOX", raw, internal_date=WHEN)
    assert main(["sync"]) == 0
    assert main(["archive", "--account", "work"]) == 0
    server.expunge("INBOX", [uid])
    server.add_message("Archive", raw, internal_date=WHEN)
    capsys.readouterr()

    assert main(["sync"]) == 0

    assert (
        "  Found 1 archived message on the server by its bytes, under another UID or in another "
        "folder." in capsys.readouterr().out.splitlines()
    )
    assert main(["search", "without"]) == 0
    (line,) = capsys.readouterr().out.splitlines()
    assert "  work  Archive  ▣  Ines Moreau  Without an id" in line
    server.calls.clear()
    assert main(["sync"]) == 0
    assert server.calls.count("fetch_messages") == 0
    assert "by its bytes" not in capsys.readouterr().out


def test_a_sync_while_the_vault_is_in_use_keeps_resized_mail_unknown(
    server: FakeImapServer, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another client moved archived mail without a Message-ID to Archive; then cache.db is new,
    and the server renumbered Archive under new sizes. A sync while another command holds the
    vault can't link the mail, but it still marks Archive's rows, which the vault's copies say
    came from before a renumbering: search shows the copy unknown, never only copy. The next
    sync links it (#78)."""
    raw = with_message_ids("Without an id")
    uid = server.add_message("INBOX", raw, internal_date=WHEN)
    assert main(["sync"]) == 0
    assert main(["archive", "--account", "work"]) == 0
    server.expunge("INBOX", [uid])
    server.add_message("Archive", raw, internal_date=WHEN)
    assert main(["sync"]) == 0
    for path in data_dir().glob(f"{CACHE_FILE}*"):
        path.unlink()
    server.reset_uidvalidity("Archive")
    fetch_headers = FakeImapSession.fetch_headers

    def resized(session: FakeImapSession, uids: object) -> list[HeaderRow]:
        return [replace(row, size=row.size + 7) for row in fetch_headers(session, uids)]  # type: ignore[arg-type]

    monkeypatch.setattr(FakeImapSession, "fetch_headers", resized)
    with vault_lock(data_dir() / LOCK_DIR, open_vault(configured_vault())):
        assert main(["sync"]) == 0
    capsys.readouterr()

    assert main(["search", "without"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 2 and "⊘" not in "".join(lines)
    assert lines[1].endswith("Without an id  [server copy unknown]")

    assert main(["sync"]) == 0
    capsys.readouterr()
    assert main(["search", "without"]) == 0
    (line,) = capsys.readouterr().out.splitlines()
    assert "  work  Archive  ▣  Ines Moreau  Without an id" in line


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
    assert "work: mail has left the server since its last full sync began" in out.err
    assert "run mail-archive sync" in out.err


def test_without_a_vault_search_shows_server_mail_only(
    server: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """Before the first archive, there's no vault: nothing is made, and all is server only."""
    capsys.readouterr()
    assert main(["search", "lunch"]) == 0
    assert "  ☁  " in capsys.readouterr().out
    assert not (configured_vault() / MARKER).exists()


def test_search_refuses_a_vault_on_a_drive_that_isnt_connected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """It can't tell what the vault holds, so it won't show archived mail as server only."""
    monkeypatch.setattr(vault_module, "_DRIVE_ROOTS", (tmp_path / "Volumes",))
    (tmp_path / "Volumes").mkdir()
    root = tmp_path / "Volumes" / "Backup"
    write_config(f'vault = "{root}"\n' + WORK)

    assert main(["search", "lunch"]) == 1
    assert capsys.readouterr().err == (
        f"mail-archive: error: search can't read the vault at {root}: it isn't there, and "
        f"{tmp_path / 'Volumes'} is where drives are mounted; if the vault is on an external "
        "drive, connect it, then search again; if that vault is gone for good, point the vault "
        "key elsewhere\n"
    )


@pytest.mark.parametrize("kind", ["folder", "top"])
def test_search_refuses_a_vault_whose_fstab_drive_isnt_mounted(
    server: FakeImapServer,
    tmp_path: Path,
    fstab: Path,
    mounted: set[Path],
    capsys: pytest.CaptureFixture[str],
    kind: str,
) -> None:
    """On Linux a drive's mount point stays behind, empty, while the drive isn't mounted, as if
    no vault had been made there, whether the vault is below it or is it: search refuses,
    naming the mount point, rather than show archived mail as server only (#75), and says only
    what helps a search, not the config check's advice about accounts. With the drive mounted
    again, it searches."""
    mount_point = tmp_path / "mnt" / "my backup"
    mount_point.mkdir(parents=True)
    write_fstab(fstab, Path("/"), mount_point)
    root = mount_point / "MailArchive" if kind == "folder" else mount_point
    write_config(f'vault = "{root}"\n' + WORK)
    mounted.add(mount_point)
    assert main(["archive", "--account", "work"]) == 0
    drive = tmp_path / "drive"
    mount_point.rename(drive)  # Unmounted: the drive goes, and its mount point stays, empty.
    mount_point.mkdir()
    mounted.discard(mount_point)
    capsys.readouterr()

    assert main(["search", "lunch"]) == 1
    out = capsys.readouterr()
    assert out.out == ""
    assert out.err == (
        f"mail-archive: error: search can't read the vault at {root}: {fstab} mounts its drive "
        f"at {mount_point}, and nothing is mounted there; mount the drive, then search again; "
        "if that vault is gone for good, point the vault key elsewhere\n"
    )

    mount_point.rmdir()
    drive.rename(mount_point)
    mounted.add(mount_point)
    assert main(["search", "lunch"]) == 0
    assert capsys.readouterr().out.splitlines()[0].endswith("▣  Ines Moreau  Lunch on Friday?")


def test_search_keeps_the_reason_when_fstab_cant_be_read(
    server: FakeImapServer, fstab: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """/etc/fstab may list the vault's drive, so a search doesn't go on without it: it says why,
    as #75 does, to make it readable, and to search again."""
    fstab.mkdir(parents=True)  # Reading it fails, as for a file that can't be read.
    capsys.readouterr()

    assert main(["search", "lunch"]) == 1
    assert capsys.readouterr().err == (
        f"mail-archive: error: search can't read the vault at {configured_vault()}: {fstab}, "
        "which says where drives are mounted, can't be read (Is a directory), so it can't be "
        "told whether the vault's drive is mounted; make it readable, then search again; if "
        "that vault is gone for good, point the vault key elsewhere\n"
    )


def test_a_vault_of_your_own_where_a_demo_keeps_its_own_is_still_checked(
    server: FakeImapServer,
    tmp_path: Path,
    fstab: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Only the demo's backends let its vault skip the mount check, never a path or a name
    (#89): a vault of your own where a demo run keeps its vault, in a directory named as the
    demo's in the system's temporary directory, is still refused while /etc/fstab can't be
    read, by archive as it would make it, and by search."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    root = Path(tempfile.gettempdir()) / f"{TEMPORARY_PREFIX}mine" / VAULT_DIR
    root.parent.mkdir(parents=True)
    write_config(f'vault = "{root}"\n' + WORK)
    fstab.mkdir(parents=True)  # Reading it fails, as for a file that can't be read.
    why = (
        f"{fstab}, which says where drives are mounted, can't be read (Is a directory), so it "
        "can't be told whether the vault's drive is mounted; make it readable"
    )
    capsys.readouterr()

    assert main(["archive", "--account", "work"]) == 1
    assert capsys.readouterr().err == (
        f"mail-archive: error: can't make the vault at {root}: {why}, then try again\n"
    )
    assert main(["search", "lunch"]) == 1
    assert capsys.readouterr().err == (
        f"mail-archive: error: search can't read the vault at {root}: {why}, then search "
        "again; if that vault is gone for good, point the vault key elsewhere\n"
    )
    assert not root.exists()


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


def test_when_the_last_full_sync_stands_search_says_what_unknown_means(
    server: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """A copy the server may hold under another UID, after a renumbering, is unknown although
    the sweep stands, when the sync found no message whose bytes are its own: the note says so,
    and that another sync won't help."""
    assert main(["archive", "--account", "work"]) == 0
    server.expunge("INBOX", [1])
    server.reset_uidvalidity("INBOX")
    assert main(["sync"]) == 0
    capsys.readouterr()

    assert main(["search", "lunch"]) == 0

    out = capsys.readouterr()
    assert out.out.splitlines()[0].endswith("Lunch on Friday?  [server copy unknown]")
    assert "work: the server may still hold these under other UIDs" in out.err
    assert "Each full sync matches such mail to the server's by its bytes where it can" in out.err
    assert "run mail-archive sync" not in out.err


def test_the_note_reads_the_sweeps_the_states_were_worked_out_from(
    server: FakeImapServer, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sync that commits while a search runs changes neither its hits nor its notes: the
    sweeps the notes explain are read in the search's own snapshot."""
    assert main(["archive", "--account", "work"]) == 0
    server.expunge("INBOX", [1])
    server.reset_uidvalidity("INBOX")
    assert main(["sync"]) == 0
    capsys.readouterr()
    real_search = cli.search

    def search_then_sync(*args: object, **options: object) -> object:
        results = real_search(*args, **options)  # type: ignore[arg-type]
        with closing(connect(data_dir() / CACHE_FILE, CACHE)) as other:
            with transaction(other):  # As a sync of one folder that found mail gone.
                other.execute("UPDATE accounts SET dirty = 1")
        return results

    monkeypatch.setattr(cli, "search", search_then_sync)
    assert main(["search", "lunch"]) == 0

    err = capsys.readouterr().err
    assert "work: the server may still hold these under other UIDs" in err
    assert "run mail-archive sync" not in err


def test_wide_characters_keep_the_columns_aligned(
    server: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """A sender's name in Chinese takes two cells a character, and the subjects still start in
    one column."""
    wide = crlf(
        "Date: Thu, 24 Sep 2026 10:48:00 +0200\n"
        f"From: =?UTF-8?B?{_b64('王小明')}?= <wang@example.org>\n"
        "To: jade@work.example\nSubject: Notes from the example office\n"
        "Message-ID: <wide@example.org>\n\nBody.\n"
    )
    server.add_message("INBOX", wide, internal_date=WHEN + timedelta(days=1))
    assert main(["sync"]) == 0
    capsys.readouterr()

    assert main(["search", "example"]) == 0

    lines = capsys.readouterr().out.splitlines()
    columns = {
        cli._width(line[: line.index(subject)])
        for line, subject in zip(
            lines,
            ["Notes from the example office", "Note 1", "Lunch on Friday?", "Invoice"],
            strict=True,
        )
    }
    assert len(columns) == 1
    assert cli._clip("王小明" * 10, 7) == "王小明…"


def test_a_date_no_calendar_holds_prints_as_dashes() -> None:
    """A Date header can claim a moment past year 9999 in the local zone; it prints as dashes."""
    assert cli._moment(253402343999 + 86400) == "-" * 16
    assert cli._moment(-(10**15)) == "-" * 16


def test_a_moment_the_local_zone_dates_9999_12_31_prints_that_day(
    server: FakeImapServer, local_zone: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """search prints the local date of mail the local zone dates 9999-12-31, west of UTC and
    east, up to the day's last minute, which west of UTC is in year 10000 at UTC (#374). It
    used to print dashes, as a moment past that day there still does."""
    last = int(datetime(9999, 12, 31, 23, 59, tzinfo=ZoneInfo(local_zone)).timestamp())
    with closing(connect(data_dir() / CACHE_FILE, CACHE)) as cache, transaction(cache):
        cache.execute(
            "UPDATE server_messages SET internal_date = ? WHERE subject = 'Note 1'", (last,)
        )
    capsys.readouterr()
    assert main(["search", "subject:note"]) == 0
    (line,) = capsys.readouterr().out.splitlines()
    assert line.startswith("9999-12-31 23:59  work  INBOX"), line
    assert cli._moment(last + 60) == "-" * 16


def test_options_before_search_keep_their_values() -> None:
    """The options before the command that take a value, --demo-size N and --demo-seed S (#5),
    are passed over with it, so that the command is found, and its negated terms are kept as
    terms."""
    parser = cli.build_parser()
    arranged = cli._query_after_dashes(
        ["--demo", "--demo-size", "20000", "--demo-seed=7", "search", "-is:read", "x"], parser
    )
    assert arranged == [
        "--demo", "--demo-size", "20000", "--demo-seed=7", "search", "--", "-is:read", "x",
    ]  # fmt: skip
    # A unique prefix stands for its option, as argparse lets it.
    assert cli._query_after_dashes(["--demo-si", "5", "search", "-has:attachment"], parser) == [
        "--demo-si", "5", "search", "--", "-has:attachment",
    ]  # fmt: skip
    args = parser.parse_args(arranged)
    assert (args.demo, args.demo_size, args.demo_seed) == (True, 20000, 7)
    assert (args.command, args.query) == ("search", ["-is:read", "x"])


def test_an_option_named_in_full_is_never_another_s_prefix() -> None:
    """A flag whose name begins the only option that takes a value is that flag, as argparse
    reads it: the word after it is the command. #77's --demo begins two, --demo-size and
    --demo-seed, so a parser of the test's own, with --demo-size alone, shows it."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--demo", action="store_true")
    parser.add_argument("--demo-size", type=int)
    parser.add_subparsers(dest="command").add_parser("search").add_argument("query", nargs="*")
    arranged = cli._query_after_dashes(["--demo", "search", "-is:read"], parser)
    assert arranged == ["--demo", "search", "--", "-is:read"]
    args = parser.parse_args(arranged)
    assert (args.demo, args.demo_size, args.query) == (True, None, ["-is:read"])


def test_archive_reports_before_it_indexes_and_indexing_never_fails_it(
    server: FakeImapServer, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the archive did is printed first; then indexing, outside the vault's lock, warns of
    whatever stops it, and the archive's exit status stands."""
    events: list[str] = []

    def broken_index(cache: object, vault: Vault, **options: object) -> None:
        with vault_lock(data_dir() / LOCK_DIR, vault):  # Free: the archive let go of it.
            events.append("index")
        raise RuntimeError("an indexer bug")

    real_report = cli._report_archive

    def report(*args: object) -> int:
        events.append("report")
        return real_report(*args)  # type: ignore[arg-type]

    monkeypatch.setattr(cli, "index_vault", broken_index)
    monkeypatch.setattr(cli, "_report_archive", report)
    capsys.readouterr()

    assert main(["archive", "--account", "work"]) == 0

    out = capsys.readouterr()
    assert events == ["report", "index"]
    assert "Archived work: 3 messages" in out.out
    assert "couldn't index the archived mail for search" in out.err
    assert "RuntimeError: an indexer bug" in out.err

    assert main(["search", "lunch"]) == 0  # Search warns the same, and searches all the same.
    out = capsys.readouterr()
    assert "Lunch on Friday?" in out.out
    assert "RuntimeError: an indexer bug" in out.err


def test_a_message_too_deep_to_parse_never_stops_the_commands(
    server: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """As the reviewers placed one in the vault: archive and search carry on, and it is found by
    its headers."""
    assert main(["archive", "--account", "work"]) == 0
    vault_root = configured_vault()
    inner = b"Subject: core\r\nContent-Type: text/plain\r\n\r\ncore text\r\n"
    for _ in range(1200):
        inner = b"Subject: wrap\r\nContent-Type: message/rfc822\r\n\r\n" + inner
    raw = (
        b"From: Odd <odd@example.org>\r\nTo: jade@work.example\r\nSubject: nested deep\r\n"
        b"Message-ID: <nested@example.org>\r\nMIME-Version: 1.0\r\n" + inner
    )
    with closing(sqlite3.connect(vault_root / DB_FILE)) as db:
        folder_id, path, uidvalidity = db.execute(
            "SELECT vf.id, vf.path, m.uidvalidity FROM folders vf JOIN messages m "
            "ON m.folder_id = vf.id LIMIT 1"
        ).fetchone()
        name = message_file_name(uidvalidity, 77, ())
        (vault_root / MAILDIR / "work" / path / "cur" / name).write_bytes(raw)
        with db:
            db.execute(
                "INSERT INTO messages (account, folder_id, uidvalidity, uid, message_id, "
                "identity, rfc822_size, size, sha256, file_name, internal_date, archived_at) "
                "VALUES ('work', ?, ?, 77, '<nested@example.org>', ?, ?, ?, ?, ?, 0, 0)",
                (
                    folder_id,
                    uidvalidity,
                    f"mid:{len(raw)}:<nested@example.org>",
                    len(raw),
                    len(raw),
                    hashlib.sha256(raw).hexdigest(),
                    name,
                ),
            )
    capsys.readouterr()

    assert main(["search", "nested"]) == 0
    (line,) = capsys.readouterr().out.splitlines()
    assert line.endswith("  ⊘  Odd  nested deep")  # Its identity is on no server row.
    server.add_message("INBOX", note(2), internal_date=WHEN + timedelta(days=2))
    assert main(["sync"]) == 0
    assert main(["archive", "--account", "work"]) == 0
    assert "Archived work: 1 message" in capsys.readouterr().out


# --- A conversation's matches together (#158) ----------------------------------------------------


def plans(
    name: str, *references: str, subject: str = "Plans for Friday", sender: str | None = None
) -> bytes:
    """A message of a conversation, from a made-up sender.

    Args:
        name: The sender's first name, lowercase: the message's Message-ID is
            ``<name@example.com>``, from that address.
        *references: The names of the messages it replies to, oldest first.
        subject: Its subject, as its header field writes it.
        sender: The sender's name, as its header field writes it; None for the name, titled.

    Returns:
        The message's bytes.
    """
    lines = [
        "Date: Mon, 21 Sep 2026 08:00:00 +0000",
        f"From: {sender or name.title()} <{name}@example.com>",
        "To: jade@work.example",
        f"Subject: {subject}",
        f"Message-ID: <{name}@example.com>",
    ]
    if references:
        lines.append("References: " + " ".join(f"<{each}@example.com>" for each in references))
    return crlf("\n".join([*lines, "", f"From {name.title()}.", ""]))


#: Where each message of the conversation is, and when the server received it: Dana's in INBOX,
#: Tobias's reply in Sent, and Priya's reply to both in INBOX, around Ines's Lunch on Friday?.
PLANS = {
    "dana": ("INBOX", (), WHEN - timedelta(days=2)),
    "tobias": ("Sent", ("dana",), WHEN - timedelta(days=1)),
    "priya": ("INBOX", ("dana", "tobias"), WHEN + timedelta(days=1)),
}


@pytest.fixture
def conversation(server: FakeImapServer) -> dict[str, int]:
    """The work account's server, with a conversation of three messages besides, synced.

    Returns:
        Each message's UID, by its sender's name (:data:`PLANS`).
    """
    server.add_folder("Sent", special_use="\\Sent")
    uids = {
        name: server.add_message(folder, plans(name, *references), internal_date=when)
        for name, (folder, references, when) in PLANS.items()
    }
    assert main(["sync"]) == 0
    return uids


def gathered_lines(states: dict[str, str], width: int) -> list[str]:
    """The conversation as search prints it: a line for it, then its matches set in below it,
    newest first.

    Args:
        states: Each message's state glyph, by its sender's name.
        width: The sender column's width.

    Returns:
        The lines.
    """
    newest = PLANS["priya"][2]
    return [
        f"{local(newest)}  work  Dana, Tobias, Priya (3 messages)  Plans for Friday",
        *(
            f"  {local(PLANS[name][2])}  work  {PLANS[name][0]:<5}  {states[name]}  "
            f"{name.title():<{width}}  Plans for Friday"
            for name in ("priya", "tobias", "dana")
        ),
    ]


def test_a_conversations_matches_print_together_below_a_line_for_it(
    conversation: dict[str, int], capsys: pytest.CaptureFixture[str]
) -> None:
    """A query whose matches are in one conversation prints them together, set in below a line
    for it, where its newest match is: that match's day, the account, who wrote the
    conversation, how many messages it holds and the subject, as the TUI's list shows its row.
    A message alone prints on its line, as before. For the same query, the TUI's search shows
    the same conversation, a row at its newest match that stands for its matches alone (#289),
    then the message alone; and the TUI's list shows the same conversation: one row of the same
    three messages, which its thread view shows (#158)."""
    capsys.readouterr()

    assert main(["search", "friday"]) == 0

    lines = capsys.readouterr().out.splitlines()
    together = gathered_lines(dict.fromkeys(PLANS, "☁"), len("Ines Moreau"))
    assert lines == [*together, f"{local(WHEN)}  work  INBOX  ☁  Ines Moreau  Lunch on Friday?"]
    with closing(connect(data_dir() / CACHE_FILE, CACHE)) as cache, attach_vault(cache, None):
        hits = search(cache, "friday").hits
        first, alone = gathered(cache, hits)
        assert [hit.subject for hit in alone.hits] == ["Lunch on Friday?"]
        tui = listing.found(cache, "friday", conversations=True)  # What the TUI's search lists.
        assert [row.keys for row in tui.rows] == [
            tuple((SERVER, hit.id) for hit in first.hits),
            ((SERVER, alone.hits[0].id),),
        ]
        assert (tui.rows[0].thread, tui.rows[0].messages) == (first.thread, first.messages)
        (inbox,) = [
            folder.source
            for folder in account_folders(cache, "work")
            if folder.name == "INBOX" and folder.source is not None
        ]
        (row,) = [
            row
            for row in listing.page(cache, inbox, Scope.ALL, conversations=True)
            if row.thread == first.thread
        ]
        assert first.thread is not None and (row.messages, first.messages) == (3, 3)
        assert row.senders == first.senders
        thread_view = listing.conversation_rows(cache, row.members)
        assert {(each.kind, each.id) for each in thread_view} == {
            (SERVER, hit.id) for hit in first.hits
        }


def test_flat_prints_one_message_a_line_as_before(
    conversation: dict[str, int], capsys: pytest.CaptureFixture[str]
) -> None:
    """--flat prints each match on a line of its own, newest first, never gathered: what search
    printed before #158, for scripts that read it line by line. It can come anywhere among the
    query's words."""
    capsys.readouterr()

    assert main(["search", "--flat", "friday"]) == 0

    flat = capsys.readouterr().out.splitlines()
    sent = WHEN - timedelta(days=1)
    assert flat == [
        f"{local(WHEN + timedelta(days=1))}  work  INBOX  ☁  Priya        Plans for Friday",
        f"{local(WHEN)}  work  INBOX  ☁  Ines Moreau  Lunch on Friday?",
        f"{local(sent)}  work  Sent   ☁  Tobias       Plans for Friday",
        f"{local(WHEN - timedelta(days=2))}  work  INBOX  ☁  Dana         Plans for Friday",
    ]
    assert main(["search", "friday", "-is:starred", "--flat"]) == 0
    assert capsys.readouterr().out.splitlines() == flat


def test_a_vault_only_copys_match_is_gathered_into_its_conversation(
    server: FakeImapServer,
    conversation: dict[str, int],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dana's message and Tobias's reply are archived, then leave the server: their matches are
    vault copies, gathered into the conversation of Priya's reply, still on the server, as the
    list gathers them. With a new cache.db, which has no row of either, search indexes their
    files, then threads them by their own headers (#103) before it gathers, without waiting for
    a sync; until they are threaded, each prints alone."""
    assert main(["archive", "--account", "work"]) == 0
    server.expunge("INBOX", [conversation["dana"]])
    server.expunge("Sent", [conversation["tobias"]])
    assert main(["sync"]) == 0
    capsys.readouterr()
    together = gathered_lines({"priya": "▣", "tobias": "⊘", "dana": "⊘"}, len("Tobias"))

    assert main(["search", "plans"]) == 0
    assert capsys.readouterr().out.splitlines() == together

    for path in data_dir().glob(f"{CACHE_FILE}*"):
        path.unlink()  # Disposable (D8).
    assert main(["sync"]) == 0
    with monkeypatch.context() as patch:
        patch.setattr(cli, "update_indexed", lambda cache, *, retired: None)
        capsys.readouterr()
        assert main(["search", "plans"]) == 0  # Indexes them, but doesn't thread them.
    assert capsys.readouterr().out.splitlines() == [line[2:] for line in together[1:]]

    assert main(["search", "plans"]) == 0
    assert capsys.readouterr().out.splitlines() == together
    with closing(connect(data_dir() / CACHE_FILE, CACHE)) as cache:
        with attach_vault(cache, open_vault(configured_vault())):
            (inbox,) = [
                folder.source
                for folder in account_folders(cache, "work")
                if folder.name == "INBOX" and folder.source is not None
            ]
            rows = listing.page(cache, inbox, Scope.ALL, conversations=True)
            (row,) = [row for row in rows if row.subject == "Plans for Friday"]
            (first,) = gathered(cache, search(cache, "plans").hits)
            assert row.thread is not None and row.thread == first.thread
            assert row.messages == first.messages == 3
            assert [hit.kind for hit in first.hits] == ["server", "vault", "vault"]
            members = listing.conversation_rows(cache, row.members)
            assert [(each.kind, each.from_address) for each in members] == [
                (VAULT, "dana@example.com"),
                (VAULT, "tobias@example.com"),
                (SERVER, "priya@example.com"),
            ]


def test_a_retired_accounts_matches_are_gathered_from_its_vault_copies(
    conversation: dict[str, int], capsys: pytest.CaptureFixture[str]
) -> None:
    """Once the id is retired (D7), its matches are its vault copies, gathered into the
    conversations its folders list from those copies alone (#116): Tobias's reply in Sent,
    never archived, is neither a match nor counted, though the header cache still has its
    row."""
    assert main(["archive", "--account", "work", "--folder", "INBOX"]) == 0
    remove_account(
        "work", config_path(), lock_dir=data_dir() / LOCK_DIR, default_vault=default_vault()
    )
    capsys.readouterr()

    assert main(["search", "plans"]) == 0

    priya, dana = (local(PLANS[name][2]) for name in ("priya", "dana"))
    assert capsys.readouterr().out.splitlines() == [
        f"{priya}  work  Dana, Priya (2 messages)  Plans for Friday",
        f"  {priya}  work  INBOX  ▣  Priya  Plans for Friday",
        f"  {dana}  work  INBOX  ▣  Dana   Plans for Friday",
    ]


def test_with_a_new_cache_db_a_retired_accounts_matches_are_gathered_as_its_folders_list_them(
    conversation: dict[str, int], capsys: pytest.CaptureFixture[str]
) -> None:
    """With a new cache.db, which holds no row of a retired account's mail, search threads the
    copies it indexes by their own files before it gathers, waiting for no sweep, since none of
    a retired account will ever come (D7, #116). So its matches are gathered into the
    conversations its folders list in the TUI, of the same messages (#224)."""
    assert main(["archive", "--account", "work"]) == 0
    remove_account(
        "work", config_path(), lock_dir=data_dir() / LOCK_DIR, default_vault=default_vault()
    )
    for path in data_dir().glob(f"{CACHE_FILE}*"):
        path.unlink()  # Disposable (D8); nothing syncs a retired account to fill it again.
    capsys.readouterr()

    assert main(["search", "plans"]) == 0

    # The cache knows nothing of its server: every copy's server copy is unknown (D9).
    priya, tobias, dana = (local(PLANS[name][2]) for name in ("priya", "tobias", "dana"))
    unknown = "Plans for Friday  [server copy unknown]"
    assert capsys.readouterr().out.splitlines() == [
        f"{priya}  work  Dana, Tobias, Priya (3 messages)  Plans for Friday",
        f"  {priya}  work  INBOX  ▣  Priya   {unknown}",
        f"  {tobias}  work  Sent   ▣  Tobias  {unknown}",
        f"  {dana}  work  INBOX  ▣  Dana    {unknown}",
    ]
    with closing(connect(data_dir() / CACHE_FILE, CACHE)) as cache:
        with attach_vault(cache, open_vault(configured_vault())):
            hits = search(cache, "plans", retired=["work"]).hits
            (first,) = gathered(cache, hits, retired=["work"])
            sources = {
                folder.name: folder.source
                for _, folders in listing.retired_folders(cache)
                for folder in folders
                if folder.source is not None
            }
            for name in ("INBOX", "Sent"):
                rows = listing.page(cache, sources[name], Scope.ALL, conversations=True)
                (row,) = [row for row in rows if row.thread == first.thread]
                assert first.thread is not None and row.messages == first.messages == 3
                assert row.senders == first.senders
                members = listing.conversation_rows(cache, row.members)
                assert {(each.kind, each.id) for each in members} == {
                    (VAULT, hit.id) for hit in first.hits
                }


def test_a_conversations_line_reaches_the_terminal_inert(
    server: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """Escape sequences, bidirectional controls and line breaks in the senders and the subject
    print as plain text on the conversation's own line (D20)."""
    hostile = f"=?UTF-8?B?{_b64(f'Pay {ESC}]0;owned{BEL} now{RLO}fdp.exe\nForged')}?="
    evil = f"=?UTF-8?B?{_b64(f'Evil{ESC}[31m Corp')}?="
    server.add_message(
        "INBOX", plans("evil", subject=hostile, sender=evil), internal_date=WHEN + timedelta(1)
    )
    server.add_message(
        "INBOX", plans("ines", "evil", subject=hostile), internal_date=WHEN + timedelta(2)
    )
    assert main(["sync"]) == 0
    capsys.readouterr()

    assert main(["search", "forged"]) == 0

    out = capsys.readouterr().out
    assert ESC not in out and BEL not in out and RLO not in out
    header, *matches = out.splitlines()
    assert header.endswith("  Evil[31m Corp, Ines (2 messages)  Pay ]0;owned nowfdp.exe Forged")
    assert len(matches) == 2 and all(line.startswith("  ") for line in matches)


def test_search_threads_on_the_cache_alone_and_a_failure_never_stops_it(
    server: FakeImapServer,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """search threads what it indexed with vault.db detached, so that the write transaction
    takes no lock of vault.db's. Whatever stops the threading is logged by its kind alone,
    since what it says could quote a message, and the search runs all the same."""
    assert main(["archive", "--account", "work"]) == 0
    attached: list[list[str]] = []

    def broken(cache: sqlite3.Connection, *, retired: object) -> None:
        attached.append([name for _, name, _ in cache.execute("PRAGMA database_list")])
        raise RuntimeError("a threading bug that quotes Lunch on Friday?")

    monkeypatch.setattr(cli, "update_indexed", broken)
    capsys.readouterr()

    with caplog.at_level(logging.WARNING, logger="mail_archive"):
        assert main(["search", "lunch"]) == 0

    (line,) = capsys.readouterr().out.splitlines()
    assert line.endswith("Lunch on Friday?")
    (names,) = attached
    assert "main" in names and "vault" not in names
    assert "couldn't thread the archived mail into conversations (RuntimeError)" in caplog.text
    assert "quotes" not in caplog.text


def test_help_and_readme_name_the_flat_option_and_what_the_default_prints(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """search --help and README.md both name --flat, and say what search prints without it."""
    with pytest.raises(SystemExit) as helped:
        main(["search", "--help"])
    assert helped.value.code == 0
    words = " ".join(capsys.readouterr().out.split())  # As argparse wraps them.
    assert "--flat show one message a line" in words
    assert "(default: a conversation's matches together, below a line for it)" in words
    readme = " ".join((ROOT / "README.md").read_text().split())
    assert "uv run mail-archive search --flat" in readme
    assert "By default, the matches of one conversation print together" in readme
