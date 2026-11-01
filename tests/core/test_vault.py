"""The vault: D2's names and directories, the marker, the writer, doctor and rebuild-index.

The naming and path rules are pure functions, tested with exhaustive tables. Everything that
writes is tested on the real disk under tmp_path: case-insensitive APFS on a Mac, and a
case-sensitive file system in CI, so the case rules are tested both ways.
"""

import errno
import fcntl
import itertools
import json
import os
import sqlite3
import unicodedata
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from mail_archive.core import vault as vault_module
from mail_archive.core.db import CACHE, connect
from mail_archive.core.vault import (
    DB_FILE,
    FORMAT,
    MAILDIR,
    MAILDIR_FLAGS,
    MARKER,
    FolderWriter,
    RetiredAccount,
    Vault,
    VaultBusy,
    VaultError,
    VerificationError,
    WriteConflict,
    archived_accounts,
    decode_segment,
    doctor,
    encode_segment,
    flag_letters,
    fold_key,
    folder_segments,
    local_file_name,
    message_file_name,
    message_id_of,
    open_vault,
    parse_file_name,
    rebuild_index,
    resume_account,
    retire_account,
    retired_accounts,
    vault_folder,
    vault_lock,
)
from mail_archive.demo.fake_server import FakeImapServer
from tests.archiving import ACCOUNT, archive, bases, sync, vault_files
from tests.messages import INVOICE, NEWSLETTER, PLAIN, note

SHA = "0123456789abcdef" * 4
ESC = chr(0x1B)
RLO = chr(0x202E)
LRI = chr(0x2066)
LINE_SEPARATOR = chr(0x2028)
SURROGATE = chr(0xD800)


@pytest.fixture
def vault(tmp_path: Path) -> Vault:
    """A new, empty vault.

    Returns:
        The vault.
    """
    return open_vault(tmp_path / "vault", create=True)


@pytest.fixture
def vault_db(vault: Vault) -> Iterator[sqlite3.Connection]:
    """The vault's vault.db.

    Yields:
        Its connection.
    """
    connection = vault.open_db()
    yield connection
    connection.close()


@pytest.fixture
def cache(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    """An empty header cache.

    Yields:
        Its connection.
    """
    connection = connect(tmp_path / "cache.db", CACHE)
    yield connection
    connection.close()


# --- File names -------------------------------------------------------------------------------

_IMAP = dict(MAILDIR_FLAGS)


@pytest.mark.parametrize(
    "letters",
    ["".join(chosen) for size in range(7) for chosen in itertools.combinations("DFPRST", size)],
)
def test_flags_become_dfprst_letters_in_order_whatever_order_they_come_in(letters: str) -> None:
    """Every set of the six flags gives its letters in D F P R S T order, each once (D2)."""
    flags = [_IMAP[letter] for letter in letters]
    assert flag_letters(flags) == letters
    assert flag_letters(reversed(flags)) == letters
    assert flag_letters(flags + flags) == letters  # Each letter at most once.


@pytest.mark.parametrize(
    ("flags", "letters"),
    [
        ({"\\SEEN", "\\answered"}, "RS"),  # IMAP flags ignore case.
        ({"$forwarded"}, "P"),  # So does the keyword.
        ({"\\Seen", "$Junk", "Receipts", "\\Recent", "$Archived"}, "S"),  # No letter, no place.
        (set(), ""),
    ],
)
def test_only_maildir_flags_reach_the_name(flags: set[str], letters: str) -> None:
    """Flags without a Maildir letter stay out of the name: local state lives in vault.db."""
    assert flag_letters(flags) == letters


def test_message_file_names_follow_d2() -> None:
    """``<uidvalidity>-<uid>:2,<FLAGS>.eml``, with ``:`` as the separator."""
    assert message_file_name(1700000001, 42, {"\\Seen", "\\Flagged"}) == "1700000001-42:2,FS.eml"
    assert message_file_name(1, 1, ()) == "1-1:2,.eml"
    assert message_file_name(2**63 - 1, 2**63 - 1, {"\\Draft"}).startswith("9223372036854775807-")


@pytest.mark.parametrize(("uidvalidity", "uid"), [(0, 1), (1, 0), (-1, 1), (1, 2**63)])
def test_a_name_needs_a_positive_uidvalidity_and_uid(uidvalidity: int, uid: int) -> None:
    """Zero, negative and oversized numbers can't name a file."""
    with pytest.raises(ValueError, match="positive"):
        message_file_name(uidvalidity, uid, ())


def test_local_file_names_take_the_first_16_hex_digits_of_the_sha256() -> None:
    """Mail without a server UID is named ``L<hash>:2,<FLAGS>.eml`` (D2)."""
    assert local_file_name(SHA, {"\\Seen"}) == "L0123456789abcdef:2,S.eml"
    for bad in ("0123", SHA.upper(), SHA + "0", "g" * 64):
        with pytest.raises(ValueError, match="sha256"):
            local_file_name(bad, ())


@pytest.mark.parametrize(
    ("name", "uidvalidity", "uid", "local", "letters"),
    [
        ("1700000001-42:2,FS.eml", 1700000001, 42, None, "FS"),
        ("1700000001-42;2,FS.eml", 1700000001, 42, None, "FS"),  # What Windows would need.
        ("1-1:2,.eml", 1, 1, None, ""),
        ("1-1;2,.eml", 1, 1, None, ""),
        ("9-9:2,DFPRST.eml", 9, 9, None, "DFPRST"),
        ("L0123456789abcdef:2,S.eml", None, None, "0123456789abcdef", "S"),
        ("L0123456789abcdef;2,.eml", None, None, "0123456789abcdef", ""),
        ("5-6:2,Sa.eml", 5, 6, None, "Sa"),  # A Maildir keyword letter is read, not mapped.
    ],
)
def test_file_names_read_back_with_either_separator(
    name: str, uidvalidity: int | None, uid: int | None, local: str | None, letters: str
) -> None:
    """Readers accept ``;`` as well as ``:`` before ``2,`` (D2)."""
    parsed = parse_file_name(name)
    assert parsed is not None
    assert (parsed.uidvalidity, parsed.uid, parsed.local_hash, parsed.letters) == (
        uidvalidity,
        uid,
        local,
        letters,
    )


@pytest.mark.parametrize(
    "name",
    [
        "1-1:2,S",  # No .eml.
        "1-1.eml",  # No info part.
        "1-1:1,S.eml",  # An experimental info part, not 2,.
        "1-1:2,S.EML",
        "0-1:2,.eml",
        "1-0:2,.eml",
        "01-1:2,.eml",  # We never write leading zeros.
        "1-01:2,.eml",
        "1-1::2,.eml",
        "1-1:2,S1.eml",
        "1-1:2,S.eml.tmp",
        ".1-1:2,.eml",
        "x1-1:2,.eml",
        "L0123:2,.eml",  # Too short a hash.
        "L0123456789ABCDEF:2,.eml",  # Hex is written lowercase.
        "L0123456789abcdef0:2,.eml",
        f"1-{2**63}:2,.eml",  # Too large for vault.db.
        "",
        ".DS_Store",
    ],
)
def test_anything_else_is_not_a_vault_file_name(name: str) -> None:
    """Only names this module writes, with either separator, are vault file names."""
    assert parse_file_name(name) is None


@pytest.mark.parametrize("letters", ["", "S", "DFPRST", "RT"])
def test_a_name_round_trips_its_flags(letters: str) -> None:
    """The flags a name was built from are the flags it reads back as."""
    flags = {_IMAP[letter] for letter in letters}
    parsed = parse_file_name(message_file_name(7, 9, flags))
    assert parsed is not None
    assert parsed.flags == flags
    assert parsed.base == "7-9"


# --- Folder directories -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "delimiter", "segments"),
    [
        ("INBOX", "/", ("INBOX",)),
        ("A/B/C", "/", ("A", "B", "C")),
        ("Clients.Harbor Lane", ".", ("Clients", "Harbor Lane")),
        ("a/b", ".", ("a/b",)),  # Only the server's delimiter makes levels.
        ("a.b", "/", ("a.b",)),
        ("a/b.c", None, ("a/b.c",)),  # A flat namespace.
    ],
)
def test_the_hierarchy_delimiter_makes_levels(
    name: str, delimiter: str | None, segments: tuple[str, ...]
) -> None:
    """The delimiter becomes nested directories (D2)."""
    assert folder_segments(name, delimiter) == segments


