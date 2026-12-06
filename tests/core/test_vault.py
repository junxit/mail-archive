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
import socket
import sqlite3
import stat
import time
import unicodedata
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from mail_archive.core import vault as vault_module
from mail_archive.core.db import CACHE, VAULT, connect, load_migrations, migrate, schema_version
from mail_archive.core.jobs import server_folders
from mail_archive.core.vault import (
    DB_FILE,
    FORMAT,
    MAILDIR,
    MAILDIR_FLAGS,
    MARKER,
    CachedFolder,
    FolderWriter,
    NotRegularFile,
    RetiredAccount,
    ServerFolders,
    Vault,
    VaultBusy,
    VaultError,
    VaultGone,
    VerificationError,
    WriteConflict,
    archived_accounts,
    decode_segment,
    doctor,
    encode_segment,
    find_vault_folder,
    flag_letters,
    fold_key,
    folder_levels,
    folder_segments,
    local_file_name,
    message_file_name,
    message_id_of,
    open_vault,
    parse_file_name,
    read_file,
    rebuild_index,
    resume_account,
    retire_account,
    retired_accounts,
    sha256_file,
    size_and_sha256,
    vault_folder,
    vault_lock,
)
from mail_archive.demo.fake_server import FakeImapServer
from tests.archiving import ACCOUNT, archive, bases, sync, vault_files
from tests.conftest import Binds, at_once, write_bind, write_fstab
from tests.core.test_bin import on_disk, out_of_sight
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


@pytest.mark.parametrize(
    "code", [0x200C, 0x200D, 0x200E, 0x200F, 0x202A, 0x202E, 0x206A, 0x206F, 0xFEFF]
)
def test_fold_key_drops_what_hfs_plus_ignores(code: int) -> None:
    """HFS+ takes Work, and Work with a zero-width or directional format character, for one name.

    Apple's Technical Note TN1150 lists them, and a disk image confirmed each of these.
    """
    assert fold_key(f"Wo{chr(code)}rk") == fold_key("Work")
    composed = unicodedata.normalize("NFC", "Café")
    assert fold_key(f"Cafe{chr(code)}{chr(0x301)}") == fold_key(composed)


