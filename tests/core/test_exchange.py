"""Export and import (#17): MBOX with mboxrd quoting, ``.eml`` copies, and imports as journaled,
resumable jobs into ``Local/Imported/<source>/``. Every message comes from ``tests.messages`` or
is written out here; none is real mail."""

import io
import os
import signal
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from mail_archive.core import exchange
from mail_archive.core.db import CACHE, connect
from mail_archive.core.exchange import (
    Chosen,
    Copy,
    ExchangeError,
    ImportPlan,
    ImportProgress,
    Kind,
    Quoting,
    default_name,
    eml_files,
    eml_name,
    export_eml,
    export_mbox,
    from_line_date,
    listed_keys,
    mbox_entry,
    mbox_message,
    mbox_spans,
    quote_mboxrd,
    run_import,
    start_import,
    unquote,
    vault_copies,
)
from mail_archive.core.listing import Matching, account_folders
from mail_archive.core.search import parse_query
from mail_archive.core.state import attach_vault
from mail_archive.core.vault import IMPORTED, LOCAL, MAILDIR, Vault, open_vault
from mail_archive.demo.fake_server import FakeImapServer
from tests.archiving import archive, sync
from tests.messages import crlf, note

RLO = chr(0x202E)
ZWSP = chr(0x200B)
WHEN = datetime(2026, 9, 22, 9, 0, tzinfo=UTC)


def tricky(number: int) -> bytes:
    """A message whose body has the lines MBOX quoting exists for, with CRLF line endings."""
    return crlf(
        f"""\
Return-Path: <ines@example.com>
Date: Tue, 22 Sep 2026 09:{number % 60:02d}:00 +0000
From: Ines Moreau <ines@example.com>
To: tobias@example.org
Subject: Tricky {number}
Message-ID: <tricky-{number}@example.com>
MIME-Version: 1.0
Content-Type: text/plain; charset=utf-8

From the start of a line, which an MBOX must quote.
>From a quoted line, which mboxo would lose.
>>From two quotes deep.
From
Fromage, which needs no quoting.

The end, after an empty line.
"""
    )


