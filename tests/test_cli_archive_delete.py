"""The archive-delete and jobs commands (#14), against fake servers."""

from contextlib import closing
from datetime import UTC, datetime

import pytest

from mail_archive import cli
from mail_archive.cli import main
from mail_archive.config import Account, config_path, data_dir, default_vault, load_config
from mail_archive.core.clearing import Remover, run_plain_delete
from mail_archive.core.db import CACHE, CACHE_FILE, connect
from mail_archive.core.imap import ImapSession, WritableSession
from mail_archive.core.jobs import TRASH, selected_rows, start_plain_delete
from mail_archive.core.state import attach_vault
from mail_archive.core.vault import open_vault
from mail_archive.demo.fake_server import FakeImapServer
from tests.messages import note
from tests.test_config import write_config

WHEN = datetime(2026, 9, 24, 7, 30, tzinfo=UTC)

WORK = """\
[[accounts]]
id = "work"
email = "jade@work.example"
host = "mail.work.example"
"""

#: The session methods that write, which a dry run never calls.
WRITES = {"select", "store_flags", "store_labels", "move", "expunge", "append"}


@pytest.fixture
def servers(monkeypatch: pytest.MonkeyPatch) -> dict[str, FakeImapServer]:
    """Route each account's sessions, read-only and writable, to a fake server of its own."""
    found: dict[str, FakeImapServer] = {}

    def read_only(account: Account, *, password: str | None = None) -> ImapSession:
        return found[account.id].connect()

    def writable(account: Account, *, password: str) -> WritableSession:
        return found[account.id].connect_writable()

    monkeypatch.setattr(cli, "open_session", read_only)
    monkeypatch.setattr(cli, "open_writable_session", writable)
    monkeypatch.setattr(cli, "get_password", lambda account: "")
    return found


def work(
    servers: dict[str, FakeImapServer],
    *,
    extra: str = "",
    without: frozenset[str] = frozenset(),
) -> FakeImapServer:
    """The work account's server, with three notes in INBOX and a Trash folder, synced."""
    write_config(WORK + extra)
    server = servers["work"] = FakeImapServer(without=without)
    server.add_folder("Trash", special_use="\\Trash")
    for number in range(3):
        server.add_message("INBOX", note(number), internal_date=WHEN)
    assert main(["sync"]) == 0
    return server


def uids(server: FakeImapServer, folder: str) -> list[int]:
    """The UIDs of a folder."""
    with server.connect() as session:
        session.examine(folder)
        return session.search_all_uids()


CLEAR = ["archive-delete", "--account", "work", "--folder", "INBOX"]


