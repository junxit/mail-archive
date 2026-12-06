"""The vault bin's commands (#33): ``bin list``, ``bin restore ID`` and ``bin purge``, and the
bin's part of ``doctor``. Every message comes from ``tests.messages``; none is real mail."""

import json
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from mail_archive import cli
from mail_archive.cli import main
from mail_archive.config import Account, config_path, default_vault, load_config
from mail_archive.core import bin as vault_bin
from mail_archive.core.imap import ImapSession
from mail_archive.core.vault import BIN, DB_FILE, MAILDIR, open_vault
from mail_archive.demo.fake_server import FakeImapServer
from tests.core.test_bin import (
    REMOVED_OUT_OF_RANGE,
    Crash,
    crash,
    cut_short,
    fail,
    left_as_it_is,
    on_disk,
    out_of_sight,
)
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


def cut_short_purge(monkeypatch: pytest.MonkeyPatch, entry: vault_bin.Entry) -> None:
    """Leave a purge of an entry between its two transactions, its file whole in the bin."""
    vault = open_vault(vault_root())
    with closing(vault.open_db()) as vault_db, monkeypatch.context() as patch:
        patch.setattr(vault_bin, "_delete", crash)
        with pytest.raises(Crash):
            vault_bin.purge(vault, vault_db, older_than=timedelta(0))
    assert {each.id: each.state for each in held()}[entry.id] == vault_bin.PURGING
    assert (vault_root() / entry.location).is_file()


def purge_unflushed(monkeypatch: pytest.MonkeyPatch, *options: str) -> int:
    """Run ``bin purge`` with the flush after each delete failing, as on a failing disk: each
    entry it reaches has its file deleted, and is left mid-purge (#201).

    Args:
        monkeypatch: Where the flush is made to fail, for this run only.
        *options: The command's options, such as ``--older-than 0``.

    Returns:
        Its exit code.
    """
    with monkeypatch.context() as patch:
        patch.setattr(vault_bin, "full_fsync", fail)  # _delete()'s, after its delete.
        return main(["bin", "purge", *options])


#: What ``bin purge`` says of an entry whose delete it couldn't flush, after its id and place.
UNFLUSHED = (
    "its file was deleted, but flushing its directory failed (the flush failed), so the delete "
    "may not last until it is flushed; the next bin command finishes the purge"
)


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


