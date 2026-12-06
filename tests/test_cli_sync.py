"""The sync and account test commands, against the fake server."""

import dataclasses
import io
import logging
import re
import sqlite3
import subprocess
import sys
import textwrap
import time
from datetime import UTC, datetime

import pytest

from mail_archive import cli
from mail_archive.cli import main
from mail_archive.config import (
    Account,
    config_path,
    data_dir,
    default_vault,
    load_config,
    make_account,
)
from mail_archive.core.db import CACHE_FILE
from mail_archive.core.imap import (
    ImapCommandError,
    ImapConnectionError,
    ImapLoginError,
    ImapSession,
)
from mail_archive.core.logs import LOG_FILE
from mail_archive.core.models import FolderInfo, IdentityRow
from mail_archive.core.sync import LOCK_DIR, account_lock
from mail_archive.core.vault import MAILDIR, open_vault, vault_lock
from mail_archive.credentials import store_password
from mail_archive.demo.fake_server import FakeImapServer, FakeImapSession
from tests.core.test_sync import LONE_SURROGATE, Doctored, plain_server, unstorable_subject
from tests.messages import INVOICE, PLAIN, note
from tests.test_cli_archive import cur_files, vault_root
from tests.test_config import write_config

WHEN = datetime(2026, 9, 24, 7, 30, tzinfo=UTC)
ESC = chr(0x1B)
BEL = chr(0x07)
RLO = chr(0x202E)
LF, CR = chr(0x0A), chr(0x0D)
# NEXT LINE, LINE SEPARATOR and PARAGRAPH SEPARATOR.
NEL, LS, PS = chr(0x85), chr(0x2028), chr(0x2029)
# Each line break D20 names, a CRLF among them: from a server, this would print as seven lines.
SEVEN_LINES = f"one{CR}two{LF}three{CR}{LF}four{NEL}five{LS}six{PS}seven"
ONE_LINE = "one two three four five six seven"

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


class Terminal(io.StringIO):
    """A stand-in for stderr when it is a terminal."""

    def isatty(self) -> bool:
        """Claim to be a terminal."""
        return True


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


def cache_rows(sql: str, *args: object) -> list[tuple[object, ...]]:
    """Read the CLI's header cache.

    Args:
        sql: The query.
        *args: Its parameters.

    Returns:
        The rows.
    """
    connection = sqlite3.connect(data_dir() / CACHE_FILE)
    try:
        return connection.execute(sql, args).fetchall()
    finally:
        connection.close()