@pytest.mark.parametrize(("name", "delimiter"), [("A//B", "/"), ("A/", "/"), ("", "/"), ("", None)])
def test_an_empty_level_cant_be_a_directory(name: str, delimiter: str | None) -> None:
    """A level with no name has no directory name, so it is refused rather than guessed."""
    with pytest.raises(ValueError, match="empty level"):
        folder_segments(name, delimiter)


PLAIN_FORMS = [
    ("INBOX", "INBOX"),
    ("Archive 2024", "Archive 2024"),
    ("A:B", "A%3AB"),
    ("100%", "100%25"),
    ("back\\slash", "back%5Cslash"),
    ("star*", "star%2A"),
    ("why?", "why%3F"),
    ('say "hi"', "say %22hi%22"),
    ("<tag>", "%3Ctag%3E"),
    ("a|b", "a%7Cb"),
    ("a/b", "a%2Fb"),  # A level can't hold "/" on disk.
    (".", "%2E"),
    ("..", "%2E."),
    (".hidden", "%2Ehidden"),
    ("a.b", "a.b"),  # Only a leading dot.
    ("cur", "%63ur"),
    ("Cur", "%43ur"),
    ("CUR", "%43UR"),
    ("new", "%6Eew"),
    ("NeW", "%4EeW"),
    ("tmp", "%74mp"),
    ("cur2", "cur2"),
    ("current", "current"),
    ("Café", "Café"),  # Letters outside ASCII stay as they are.
    ("日本", "日本"),
    ("tab\there", "tab%09here"),
    ("nul\x00", "nul%00"),
    (f"{ESC}[2J", "%1B[2J"),
    ("del\x7f", "del%7F"),
    ("nel\x85", "nel%C2%85"),
    (f"bill{RLO}fdp.exe", "bill%E2%80%AEfdp.exe"),
    (f"{LRI}x", "%E2%81%A6x"),
    (f"a{LINE_SEPARATOR}b", "a%E2%80%A8b"),
    (f"bad{SURROGATE}", "bad%ED%A0%80"),
]


@pytest.mark.parametrize(("segment", "encoded"), PLAIN_FORMS)
def test_each_level_is_percent_encoded_as_d2_says(segment: str, encoded: str) -> None:
    """D2's characters, ``/``, controls and the characters safe_text() drops are encoded."""
    assert encode_segment(segment) == encoded
    assert decode_segment(encoded) == segment


