"""The vault bin's commands (#33): ``bin list``, ``bin restore ID`` and ``bin purge``, and the
bin's part of ``doctor``. Every message comes from ``tests.messages``; none is real mail."""

from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from mail_archive import cli
from mail_archive.cli import main
from mail_archive.config import Account, config_path, default_vault, load_config
from mail_archive.core import bin as vault_bin
from mail_archive.core.imap import ImapSession
from mail_archive.core.vault import BIN, MAILDIR, open_vault
from mail_archive.demo.fake_server import FakeImapServer
from tests.messages import crlf, note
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
    """The work account's server, with three notes in INBOX, synced and archived.

    Returns:
        The server.
    """
    write_config(WORK)
    server = FakeImapServer()
    for number in range(3):
        server.add_message("INBOX", note(number), internal_date=WHEN)

    def fake_session(account: Account) -> ImapSession:
        return server.connect()

    monkeypatch.setattr(cli, "open_session", fake_session)
    assert main(["sync"]) == 0
    assert main(["archive", "--account", "work"]) == 0
    return server


def vault_root() -> Path:
    """The vault the config names: ``~/MailArchive``, in the test's home."""
    return load_config(config_path(), default_vault=default_vault(), check_vault=False).vault


def remove(*ages: timedelta) -> list[vault_bin.Entry]:
    """Remove the vault's first files to the bin, one for each age, as if that long ago."""
    vault = open_vault(vault_root())
    now = datetime.now(UTC)
    with closing(vault.open_db()) as vault_db:
        rows = [row for (row,) in vault_db.execute("SELECT id FROM messages ORDER BY id")]
        return [
            vault_bin.remove(vault, vault_db, row, now=now - age)
            for row, age in zip(rows, ages, strict=False)
        ]


def held() -> list[vault_bin.Entry]:
    """What the vault bin holds."""
    with closing(open_vault(vault_root()).open_db()) as vault_db:
        return vault_bin.entries(vault_db)