@pytest.mark.parametrize("left_by", ["a crash", "a failed flush"])
def test_bin_list_says_an_entry_was_left_mid_purge(
    left_by: str,
    monkeypatch: pytest.MonkeyPatch,
    work: FakeImapServer,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An entry a crash left mid-purge says that, not that it was being moved, and the listing
    settles nothing (#147). So does one a purge whose delete couldn't be flushed left so, and
    neither says mail-archive stopped, which it didn't for a failed flush (#284, acceptance
    criterion 1)."""
    (entry,) = remove(timedelta(days=40))
    if left_by == "a crash":
        cut_short_purge(monkeypatch, entry)
    else:
        assert purge_unflushed(monkeypatch) == 2
    capsys.readouterr()

    assert main(["bin", "list"]) == 0

    out = capsys.readouterr().out
    assert out.splitlines()[1].endswith(", left mid-purge")
    assert "stopped" not in out
    assert [each.state for each in held()] == [vault_bin.PURGING]


def test_bin_restore_puts_back_an_entry_whose_purge_was_cut_short(
    monkeypatch: pytest.MonkeyPatch, work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """A restore settles a cut-short purge by holding its file back, whole, rather than
    deleting it, so the entry goes back byte for byte, and it says so (#147)."""
    (entry,) = remove(timedelta(days=40))
    data = (vault_root() / entry.location).read_bytes()
    cut_short_purge(monkeypatch, entry)
    capsys.readouterr()

    assert main(["bin", "restore", str(entry.id)]) == 0

    assert capsys.readouterr().out == (
        f"Restored entry {entry.id} to {entry.path}.\n"
        f"  entry {entry.id} was being purged when mail-archive stopped; its file was held "
        "back, not deleted\n"
    )
    assert (vault_root() / entry.path).read_bytes() == data
    assert held() == []
    assert main(["doctor"]) == 0


def test_bin_purge_names_an_entry_it_held_back_rather_than_taking_it_for_unstarted(
    monkeypatch: pytest.MonkeyPatch, work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """The purge that reads a cut-short purge next names the entry it held back, apart from the
    entries it is starting on, and deletes it as the due entry it is (#147): so it says it
    finished that purge, not that the file it deleted was held back rather than deleted
    (#149)."""
    (old, young) = remove(timedelta(days=40), timedelta(days=35))
    cut_short_purge(monkeypatch, old)
    capsys.readouterr()

    assert main(["bin", "purge"]) == 0

    lines = capsys.readouterr().out.splitlines()
    assert lines == [
        f"  entry {old.id} was being purged when mail-archive stopped, and this purge finished it",
        f"Purged 2 entries from the vault bin, {old.size + young.size} bytes: those removed 30 "
        "days ago or more.",
    ]
    assert held() == []
    assert not (vault_root() / BIN / str(old.id)).exists()


def test_bin_purge_says_a_held_back_entry_it_didnt_take_is_still_whole(
    monkeypatch: pytest.MonkeyPatch, work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """An entry a cut-short purge of the whole bin left, too young for this purge, is held back
    and stays: the purge says so, and that it purged nothing (#147, #149)."""
    (young,) = remove(timedelta(days=2))
    cut_short_purge(monkeypatch, young)
    capsys.readouterr()

    assert main(["bin", "purge"]) == 0

    assert capsys.readouterr().out.splitlines() == [
        f"  entry {young.id} was being purged when mail-archive stopped, and was held back whole "
        "rather than deleted",
        "Nothing to purge: the vault bin holds nothing removed 30 days ago or more.",
    ]
    assert [each.state for each in held()] == [vault_bin.HELD]
    assert (vault_root() / young.location).is_file()


def test_bin_purge_names_an_entry_a_restore_of_another_held_back(
    monkeypatch: pytest.MonkeyPatch, work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """A purge a crash cut short, then ``bin restore`` of another entry, which holds the first
    back as it starts and says nothing of it: the next ``bin purge`` names it, and finishes its
    purge, rather than taking it for an unstarted one (#180, acceptance criterion 1)."""
    old, other = remove(timedelta(days=40), timedelta(days=1))
    cut_short_purge(monkeypatch, old)
    capsys.readouterr()

    assert main(["bin", "restore", str(other.id)]) == 0
    assert capsys.readouterr().out == f"Restored entry {other.id} to {other.path}.\n"
    assert main(["bin", "purge"]) == 0

    assert capsys.readouterr().out.splitlines() == [
        f"  entry {old.id} was being purged when mail-archive stopped, and this purge finished it",
        f"Purged 1 entry from the vault bin, {old.size} bytes: those removed 30 days ago or more.",
    ]
    assert held() == []


def test_bin_list_and_doctor_say_which_entry_was_held_back_when_its_purge_was_cut_short(
    monkeypatch: pytest.MonkeyPatch, work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """Once a removal holds back a purge a crash cut short, ``bin list`` says so of that entry
    and of no other, and so does ``doctor``, which counts it as no problem; restoring it says
    its file was held back, and takes the mark with it (#180, acceptance criterion 3)."""
    (old,) = remove(timedelta(days=40))
    cut_short_purge(monkeypatch, old)
    (fresh,) = remove(timedelta(days=1))  # Its removal holds the first back as it starts.
    capsys.readouterr()

    assert main(["bin", "list"]) == 0

    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith(f"{old.id}  ") and lines[3].startswith(f"{fresh.id}  ")
    assert lines[1].endswith(", held back when its purge was cut short")
    assert "cut short" not in lines[4]
    assert main(["doctor"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert (
        f"  held back when its purge was cut short: entry {old.id}, {old.location}; a purge "
        "takes it once it is due"
    ) in out
    assert sum("cut short" in line for line in out) == 1
    assert out[-1] == "No problems found."

    assert main(["bin", "restore", str(old.id)]) == 0
    assert capsys.readouterr().out == (
        f"Restored entry {old.id} to {old.path}.\n"
        f"  entry {old.id} was being purged when mail-archive stopped; its file was held "
        "back, not deleted\n"
    )
    assert main(["bin", "list"]) == 0
    assert "cut short" not in capsys.readouterr().out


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


def test_bin_purge_says_what_a_delete_it_couldnt_flush_did_and_the_next_one_finishes_it(
    monkeypatch: pytest.MonkeyPatch, work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """A purge whose delete can't be flushed, as on a failing disk, names the entry apart from
    one it couldn't delete: its file was deleted, the delete may not last until its directory is
    flushed, and the next bin command finishes the purge; it exits 2. The next bin purge says it
    finished that purge, and that nothing else was due (#284, acceptance criteria 2 and 3)."""
    (entry,) = remove(timedelta(days=40))
    capsys.readouterr()

    assert purge_unflushed(monkeypatch) == 2

    assert capsys.readouterr().out.splitlines() == [
        f"  couldn't finish purging entry {entry.id}, {entry.location}: {UNFLUSHED}"
    ]
    assert [each.state for each in held()] == [vault_bin.PURGING]
    assert not (vault_root() / entry.location).exists()

    assert main(["bin", "purge"]) == 0

    assert capsys.readouterr().out.splitlines() == [
        f"  entry {entry.id}'s purge had been cut short after its file was deleted, and this "
        "purge finished it",
        "Nothing else to purge: the vault bin holds nothing removed 30 days ago or more.",
    ]
    assert held() == []


@pytest.mark.parametrize("which", ["another", "its own"])
def test_bin_restore_says_which_purge_its_recovery_finished(
    which: str,
    monkeypatch: pytest.MonkeyPatch,
    work: FakeImapServer,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """After a purge whose delete couldn't be flushed, ``bin restore`` of another entry puts it
    back and says it finished that purge; ``bin restore`` of the entry itself says it finished
    its purge, so there is nothing to put back (#284, acceptance criterion 3)."""
    old, other = remove(timedelta(days=40), timedelta(days=1))
    assert purge_unflushed(monkeypatch) == 2
    capsys.readouterr()

    if which == "another":
        assert main(["bin", "restore", str(other.id)]) == 0
        assert capsys.readouterr().out == (
            f"Restored entry {other.id} to {other.path}.\n"
            f"  entry {old.id}'s purge had been cut short after its file was deleted, and this "
            "restore finished it\n"
        )
    else:
        assert main(["bin", "restore", str(old.id)]) == 1
        assert capsys.readouterr().err == (
            f"mail-archive: error: entry {old.id}'s purge had been cut short after its file was "
            "deleted, so this finished purging it, and there is nothing to put back\n"
        )
    assert old.id not in {each.id for each in held()}


def test_bin_purge_never_says_a_file_it_deleted_was_held_back_whole(
    monkeypatch: pytest.MonkeyPatch, work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """An entry held back from a purge a crash cut short, due now, whose delete this purge can't
    flush: it is named once, as a purge this couldn't finish, its file deleted, and not as held
    back whole rather than deleted (#284)."""
    (old,) = remove(timedelta(days=40))
    cut_short_purge(monkeypatch, old)
    capsys.readouterr()

    assert purge_unflushed(monkeypatch) == 2

    assert capsys.readouterr().out.splitlines() == [
        f"  couldn't finish purging entry {old.id}, {old.location}: {UNFLUSHED}"
    ]
    assert [(each.state, each.purge_cut_short) for each in held()] == [(vault_bin.PURGING, True)]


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


@pytest.mark.parametrize("file", ["whole", "gone", "unflushed"])
def test_doctor_says_an_entry_was_being_purged_and_what_settles_it(
    file: str,
    monkeypatch: pytest.MonkeyPatch,
    work: FakeImapServer,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """doctor names what a crash left mid-purge as that, and says what the next bin command
    does with it: holds it back while its file is whole, rather than finishing the move (#147),
    and ends the purge once its file has gone, as when the purge was cut short after its delete
    (#218), or its delete couldn't be flushed, in words that don't say mail-archive stopped
    (#284). None is a problem of the bin's (acceptance criterion 5)."""
    (entry,) = remove(timedelta(days=1))
    if file == "unflushed":  # A purge of the whole bin whose delete couldn't be flushed.
        assert purge_unflushed(monkeypatch, "--older-than", "0") == 2
    else:
        cut_short_purge(monkeypatch, entry)
    if file == "gone":  # Cut short just after the delete, before its flush.
        (vault_root() / entry.location).unlink()
    capsys.readouterr()

    assert main(["doctor"]) == 0

    does = "holds it back, its file whole" if file == "whole" else "ends the purge, its file gone"
    lines = capsys.readouterr().out.splitlines()
    assert (
        f"  left mid-purge: entry {entry.id}, {entry.location}; the next bin command {does}"
    ) in lines
    assert lines[-1] == "No problems found."
    assert [each.state for each in held()] == [vault_bin.PURGING]


def test_doctor_says_on_one_line_that_an_entrys_purge_was_cut_short_twice(
    monkeypatch: pytest.MonkeyPatch, work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """An entry held back when its purge was cut short, whose next purge was cut short too:
    doctor says both on its one line, as bin list says them on one, rather than on two lines
    (#180's follow-up, #218). It is still no problem."""
    (old,) = remove(timedelta(days=40))
    cut_short_purge(monkeypatch, old)
    (fresh,) = remove(timedelta(days=1))  # Its removal holds the first back, marked, as it starts.
    cut_short_purge(monkeypatch, old)  # The oldest is purged first: cut short on it again.
    capsys.readouterr()

    assert main(["doctor"]) == 0

    out = capsys.readouterr().out.splitlines()
    assert (
        f"  left mid-purge, held back when its purge was cut short: entry {old.id}, "
        f"{old.location}; the next bin command holds it back, its file whole"
    ) in out
    assert sum("cut short" in line for line in out) == 1
    assert out[-1] == "No problems found."


def test_doctor_names_a_directory_in_the_bin_it_cant_read(
    work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """A stray in a directory under .bin/ this user may not read, as #193's review probed:
    doctor names that directory, and why, counts one problem of the bin's, and exits 2
    (acceptance criterion 3)."""
    remove(timedelta(days=1))
    directory = vault_root() / BIN / "99"
    directory.mkdir()
    (directory / "stray.eml").write_bytes(note(8))
    capsys.readouterr()

    with out_of_sight(directory):
        assert main(["doctor"]) == 2

    lines = capsys.readouterr().out.splitlines()
    assert "  can't be read: .bin/99: Permission denied" in lines
    assert [line for line in lines if line.startswith("Found")] == [
        "Found 1 problem in the vault bin: 0 missing, 0 changed, 0 not in vault.db, 1 can't be "
        "read."
    ]


def left_cut_short(monkeypatch: pytest.MonkeyPatch, why: str) -> vault_bin.Entry:
    """Leave a move of the vault's first file as a crash would, so that recovery leaves it as
    it is (``tests.core.test_bin.left_as_it_is``).

    Returns:
        Its entry, as the crash left it.
    """
    vault = open_vault(vault_root())
    with closing(vault.open_db()) as vault_db:
        (row,) = vault_db.execute("SELECT id FROM messages ORDER BY id").fetchone()
        return left_as_it_is(monkeypatch, vault, vault_db, row, why)


#: What doctor says of an entry the recovery of the next bin command leaves, for each reason.
LEFT_WORDS = {
    "both": "its file is in the bin and at its path both",
    "other-bytes": "the file at its path has other bytes",
    "recorded-again": "vault.db records the message again",
}


@pytest.mark.parametrize("why", list(LEFT_WORDS))
def test_doctor_counts_an_entry_no_bin_command_settles_and_says_why(
    why: str,
    monkeypatch: pytest.MonkeyPatch,
    work: FakeImapServer,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An entry the recovery of the next bin command leaves as it is, with its file in both
    places, a restore's file back at its path with other bytes, or a restore's message that
    vault.db records again, is named with what it was doing and why, and that no bin command
    settles it, and counted as a problem of the bin's: doctor exits 2, and changes nothing
    (acceptance criterion 4)."""
    entry = left_cut_short(monkeypatch, why)
    before = messages()
    capsys.readouterr()

    assert main(["doctor"]) == 2

    moved = "moved" if why == "both" else "restored"
    lines = capsys.readouterr().out.splitlines()
    assert [line for line in lines if f"entry {entry.id}," in line] == [
        f"  being {moved} when mail-archive stopped: entry {entry.id}, {entry.location}; the next "
        f"bin command leaves it as it is: {LEFT_WORDS[why]}, so no bin command settles it"
    ]
    assert (
        "Found 1 problem in the vault bin: 0 missing, 0 changed, 0 not in vault.db, 1 left "
        "unsettled."
    ) in lines
    assert held() == [entry] and messages() == before


def test_doctor_only_reads_whatever_it_finds(
    monkeypatch: pytest.MonkeyPatch, work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """doctor only reads (D9, invariant 5): with a folder it can list no file of, a directory
    of the bin's it can't read, and an entry no bin command settles, every file and directory
    in the vault keeps its inode, size, modification time and bytes, and vault.db is as it was
    (acceptance criterion 6)."""
    entry = left_cut_short(monkeypatch, "both")
    directory = vault_root() / BIN / "99"
    directory.mkdir()
    (directory / "stray.eml").write_bytes(note(8))
    vault = open_vault(vault_root())

    def vault_db_dump() -> list[str]:
        with closing(vault.open_db()) as vault_db:
            return list(vault_db.iterdump())

    before, dumped = on_disk(vault), vault_db_dump()
    capsys.readouterr()

    # The folder's cur/ can be searched, so the entry's two places can be looked at, but not
    # listed.
    with out_of_sight(vault_root() / entry.path.rpartition("/")[0], 0o300), out_of_sight(directory):
        assert main(["doctor"]) == 2

    lines = capsys.readouterr().out.splitlines()
    assert [line for line in lines if line.startswith("Found")] == [
        "Found 1 problem: 0 missing, 0 changed, 0 not in vault.db, 1 can't be read.",
        "Found 2 problems in the vault bin: 0 missing, 0 changed, 0 not in vault.db, 1 can't be "
        "read, 1 left unsettled.",
    ]
    assert on_disk(vault) == before and vault_db_dump() == dumped


def cut_short_move(monkeypatch: pytest.MonkeyPatch, move: str) -> vault_bin.Entry:
    """Leave a move of the vault's first file between its two transactions, as a crash would
    (``tests.core.test_bin.cut_short``).

    Returns:
        Its entry, as the crash left it.
    """
    vault = open_vault(vault_root())
    with closing(vault.open_db()) as vault_db:
        (row,) = vault_db.execute("SELECT id FROM messages ORDER BY id").fetchone()
        return cut_short(monkeypatch, vault, vault_db, row, move)


def messages() -> list[tuple]:
    """Every row of vault.db's messages, in order."""
    with closing(open_vault(vault_root()).open_db()) as vault_db:
        return vault_db.execute("SELECT * FROM messages ORDER BY id").fetchall()


@pytest.mark.parametrize("state", ["held", "moving"])
def test_doctor_counts_an_entry_that_cant_be_looked_at_and_changes_nothing(
    state: str,
    monkeypatch: pytest.MonkeyPatch,
    work: FakeImapServer,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """With an entry's directory unreadable, doctor counts a problem of the bin's, names the
    entry, what can't be looked at and why, says a cut-short one stays so, and exits 2
    (acceptance criterion 1). It only reads: afterwards the entry is as it was, a cut-short one
    still unsettled, and its file untouched (acceptance criterion 4)."""
    if state == "held":
        (entry,) = remove(timedelta(days=1))
        file = vault_root() / entry.location
    else:  # Cut short before its rename, so the vault's own check finds nothing wrong.
        entry = cut_short_move(monkeypatch, "removal-before")
        file = vault_root() / entry.path
    seen, data, before = file.stat(), file.read_bytes(), messages()
    capsys.readouterr()

    with out_of_sight(vault_root() / BIN / str(entry.id)):
        assert main(["doctor"]) == 2

    lines = capsys.readouterr().out.splitlines()
    if state == "held":
        said = f"{BIN}/{entry.id}/{MAILDIR}: Permission denied"
    else:
        said = (
            f"{entry.location}: Permission denied; it was being moved when mail-archive "
            "stopped, and no bin command settles it until it can be"
        )
    assert f"  can't be looked at: entry {entry.id}, {said}" in lines
    assert [line for line in lines if line.startswith("Found")] == [
        "Found 1 problem in the vault bin: 0 missing, 0 changed, 0 not in vault.db, 1 can't be "
        "looked at."
    ]
    assert not any(line.startswith("  being moved") for line in lines)
    assert held() == [entry] and messages() == before
    now = file.stat()
    assert (now.st_ino, now.st_size, now.st_mtime_ns) == (
        seen.st_ino,
        seen.st_size,
        seen.st_mtime_ns,
    )
    assert file.read_bytes() == data


@pytest.mark.parametrize("move", ["removal-before", "restore-before"])
def test_doctor_counts_no_problem_for_a_cut_short_move_it_can_look_at(
    move: str,
    monkeypatch: pytest.MonkeyPatch,
    work: FakeImapServer,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An entry a crash left mid-move, or mid-restore, whose file can be looked at, is listed
    with what the next bin command does with it, and isn't a problem: doctor exits 0
    (acceptance criterion 2)."""
    entry = cut_short_move(monkeypatch, move)
    capsys.readouterr()

    assert main(["doctor"]) == 0

    moved = "moved" if move.startswith("removal") else "restored"
    lines = capsys.readouterr().out.splitlines()
    assert (
        f"  being {moved} when mail-archive stopped: entry {entry.id}, {entry.location}; the "
        "next bin command finishes or undoes the move"
    ) in lines
    assert lines[-1] == "No problems found."
    assert held() == [entry]


def test_bin_restore_refuses_an_entry_that_cant_be_looked_at_and_changes_nothing(
    monkeypatch: pytest.MonkeyPatch, work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """bin restore on an entry whose place can't be looked at, which the recovery it runs first
    can't settle, says so, exits 1 and changes nothing (acceptance criterion 3)."""
    entry = cut_short_move(monkeypatch, "removal")
    waiting = vault_root() / entry.location
    data, before = waiting.read_bytes(), messages()
    capsys.readouterr()

    with out_of_sight(vault_root() / BIN / str(entry.id)):
        assert main(["bin", "restore", str(entry.id)]) == 1

    assert capsys.readouterr().err == (
        f"mail-archive: error: entry {entry.id} was being moved when mail-archive stopped, and "
        "its file is in neither place or both, or can't be looked at: see mail-archive doctor\n"
    )
    assert held() == [entry] and messages() == before
    assert waiting.read_bytes() == data
    assert not (vault_root() / entry.path).exists()


def lose_vault_db() -> None:
    """Lose vault.db, as a disk fault or a slip can: rebuild-index makes it again (#130)."""
    (vault_root() / DB_FILE).unlink()


def test_bin_list_shows_every_entry_as_before_once_rebuild_index_makes_vault_db_again(
    work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """With vault.db lost, rebuild-index records the bin's entries again from the records
    beside their files and says how many; bin list then shows each as it did before: its id,
    when and why it was removed, its path, its size, when it may be purged, and who its message
    is from and its subject (acceptance criterion 1)."""
    remove(timedelta(days=3), timedelta(days=1))
    assert main(["bin", "list"]) == 0
    before = capsys.readouterr().out
    lose_vault_db()

    assert main(["rebuild-index"]) == 0

    out = capsys.readouterr().out.splitlines()
    assert out[-1] == (
        "Recorded 2 entries of the vault bin again, from the record beside each one's file; "
        "mail-archive bin list shows them."
    )
    assert main(["bin", "list"]) == 0
    assert capsys.readouterr().out == before
    assert main(["doctor"]) == 0


def test_bin_restore_and_purge_take_entries_rebuild_index_recorded_again(
    work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """Once rebuild-index has made vault.db again, bin restore puts an entry back byte for byte
    with its record, and bin purge takes the other by when it was first removed, 30 days ago
    (acceptance criteria 2 and 3); doctor finds nothing wrong."""
    young, due = remove(timedelta(days=1), timedelta(days=30, seconds=1))
    data = (vault_root() / young.location).read_bytes()
    lose_vault_db()
    assert main(["rebuild-index"]) == 0
    capsys.readouterr()

    assert main(["bin", "restore", str(young.id)]) == 0
    assert main(["bin", "purge"]) == 0

    out = capsys.readouterr().out.splitlines()
    assert out[0] == f"Restored entry {young.id} to {young.path}."
    assert out[-1].startswith("Purged 1 entry from the vault bin, ")
    assert (vault_root() / young.path).read_bytes() == data
    assert held() == [] and not (vault_root() / BIN / str(due.id)).exists()
    assert main(["doctor"]) == 0


@pytest.mark.parametrize("damage", ["garbled", "surrogate", "removed-in-the-year-33658"])
def test_rebuild_index_names_an_entry_whose_record_cant_be_read_and_doctor_its_file(
    damage: str, work: FakeImapServer, capsys: pytest.CaptureFixture[str]
) -> None:
    """An entry whose record beside its file can't be read isn't recorded again: rebuild-index
    names it, says its files are kept, and exits 2; doctor names its file as one vault.db
    doesn't know, as before, and bin purge leaves it (acceptance criterion 4). So does one whose
    record holds a lone surrogate in its path, which JSON can say but no file name can hold,
    rather than stopping with a traceback; and one whose removal date bin list couldn't show,
    which bin list and doctor would stop on (review of #393)."""
    kept, lost = remove(timedelta(days=1), timedelta(days=1))
    record = vault_root() / BIN / str(lost.id) / vault_bin.RECORD
    said = json.loads(record.read_bytes())
    if damage == "garbled":
        record.write_bytes(b"{not a record")
    elif damage == "surrogate":
        said["path"] = said["path"].replace("INBOX", f"IN{chr(0xD800)}BOX")
        record.write_text(json.dumps(said))
    else:
        said["removed_at"] = 10**12
        record.write_text(json.dumps(said))
    lose_vault_db()

    assert main(["rebuild-index"]) == 2

    out = capsys.readouterr().out.splitlines()
    why = {
        "garbled": "its record isn't JSON",
        "surrogate": "its record holds text that isn't Unicode",
        "removed-in-the-year-33658": REMOVED_OUT_OF_RANGE,
    }[damage]
    kept_so = "  not recorded in the vault bin, so its files are kept as they are"
    assert f"{kept_so}: {BIN}/{lost.id}: {why}" in out
    assert out[-1].startswith("Recorded 1 entry of the vault bin again, ")
    assert [each.id for each in held()] == [kept.id]
    assert main(["bin", "list"]) == 0
    assert main(["doctor"]) == 2
    lines = capsys.readouterr().out.splitlines()
    assert f"  not in vault.db: {lost.location}" in lines
    assert main(["bin", "purge", "--older-than", "0"]) == 0
    assert (vault_root() / lost.location).is_file()


def _size() -> str:
    """The size doctor gives the vault's files, as it says it."""
    total = sum(
        path.stat().st_size
        for path in (vault_root() / MAILDIR).rglob("*")
        if path.is_file() and path.parent.name == "cur"
    )
    return f"{total:,} bytes" if total < 1000 else f"{total / 1000:,.1f} KB"
