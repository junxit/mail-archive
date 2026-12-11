"""``mail-archive export`` and ``mail-archive import`` (#17). Every message comes from
``tests.messages`` or ``tests.core.test_exchange``; none is real mail."""

from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from mail_archive import cli
from mail_archive.cli import main
from mail_archive.config import Account, config_path, default_vault, load_config
from mail_archive.core import exchange
from mail_archive.core.imap import ImapSession
from mail_archive.core.vault import IMPORTED, LOCAL, open_vault
from mail_archive.core.views import add_view
from mail_archive.demo.fake_server import FakeImapServer
from tests.core.test_exchange import tricky
from tests.messages import note
from tests.test_config import write_config

WHEN = datetime(2026, 9, 24, 7, 30, tzinfo=UTC)
ESC = chr(0x1B)
RLO = chr(0x202E)

WORK = """\
[[accounts]]
id = "work"
email = "jade@work.example"
host = "mail.work.example"
"""


@pytest.fixture
def work(monkeypatch: pytest.MonkeyPatch) -> FakeImapServer:
    """The work account's server: two tricky messages and a note in INBOX, synced and archived,
    and a note in Later, synced but not archived.

    Returns:
        The server.
    """
    write_config(WORK)
    server = FakeImapServer()
    server.add_folder("Later")
    for number in range(2):
        server.add_message("INBOX", tricky(number), internal_date=WHEN + timedelta(hours=number))
    server.add_message("INBOX", note(5), internal_date=WHEN - timedelta(days=1))

    def fake_session(account: Account) -> ImapSession:
        return server.connect()

    monkeypatch.setattr(cli, "open_session", fake_session)
    assert main(["sync"]) == 0
    assert main(["archive", "--account", "work", "--folder", "INBOX"]) == 0
    server.add_message("Later", note(6), internal_date=WHEN)
    assert main(["sync"]) == 0
    return server


def vault_root() -> Path:
    """The vault the config names: ``~/MailArchive``, in the test's home."""
    return load_config(config_path(), default_vault=default_vault(), check_vault=False).vault


def imported_names(source: str) -> list[str]:
    """The files an import source's Maildir holds."""
    cur = vault_root() / LOCAL / IMPORTED / source / "cur"
    return sorted(path.name for path in cur.iterdir())