@pytest.fixture
def cache(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    """An empty header cache."""
    connection = connect(tmp_path / "cache.db", CACHE)
    yield connection
    connection.close()


@pytest.fixture
def vault(tmp_path: Path) -> Vault:
    """A new, empty vault."""
    return open_vault(tmp_path / "vault", create=True)


@pytest.fixture
def vault_db(vault: Vault) -> Iterator[sqlite3.Connection]:
    """The vault's vault.db."""
    connection = vault.open_db()
    yield connection
    connection.close()


@pytest.fixture
def other(tmp_path: Path) -> Iterator[tuple[Vault, sqlite3.Connection]]:
    """A second vault, to import into."""
    second = open_vault(tmp_path / "other", create=True)
    with closing(second.open_db()) as connection:
        yield second, connection


@pytest.fixture
def server() -> FakeImapServer:
    """A server with tricky messages and notes in INBOX, and a note in Archive."""
    made = FakeImapServer()
    made.add_folder("Archive")
    for number in range(4):
        made.add_message("INBOX", tricky(number), internal_date=WHEN + timedelta(hours=number))
    for number in range(3):
        made.add_message("INBOX", note(number), internal_date=WHEN - timedelta(days=number))
    made.add_message("Archive", note(9), internal_date=WHEN - timedelta(days=30))
    return made


def archived(
    server: FakeImapServer,
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
) -> None:
    """Sync the server, and archive all of it."""
    sync(server, cache)
    result = archive(server, cache, vault, vault_db)
    assert result is not None
    assert result.failed == 0


def inbox_copies(cache: sqlite3.Connection, vault: Vault) -> Chosen:
    """The vault copies of everything INBOX lists."""
    with attach_vault(cache, vault):
        folders = account_folders(cache, "work")
        inbox = next(folder for folder in folders if folder.is_inbox)
        assert inbox.source is not None
        return vault_copies(cache, listed_keys(cache, inbox.source))


def imported_files(vault: Vault, directory: str) -> list[bytes]:
    """Every file in an import source's Maildir's ``cur/``, in name order."""
    cur = vault.root / LOCAL / IMPORTED / directory / "cur"
    return [path.read_bytes() for path in sorted(cur.iterdir())]


def lf(data: bytes) -> bytes:
    """Normalize line endings: CRLF to LF."""
    return data.replace(b"\r\n", b"\n")


def imported(
    vault: Vault,
    vault_db: sqlite3.Connection,
    path: Path,
    kind: Kind = Kind.MBOX,
    **options: object,
) -> tuple[ImportPlan, exchange.ImportResult]:
    """Journal an import and run it."""
    plan = start_import(vault, vault_db, path, kind, **options)  # type: ignore[arg-type]
    return plan, run_import(vault, vault_db, plan)


def write_mbox(path: Path, *entries: bytes) -> Path:
    """Write an MBOX of entries as they are."""
    path.write_bytes(b"".join(entries))
    return path


# --- Quoting and parsing ------------------------------------------------------------------------


def test_mboxrd_quoting_is_undone_exactly() -> None:
    """Each line that starts with From after any number of > gets one more, and reading takes it
    off again, so the message comes back as it was."""
    message = b"From a\n>From b\n>>From c\nFrom\nFromage\n x From d\n"
    quoted = quote_mboxrd(message)
    assert quoted == b">From a\n>>From b\n>>>From c\nFrom\nFromage\n x From d\n"
    assert unquote(quoted, Quoting.MBOXRD) == message


def test_mboxo_unquotes_only_one_level() -> None:
    """mboxo quoted only From lines, so reading takes the > off >From alone."""
    assert unquote(b">From a\n>>From b\n", Quoting.MBOXO) == b"From a\n>>From b\n"


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        (
            b"From MAILER-DAEMON Sat Jan  3 01:05:34 1996",
            datetime(1996, 1, 3, 1, 5, 34, tzinfo=UTC),
        ),
        (b"From - Mon Jan 01 00:00:00 2024", datetime(2024, 1, 1, tzinfo=UTC)),
        (
            b"From 1789@xxx Mon Jan 01 10:00:00 +0200 2024",
            datetime(2024, 1, 1, 10, tzinfo=timezone(timedelta(hours=2))),
        ),
        (
            b"From a@example.com Tue Feb  6 23:30:00 2024 -0500",
            datetime(2024, 2, 6, 23, 30, tzinfo=timezone(timedelta(hours=-5))),
        ),
        (b"From a@example.com Tue Feb 30 23:30:00 2024", None),
        (b"From a@example.com", None),
        (b"From someone yesterday", None),
    ],
)
def test_a_from_lines_date_is_read(line: bytes, expected: datetime | None) -> None:
    """asctime, as RFC 4155 writes it, in UTC; or with a numeric zone before or after the year,
    as Google Takeout writes it; None for no date, or one that isn't."""
    assert from_line_date(line) == expected