@pytest.mark.parametrize(
    ("segment", "encoded"),
    [
        ("Work", "%57%6F%72%6B"),
        ("work", "%77%6F%72%6B"),
        ("2024", "2024"),
        ("Café", "%43%61%66%C3%A9"),
        ("a b-c.d", "%61 %62-%63.%64"),
        (".x", "%2E%78"),
        ("cur", "%63%75%72"),
        ("A:B", "%41%3A%42"),
    ],
)
def test_the_distinct_form_encodes_every_letter(segment: str, encoded: str) -> None:
    """The form for a case collision leaves no letter for a disk to fold."""
    assert encode_segment(segment, distinct=True) == encoded
    assert decode_segment(encoded) == segment


ROUND_TRIPS = (
    [segment for segment, _ in PLAIN_FORMS]
    + [chr(code) for code in range(1, 0x250)]
    + ["Projects", "a b", "%41", "%%", "x%2", "e" + chr(0x301), "ß", "İstanbul", chr(0x1F4EC)]
)


@pytest.mark.parametrize("segment", ROUND_TRIPS)
def test_every_level_round_trips_in_both_forms(segment: str) -> None:
    """Both forms decode to the level's name, and neither can be a Maildir directory."""
    for distinct in (False, True):
        encoded = encode_segment(segment, distinct=distinct)
        assert decode_segment(encoded) == segment
        assert encoded.casefold() not in {"cur", "new", "tmp"}
        assert not encoded.startswith(".")
        assert "/" not in encoded and "\x00" not in encoded


@pytest.mark.parametrize(
    "component",
    ["", "%", "%4", "%ZZ", "100%", "%2e", ".hidden", "cur", "a:b", "%C3", "%41%42%x", "x%2"],
)
def test_names_the_vault_never_makes_dont_decode(component: str) -> None:
    """A directory isn't taken for a folder unless the vault could have made it."""
    with pytest.raises(ValueError, match="isn't a folder directory"):
        decode_segment(component)


def test_fold_key_folds_case_and_unicode_normalization() -> None:
    """Names a case- and normalization-insensitive disk takes for one fold alike."""
    composed = unicodedata.normalize("NFC", "Café")
    decomposed = unicodedata.normalize("NFD", "Café")
    assert composed != decomposed
    assert fold_key(composed) == fold_key(decomposed) == fold_key("CAFÉ")
    assert fold_key("Work") == fold_key("WORK") == fold_key("work")
    assert fold_key("ß") == fold_key("SS")
    assert fold_key("Work") != fold_key("%57%6F%72%6B")


def _folder_dirs(vault: Vault, vault_db: sqlite3.Connection, account: str) -> list[Path]:
    """List the folder directories vault.db records for an account."""
    return [
        vault.maildir / account / path
        for (path,) in vault_db.execute("SELECT path FROM folders WHERE account = ?", (account,))
    ]


@pytest.mark.parametrize(
    ("delimiter", "names"),
    [
        (
            "/",
            [
                "INBOX",
                "A:B",
                "a.b",
                ".",
                "..",
                "../escape",
                "Sent/..",
                "cur",
                "Cur",
                "CUR",
                "Archive/cur",
                "Archive/new/tmp",
                "Café",
                unicodedata.normalize("NFD", "Café"),
                "日本/東京",
                "Work",
                "work",
                "WORK",
                "work/Projects",
                "Work/Projects",
                "Inbox",
            ],
        ),
        (
            ".",
            [
                "INBOX",
                "INBOX.Sent",
                "a/b",
                "a/b.c",
                "x:y",
                "Cur",
                "cur",
                "Ünïcödé.ß",
                "ß",
                "SS",
                "ss",
            ],
        ),
    ],
)
def test_each_folder_gets_its_own_directory_and_round_trips(
    vault: Vault, vault_db: sqlite3.Connection, delimiter: str, names: list[str]
) -> None:
    """Names with /, ., .. or :, cur and Cur, non-ASCII names and case siblings never meet.

    Each folder's directory is inside the account's, decodes back to its name, and keeps its
    files apart from every other folder's on this disk, whether it ignores case or not.
    """
    places = {name: vault_folder(vault_db, vault, ACCOUNT, name, delimiter) for name in names}
    account_dir = vault.maildir / ACCOUNT
    keys = [fold_key(place.path) for place in places.values()]
    assert len(set(keys)) == len(names), "two folders would share a directory"
    for name, place in places.items():
        segments = tuple(decode_segment(part) for part in place.path.split("/"))
        assert delimiter.join(segments) == name
        directory = vault.folder_directory(place)
        assert directory.resolve().is_relative_to(account_dir.resolve())
        writer = FolderWriter(vault, place)
        written = writer.write(message_file_name(1, 1, ()), name.encode(), _sha(name.encode()))
        writer.sync()
        writer.verify(written)
    for name, place in places.items():
        files = list((vault.folder_directory(place) / "cur").iterdir())
        assert [path.read_bytes() for path in files] == [name.encode()]
    again = {name: vault_folder(vault_db, vault, ACCOUNT, name, delimiter) for name in names}
    assert again == places  # A mapping, once chosen, never changes.


def _sha(data: bytes) -> str:
    """Hash some bytes."""
    import hashlib

    return hashlib.sha256(data).hexdigest()