def test_bin_list_says_when_the_bin_is_empty(
    work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """With nothing removed, it says so, naming the bin."""
    capsys.readouterr()
    assert main(["bin", "list"]) == 0
    assert capsys.readouterr().out == f"The vault bin, {vault_root() / BIN}, is empty.\n"


def test_bin_list_shows_each_entry_and_its_message(
    work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """Each entry, oldest first: its id, when and why it was removed, its path in the vault,
    its size, when it may be purged, and who its message is from and its subject."""
    old, new = remove(timedelta(days=3), timedelta(days=1))
    capsys.readouterr()

    assert main(["bin", "list"]) == 0

    lines = capsys.readouterr().out.splitlines()
    removed = datetime.fromtimestamp(old.removed_at).astimezone().strftime("%Y-%m-%d %H:%M")
    due = datetime.fromtimestamp(old.removed_at, UTC) + timedelta(days=30)
    after = due.astimezone().strftime("%Y-%m-%d")
    assert lines[0] == f"{old.id}  {removed}  removed from the vault: {old.path}"
    assert lines[1] == f"    {old.size} bytes, purged after {after}"
    assert lines[2] == "    Ines Moreau <ines@example.com>: Note 0"
    assert lines[3].startswith(f"{new.id}  ") and lines[5].endswith(": Note 1")
    assert lines[-1].startswith("2 entries, ") and "mail-archive bin restore ID" in lines[-1]


def test_bin_list_prints_what_mail_says_inert(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A subject and a sender with escape sequences and a bidirectional control print as
    plain text on one line each (D20)."""
    write_config(WORK)
    server = FakeImapServer()
    server.add_message(
        "INBOX",
        crlf(
            f"From: Mallory{RLO} <m@example.com>\n"
            f"Subject: red{ESC}[31m\n"
            "Message-ID: <inert@example.com>\n\nHello.\n"
        ),
        internal_date=WHEN,
    )
    monkeypatch.setattr(cli, "open_session", lambda account: server.connect())
    assert main(["sync"]) == 0
    assert main(["archive", "--account", "work"]) == 0
    remove(timedelta(0))
    capsys.readouterr()

    assert main(["bin", "list"]) == 0

    out = capsys.readouterr().out
    assert ESC not in out and RLO not in out
    assert "    Mallory <m@example.com>: red[31m\n" in out


def test_bin_restore_puts_an_entry_back(
    work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """The file goes back where it was, byte for byte, with its record; doctor finds nothing
    wrong."""
    (entry,) = remove(timedelta(days=1))
    data = (vault_root() / entry.location).read_bytes()
    capsys.readouterr()

    assert main(["bin", "restore", str(entry.id)]) == 0

    assert capsys.readouterr().out == f"Restored entry {entry.id} to {entry.path}.\n"
    assert (vault_root() / entry.path).read_bytes() == data
    assert held() == []
    assert main(["doctor"]) == 0


def test_bin_restore_names_an_id_the_bin_lacks_and_exits_1(
    work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """An unknown id is an error, as is one too large for vault.db to hold; one that isn't a
    number is a usage error."""
    capsys.readouterr()
    assert main(["bin", "restore", "9"]) == 1
    assert capsys.readouterr().err == "mail-archive: error: the vault bin has no entry 9\n"
    huge = str(2**63)
    assert main(["bin", "restore", huge]) == 1
    assert capsys.readouterr().err == f"mail-archive: error: the vault bin has no entry {huge}\n"
    with pytest.raises(SystemExit) as usage:
        main(["bin", "restore", "x"])
    assert usage.value.code == 2
    assert "'x' isn't an entry id" in capsys.readouterr().err


def test_bin_purge_deletes_what_has_waited_and_says_so(
    work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """By default it purges what was removed 30 days ago or more (bin_retention_days);
    ``--older-than 0`` empties the bin."""
    old, young = remove(timedelta(days=40), timedelta(days=10))
    capsys.readouterr()

    assert main(["bin", "purge"]) == 0

    assert capsys.readouterr().out == (
        f"Purged 1 entry from the vault bin, {old.size} bytes: those removed 30 days ago or more.\n"
    )
    assert held() == [young]
    assert not (vault_root() / BIN / str(old.id)).exists()

    assert main(["bin", "purge"]) == 0
    assert capsys.readouterr().out == (
        "Nothing to purge: the vault bin holds nothing removed 30 days ago or more.\n"
    )
    assert main(["bin", "purge", "--older-than", "0"]) == 0
    assert capsys.readouterr().out == (f"Purged 1 entry from the vault bin, {young.size} bytes.\n")
    assert held() == []
    assert main(["bin", "purge", "--older-than", "0"]) == 0
    assert capsys.readouterr().out == "Nothing to purge: the vault bin is empty.\n"


def test_bin_purge_follows_bin_retention_days(
    work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """The config's ``bin_retention_days`` sets what purge deletes by default."""
    (entry,) = remove(timedelta(days=6))
    write_config("bin_retention_days = 5\n" + WORK)
    capsys.readouterr()

    assert main(["bin", "purge"]) == 0

    assert "those removed 5 days ago or more" in capsys.readouterr().out
    assert held() == []
    assert not (vault_root() / entry.location).exists()


def test_bin_purge_exits_2_when_an_entry_cant_be_deleted(
    tmp_path: Path, work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """An entry whose file is no longer a regular file, here a link to one outside the vault,
    is named, left as it is, and the command exits 2."""
    (entry,) = remove(timedelta(days=40))
    outside = tmp_path / "outside.eml"
    outside.write_bytes(note(9))
    in_bin = vault_root() / entry.location
    in_bin.unlink()
    in_bin.symlink_to(outside)
    capsys.readouterr()

    assert main(["bin", "purge"]) == 2

    out = capsys.readouterr().out
    assert out.startswith(f"  couldn't purge entry {entry.id}, {entry.location}: ")
    assert outside.read_bytes() == note(9)
    assert [each.id for each in held()] == [entry.id]


def test_bin_purge_takes_a_number_of_days(capsys: pytest.CaptureFixture[str]) -> None:
    """Anything but a whole number of days is a usage error."""
    for wrong in ("-1", "1.5", "a week", "36501"):
        with pytest.raises(SystemExit) as usage:
            main(["bin", "purge", "--older-than", wrong])
        assert usage.value.code == 2
        assert "isn't a number of days from 0 to 36,500" in capsys.readouterr().err


def test_doctor_lists_the_bin_apart_from_the_vault(
    work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """doctor checks the vault's files without the bin's, then lists the bin's entries; a
    bin file whose bytes changed is a problem of the bin's (acceptance criterion 4)."""
    (entry,) = remove(timedelta(days=1))
    capsys.readouterr()

    assert main(["doctor"]) == 0

    removed = datetime.fromtimestamp(entry.removed_at).astimezone().strftime("%Y-%m-%d %H:%M")
    assert capsys.readouterr().out.splitlines() == [
        f"Checked 2 files in {vault_root()}, {_size()}.",
        f"The vault bin holds 1 entry, {entry.size} bytes, left out of the check above:",
        f"  {entry.id}  {removed}  removed from the vault: {entry.path}",
        "No problems found.",
    ]
    (vault_root() / entry.location).write_bytes(b"changed")

    assert main(["doctor"]) == 2

    lines = capsys.readouterr().out.splitlines()
    assert f"  changed: entry {entry.id}, {entry.location}" in lines
    assert lines[-1] == (
        "Found 1 problem in the vault bin: 0 missing, 1 changed, 0 not in vault.db."
    )


def _size() -> str:
    """The size doctor gives the vault's files, as it says it."""
    total = sum(
        path.stat().st_size
        for path in (vault_root() / MAILDIR).rglob("*")
        if path.is_file() and path.parent.name == "cur"
    )
    return f"{total:,} bytes" if total < 1000 else f"{total / 1000:,.1f} KB"