def test_a_dry_run_counts_by_state_and_size_and_only_reads(
    servers: dict[str, FakeImapServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """--dry-run reports counts by state and the size on the server, writes nothing to the
    server, journals nothing, and makes no vault."""
    server = work(servers)
    server.calls.clear()
    capsys.readouterr()

    assert main([*CLEAR, "--dry-run"]) == 0

    out = capsys.readouterr().out.splitlines()
    assert out[0] == "A dry run of archive & delete for work (mail.work.example): nothing changes."
    assert out[1].startswith("  3 messages to take off the server, ")
    assert out[1].endswith(" on the server:")
    assert out[2:4] == [
        "    server only: 3, archived first",
        "    in your vault: 0, each fetched and checked against its copy first",
    ]
    assert "Trash" in out[4]
    assert not {call.method for call in server.calls} & WRITES
    assert uids(server, "INBOX") == [1, 2, 3]
    vault = load_config(config_path(), default_vault=default_vault(), check_vault=False).vault
    assert not vault.exists()


def test_archive_delete_archives_then_moves_to_trash(
    servers: dict[str, FakeImapServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """The run archives, verifies, then moves every message to Trash, and says so."""
    server = work(servers)
    capsys.readouterr()

    assert main(CLEAR) == 0

    out = capsys.readouterr().out
    assert "  INBOX: 3 archived, 3 deleted\n" in out
    assert "Deleted from work: 3 messages taken off the server, moved to Trash; 3 archived" in out
    assert '"server copy in Trash"' in out
    assert uids(server, "INBOX") == []
    assert len(uids(server, "Trash")) == 3
    assert main(CLEAR) == 0
    assert "Nothing to archive or take off the server for work" in capsys.readouterr().out


def test_an_account_set_to_expunge_expunges(
    servers: dict[str, FakeImapServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """server_delete = "expunge" in the account's table: the mail is gone, not in Trash."""
    server = work(servers, extra='server_delete = "expunge"\n')
    capsys.readouterr()

    assert main(CLEAR) == 0

    assert "taken off the server, expunged" in capsys.readouterr().out
    assert uids(server, "INBOX") == uids(server, "Trash") == []


def test_without_move_or_uidplus_it_refuses_and_archive_still_works(
    servers: dict[str, FakeImapServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """A server without MOVE and UIDPLUS can't delete by UID: archive-delete says why and does
    nothing, the dry run says it too, and archive saves the mail all the same."""
    server = work(servers, without=frozenset({"MOVE", "UIDPLUS"}))
    capsys.readouterr()

    assert main(CLEAR) == 1
    err = capsys.readouterr().err
    assert "deleting is disabled: the server offers neither MOVE nor UIDPLUS" in err
    assert "mail-archive archive still saves the mail" in err
    assert main([*CLEAR, "--dry-run"]) == 1
    assert "deleting is disabled" in capsys.readouterr().err
    assert main(["jobs"]) == 0
    assert capsys.readouterr().out == "No jobs.\n"

    assert main(["archive", "--account", "work"]) == 0
    assert uids(server, "INBOX") == [1, 2, 3]


def test_jobs_lists_an_interrupted_job_and_resume_finishes_it(
    servers: dict[str, FakeImapServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """A connection lost at the delete leaves the job active; jobs shows it, and jobs resume
    carries it on to the end. A finished job can be neither resumed nor cancelled."""
    server = work(servers)
    server.fail("UID MOVE")
    capsys.readouterr()

    assert main(CLEAR) == 2
    assert "mail-archive jobs resume 1" in capsys.readouterr().err
    assert main(["jobs"]) == 0
    (line,) = capsys.readouterr().out.splitlines()
    assert line.startswith("    1  archive-delete  work  active ")
    assert line.endswith("  3 verified  (INBOX; to Trash)")

    assert main(["jobs", "resume", "1"]) == 0
    assert "Deleted from work: 3 messages taken off the server" in capsys.readouterr().out
    assert uids(server, "INBOX") == []
    assert main(["jobs"]) == 0
    assert "  done " in capsys.readouterr().out

    assert main(["jobs", "resume", "1"]) == 1
    assert "job 1 is done, so there is nothing to resume" in capsys.readouterr().err
    assert main(["jobs", "cancel", "1"]) == 1
    assert "job 1 is done already" in capsys.readouterr().err
    assert main(["jobs", "cancel", "9"]) == 1
    assert "there's no job 9" in capsys.readouterr().err


def test_jobs_cancel_stops_an_active_job_for_good(
    servers: dict[str, FakeImapServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """A cancelled job never runs again, and the mail it hadn't deleted stays on the server."""
    server = work(servers)
    server.fail("UID MOVE")
    assert main(CLEAR) == 2
    capsys.readouterr()

    assert main(["jobs", "cancel", "1"]) == 0

    out = capsys.readouterr().out
    assert "Cancelled job 1: it won't run again." in out
    assert "  Verified but not deleted: 3 messages. A run that lost its connection" in out
    assert "flagged \\Deleted on the server" in out
    assert main(["jobs", "resume", "1"]) == 1
    assert "job 1 is cancelled" in capsys.readouterr().err
    assert uids(server, "INBOX") == [1, 2, 3]


def test_jobs_cancel_counts_the_jobs_own_mail_behind_newer_finished_jobs(
    servers: dict[str, FakeImapServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """jobs lists only the ten latest finished jobs, but cancelling an older one still counts its
    own verified mail, which a run cut off after its UID STORE left flagged \\Deleted, and says
    so."""
    server = work(servers, extra='server_delete = "expunge"\n')
    server.fail("UID EXPUNGE")
    assert main(CLEAR) == 2
    root = load_config(config_path(), default_vault=default_vault(), check_vault=False).vault
    with closing(open_vault(root).open_db()) as vault_db:
        vault_db.executemany(
            "INSERT INTO jobs (kind, account, params, state, created_at, updated_at, finished_at) "
            "VALUES ('archive', 'work', '{}', 'done', 1, 1, 1)",
            [()] * 10,
        )
    capsys.readouterr()

    assert main(["jobs", "cancel", "1"]) == 0

    out = capsys.readouterr().out
    assert "  Verified but not deleted: 3 messages. A run that lost its connection" in out
    assert "flagged \\Deleted on the server" in out


def test_jobs_resume_refuses_a_job_whose_account_points_elsewhere_now(
    servers: dict[str, FakeImapServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """The config file points the account at another server while a job is open: jobs resume
    says so and does nothing, with no session opened, since the job's UIDs may name other mail
    there. Pointed back, the job carries on."""
    server = work(servers)
    server.fail("UID MOVE")
    assert main(CLEAR) == 2
    write_config(WORK.replace("mail.work.example", "imap.elsewhere.example"))
    other = servers["work"] = FakeImapServer()
    other.add_folder("Trash", special_use="\\Trash")
    for number in (7, 8, 9):
        other.add_message("INBOX", note(number), internal_date=WHEN)
    capsys.readouterr()

    assert main(["jobs", "resume", "1"]) == 1

    err = capsys.readouterr().err
    assert "job 1 was started as " in err
    assert " at mail.work.example port 993, but account work now logs in as " in err
    assert " at imap.elsewhere.example port 993, where its UIDs may name other mail" in err
    assert "nothing was archived or deleted" in err
    assert "mail-archive jobs cancel 1" in err
    assert len(other.calls) == 0  # No session was opened.
    write_config(WORK)
    servers["work"] = server
    assert main(["jobs", "resume", "1"]) == 0
    assert uids(server, "INBOX") == []
    assert uids(other, "INBOX") == [1, 2, 3]


@pytest.mark.parametrize("how", ["jobs resume", "the same command", "sync, then the same command"])
def test_a_job_never_carries_on_at_another_port(
    servers: dict[str, FakeImapServer], capsys: pytest.CaptureFixture[str], how: str
) -> None:
    """Only the port changes, as with an SSH tunnel or a local bridge on localhost, and another
    server behind it has an INBOX with the same UIDVALIDITY. Job 1, cut off after its verify step,
    is neither resumed nor carried on there, and none of that server's mail leaves it without a
    copy: the vault holds the first server's mail under those UIDs."""
    expunge = 'server_delete = "expunge"\n'
    server = work(servers, extra="port = 1993\n" + expunge)
    server.fail("UID STORE")
    assert main(CLEAR) == 2
    write_config(WORK + "port = 2993\n" + expunge)
    other = servers["work"] = FakeImapServer()
    other.add_folder("Trash", special_use="\\Trash")
    for number in (7, 8, 9):
        other.add_message("INBOX", note(number), internal_date=WHEN)
    if how.startswith("sync"):
        assert main(["sync"]) == 0
    capsys.readouterr()

    code = main(["jobs", "resume", "1"] if how == "jobs resume" else CLEAR)

    out, err = capsys.readouterr()
    calls = len(other.calls)
    assert uids(other, "INBOX") == [1, 2, 3]
    assert "Carrying on with job 1" not in out
    if how == "jobs resume":
        assert code == 1
        assert "job 1 was started as jade@work.example at mail.work.example port 1993, " in err
        assert "now logs in as jade@work.example at mail.work.example port 2993, " in err
        assert calls == 0  # No session was opened.
    else:
        # A job of its own: the vault's copies under those UIDs aren't that server's mail.
        assert code == 2
        assert "Deleted from work: 0 messages taken off the server" in out
    write_config(WORK + "port = 1993\n" + expunge)
    servers["work"] = server
    assert main(["jobs", "resume", "1"]) == 0  # Pointed back, it carries on.
    assert uids(server, "INBOX") == []


def test_on_gmail_it_says_expunge_gives_way_to_a_move_to_trash(
    servers: dict[str, FakeImapServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """server_delete = "expunge" on Gmail, where deleting is a move to Trash (D2): the dry run
    and the run say the setting doesn't apply."""
    write_config(WORK + 'server_delete = "expunge"\n')
    server = servers["work"] = FakeImapServer(gmail=True)
    server.add_message("INBOX", note(1), internal_date=WHEN)
    assert main(["sync"]) == 0
    all_mail = server.special_folder("\\All")
    capsys.readouterr()

    assert main(["archive-delete", "--account", "work", "--folder", all_mail, "--dry-run"]) == 0
    assert 'whatever server_delete says, so "expunge" doesn\'t apply' in capsys.readouterr().out
    assert main(["archive-delete", "--account", "work", "--folder", all_mail]) == 0
    assert 'whatever server_delete says, so "expunge" doesn\'t apply' in capsys.readouterr().out


def test_trash_itself_is_archived_and_said_to_stay_there(
    servers: dict[str, FakeImapServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """Archive & delete of Trash itself archives its mail and leaves it there, and says so."""
    server = work(servers)
    server.add_message("Trash", note(5), internal_date=WHEN)
    assert main(["sync"]) == 0
    capsys.readouterr()

    assert main(["archive-delete", "--account", "work", "--folder", "Trash"]) == 0

    out = capsys.readouterr().out
    assert "1 left in Trash" in out
    assert "The mail in Trash itself is archived and stays there, still on the server" in out
    assert uids(server, "Trash") == [1]


def test_archive_delete_needs_a_folder(capsys: pytest.CaptureFixture[str]) -> None:
    """--folder is required, so no command takes a whole account's mail off at once."""
    with pytest.raises(SystemExit) as raised:
        main(["archive-delete", "--account", "work"])
    assert raised.value.code == 2
    assert "--folder" in capsys.readouterr().err


def stopped_bulk_delete(server: FakeImapServer) -> int:
    """Start a Bulk Delete of the work account's INBOX, as the TUI does, and lose its connection
    as its UID MOVE goes: the job stays active, each message's delete maybe sent.

    Returns:
        The job's id.
    """
    config = load_config(config_path(), default_vault=default_vault(), check_vault=False)
    vault = open_vault(config.vault, create=True)
    with (
        closing(connect(data_dir() / CACHE_FILE, CACHE)) as cache,
        closing(vault.open_db()) as vault_db,
    ):
        plan = start_plain_delete(
            vault, vault_db, cache, "work", selected_rows(cache, "work", folder="INBOX"),
            host="mail.work.example", port=993, username="jade@work.example",
            server_delete=TRASH, trash="Trash", folder="INBOX",
        )  # fmt: skip
        assert plan.job is not None
        server.fail("UID MOVE")
        with server.connect_writable() as writer, attach_vault(cache, vault):
            remover = Remover(writer, cache, "work", server_delete=TRASH, trash="Trash")
            stopped = run_plain_delete(remover, cache, vault, vault_db, plan, bodies=None)
        assert stopped.error is not None and stopped.unsettled == 3
        return plan.job.id


def test_jobs_lists_a_stopped_bulk_delete_and_resume_settles_it_from_the_server(
    servers: dict[str, FakeImapServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """Bulk Delete is a job of its own kind (#15): jobs lists one a lost connection stopped,
    and jobs resume asks the server about each message, then deletes and writes down each."""
    server = work(servers)
    job = stopped_bulk_delete(server)
    capsys.readouterr()
    assert main(["jobs"]) == 0
    (line,) = capsys.readouterr().out.splitlines()
    assert line.startswith(f"{job:>5}  plain-delete    work  active ")
    assert line.endswith("  3 pending  (INBOX; to Trash)")

    assert main(["jobs", "resume", str(job)]) == 0
    out = capsys.readouterr().out
    assert f"Carrying on with delete job {job} of work (mail.work.example): 3 messages" in out
    assert "Deleted from work: 3 of 3, moved to Trash." in out
    assert uids(server, "INBOX") == []
    assert len(uids(server, "Trash")) == 3


def test_jobs_cancel_of_a_bulk_delete_says_what_may_have_been_deleted(
    servers: dict[str, FakeImapServer], capsys: pytest.CaptureFixture[str]
) -> None:
    """Cancelling a Bulk Delete whose deletes may have been sent says how many, and that a sync
    shows which are still on the server."""
    server = work(servers)
    job = stopped_bulk_delete(server)
    capsys.readouterr()
    assert main(["jobs", "cancel", str(job)]) == 0
    out = capsys.readouterr().out
    assert f"Cancelled job {job}: it won't run again." in out
    assert "  May have been deleted: 3 messages. A run stopped after sending their delete" in out
    assert uids(server, "INBOX") == [1, 2, 3]