def test_case_siblings_are_recorded_in_vault_db(vault: Vault, vault_db: sqlite3.Connection) -> None:
    """The first of two folders that differ by case gets the plain form; vault.db says so."""
    vault_folder(vault_db, vault, ACCOUNT, "Work", "/")
    vault_folder(vault_db, vault, ACCOUNT, "work", "/")
    vault_folder(vault_db, vault, ACCOUNT, "work/Sub", "/")
    rows = vault_db.execute("SELECT segments, name, path FROM folders ORDER BY id").fetchall()
    assert rows == [
        ('["Work"]', "Work", "Work"),
        ('["work"]', "work", "%77%6F%72%6B"),
        ('["work","Sub"]', "work/Sub", "%77%6F%72%6B/Sub"),
    ]


def test_a_directory_vault_db_doesnt_know_still_counts(
    vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A sibling directory on disk with another case is another folder's; the same name, ours."""
    (vault.maildir / ACCOUNT / "work" / "cur").mkdir(parents=True)
    assert vault_folder(vault_db, vault, ACCOUNT, "Work", "/").path == "%57%6F%72%6B"
    assert vault_folder(vault_db, vault, ACCOUNT, "work", "/").path == "work"


def test_vault_folder_takes_only_account_ids(vault: Vault, vault_db: sqlite3.Connection) -> None:
    """An account id names a directory, so anything else could escape Maildir/."""
    for bad in ("../x", "Work", ""):
        with pytest.raises(ValueError, match="account id"):
            vault_folder(vault_db, vault, bad, "INBOX", "/")


# --- The vault itself -------------------------------------------------------------------------


def test_a_new_vault_gets_a_marker_and_a_private_directory(tmp_path: Path) -> None:
    """The marker holds the format and the vault's id; only the user can open the directory."""
    vault = open_vault(tmp_path / "vault", create=True)
    assert (tmp_path / "vault").stat().st_mode & 0o777 == 0o700
    text = (tmp_path / "vault" / MARKER).read_text()
    assert f"format = {FORMAT}" in text
    assert f'id = "{vault.id}"' in text
    assert len(vault.id) == 32
    assert open_vault(tmp_path / "vault").id == vault.id


def test_opening_a_missing_vault_without_create_makes_nothing(tmp_path: Path) -> None:
    """doctor and rebuild-index never make a vault."""
    with pytest.raises(VaultError, match="no vault"):
        open_vault(tmp_path / "vault")
    assert not (tmp_path / "vault").exists()


def test_a_vault_whose_parent_is_missing_is_never_made(tmp_path: Path) -> None:
    """A vault on a drive that isn't connected isn't quietly made on the internal disk."""
    with pytest.raises(VaultError, match="connect it"):
        open_vault(tmp_path / "Volumes" / "Backup" / "MailArchive", create=True)
    assert not (tmp_path / "Volumes").exists()


def test_a_directory_with_other_files_is_never_taken_for_a_vault(tmp_path: Path) -> None:
    """Pointing the vault at a full directory is refused, and nothing is written there."""
    (tmp_path / "Documents").mkdir()
    (tmp_path / "Documents" / "notes.txt").write_text("mine")
    with pytest.raises(VaultError, match="isn't empty"):
        open_vault(tmp_path / "Documents", create=True)
    assert sorted(path.name for path in (tmp_path / "Documents").iterdir()) == ["notes.txt"]


def test_an_empty_directory_with_finders_file_becomes_a_vault(tmp_path: Path) -> None:
    """A directory made in Finder holds .DS_Store; it is still empty enough."""
    (tmp_path / "vault").mkdir()
    (tmp_path / "vault" / ".DS_Store").write_bytes(b"\x00")
    open_vault(tmp_path / "vault", create=True)
    assert (tmp_path / "vault" / MARKER).exists()


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ('format = 2\nid = "0123456789abcdef0123456789abcdef"\n', "newer than this"),
        ('format = 1\nid = "../../etc"\n', "isn't a mail-archive vault marker"),
        ("format = true\n", "isn't a mail-archive vault marker"),
        ("not toml [", "can't be read"),
    ],
)
def test_a_marker_from_elsewhere_or_a_newer_version_is_refused(
    tmp_path: Path, text: str, problem: str
) -> None:
    """A vault in a newer format, or a marker that isn't one, is never written to."""
    (tmp_path / "vault").mkdir()
    (tmp_path / "vault" / MARKER).write_text(text)
    with pytest.raises(VaultError, match=problem):
        open_vault(tmp_path / "vault", create=True)


def test_a_file_where_the_vault_should_be_is_refused(tmp_path: Path) -> None:
    """The vault's location must be a directory."""
    (tmp_path / "vault").write_text("x")
    with pytest.raises(VaultError, match="isn't a directory"):
        open_vault(tmp_path / "vault", create=True)


def test_a_vault_that_lost_vault_db_must_be_rebuilt_first(vault: Vault) -> None:
    """Mail without its records is only opened to rebuild them, never written to as new."""
    (vault.maildir / ACCOUNT / "INBOX" / "cur").mkdir(parents=True)
    with pytest.raises(VaultError, match="rebuild-index"):
        open_vault(vault.root, create=True)
    assert open_vault(vault.root, rebuilding=True) == vault
    assert not vault.db_path.exists()


def test_the_vault_db_keeps_custody_records_safely(vault_db: sqlite3.Connection) -> None:
    """A rollback journal, so a vault on an external drive stays safe, and full syncs (D8)."""
    assert vault_db.execute("PRAGMA journal_mode").fetchone() == ("delete",)
    assert vault_db.execute("PRAGMA synchronous").fetchone() == (2,)  # FULL
    assert vault_db.execute("PRAGMA fullfsync").fetchone() == (1,)