def test_siblings_that_hfs_plus_would_merge_get_distinct_directories(
    vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """Work, and Work with a zero-width joiner, would share one directory on HFS+."""
    joined = f"Wo{chr(0x200D)}rk"
    first = vault_folder(vault_db, vault, ACCOUNT, "Work", "/")
    second = vault_folder(vault_db, vault, ACCOUNT, joined, "/")
    assert (first.path, second.path) == ("Work", "%57%6F%E2%80%8D%72%6B")
    assert decode_segment(second.path) == joined


@pytest.mark.parametrize(
    ("name", "delimiter"),
    [
        ("a" * 256, "/"),  # Over 255 bytes as it is.
        (":" * 100, "/"),  # Encoded, 300 bytes.
        (chr(0x1D6) * 127, "/"),  # 254 bytes, but 381 characters decomposed, as HFS+ counts.
        (chr(0xE9) * 120, "/"),  # 240 bytes, and 240 characters decomposed, but 360 bytes.
        ("Top/" + "日" * 86, "/"),  # 258 bytes at the second level.
    ],
    ids=["ascii", "encoded", "decomposed", "decomposed-bytes", "nested"],
)
def test_a_level_too_long_for_a_directory_name_is_refused(
    vault: Vault, vault_db: sqlite3.Connection, name: str, delimiter: str
) -> None:
    """No disk makes a directory whose name is over 255 bytes (or, on HFS+, decomposed
    characters), so the folder fails at once, with the reason, and records nothing."""
    with pytest.raises(ValueError, match="too long to be a directory name"):
        vault_folder(vault_db, vault, ACCOUNT, name, delimiter)
    assert vault_db.execute("SELECT count(*) FROM folders").fetchone() == (0,)


def test_a_case_sibling_too_long_in_its_distinct_form_is_refused(
    vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """86 letters fit in their plain form, but not as the 258 bytes of the distinct one."""
    vault_folder(vault_db, vault, ACCOUNT, "W" * 86, "/")
    with pytest.raises(ValueError, match="too long"):
        vault_folder(vault_db, vault, ACCOUNT, "w" * 86, "/")
    vault_folder(vault_db, vault, ACCOUNT, "a" * 255, "/")  # As long as a name can be.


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


@pytest.mark.parametrize(
    "names",
    [
        [".DS_Store"],
        [".DS_Store", "._.DS_Store"],  # A folder made in Finder on exFAT or FAT32.
        [".Trashes", ".fseventsd", ".Spotlight-V100", ".TemporaryItems"],  # A drive's top.
        [".DocumentRevisions-V100"],
        ["lost+found"],  # The top of an ext4 drive.
    ],
    ids=["finder", "finder-on-exfat", "drive", "revisions", "ext4"],
)
def test_a_directory_holding_only_what_the_system_made_becomes_a_vault(
    tmp_path: Path, names: list[str]
) -> None:
    """What macOS or Linux put there by themselves leaves a directory empty enough."""
    (tmp_path / "vault").mkdir()
    for name in names:
        if name.endswith(".DS_Store"):
            (tmp_path / "vault" / name).write_bytes(b"\x00")
        else:
            (tmp_path / "vault" / name).mkdir()
    open_vault(tmp_path / "vault", create=True)
    assert (tmp_path / "vault" / MARKER).exists()


def test_a_marker_still_being_written_is_waited_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another process makes a new vault's marker, then writes it: an empty one is read again."""
    root = tmp_path / "vault"
    root.mkdir()
    (root / MARKER).write_text("")
    text = f'format = 1\nid = "{"ab" * 16}"\n'
    waits: list[float] = []

    def wait(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) == 3:
            (root / MARKER).write_text(text)

    monkeypatch.setattr(vault_module, "_sleep", wait)
    assert open_vault(root).id == "ab" * 16
    assert len(waits) == 3
    (root / MARKER).write_text("")
    waits.clear()
    monkeypatch.setattr(vault_module, "_sleep", waits.append)
    with pytest.raises(VaultError, match="is empty: another mail-archive command may be making"):
        open_vault(root)
    assert len(waits) == vault_module._MARKER_TRIES - 1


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


def test_a_marker_is_written_whole_before_it_has_its_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A crash while a new vault's marker is written leaves no marker, never half of one, and
    what it leaves doesn't keep the directory from becoming the vault."""
    root = tmp_path / "vault"
    seen: list[str] = []

    def crash(temp: Path, target: Path) -> None:
        seen.append(Path(temp).read_text())  # Whole, and flushed, before it has its name.
        raise OSError(errno.EIO, "Input/output error")

    with monkeypatch.context() as patched:
        patched.setattr(vault_module.os, "replace", crash)
        with pytest.raises(OSError, match="Input/output error"):
            open_vault(root, create=True)
    assert len(seen) == 1 and f"format = {FORMAT}\nid = " in seen[0]
    assert not (root / MARKER).exists()
    (root / f"{MARKER}.0123456789abcdef.tmp").write_text("format = ")  # As a kill -9 leaves.
    vault = open_vault(root, create=True)
    assert open_vault(root).id == vault.id


@pytest.mark.parametrize("alone", [True, False], ids=["nothing-else", "a-vault"])
def test_a_broken_marker_is_refused_with_what_to_do(tmp_path: Path, alone: bool) -> None:
    """One an earlier build left half-written in an otherwise empty directory can go; in a
    vault, it is restored or written again. Nothing is changed either way."""
    root = tmp_path / "vault"
    root.mkdir()
    (root / MARKER).write_text("format = ")
    if not alone:
        (root / DB_FILE).write_bytes(b"")
    with pytest.raises(VaultError, match="can't be read") as caught:
        open_vault(root, create=True)
    advice = "delete the marker" if alone else "restore it from a backup of the vault"
    assert advice in str(caught.value)
    assert (root / MARKER).read_text() == "format = "


def put_in_place(path: Path, there: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Put something other than a regular file where a file is, as another program might.

    Args:
        path: The file, which is replaced.
        there: What goes there: a FIFO, a socket, a directory, a symbolic link to a copy of
            the file, outside its directory, or a dangling one, to nothing.
        monkeypatch: The test's, to go into the file's directory for a socket, whose path can
            be no longer than about 100 bytes.
    """
    data = path.read_bytes()
    path.unlink()
    if there == "fifo":
        os.mkfifo(path)
    elif there == "socket":
        monkeypatch.chdir(path.parent)
        with socket.socket(socket.AF_UNIX) as bound:
            bound.bind(path.name)  # Its file stays once it is closed.
    elif there == "directory":
        path.mkdir()
    elif there == "symbolic link":
        copy = path.parent.parent / f"copy of {path.name}"
        copy.write_bytes(data)
        path.symlink_to(copy)
    else:
        path.symlink_to(path.parent.parent / "nothing")


@pytest.mark.parametrize("alone", [True, False], ids=["nothing-else", "a-vault"])
@pytest.mark.parametrize(
    "there", ["fifo", "socket", "directory", "symbolic link", "dangling symbolic link"]
)
def test_a_marker_that_isnt_a_regular_file_is_refused_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, there: str, alone: bool
) -> None:
    """A FIFO at the marker's name, which a plain open waits on until something opens it for
    writing, holding up every command that opens the vault, is refused at once; so are a socket,
    a directory, and a symbolic link, whether to a whole marker or to nothing. Each is named as
    the marker, as not a regular file, with what to do, whether the vault is opened, made, or
    its maker finds the marker's name taken; it is left as it is, and no descriptor stays open
    on it (#309, acceptance criteria 1 and 2)."""
    root = open_vault(tmp_path / "vault", create=True).root
    if not alone:
        (root / DB_FILE).write_bytes(b"")
    marker = root / MARKER
    put_in_place(marker, there, monkeypatch)
    kind = stat.S_IFMT(marker.lstat().st_mode)
    advice = "delete the marker" if alone else "restore it from a backup of the vault"

    for call in (
        partial(open_vault, root),
        partial(open_vault, root, create=True),
        partial(vault_module._write_marker, root),  # Another process took the name first.
    ):
        with pytest.raises(VaultError) as refused:
            at_once(call, marker)
        said = str(refused.value)
        assert said.startswith(
            f"the vault's marker, {marker}, isn't a regular file, so it can't be read; "
        )
        assert advice in said

    assert stat.S_IFMT(marker.lstat().st_mode) == kind
    assert opened_on(marker) == 0


def test_a_symbolic_link_at_the_marker_is_refused_by_the_vaults_lock_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """account remove holds the vault's lock once a look by the marker's name finds a file
    there: a marker found through a symbolic link is refused, as opening the vault refuses it,
    rather than read through the link (#309)."""
    root = open_vault(tmp_path / "vault", create=True).root
    put_in_place(root / MARKER, "symbolic link", monkeypatch)
    with pytest.raises(VaultError, match="isn't a regular file, so it can't be read"):
        vault_module.hold_vault_lock(root, tmp_path / "locks")


def test_a_marker_renamed_over_an_empty_one_is_read_through_a_new_descriptor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A vault's maker renames its whole marker over the empty one that held the name: each
    read of an empty marker opens a descriptor of its own, so the next finds the whole marker,
    never the empty file that the last one opened (#309)."""
    root = tmp_path / "vault"
    root.mkdir()
    (root / MARKER).write_bytes(b"")
    whole = root / f"{MARKER}.0123456789abcdef.tmp"
    whole.write_text(f'format = 1\nid = "{"ab" * 16}"\n')
    waits: list[float] = []

    def wait(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) == 2:
            os.replace(whole, root / MARKER)

    monkeypatch.setattr(vault_module, "_sleep", wait)
    assert open_vault(root).id == "ab" * 16
    assert len(waits) == 2


@pytest.mark.parametrize("ending", ["\r\n", "\r"], ids=["crlf", "cr"])
def test_a_marker_with_other_line_endings_reads_as_it_did(tmp_path: Path, ending: str) -> None:
    """A marker written again by hand, with the CRLF or CR line endings an editor may save,
    reads as Path.read_text() read it, each line ending a newline, though the descriptor that
    found it a regular file reads it now (#309)."""
    root = tmp_path / "vault"
    root.mkdir()
    (root / MARKER).write_bytes(f'format = 1{ending}id = "{"ab" * 16}"{ending}'.encode())
    assert open_vault(root).id == "ab" * 16


def _age(path: Path, seconds: float) -> None:
    """Make a file look as old as a crash long ago would have left it.

    Args:
        path: The file.
        seconds: How old.
    """
    then = time.time() - seconds
    os.utime(path, (then, then))


def test_a_vaults_start_a_crash_interrupted_is_made_again_once_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A kill between taking the marker's name and renaming the whole marker over it leaves the
    marker empty, maybe with its text in a temporary file. Once that is older than any writer
    takes, and nothing else is there, the next archive makes the vault, and clears both; a
    command that only reads changes nothing."""
    monkeypatch.setattr(vault_module, "_sleep", lambda seconds: None)
    root = tmp_path / "vault"
    root.mkdir()
    (root / MARKER).write_bytes(b"")
    leftover = root / f"{MARKER}.0123456789abcdef.tmp"
    leftover.write_text("format = 1\n")
    for path in (root / MARKER, leftover):
        _age(path, 2 * vault_module._MARKER_STALE)
    with pytest.raises(VaultError, match="is empty"):
        open_vault(root)  # doctor and rebuild-index only read.
    assert (root / MARKER).read_bytes() == b""

    vault = open_vault(root, create=True)

    assert sorted(path.name for path in root.iterdir()) == [MARKER]
    assert open_vault(root).id == vault.id


def test_a_fresh_empty_marker_is_never_taken_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A marker another command has only just taken the name of may be written any moment: it is
    waited for, and if still empty, the command stops and says to try again, changing nothing."""
    monkeypatch.setattr(vault_module, "_sleep", lambda seconds: None)
    root = tmp_path / "vault"
    root.mkdir()
    (root / MARKER).write_bytes(b"")
    with pytest.raises(VaultError, match="another mail-archive command may be making the vault"):
        open_vault(root, create=True)
    assert sorted(path.name for path in root.iterdir()) == [MARKER]
    assert (root / MARKER).read_bytes() == b""


def test_an_empty_marker_in_a_vault_is_never_written_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With vault.db or mail beside it, an empty marker is damage, however old: the command
    stops, saying to restore it or write it again."""
    monkeypatch.setattr(vault_module, "_sleep", lambda seconds: None)
    root = tmp_path / "vault"
    root.mkdir()
    (root / MARKER).write_bytes(b"")
    (root / DB_FILE).write_bytes(b"")
    _age(root / MARKER, 2 * vault_module._MARKER_STALE)
    with pytest.raises(VaultError, match="restore it from a backup of the vault"):
        open_vault(root, create=True)
    assert (root / MARKER).read_bytes() == b""


def test_only_the_first_process_writes_a_new_vaults_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Taking the marker's name exclusively elects one maker on every file system, exFAT and
    FAT32 too: a second one finds the name taken, waits for the first's marker, and keeps its
    id, rather than renaming a marker of its own over it."""
    root = tmp_path / "vault"
    root.mkdir()
    first = "ab" * 16

    def first_writes(seconds: float) -> None:
        (root / MARKER).write_text(f'format = 1\nid = "{first}"\n')

    monkeypatch.setattr(vault_module, "_sleep", first_writes)
    # The first maker takes the name just after the second found no marker, and writes it.
    (root / MARKER).write_bytes(b"")
    assert vault_module._write_marker(root) == first
    assert sorted(path.name for path in root.iterdir()) == [MARKER]
    assert open_vault(root, create=True).id == first


def test_a_markers_stale_temporary_files_go_only_when_a_vault_is_made_or_written(
    tmp_path: Path, vault: Vault
) -> None:
    """Leftovers of interrupted marker writes are removed once older than any write takes, and
    only by a command that writes the vault: one that only reads changes nothing."""
    stale = vault.root / f"{MARKER}.00000000000000aa.tmp"
    fresh = vault.root / f"{MARKER}.00000000000000bb.tmp"
    for path in (stale, fresh):
        path.write_text("format = 1\n")
    _age(stale, 2 * vault_module._MARKER_STALE)
    open_vault(vault.root)
    assert stale.exists() and fresh.exists()
    open_vault(vault.root, create=True)
    assert not stale.exists() and fresh.exists()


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


def test_reading_vault_db_flushes_a_rollback_to_the_disk_itself(
    vault: Vault, vault_db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first reader rolls back what a crash left unfinished, which writes vault.db: that
    write gets the full flush that every writer's commit does (D8)."""
    statements: list[str] = []
    real = vault_module.sqlite3.connect

    def tracing(*args: object, **kwargs: object) -> sqlite3.Connection:
        connection = real(*args, **kwargs)  # type: ignore[arg-type]
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(vault_module.sqlite3, "connect", tracing)
    archived_accounts(vault.root)
    assert statements[:2] == ["PRAGMA synchronous = FULL", "PRAGMA fullfsync = ON"]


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


def test_a_job_or_a_directory_is_an_accounts_mail_too(
    tmp_path: Path, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A job is journaled before its first file, and a crash can leave files before their
    rows: either one keeps the account's id its own (D7)."""
    vault_db.execute(
        "INSERT INTO jobs (kind, account, params, created_at, updated_at) "
        "VALUES ('archive', 'journaled', '{}', 0, 0)"
    )
    vault_db.commit()
    (vault.maildir / "left" / "INBOX" / "cur").mkdir(parents=True)
    (vault.maildir / "empty").mkdir()
    (vault.maildir / ".hidden" / "INBOX").mkdir(parents=True)
    (vault.maildir / "Not an id" / "INBOX").mkdir(parents=True)

    assert archived_accounts(vault.root) == {"journaled", "left"}

    elsewhere = tmp_path / "not-a-vault"
    (elsewhere / MAILDIR / "someone" / "INBOX").mkdir(parents=True)
    assert archived_accounts(elsewhere) == frozenset()  # Without a marker, no account's.


@pytest.mark.parametrize("empty", [True, False], ids=["zero bytes", "never set up"])
def test_a_vault_db_without_records_cant_say_whose_mail_the_vault_holds(
    vault: Vault, empty: bool
) -> None:
    """vault.db at schema version 0 reads as no mail, so a vault holding mail refuses."""
    if empty:
        (vault.root / DB_FILE).write_bytes(b"")
    else:
        with closing(sqlite3.connect(vault.root / DB_FILE)) as connection:
            connection.execute("CREATE TABLE unrelated (x)")
    assert archived_accounts(vault.root, strict=True) == frozenset()  # No mail yet: fine.
    (vault.maildir / ACCOUNT / "INBOX" / "cur").mkdir(parents=True)
    with pytest.raises(VaultError, match="has no records") as caught:
        archived_accounts(vault.root, strict=True)
    assert "move it aside" in str(caught.value)


def test_a_vault_out_of_reach_is_told_from_one_never_made(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dangling link, a missing folder above, or a missing vault at a drive's top each mean
    the drive isn't connected; a missing vault in a folder that is there was never made."""
    volumes = tmp_path / "Volumes"
    media = tmp_path / "run" / "media"
    (media / "jade").mkdir(parents=True)
    volumes.mkdir()
    monkeypatch.setattr(vault_module, "_DRIVE_ROOTS", (volumes,))
    monkeypatch.setattr(vault_module, "_USER_DRIVE_ROOTS", (media,))
    (tmp_path / "link").symlink_to(volumes / "Backup" / "MailArchive")
    unreachable = vault_module._unreachable

    assert "is a link to" in str(unreachable(tmp_path / "link"))
    assert "doesn't exist" in str(unreachable(volumes / "Backup" / "MailArchive"))
    assert "where drives are mounted" in str(unreachable(volumes / "Backup"))
    assert "where drives are mounted" in str(unreachable(media / "jade" / "Backup"))
    assert unreachable(tmp_path / "MailArchive") is None
    (tmp_path / "MailArchive").mkdir()
    assert unreachable(tmp_path / "MailArchive") is None
    for root in (tmp_path / "link", volumes / "Backup", media / "jade" / "Backup"):
        with pytest.raises(VaultError, match="point the vault key elsewhere"):
            archived_accounts(root, strict=True)


def test_drive_roots_are_compared_as_the_disk_takes_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A drive root spelled another way, as /volumes for /Volumes on macOS's disk, or reached
    through a link, is still where drives are mounted."""
    volumes = tmp_path / "Volumes"
    volumes.mkdir()
    monkeypatch.setattr(vault_module, "_DRIVE_ROOTS", (volumes,))
    (tmp_path / "alias").symlink_to(volumes, target_is_directory=True)
    assert "where drives are mounted" in str(vault_module._unreachable(tmp_path / "alias" / "B"))
    lower = tmp_path / "volumes"
    if lower.exists():  # A case-insensitive disk, as macOS's usually is.
        assert "where drives are mounted" in str(vault_module._unreachable(lower / "Backup"))


def test_a_vault_not_made_yet_on_a_mounted_label_directory_is_no_unplugged_drive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """/media/<label> is a drive itself when it is mounted, not a user's directory of drives,
    so a missing vault folder on it is one not made yet, and account remove can go ahead."""
    media = tmp_path / "media"
    (media / "Backup").mkdir(parents=True)
    monkeypatch.setattr(vault_module, "_USER_DRIVE_ROOTS", (media,))
    root = media / "Backup" / "MailArchive"
    assert "where drives are mounted" in str(vault_module._unreachable(root))  # A user's dir.
    real_ismount = os.path.ismount
    monkeypatch.setattr(
        vault_module, "_ismount", lambda path: Path(path) == root.parent or real_ismount(path)
    )
    assert vault_module._unreachable(root) is None
    assert archived_accounts(root, strict=True) == frozenset()


# --- Drives that /etc/fstab mounts (#66) ------------------------------------------------------


def test_fstab_is_read_as_mount_reads_it(fstab: Path) -> None:
    """As libmount reads it: comments, blank lines, swap and entries with no real mount point
    are skipped; lines end at a line feed, less a carriage return before it, and fields are
    split at spaces and tabs alone; and each octal escape is decoded to its value modulo 256,
    the path ending at a NUL, as libmount's does."""
    fstab.parent.mkdir()
    fstab.write_bytes(
        b"# /etc/fstab: static file system information.\n"
        b"\n"
        b"  \t\n"
        b"   # LABEL=Old /mnt/commented ext4 defaults 0 2\n"
        b"UUID=1234 / ext4 errors=remount-ro 0 1\n"
        b"UUID=5678\t/boot/efi\tvfat\tumask=0077\t0\t1\n"
        b"/swapfile none swap sw 0 0\n"
        b"UUID=9abc swap swap defaults 0 0\n"
        b"/dev/sdb2 /srv/swap swap defaults 0 0\n"
        b"proc /proc proc defaults 0 0\n"
        b"LABEL=Backup /mnt/my\\040backup ext4 noauto,user 0 2\n"
        b"LABEL=Tab /mnt/a\\011b ext4 noauto 0 2\n"
        b"LABEL=Slash /mnt/back\\134slash ext4 noauto 0 2\n"
        b"LABEL=Escaped /mnt/caf\\303\\251 ext4 noauto 0 2\n"
        b"LABEL=Raw /mnt/caf\xc3\xa9-raw ext4 noauto 0 2\n"
        b"LABEL=Nul /mnt/nul\\000after ext4 noauto 0 2\n"
        b"LABEL=Wraps /mnt/wraps\\400after ext4 noauto 0 2\n"
        b"LABEL=High /mnt/high\\777 ext4 noauto 0 2\n"
        b"LABEL=Spaces /mnt/v\x0bt\x0cf\rr ext4 noauto 0 2\n"
        b"LABEL=Relative relative/dir ext4 noauto 0 2\n"
        b"LABEL=Trailing /media/data/ ext4 defaults 0 2\n"
        b"/dev/sdc1\n"
        b"/dev/sdd1 /mnt/dos vfat defaults 0 0\r\n"
        b"/dev/sde1 /mnt/crlf\r\n"
        b"/dev/sdf1 /mnt/last ext4 defaults 0 2"
    )
    assert [entry.path for entry in vault_module._fstab_mount_points(fstab)] == [
        "/",
        "/boot/efi",
        "/proc",
        "/mnt/my backup",
        "/mnt/a\tb",
        "/mnt/back\\slash",
        "/mnt/caf" + chr(0xE9),
        "/mnt/caf" + chr(0xE9) + "-raw",
        "/mnt/nul",
        "/mnt/wraps",  # \400 is 256: a NUL, once stored in a byte.
        "/mnt/high" + os.fsdecode(b"\xff"),  # \777 is 511: 0xff.
        "/mnt/v\x0bt\x0cf\rr",  # A vertical tab, form feed or lone CR splits nothing.
        "/media/data/",
        "/mnt/dos",
        "/mnt/crlf",
        "/mnt/last",
    ]


def test_an_fstab_entry_is_a_bind_mount_when_its_options_say_bind_or_rbind(fstab: Path) -> None:
    """Among its options, split at commas once their octal escapes are decoded, as mount(8)
    reads them; an option that only holds the word, or an entry with no options, isn't one. A
    bind mount's source is its first field, decoded the same way; another entry has none. It is
    an rbind when its options say rbind, which mounts what is mounted below the source too
    (round 6 of #75)."""
    fstab.parent.mkdir()
    fstab.write_bytes(
        b"/srv/a /mnt/bind none bind 0 0\n"
        b"/srv/b /mnt/rbind none nofail,rbind,x-systemd.requires=/srv 0 0\n"
        b"/srv/my\\040c /mnt/escaped none ro\\054bind 0 0\n"  # \054 is a comma.
        b"LABEL=D /mnt/drive ext4 defaults,nofail 0 2\n"
        b"LABEL=E /mnt/unbindable ext4 make-unbindable,x-bind 0 2\n"
        b"LABEL=F /mnt/bare ext4\n"
        b"/srv/g /mnt/upper none BIND 0 0\n"
        b"/srv/h /mnt/both none bind,rbind 0 0\n"
        b"/srv/i /mnt/escaped-r none ro\\054rbind 0 0\n"
    )
    entries = vault_module._fstab_mount_points(fstab)
    assert [(entry.path, entry.source, entry.recursive) for entry in entries] == [
        ("/mnt/bind", "/srv/a", False),
        ("/mnt/rbind", "/srv/b", True),
        ("/mnt/escaped", "/srv/my c", False),
        ("/mnt/drive", None, False),
        ("/mnt/unbindable", None, False),
        ("/mnt/bare", None, False),
        ("/mnt/upper", None, False),  # mount(8) takes options in their letter case.
        ("/mnt/both", "/srv/h", True),
        ("/mnt/escaped-r", "/srv/i", True),
    ]


def test_without_fstab_no_mount_point_is_checked(tmp_path: Path, fstab: Path) -> None:
    """A system without /etc/fstab, as a usual macOS install is, lists no mount points."""
    assert not fstab.exists()
    assert vault_module._fstab_mount_points(fstab) == []
    assert vault_module._unmounted(tmp_path / "mnt" / "backup") is None


def test_without_fstab_the_vaults_path_isnt_even_looked_at(tmp_path: Path, fstab: Path) -> None:
    """So a path no file can have, with a NUL in it, fails as it did before the fstab check,
    rather than with the ValueError that following its links would raise."""
    root = tmp_path / "Back\0up" / "MailArchive"
    assert vault_module._unmounted(root) is None
    with pytest.raises(VaultError, match="doesn't exist; if the vault is on an external drive"):
        open_vault(root, create=True)


def test_the_deepest_fstab_mount_point_that_holds_a_directory_decides(
    tmp_path: Path, fstab: Path, mounted: set[Path]
) -> None:
    """A directory is on whatever is mounted at the deepest mount point at or above it, so that
    one alone says whether its drive is mounted; / always is."""
    outer = tmp_path / "mnt"
    inner = outer / "backup"
    inner.mkdir(parents=True)
    write_fstab(fstab, Path("/"), outer, inner)
    unmounted = vault_module._unmounted
    at_inner, at_outer = vault_module._Unmounted(str(inner)), vault_module._Unmounted(str(outer))

    assert unmounted(inner / "MailArchive") == at_inner
    assert unmounted(inner) == at_inner  # The drive's top: the mount point itself.
    assert unmounted(inner / "Mail" / "Archive") == at_inner
    assert unmounted(outer / "other" / "MailArchive") == at_outer
    assert unmounted(Path(f"{inner}2") / "MailArchive") == at_outer  # backup2 isn't backup.
    assert unmounted(tmp_path / "mnt-backup" / "MailArchive") is None  # Under / alone.
    mounted.add(inner)
    assert unmounted(inner / "MailArchive") is None  # Though nothing is mounted above it.
    assert unmounted(outer / "other" / "MailArchive") == at_outer
    mounted.remove(inner)
    mounted.add(outer)
    assert unmounted(inner / "MailArchive") == at_inner  # The drive above isn't the vault's.


def test_fstab_mount_points_and_vaults_are_compared_with_links_followed(
    tmp_path: Path, fstab: Path, mounted: set[Path]
) -> None:
    """A vault reached through a link to a folder on the drive is under the drive's mount point,
    and so is one under a mount point that fstab names through a link, as where /mnt links to
    /var/mnt. The message names the mount point as fstab spells it."""
    real = tmp_path / "var" / "mnt"
    (real / "backup").mkdir(parents=True)  # Left behind, empty, while nothing is mounted.
    (tmp_path / "mnt").symlink_to(real, target_is_directory=True)
    listed = tmp_path / "mnt" / "backup"
    write_fstab(fstab, listed)
    link = tmp_path / "MailArchive"
    link.symlink_to(real / "backup" / "MailArchive")

    named = vault_module._Unmounted(str(listed))  # As fstab spells it.
    assert vault_module._unmounted(link) == named
    assert vault_module._unmounted(real / "backup" / "MailArchive") == named
    mounted.add(real / "backup")
    assert vault_module._unmounted(link) is None


@pytest.mark.parametrize("where", ["top", "folder", "deeper", "started"])
def test_a_vault_is_never_made_under_an_fstab_mount_point_with_nothing_mounted(
    tmp_path: Path,
    fstab: Path,
    mounted: set[Path],
    monkeypatch: pytest.MonkeyPatch,
    where: str,
) -> None:
    """On Linux the mount point stays behind as an empty directory while its drive isn't
    mounted, so a vault there would be made on the internal disk instead: at the drive's top, in
    a folder on it, in a folder whose parent the drive holds, or again after a crash interrupted
    its start. Each is refused, naming the mount point and saying to mount the drive, before
    anything is created; once the drive is mounted, the vault is made."""
    monkeypatch.setattr(vault_module, "_sleep", lambda seconds: None)
    mount_point = tmp_path / "mnt" / "backup"
    mount_point.mkdir(parents=True)
    write_fstab(fstab, Path("/"), mount_point)
    root = {
        "top": mount_point,
        "folder": mount_point / "MailArchive",
        "deeper": mount_point / "Mail" / "Archive",
        "started": mount_point,
    }[where]
    if where == "started":  # What a crash between the marker's two steps leaves.
        (root / MARKER).write_bytes(b"")
        _age(root / MARKER, 2 * vault_module._MARKER_STALE)

    with pytest.raises(VaultError) as caught:
        open_vault(root, create=True)

    assert str(caught.value) == (
        f"can't make the vault at {root}: {fstab} mounts its drive at {mount_point}, and "
        "nothing is mounted there, so the vault would be made on the disk that holds that "
        "directory instead; mount the drive, then try again"
    )
    left = [MARKER] if where == "started" else []
    assert sorted(path.name for path in mount_point.iterdir()) == left
    if where == "started":
        assert (root / MARKER).read_bytes() == b""
    mounted.add(mount_point)
    root.parent.mkdir(parents=True, exist_ok=True)  # As the drive holds it.
    assert open_vault(root, create=True) == open_vault(root)


def test_a_vault_already_there_opens_as_before_whatever_fstab_says(
    tmp_path: Path, fstab: Path, mounted: set[Path]
) -> None:
    """Only making a vault asks whether its drive is mounted: opening one doesn't, to archive
    into it, check it or rebuild its records."""
    mount_point = tmp_path / "mnt" / "backup"
    mount_point.mkdir(parents=True)
    write_fstab(fstab, mount_point)
    mounted.add(mount_point)
    vault = open_vault(mount_point / "MailArchive", create=True)
    mounted.clear()
    assert open_vault(vault.root, create=True) == vault
    assert open_vault(vault.root) == vault
    assert open_vault(vault.root, rebuilding=True) == vault


def test_a_vault_is_made_as_before_where_fstab_doesnt_stop_it(
    tmp_path: Path, fstab: Path, mounted: set[Path]
) -> None:
    """With no /etc/fstab at all, under no mount point it lists but /, and under one that has
    its drive mounted, a vault is made as before."""
    mount_point = tmp_path / "mnt" / "backup"
    mount_point.mkdir(parents=True)
    assert open_vault(tmp_path / "no-fstab", create=True).root == tmp_path / "no-fstab"
    write_fstab(fstab, Path("/"), mount_point, tmp_path / "vault-old")
    assert open_vault(tmp_path / "vault", create=True).root == tmp_path / "vault"
    mounted.add(mount_point)
    assert open_vault(mount_point, create=True).root == mount_point


def test_an_fstab_that_cant_be_read_stops_a_vault_being_made(tmp_path: Path, fstab: Path) -> None:
    """It may list the vault's drive, so no vault is made, and account remove doesn't go on,
    without reading it: each says why it reads fstab, and to make it readable."""
    fstab.mkdir(parents=True)  # Reading it fails, as for a file that can't be read.
    root = tmp_path / "vault"
    why = (
        f"{fstab}, which says where drives are mounted, can't be read (Is a directory), so it "
        "can't be told whether the vault's drive is mounted; make it readable"
    )
    with pytest.raises(VaultError) as made:
        open_vault(root, create=True)
    assert str(made.value) == f"can't make the vault at {root}: {why}, then try again"
    assert not root.exists()
    with pytest.raises(VaultError) as asked:
        archived_accounts(root, strict=True)
    assert str(asked.value) == (
        f"can't tell which accounts' mail the vault at {root} holds: {why}, and if that vault "
        "is gone for good, point the vault key elsewhere, or take the account out of the config "
        "file by hand"
    )


@pytest.mark.parametrize("where", ["top", "folder"])
def test_a_vault_under_an_fstab_mount_point_with_nothing_mounted_is_out_of_reach(
    tmp_path: Path, fstab: Path, mounted: set[Path], where: str
) -> None:
    """Its mount point is there, empty, as if the vault had never been made, but the drive that
    holds the vault isn't mounted, so account remove can't tell whose mail the vault holds: it
    is told to refuse, naming the mount point, and saying to mount the drive."""
    mount_point = tmp_path / "mnt" / "backup"
    mount_point.mkdir(parents=True)
    write_fstab(fstab, mount_point)
    root = mount_point if where == "top" else mount_point / "MailArchive"

    assert vault_module._unreachable(root) == (
        f"{fstab} mounts its drive at {mount_point}, and nothing is mounted there; mount the drive"
    )
    with pytest.raises(VaultError) as caught:
        archived_accounts(root, strict=True)
    assert str(caught.value) == (
        f"can't tell which accounts' mail the vault at {root} holds: {fstab} mounts its drive "
        f"at {mount_point}, and nothing is mounted there; mount the drive, and if that vault is "
        "gone for good, point the vault key elsewhere, or take the account out of the config "
        "file by hand"
    )
    mounted.add(mount_point)
    assert vault_module._unreachable(root) is None
    assert archived_accounts(root, strict=True) == frozenset()


@pytest.mark.parametrize("where", ["top", "folder"])
def test_a_command_that_makes_no_vault_names_a_mount_point_with_nothing_mounted(
    tmp_path: Path, fstab: Path, mounted: set[Path], where: str
) -> None:
    """doctor and rebuild-index don't make a vault, and archive wouldn't make one there either,
    so rather than say archive makes one, they name the mount point and say to mount the drive
    (the review of #75), or say that fstab can't be read. Once the drive is mounted, they say
    there's no vault yet, as before."""
    mount_point = tmp_path / "mnt" / "backup"
    mount_point.mkdir(parents=True)
    write_fstab(fstab, mount_point)
    root = mount_point if where == "top" else mount_point / "MailArchive"
    for rebuilding in (False, True):
        with pytest.raises(VaultError) as caught:
            open_vault(root, rebuilding=rebuilding)
        assert str(caught.value) == (
            f"can't find the vault at {root}: {fstab} mounts its drive at {mount_point}, and "
            "nothing is mounted there; mount the drive, then try again"
        )
    mounted.add(mount_point)
    with pytest.raises(VaultError) as caught:
        open_vault(root)
    assert str(caught.value) == f"there's no vault at {root} yet; mail-archive archive makes one"
    fstab.unlink()
    fstab.mkdir()  # Reading it fails, as for a file that can't be read.
    with pytest.raises(VaultError) as caught:
        open_vault(root)
    assert str(caught.value) == (
        f"can't find the vault at {root}: {fstab}, which says where drives are mounted, can't be "
        "read (Is a directory), so it can't be told whether the vault's drive is mounted; make "
        "it readable, then try again"
    )
    assert list(mount_point.iterdir()) == []


def test_a_command_that_makes_no_vault_names_an_automount_point_it_cant_list(
    tmp_path: Path, fstab: Path, mounted: set[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """At an automount point's top, with its drive unplugged, the mount point itself can be
    looked at, but listing it goes in, which tries to mount the drive, and fails: doctor and
    rebuild-index name the mount point and say to mount the drive, rather than give that bare
    "No such file or directory" (the re-check of #75). With the drive mounted, a directory that
    can't be listed for another reason gives its own error, as before."""
    mount_point = tmp_path / "mnt" / "backup"
    mount_point.mkdir(parents=True)
    write_fstab(fstab, mount_point, options="noauto,nofail,x-systemd.automount")
    mounted.add(mount_point)  # autofs, standing in for the drive.
    code = errno.ENOENT  # How listing the mount point fails.
    real_listdir = os.listdir

    def listdir(path: str) -> list[str]:
        if Path(path) == mount_point:
            raise OSError(code, os.strerror(code), str(path))
        return real_listdir(path)

    def unplugged(directory: Path) -> None:  # Going in tries to mount the drive, and fails.
        raise OSError(errno.ENOENT, os.strerror(errno.ENOENT), str(directory))

    monkeypatch.setattr(vault_module.os, "listdir", listdir)
    monkeypatch.setattr(vault_module, "_enter", unplugged)
    for rebuilding in (False, True):
        with pytest.raises(VaultError) as caught:
            open_vault(mount_point, rebuilding=rebuilding)
        assert str(caught.value) == (
            f"can't find the vault at {mount_point}: {fstab} mounts its drive at {mount_point}, "
            "and nothing is mounted there; mount the drive, then try again"
        )
    monkeypatch.setattr(vault_module, "_enter", lambda directory: None)  # The drive mounts.
    code = errno.EACCES
    with pytest.raises(PermissionError):
        open_vault(mount_point)


def test_without_the_mount_check_fstab_is_never_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With check_mounts false, as only the demo's own vault has (#89), nothing reads
    /etc/fstab: not as a vault is made, or made again after an interrupted start, nor as it is
    opened, asked what it holds, or looked for where there's none. The checks that don't read
    it stay as they are."""

    def read(path: Path) -> list[vault_module._MountPoint]:
        raise AssertionError(f"{path} was read")

    monkeypatch.setattr(vault_module, "_fstab_mount_points", read)
    root = tmp_path / "vault"
    vault = open_vault(root, create=True, check_mounts=False)
    assert open_vault(root, check_mounts=False) == vault
    assert archived_accounts(root, strict=True, check_mounts=False) == frozenset()
    assert vault_module._unreachable(root, check_mounts=False) is None
    started = tmp_path / "started"  # What a crash between the marker's two steps leaves.
    started.mkdir()
    (started / MARKER).write_bytes(b"")
    _age(started / MARKER, 2 * vault_module._MARKER_STALE)
    assert open_vault(started, create=True, check_mounts=False).root == started
    (tmp_path / "empty").mkdir()
    for nowhere in (tmp_path / "missing", tmp_path / "empty"):
        with pytest.raises(VaultError) as caught:
            open_vault(nowhere, check_mounts=False)
        assert str(caught.value) == (
            f"there's no vault at {nowhere} yet; mail-archive archive makes one"
        )
    unlistable = tmp_path / "unlistable"
    unlistable.mkdir()
    real_listdir = os.listdir

    def listdir(path: str) -> list[str]:
        if Path(path) == unlistable:
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(path))
        return real_listdir(path)

    monkeypatch.setattr(vault_module.os, "listdir", listdir)
    with pytest.raises(PermissionError):
        open_vault(unlistable, check_mounts=False)

    gone = tmp_path / "gone" / "vault"
    with pytest.raises(VaultError) as caught:
        open_vault(gone, create=True, check_mounts=False)
    assert str(caught.value) == (
        f"can't make the vault at {gone}, because {gone.parent} doesn't exist; if the vault is "
        "on an external drive, connect it"
    )
    drives = tmp_path / "Volumes"
    drives.mkdir()
    monkeypatch.setattr(vault_module, "_DRIVE_ROOTS", (drives,))
    assert vault_module._unreachable(drives / "Backup", check_mounts=False) == (
        f"it isn't there, and {drives} is where drives are mounted; if the vault is on an "
        "external drive, connect it"
    )


@pytest.mark.parametrize("code", [errno.ENOENT, errno.ENODEV], ids=["ENOENT", "ENODEV"])
def test_an_automount_point_counts_as_mounted_only_once_its_drive_mounts(
    tmp_path: Path,
    fstab: Path,
    mounted: set[Path],
    monkeypatch: pytest.MonkeyPatch,
    code: int,
) -> None:
    """With x-systemd.automount, autofs is mounted at the mount point while the drive is
    unplugged, so ismount() says yes; going in tries to mount the drive, and fails. Then nothing
    is mounted there: no vault is made, and account remove refuses, rather than take the empty
    mount point for a vault not made yet (the review of #75). Once the drive mounts, it counts."""
    mount_point = tmp_path / "mnt" / "backup"
    mount_point.mkdir(parents=True)
    write_fstab(fstab, mount_point, options="noauto,nofail,x-systemd.automount")
    mounted.add(mount_point)  # autofs, standing in for the drive.
    entered: list[Path] = []

    def unplugged(directory: Path) -> None:
        entered.append(directory)
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(vault_module, "_enter", unplugged)
    for root in (mount_point, mount_point / "MailArchive"):
        assert vault_module._unmounted(root) == vault_module._Unmounted(str(mount_point))
        with pytest.raises(VaultError, match="nothing is mounted there, so the vault would be"):
            open_vault(root, create=True)
        with pytest.raises(VaultError, match="nothing is mounted there; mount the drive, and if"):
            archived_accounts(root, strict=True)
    assert set(entered) == {mount_point}
    assert list(mount_point.iterdir()) == []
    monkeypatch.setattr(vault_module, "_enter", lambda directory: None)  # The drive mounts.
    assert vault_module._unmounted(mount_point / "MailArchive") is None
    assert vault_module._unreachable(mount_point / "MailArchive") is None


def test_going_into_a_mount_point_looks_it_up_with_a_trailing_slash(tmp_path: Path) -> None:
    """That has the kernel mount an automount point's drive, where a plain stat() doesn't: a
    file, which a path ending in a slash can't name, shows the slash is there."""
    file = tmp_path / "file"
    file.write_text("")
    os.stat(file)
    vault_module._enter(tmp_path)
    with pytest.raises(NotADirectoryError):
        vault_module._enter(file)
    with pytest.raises(FileNotFoundError):
        vault_module._enter(tmp_path / "missing")


def test_a_mount_point_is_gone_into_before_ismount_is_asked(
    tmp_path: Path, fstab: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ismount() looks up the mount point's .. through it, which goes in too, so with an
    automount point's drive unplugged, asking it first made each check wait for systemd's device
    timeout twice (the re-check of #75). Going in comes first, and once it fails nothing else is
    asked; once it succeeds, ismount() is, for a drive's entry, and for a bind mount's, only
    whether the mount point is the bind's source (round 4 of #75)."""
    mount_point = tmp_path / "mnt" / "backup"
    mount_point.mkdir(parents=True)
    source = tmp_path / "srv" / "mail"
    root = mount_point / "MailArchive"
    asked: list[tuple[str, ...]] = []
    plugged_in = False
    has_a_device = True

    def enter(directory: Path) -> None:
        asked.append(("enter", str(directory)))
        if not plugged_in:
            raise OSError(errno.ENOENT, os.strerror(errno.ENOENT), str(directory))

    def ismount(path: Path) -> bool:
        asked.append(("ismount", str(path)))
        return has_a_device

    def samefile(first: str, second: Path) -> bool:
        asked.append(("samefile", str(first), str(second)))
        return True

    monkeypatch.setattr(vault_module, "_enter", enter)
    monkeypatch.setattr(vault_module, "_ismount", ismount)
    monkeypatch.setattr(vault_module, "_samefile", samefile)
    write_fstab(fstab, mount_point, options="noauto,nofail,x-systemd.automount")
    assert vault_module._unmounted(root) == vault_module._Unmounted(str(mount_point))
    assert asked == [("enter", str(mount_point))]

    plugged_in = True
    asked.clear()
    assert vault_module._unmounted(root) is None
    assert asked == [("enter", str(mount_point)), ("ismount", str(mount_point))]

    write_fstab(fstab)  # A bind mount's entry: ismount() isn't asked, whatever it would say.
    write_bind(fstab, source, mount_point)
    asked.clear()
    assert vault_module._unmounted(root) is None
    assert asked == [("enter", str(mount_point)), ("samefile", str(source), str(mount_point))]

    has_a_device = False
    write_fstab(fstab, mount_point)  # A drive's entry: nothing more is asked.
    asked.clear()
    assert vault_module._unmounted(root) == vault_module._Unmounted(str(mount_point))
    assert asked == [("enter", str(mount_point)), ("ismount", str(mount_point))]


def test_a_bind_mount_counts_while_its_mount_point_is_its_source(
    tmp_path: Path,
    fstab: Path,
    mounted: set[Path],
    bound: Binds,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bind mount from the same disk has its parent's device, so ismount() takes it for a
    plain directory; while it is mounted, its mount point is the same directory as its source,
    by device and inode. So the vault is made there, and account remove reads it, rather than
    refuse for good (the review of #75), with no mount table to read. Its source missing, or
    another directory than the mount point, or one that can't be looked up, whatever the error,
    means nothing is mounted there (the re-check of #75), and so does a relative source. Any
    error but the source's not being there means it can't be told, which the refusal says,
    with the error: one that says this user may not look it up (round 5 of #75), and any other,
    such as EIO or ELOOP, which read as the bind not mounted (round 6 of #75)."""
    source = tmp_path / "srv" / "my mail"  # Written \040 in fstab.
    mount_point = Path.home() / "Mail Archive"
    mount_point.mkdir()
    write_bind(fstab, source, mount_point)
    unbound = vault_module._Unmounted(str(mount_point), str(source))
    assert vault_module._unmounted(mount_point) == unbound  # No source at all.
    source.mkdir(parents=True)
    assert vault_module._unmounted(mount_point) == unbound  # Another directory.

    bound[mount_point] = source
    assert vault_module._unmounted(mount_point) is None
    assert (open_vault(mount_point, create=True).root / MARKER).is_file()
    assert vault_module._unreachable(mount_point) is None
    assert archived_accounts(mount_point, strict=True) == frozenset()
    bound.clear()

    real_stat = os.stat

    def failing(code: int) -> Callable[..., os.stat_result]:
        def stat(path: object, *args: Any, **kwargs: Any) -> os.stat_result:
            if str(path) == str(source):
                raise OSError(code, os.strerror(code), str(path))
            return real_stat(path, *args, **kwargs)  # type: ignore[arg-type]

        return stat

    # This user may not look it up, as in a directory only root may enter, or it can't be
    # looked up for another reason: either way, that is said, with the error.
    for code in (errno.EACCES, errno.EPERM, errno.EIO, errno.ELOOP, errno.ENAMETOOLONG):
        monkeypatch.setattr(vault_module.os, "stat", failing(code))
        untold = vault_module._Unmounted(str(mount_point), str(source), code)
        assert vault_module._unmounted(mount_point / "MailArchive") == untold
    for code in (errno.ENOENT, errno.ENOTDIR):  # Not there: the bind isn't mounted there.
        monkeypatch.setattr(vault_module.os, "stat", failing(code))
        assert vault_module._unmounted(mount_point / "MailArchive") == unbound
    monkeypatch.setattr(vault_module.os, "stat", real_stat)

    source.rmdir()
    source.symlink_to(mount_point, target_is_directory=True)  # The same directory, for real,
    write_fstab(fstab)  # but a relative source names something else in each working directory.
    write_bind(fstab, source.relative_to(tmp_path), mount_point)
    monkeypatch.chdir(tmp_path)  # Where it would name the mount point itself.
    relative = vault_module._Unmounted(str(mount_point), str(source.relative_to(tmp_path)))
    assert vault_module._unmounted(mount_point) == relative


def test_a_bind_mount_from_a_drive_that_isnt_plugged_in_has_nothing_mounted(
    tmp_path: Path, fstab: Path, mounted: set[Path], bound: Binds
) -> None:
    """With its source on a drive that isn't plugged in, a bind isn't mounted, and its mount
    point is an empty directory on the internal disk, which a systemd unit's ReadWritePaths= or
    BindPaths= binds onto itself, so Linux's mount table listed it as mounted, and the vault was
    made there (the re-check of #75). Its source can't be looked up, so nothing is mounted: no
    vault is made at the mount point or in a folder in it, and account remove refuses. Each
    names the drive's mount point rather than the bind's, as the one to mount (round 5 of #75).
    Once the drive is back and the bind mounted, it counts."""
    drive = tmp_path / "mnt" / "backup"
    drive.mkdir(parents=True)  # Left behind, empty, while the drive isn't plugged in.
    source = drive / "mail"
    mount_point = Path.home() / "MailArchive"
    mount_point.mkdir()
    write_fstab(fstab, drive)
    write_bind(fstab, source, mount_point)
    for root in (mount_point, mount_point / "Mail"):
        assert vault_module._unmounted(root) == vault_module._Unmounted(str(drive))
        with pytest.raises(VaultError) as made:
            open_vault(root, create=True)
        assert f"mounts its drive at {drive}, and nothing is mounted there, so " in str(made.value)
        with pytest.raises(VaultError) as asked:
            archived_accounts(root, strict=True)
        assert f"mounts its drive at {drive}, and nothing is mounted there; " in str(asked.value)
    assert list(mount_point.iterdir()) == []
    mounted.add(drive)  # The drive is back, and the bind mounted.
    bound[mount_point] = source
    assert vault_module._unmounted(mount_point / "Mail") is None


def test_something_else_mounted_at_a_bind_mounts_mount_point_isnt_the_bind(
    tmp_path: Path, fstab: Path, mounted: set[Path]
) -> None:
    """A mounted bind shows its source at its mount point, from the same disk or another, so
    anything else mounted there, by hand or by a systemd unit's BindPaths=, isn't the bind,
    which counted while ismount() said yes (round 4 of #75). The bind isn't mounted there: no
    vault is made at the mount point or in a folder in it, and account remove refuses, each
    saying so in a bind's words rather than a drive's, since something is mounted there
    (round 5 of #75)."""
    source = tmp_path / "srv" / "mail"
    source.mkdir(parents=True)  # There, but not what is mounted at the bind's mount point.
    mount_point = Path.home() / "MailArchive"
    mount_point.mkdir()
    write_bind(fstab, source, mount_point)
    mounted.add(mount_point)  # Something else: ismount() says yes.
    unbound = f"{fstab} binds {source} at {mount_point}, and that bind isn't mounted there"
    for root in (mount_point, mount_point / "Mail"):
        assert vault_module._unmounted(root) == vault_module._Unmounted(
            str(mount_point), str(source)
        )
        with pytest.raises(VaultError) as made:
            open_vault(root, create=True)
        assert str(made.value) == (
            f"can't make the vault at {root}: {unbound}, so the vault wouldn't be made in "
            f"{source}; mount it, then try again"
        )
        with pytest.raises(VaultError) as asked:
            archived_accounts(root, strict=True)
        assert f"holds: {unbound}; mount it, and if that vault is gone" in str(asked.value)
    assert list(mount_point.iterdir()) == []


def test_a_bind_that_isnt_mounted_is_named_after_a_drive_below_its_source(
    tmp_path: Path, fstab: Path, mounted: set[Path]
) -> None:
    """A bind's refusal says, in a bind's words, what fstab binds where, and that it isn't
    mounted: for a noauto bind whose drive is mounted, mounting the drive wouldn't help (round 5
    of #75). The vault's path below the source is checked first, so a drive that isn't mounted
    there is named instead, as the one to mount, for a bind of a directory onto itself too
    (/x /x) while the drive, and the directory with it, are gone."""
    drive = tmp_path / "mnt" / "backup"
    source = drive / "mail"
    source.mkdir(parents=True)
    mount_point = Path.home() / "MailArchive"
    mount_point.mkdir()
    write_fstab(fstab, drive)
    write_bind(fstab, source, mount_point, options="bind,noauto")
    mounted.add(drive)  # The drive is mounted; the noauto bind isn't.
    root = mount_point / "Mail"
    assert vault_module._unmounted(root) == vault_module._Unmounted(str(mount_point), str(source))
    with pytest.raises(VaultError) as caught:
        open_vault(root)
    assert str(caught.value) == (
        f"can't find the vault at {root}: {fstab} binds {source} at {mount_point}, and that bind "
        "isn't mounted there; mount it, then try again"
    )

    itself = drive / "x"  # Gone with the drive.
    write_fstab(fstab, drive)
    write_bind(fstab, itself, itself)
    mounted.clear()
    assert vault_module._unmounted(itself / "Mail") == vault_module._Unmounted(str(drive))


def test_a_bind_whose_source_this_user_may_not_look_up_is_refused_saying_so(
    tmp_path: Path, fstab: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the bind's source in a directory only root may enter, the bind may be mounted and
    work, but it can't be told, so it still counts as nothing mounted: the vault isn't made
    there, and account remove refuses. Each now names the source and the error, and says to give
    this user access to it, rather than to mount a drive (round 5 of #75)."""
    source = tmp_path / "srv" / "private" / "jade-mail"
    source.mkdir(parents=True)
    mount_point = Path.home() / "MailArchive"
    mount_point.mkdir()
    write_bind(fstab, source, mount_point)

    def denied(first: str, second: Path) -> bool:
        raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), first)

    monkeypatch.setattr(vault_module, "_samefile", denied)
    why = (
        f"{fstab} binds {source} at {mount_point}, but {source} can't be looked up "
        f"({os.strerror(errno.EACCES)}), so it can't be told whether that bind is mounted"
    )
    with pytest.raises(VaultError) as made:
        open_vault(mount_point, create=True)
    assert str(made.value) == (
        f"can't make the vault at {mount_point}: {why}; give this user access to it, then try again"
    )
    with pytest.raises(VaultError) as found:
        open_vault(mount_point / "Mail")
    assert str(found.value) == (
        f"can't find the vault at {mount_point / 'Mail'}: {why}; give this user access to it, "
        "then try again"
    )
    with pytest.raises(VaultError) as asked:
        archived_accounts(mount_point, strict=True)
    assert f"holds: {why}; give this user access to it, and if that vault" in str(asked.value)
    assert list(mount_point.iterdir()) == []


@pytest.mark.parametrize("code", [errno.EIO, errno.ELOOP], ids=["EIO", "ELOOP"])
def test_a_bind_whose_source_cant_be_looked_up_for_another_reason_is_refused_saying_so(
    tmp_path: Path, fstab: Path, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    """Any other error looking the bind's source up, such as EIO or ELOOP, read as the bind not
    mounted, and the refusal said to mount it, though it may be mounted and work. It can't be
    told, so it still counts as nothing mounted: the vault isn't made there, and doctor and
    account remove refuse, each naming the source and the error, as for a source this user may
    not look up, and saying to fix that (round 6 of #75)."""
    source = tmp_path / "srv" / "mail"
    source.mkdir(parents=True)
    mount_point = Path.home() / "MailArchive"
    mount_point.mkdir()
    write_bind(fstab, source, mount_point)

    def failing(first: str, second: Path) -> bool:
        raise OSError(code, os.strerror(code), first)

    monkeypatch.setattr(vault_module, "_samefile", failing)
    why = (
        f"{fstab} binds {source} at {mount_point}, but {source} can't be looked up "
        f"({os.strerror(code)}), so it can't be told whether that bind is mounted"
    )
    with pytest.raises(VaultError) as made:
        open_vault(mount_point, create=True)
    assert str(made.value) == (
        f"can't make the vault at {mount_point}: {why}; fix that, then try again"
    )
    with pytest.raises(VaultError) as found:
        open_vault(mount_point / "Mail")
    assert str(found.value) == (
        f"can't find the vault at {mount_point / 'Mail'}: {why}; fix that, then try again"
    )
    with pytest.raises(VaultError) as asked:
        archived_accounts(mount_point, strict=True)
    assert f"holds: {why}; fix that, and if that vault" in str(asked.value)
    assert list(mount_point.iterdir()) == []


def test_a_drive_that_holds_a_binds_source_is_named_before_an_error_looking_it_up(
    tmp_path: Path, fstab: Path, mounted: set[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the bind's source on an x-systemd.automount drive that won't mount, looking the
    source up fails, with ENODEV as systemd has it, rather than finding nothing there. So the
    vault's path below the source is checked first, as for a bind that isn't mounted, and the
    drive's mount point is named, as the one to mount, rather than the error (round 6 of #75).
    An error that says this user may not look the source up is named at once, since a look at
    the drive that holds it could fail the same way: the drive isn't gone into."""
    drive = tmp_path / "mnt" / "backup"
    drive.mkdir(parents=True)
    source = drive / "mail"
    mount_point = Path.home() / "MailArchive"
    mount_point.mkdir()
    write_fstab(fstab, drive, options="noauto,nofail,x-systemd.automount")
    write_bind(fstab, source, mount_point)
    mounted.add(drive)  # autofs, standing in for the drive.
    entered: list[Path] = []

    def enter(directory: Path) -> None:
        entered.append(directory)
        if directory.is_relative_to(drive):
            raise OSError(errno.ENODEV, os.strerror(errno.ENODEV))  # The drive won't mount.

    def failing(code: int) -> Callable[[str, Path], bool]:
        def samefile(first: str, second: Path) -> bool:
            raise OSError(code, os.strerror(code), first)

        return samefile

    monkeypatch.setattr(vault_module, "_enter", enter)
    monkeypatch.setattr(vault_module, "_samefile", failing(errno.ENODEV))
    assert vault_module._unmounted(mount_point / "Mail") == vault_module._Unmounted(str(drive))
    assert entered == [mount_point, drive]

    entered.clear()
    monkeypatch.setattr(vault_module, "_samefile", failing(errno.EACCES))
    denied = vault_module._Unmounted(str(mount_point), str(source), errno.EACCES)
    assert vault_module._unmounted(mount_point / "Mail") == denied
    assert entered == [mount_point]


def test_a_bind_mount_counts_only_while_its_sources_drive_is_mounted(
    tmp_path: Path, fstab: Path, mounted: set[Path], bound: Binds
) -> None:
    """A mounted bind shows its source, so the source is checked as the vault's directory is
    (round 4 of #75). Bound by hand (mount --bind, or mount -a) from a directory left on the
    internal disk under a drive's empty mount point, the bind holds that directory, so the
    drive's mount point has nothing mounted: no vault is made at the bind's mount point or in a
    folder in it, and account remove refuses, both naming the drive's mount point. Bound from
    the drive once it is mounted, the bind counts."""
    drive = tmp_path / "mnt" / "backup"
    source = drive / "mail"
    source.mkdir(parents=True)  # Left on the internal disk, under the drive's empty mount point.
    mount_point = Path.home() / "MailArchive"
    mount_point.mkdir()
    write_fstab(fstab, drive)
    write_bind(fstab, source, mount_point)
    bound[mount_point] = source  # Bound by hand, from that directory.
    for root in (mount_point, mount_point / "Mail"):
        assert vault_module._unmounted(root) == vault_module._Unmounted(str(drive))
        with pytest.raises(VaultError) as made:
            open_vault(root, create=True)
        assert f"mounts its drive at {drive}, and nothing is mounted there, so " in str(made.value)
        with pytest.raises(VaultError) as asked:
            archived_accounts(root, strict=True)
        assert f"mounts its drive at {drive}, and nothing is mounted there; " in str(asked.value)
    assert list(mount_point.iterdir()) == []
    mounted.add(drive)
    assert vault_module._unmounted(mount_point / "Mail") is None


@pytest.mark.parametrize("where", ["top", "folder"])
@pytest.mark.parametrize("option", ["bind", "rbind"])
def test_a_drive_mounted_below_a_bind_mounts_source_decides(
    tmp_path: Path,
    fstab: Path,
    mounted: set[Path],
    bound: Binds,
    option: str,
    where: str,
) -> None:
    """With a directory that holds a drive's mount point bound elsewhere, the vault can be on the
    drive through the bind: ~/data shows /srv/data, and the drive mounts at /srv/data/backup, so
    ~/data/backup is the drive's top. Only the bind's source was checked, so while the drive
    wasn't mounted, the vault was made on the internal disk (round 5 of #75). The vault's own
    path below the source decides: no vault is made at the drive's top or in a folder on it,
    and account remove refuses, both naming the drive's mount point; once the drive is mounted,
    the vault is made. The bind is mounted first, so it shows the drive mounted after it, an
    rbind or a plain bind alike (round 6 of #75)."""
    data = tmp_path / "srv" / "data"
    drive = data / "backup"
    drive.mkdir(parents=True)  # Left behind, empty, while the drive isn't mounted.
    mount_point = Path.home() / "data"
    (mount_point / "backup").mkdir(parents=True)  # The same directory, as the bind shows it.
    write_fstab(fstab, Path("/"), drive)
    write_bind(fstab, data, mount_point, options=f"{option},nofail")
    bound.mount(mount_point, data, recursive=option == "rbind")
    root = mount_point / "backup" if where == "top" else mount_point / "backup" / "MailArchive"

    assert vault_module._unmounted(root) == vault_module._Unmounted(str(drive))
    with pytest.raises(VaultError) as made:
        open_vault(root, create=True)
    assert f"mounts its drive at {drive}, and nothing is mounted there, so " in str(made.value)
    with pytest.raises(VaultError) as asked:
        archived_accounts(root, strict=True)
    assert f"mounts its drive at {drive}, and nothing is mounted there; " in str(asked.value)
    assert list((mount_point / "backup").iterdir()) == []
    mounted.add(drive)
    assert vault_module._unmounted(root) is None
    assert (open_vault(root, create=True).root / MARKER).is_file()


@pytest.mark.parametrize("where", ["top", "folder"])
def test_a_plain_bind_mounted_after_a_drive_below_its_source_doesnt_show_it(
    tmp_path: Path, fstab: Path, mounted: set[Path], bound: Binds, where: str
) -> None:
    """A plain bind mounted after a drive below its source leaves the drive out: ~/data shows
    /srv/data, but ~/data/backup is the directory the drive is mounted over, on the disk below,
    though the drive is mounted at /srv/data/backup. Only that mount point was checked, so the
    vault was made on the internal disk (round 6 of #75). The bind's view of it must be the
    drive: no vault is made, and doctor and account remove refuse, each naming the drive's
    mount point and the bind, and saying to make the bind an rbind and mount it again. Done, the
    rbind shows the drive mounted before it, and the vault is made on the drive."""
    data = tmp_path / "srv" / "data"
    drive = data / "backup"
    drive.mkdir(parents=True)
    mount_point = Path.home() / "data"
    view = mount_point / "backup"  # The drive's mount point, as the bind shows it.
    view.mkdir(parents=True)
    write_fstab(fstab, Path("/"), drive)
    write_bind(fstab, data, mount_point)
    mounted.add(drive)  # The drive is mounted first,
    bound[mount_point] = data  # and then the plain bind, which leaves it out.
    root = view if where == "top" else view / "MailArchive"
    plain = vault_module._MountPoint(str(mount_point), str(data))
    assert vault_module._unmounted(root) == vault_module._Unmounted(str(drive), unshown_by=plain)

    why = (
        f"{fstab} mounts its drive at {drive}, but the bind at {mount_point} doesn't show that "
        "drive"
    )
    remedy = f"make the bind at {mount_point} rbind in {fstab} and mount it again"
    with pytest.raises(VaultError) as made:
        open_vault(root, create=True)
    assert str(made.value) == (
        f"can't make the vault at {root}: {why}, so the vault would be made on the disk below it "
        f"instead; {remedy}, then try again"
    )
    with pytest.raises(VaultError) as found:
        open_vault(root)
    assert str(found.value) == f"can't find the vault at {root}: {why}; {remedy}, then try again"
    with pytest.raises(VaultError) as asked:
        archived_accounts(root, strict=True)
    assert f"holds: {why}; {remedy}, and if that vault is gone" in str(asked.value)
    assert list(view.iterdir()) == []

    write_fstab(fstab, Path("/"), drive)
    write_bind(fstab, data, mount_point, options="rbind,nofail")
    bound.mount(mount_point, data, recursive=True)  # Mounted again, as an rbind, after the drive.
    assert vault_module._unmounted(root) is None
    assert (open_vault(root, create=True).root / MARKER).is_file()


@pytest.mark.parametrize("code", [errno.ENOENT, errno.EIO], ids=["ENOENT", "EIO"])
def test_a_binds_view_of_a_mount_point_that_cant_be_looked_up_doesnt_show_it(
    tmp_path: Path,
    fstab: Path,
    mounted: set[Path],
    bound: Binds,
    monkeypatch: pytest.MonkeyPatch,
    code: int,
) -> None:
    """A bind's view of a drive below its source that can't be looked up, as when it isn't
    there, or for an I/O error, shows nothing there, so it can't show the drive. No vault is
    made there, in the words of a bind that doesn't show the drive, though the bind was
    mounted before the drive, and so would show it (round 7 of #75)."""
    data = tmp_path / "srv" / "data"
    drive = data / "backup"
    drive.mkdir(parents=True)
    mount_point = Path.home() / "data"
    view = mount_point / "backup"  # The drive's mount point, as the bind shows it.
    view.mkdir(parents=True)
    write_fstab(fstab, Path("/"), drive)
    write_bind(fstab, data, mount_point)
    bound[mount_point] = data  # The bind, and then the drive, which it shows,
    mounted.add(drive)
    root = view / "MailArchive"
    assert vault_module._unmounted(root) is None
    shows = vault_module._samefile

    def samefile(first: str, second: Path) -> bool:
        if Path(first) == view:  # but its view of the drive can't be looked up.
            raise OSError(code, os.strerror(code), first)
        return shows(first, second)

    monkeypatch.setattr(vault_module, "_samefile", samefile)
    plain = vault_module._MountPoint(str(mount_point), str(data))
    assert vault_module._unmounted(root) == vault_module._Unmounted(str(drive), unshown_by=plain)
    with pytest.raises(VaultError, match="doesn't show that drive, so the vault would be made"):
        open_vault(root, create=True)
    assert list(view.iterdir()) == []


def test_a_bind_below_a_binds_source_counts_only_where_that_bind_shows_it(
    tmp_path: Path, fstab: Path, bound: Binds
) -> None:
    """~/data shows /srv/data, where /srv/mail is bound at /srv/data/mail, so a vault in
    ~/data/mail is in /srv/mail. A plain bind at ~/data mounted after the one at /srv/data/mail
    leaves that one out, as it does a drive, and shows the directory it is mounted over, so no
    vault is made there, the refusal naming both binds (round 6 of #75). With the inner bind
    mounted after it, it shows that one, and the vault is made."""
    data = tmp_path / "srv" / "data"
    inner = data / "mail"
    inner.mkdir(parents=True)
    mail = tmp_path / "srv" / "mail"
    mail.mkdir()
    mount_point = Path.home() / "data"
    (mount_point / "mail").mkdir(parents=True)  # The inner bind's mount point, as ~/data shows it.
    write_fstab(fstab)
    write_bind(fstab, data, mount_point)
    write_bind(fstab, mail, inner)
    bound[inner] = mail
    bound[mount_point] = data  # Mounted after the inner bind, which it leaves out.
    root = mount_point / "mail" / "MailArchive"
    outer = vault_module._MountPoint(str(mount_point), str(data))
    unshown = vault_module._Unmounted(str(inner), str(mail), unshown_by=outer)
    assert vault_module._unmounted(root) == unshown
    with pytest.raises(VaultError) as made:
        open_vault(root, create=True)
    assert str(made.value) == (
        f"can't make the vault at {root}: {fstab} binds {mail} at {inner}, but the bind at "
        f"{mount_point} doesn't show that bind, so the vault would be made on the disk below it "
        f"instead; make the bind at {mount_point} rbind in {fstab} and mount it again, then try "
        "again"
    )
    assert not root.exists()

    bound[inner] = mail  # Mounted again, after the one at ~/data, which then shows it.
    assert vault_module._unmounted(root) is None
    assert (open_vault(root, create=True).root / MARKER).is_file()


def test_a_refusal_for_a_bind_that_leaves_a_mount_point_out_suits_the_binds_kind(
    fstab: Path,
) -> None:
    """A plain bind mounted again still leaves out what is mounted below its source, so for one,
    the refusal says to make it an rbind in fstab and mount it again. An rbind takes that along
    when it is mounted, and leaves it out only when it was mounted first without shared
    propagation, so for one, it says to mount it again (round 6 of #75)."""
    plain = vault_module._MountPoint("/home/jade/data", "/srv/data")
    rbind = vault_module._MountPoint("/home/jade/data", "/srv/data", recursive=True)
    unshown = vault_module._Unmounted("/srv/data/backup", unshown_by=plain)
    assert unshown.remedy == f"make the bind at /home/jade/data rbind in {fstab} and mount it again"
    unshown = vault_module._Unmounted("/srv/data/backup", unshown_by=rbind)
    assert unshown.remedy == "mount the bind at /home/jade/data again"


def test_a_loop_of_bind_mounts_ends(
    tmp_path: Path,
    fstab: Path,
    mounted: set[Path],
    bound: Binds,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each bind followed is set aside, so two binds that are each other's source end after
    two, and what holds them decides (round 4 of #75): here, a drive's mount point."""
    drive = tmp_path / "mnt" / "backup"
    first, second = drive / "first", drive / "second"
    first.mkdir(parents=True)
    second.mkdir()
    write_fstab(fstab, drive)
    write_bind(fstab, second, first)
    write_bind(fstab, first, second)
    bound.update({first: second, second: first})
    asked: list[Path] = []
    fake = vault_module._samefile

    def samefile(source: str, mount_point: Path) -> bool:
        asked.append(Path(mount_point))
        return fake(source, mount_point)

    monkeypatch.setattr(vault_module, "_samefile", samefile)
    assert vault_module._unmounted(first / "MailArchive") == vault_module._Unmounted(str(drive))
    assert asked == [first, second]
    mounted.add(drive)
    assert vault_module._unmounted(first / "MailArchive") is None


@pytest.mark.parametrize("binds", [vault_module._BIND_DEPTH, vault_module._BIND_DEPTH + 1])
def test_a_chain_of_bind_mounts_is_followed_only_so_far(
    tmp_path: Path, fstab: Path, bound: Binds, binds: int
) -> None:
    """A bind's source may be another bind's mount point, and so on. Up to _BIND_DEPTH binds
    are followed, farther than any real chain goes; past that, nothing counts as mounted, so no
    chain is followed for ever (round 4 of #75)."""
    points = [tmp_path / f"bind{number}" for number in range(binds + 1)]
    for point in points:
        point.mkdir()
    write_fstab(fstab)
    for mount_point, source in itertools.pairwise(points):
        write_bind(fstab, source, mount_point)
        bound[mount_point] = source
    unbound = vault_module._Unmounted(str(points[-2]), str(points[-1]))  # The last bind's.
    deepest = None if binds == vault_module._BIND_DEPTH else unbound
    assert vault_module._unmounted(points[0] / "MailArchive") == deepest


def test_the_real_mount_checks_tell_a_drive_from_a_directory(tmp_path: Path, fstab: Path) -> None:
    """Only the files are the test's: os.path.ismount(), os.path.samefile() and the look inside
    run for real (the review of #75). /dev has a file system of its own on macOS and Linux
    alike; a directory in tmp_path has none. A bind's source that is a link to its mount point
    is the same directory; another directory isn't."""
    assert vault_module._ismount is os.path.ismount
    assert vault_module._samefile is os.path.samefile
    mount_point = tmp_path / "mnt" / "backup"
    mount_point.mkdir(parents=True)
    write_fstab(fstab, Path("/dev"), mount_point)
    assert vault_module._unmounted(Path("/dev") / "MailArchive") is None
    assert vault_module._unmounted(mount_point / "MailArchive") == vault_module._Unmounted(
        str(mount_point)
    )

    target = Path.home() / "MailArchive"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target, target_is_directory=True)
    write_bind(fstab, link, target)
    assert vault_module._unmounted(target / "Mail") is None
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    write_fstab(fstab, Path("/dev"), mount_point)
    write_bind(fstab, elsewhere, target)
    assert vault_module._unmounted(target / "Mail") == vault_module._Unmounted(
        str(target), str(elsewhere)
    )
    write_fstab(fstab, Path("/dev"), mount_point)  # A bind from below a drive that isn't
    write_bind(fstab, mount_point / "mail", target)  # mounted, for real, names the drive.
    assert vault_module._unmounted(target / "Mail") == vault_module._Unmounted(str(mount_point))


def test_a_writer_makes_nothing_where_the_vaults_marker_is_gone(
    vault: Vault, vault_db: sqlite3.Connection, tmp_path: Path
) -> None:
    """As in the mount point a drive leaves behind, empty, once it is unmounted from under a
    vault at its top: the writer, which makes a folder's directories, stops with VaultGone and
    makes none of them on the disk below (#66)."""
    place = vault_folder(vault_db, vault, ACCOUNT, "INBOX", "/")
    vault.root.rename(tmp_path / "drive")
    vault.root.mkdir()

    with pytest.raises(VaultGone) as caught:
        FolderWriter(vault, place)

    assert str(caught.value) == (
        f"the vault's marker, {vault.root / MARKER}, is gone, as when the vault's drive is no "
        f"longer mounted at {vault.root}; is its drive connected and mounted?"
    )
    assert list(vault.root.iterdir()) == []


U_LABEL = "mail.b" + chr(0xFC) + "cher.example"


@pytest.mark.parametrize(
    ("recorded", "given", "same"),
    [
        ("mail.work.example", "MAIL.Work.Example", True),
        ("mail.work.example", "mail.work.example.", True),
        ("mail.work.example", " mail.work.example ", True),
        (U_LABEL, "mail.xn--bcher-kva.example", True),
        (U_LABEL, "mail.bu" + chr(0x308) + "cher.example", True),
        ("mail.stra" + chr(0xDF) + "e.example", "MAIL.STRASSE.EXAMPLE", True),
        ("mail.work.example", "mail.work.example..", False),
        ("mail.work.example", "imap.work.example", False),
        ("imap.gmail.com", "imap.googlemail.com", False),
    ],
    ids=[
        "letter case",
        "trailing dot",
        "spaces",
        "punycode",
        "decomposed",
        "sharp s",
        "two dots",
        "another server",
        "another name for one server",
    ],
)
def test_a_server_name_compares_as_the_connection_spells_it(
    recorded: str, given: str, same: bool
) -> None:
    """Python's connection encodes a name through IDNA, so spellings it makes one are one;
    names only the server knows are one stay apart (D7: never mix two accounts' mail)."""
    assert RetiredAccount(ACCOUNT, recorded, "jade", 0).matches(given, "jade") is same


@pytest.mark.parametrize("username", ["Jade", "ja.de", "jade ", "jade@work.example"])
def test_a_user_name_must_be_exactly_the_recorded_one(username: str) -> None:
    """A server may tell user names apart by case, dots or spaces, so only the same one is."""
    assert not RetiredAccount(ACCOUNT, "mail.work.example", "jade", 0).matches(
        "mail.work.example", username
    )


def test_a_retirement_keeps_its_first_record(vault: Vault, vault_db: sqlite3.Connection) -> None:
    """Retired again under another spelling of its server, it keeps the first spelling; for
    another user or server, it refuses, so the record of where the mail came from stays."""
    first = retire_account(vault.root, ACCOUNT, host="mail.work.example", username="jade")
    again = retire_account(vault.root, ACCOUNT, host="MAIL.work.example.", username="jade")
    assert (again.host, again.username) == ("mail.work.example", "jade")
    for host, username in (("imap.other.example", "jade"), ("mail.work.example", "Jade")):
        with pytest.raises(VaultError, match="its id is retired already, for user 'jade'"):
            retire_account(vault.root, ACCOUNT, host=host, username=username)
    assert retired_accounts(vault.root)[ACCOUNT].host == first.host


def test_a_retirement_records_the_accounts_address(
    vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """vault.db keeps the address the account's entry wrote, as it wrote it, beside the server
    and login its mail came from, for search's "me" (#223). Retired again, the record takes the
    address given then, and keeps its own when none is given; refused, it stays as it was."""
    first = retire_account(
        vault.root, ACCOUNT, host="mail.work.example", username="jade", email="Jade@Work.example"
    )
    assert first.email == "Jade@Work.example"
    assert retired_accounts(vault.root) == {ACCOUNT: first}
    again = retire_account(
        vault.root, ACCOUNT, host="mail.work.example", username="jade", email="jade.n@work.example"
    )
    assert (again.username, again.email) == ("jade", "jade.n@work.example")
    assert retired_accounts(vault.root) == {ACCOUNT: again}
    kept = retire_account(vault.root, ACCOUNT, host="mail.work.example", username="jade")
    assert kept.email == "jade.n@work.example"
    assert retired_accounts(vault.root) == {ACCOUNT: kept}
    with pytest.raises(VaultError, match="its id is retired already"):
        retire_account(vault.root, ACCOUNT, host="h", username="u", email="other@else.example")
    assert retired_accounts(vault.root) == {ACCOUNT: kept}


def test_a_vault_db_from_before_addresses_reads_its_retirements_with_none(
    vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A vault.db made before vault migration 0013 (#223), which loading the config reads before
    anything migrates it, lists each retired account with no address, and stays at its version.
    Opened, it is migrated, and its records still have none: nothing tells what it was."""
    retire_account(
        vault.root, ACCOUNT, host="mail.work.example", username="jade", email="jade@work.example"
    )
    migrations = load_migrations(VAULT)
    (number,) = [each.number for each in migrations if each.name == "retired_addresses"]
    migrate(vault_db, migrations, number - 1)

    (record,) = retired_accounts(vault.root).values()

    assert (record.account, record.host, record.username) == (ACCOUNT, "mail.work.example", "jade")
    assert record.email is None
    assert schema_version(vault_db) == number - 1
    with closing(vault.open_db()) as opened:
        assert schema_version(opened) == len(migrations)
    assert retired_accounts(vault.root) == {ACCOUNT: record}


@pytest.mark.parametrize(
    "change",
    [
        "DROP TABLE retired_accounts",
        "ALTER TABLE messages DROP COLUMN missing_since",
        "DROP INDEX folders_by_levels",  # As 870c477's 0001, unique on every row's levels.
    ],
    ids=["table", "column", "index"],
)
def test_a_vault_db_from_an_earlier_build_is_refused_with_advice(
    vault: Vault, vault_db: sqlite3.Connection, change: str
) -> None:
    """Migration 0001 changed before release; such a vault.db is moved aside and rebuilt."""
    vault_db.execute(change)
    vault_db.commit()
    with pytest.raises(VaultError, match="earlier build of mail-archive") as caught:
        vault.open_db()
    assert "rebuild-index" in str(caught.value)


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
    """F_FULLFSYNC where it exists, as on macOS, else fsync(); the directory opened O_RDONLY, as
    a directory only, so that a FIFO put in its place is refused rather than waited on (#215)."""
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
    assert ("open cur", os.O_RDONLY | os.O_DIRECTORY) in calls
    flushes = [call for call in calls if call == ("fcntl", full) or call[0] == "fsync"]
    if full is not None:
        assert flushes == [("fcntl", full)] * 2
    else:
        assert [name for name, _ in flushes] == ["fsync", "fsync"]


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


# --- Reading a file, as a regular file only (#215) --------------------------------------------

#: The ways a vault or bin file is read, each as a call on a path.
READS: dict[str, Callable[[Path], object]] = {
    "read_file": read_file,
    "sha256_file": sha256_file,
    "sha256_file of a length": lambda path: sha256_file(path, size=len(PLAIN)),
    "size_and_sha256": size_and_sha256,
}


def opened_on(path: Path) -> int:
    """Count this process's open descriptors on a file or directory, as /dev/fd lists them."""
    found, count = os.lstat(path), 0
    for name in os.listdir("/dev/fd"):
        try:
            count += os.path.samestat(os.fstat(int(name)), found)
        except OSError:
            continue  # Closed since it was listed, as the listing's own descriptor is.
    return count


@pytest.mark.parametrize("read", list(READS))
def test_a_fifo_where_a_file_is_read_is_refused_at_once(read: str, tmp_path: Path) -> None:
    """A FIFO where a vault or bin file was, as another program may put one, is refused at once
    as not a regular file, rather than waited on until something opens it for writing (#215,
    acceptance criterion 2)."""
    fifo = tmp_path / "1-1:2,S.eml"
    os.mkfifo(fifo)

    with pytest.raises(NotRegularFile, match="not a regular file") as refused:
        at_once(lambda: READS[read](fifo), fifo)

    assert refused.value.filename == str(fifo)


@pytest.mark.parametrize("read", list(READS))
def test_a_directory_where_a_file_is_read_leaves_no_descriptor_open(
    read: str, tmp_path: Path
) -> None:
    """A directory where a file was is refused as not a regular file, and the descriptor that
    found it so is closed: none is open on it after 20 tries, as none was before, where
    os.fdopen() left one open each time (#215, acceptance criterion 3)."""
    directory = tmp_path / "1-1:2,S.eml"
    directory.mkdir()
    before = opened_on(directory)

    for _ in range(20):
        with pytest.raises(NotRegularFile):
            READS[read](directory)

    assert opened_on(directory) == before == 0


@pytest.mark.parametrize("there", ["symbolic link", "directory", "directory unreadable"])
def test_what_isnt_a_regular_file_is_refused_as_such(there: str, tmp_path: Path) -> None:
    """A symbolic link, which the open itself refuses (ELOOP), and a directory this user may
    not read, which it refuses too (EACCES), are told from a regular file that can't be opened
    by what is there, and refused as not regular files (#215)."""
    path = tmp_path / "1-1:2,S.eml"
    if there == "symbolic link":
        (tmp_path / "real.eml").write_bytes(PLAIN)
        path.symlink_to(tmp_path / "real.eml")
    else:
        path.mkdir(mode=0o000 if there == "directory unreadable" else 0o700)
    try:
        for each in READS.values():
            with pytest.raises(NotRegularFile, match="not a regular file"):
                each(path)
    finally:
        if path.is_dir():
            path.chmod(0o700)


def test_a_regular_file_that_cant_be_opened_isnt_taken_for_another_thing(tmp_path: Path) -> None:
    """A regular file this user may not read fails as it is, with the system's reason, not as a
    file that isn't regular: only what is there decides that (#215)."""
    path = tmp_path / "1-1:2,S.eml"
    path.write_bytes(PLAIN)
    path.chmod(0o000)
    try:
        if os.access(path, os.R_OK):
            pytest.skip("this user can read a file it has no permission for")
        for each in READS.values():
            with pytest.raises(PermissionError):
                each(path)
    finally:
        path.chmod(0o600)


def test_a_file_hashed_against_a_length_is_read_no_further_than_one_byte_more(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hashed against the length its row records, a file of another length isn't read at all,
    and one that grew after its length was read is read no further than that length and one
    byte, and gives no sha256 (#215)."""
    path = tmp_path / "1-1:2,S.eml"
    path.write_bytes(PLAIN)
    looked = path.stat()
    real_read, real_fstat = os.read, os.fstat
    read: list[int] = []

    def counting(descriptor: int, count: int) -> bytes:
        data = real_read(descriptor, count)
        if os.path.samestat(real_fstat(descriptor), looked):
            read.append(len(data))
        return data

    monkeypatch.setattr(vault_module.os, "read", counting)
    assert sha256_file(path, size=len(PLAIN)) == _sha(PLAIN)
    assert sum(read) == len(PLAIN)
    read.clear()
    assert sha256_file(path, size=len(PLAIN) - 1) is None
    assert read == []

    def shorter(descriptor: int) -> os.stat_result:  # As it was when its length was read.
        found = real_fstat(descriptor)
        if not os.path.samestat(found, looked):
            return found
        return os.stat_result((*found[:6], 10, *found[7:10]))

    monkeypatch.setattr(vault_module.os, "fstat", shorter)
    assert sha256_file(path, size=10) is None
    assert sum(read) == 11


@pytest.mark.parametrize("since", ["grew", "shrank"])
def test_a_files_length_and_sha256_are_of_the_same_bytes(
    since: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file's length and sha256 are taken from one descriptor: the length its fstat gives,
    and the sha256 of exactly that many bytes, read through it. One whose length changed after
    that fstat gives neither, rather than one length with the sha256 of other bytes: one that
    grew is read no further than that length and one byte more (#309)."""
    path = tmp_path / "1-1:2,S.eml"
    path.write_bytes(PLAIN)
    looked = path.stat()
    real_read, real_fstat = os.read, os.fstat
    read: list[int] = []

    def counting(descriptor: int, count: int) -> bytes:
        data = real_read(descriptor, count)
        if os.path.samestat(real_fstat(descriptor), looked):
            read.append(len(data))
        return data

    monkeypatch.setattr(vault_module.os, "read", counting)
    assert size_and_sha256(path) == (len(PLAIN), _sha(PLAIN))
    assert sum(read) == len(PLAIN)
    read.clear()
    length = 10 if since == "grew" else len(PLAIN) + 10

    def as_it_was(descriptor: int) -> os.stat_result:  # When its length was read.
        found = real_fstat(descriptor)
        if not os.path.samestat(found, looked):
            return found
        return os.stat_result((*found[:6], length, *found[7:10]))

    monkeypatch.setattr(vault_module.os, "fstat", as_it_was)
    assert size_and_sha256(path) is None
    assert sum(read) == (11 if since == "grew" else len(PLAIN))


@pytest.mark.parametrize("there", ["FIFO", "directory", "symbolic link"])
def test_a_file_already_in_cur_that_isnt_a_plain_one_is_a_conflict(
    there: str, writer: FolderWriter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Something other than a plain file where a file in cur/ was fails the message as a
    conflict, at once and as before. A FIFO or a directory swapped in just after the writer
    looked at the file is found by the descriptor it reads through, so a FIFO is never waited
    on while the vault's lock is held; a symbolic link, which that open refuses, by what is there
    (#215, acceptance criterion 2)."""
    writer.write("1-1:2,.eml", PLAIN, _sha(PLAIN))
    path = writer.directory / "cur" / "1-1:2,.eml"
    looked = path.lstat()  # What a look by its name found: the whole file.
    path.rename(writer.directory / "aside.eml")
    if there == "FIFO":
        os.mkfifo(path)
    elif there == "directory":
        path.mkdir()
    else:
        path.symlink_to(writer.directory / "aside.eml")
    lstat = os.lstat

    def as_it_was(target: str | Path, *args: object, **options: object) -> os.stat_result:
        return looked if Path(os.fsdecode(target)) == path else lstat(target, *args, **options)

    if there != "symbolic link":  # It came after the look, which saw the file.
        monkeypatch.setattr(vault_module.os, "lstat", as_it_was)
    with pytest.raises(WriteConflict, match="isn't a plain file"):
        at_once(lambda: writer.write("1-1:2,S.eml", PLAIN, _sha(PLAIN)), path)

    assert not stat.S_ISREG(lstat(path).st_mode)  # Left as it is.


def test_verification_rereads_the_file(writer: FolderWriter) -> None:
    """A file whose bytes differ from those fetched fails, and stays where it is.

    This shows that verify() reads the file again; whether that read reaches the disk, rather
    than the system's cache, is the next test's, and only a disk image can show the media
    itself (the pull request for #4 says how it was checked on HFS+).
    """
    written = writer.write("1-1:2,.eml", PLAIN, _sha(PLAIN))
    (writer.directory / "cur" / "1-1:2,.eml").write_bytes(PLAIN.replace(b"river", b"rover"))
    with pytest.raises(VerificationError, match="reads back"):
        writer.verify(written)
    assert (writer.directory / "cur" / "1-1:2,.eml").exists()


@pytest.mark.parametrize("system", ["macOS", "Linux"])
def test_files_are_written_out_of_the_cache_so_verification_reads_the_disk(
    writer: FolderWriter, monkeypatch: pytest.MonkeyPatch, system: str
) -> None:
    """F_NOCACHE before writing on macOS, POSIX_FADV_DONTNEED once flushed on Linux, and the
    file linked into cur/, its tmp/ name gone, before it closes.

    Without the first two, the re-read that verifies a file comes from the pages just written,
    still in the cache, and a disk that lost or changed the bytes would pass. Disk images of
    HFS+, exFAT, FAT32 and APFS showed the third: a small file placed after it closed had its
    pages cached again.
    """
    calls: list[tuple[str, int, int]] = []
    real_fcntl = fcntl.fcntl
    real_link, real_unlink = vault_module.os.link, vault_module.os.unlink
    nocache, full = 48, 51

    def recording_link(source: object, target: object, **kwargs: object) -> None:
        calls.append(("link", -1, 0))
        real_link(source, target, **kwargs)  # type: ignore[arg-type]

    def recording_unlink(path: object, **kwargs: object) -> None:
        calls.append(("unlink", -1, 0))
        real_unlink(path, **kwargs)  # type: ignore[arg-type]

    def recording_fcntl(fd: int, command: int, *args: object) -> object:
        calls.append(("fcntl", fd, command))
        return 0 if command == nocache else real_fcntl(fd, fcntl.F_GETFD)

    def recording_fadvise(fd: int, offset: int, length: int, advice: int) -> None:
        calls.append(("fadvise", fd, advice))

    real_fdopen = vault_module.os.fdopen

    class Recording:
        """A file whose writes are noted, with its descriptor."""

        def __init__(self, file: object, fd: int) -> None:
            self._file, self._fd = file, fd

        def __getattr__(self, name: str) -> object:
            return getattr(self._file, name)

        def __enter__(self) -> Recording:
            self._file.__enter__()  # type: ignore[attr-defined]
            return self

        def __exit__(self, *exc_info: object) -> None:
            calls.append(("close", self._fd, 0))
            self._file.__exit__(*exc_info)  # type: ignore[attr-defined]

        def write(self, data: bytes) -> int:
            calls.append(("write", self._fd, len(data)))
            return self._file.write(data)  # type: ignore[attr-defined]

    def recording_fdopen(fd: int, *args: object, **kwargs: object) -> Recording:
        return Recording(real_fdopen(fd, *args, **kwargs), fd)

    monkeypatch.setattr(vault_module.fcntl, "fcntl", recording_fcntl)
    monkeypatch.setattr(vault_module.fcntl, "F_FULLFSYNC", full, raising=False)
    monkeypatch.setattr(vault_module.os, "fdopen", recording_fdopen)
    monkeypatch.setattr(vault_module.os, "link", recording_link)
    monkeypatch.setattr(vault_module.os, "unlink", recording_unlink)
    if system == "macOS":
        monkeypatch.setattr(vault_module.fcntl, "F_NOCACHE", nocache, raising=False)
        monkeypatch.delattr(vault_module.os, "posix_fadvise", raising=False)
    else:
        monkeypatch.delattr(vault_module.fcntl, "F_NOCACHE", raising=False)
        monkeypatch.setattr(vault_module.os, "posix_fadvise", recording_fadvise, raising=False)
        monkeypatch.setattr(vault_module.os, "POSIX_FADV_DONTNEED", 4, raising=False)

    writer.write("1-1:2,.eml", PLAIN, _sha(PLAIN))

    (fd,) = {fd for kind, fd, _ in calls if kind == "write"}
    steps = [(kind, value) for kind, used, value in calls if used in (fd, -1)]
    if system == "macOS":
        cached = [("fcntl", nocache), ("write", len(PLAIN)), ("fcntl", full)]
    else:
        cached = [("write", len(PLAIN)), ("fcntl", full), ("fadvise", 4)]
    assert steps == [*cached, ("link", 0), ("unlink", 0), ("close", 0)]
    assert _cur(writer) == {"1-1:2,.eml": PLAIN}
    assert list((writer.directory / "tmp").iterdir()) == []


def test_a_file_system_that_refuses_the_cache_rules_still_gets_the_file(
    writer: FolderWriter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F_NOCACHE and fadvise are requests: refused, the file is still written and flushed."""
    real_fcntl = fcntl.fcntl

    def refusing(fd: int, command: int, *args: object) -> object:
        if command == getattr(fcntl, "F_NOCACHE", None):
            raise OSError(errno.ENOTSUP, "not here")
        return real_fcntl(fd, command, *args)

    def refusing_fadvise(*args: object) -> None:
        raise OSError(errno.ENOSYS, "not here")

    monkeypatch.setattr(vault_module.fcntl, "fcntl", refusing)
    monkeypatch.setattr(vault_module.os, "posix_fadvise", refusing_fadvise, raising=False)
    monkeypatch.setattr(vault_module.os, "POSIX_FADV_DONTNEED", 4, raising=False)
    written = writer.write("1-1:2,.eml", PLAIN, _sha(PLAIN))
    writer.sync()
    writer.verify(written)
    assert _cur(writer) == {"1-1:2,.eml": PLAIN}


def test_an_io_error_from_f_fullfsync_is_a_failed_flush(
    writer: FolderWriter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a file system that can't do F_FULLFSYNC falls back to fsync(); EIO raises."""
    fsynced: list[int] = []

    def failing(fd: int, command: int, *args: object) -> object:
        if command == 51:
            raise OSError(errno.EIO, "Input/output error")
        return 0

    monkeypatch.setattr(vault_module.fcntl, "F_FULLFSYNC", 51, raising=False)
    monkeypatch.setattr(vault_module.fcntl, "fcntl", failing)
    monkeypatch.setattr(vault_module.os, "fsync", fsynced.append)
    with pytest.raises(OSError, match="Input/output"):
        writer.write("1-1:2,.eml", PLAIN, _sha(PLAIN))
    assert fsynced == []
    assert _cur(writer) == {}
    assert list((writer.directory / "tmp").iterdir()) == []


def test_a_file_found_already_in_cur_is_flushed_before_it_is_relied_on(
    vault: Vault, vault_db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A crash between a link and the flush of cur/ leaves a name that may not last; a rerun
    that finds the file flushes cur/ again before vault.db records it."""
    place = vault_folder(vault_db, vault, ACCOUNT, "INBOX", "/")
    FolderWriter(vault, place).write("1-1:2,.eml", PLAIN, _sha(PLAIN))  # And then a crash.
    rerun = FolderWriter(vault, place)
    flushed: list[str] = []
    real = vault_module.fsync_directory
    monkeypatch.setattr(
        vault_module, "fsync_directory", lambda path: (flushed.append(Path(path).name), real(path))
    )
    found = rerun.write("1-1:2,S.eml", PLAIN, _sha(PLAIN))
    assert not found.new
    rerun.sync()
    assert flushed == ["cur"]
    data = rerun.read(found.name)
    flushed.clear()
    assert rerun.accept(found.name, data) == found
    rerun.sync()
    assert flushed == ["cur"]


def test_opening_a_writer_removes_what_interrupted_writes_left(
    vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A file left in tmp/ never reached cur/, so it goes; Finder's files stay."""
    place = vault_folder(vault_db, vault, ACCOUNT, "INBOX", "/")
    tmp = FolderWriter(vault, place).directory / "tmp"
    (tmp / "0123abcd-1-1:2,.eml").write_bytes(PLAIN[:40])
    (tmp / "0123456789abcdef-1-2:2,.eml").write_bytes(PLAIN[:40])
    (tmp / ".DS_Store").write_bytes(b"\x00")
    writer = FolderWriter(vault, place)
    assert (writer.removed, writer.kept) == (2, [])
    assert sorted(path.name for path in tmp.iterdir()) == [".DS_Store"]


def test_a_temporary_file_whose_name_is_in_cur_is_left_and_reported(
    vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """After a crash in a rename on exFAT or FAT32 it could share cur/'s file's data, or on a
    shared drive be another machine's write: removing it could cost that file."""
    place = vault_folder(vault_db, vault, ACCOUNT, "INBOX", "/")
    writer = FolderWriter(vault, place)
    writer.write("1-1:2,.eml", PLAIN, _sha(PLAIN))
    tmp = writer.directory / "tmp"
    left = tmp / "0123456789abcdef-1-1:2,.eml"
    left.write_bytes(PLAIN)

    again = FolderWriter(vault, place)

    assert (again.removed, again.kept) == (0, [left])
    assert left.read_bytes() == PLAIN
    assert _cur(again) == {"1-1:2,.eml": PLAIN}


def test_a_second_hard_link_left_in_tmp_is_removed(
    vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A crash between the link into cur/ and the removal of the tmp/ name leaves two names for
    one file; the tmp/ one can go, and the file stays."""
    place = vault_folder(vault_db, vault, ACCOUNT, "INBOX", "/")
    writer = FolderWriter(vault, place)
    writer.write("1-1:2,.eml", PLAIN, _sha(PLAIN))
    os.link(
        writer.directory / "cur" / "1-1:2,.eml",
        writer.directory / "tmp" / ("f" * 16 + "-1-1:2,.eml"),
    )

    again = FolderWriter(vault, place)

    assert (again.removed, again.kept) == (1, [])
    assert list((writer.directory / "tmp").iterdir()) == []
    assert _cur(again) == {"1-1:2,.eml": PLAIN}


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


def test_nothing_is_written_into_an_account_directory_renamed_in_case(
    vault: Vault, vault_db: sqlite3.Connection, cache: sqlite3.Connection
) -> None:
    """doctor and rebuild-index know an account's directory only by its id, so mail written
    into one renamed would be lost to them: archive fails its messages, saying to rename it
    back, and nothing goes in it, on a case-insensitive disk or beside it on another."""
    server = FakeImapServer()
    server.add_message("INBOX", PLAIN)
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    (vault.maildir / ACCOUNT).rename(vault.maildir / "Work")
    server.add_message("INBOX", INVOICE)
    sync(server, cache)

    result = archive(server, cache, vault, vault_db)

    assert result is not None and (result.archived, result.failed) == (0, 1)
    assert "renamed in letter case" in result.problems[0][2]
    assert "rename it back to work" in result.problems[0][2]
    assert sorted(path.name for path in vault.maildir.iterdir()) == ["Work"]
    assert len(list((vault.maildir / "Work" / "INBOX" / "cur").iterdir())) == 1
    (vault.maildir / "Work").rename(vault.maildir / ACCOUNT)
    again = archive(server, cache, vault, vault_db)
    assert again is not None and again.archived == 1
    assert doctor(vault, vault_db).problems == 0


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
    """Nothing in the vault changes when doctor runs, whatever it finds, a folder it can't read
    included (#218): each file's and directory's inode, size, modification time and bytes, and
    vault.db's rows."""
    inbox = vault.maildir / ACCOUNT / "INBOX" / "cur"
    sorted(inbox.iterdir())[0].write_bytes(b"changed")
    before = on_disk(vault)
    rows = vault_db.execute("SELECT * FROM messages ORDER BY id").fetchall()
    with out_of_sight(vault.maildir / ACCOUNT / "Archive" / "cur"):
        doctor(vault, vault_db)
    assert on_disk(vault) == before
    assert vault_db.execute("SELECT * FROM messages ORDER BY id").fetchall() == rows


@contextmanager
def unreadable_file(path: Path) -> Iterator[None]:
    """Take away this user's permission to read a file, for real, then give it back; skip where
    this user can read it anyway, as root can."""
    before = stat.S_IMODE(path.stat().st_mode)
    path.chmod(0o000)
    try:
        try:
            os.close(os.open(path, os.O_RDONLY))
        except PermissionError:
            pass
        else:
            pytest.skip("this user can read a file it has no permission for")
        yield
    finally:
        path.chmod(before)


#: Where each case of the tests below can't read, under Maildir/work/, with how many of the
#: files vault.db records it hides: those can't be told missing.
UNREAD = {
    "maildir": ("", 4),
    "account": ("work", 4),
    "folder": ("work/INBOX", 2),
    "cur": ("work/INBOX/cur", 2),
    "listing": ("work/INBOX/cur", 2),  # Searched, but not listed: mode 0300.
    "parent": ("work/Archive", 2),  # Its subfolder's directory with it.
    "other": ("work/INBOX/cur/notes", 0),  # A directory the vault doesn't make.
}


@pytest.fixture
def nested(
    archived: FakeImapServer, cache: sqlite3.Connection, vault: Vault, vault_db: sqlite3.Connection
) -> FakeImapServer:
    """The archived vault, with a fourth message in a subfolder of Archive, Archive/2025.

    Returns:
        The server.
    """
    archived.add_folder("Archive/2025")
    archived.add_message("Archive/2025", note(5))
    sync(archived, cache)
    result = archive(archived, cache, vault, vault_db)
    assert result is not None and result.archived == 1
    return archived


@pytest.mark.parametrize("where", [*UNREAD, "file"])
def test_doctor_carries_on_past_what_it_cant_read(
    where: str, nested: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A directory under Maildir/ this user may not list, or a file it may not read, is named
    with the system's reason and counted as a problem, and doctor checks the rest (#218). The
    files vault.db records under such a directory are counted with it, and none is missing: a
    folder's cur/, a folder with its subfolders, an account, or Maildir/ itself. One the vault
    doesn't make hides none of them."""
    if where == "file":
        file = sorted((vault.maildir / ACCOUNT / "INBOX" / "cur").iterdir())[0]
        with unreadable_file(file):
            report = doctor(vault, vault_db)
        named, hidden, checked = file.relative_to(vault.root).as_posix(), 0, 3
    else:
        below, hidden = UNREAD[where]
        directory = vault.maildir / below
        if where == "other":
            directory.mkdir()
            (directory / "mine.txt").write_text("not mail")
        with out_of_sight(directory, 0o300 if where == "listing" else 0o000):
            report = doctor(vault, vault_db)
        named, checked = directory.relative_to(vault.root).as_posix(), 4 - hidden

    assert report.unreadable == [(named, "Permission denied", hidden)]
    assert (report.missing, report.changed, report.orphans) == ([], [], [])
    assert (report.files, report.problems) == (checked, 1)


@pytest.mark.parametrize("where", list(UNREAD))
def test_rebuild_index_stops_at_a_directory_it_cant_list_and_changes_nothing(
    where: str, nested: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """rebuild-index marks a row missing when it finds no file for it, and a missing row is no
    copy, so the next archive would fetch its message again: a directory under Maildir/ it can't
    list stops it, as it always has, with the system's error, before it changes anything (#218).
    No row is marked missing."""
    below, _ = UNREAD[where]
    directory = vault.maildir / below
    if where == "other":
        directory.mkdir()
    before = vault_db.execute("SELECT * FROM messages ORDER BY id").fetchall()
    folders = vault_db.execute("SELECT * FROM folders ORDER BY id").fetchall()
    changes = vault_db.total_changes

    with (
        out_of_sight(directory, 0o300 if where == "listing" else 0o000),
        pytest.raises(PermissionError) as stopped,
    ):
        rebuild_index(vault, vault_db)

    assert stopped.value.filename == str(directory)
    assert vault_db.total_changes == changes
    assert vault_db.execute("SELECT * FROM messages ORDER BY id").fetchall() == before
    assert vault_db.execute("SELECT * FROM folders ORDER BY id").fetchall() == folders
    assert doctor(vault, vault_db).problems == 0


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
        assert (report.changed, report.missing, report.skipped) == ([], [], [])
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


def test_rebuild_index_follows_the_files_and_keeps_every_record(
    archived: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """New flags in a ;2, name, a changed file, a missing file and a stray one: no row goes.

    The changed file keeps the sha256 of the bytes the server sent, so doctor still reports it,
    and the missing one keeps its row, marked missing, with the job item that archived it.
    """
    vault_db.execute("UPDATE messages SET archived_at = 99, labels = '[\"kept\"]'")
    sent = dict(vault_db.execute("SELECT file_name, sha256 FROM messages").fetchall())
    inbox = vault.maildir / ACCOUNT / "INBOX" / "cur"
    seen, newsletter = sorted(inbox.iterdir())
    renamed = inbox / seen.name.replace(":2,S", ";2,FS")
    seen.rename(renamed)
    newsletter.write_bytes(newsletter.read_bytes() + b"\r\n")
    (missing,) = (vault.maildir / ACCOUNT / "Archive" / "cur").iterdir()
    missing.unlink()
    (inbox / "README").write_text("not mail")
    when = datetime(2026, 10, 31, 12, 0, tzinfo=UTC)

    report = rebuild_index(vault, vault_db, clock=lambda: when)

    assert report.files == 2
    assert report.changed == [newsletter.relative_to(vault.root).as_posix()]
    assert report.missing == [missing.relative_to(vault.root).as_posix()]
    assert report.skipped == [f"{MAILDIR}/{ACCOUNT}/INBOX/cur/README"]
    assert report.problems == 3
    rows = vault_db.execute(
        "SELECT file_name, archived_at, labels, sha256, missing_since FROM messages ORDER BY id"
    ).fetchall()
    assert sorted(rows) == sorted(
        [
            (renamed.name, 99, '["kept"]', sent[seen.name], None),
            (newsletter.name, 99, '["kept"]', sent[newsletter.name], None),
            (missing.name, 99, '["kept"]', sent[missing.name], int(when.timestamp())),
        ]
    )
    linked = vault_db.execute("SELECT count(*) FROM job_items WHERE message IS NOT NULL")
    assert linked.fetchone() == (3,)
    parsed = parse_file_name(renamed.name)
    assert parsed is not None and parsed.flags == {"\\Flagged", "\\Seen"}
    report = doctor(vault, vault_db)
    assert report.missing == [missing.relative_to(vault.root).as_posix()]
    assert report.changed == [newsletter.relative_to(vault.root).as_posix()]
    assert report.orphans == [f"{MAILDIR}/{ACCOUNT}/INBOX/cur/README"]
    later = rebuild_index(vault, vault_db, clock=lambda: when + timedelta(days=1))
    assert later.missing == report.missing  # Still missing, and since the first time.
    assert vault_db.execute("SELECT max(missing_since) FROM messages").fetchone() == (
        int(when.timestamp()),
    )


def test_a_file_back_where_it_was_is_found_again(
    archived: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A file moved away and back keeps its row, and everything the row records."""
    vault_db.execute("UPDATE messages SET archived_at = 99, server_gone_at = 7")
    before = vault_db.execute("SELECT * FROM messages ORDER BY id").fetchall()
    (file,) = (vault.maildir / ACCOUNT / "Archive" / "cur").iterdir()
    aside = vault.root.parent / "aside.eml"
    file.rename(aside)
    assert rebuild_index(vault, vault_db).missing == [file.relative_to(vault.root).as_posix()]
    aside.rename(file)

    report = rebuild_index(vault, vault_db)

    assert report.found == [file.relative_to(vault.root).as_posix()]
    assert (report.missing, report.problems, report.updated) == ([], 0, 1)
    assert vault_db.execute("SELECT * FROM messages ORDER BY id").fetchall() == before


def test_a_file_moved_to_another_folder_takes_its_record_along(
    archived: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """The same bytes under the same name in another folder are the file, moved: its row
    follows it, with when it was archived, its size on the server and the rest."""
    vault_db.execute("UPDATE messages SET archived_at = 99, labels = '[\"kept\"]'")
    (file,) = (vault.maildir / ACCOUNT / "Archive" / "cur").iterdir()
    moved = vault.maildir / ACCOUNT / "INBOX" / "cur" / file.name
    file.rename(moved)

    report = rebuild_index(vault, vault_db)

    assert report.moved == [
        (file.relative_to(vault.root).as_posix(), moved.relative_to(vault.root).as_posix())
    ]
    assert (report.added, report.missing, report.problems) == (0, [], 0)
    row = vault_db.execute(
        "SELECT f.path, m.archived_at, m.labels, m.rfc822_size IS NOT NULL FROM messages m "
        "JOIN folders f ON f.id = m.folder_id WHERE m.file_name = ?",
        (file.name,),
    ).fetchall()
    assert row == [("INBOX", 99, '["kept"]', 1)]
    assert doctor(vault, vault_db).problems == 0


def test_rebuild_index_never_changes_a_file(
    archived: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """Whatever it finds, every file under the vault stays as it was: bytes, name and inode."""
    inbox = vault.maildir / ACCOUNT / "INBOX" / "cur"
    seen, newsletter = sorted(inbox.iterdir())
    seen.rename(inbox / seen.name.replace(":2,S", ";2,FS"))
    newsletter.write_bytes(b"changed")
    (vault.maildir / ACCOUNT / "Archive" / "cur").rename(vault.root.parent / "elsewhere")
    (inbox / "notes.txt").write_text("mine")
    (vault.maildir / ACCOUNT / "Bills" / "cur").mkdir(parents=True)
    (vault.maildir / ACCOUNT / "Bills" / "cur" / "5-5:2,.eml").write_bytes(note(5))
    (vault.maildir / ACCOUNT / "INBOX" / "tmp" / ("0" * 16 + "-9-9:2,.eml")).write_bytes(b"half")

    def snapshot() -> dict[str, tuple[bytes, int, int]]:
        return {
            path.relative_to(vault.root).as_posix(): (
                path.read_bytes(),
                path.stat().st_ino,
                path.stat().st_mtime_ns,
            )
            for path in sorted(vault.root.rglob("*"))
            if path.is_file() and not path.name.startswith(DB_FILE)
        }

    before = snapshot()
    rebuild_index(vault, vault_db)
    rebuild_index(vault, vault_db)
    assert snapshot() == before


# --- rebuild-index on disks that rewrite names ------------------------------------------------

CAFE = unicodedata.normalize("NFC", "Café")


@pytest.fixture
def cafe(vault: Vault, vault_db: sqlite3.Connection, cache: sqlite3.Connection) -> FakeImapServer:
    """A vault holding two messages from a folder whose name has a composed letter, and one more.

    Gmail labels are kept in vault.db, so that their loss would show.

    Returns:
        The server.
    """
    server = FakeImapServer()
    server.add_folder(CAFE)
    server.add_message(CAFE, PLAIN, flags={"\\Seen"})
    server.add_message(CAFE, INVOICE)
    server.add_message("INBOX", NEWSLETTER)
    sync(server, cache)
    result = archive(server, cache, vault, vault_db)
    assert result is not None and result.archived == 3
    vault_db.execute("UPDATE messages SET archived_at = 99, labels = '[\"kept\"]'")
    return server


def _as_a_decomposing_disk_lists_it(vault: Vault, name: str) -> Path:
    """Rename a folder's directory to its decomposed spelling, as HFS+, exFAT and FAT32 list it.

    Args:
        vault: The vault.
        name: The directory's name under the account's.

    Returns:
        The directory, renamed.
    """
    account = vault.maildir / ACCOUNT
    (composed,) = [path for path in account.iterdir() if _nfc(path.name) == _nfc(name)]
    decomposed = account / unicodedata.normalize("NFD", name)
    composed.rename(decomposed)
    assert [path.name for path in account.iterdir() if _nfc(path.name) == _nfc(name)] == [
        decomposed.name
    ]
    return decomposed


def _nfc(text: str) -> str:
    """Compose a name."""
    return unicodedata.normalize("NFC", text)


def _kept(vault_db: sqlite3.Connection) -> int:
    """Count the rows that still have what only vault.db knew."""
    return vault_db.execute(
        "SELECT count(*) FROM messages WHERE archived_at = 99 AND labels = '[\"kept\"]' "
        "AND missing_since IS NULL"
    ).fetchone()[0]


def test_rebuild_index_keeps_a_folder_the_disk_lists_decomposed(
    cafe: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """HFS+, exFAT and FAT32 give back a composed name decomposed: nothing is lost or left out.

    This is the regression test for the review of #4, which found rebuild-index deleting the
    rows of a Café folder's files on all three. Renaming the directory to its decomposed
    spelling makes any disk list it as they do.
    """
    _as_a_decomposing_disk_lists_it(vault, CAFE)
    assert doctor(vault, vault_db).problems == 0

    report = rebuild_index(vault, vault_db)

    assert (report.files, report.missing, report.skipped, report.renamed) == (3, [], [], [])
    assert _kept(vault_db) == 3
    assert doctor(vault, vault_db).problems == 0
    paths = vault_db.execute("SELECT path FROM folders ORDER BY path").fetchall()
    assert paths == [(CAFE,), ("INBOX",)]  # Recorded as made: the disk takes either for one.


def test_after_vault_db_is_lost_a_decomposed_folder_is_never_archived_twice(
    cafe: FakeImapServer,
    vault: Vault,
    vault_db: sqlite3.Connection,
    cache: sqlite3.Connection,
) -> None:
    """rebuild-index records the levels as the disk lists them; the server's composed name then
    adopts that row, and its files, rather than making a second directory."""
    _as_a_decomposing_disk_lists_it(vault, CAFE)
    vault_db.close()
    vault.db_path.unlink()
    with closing(open_vault(vault.root, rebuilding=True).open_db()) as rebuilt:
        report = rebuild_index(vault, rebuilt)
        assert (report.added, report.skipped) == (3, [])
        cafe.calls.clear()
        assert archive(cafe, cache, vault, rebuilt) is None  # All in the vault already.
        assert cafe.calls.count("fetch_messages") == 0
        assert len(vault_files(vault)) == 3
        server = server_folders(rebuilt, cache, ACCOUNT)
        place = vault_folder(rebuilt, vault, ACCOUNT, CAFE, "/", server=server)
        assert (place.segments, place.path) == ((CAFE,), unicodedata.normalize("NFD", CAFE))
        row = rebuilt.execute("SELECT segments, name FROM folders WHERE id = ?", (place.id,))
        assert row.fetchone() == (json.dumps([CAFE], ensure_ascii=False), CAFE)
        assert doctor(vault, rebuilt).problems == 0


def test_rebuild_index_follows_a_folder_renamed_in_letter_case(
    vault: Vault, vault_db: sqlite3.Connection, cache: sqlite3.Connection
) -> None:
    """A directory renamed only in case keeps its folder's row, which records the new name;
    doctor reports the rename, not missing files and strays."""
    server = FakeImapServer()
    server.add_folder("Work/Projects")
    server.add_message("Work", PLAIN)
    server.add_message("Work/Projects", INVOICE)
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    vault_db.execute("UPDATE messages SET archived_at = 99, labels = '[\"kept\"]'")
    (vault.maildir / ACCOUNT / "Work").rename(vault.maildir / ACCOUNT / "work")

    checked = doctor(vault, vault_db)
    assert (checked.missing, checked.orphans, checked.changed) == ([], [], [])
    assert checked.renamed == [(f"{MAILDIR}/{ACCOUNT}/Work", f"{MAILDIR}/{ACCOUNT}/work")]

    report = rebuild_index(vault, vault_db)

    assert report.renamed == [(f"{MAILDIR}/{ACCOUNT}/Work", f"{MAILDIR}/{ACCOUNT}/work")]
    assert (report.files, report.missing, report.skipped) == (2, [], [])
    assert _kept(vault_db) == 2
    paths = vault_db.execute("SELECT path FROM folders ORDER BY id").fetchall()
    assert paths == [("work",), ("work/Projects",)]
    assert doctor(vault, vault_db).problems == 0
    server.add_message("Work", NEWSLETTER)
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    assert sorted(path.name for path in (vault.maildir / ACCOUNT).iterdir()) == ["work"]
    assert len(vault_files(vault)) == 3


def test_after_vault_db_is_lost_a_folder_renamed_in_case_is_never_archived_twice(
    vault: Vault, vault_db: sqlite3.Connection, cache: sqlite3.Connection
) -> None:
    """The rebuilt row has the disk's spelling until the server's, which a disk takes for the
    same name, adopts it."""
    server = FakeImapServer()
    server.add_folder("Work")
    server.add_message("Work", PLAIN)
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    (vault.maildir / ACCOUNT / "Work").rename(vault.maildir / ACCOUNT / "work")
    vault_db.close()
    vault.db_path.unlink()
    with closing(open_vault(vault.root, rebuilding=True).open_db()) as rebuilt:
        rebuild_index(vault, rebuilt)
        assert archive(server, cache, vault, rebuilt) is None
        assert sorted(path.name for path in (vault.maildir / ACCOUNT).iterdir()) == ["work"]
        server = server_folders(rebuilt, cache, ACCOUNT)
        assert vault_folder(rebuilt, vault, ACCOUNT, "Work", "/", server=server).path == "work"


@pytest.mark.parametrize("shared", [False, True], ids=["own-uidvalidity", "shared-uidvalidity"])
@pytest.mark.parametrize(
    ("archived", "new"),
    [
        ("work", "Work"),
        (unicodedata.normalize("NFD", CAFE), CAFE),
    ],
    ids=["case", "normalization"],
)
def test_a_sibling_never_takes_the_rebuilt_directory_of_a_folder_the_server_lists(
    vault: Vault,
    vault_db: sqlite3.Connection,
    cache: sqlite3.Connection,
    archived: str,
    new: str,
    shared: bool,
) -> None:
    """The server has two folders a case- or normalization-insensitive disk takes for one, and
    only one was archived; then vault.db is lost. The other gets a directory of its own, not
    the first's, and none of its records, so its mail is archived, and the first's isn't
    archived again: whether the two have their own UIDVALIDITYs, or share one, as on servers
    that give every folder the same one (decisions D2)."""
    server = FakeImapServer()
    server.add_folder(archived)
    server.add_message(archived, PLAIN)
    sync(server, cache)
    archive(server, cache, vault, vault_db, select={"folder": archived})
    if shared:
        (uidvalidity,) = vault_db.execute("SELECT uidvalidity FROM messages").fetchone()
        server._next_uidvalidity = uidvalidity  # The fake server has no public way to.
    server.add_folder(new)
    server.add_message(new, INVOICE)
    sync(server, cache)
    vault_db.close()
    vault.db_path.unlink()
    with closing(open_vault(vault.root, rebuilding=True).open_db()) as rebuilt:
        rebuild_index(vault, rebuilt)

        result = archive(server, cache, vault, rebuilt)

        assert result is not None and (result.archived, result.failed) == (1, 0)
        assert archive(server, cache, vault, rebuilt) is None  # Nothing left, nothing twice.
        files = vault_files(vault)
        assert sorted(name.partition("/cur/")[0] for name in files) == sorted(
            [
                f"{ACCOUNT}/{encode_segment(archived)}",
                f"{ACCOUNT}/{encode_segment(new, distinct=True)}",
            ]
        )
        assert sorted(files.values()) == sorted([PLAIN, INVOICE])
        held = rebuilt.execute(
            "SELECT f.path, m.size FROM messages m JOIN folders f ON f.id = m.folder_id"
        ).fetchall()
        assert sorted(held) == sorted(
            [
                (encode_segment(archived), len(PLAIN)),
                (encode_segment(new, distinct=True), len(INVOICE)),
            ]
        )
        assert doctor(vault, rebuilt).problems == 0


def _lose_vault_db(vault: Vault, vault_db: sqlite3.Connection) -> sqlite3.Connection:
    """Delete vault.db, and rebuild it from the files.

    Args:
        vault: The vault.
        vault_db: Its vault.db, which is closed.

    Returns:
        The rebuilt vault.db, for the caller to close.
    """
    vault_db.close()
    vault.db_path.unlink()
    rebuilt = open_vault(vault.root, rebuilding=True).open_db()
    rebuild_index(vault, rebuilt)
    return rebuilt


def _share_uidvalidity(server: FakeImapServer, vault_db: sqlite3.Connection) -> None:
    """Give the next folder the UIDVALIDITY of the archived one, as servers that use one value
    for every folder do, or Dovecot for two folders made in the same second."""
    (uidvalidity,) = vault_db.execute("SELECT uidvalidity FROM messages").fetchone()
    server._next_uidvalidity = uidvalidity  # The fake server has no public way to.


@pytest.mark.parametrize("shared", [False, True], ids=["own-uidvalidity", "shared-uidvalidity"])
def test_a_decomposed_twin_never_takes_its_composed_siblings_directory(
    vault: Vault, vault_db: sqlite3.Connection, cache: sqlite3.Connection, shared: bool
) -> None:
    """Only the composed Café was archived, on a disk that lists names decomposed; the server
    also has its decomposed twin; vault.db is lost. The rebuilt row has the twin's spelling
    exactly, but its file came from the composed folder, which keeps it; the twin gets its own
    directory, and its mail is archived, once."""
    decomposed = unicodedata.normalize("NFD", CAFE)
    server = FakeImapServer()
    server.add_folder(CAFE)
    server.add_message(CAFE, PLAIN)
    sync(server, cache)
    archive(server, cache, vault, vault_db, select={"folder": CAFE})
    if shared:
        _share_uidvalidity(server, vault_db)
    server.add_folder(decomposed)
    server.add_message(decomposed, INVOICE)
    sync(server, cache)
    directory = _as_a_decomposing_disk_lists_it(vault, CAFE)
    with closing(_lose_vault_db(vault, vault_db)) as rebuilt:
        assert rebuilt.execute("SELECT segments FROM folders").fetchall() == [
            (json.dumps([decomposed], ensure_ascii=False),)
        ]

        result = archive(server, cache, vault, rebuilt)

        assert result is not None and (result.archived, result.failed) == (1, 0)
        assert archive(server, cache, vault, rebuilt) is None
        twin = encode_segment(decomposed, distinct=True)
        assert {name.partition("/cur/")[0]: data for name, data in vault_files(vault).items()} == {
            f"{ACCOUNT}/{directory.name}": PLAIN,
            f"{ACCOUNT}/{twin}": INVOICE,
        }
        rows = rebuilt.execute(
            "SELECT f.id, f.name, f.path, m.size, m.rfc822_size FROM messages m "
            "JOIN folders f ON f.id = m.folder_id ORDER BY m.id"
        ).fetchall()
        # The composed folder's row waits for a run of that folder to confirm it; its message's
        # record is filled in from the composed folder's cache row, not the twin's.
        assert [row[1:] for row in rows] == [
            (None, directory.name, len(PLAIN), len(PLAIN)),
            (decomposed, twin, len(INVOICE), len(INVOICE)),
        ]
        server = server_folders(rebuilt, cache, ACCOUNT)
        assert find_vault_folder(rebuilt, ACCOUNT, CAFE, "/", server=server) == rows[0][0]
        assert find_vault_folder(rebuilt, ACCOUNT, decomposed, "/", server=server) == rows[1][0]
        assert doctor(vault, rebuilt).problems == 0


NO_ID = b"From: a@example.com\r\nTo: b@example.com\r\nSubject: no id\r\n\r\nNo Message-ID here.\r\n"


@pytest.mark.parametrize("gmail", [False, True], ids=["imap-inbox", "gmail-all-mail"])
@pytest.mark.parametrize("differs", ["message-id", "size"])
def test_one_odd_message_never_takes_a_folders_own_directory_away(
    vault: Vault,
    vault_db: sqlite3.Connection,
    cache: sqlite3.Connection,
    gmail: bool,
    differs: str,
) -> None:
    """After vault.db is lost, a folder keeps its directory though the cache disagrees about one
    of its messages: its Message-ID, as a file edited since it was archived would, or the size
    of one without a Message-ID, which servers report differently from the bytes. Nothing is
    fetched again, no second directory is made, and a later rebuild-index keeps every file in
    vault.db."""
    server = FakeImapServer(gmail=gmail)
    for raw in (PLAIN, INVOICE, NO_ID):
        server.add_message("INBOX", raw)
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    if differs == "size":
        cache.execute("UPDATE server_messages SET size = size + 3 WHERE message_id IS NULL")
    else:
        cache.execute(
            "UPDATE server_messages SET message_id = '<envelope-differs@example.com>' "
            "WHERE message_id = '<lunch-friday@example.com>'"
        )
    cache.commit()
    before = vault_files(vault)
    with closing(_lose_vault_db(vault, vault_db)) as rebuilt:
        server.calls.clear()

        assert archive(server, cache, vault, rebuilt) is None  # All of it is in the vault.

        assert server.calls.count("fetch_messages") == 0
        assert vault_files(vault) == before
        folder = "[Gmail]/All Mail" if gmail else "INBOX"
        directories = sorted(
            path.parent.relative_to(vault.maildir / ACCOUNT).as_posix()
            for path in (vault.maildir / ACCOUNT).rglob("cur")
        )
        assert directories == [folder]
        server_owns = server_folders(rebuilt, cache, ACCOUNT)
        (row,) = rebuilt.execute(
            "SELECT id FROM folders WHERE name IS NULL AND path = ?", (folder,)
        )
        assert find_vault_folder(rebuilt, ACCOUNT, folder, "/", server=server_owns) == row[0]
        # The fill-in never takes a cache row with another Message-ID, even the owner's.
        filled = dict(rebuilt.execute("SELECT size, rfc822_size IS NOT NULL FROM messages"))
        assert filled == {len(PLAIN): differs == "size", len(INVOICE): 1, len(NO_ID): 1}
    with closing(_lose_vault_db(vault, vault.open_db())) as again:
        report = rebuild_index(vault, again)
        assert (report.files, report.skipped) == (3, [])
        assert doctor(vault, again).problems == 0


NO_ID_TOO = b"From: a@example.com\r\nTo: b@example.com\r\nSubject: nor here\r\n\r\nNone.\r\n"


@pytest.mark.parametrize("gmail", [False, True], ids=["imap-inbox", "gmail-all-mail"])
@pytest.mark.parametrize("messages", [(PLAIN, NO_ID), (NO_ID, NO_ID_TOO)], ids=["half", "all"])
def test_a_size_that_differs_never_counts_against_a_folder(
    vault: Vault,
    vault_db: sqlite3.Connection,
    cache: sqlite3.Connection,
    gmail: bool,
    messages: tuple[bytes, ...],
) -> None:
    """Half or all of a folder's messages lack a Message-ID, and the server reports their sizes
    unlike their bytes, as Gmail can: that is no disagreement, so after vault.db is lost the
    folder keeps its directory, by the message that agrees or else by its spelling, which no
    other folder shares, and a later rebuild-index keeps every file in vault.db."""
    server = FakeImapServer(gmail=gmail)
    for raw in messages:
        server.add_message("INBOX", raw)
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    cache.execute("UPDATE server_messages SET size = size + 3 WHERE message_id IS NULL")
    cache.commit()
    with closing(_lose_vault_db(vault, vault_db)) as rebuilt:
        server.calls.clear()
        assert archive(server, cache, vault, rebuilt) is None
        assert server.calls.count("fetch_messages") == 0
        assert len(list((vault.maildir / ACCOUNT).rglob("cur"))) == 1
    with closing(_lose_vault_db(vault, vault.open_db())) as again:
        report = rebuild_index(vault, again)
        assert (report.files, report.skipped) == (2, [])
        assert doctor(vault, again).problems == 0


def test_a_twins_row_never_fills_in_its_composed_siblings_row(
    vault: Vault, vault_db: sqlite3.Connection, cache: sqlite3.Connection
) -> None:
    """The twin case with no Message-IDs and one UIDVALIDITY shared: the composed folder owns the
    rebuilt row, and its record takes the composed folder's size and date from the cache, never
    the twin's, which has a message under the same numbers."""
    decomposed = unicodedata.normalize("NFD", CAFE)
    ours = b"From: a@example.com\r\nSubject: ours\r\n\r\nThe composed folder's message.\r\n"
    twins = b"From: b@example.com\r\nSubject: the twin's\r\n\r\nA longer one, the twin's own.\r\n"
    when_ours, when_twins = datetime(2020, 1, 1, tzinfo=UTC), datetime(2024, 6, 1, tzinfo=UTC)
    server = FakeImapServer()
    server.add_folder(CAFE)
    server.add_message(CAFE, ours, internal_date=when_ours)
    sync(server, cache)
    archive(server, cache, vault, vault_db, select={"folder": CAFE})
    _share_uidvalidity(server, vault_db)
    server.add_folder(decomposed)
    server.add_message(decomposed, twins, internal_date=when_twins)
    sync(server, cache)
    _as_a_decomposing_disk_lists_it(vault, CAFE)
    with closing(_lose_vault_db(vault, vault_db)) as rebuilt:
        result = archive(server, cache, vault, rebuilt)

        assert result is not None and result.archived == 1  # The twin's, into its own directory.
        rows = rebuilt.execute(
            "SELECT size, rfc822_size, internal_date FROM messages ORDER BY id"
        ).fetchall()
        assert rows == [
            (len(ours), len(ours), int(when_ours.timestamp())),
            (len(twins), len(twins), int(when_twins.timestamp())),
        ]
        assert doctor(vault, rebuilt).problems == 0


@pytest.mark.parametrize("sibling", ["deleted", "listed"])
def test_a_twin_never_takes_its_siblings_directory_on_its_spelling_alone(
    vault: Vault, vault_db: sqlite3.Connection, cache: sqlite3.Connection, sibling: str
) -> None:
    """With no Message-IDs and sizes that differ, nothing tells whose a directory is but its
    spelling, and a disk that lists names decomposed spells the composed Café's directory as its
    decomposed twin's name. While the cache knows the composed Café, deleted on the server or
    still listed, the twin doesn't take the directory: its message is archived into a directory of
    its own, never counted as there under the same numbers nor written beside the composed one's."""
    decomposed = unicodedata.normalize("NFD", CAFE)
    ours = b"From: a@example.com\r\nSubject: ours\r\n\r\nThe composed folder's message.\r\n"
    twins = b"From: b@example.com\r\nSubject: the twin's\r\n\r\nA longer one, the twin's own.\r\n"
    server = FakeImapServer()
    server.add_folder(CAFE)
    server.add_message(CAFE, ours)
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    if sibling == "deleted":
        del server._folders[CAFE]  # Deleted on the server: the fake server has no public way to.
        _share_uidvalidity(server, vault_db)
    server.add_folder(decomposed)
    server.add_message(decomposed, twins)
    sync(server, cache)
    sync(server, cache)  # The folder list read again, which agrees the composed one is gone.
    if sibling == "listed":  # The server reports the composed Café's size unlike its bytes.
        cache.execute(
            "UPDATE server_messages SET size = size + 3 "
            "WHERE folder_id = (SELECT id FROM folders WHERE name = ?)",
            (CAFE,),
        )
        cache.commit()
    directory = _as_a_decomposing_disk_lists_it(vault, CAFE)
    with closing(_lose_vault_db(vault, vault_db)) as rebuilt:
        result = archive(server, cache, vault, rebuilt)

        # A listed composed Café gets a directory of its own too. Its message, fetched again, is
        # found by its bytes in the file it came from, so no second file is written (#90).
        assert result is not None
        assert (result.archived, result.already) == ((1, 0) if sibling == "deleted" else (1, 1))
        by_directory: dict[str, list[bytes]] = {}
        for name, data in vault_files(vault).items():
            by_directory.setdefault(name.partition("/cur/")[0], []).append(data)
        assert by_directory.pop(f"{ACCOUNT}/{directory.name}") == [ours]
        assert list(by_directory.values()) == [[twins]]
        assert doctor(vault, rebuilt).problems == 0


@pytest.mark.parametrize("shared", [False, True], ids=["own-uidvalidity", "shared-uidvalidity"])
def test_a_new_folder_never_takes_the_directory_of_one_the_server_no_longer_has(
    vault: Vault, vault_db: sqlite3.Connection, cache: sqlite3.Connection, shared: bool
) -> None:
    """work was archived, then deleted on the server, so its mail is only in the vault; a
    different Work appears; vault.db is lost. Work gets its own directory and its mail is
    archived, and work's record keeps its own message's size, from the cache's row for it."""
    server = FakeImapServer()
    server.add_folder("work")
    server.add_message("work", PLAIN)
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    del server._folders["work"]  # Deleted on the server: the fake server has no public way to.
    if shared:
        _share_uidvalidity(server, vault_db)
    server.add_folder("Work")
    server.add_message("Work", INVOICE)
    sync(server, cache)
    sync(server, cache)  # The folder list read again, which agrees that work is gone.
    with closing(_lose_vault_db(vault, vault_db)) as rebuilt:
        result = archive(server, cache, vault, rebuilt)

        assert result is not None and (result.archived, result.failed) == (1, 0)
        assert archive(server, cache, vault, rebuilt) is None
        rows = rebuilt.execute(
            "SELECT f.name, f.path, m.size, m.rfc822_size FROM messages m "
            "JOIN folders f ON f.id = m.folder_id"
        ).fetchall()
        assert sorted(rows, key=str) == sorted(
            [
                (None, "work", len(PLAIN), len(PLAIN)),
                ("Work", "%57%6F%72%6B", len(INVOICE), len(INVOICE)),
            ],
            key=str,
        )
        assert doctor(vault, rebuilt).problems == 0


def test_new_mail_after_vault_db_is_lost_goes_into_the_folders_directory(
    cafe: FakeImapServer, vault: Vault, vault_db: sqlite3.Connection, cache: sqlite3.Connection
) -> None:
    """The run, not only the selection, tells that the directory the disk lists decomposed is
    the composed folder's: new mail goes into it, and nothing already there is fetched again."""
    directory = _as_a_decomposing_disk_lists_it(vault, CAFE)
    cafe.add_message(CAFE, note(5))
    sync(cafe, cache)
    with closing(_lose_vault_db(vault, vault_db)) as rebuilt:
        cafe.calls.clear()

        result = archive(cafe, cache, vault, rebuilt)

        assert result is not None and (result.archived, result.failed) == (1, 0)
        fetched = [call.uids for call in cafe.calls.matching("fetch_messages")]
        assert fetched == [(3,)]
        account = vault.maildir / ACCOUNT
        assert sorted(path.name for path in account.iterdir()) == sorted(["INBOX", directory.name])
        assert len(list((directory / "cur").iterdir())) == 3
        assert archive(cafe, cache, vault, rebuilt) is None
        assert doctor(vault, rebuilt).problems == 0


def _evidence(**folders: dict[tuple[int, int], str]) -> ServerFolders:
    """Make what the header cache knows of some listed folders.

    Args:
        **folders: Each folder's messages, its Message-ID by UIDVALIDITY and UID.

    Returns:
        The folders.
    """
    return ServerFolders(
        frozenset((name,) for name in folders),
        {
            (name,): CachedFolder(
                {number: (message_id, 100) for number, message_id in messages.items()},
                frozenset(messages.values()),
            )
            for name, messages in folders.items()
        },
    )


@pytest.mark.parametrize(
    ("server", "owner"),
    [
        (None, None),
        (_evidence(Work={(7, 1): "<a@x>"}), "Work"),
        (_evidence(Work={(7, 1): "<b@x>"}), None),
        (_evidence(Work={(9, 5): "<a@x>"}), "Work"),
        (_evidence(work={(7, 1): "<a@x>"}, Work={(8, 1): "<c@x>"}), "work"),
        (_evidence(work={(7, 1): "<a@x>"}, Work={(7, 1): "<a@x>"}), None),
        (_evidence(work={}, Work={}), "work"),
        (_evidence(work={(7, 1): "<b@x>"}, Work={}), None),
    ],
    ids=[
        "no-cache",
        "same-numbers",
        "another-message",
        "renumbered",
        "its-own-spelling",
        "a-tie",
        "no-evidence-but-its-spelling",
        "its-spelling-contradicted",
    ],
)
def test_a_recorded_row_belongs_to_the_folder_its_files_came_from(
    vault: Vault, vault_db: sqlite3.Connection, server: ServerFolders | None, owner: str | None
) -> None:
    """A row rebuild-index recorded, its levels read from a directory, is the server folder's
    that its file came from, by UIDVALIDITY, UID and Message-ID, whatever the spellings; else
    the folder of its exact levels, unless the cache contradicts it; else no folder's."""
    vault_db.execute(
        "INSERT INTO folders (account, segments, path, path_key) VALUES (?, ?, ?, ?)",
        (ACCOUNT, json.dumps(["work"]), "work", fold_key("work")),
    )
    (row_id,) = vault_db.execute("SELECT id FROM folders").fetchone()
    vault_db.execute(
        "INSERT INTO messages (account, folder_id, uidvalidity, uid, message_id, size, sha256, "
        "file_name, archived_at) VALUES (?, ?, 7, 1, '<a@x>', 100, ?, '7-1:2,.eml', 99)",
        (ACCOUNT, row_id, SHA),
    )
    vault_db.commit()

    found = {
        name: find_vault_folder(vault_db, ACCOUNT, name, "/", server=server)
        for name in ("work", "Work")
    }

    assert found == {name: row_id if name == owner else None for name in found}


def test_a_recorded_level_with_no_files_belongs_to_the_one_folder_like_it(
    vault: Vault, vault_db: sqlite3.Connection
) -> None:
    """A level above the folders, with no files of its own, has no evidence: it is the listed
    folder of its exact levels, even beside a twin in normalization, since no message can be
    counted from it, or else the only one whose levels match it but for case."""
    decomposed = unicodedata.normalize("NFD", CAFE)
    for levels in (["work"], [decomposed]):
        vault_db.execute(
            "INSERT INTO folders (account, segments, path, path_key) VALUES (?, ?, ?, ?)",
            (ACCOUNT, json.dumps(levels, ensure_ascii=False), levels[0], fold_key(levels[0])),
        )
    vault_db.commit()
    row_id, cafe_id = (row[0] for row in vault_db.execute("SELECT id FROM folders ORDER BY id"))
    renamed = ServerFolders(frozenset({("Work",)}), {})
    twins = ServerFolders(frozenset({("Work",), ("WORK",)}), {})
    normalized = ServerFolders(frozenset({(CAFE,), (decomposed,)}), {})

    assert find_vault_folder(vault_db, ACCOUNT, "Work", "/", server=renamed) == row_id
    assert find_vault_folder(vault_db, ACCOUNT, "Work", "/", server=twins) is None
    assert find_vault_folder(vault_db, ACCOUNT, "Work", "/") is None
    assert find_vault_folder(vault_db, ACCOUNT, decomposed, "/", server=normalized) == cafe_id
    assert vault_folder(vault_db, vault, ACCOUNT, "Work", "/").path == "%57%6F%72%6B"
    assert folder_levels([("A/B/C", "/"), ("A", "/"), ("bad//name", "/")]) == {
        ("A",),
        ("A", "B"),
        ("A", "B", "C"),
    }


def test_two_folders_differing_only_in_normalization_rebuild_apart(
    vault: Vault, vault_db: sqlite3.Connection, cache: sqlite3.Connection
) -> None:
    """The composed one's directory reads back decomposed, like its decomposed sibling's name:
    the sibling's distinct form decodes exactly, so it keeps that spelling, and the other gets
    the composed one."""
    server = FakeImapServer()
    decomposed = unicodedata.normalize("NFD", CAFE)
    server.add_folder(CAFE)
    server.add_folder(decomposed)
    server.add_message(CAFE, PLAIN)
    server.add_message(decomposed, INVOICE)
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    _as_a_decomposing_disk_lists_it(vault, CAFE)
    vault_db.close()
    vault.db_path.unlink()
    with closing(open_vault(vault.root, rebuilding=True).open_db()) as rebuilt:
        report = rebuild_index(vault, rebuilt)
        assert (report.added, report.skipped) == (2, [])
        assert archive(server, cache, vault, rebuilt) is None
        assert len(vault_files(vault)) == 2
        assert doctor(vault, rebuilt).problems == 0


def test_a_symlinked_folder_is_never_written_through_and_keeps_its_records(
    vault: Vault, vault_db: sqlite3.Connection, cache: sqlite3.Connection, tmp_path: Path
) -> None:
    """The writer and the scans agree: a folder directory replaced by a link isn't the vault's.

    The writer refuses to write through it, so its messages fail and the rest archive; doctor
    calls its files missing and the link a stray; rebuild-index keeps their rows, marked
    missing, and finds them again once the directory is back.
    """
    server = FakeImapServer()
    server.add_folder("Archive")
    server.add_message("Archive", INVOICE)
    sync(server, cache)
    archive(server, cache, vault, vault_db)
    vault_db.execute("UPDATE messages SET archived_at = 99, labels = '[\"kept\"]'")
    real = vault.maildir / ACCOUNT / "Archive"
    elsewhere = tmp_path / "elsewhere"
    real.rename(elsewhere)
    real.symlink_to(elsewhere, target_is_directory=True)
    place = vault_folder(vault_db, vault, ACCOUNT, "Archive", "/")
    with pytest.raises(VaultError, match="symbolic link"):
        FolderWriter(vault, place)
    server.add_message("Archive", note(1))
    server.add_message("INBOX", PLAIN)
    sync(server, cache)
    result = archive(server, cache, vault, vault_db)
    assert result is not None
    assert (result.folders["Archive"].failed, result.folders["INBOX"].archived) == (1, 1)
    assert "symbolic link" in result.problems[0][2]
    assert sorted(path.name for path in elsewhere.iterdir()) == ["cur", "new", "tmp"]
    assert len(list((elsewhere / "cur").iterdir())) == 1  # Nothing written through the link.

    checked = doctor(vault, vault_db)
    assert len(checked.missing) == 1
    assert checked.orphans == [f"{MAILDIR}/{ACCOUNT}/Archive"]
    report = rebuild_index(vault, vault_db)
    assert len(report.missing) == 1
    assert vault_db.execute("SELECT count(*) FROM messages").fetchone() == (2,)

    real.unlink()
    elsewhere.rename(real)
    report = rebuild_index(vault, vault_db)
    assert (len(report.found), report.missing) == (1, [])
    assert _kept(vault_db) == 1
    assert doctor(vault, vault_db).problems == 0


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