def test_a_folder_exported_as_mbox_imports_back_once(
    work: FakeImapServer, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Exported, then imported twice: the second import adds nothing."""
    mbox = tmp_path / "inbox.mbox"
    assert main(["export", "--mbox", str(mbox), "--account", "work", "--folder", "inbox"]) == 0
    out = capsys.readouterr().out
    assert "Exported 3 messages of INBOX (work), " in out
    assert str(mbox) in out
    assert mbox.read_bytes().startswith(b"From ")
    assert main(["import", "mbox", str(mbox)]) == 0
    out = capsys.readouterr().out
    assert "Importing" in out and "Local/Imported/inbox: 3 messages" in out
    assert "Imported 3 messages" in out
    assert len(imported_names("inbox")) == 3
    assert main(["import", "mbox", str(mbox)]) == 0
    assert "Imported 0 messages, 0 bytes; 3 were in the vault already." in capsys.readouterr().out
    assert len(imported_names("inbox")) == 3


def test_a_views_mail_is_exported_as_eml_files(
    work: FakeImapServer, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Named by day and subject, byte for byte; what isn't in the vault is counted."""
    with closing(open_vault(vault_root()).open_db()) as vault_db:
        add_view(vault_db, "Notes", "subject:note")
    out_dir = tmp_path / "notes"
    assert main(["export", "--eml", str(out_dir), "--view", "notes"]) == 0
    out = capsys.readouterr().out
    assert "Exported 1 message of the view Notes" in out
    assert "Left out 1 message that isn't in your vault; archive it first" in out
    [name] = [path.name for path in out_dir.iterdir()]
    assert name.endswith(" Note 5.eml")
    assert (out_dir / name).read_bytes() == note(5)


def test_a_folder_with_nothing_in_the_vault_exports_nothing(
    work: FakeImapServer, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """No file is made, and it says why."""
    mbox = tmp_path / "later.mbox"
    assert main(["export", "--mbox", str(mbox), "--account", "work", "--folder", "Later"]) == 0
    assert "the message in Later (work) isn't in your vault yet" in capsys.readouterr().out
    assert not mbox.exists()


@pytest.mark.parametrize(
    "arguments",
    [
        ["--account", "work"],
        ["--folder", "INBOX"],
        ["--view", "Starred", "--account", "work", "--folder", "INBOX"],
        [],
    ],
)
def test_export_must_say_which_mail(
    work: FakeImapServer,
    tmp_path: Path,
    arguments: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A folder with its account, or a view: a usage error otherwise."""
    assert main(["export", "--mbox", str(tmp_path / "x.mbox"), *arguments]) == 2
    assert "export" in capsys.readouterr().err


def test_a_retired_accounts_folder_exports_from_the_vault(
    work: FakeImapServer, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Once the account is removed, its archived mail is still the vault's, and exports (D7);
    a folder the vault holds none of is a usage error."""
    assert main(["account", "remove", "work"]) == 0
    mbox = tmp_path / "inbox.mbox"
    assert main(["export", "--mbox", str(mbox), "--account", "work", "--folder", "INBOX"]) == 0
    assert "Exported 3 messages of INBOX (work)" in capsys.readouterr().out
    later = str(tmp_path / "later.mbox")
    assert main(["export", "--mbox", later, "--account", "work", "--folder", "Later"]) == 2
    assert "no folder named 'Later'" in capsys.readouterr().err


def test_export_names_what_it_cant_find(
    work: FakeImapServer, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An unknown folder or view is a usage error; an unknown account, an error."""
    mbox = str(tmp_path / "x.mbox")
    assert main(["export", "--mbox", mbox, "--account", "work", "--folder", "Nope"]) == 2
    assert "no folder named 'Nope'" in capsys.readouterr().err
    assert main(["export", "--mbox", mbox, "--view", "Nope"]) == 2
    assert "no saved view named 'Nope'" in capsys.readouterr().err
    assert main(["export", "--mbox", mbox, "--account", "home", "--folder", "INBOX"]) == 1
    assert "no account with the id 'home'" in capsys.readouterr().err


def test_export_never_replaces_a_file(
    work: FakeImapServer, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The file is left as it is, and the run fails."""
    mbox = tmp_path / "x.mbox"
    mbox.write_bytes(b"mine")
    assert main(["export", "--mbox", str(mbox), "--account", "work", "--folder", "INBOX"]) == 1
    assert "never replaces a file" in capsys.readouterr().err
    assert mbox.read_bytes() == b"mine"


def test_a_directory_of_eml_files_is_imported_under_its_name(
    work: FakeImapServer, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Its files at any depth, under the name given."""
    emails = tmp_path / "emails"
    (emails / "2026").mkdir(parents=True)
    (emails / "2026" / "a.eml").write_bytes(note(1))
    (emails / "b.eml").write_bytes(note(2))
    assert main(["import", "eml", str(emails), "--name", "gmail-archiver"]) == 0
    assert "Imported 2 messages" in capsys.readouterr().out
    assert len(imported_names("gmail-archiver")) == 2


def test_what_isnt_an_mbox_is_refused(
    work: FakeImapServer, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An error, with nothing recorded."""
    (tmp_path / "x.mbox").write_bytes(b"Subject: x\n\nbody\n")
    assert main(["import", "mbox", str(tmp_path / "x.mbox")]) == 1
    assert "isn't an MBOX file" in capsys.readouterr().err


def test_an_imports_untrusted_names_print_on_one_safe_line(
    work: FakeImapServer, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A source's name and its files' names go through safe_line() (D20): no escape, no
    bidirectional control, no line break reaches the terminal."""
    emails = tmp_path / "emails"
    emails.mkdir()
    (emails / f"empty{ESC}[31m{RLO}\nx.eml").write_bytes(b"\n")
    (emails / "a.eml").write_bytes(note(1))
    assert main(["import", "eml", str(emails), "--name", f"odd{ESC}{RLO}name"]) == 0
    captured = capsys.readouterr()
    for text in (captured.out, captured.err):
        assert ESC not in text
        assert RLO not in text
    assert "it's empty" in captured.err
    assert "Left out 1 empty message." in captured.out


def test_an_interrupted_import_carries_on_when_run_again(
    work: FakeImapServer,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ctrl-C leaves its job active, and exits 130; run again, it carries on and finishes."""
    mbox = tmp_path / "inbox.mbox"
    assert main(["export", "--mbox", str(mbox), "--account", "work", "--folder", "INBOX"]) == 0

    def interrupted(*args: object, **options: object) -> object:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(cli, "run_import", interrupted)
        assert main(["import", "mbox", str(mbox)]) == 130
    capsys.readouterr()
    assert main(["import", "mbox", str(mbox)]) == 0
    out = capsys.readouterr().out
    assert "Carrying on with import 1, which a run didn't finish." in out
    assert "Imported 3 messages" in out


def test_an_import_that_stops_says_how_to_carry_on(
    work: FakeImapServer,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run that can't go on exits 1, saying to run it again."""
    mbox = tmp_path / "inbox.mbox"
    assert main(["export", "--mbox", str(mbox), "--account", "work", "--folder", "INBOX"]) == 0

    def stopped(*args: object, **options: object) -> object:
        raise exchange._Stop("the vault can't be written: No space left on device")

    monkeypatch.setattr(exchange._ImportRun, "batch", stopped)
    assert main(["import", "mbox", str(mbox)]) == 1
    err = capsys.readouterr().err
    assert "import 1 stopped: the vault can't be written" in err
    assert "run the same import again to carry on" in err


def test_a_demo_export_without_a_folder_says_so_before_building(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The usage is checked against the demo's config before its mailbox is built."""
    assert main(["--demo", "export", "--mbox", "x.mbox", "--account", "work"]) == 2
    assert "export needs --account with --folder, or --view" in capsys.readouterr().err