def test_sync_reports_what_changed_and_exits_0(
    servers: dict[str, FakeImapServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """A sync prints each folder that changed, then a summary, and fills the cache."""
    write_config(WORK)
    servers["work"] = server = plain_server()
    server.add_message("INBOX", PLAIN, internal_date=WHEN)
    server.add_message("INBOX", note(1), internal_date=WHEN)
    server.add_message("Archive", INVOICE, internal_date=WHEN)

    assert main(["sync"]) == 0

    captured = capsys.readouterr()
    assert captured.out.splitlines() == [
        "Syncing work (mail.work.example)",
        "  INBOX: 2 new",
        "  Archive: 1 new",
        "Synced work: 5 folders, 3 new.",
    ]
    assert captured.err == ""
    assert cache_rows("SELECT count(*) FROM server_messages WHERE present = 1") == [(3,)]
    assert cache_rows("SELECT last_complete_sweep IS NOT NULL FROM accounts") == [(1,)]

    server.expunge("INBOX", [1])
    server.set_flags("Archive", 1, {"\\Seen"})
    assert main(["sync"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "Syncing work (mail.work.example)",
        "  INBOX: 1 removed",
        "  Archive: 1 changed",
        "Synced work: 5 folders, 1 changed, 1 removed.",
    ]

    assert main(["sync"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "Syncing work (mail.work.example)",
        "Synced work: 5 folders, nothing changed.",
    ]


def test_sync_of_one_folder(
    servers: dict[str, FakeImapServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """--folder syncs just that folder, and needs no warning that it isn't a sweep."""
    write_config(WORK)
    servers["work"] = server = plain_server()
    server.add_message("Archive", INVOICE, internal_date=WHEN)

    assert main(["sync", "--folder", "Archive"]) == 0

    captured = capsys.readouterr()
    assert captured.out.splitlines() == [
        "Syncing work (mail.work.example)",
        "  Archive: 1 new",
        "Synced work: 1 folder, 1 new.",
    ]
    assert captured.err == ""
    assert cache_rows("SELECT last_complete_sweep FROM accounts") == [(None,)]


def test_sync_exits_2_when_a_folder_fails(
    servers: dict[str, FakeImapServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """A folder that fails is named with its reason, and the sync finishes the rest."""
    write_config(WORK)
    servers["work"] = server = plain_server()
    server.add_message("Archive", INVOICE, internal_date=WHEN)
    server.add_message("Trash", PLAIN, internal_date=WHEN)
    server.fail("fetch_headers", folder="Archive", error=ImapCommandError)

    assert main(["sync"]) == 2

    out = capsys.readouterr().out.splitlines()
    assert "  Archive: failed: injected failure in fetch_headers" in out
    assert "  Trash: 1 new" in out
    assert out[-1] == "Synced work: 4 folders, 1 new; 1 failed."
    assert cache_rows("SELECT last_complete_sweep FROM accounts") == [(None,)]


def test_sync_says_how_many_messages_have_headers_that_cant_be_read(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Such a message is cached by its identity, so the sync completes, and says so on every run.

    Each folder holding such messages is named with how many, even when nothing changed there.
    """
    write_config(WORK)
    server = plain_server()
    for number in range(3):
        server.add_message("INBOX", note(number), internal_date=WHEN)
    monkeypatch.setattr(
        cli, "open_session", lambda account: Doctored(server.connect(), drop_rows={2})
    )

    assert main(["sync"]) == 0

    captured = capsys.readouterr()
    assert captured.out.splitlines() == [
        "Syncing work (mail.work.example)",
        "  INBOX: 3 new; 1 message whose headers can't be read",
        "Synced work: 5 folders, 3 new; 1 message whose headers can't be read.",
    ]
    assert captured.err == ""
    assert cache_rows("SELECT last_complete_sweep IS NOT NULL, dirty FROM accounts") == [(1, 0)]

    server.add_message("Archive", note(3), internal_date=WHEN)
    assert main(["sync"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "Syncing work (mail.work.example)",
        "  INBOX: 1 message whose headers can't be read",
        "  Archive: 1 new",
        "Synced work: 5 folders, 1 new; 1 message whose headers can't be read.",
    ]


def test_sync_exits_2_when_a_message_cant_be_read_at_all(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """When not even the minimal fetch can read a message, its folder fails, as before."""
    write_config(WORK)
    server = plain_server()
    for number in range(3):
        server.add_message("INBOX", note(number), internal_date=WHEN)
    monkeypatch.setattr(
        cli,
        "open_session",
        lambda account: Doctored(server.connect(), drop_rows={2}, drop_identities={2}),
    )

    assert main(["sync"]) == 2

    out = capsys.readouterr().out.splitlines()
    assert out[1:] == [
        "  INBOX: failed: 1 message couldn't be read, not even enough to identify it; the log "
        "says which",
        "Synced work: 4 folders, nothing changed; 1 failed.",
    ]
    assert cache_rows("SELECT last_complete_sweep FROM accounts") == [(None,)]


@pytest.mark.parametrize("argv", [["sync"], ["sync", "--folder", "INBOX"]])
def test_sync_exits_1_when_no_folder_could_be_synced(
    servers: dict[str, FakeImapServer], capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    """When every folder fails, or the one asked for does, nothing was synced."""
    write_config(WORK)
    servers["work"] = server = FakeImapServer()
    server.fail("status", folder="INBOX", error=ImapCommandError)

    assert main(argv) == 1

    assert "  INBOX: failed: injected failure in status" in capsys.readouterr().out


def test_sync_exits_1_when_it_cannot_log_in(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A refused login is an error for the account, with the reason; nothing was synced."""
    write_config(WORK)

    def refuse(account: Account) -> ImapSession:
        raise ImapLoginError("mail.work.example:993 refused the login: [AUTHENTICATIONFAILED]")

    monkeypatch.setattr(cli, "open_session", refuse)

    assert main(["sync"]) == 1

    err = capsys.readouterr().err
    assert "mail-archive: error: work: mail.work.example:993 refused the login" in err


def test_one_failed_account_of_two_exits_2(
    servers: dict[str, FakeImapServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """When one account syncs and another can't, the run finished with failures."""
    write_config(WORK + "\n" + PERSONAL)
    servers["work"] = plain_server()
    servers["personal"] = gmail = FakeImapServer(gmail=True)
    gmail.fail("list_folders")

    assert main(["sync"]) == 2

    captured = capsys.readouterr()
    assert "Synced work: 5 folders, nothing changed." in captured.out
    assert "mail-archive: error: personal: injected failure in list_folders" in captured.err


def test_a_subject_that_decodes_to_a_lone_surrogate_syncs_every_account(
    servers: dict[str, FakeImapServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """A subject in UTF-7 that decodes to U+D800 alone used to stop the run with a traceback.

    Every account after it went unsynced, on every run, until the mail was deleted elsewhere.
    Now the subject is stored with U+FFFD, and both accounts sync.
    """
    write_config(WORK + "\n" + PERSONAL)
    servers["work"] = server = plain_server()
    odd = b"Subject: =?utf-7?Q?+2AA-?=\r\nMessage-ID: <odd@example.com>\r\n\r\nHello.\r\n"
    server.add_message("INBOX", odd, internal_date=WHEN)
    servers["personal"] = gmail = FakeImapServer(gmail=True)
    gmail.add_message("INBOX", PLAIN, internal_date=WHEN)

    assert main(["sync"]) == 0

    captured = capsys.readouterr()
    assert "Synced work: 5 folders, 1 new." in captured.out
    assert "Synced personal: 3 folders, 1 new." in captured.out
    assert captured.err == ""
    assert cache_rows("SELECT subject FROM server_messages WHERE account = 'work'") == [
        (chr(0xFFFD),)
    ]


def test_a_dropped_connection_mid_sweep_exits_2(
    servers: dict[str, FakeImapServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """Folders synced before the connection dropped count; the rest are for next time."""
    write_config(WORK)
    servers["work"] = server = plain_server()
    server.add_message("INBOX", PLAIN, internal_date=WHEN)
    server.fail("status", folder="Junk")

    assert main(["sync"]) == 2

    captured = capsys.readouterr()
    assert "  INBOX: 1 new" in captured.out
    assert "  Junk: failed: injected failure in status" in captured.out
    assert "mail-archive: error: work: injected failure in status" in captured.err


def test_a_concurrent_sync_of_the_account_exits_at_once(
    servers: dict[str, FakeImapServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """While another process syncs the account, a second sync says so and stops, unconnected."""
    write_config(WORK)
    servers["work"] = server = plain_server()
    script = textwrap.dedent(
        f"""
        import sys
        from mail_archive.config import data_dir
        from mail_archive.core.sync import account_lock
        with account_lock(data_dir() / {LOCK_DIR!r}, "work"):
            print("held", flush=True)
            sys.stdin.readline()
        """
    )
    holder = subprocess.Popen(  # noqa: S603 - this interpreter, on a fixed script
        [sys.executable, "-c", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    )
    try:
        assert holder.stdout is not None and holder.stdin is not None
        assert holder.stdout.readline().strip() == "held"
        started = time.monotonic()
        code = main(["sync", "--account", "work"])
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
    assert "a sync of account 'work' is already running" in capsys.readouterr().err
    assert len(server.calls) == 0  # It never connected.
    assert main(["sync", "--account", "work"]) == 0  # Free again.


def test_a_sync_owes_the_renames_a_held_vault_turns_away_and_the_next_sync_makes_them(
    servers: dict[str, FakeImapServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """While another command holds the vault, as an archive does for its whole run, sync writes
    a flag change made in webmail into the cache, leaves the vault file's name, and says that
    the next sync renames it, waiting for nothing; the next one does, though it reads no
    change, and the bytes stay as they were (D2, #420)."""
    write_config(WORK)
    servers["work"] = server = plain_server()
    server.add_message("INBOX", PLAIN, internal_date=WHEN)
    assert main(["sync"]) == 0
    assert main(["archive", "--account", "work"]) == 0
    unread = "work/INBOX/cur/1700000001-1:2,.eml"
    assert cur_files() == [unread]
    server.set_flags("INBOX", 1, {"\\Seen", "\\Flagged"})
    capsys.readouterr()
    with vault_lock(data_dir() / LOCK_DIR, open_vault(vault_root())):
        assert main(["sync"]) == 0
    captured = capsys.readouterr()
    assert "  INBOX: 1 changed" in captured.out.splitlines()
    assert captured.err == (
        "mail-archive: warning: work: the vault is in use, so the next sync renames its vault "
        "files for their flags\n"
    )
    assert cur_files() == [unread]
    assert cache_rows("SELECT count(*) FROM owed_renames") == [(1,)]

    assert main(["sync"]) == 0
    captured = capsys.readouterr()
    assert captured.out.splitlines()[-1] == "Synced work: 5 folders, nothing changed."
    assert captured.err == ""
    assert cur_files() == ["work/INBOX/cur/1700000001-1:2,FS.eml"]
    assert (vault_root() / MAILDIR / cur_files()[0]).read_bytes() == PLAIN
    assert cache_rows("SELECT count(*) FROM owed_renames") == [(0,)]


def test_interrupting_a_sync_exits_130_and_keeps_the_cache_consistent(
    servers: dict[str, FakeImapServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """Ctrl-C mid-sweep returns 130, frees the lock, and leaves the cache fit to resume."""
    write_config(WORK)
    servers["work"] = server = plain_server()
    server.add_message("INBOX", PLAIN, internal_date=WHEN)
    server.add_message("Archive", INVOICE, internal_date=WHEN)

    def interrupt() -> None:
        raise KeyboardInterrupt

    server.before("fetch_headers", interrupt, folder="Archive")

    assert main(["sync"]) == 130

    assert cache_rows("PRAGMA integrity_check") == [("ok",)]
    assert cache_rows(
        "SELECT f.name, f.stale, f.last_complete_sweep IS NOT NULL, count(m.id) "
        "FROM folders f LEFT JOIN server_messages m ON m.folder_id = f.id "
        "WHERE f.name IN ('INBOX', 'Archive') GROUP BY f.name ORDER BY f.name"
    ) == [("Archive", 1, 0, 0), ("INBOX", 0, 1, 1)]
    assert cache_rows("SELECT last_complete_sweep FROM accounts") == [(None,)]
    with account_lock(data_dir() / LOCK_DIR, "work"):
        pass  # Released.

    capsys.readouterr()
    assert main(["sync"]) == 0
    assert cache_rows("SELECT count(*) FROM server_messages WHERE present = 1") == [(2,)]
    assert cache_rows("SELECT last_complete_sweep IS NOT NULL FROM accounts") == [(1,)]


def test_a_folder_name_with_escape_sequences_prints_inert(
    servers: dict[str, FakeImapServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """Escape sequences and bidirectional controls in a folder name reach the terminal inert."""
    write_config(WORK)
    servers["work"] = server = plain_server()
    name = f"Bills{ESC}[2J{ESC}]0;owned{BEL}{RLO}fdp.exe"
    server.add_folder(name)
    server.add_message(name, INVOICE, internal_date=WHEN)
    server.add_folder(f"Late{ESC}[31m")
    server.fail("fetch_headers", folder=f"Late{ESC}[31m", error=ImapCommandError(f"NO {ESC}[5m"))
    server.add_message(f"Late{ESC}[31m", PLAIN, internal_date=WHEN)

    assert main(["sync"]) == 2

    captured = capsys.readouterr()
    for text in (captured.out, captured.err):
        assert ESC not in text
        assert BEL not in text
        assert RLO not in text
    assert "  Bills[2J]0;ownedfdp.exe: 1 new" in captured.out
    assert "  Late[31m: failed: NO [5m" in captured.out


def test_account_test_reports_capabilities_and_folders(
    servers: dict[str, FakeImapServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """account test logs in and prints what the server offers, changing nothing."""
    write_config(WORK)
    servers["work"] = server = plain_server()

    assert main(["account", "test", "work"]) == 0

    out = capsys.readouterr().out.splitlines()
    assert out == [
        "work: logged in to mail.work.example:993 with TLS.",
        f"  Capabilities: {' '.join(sorted(server.capabilities))}",
        "  Folders: 5",
    ]
    assert {call.command for call in server.calls} <= {None, "LIST", "LOGOUT"}


@pytest.mark.parametrize(
    ("tls", "said"),
    [
        ("implicit", "mail.work.example:993 with TLS"),
        ("starttls", "mail.work.example:143 with STARTTLS"),
    ],
)
def test_account_test_names_the_server_port_and_tls(tls: str, said: str) -> None:
    """What a run that isn't a demo logs in to, as account test reports it."""
    account = make_account(
        {"id": "work", "email": "jade@work.example", "host": "mail.work.example", "tls": tls}
    )
    assert cli.describe_server(account) == said


def test_account_test_prints_server_strings_inert(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A capability name from the server is sanitized before it is printed."""
    write_config(WORK)
    server = plain_server()

    class Hostile(Doctored):
        def capabilities(self) -> frozenset[str]:
            return frozenset({f"IMAP4REV1{ESC}]0;owned{BEL}"})

    def hostile(account: Account) -> ImapSession:
        session: FakeImapSession = server.connect()
        return Hostile(session)

    monkeypatch.setattr(cli, "open_session", hostile)

    assert main(["account", "test"]) == 0

    out = capsys.readouterr().out
    assert ESC not in out and BEL not in out
    assert "  Capabilities: IMAP4REV1]0;owned" in out


def test_account_test_exits_1_when_a_login_fails(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Each account is tried; one that fails is named with the reason."""
    write_config(WORK + "\n" + PERSONAL)
    server = plain_server()

    def open_session(account: Account) -> ImapSession:
        if account.id == "personal":
            raise ImapConnectionError(f"couldn't connect to imap.gmail.com:993: {ESC}[1mno")
        return server.connect()

    monkeypatch.setattr(cli, "open_session", open_session)

    assert main(["account", "test"]) == 1

    captured = capsys.readouterr()
    assert captured.out.startswith("work: logged in to mail.work.example:993 with TLS.")
    assert "error: personal: couldn't connect to imap.gmail.com:993: [1mno" in captured.err


def test_sync_warns_when_a_sweep_cant_be_complete(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """When Gmail hides Trash from IMAP, the sync works but says why it isn't a full sweep."""
    write_config(PERSONAL)
    server = FakeImapServer(gmail=True)
    server.add_message("INBOX", PLAIN, internal_date=WHEN)
    monkeypatch.setattr(
        cli, "open_session", lambda account: Doctored(server.connect(), hide={"[Gmail]/Trash"})
    )

    assert main(["sync"]) == 0

    captured = capsys.readouterr()
    assert "Synced personal: 2 folders, 1 new." in captured.out
    assert "mail-archive: warning: personal: Gmail's Trash is not shown over IMAP" in captured.err
    assert "'Show in IMAP'" in captured.err


def test_a_warning_that_names_a_folder_prints_inert(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Why a sweep isn't complete can name one of the server's folders; it reaches us inert."""
    write_config(WORK)
    server = plain_server()
    name = f"Bills{ESC}[2J{RLO}"
    server.add_folder(name)

    def twice(listed: list[FolderInfo]) -> list[FolderInfo]:
        return [*listed, *(folder for folder in listed if folder.name == name)]

    monkeypatch.setattr(
        cli, "open_session", lambda account: Doctored(server.connect(), folders=twice)
    )

    assert main(["sync"]) == 0

    err = capsys.readouterr().err
    assert ESC not in err
    assert RLO not in err
    assert "warning: work: the server lists more than one folder named 'Bills[2J'" in err


# --- One-line fields (D20): line breaks in server strings can't forge lines of output ----------


def test_folder_names_and_their_errors_print_on_one_line(
    servers: dict[str, FakeImapServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """A folder's name, or its error from the server, prints on its own line however it breaks."""
    write_config(WORK)
    servers["work"] = server = plain_server()
    bills, late = f"Bills {SEVEN_LINES}", f"Late {SEVEN_LINES}"
    for name, message in ((bills, INVOICE), (late, PLAIN)):
        server.add_folder(name)
        server.add_message(name, message, internal_date=WHEN)
    server.fail("fetch_headers", folder=late, error=ImapCommandError(f"NO {SEVEN_LINES}"))

    assert main(["sync"]) == 2

    assert capsys.readouterr().out.splitlines() == [
        "Syncing work (mail.work.example)",
        f"  Bills {ONE_LINE}: 1 new",
        f"  Late {ONE_LINE}: failed: NO {ONE_LINE}",
        "Synced work: 6 folders, 1 new; 1 failed.",
    ]


@pytest.mark.parametrize("argv", [["sync"], ["account", "test"]])
def test_a_refused_login_prints_on_one_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    """The server's reason for refusing the login stays on the line of its error."""
    write_config(WORK)

    def refuse(account: Account) -> ImapSession:
        raise ImapLoginError(f"mail.work.example:993 refused the login: NO {SEVEN_LINES}")

    monkeypatch.setattr(cli, "open_session", refuse)

    assert main(argv) == 1

    assert capsys.readouterr().err.splitlines() == [
        f"mail-archive: error: work: mail.work.example:993 refused the login: NO {ONE_LINE}"
    ]


def test_an_error_that_stops_a_sync_prints_on_one_line(
    servers: dict[str, FakeImapServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """The account's error is one line, whether it names the server's folders or quotes it."""
    write_config(WORK)
    servers["work"] = server = plain_server()
    server.add_folder(f"Bills {SEVEN_LINES}")

    assert main(["sync", "--folder", "Nope"]) == 1

    assert capsys.readouterr().err.splitlines() == [
        "mail-archive: error: work: can't sync folder 'Nope': the server lists no such folder; "
        f"the folders to sync: Archive, Bills {ONE_LINE}, INBOX, Junk, Sent, Trash"
    ]

    server.fail("status", folder="Junk", error=ImapConnectionError(f"lost {SEVEN_LINES}"))

    assert main(["sync"]) == 2

    captured = capsys.readouterr()
    assert f"  Junk: failed: lost {ONE_LINE}" in captured.out.splitlines()
    assert captured.err.splitlines() == [f"mail-archive: error: work: lost {ONE_LINE}"]


def test_a_warning_that_names_a_folder_prints_on_one_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Why a sweep isn't complete stays on one line, though it names a folder that breaks."""
    write_config(WORK)
    server = plain_server()
    name = f"Bills {SEVEN_LINES}"
    server.add_folder(name)

    def twice(listed: list[FolderInfo]) -> list[FolderInfo]:
        return [*listed, *(folder for folder in listed if folder.name == name)]

    monkeypatch.setattr(
        cli, "open_session", lambda account: Doctored(server.connect(), folders=twice)
    )

    assert main(["sync"]) == 0

    (warning,) = capsys.readouterr().err.splitlines()
    assert warning.startswith(
        "mail-archive: warning: work: the server lists more than one folder named "
        f"'Bills {ONE_LINE}'"
    )


def test_progress_prints_on_one_line(
    servers: dict[str, FakeImapServer], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A folder name that breaks can't break the one line that sync's progress rewrites."""
    write_config(WORK)
    servers["work"] = server = plain_server()
    name = f"Bills {SEVEN_LINES}"
    server.add_folder(name)
    server.add_message(name, INVOICE, internal_date=WHEN)
    terminal = Terminal()
    monkeypatch.setattr("sys.stderr", terminal)
    monkeypatch.setenv("COLUMNS", "200")  # Wide enough that the line isn't cut short.

    assert main(["sync", "--folder", name]) == 0

    shown = terminal.getvalue()
    assert f"{CR}  Bills {ONE_LINE} (1 of 1)" in shown
    assert f"{CR}  Bills {ONE_LINE}: fetched 1 of 1" in shown


def test_capabilities_print_on_one_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A capability name that breaks can't add lines to what account test reports."""
    write_config(WORK)
    server = plain_server()

    class Hostile(Doctored):
        def capabilities(self) -> frozenset[str]:
            return frozenset({"IMAP4REV1", f"X-{SEVEN_LINES}"})

    monkeypatch.setattr(cli, "open_session", lambda account: Hostile(server.connect()))

    assert main(["account", "test"]) == 0

    assert capsys.readouterr().out.splitlines() == [
        "work: logged in to mail.work.example:993 with TLS.",
        f"  Capabilities: IMAP4REV1 X-{ONE_LINE}",
        "  Folders: 5",
    ]


def test_the_cli_prints_server_strings_through_safe_line_alone() -> None:
    """The CLI prints no bodies, so it has no use for safe_text(), which keeps line breaks.

    A tripwire for new commands: their one-line server strings take safe_line() too.
    """
    assert not hasattr(cli, "safe_text")
    assert callable(cli.safe_line)


# --- Log messages (D20): line breaks in server strings can't forge lines of the log -----------

# How each record starts in the log file: its time, its level and its logger.
RECORD_START = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} [A-Z]+ [\w.]+: ")


def logged(caplog: pytest.LogCaptureFixture) -> list[str]:
    """Check that each record a command logged is one line, in the log file too.

    Python's str.splitlines() splits at every line break D20 names, and at a few more.

    Args:
        caplog: The records.

    Returns:
        Each record's message.
    """
    messages = [record.getMessage() for record in caplog.records]
    for message in messages:
        assert message.splitlines() == [message]
    lines = (data_dir() / "logs" / LOG_FILE).read_bytes().decode().splitlines()
    assert len(lines) == len(messages)
    for line in lines:
        assert RECORD_START.match(line), line
    return messages


def test_folder_names_and_their_errors_log_on_one_line(
    servers: dict[str, FakeImapServer], caplog: pytest.LogCaptureFixture
) -> None:
    """A folder's name, its error from the server, and the error that stops a sync each log on
    one line, however they break."""
    write_config(WORK)
    servers["work"] = server = plain_server()
    bills, late, lost = f"Bills {SEVEN_LINES}", f"Late {SEVEN_LINES}", f"Lost {SEVEN_LINES}"
    for name, message in ((bills, INVOICE), (late, PLAIN), (lost, note(1))):
        server.add_folder(name)
        server.add_message(name, message, internal_date=WHEN)
    server.fail("fetch_headers", folder=late, error=ImapCommandError(f"NO {SEVEN_LINES}"))
    server.fail("status", folder=lost, error=ImapConnectionError(f"lost {SEVEN_LINES}"))

    with caplog.at_level(logging.INFO, logger="mail_archive"):
        assert main(["sync"]) == 2

    messages = logged(caplog)
    assert f"synced Bills {ONE_LINE}: 1 new, 0 changed, 0 removed" in messages
    assert f"couldn't sync Late {ONE_LINE}: NO {ONE_LINE}" in messages
    assert f"sync of work stopped: lost {ONE_LINE}" in messages


def test_messages_whose_headers_cant_be_read_log_on_one_line(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Each message whose header row can't be read or stored is named on one line, with its
    folder's name, and so is the server's refusal of the minimal fetch.

    In one folder, UID 1's header row can't be read, and UID 2's and UID 3's can't be stored, so
    they get minimal rows, except that UID 3's can't be stored either. In the other, the server
    refuses the minimal fetch.
    """
    write_config(WORK)
    server = plain_server()
    odd, refused = f"Odd {SEVEN_LINES}", f"Refused {SEVEN_LINES}"
    for name in (odd, refused):
        server.add_folder(name)
    for number in range(3):
        server.add_message(odd, note(number), internal_date=WHEN)
    server.add_message(refused, note(3), internal_date=WHEN)
    server.fail("fetch_identities", folder=refused, error=ImapCommandError(f"NO {SEVEN_LINES}"))

    def unstorable_id(row: IdentityRow) -> IdentityRow:
        if row.uid != 3:
            return row
        return dataclasses.replace(row, message_id=f"<{LONE_SURROGATE}@example.com>")

    def doctor(account: Account) -> Doctored:
        return Doctored(
            server.connect(),
            drop_rows={1},
            rows=lambda row: unstorable_subject(3)(unstorable_subject(2)(row)),
            identities=unstorable_id,
        )

    monkeypatch.setattr(cli, "open_session", doctor)

    with caplog.at_level(logging.INFO, logger="mail_archive"):
        assert main(["sync"]) == 2

    messages = logged(caplog)
    unicode = "since it holds text that isn't valid Unicode"
    for line in (
        f"left out UID 2 of Odd {ONE_LINE}: its header row can't be stored, {unicode}",
        f"left out UID 3 of Odd {ONE_LINE}: its header row can't be stored, {unicode}",
        f"cached UID 1 of Odd {ONE_LINE} by its identity alone: its header row can't be read "
        "or stored",
        f"cached UID 2 of Odd {ONE_LINE} by its identity alone: its header row can't be read "
        "or stored",
        f"left out UID 3 of Odd {ONE_LINE}: its minimal row can't be stored either, {unicode}",
        f"couldn't read UID 3 of Odd {ONE_LINE}, not even enough to identify it",
        f"the server refused the minimal fetch in Refused {ONE_LINE}: NO {ONE_LINE}",
        f"couldn't read UID 1 of Refused {ONE_LINE}, not even enough to identify it",
    ):
        assert line in messages
    assert LONE_SURROGATE not in "".join(messages)


def test_why_a_sweep_isnt_complete_logs_on_one_line(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Why a sweep isn't complete can name a folder, and logs on one line, however that breaks."""
    write_config(WORK)
    server = plain_server()
    name = f"Bills {SEVEN_LINES}"
    server.add_folder(name)

    def twice(listed: list[FolderInfo]) -> list[FolderInfo]:
        return [*listed, *(folder for folder in listed if folder.name == name)]

    monkeypatch.setattr(
        cli, "open_session", lambda account: Doctored(server.connect(), folders=twice)
    )

    with caplog.at_level(logging.INFO, logger="mail_archive"):
        assert main(["sync"]) == 0

    (warning,) = [line for line in logged(caplog) if line.startswith("no complete sweep")]
    assert warning.startswith(
        f"no complete sweep of work: the server lists more than one folder named 'Bills {ONE_LINE}'"
    )


@pytest.mark.parametrize(
    ("config", "argv", "code", "message"),
    [
        (WORK, ["sync", "--account", "nope"], 1, "there's no account with the id 'nope'"),
        (WORK + "\n" + PERSONAL, ["sync", "--folder", "INBOX"], 2, "--folder needs --account"),
        ("", ["sync"], 1, "No accounts yet"),
        ("", ["account", "test"], 1, "No accounts yet"),
        (WORK, ["account", "test", "nope"], 1, "there's no account with the id 'nope'"),
    ],
)
def test_sync_and_account_test_refuse_what_they_cant_do(
    servers: dict[str, FakeImapServer],
    capsys: pytest.CaptureFixture[str],
    config: str,
    argv: list[str],
    code: int,
    message: str,
) -> None:
    """Unknown accounts, an ambiguous --folder and an empty config are each explained."""
    write_config(config)

    assert main(argv) == code

    assert message in capsys.readouterr().err


def test_a_folder_the_server_lacks_is_an_error(
    servers: dict[str, FakeImapServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """--folder with a name the server doesn't list fails, saying which folders exist."""
    write_config(WORK)
    servers["work"] = plain_server()

    assert main(["sync", "--folder", "Nope"]) == 1

    err = capsys.readouterr().err
    assert "can't sync folder 'Nope'" in err
    assert "Archive" in err


def test_sync_shows_progress_on_a_terminal(
    servers: dict[str, FakeImapServer],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """On a terminal, progress goes to stderr on one rewritten line, and is cleared after."""
    write_config(WORK)
    servers["work"] = server = plain_server()
    for number in range(3):
        server.add_message("INBOX", note(number), internal_date=WHEN)
    terminal = Terminal()
    monkeypatch.setattr("sys.stderr", terminal)

    assert main(["sync", "--folder", "INBOX"]) == 0

    shown = terminal.getvalue()
    assert "\r  INBOX (1 of 1)" in shown
    assert "\r  INBOX: fetched 3 of 3" in shown
    assert shown.endswith("\r")
    assert "fetched" not in capsys.readouterr().out


def test_sync_shows_the_retrys_progress_on_a_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    """The daily retry's batches show on the same progress line, after the new mail's."""
    write_config(WORK)
    server = plain_server()
    for number in range(3):
        server.add_message("INBOX", note(number), internal_date=WHEN)
    monkeypatch.setattr(
        cli, "open_session", lambda account: Doctored(server.connect(), drop_rows={2})
    )
    assert main(["sync"]) == 0
    server.add_message("INBOX", note(3), internal_date=WHEN)
    monkeypatch.setattr(cli, "open_session", lambda account: server.connect())
    terminal = Terminal()
    monkeypatch.setattr("sys.stderr", terminal)

    assert main(["sync", "--folder", "INBOX"]) == 0

    shown = terminal.getvalue()
    assert "\r  INBOX: fetched 1 of 1\r  INBOX: fetched 1 of 1 headers again" in shown
    assert shown.endswith("\r")


def test_open_session_logs_in_as_the_account(monkeypatch: pytest.MonkeyPatch) -> None:
    """The CLI's session uses the account's server, TLS mode, username and stored password."""
    write_config(WORK + 'tls = "starttls"\nusername = "jade"\n')
    (account,) = load_config(config_path(), default_vault=default_vault()).accounts
    store_password("work", "app-" + "pass")
    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def fake_connect(*args: object, **kwargs: object) -> str:
        calls.append((args, kwargs))
        return "session"

    monkeypatch.setattr("mail_archive.core.imap_adapter.connect", fake_connect)

    assert cli.open_session(account) == "session"

    ((args, kwargs),) = calls
    assert args == ("mail.work.example", 143)
    assert kwargs["tls"] == "starttls"
    login = kwargs["login"]
    assert (login.username, login.password) == ("jade", "app-" + "pass")