def test_an_mbox_is_split_at_from_lines_after_empty_lines(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every From line after an empty line starts a message, though reads split its separator,
    with LF or CRLF line ends; a From line elsewhere doesn't."""
    entries = [
        b"From a Mon Jan  1 00:00:00 2024\nSubject: one\n\nFrom-less body\n\n",
        b"From b Mon Jan  1 00:00:00 2024\r\nSubject: two\r\n\r\nbody\r\n\r\n",
        b"From c Mon Jan  1 00:00:00 2024\nSubject: three\n\nnot\nFrom here\n\n",
        b"From d Mon Jan  1 00:00:00 2024\nSubject: four\n\nlast\n",
    ]
    data = b"".join(entries)
    for chunk in (3, 5, 7, 8, 9, 64):
        monkeypatch.setattr(exchange, "SCAN_CHUNK", chunk)
        spans = list(mbox_spans(io.BytesIO(data)))
        assert [data[p : p + n] for p, n in spans] == entries, chunk
    starts = [0, len(entries[0])]
    assert list(mbox_spans(io.BytesIO(data), starts[1]))[0] == (starts[1], len(entries[1]))


def test_an_entry_is_split_into_its_from_line_and_its_message() -> None:
    """The From line goes, and so does the empty line that separates the message from the next;
    the message keeps its own line ends."""
    line, message = mbox_message(b"From a x\r\nSubject: s\r\n\r\nbody\r\n\r\n", Quoting.MBOXRD)
    assert (line, message) == (b"From a x", b"Subject: s\r\n\r\nbody\r\n")
    assert mbox_message(b"From a\nS: s\n\n>From x\n\n", Quoting.MBOXRD)[1] == b"S: s\n\nFrom x\n"
    assert mbox_message(b"From a\nS: s\n\nno end", Quoting.MBOXRD)[1] == b"S: s\n\nno end"


def test_an_entry_gives_the_internal_date_and_return_path() -> None:
    """The From line names the envelope sender and the INTERNALDATE in UTC, with English names;
    the message follows with LF line ends, quoted, then an empty line."""
    entry = mbox_entry(tricky(1), int(datetime(2026, 3, 5, 7, 8, 9, tzinfo=UTC).timestamp()))
    first, _, rest = entry.partition(b"\n")
    assert first == b"From ines@example.com Thu Mar  5 07:08:09 2026"
    assert b"\r" not in rest
    assert b"\n>From the start of a line" in rest
    assert rest.endswith(b"after an empty line.\n\n")


def test_an_entry_without_a_sender_or_date_has_stand_ins() -> None:
    """Without a Return-Path the sender is MAILER-DAEMON; without an INTERNALDATE the Date header
    gives the date."""
    entry = mbox_entry(note(4), None)
    assert entry.startswith(b"From MAILER-DAEMON Mon Sep 21 08:04:00 2026\n")


# --- .eml names -------------------------------------------------------------------------------


def test_an_eml_name_is_the_day_and_the_subject() -> None:
    """The day in the zone given, then the subject."""
    moment = datetime(2026, 1, 1, 23, 30, tzinfo=UTC)
    assert eml_name(moment, "Lunch on Friday?", UTC) == "2026-01-01 Lunch on Friday_.eml"
    ahead = timezone(timedelta(hours=2))
    assert eml_name(moment, "Lunch", ahead) == "2026-01-02 Lunch.eml"


def test_an_eml_name_is_safe_on_any_file_system() -> None:
    """No reserved character, control or format character, line break, or dot or space at the
    ends; runs of white space are one space; an empty subject is (no subject)."""
    moment = datetime(2026, 1, 1, tzinfo=UTC)
    subject = f' a/b\\c:d*e?f"g<h>i|j\x00k\x1bl{RLO}m{ZWSP}n\tline\r\nbreak. '
    name = eml_name(moment, subject, UTC)
    assert name == "2026-01-01 a_b_c_d_e_f_g_h_i_jklmn line break.eml"
    assert eml_name(moment, "  ...  ", UTC) == "2026-01-01 (no subject).eml"
    assert eml_name(moment, None, UTC) == "2026-01-01 (no subject).eml"
    assert eml_name(None, "x", UTC) == "undated x.eml"


def test_a_long_subject_is_cut_to_fit_every_disk() -> None:
    """Cut at a character, so the name with a number added fits in 200 bytes of UTF-8 and in 200
    UTF-16 units decomposed."""
    moment = datetime(2026, 1, 1, tzinfo=UTC)
    for subject in ("x" * 500, "é" * 500, "ǖ" * 500, "😀" * 500):
        name = eml_name(moment, subject, UTC)
        assert name.endswith(".eml")
        assert len(name.encode()) <= 200
        assert exchange._fits(name)


# --- Export -----------------------------------------------------------------------------------


def test_a_folders_vault_copies_are_chosen_oldest_first(
    server: FakeImapServer, cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """INBOX's seven messages, each once, oldest first; none missing once archived."""
    archived(server, cache, vault, vault_db)
    chosen = inbox_copies(cache, vault)
    assert chosen.missing == 0
    assert len(chosen.copies) == 7
    dates = [copy.internal_date for copy in chosen.copies]
    assert dates == sorted(dates)
    assert all(copy.file.startswith("work/INBOX/cur/") for copy in chosen.copies)


def test_mail_not_in_the_vault_is_counted_and_left_out(
    server: FakeImapServer, cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A message the vault holds no copy of is missing, never fetched."""
    sync(server, cache)
    archive(server, cache, vault, vault_db, select={"folder": "Archive"})
    chosen = inbox_copies(cache, vault)
    assert chosen == Chosen((), missing=7)


def test_a_views_mail_is_chosen(
    server: FakeImapServer, cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A saved view's query, across folders: the notes, in INBOX and Archive."""
    archived(server, cache, vault, vault_db)
    with attach_vault(cache, vault):
        keys = listed_keys(cache, Matching(parse_query("subject:note")))
        chosen = vault_copies(cache, keys)
    assert len(chosen.copies) == 4
    assert {copy.file.split("/")[1] for copy in chosen.copies} == {"INBOX", "Archive"}


def test_an_mbox_export_holds_each_message_after_its_from_line(
    server: FakeImapServer,
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    tmp_path: Path,
) -> None:
    """Oldest first, LF line ends, mboxrd-quoted, the From lines' dates the INTERNALDATEs."""
    archived(server, cache, vault, vault_db)
    chosen = inbox_copies(cache, vault)
    destination = tmp_path / "INBOX.mbox"
    result = export_mbox(vault, chosen, destination)
    assert (result.exported, result.missing, result.failed) == (7, 0, [])
    data = destination.read_bytes()
    assert b"\r\n" not in data
    spans = list(mbox_spans(io.BytesIO(data)))
    assert len(spans) == 7
    lines = [data[p : p + n].partition(b"\n")[0] for p, n in spans]
    dates = [from_line_date(line) for line in lines]
    assert [int(d.timestamp()) for d in dates if d] == [c.internal_date for c in chosen.copies]
    assert oct(destination.stat().st_mode & 0o777) == oct(0o600)
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".")] == []


def test_an_mbox_export_never_replaces_a_file(
    server: FakeImapServer,
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    tmp_path: Path,
) -> None:
    """A destination that is there, even a link to nothing, is refused, and left as it is."""
    archived(server, cache, vault, vault_db)
    chosen = inbox_copies(cache, vault)
    there = tmp_path / "there.mbox"
    there.write_bytes(b"mine")
    with pytest.raises(ExchangeError, match="never replaces"):
        export_mbox(vault, chosen, there)
    assert there.read_bytes() == b"mine"
    (tmp_path / "dangling.mbox").symlink_to(tmp_path / "nowhere")
    with pytest.raises(ExchangeError):
        export_mbox(vault, chosen, tmp_path / "dangling.mbox")


def test_a_cancelled_mbox_export_writes_nothing(
    server: FakeImapServer,
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    tmp_path: Path,
) -> None:
    """Stopped part way, it leaves no file, whole or partial."""
    archived(server, cache, vault, vault_db)
    chosen = inbox_copies(cache, vault)
    cancel = threading.Event()

    def stop(progress: exchange.ExportProgress) -> None:
        if progress.done == 2:
            cancel.set()

    result = export_mbox(vault, chosen, tmp_path / "x.mbox", progress=stop, cancel=cancel)
    assert result.cancelled
    assert list(tmp_path.glob("*x.mbox*")) == []


def test_a_vault_file_that_cant_be_read_is_named_and_left_out(
    server: FakeImapServer,
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    tmp_path: Path,
) -> None:
    """The rest are written."""
    archived(server, cache, vault, vault_db)
    chosen = inbox_copies(cache, vault)
    (vault.maildir / chosen.copies[0].file).unlink()
    result = export_mbox(vault, chosen, tmp_path / "x.mbox")
    assert result.exported == 6
    assert [file for file, _ in result.failed] == [chosen.copies[0].file]


def test_eml_copies_hold_the_vault_files_bytes_under_readable_names(
    server: FakeImapServer,
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    tmp_path: Path,
) -> None:
    """Byte for byte, CRLF and all; named by day and subject; the directory made."""
    archived(server, cache, vault, vault_db)
    chosen = inbox_copies(cache, vault)
    directory = tmp_path / "out"
    result = export_eml(vault, chosen, directory, tz=UTC)
    assert result.exported == 7
    names = sorted(path.name for path in directory.iterdir())
    assert "2026-09-22 Tricky 0.eml" in names
    assert "2026-09-21 Note 1.eml" in names
    originals = sorted((vault.maildir / copy.file).read_bytes() for copy in chosen.copies)
    assert sorted(path.read_bytes() for path in directory.iterdir()) == originals


def test_eml_copies_never_replace_a_file(
    server: FakeImapServer,
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    tmp_path: Path,
) -> None:
    """A name that is taken, by a file there or by another message, gets a number."""
    archived(server, cache, vault, vault_db)
    chosen = inbox_copies(cache, vault)
    directory = tmp_path / "out"
    directory.mkdir()
    (directory / "2026-09-22 Tricky 0.eml").write_bytes(b"mine")
    export_eml(vault, chosen, directory, tz=UTC)
    export_eml(vault, Chosen(chosen.copies[:1]), directory, tz=UTC)
    assert (directory / "2026-09-22 Tricky 0.eml").read_bytes() == b"mine"
    assert (directory / "2026-09-22 Tricky 0 (2).eml").is_file()
    assert len(list(directory.iterdir())) == 9


# --- Import -----------------------------------------------------------------------------------


def test_an_exported_mbox_imports_back_to_the_same_messages(
    server: FakeImapServer,
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    other: tuple[Vault, sqlite3.Connection],
    tmp_path: Path,
) -> None:
    """The acceptance test: each message comes back identical once line endings are normalized,
    with its INTERNALDATE from the From line (D18), into Local/Imported/<source>/."""
    archived(server, cache, vault, vault_db)
    chosen = inbox_copies(cache, vault)
    destination = tmp_path / "INBOX.mbox"
    export_mbox(vault, chosen, destination)
    second, second_db = other
    plan, result = imported(second, second_db, destination)
    assert (plan.source.name, plan.source.directory) == ("INBOX", "INBOX")
    assert (result.imported, result.already, result.failed, result.state) == (7, 0, 0, "done")
    originals = sorted(lf((vault.maildir / copy.file).read_bytes()) for copy in chosen.copies)
    assert sorted(imported_files(second, "INBOX")) == originals
    dates = sorted(
        row[0] for row in second_db.execute("SELECT internal_date FROM imported_messages")
    )
    assert dates == sorted(copy.internal_date for copy in chosen.copies)
    names = [path.name for path in (second.root / LOCAL / IMPORTED / "INBOX" / "cur").iterdir()]
    assert all(name.startswith("L") and name.endswith(":2,.eml") for name in names)
    assert not (second.root / MAILDIR).exists()


def test_reimporting_the_same_mbox_adds_nothing(
    server: FakeImapServer,
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    other: tuple[Vault, sqlite3.Connection],
    tmp_path: Path,
) -> None:
    """The second import finds every message there already: no file, no record."""
    archived(server, cache, vault, vault_db)
    destination = tmp_path / "INBOX.mbox"
    export_mbox(vault, inbox_copies(cache, vault), destination)
    second, second_db = other
    imported(second, second_db, destination)
    plan, result = imported(second, second_db, destination)
    assert not plan.resumed
    assert (result.imported, result.already, result.state) == (0, 7, "done")
    assert len(imported_files(second, "INBOX")) == 7
    assert second_db.execute("SELECT count(*) FROM imported_messages").fetchone() == (7,)


def mbox_of(count: int, path: Path) -> Path:
    """An MBOX of ``count`` distinct notes and tricky messages, two of them twice."""
    entries = [mbox_entry(tricky(n) if n % 2 else note(n), None) for n in range(count)]
    return write_mbox(path, *entries, entries[0], entries[1])


def stored(vault: Vault, vault_db: sqlite3.Connection, directory: str) -> tuple[int, int]:
    """How many files the source's Maildir holds, and how many records."""
    files = len(imported_files(vault, directory))
    return files, vault_db.execute("SELECT count(*) FROM imported_messages").fetchone()[0]


def test_an_import_killed_while_finding_messages_carries_on(
    vault: Vault, vault_db: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Killed between two journal batches, it carries on from the last message journaled, so no
    message is journaled twice, and every one is imported once."""
    monkeypatch.setattr(exchange, "JOURNAL_BATCH", 4)
    path = mbox_of(10, tmp_path / "big.mbox")

    def kill(progress: ImportProgress) -> None:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        start_import(vault, vault_db, path, Kind.MBOX, progress=kill)
    assert vault_db.execute("SELECT count(*) FROM import_items").fetchone() == (4,)
    plan = start_import(vault, vault_db, path, Kind.MBOX)
    assert plan.resumed
    assert (plan.pending, plan.total) == (12, 12)
    result = run_import(vault, vault_db, plan)
    assert (result.imported, result.already, result.state) == (10, 2, "done")
    assert stored(vault, vault_db, "big") == (10, 10)


def test_an_import_killed_between_batches_carries_on(
    vault: Vault, vault_db: sqlite3.Connection, tmp_path: Path
) -> None:
    """Killed after its first batch, it leaves the job active; run again, it imports the rest,
    and never a message twice."""
    path = mbox_of(10, tmp_path / "big.mbox")
    plan = start_import(vault, vault_db, path, Kind.MBOX)

    def kill(progress: ImportProgress) -> None:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        run_import(vault, vault_db, plan, progress=kill, batch_size=3)
    assert stored(vault, vault_db, "big") == (3, 3)
    assert vault_db.execute("SELECT state FROM imports").fetchone() == ("active",)
    again = start_import(vault, vault_db, path, Kind.MBOX)
    assert (again.id, again.resumed, again.pending) == (plan.id, True, 9)
    result = run_import(vault, vault_db, again)
    assert (result.imported, result.already, result.state) == (7, 2, "done")
    assert stored(vault, vault_db, "big") == (10, 10)


def test_an_import_killed_before_recording_its_files_records_them_once(
    vault: Vault, vault_db: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Killed after a batch's files are in cur/ but before their records commit, the next run
    finds each file under its name and records it: no second file."""
    path = mbox_of(6, tmp_path / "big.mbox")
    plan = start_import(vault, vault_db, path, Kind.MBOX)

    def kill(*args: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(exchange._ImportRun, "_record", kill)
        with pytest.raises(KeyboardInterrupt):
            run_import(vault, vault_db, plan)
    assert stored(vault, vault_db, "big") == (6, 0)
    result = run_import(vault, vault_db, start_import(vault, vault_db, path, Kind.MBOX))
    assert (result.imported, result.already, result.state) == (6, 2, "done")
    assert result.bytes == 0  # Its files were there already.
    assert stored(vault, vault_db, "big") == (6, 6)


#: A process that imports an MBOX into a vault, 50 messages a batch, and kills itself with
#: SIGKILL in the batch its third argument numbers, once that batch's files are in cur/ and
#: before their records commit: no handler, finally or rollback of its own runs.
KILLED_IMPORT = """\
import os, signal, sys
from contextlib import closing
from pathlib import Path
from mail_archive.core import exchange
from mail_archive.core.vault import open_vault

vault = open_vault(Path(sys.argv[1]))
batches = []
record = exchange._ImportRun._record

def killing(self, *args):
    batches.append(None)
    if len(batches) == int(sys.argv[3]):
        os.kill(os.getpid(), signal.SIGKILL)
    record(self, *args)

exchange._ImportRun._record = killing
with closing(vault.open_db()) as vault_db:
    plan = exchange.start_import(vault, vault_db, Path(sys.argv[2]), exchange.Kind.MBOX)
    exchange.run_import(vault, vault_db, plan, batch_size=50)
"""


def test_a_large_import_killed_outright_finishes_without_duplicates(
    vault: Vault, vault_db: sqlite3.Connection, tmp_path: Path
) -> None:
    """The acceptance test: a 1,000-message import killed with SIGKILL in its fifth batch, with
    that batch's files in cur/ but not recorded, finishes when run again, each message once."""
    path = mbox_of(1_000, tmp_path / "large.mbox")
    killed = subprocess.run(  # noqa: S603 - this interpreter, on a fixed script
        [sys.executable, "-c", KILLED_IMPORT, str(vault.root), str(path), "5"],
        check=False,
        capture_output=True,
        timeout=120,
    )
    assert killed.returncode == -signal.SIGKILL, killed.stderr.decode(errors="replace")
    assert stored(vault, vault_db, "large") == (250, 200)
    plan = start_import(vault, vault_db, path, Kind.MBOX)
    assert (plan.resumed, plan.total) == (True, 1_002)
    result = run_import(vault, vault_db, plan)
    assert (result.imported, result.already, result.failed, result.state) == (800, 2, 0, "done")
    assert stored(vault, vault_db, "large") == (1_000, 1_000)
    shas = [row[0] for row in vault_db.execute("SELECT sha256 FROM imported_messages")]
    assert len(set(shas)) == 1_000
    states = dict(vault_db.execute("SELECT state, count(*) FROM import_items GROUP BY state"))
    assert states == {"done": 1_002}


def test_a_file_a_killed_import_left_in_tmp_is_removed(
    vault: Vault, vault_db: sqlite3.Connection, tmp_path: Path
) -> None:
    """What never reached cur/ is still in the source, so the next run removes it."""
    path = mbox_of(2, tmp_path / "big.mbox")
    plan = start_import(vault, vault_db, path, Kind.MBOX)
    tmp = vault.root / LOCAL / IMPORTED / "big" / "tmp"
    tmp.mkdir(parents=True)
    (tmp / "0123456789abcdef-L0123456789abcdef:2,.eml").write_bytes(b"half")
    result = run_import(vault, vault_db, plan)
    assert result.temporary_removed == 1
    assert list(tmp.iterdir()) == []


def test_an_mbox_changed_since_is_a_new_import(
    vault: Vault, vault_db: sqlite3.Connection, tmp_path: Path
) -> None:
    """Its active job is cancelled, as its positions may no longer hold; the new one imports
    the file as it is now, adding only what is new."""
    path = mbox_of(4, tmp_path / "big.mbox")
    first = start_import(vault, vault_db, path, Kind.MBOX)
    with path.open("ab") as file:
        file.write(mbox_entry(note(40), None))
    again = start_import(vault, vault_db, path, Kind.MBOX)
    assert (again.resumed, again.cancelled) == (False, (first.id,))
    states = dict(vault_db.execute("SELECT id, state FROM imports"))
    assert states == {first.id: "cancelled", again.id: "active"}
    result = run_import(vault, vault_db, again)
    assert (result.imported, result.already) == (5, 2)


def test_an_imports_date_falls_back_to_the_date_header_then_the_files_time(
    vault: Vault, vault_db: sqlite3.Connection, tmp_path: Path
) -> None:
    """D18: the From line's date, else the Date header's, else the MBOX's modification time."""
    undated = crlf("Subject: undated\nMessage-ID: <u@example.com>\n\nbody\n")
    path = write_mbox(
        tmp_path / "dates.mbox",
        b"From a Mon Jan  1 10:00:00 2024\n" + lf(note(1)) + b"\n",
        b"From a\n" + lf(note(2)) + b"\n",
        b"From a\n" + lf(undated) + b"\n",
    )
    os.utime(path, (1_700_000_000, 1_700_000_000))
    imported(vault, vault_db, path)
    dates = dict(vault_db.execute("SELECT message_id, internal_date FROM imported_messages"))
    assert dates == {
        "<note-1@example.com>": int(datetime(2024, 1, 1, 10, tzinfo=UTC).timestamp()),
        "<note-2@example.com>": int(datetime(2026, 9, 21, 8, 2, tzinfo=UTC).timestamp()),
        "<u@example.com>": 1_700_000_000,
    }


def test_mboxo_is_read_when_asked(
    vault: Vault, vault_db: sqlite3.Connection, tmp_path: Path
) -> None:
    """An mboxo file's >From lines lose their >, but >>From keeps both."""
    path = write_mbox(tmp_path / "o.mbox", b"From a\nSubject: o\n\n>From x\n>>From y\n\n")
    imported(vault, vault_db, path, quoting=Quoting.MBOXO)
    assert imported_files(vault, "o") == [b"Subject: o\n\nFrom x\n>>From y\n"]


def test_an_empty_message_is_skipped(
    vault: Vault, vault_db: sqlite3.Connection, tmp_path: Path
) -> None:
    """Named among the problems, and not written."""
    path = write_mbox(tmp_path / "e.mbox", b"From a\n\nFrom b\n" + lf(note(1)) + b"\n")
    _, result = imported(vault, vault_db, path)
    assert (result.imported, result.skipped) == (1, 1)
    assert result.problems == [("the message at byte 0", "it's empty")]


def test_what_isnt_an_mbox_is_refused_before_anything_is_recorded(
    vault: Vault, vault_db: sqlite3.Connection, tmp_path: Path
) -> None:
    """A file that doesn't start with a From line, a directory, or nothing at all."""
    (tmp_path / "x.mbox").write_bytes(b"Subject: x\n\nbody\n")
    with pytest.raises(ExchangeError, match="From line"):
        start_import(vault, vault_db, tmp_path / "x.mbox", Kind.MBOX)
    with pytest.raises(ExchangeError, match="isn't a file"):
        start_import(vault, vault_db, tmp_path, Kind.MBOX)
    with pytest.raises(ExchangeError, match="isn't there"):
        start_import(vault, vault_db, tmp_path / "nothing.mbox", Kind.MBOX)
    assert vault_db.execute("SELECT count(*) FROM imports").fetchone() == (0,)


def test_a_source_in_the_vault_or_holding_it_is_refused(
    vault: Vault, vault_db: sqlite3.Connection, tmp_path: Path
) -> None:
    """The vault's own files are never imported into it."""
    with pytest.raises(ExchangeError, match="inside the vault"):
        start_import(vault, vault_db, vault.root, Kind.EML)
    with pytest.raises(ExchangeError, match="holds the vault"):
        start_import(vault, vault_db, tmp_path, Kind.EML)


def test_a_directory_of_eml_files_is_imported(
    vault: Vault, vault_db: sqlite3.Connection, tmp_path: Path
) -> None:
    """Its .eml files at any depth, in order, byte for byte; hidden files, other files and links
    left out; dated by the Date header, else the file's time. Again, it adds nothing, but a file
    added since."""
    emails = tmp_path / "source" / "emails"
    (emails / "2026" / "09").mkdir(parents=True)
    (emails / ".hidden").mkdir()
    (emails / "2026" / "09" / "a.eml").write_bytes(note(1))
    (emails / "2026" / "b.EML").write_bytes(tricky(2))
    (emails / "c.eml").write_bytes(crlf("Subject: undated\n\nbody\n"))
    os.utime(emails / "c.eml", (1_600_000_000, 1_600_000_000))
    (emails / "notes.txt").write_bytes(note(3))
    (emails / ".hidden" / "d.eml").write_bytes(note(4))
    (emails / "link.eml").symlink_to(emails / "c.eml")
    assert list(eml_files(emails)) == ["2026/09/a.eml", "2026/b.EML", "c.eml"]
    plan, result = imported(vault, vault_db, emails, Kind.EML, name="gmail-archiver")
    assert plan.source.directory == "gmail-archiver"
    assert (result.imported, result.state) == (3, "done")
    files = imported_files(vault, "gmail-archiver")
    assert sorted(files) == sorted([note(1), tricky(2), crlf("Subject: undated\n\nbody\n")])
    dates = sorted(
        row[0] for row in vault_db.execute("SELECT internal_date FROM imported_messages")
    )
    assert dates[0] == 1_600_000_000
    (emails / "e.eml").write_bytes(note(5))
    _, again = imported(vault, vault_db, emails, Kind.EML, name="gmail-archiver")
    assert (again.imported, again.already) == (1, 3)


def test_sources_whose_directories_a_disk_would_fold_together_are_one(
    vault: Vault, vault_db: sqlite3.Connection, tmp_path: Path
) -> None:
    """Takeout and takeout are one source, named as it was first; a name is encoded as D2 says."""
    path = write_mbox(tmp_path / "x.mbox", b"From a\n" + lf(note(1)) + b"\n")
    first, _ = imported(vault, vault_db, path, name="Takeout")
    second, result = imported(vault, vault_db, path, name="takeout")
    assert second.source == first.source
    assert result.already == 1
    odd, _ = imported(vault, vault_db, path, name=".a/b:c")
    assert odd.source.directory == "%2Ea%2Fb%3Ac"
    with pytest.raises(ExchangeError, match="empty"):
        start_import(vault, vault_db, path, Kind.MBOX, name="  ")


def test_a_sources_name_comes_from_its_path() -> None:
    """An MBOX's name less .mbox, a directory's own."""
    assert default_name(Path("Takeout/Mail/All mail Including Spam and Trash.mbox")) == (
        "All mail Including Spam and Trash"
    )
    assert default_name(Path("archive/emails")) == "emails"
    assert default_name(Path(".mbox")) == ".mbox"
    assert default_name(Path("/")) == "imported"


def test_imported_mail_is_no_accounts(
    vault: Vault, vault_db: sqlite3.Connection, tmp_path: Path
) -> None:
    """Nothing an import records names an account, so the config file needn't list one (D7)."""
    from mail_archive.core.vault import archived_accounts

    path = write_mbox(tmp_path / "x.mbox", b"From a\n" + lf(note(1)) + b"\n")
    imported(vault, vault_db, path)
    assert archived_accounts(vault.root) == frozenset()


def test_an_export_of_a_copy_without_a_date_takes_its_date_header(
    server: FakeImapServer,
    cache: sqlite3.Connection,
    vault: Vault,
    vault_db: sqlite3.Connection,
    tmp_path: Path,
) -> None:
    """A copy whose INTERNALDATE isn't known, as one rebuild-index made, is named and dated by
    its Date header."""
    archived(server, cache, vault, vault_db)
    copy = inbox_copies(cache, vault).copies[0]
    chosen = Chosen((Copy(copy.file, None),))
    export_eml(vault, chosen, tmp_path / "out", tz=UTC)
    data = (vault.maildir / copy.file).read_bytes()
    subject = data.split(b"Subject: ")[1].split(b"\r\n")[0].decode()
    assert [path.name for path in (tmp_path / "out").iterdir()][0].endswith(f"{subject}.eml")