def test_the_vault_lock_keeps_two_commands_apart(tmp_path: Path, vault: Vault) -> None:
    """While one command holds the vault, another fails at once."""
    with vault_lock(tmp_path / "locks", vault):
        with pytest.raises(VaultBusy, match="another mail-archive command"):
            with vault_lock(tmp_path / "locks", vault):
                pass
    with vault_lock(tmp_path / "locks", vault):
        pass
    assert (tmp_path / "locks" / f"vault-{vault.id}.lock").stat().st_mode & 0o777 == 0o600


def test_archived_accounts_reads_vault_db_without_making_it(
    tmp_path: Path, vault: Vault, vault_db: sqlite3.Connection, cache: sqlite3.Connection
) -> None:
    """The config check reads which accounts the vault holds, and makes nothing."""
    assert archived_accounts(tmp_path / "nowhere") == frozenset()
    assert not (tmp_path / "nowhere").exists()
    assert archived_accounts(vault.root) == frozenset()
    server = FakeImapServer()
    server.add_message("INBOX", PLAIN)
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    assert archived_accounts(vault.root) == {ACCOUNT}


def test_retired_accounts_are_recorded_until_they_resume(
    vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """vault.db keeps a retired id with the server and user its mail came from (D7)."""
    assert retired_accounts(vault.root) == {}
    when = datetime(2026, 10, 31, 12, 0, tzinfo=UTC)

    retired = retire_account(
        vault.root, ACCOUNT, host="mail.work.example", username="jade", clock=lambda: when
    )

    assert retired == RetiredAccount(ACCOUNT, "mail.work.example", "jade", int(when.timestamp()))
    assert retired_accounts(vault.root) == {ACCOUNT: retired}
    later = when + timedelta(days=1)
    again = retire_account(
        vault.root, ACCOUNT, host="mail.work.example", username="jade", clock=lambda: later
    )
    assert retired_accounts(vault.root) == {ACCOUNT: again}  # Once, as of the latest time.
    assert resume_account(vault.root, ACCOUNT) is True
    assert retired_accounts(vault.root) == {}
    assert resume_account(vault.root, ACCOUNT) is False


def test_retiring_an_account_never_makes_a_vault_db(tmp_path: Path) -> None:
    """Only a vault that holds mail has an account to retire."""
    with pytest.raises(VaultError, match="no vault.db"):
        retire_account(tmp_path / "vault", ACCOUNT, host="h", username="u")
    assert resume_account(tmp_path / "vault", ACCOUNT) is False
    assert retired_accounts(tmp_path / "vault") == {}
    assert not (tmp_path / "vault").exists()


def test_archived_accounts_can_insist_on_knowing(tmp_path: Path, vault: Vault) -> None:
    """Asked to be sure, it refuses when the vault's drive is gone or vault.db is lost."""
    unplugged = tmp_path / "Volumes" / "Backup" / "MailArchive"
    assert archived_accounts(unplugged) == frozenset()
    with pytest.raises(VaultError, match="connect it"):
        archived_accounts(unplugged, strict=True)
    assert archived_accounts(tmp_path / "new", strict=True) == frozenset()  # Just no vault yet.
    (vault.maildir / ACCOUNT / "INBOX" / "cur").mkdir(parents=True)
    with pytest.raises(VaultError, match="rebuild-index"):
        archived_accounts(vault.root, strict=True)


def test_message_id_of_reads_only_the_header() -> None:
    """The Message-ID comes from the first header of that name, never from the body."""
    assert message_id_of(PLAIN) == "<lunch-friday@example.com>"
    assert message_id_of(b"Subject: x\r\n\r\nMessage-ID: <body@example.com>\r\n") is None
    folded = b"Message-ID:\r\n <folded@example.com>\r\nMessage-ID: <second@example.com>\r\n\r\n"
    assert message_id_of(folded) == "<folded@example.com>"


# --- Writing ----------------------------------------------------------------------------------


@pytest.fixture
def writer(vault: Vault, vault_db: sqlite3.Connection) -> FolderWriter:
    """A writer for INBOX.

    Returns:
        The writer.
    """
    return FolderWriter(vault, vault_folder(vault_db, vault, ACCOUNT, "INBOX", "/"))


def _cur(writer: FolderWriter) -> dict[str, bytes]:
    """Read a folder's cur/."""
    return {path.name: path.read_bytes() for path in sorted((writer.directory / "cur").iterdir())}


def test_a_written_file_holds_exactly_the_bytes_in_cur(writer: FolderWriter) -> None:
    """The bytes, CRLF and all, under D2's name, private to the user, with tmp/ left empty."""
    written = writer.write("1-1:2,S.eml", PLAIN, _sha(PLAIN))
    writer.sync()
    writer.verify(written)
    assert written.new
    assert _cur(writer) == {"1-1:2,S.eml": PLAIN}
    assert b"\r\n" in PLAIN
    path = writer.directory / "cur" / "1-1:2,S.eml"
    assert path.stat().st_mode & 0o777 == 0o600
    assert list((writer.directory / "tmp").iterdir()) == []
    assert list((writer.directory / "new").iterdir()) == []


def test_writing_a_message_again_leaves_its_file_alone(writer: FolderWriter) -> None:
    """Archiving a message twice is harmless: the file is found, checked and left as it is."""
    writer.write("1-1:2,.eml", PLAIN, _sha(PLAIN))
    path = writer.directory / "cur" / "1-1:2,.eml"
    before = path.stat()
    again = writer.write("1-1:2,.eml", PLAIN, _sha(PLAIN))
    under_new_flags = writer.write("1-1:2,S.eml", PLAIN, _sha(PLAIN))
    assert (again.new, under_new_flags.new) == (False, False)
    assert under_new_flags.name == "1-1:2,.eml"  # Found by UIDVALIDITY and UID.
    assert _cur(writer) == {"1-1:2,.eml": PLAIN}
    assert (path.stat().st_ino, path.stat().st_mtime_ns) == (before.st_ino, before.st_mtime_ns)


def test_a_file_is_never_overwritten(vault: Vault, vault_db: sqlite3.Connection) -> None:
    """A file already there with other bytes stays as it is, and the write fails."""
    place = vault_folder(vault_db, vault, ACCOUNT, "INBOX", "/")
    FolderWriter(vault, place).write("1-1:2,.eml", PLAIN, _sha(PLAIN))
    for writer in (FolderWriter(vault, place), FolderWriter(vault, place)):
        with pytest.raises(WriteConflict, match="different bytes"):
            writer.write("1-1:2,S.eml", INVOICE, _sha(INVOICE))
    writer = FolderWriter(vault, place)
    writer._names.clear()  # Even if the writer had missed the file.
    with pytest.raises(WriteConflict, match="different bytes"):
        writer.write("1-1:2,.eml", INVOICE, _sha(INVOICE))
    assert _cur(writer) == {"1-1:2,.eml": PLAIN}
    assert list((writer.directory / "tmp").iterdir()) == []


@pytest.mark.parametrize("code", [errno.ENOTSUP, errno.EPERM, errno.EMLINK])
def test_without_hard_links_a_rename_puts_the_file_in_place(
    writer: FolderWriter, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    """exFAT and FAT32 have no hard links: the file is renamed in, still never over a file."""

    def no_links(source: object, target: object, **kwargs: object) -> None:
        raise OSError(code, "no hard links here")

    monkeypatch.setattr(vault_module.os, "link", no_links)
    writer.write("1-1:2,.eml", PLAIN, _sha(PLAIN))
    assert _cur(writer) == {"1-1:2,.eml": PLAIN}
    assert list((writer.directory / "tmp").iterdir()) == []
    writer._names.clear()
    with pytest.raises(WriteConflict):
        writer.write("1-1:2,.eml", INVOICE, _sha(INVOICE))
    assert _cur(writer) == {"1-1:2,.eml": PLAIN}


def test_another_link_error_is_not_mistaken_for_no_hard_links(
    writer: FolderWriter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A full disk fails the write, leaving nothing in cur/ or tmp/."""

    def full(source: object, target: object, **kwargs: object) -> None:
        raise OSError(errno.ENOSPC, "no space left")

    monkeypatch.setattr(vault_module.os, "link", full)
    with pytest.raises(OSError, match="no space"):
        writer.write("1-1:2,.eml", PLAIN, _sha(PLAIN))
    assert _cur(writer) == {}
    assert list((writer.directory / "tmp").iterdir()) == []


def test_files_and_directories_are_flushed_to_the_disk_itself(
    writer: FolderWriter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F_FULLFSYNC where it exists, as on macOS, else fsync(); the directory opened O_RDONLY."""
    calls: list[tuple[str, int]] = []
    real_fcntl, real_fsync, real_open = fcntl.fcntl, os.fsync, os.open
    full = getattr(fcntl, "F_FULLFSYNC", None)

    def recording_fcntl(fd: int, command: int, *args: object) -> object:
        calls.append(("fcntl", command))
        return real_fcntl(fd, command, *args)

    def recording_fsync(fd: int) -> None:
        calls.append(("fsync", fd))
        real_fsync(fd)

    def recording_open(path: object, flags: int, *args: object, **kwargs: object) -> int:
        if Path(str(path)).name == "cur":
            calls.append(("open cur", flags))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(vault_module.fcntl, "fcntl", recording_fcntl)
    monkeypatch.setattr(vault_module.os, "fsync", recording_fsync)
    monkeypatch.setattr(vault_module.os, "open", recording_open)
    writer.write("1-1:2,.eml", PLAIN, _sha(PLAIN))
    writer.sync()
    assert ("open cur", os.O_RDONLY) in calls
    if full is not None:
        assert [call for call in calls if call[0] != "open cur"] == [("fcntl", full)] * 2
    else:
        assert [name for name, _ in calls if name == "fsync"] == ["fsync", "fsync"]


def test_a_file_system_that_refuses_f_fullfsync_gets_fsync(
    writer: FolderWriter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Some file systems refuse F_FULLFSYNC; a plain fsync() is the next best."""
    synced: list[int] = []
    real_fsync = os.fsync

    def refusing(fd: int, command: int, *args: object) -> object:
        raise OSError(errno.ENOTSUP, "not here")

    def recording_fsync(fd: int) -> None:
        synced.append(fd)
        real_fsync(fd)

    monkeypatch.setattr(vault_module.fcntl, "F_FULLFSYNC", 51, raising=False)
    monkeypatch.setattr(vault_module.fcntl, "fcntl", refusing)
    monkeypatch.setattr(vault_module.os, "fsync", recording_fsync)
    writer.write("1-1:2,.eml", PLAIN, _sha(PLAIN))
    writer.sync()
    assert len(synced) == 2


def test_verification_rereads_the_file_from_disk(writer: FolderWriter) -> None:
    """A file whose bytes on disk differ from those fetched fails, and stays where it is."""
    written = writer.write("1-1:2,.eml", PLAIN, _sha(PLAIN))
    (writer.directory / "cur" / "1-1:2,.eml").write_bytes(PLAIN.replace(b"river", b"rover"))
    with pytest.raises(VerificationError, match="reads back"):
        writer.verify(written)
    assert (writer.directory / "cur" / "1-1:2,.eml").exists()


def test_opening_a_writer_removes_what_interrupted_writes_left(
    vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A file left in tmp/ never reached cur/, so it goes; Finder's files stay."""
    place = vault_folder(vault_db, vault, ACCOUNT, "INBOX", "/")
    tmp = FolderWriter(vault, place).directory / "tmp"
    (tmp / "0123abcd-1-1:2,.eml").write_bytes(PLAIN[:40])
    (tmp / ".DS_Store").write_bytes(b"\x00")
    writer = FolderWriter(vault, place)
    assert writer.removed == 1
    assert sorted(path.name for path in tmp.iterdir()) == [".DS_Store"]


def test_a_writer_never_makes_a_vault_whose_directory_is_gone(
    vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """When the drive goes, the vault's directory goes, and nothing is made in its place."""
    place = vault_folder(vault_db, vault, ACCOUNT, "Archive/2024", "/")
    vault_db.close()
    for path in sorted(vault.root.rglob("*"), reverse=True):
        path.rmdir() if path.is_dir() else path.unlink()
    vault.root.rmdir()
    with pytest.raises(VaultError, match="is gone"):
        FolderWriter(vault, place)
    assert not vault.root.exists()


# --- doctor -----------------------------------------------------------------------------------


@pytest.fixture
def archived(
    vault: Vault, vault_db: sqlite3.Connection, cache: sqlite3.Connection
) -> FakeImapServer:
    """A vault holding three messages in two folders, archived from a fake server.

    Returns:
        The server.
    """
    server = FakeImapServer()
    server.add_folder("Archive")
    server.add_message("INBOX", PLAIN, flags={"\\Seen"})
    server.add_message("INBOX", NEWSLETTER)
    server.add_message("Archive", INVOICE, flags={"\\Answered", "\\Seen"})
    sync(server, cache)
    result = archive(server, cache, vault, vault_db)
    assert result is not None and result.archived == 3
    return server


def test_doctor_passes_a_vault_as_archived(
    archived: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """Every file matches vault.db, and nothing else is there."""
    report = doctor(vault, vault_db)
    assert (report.files, report.problems, report.temporary) == (3, 0, [])
    assert report.bytes == len(PLAIN) + len(NEWSLETTER) + len(INVOICE)


def test_doctor_finds_a_modified_a_missing_and_an_orphan_file(
    archived: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """Each kind of problem is found, and named by its path in the vault."""
    inbox = vault.maildir / ACCOUNT / "INBOX" / "cur"
    changed, missing = sorted(inbox.iterdir())
    changed.write_bytes(changed.read_bytes().replace(b"Lunch", b"Brunch"))
    missing.unlink()
    (inbox / "999-1:2,.eml").write_bytes(note(1))
    (inbox.parent / "new" / "998-1:2,.eml").write_bytes(note(2))
    (inbox.parent / "notes.txt").write_bytes(b"mine")
    (inbox / ".DS_Store").write_bytes(b"\x00")  # Finder's; ignored.
    (inbox.parent / "tmp" / "abc-3-1:2,.eml").write_bytes(b"half")
    report = doctor(vault, vault_db)
    assert report.changed == [changed.relative_to(vault.root).as_posix()]
    assert report.missing == [missing.relative_to(vault.root).as_posix()]
    assert report.orphans == [
        f"{MAILDIR}/{ACCOUNT}/INBOX/cur/999-1:2,.eml",
        f"{MAILDIR}/{ACCOUNT}/INBOX/new/998-1:2,.eml",
        f"{MAILDIR}/{ACCOUNT}/INBOX/notes.txt",
    ]
    assert report.temporary == [f"{MAILDIR}/{ACCOUNT}/INBOX/tmp/abc-3-1:2,.eml"]
    assert report.problems == 5


def test_doctor_only_reads(
    archived: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """Nothing in the vault changes when doctor runs, whatever it finds."""
    inbox = vault.maildir / ACCOUNT / "INBOX" / "cur"
    sorted(inbox.iterdir())[0].write_bytes(b"changed")
    before = vault_files(vault)
    rows = vault_db.execute("SELECT * FROM messages ORDER BY id").fetchall()
    doctor(vault, vault_db)
    assert vault_files(vault) == before
    assert vault_db.execute("SELECT * FROM messages ORDER BY id").fetchall() == rows


# --- rebuild-index ----------------------------------------------------------------------------

_DERIVED = "m.account, m.uidvalidity, m.uid, m.message_id, m.sha256, m.size, m.file_name"


def _rows(vault_db: sqlite3.Connection, columns: str = _DERIVED) -> list[tuple]:
    """Read every message row, by folder path and file name."""
    return vault_db.execute(
        f"SELECT f.path, {columns} FROM messages m JOIN folders f ON f.id = m.folder_id "  # noqa: S608
        "ORDER BY f.path, m.file_name"
    ).fetchall()


def test_rebuild_index_restores_the_rows_of_a_deleted_vault_db(
    archived: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """Everything a file's name, place and bytes say comes back; the rest stays unknown."""
    before = _rows(vault_db)
    vault_db.close()
    vault.db_path.unlink()
    reopened = open_vault(vault.root, rebuilding=True)
    with closing(reopened.open_db()) as rebuilt:
        report = rebuild_index(reopened, rebuilt)
        assert (report.files, report.added, report.updated) == (3, 3, 0)
        assert (report.changed, report.removed, report.skipped) == ([], [], [])
        assert _rows(rebuilt) == before
        unknown = rebuilt.execute(
            "SELECT DISTINCT gm_msgid, rfc822_size, identity, internal_date, labels FROM messages"
        ).fetchall()
        assert unknown == [(None, None, None, None, None)]
        assert doctor(reopened, rebuilt).problems == 0
        names = rebuilt.execute("SELECT path, name FROM folders ORDER BY path").fetchall()
        assert names == [("Archive", None), ("INBOX", None)]  # The delimiter isn't on disk.


def test_rebuild_index_keeps_what_it_cant_re_derive(
    archived: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """When it was archived, when its server copy went, its size on the server, and the rest."""
    vault_db.execute("UPDATE messages SET server_gone_at = 1234, archived_at = 99")
    kept = "m.archived_at, m.server_gone_at, m.rfc822_size, m.identity, m.internal_date"
    before = _rows(vault_db, kept)
    report = rebuild_index(vault, vault_db)
    assert (report.files, report.added, report.updated) == (3, 0, 0)
    assert _rows(vault_db, kept) == before
    assert vault_db.execute("SELECT name FROM folders ORDER BY name").fetchall() == [
        ("Archive",),
        ("INBOX",),
    ]


def test_rebuild_index_follows_the_files(
    archived: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """New flags in a name, a changed file, a ;2, name, a missing file and a stray one."""
    vault_db.execute("UPDATE messages SET archived_at = 99")
    inbox = vault.maildir / ACCOUNT / "INBOX" / "cur"
    seen, newsletter = sorted(inbox.iterdir())
    renamed = inbox / seen.name.replace(":2,S", ";2,FS")
    seen.rename(renamed)
    newsletter.write_bytes(newsletter.read_bytes() + b"\r\n")
    (missing,) = (vault.maildir / ACCOUNT / "Archive" / "cur").iterdir()
    missing.unlink()
    (inbox / "README").write_text("not mail")

    report = rebuild_index(vault, vault_db)

    assert report.files == 2
    assert report.changed == [newsletter.relative_to(vault.root).as_posix()]
    assert report.removed == [missing.relative_to(vault.root).as_posix()]
    assert report.skipped == [f"{MAILDIR}/{ACCOUNT}/INBOX/cur/README"]
    rows = dict(vault_db.execute("SELECT file_name, archived_at FROM messages").fetchall())
    assert rows == {renamed.name: 99, newsletter.name: 99}
    parsed = parse_file_name(renamed.name)
    assert parsed is not None and parsed.flags == {"\\Flagged", "\\Seen"}
    report = doctor(vault, vault_db)
    assert (report.missing, report.changed) == ([], [])
    assert report.orphans == [f"{MAILDIR}/{ACCOUNT}/INBOX/cur/README"]


def test_rebuild_index_leaves_out_directories_the_vault_never_makes(
    archived: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A directory whose name doesn't decode, or an account id that isn't one, isn't a folder."""
    for stray in (vault.maildir / ACCOUNT / "a:b" / "cur", vault.maildir / "Not An Id" / "X"):
        stray.mkdir(parents=True)
        (stray / "1-1:2,.eml").write_bytes(note(3))
    report = rebuild_index(vault, vault_db)
    assert report.files == 3
    assert sorted(report.skipped) == [
        f"{MAILDIR}/Not An Id/X/1-1:2,.eml",
        f"{MAILDIR}/{ACCOUNT}/a:b/cur/1-1:2,.eml",
    ]


def test_the_vault_db_never_holds_two_rows_for_one_server_message(
    archived: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A copy of a file under other flags is left out, not indexed as a second message."""
    inbox = vault.maildir / ACCOUNT / "INBOX" / "cur"
    first = sorted(inbox.iterdir())[0]
    copy = inbox / first.name.replace(":2,S", ":2,")
    copy.write_bytes(first.read_bytes())
    report = rebuild_index(vault, vault_db)
    assert report.files == 3
    assert len(report.skipped) == 1
    rows = vault_db.execute("SELECT count(*) FROM messages").fetchone()
    assert rows == (3,)


def test_folder_rows_record_every_level(vault: Vault, vault_db: sqlite3.Connection) -> None:
    """A nested folder's levels each get a row, so their siblings' names can be checked."""
    place = vault_folder(vault_db, vault, ACCOUNT, "Projects/Garden/2024", "/")
    rows = vault_db.execute("SELECT segments, path, parent_id FROM folders ORDER BY id").fetchall()
    assert [json.loads(segments) for segments, _, _ in rows] == [
        ["Projects"],
        ["Projects", "Garden"],
        ["Projects", "Garden", "2024"],
    ]
    assert rows[2][1] == place.path == "Projects/Garden/2024"
    assert [parent for _, _, parent in rows] == [None, 1, 2]


def test_a_vault_db_is_only_read_by_archived_accounts(
    vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """Reading the accounts changes nothing in vault.db."""
    before = vault.db_path.read_bytes()
    assert archived_accounts(vault.root) == frozenset()
    assert vault.db_path.read_bytes() == before
    assert (vault.root / DB_FILE).exists()


def test_bases_helper_counts_each_message_once(archived: FakeImapServer, vault: Vault) -> None:
    """The tests' own helper, used to check that nothing is archived twice."""
    assert bases(vault) == [
        "work/Archive/1700000002-1",
        "work/INBOX/1700000001-1",
        "work/INBOX/1700000001-2",
    ]
