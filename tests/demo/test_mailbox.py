"""The demo mailbox: what it starts with, that the same seed gives the same mailbox, and that it
keeps to a directory of its own (#5, decisions D12)."""

import dataclasses
import hashlib
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterable, Iterator
from contextlib import closing
from pathlib import Path

import pytest

from mail_archive.config import load_config
from mail_archive.core import sync as sync_module
from mail_archive.core.db import CACHE, CACHE_FILE
from mail_archive.core.db import connect as connect_database
from mail_archive.core.imap import ImapConnectionError
from mail_archive.core.jobs import ArchiveProgress
from mail_archive.core.sync import FolderStarted, sync_account
from mail_archive.core.vault import DB_FILE, MAILDIR, doctor, open_vault
from mail_archive.demo import generator, mailbox
from mail_archive.demo.fake_server import FakeImapServer
from mail_archive.demo.generator import account_spec, generate
from mail_archive.demo.mailbox import (
    ACCOUNTS,
    ARCHIVED,
    CLEANUP_SIGNALS,
    MAX_SIZE,
    MIN_SIZE,
    NEW,
    OWNER_FILE,
    TEMPORARY_PREFIX,
    DemoBuildError,
    DemoMailbox,
    MemoryPasswords,
    account_sizes,
    check_size,
    temporary_demo,
)

ROOT = Path(__file__).resolve().parents[2]

#: A demo big enough that each account has new, archived and deleted mail of every kind, and
#: small enough to build in about a second.
SIZE = 400
SEED = 11

#: The demo the folder size limit tests build: the smallest whose Gmail Trash and Spam hold at
#: least two messages each, for this seed.
LIMITS_SIZE = 107


@pytest.fixture(scope="module")
def demo(tmp_path_factory: pytest.TempPathFactory) -> Iterator[DemoMailbox]:
    """A demo mailbox built once, for the checks that only read it.

    The home and XDG directories point elsewhere while it is built and read, as for every test.

    Yields:
        The demo, built.
    """
    root = tmp_path_factory.mktemp("built")
    with pytest.MonkeyPatch.context() as patch:
        for name in ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
            patch.setenv(name, str(root / "elsewhere" / name))
        built = DemoMailbox(root / "demo", size=SIZE, seed=SEED)
        built.build()
        yield built


def plan_of(demo: DemoMailbox, account: str) -> mailbox._Plan:
    """Work out again what the demo planned for an account's mail."""
    (spec,) = [one for one in ACCOUNTS if one.id == account]
    return mailbox._plan(spec, account_sizes(demo.size)[account], demo.seed)


def homes(server: FakeImapServer) -> dict[bytes, tuple[str, frozenset[str], frozenset[str]]]:
    """Every message on a server, where it lives, by its bytes.

    On Gmail a message lives in All Mail, Trash or Spam, and the other folders are its labels.

    Returns:
        Each message's folder, flags and Gmail labels, by its bytes.
    """
    found = {}
    with server.connect() as session:
        for folder in session.list_folders():
            if not folder.selectable:
                continue
            if server.gmail and folder.special_use not in ("\\All", "\\Trash", "\\Junk"):
                continue
            session.examine(folder.name)
            uids = session.search_all_uids()
            labels = {row.uid: row.gm_labels or frozenset() for row in session.fetch_headers(uids)}
            for message in session.fetch_messages(uids):
                assert message.data not in found, "a message lives in two places"
                found[message.data] = (folder.name, message.flags, labels[message.uid])
    return found


def vault_files(demo: DemoMailbox, account: str) -> dict[bytes, str]:
    """Every file in the vault from an account, by its bytes.

    Returns:
        Each file's name, by its bytes.
    """
    root = demo.vault_root / MAILDIR / account
    return {path.read_bytes(): path.name for path in root.rglob("*.eml")}


def query(path: Path, sql: str, *args: object) -> list[tuple[object, ...]]:
    """Read from one of the demo's databases."""
    with closing(sqlite3.connect(path)) as connection:
        return connection.execute(sql, args).fetchall()


def mailbox_digest(demo: DemoMailbox) -> str:
    """Sum up a demo mailbox: every server's folders and messages, and every vault file.

    Returns:
        A sha256 of each folder's name, delimiter, attributes, UIDVALIDITY and UIDs; each
        message's flags, Gmail ids and labels and bytes; and each vault file's path and bytes.
    """
    total = hashlib.sha256()
    for account, server in sorted(demo.servers.items()):
        with server.connect() as session:
            for folder in sorted(session.list_folders(), key=lambda one: one.name):
                attributes = sorted(folder.attributes)
                total.update(repr((account, folder.name, folder.delimiter, attributes)).encode())
                if not folder.selectable:
                    continue
                info = session.examine(folder.name)
                uids = session.search_all_uids()
                total.update(repr((info.uidvalidity, info.uidnext, uids)).encode())
                for row in session.fetch_headers(uids):
                    labels = sorted(row.gm_labels or ())
                    ids = (row.gm_msgid, row.gm_thrid)
                    total.update(repr((row.uid, sorted(row.flags), labels, ids)).encode())
                for message in session.fetch_messages(uids):
                    total.update(hashlib.sha256(message.data).digest())
    for path in sorted((demo.vault_root / MAILDIR).rglob("*.eml")):
        total.update(path.relative_to(demo.vault_root).as_posix().encode())
        total.update(hashlib.sha256(path.read_bytes()).digest())
    return total.hexdigest()


# What it starts with.


def test_the_demo_has_two_accounts_each_on_a_server_of_its_own(demo: DemoMailbox) -> None:
    """personal is Gmail-style, with labels; work is plain IMAP, with nested folders (D12)."""
    config = load_config(demo.backends.config_path, default_vault=demo.vault_root)
    assert config.vault == demo.vault_root
    assert [account.id for account in config.accounts] == ["personal", "work"]
    personal, work = config.accounts
    assert (personal.email, personal.host) == ("robin.ashdown@example.com", "imap.example.com")
    assert (work.email, work.host) == ("robin.ashdown@fennick.test", "imap.fennick.test")
    assert personal.color != work.color
    assert demo.servers["personal"].gmail
    assert not demo.servers["work"].gmail
    assert demo.servers["work"].delimiter == "."
    for spec in ACCOUNTS:
        with demo.servers[spec.id].connect() as session:
            listed = {folder.name: folder for folder in session.list_folders()}
        for folder in account_spec(spec.shape).folders:
            assert folder.name in listed
            assert listed[folder.name].delimiter == folder.delimiter
            assert set(folder.flags) <= listed[folder.name].attributes


def test_the_config_file_is_private_and_names_the_demos_own_vault(demo: DemoMailbox) -> None:
    """Only the user can read it, so loading it gives no warning."""
    assert demo.backends.config_path.stat().st_mode & 0o077 == 0
    assert load_config(demo.backends.config_path, default_vault=demo.vault_root).warnings == ()
    assert demo.backends.config_path.parent == demo.root
    assert demo.backends.data_dir.parent == demo.root
    assert demo.backends.demo


@pytest.mark.parametrize("account", ["personal", "work"])
def test_each_server_holds_the_generators_mail_but_what_was_deleted(
    demo: DemoMailbox, account: str
) -> None:
    """Byte for byte, in its folder, with its flags and labels; the deleted mail is only in
    the vault."""
    plan = plan_of(demo, account)
    on_server = homes(demo.servers[account])
    deleted = {plan.messages[n].raw for n in plan.deleted}
    assert not plan.left_out
    assert len(on_server) == len(plan.messages) - len(deleted)
    for message in plan.messages:
        if message.raw in deleted:
            assert message.raw not in on_server
            continue
        folder, flags, labels = on_server[message.raw]
        assert folder == message.folder
        assert flags == frozenset(message.flags)
        assert labels == frozenset(message.gm_labels)


@pytest.mark.parametrize("account", ["personal", "work"])
def test_some_mail_is_archived_and_some_of_that_is_gone_from_the_server(
    demo: DemoMailbox, account: str
) -> None:
    """The vault holds the archived mail, a third of it deleted from the server since, which
    vault.db records as gone, as mail-archive sync does after a complete sweep."""
    plan = plan_of(demo, account)
    files = vault_files(demo, account)
    assert 0 < len(plan.archived) <= ARCHIVED
    assert set(files) == {plan.messages[n].raw for n in plan.archived}
    assert len(plan.deleted) == len(plan.archived) // 3 > 0
    assert plan.deleted == plan.archived[: len(plan.deleted)]
    on_server = homes(demo.servers[account])
    assert [plan.messages[n].raw in on_server for n in plan.archived] == [
        n not in plan.deleted for n in plan.archived
    ]
    recorded = query(
        demo.vault_root / DB_FILE, "SELECT count(*) FROM messages WHERE account = ?", account
    )
    assert recorded == [(len(plan.archived),)]
    gone = query(
        demo.vault_root / DB_FILE,
        "SELECT sha256 FROM messages WHERE account = ? AND server_gone_at IS NOT NULL",
        account,
    )
    assert sorted(digest for (digest,) in gone) == sorted(
        hashlib.sha256(plan.messages[n].raw).hexdigest() for n in plan.deleted
    )


@pytest.mark.parametrize("account", ["personal", "work"])
def test_archived_mail_is_picked_across_folders_and_years_but_trash_junk_and_drafts(
    demo: DemoMailbox, account: str
) -> None:
    """Never a message in Trash, Junk or Drafts, nor one that arrives later."""
    plan = plan_of(demo, account)
    (spec,) = [one for one in ACCOUNTS if one.id == account]
    uses = {folder.name: set(folder.flags) for folder in account_spec(spec.shape).folders}
    picked = [plan.messages[n] for n in plan.archived]
    for message in picked:
        assert not uses[message.folder] & {"\\Trash", "\\Junk", "\\Drafts"}
        assert "\\Draft" not in message.flags
    assert not set(plan.archived) & set(plan.new)
    years = {message.internal_date.year for message in picked}
    assert len(years) >= 3
    if account == "work":
        assert len({message.folder for message in picked}) >= 4


@pytest.mark.parametrize("account", ["personal", "work"])
def test_the_header_cache_holds_a_complete_sweep_from_before_the_new_mail(
    demo: DemoMailbox, account: str
) -> None:
    """Every message but the new ones is cached, and the deleted ones are no longer present."""
    plan = plan_of(demo, account)
    cache = demo.backends.data_dir / CACHE_FILE
    assert query(
        cache, "SELECT last_complete_sweep IS NOT NULL, dirty FROM accounts WHERE id = ?", account
    ) == [(1, 0)]
    # On Gmail a message lives in All Mail, Trash or Spam, which are the folders sync sweeps.
    (present,) = query(
        cache,
        "SELECT count(*) FROM server_messages m JOIN folders f ON f.id = m.folder_id "
        "WHERE m.account = ? AND m.present = 1 AND f.swept = 1",
        account,
    )
    expected = len(plan.messages) - len(plan.deleted) - len(plan.new)
    assert present == (expected,)
    assert len(plan.new) == min(NEW, max(1, account_sizes(SIZE)[account] // 100))


def test_the_mail_is_realistic_unread_starred_threaded_and_with_attachments(
    demo: DemoMailbox,
) -> None:
    """The header cache shows unread and starred mail, replies and attachments, in each account."""
    cache = demo.backends.data_dir / CACHE_FILE
    for account in ("personal", "work"):
        ((unread, starred, replies, attached),) = query(
            cache,
            "SELECT sum(flags NOT LIKE '%\\Seen%'), sum(flags LIKE '%\\Flagged%'), "
            "sum(in_reply_to IS NOT NULL), sum(has_attachment) FROM server_messages "
            "WHERE account = ? AND present = 1",
            account,
        )
        assert unread and starred and replies and attached, account


def test_the_vault_checks_out(demo: DemoMailbox) -> None:
    """doctor finds every file the vault records, unchanged, and nothing else."""
    vault = open_vault(demo.vault_root)
    with closing(vault.open_db()) as vault_db:
        report = doctor(vault, vault_db)
    assert report.files == sum(len(plan_of(demo, one.id).archived) for one in ACCOUNTS)
    assert report.problems == 0


def test_a_build_leaves_empty_call_logs_and_the_next_sync_finds_the_new_mail(
    tmp_path: Path,
) -> None:
    """What the build did isn't counted against what a run does, and a sync on the demo finds
    just the mail that arrived after the build's last sync, as new."""
    built = DemoMailbox(tmp_path / "demo", size=MIN_SIZE, seed=SEED)
    built.build()
    assert all(len(server.calls) == 0 for server in built.servers.values())
    config = load_config(built.backends.config_path, default_vault=built.vault_root)
    with closing(connect_database(built.backends.data_dir / CACHE_FILE, CACHE)) as cache:
        for account in config.accounts:
            plan = plan_of(built, account.id)
            with built.backends.open_session(account) as session:
                result = sync_account(session, cache, account.id)
            assert result.swept
            assert sum(folder.new for folder in result.folders) == len(plan.new) == 1


# The same seed, the same mailbox.


def test_the_same_seed_gives_the_same_mailbox(tmp_path: Path) -> None:
    """Byte-identical messages, the same folders, UIDs and flags, and the same vault files."""
    one = DemoMailbox(tmp_path / "one", size=MIN_SIZE, seed=SEED)
    two = DemoMailbox(tmp_path / "two", size=MIN_SIZE, seed=SEED)
    other = DemoMailbox(tmp_path / "other", size=MIN_SIZE, seed=SEED + 1)
    for built in (one, two, other):
        built.build()
    assert mailbox_digest(one) == mailbox_digest(two)
    assert mailbox_digest(one) != mailbox_digest(other)


@pytest.mark.parametrize("hash_seed", ["0", "4242"])
def test_the_same_seed_gives_the_same_mailbox_in_another_process(
    tmp_path: Path, hash_seed: str
) -> None:
    """The mailbox doesn't depend on per-process state, such as string hashing."""
    code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from mail_archive.demo.mailbox import DemoMailbox\n"
        "from tests.demo.test_mailbox import mailbox_digest\n"
        f"demo = DemoMailbox(Path(sys.argv[1]), size={MIN_SIZE}, seed={SEED})\n"
        "demo.build()\n"
        "print(mailbox_digest(demo))\n"
    )
    environment = {**os.environ, "PYTHONHASHSEED": hash_seed}
    result = subprocess.run(  # noqa: S603 - runs this interpreter on code written above
        [sys.executable, "-c", code, str(tmp_path / "there")],
        capture_output=True,
        check=True,
        cwd=ROOT,
        env=environment,
        text=True,
    )
    here = DemoMailbox(tmp_path / "here", size=MIN_SIZE, seed=SEED)
    here.build()
    assert result.stdout.strip() == mailbox_digest(here)


# Sizes, sessions and passwords.


def test_sizes_run_from_each_accounts_edge_cases_to_100000() -> None:
    """The size is shared between the accounts, personal taking the odd message."""
    # Written out, so the command line needn't load the generator: one edge case per slot.
    assert MIN_SIZE == 2 * generator.MIN_SIZE
    assert check_size(MIN_SIZE) == MIN_SIZE
    assert check_size(MAX_SIZE) == MAX_SIZE == 100_000
    for wrong in (MIN_SIZE - 1, MAX_SIZE + 1, 0, -5):
        with pytest.raises(ValueError, match="the demo holds from"):
            check_size(wrong)
        with pytest.raises(ValueError):
            DemoMailbox(Path("unused"), size=wrong)
    assert account_sizes(5_000) == {"personal": 2_500, "work": 2_500}
    assert account_sizes(MIN_SIZE + 1) == {"personal": MIN_SIZE // 2 + 1, "work": MIN_SIZE // 2}


def test_a_session_for_an_account_without_a_demo_server_fails(demo: DemoMailbox) -> None:
    """As for an account added during a demo run: there's nothing to connect to."""
    (personal, _) = load_config(demo.backends.config_path, default_vault=demo.vault_root).accounts
    stranger = dataclasses.replace(personal, id="stranger")
    with pytest.raises(ImapConnectionError, match="no server for account 'stranger'"):
        demo.backends.open_session(stranger)
    with demo.backends.open_session(personal) as session:
        assert "X-GM-EXT-1" in session.capabilities()


def test_passwords_stay_in_memory() -> None:
    """The account commands' passwords in a demo run go nowhere else."""
    passwords = MemoryPasswords()
    assert not passwords.delete("work")
    passwords.store("work", "app-" + "pass")
    passwords.store("work", "another")
    assert passwords.delete("work")
    assert not passwords.delete("work")
    assert passwords.where == "the demo's memory"


def test_a_built_demo_isnt_built_again(tmp_path: Path) -> None:
    """A second build in the same directory would mix two demos, so it is refused."""
    built = DemoMailbox(tmp_path / "demo", size=MIN_SIZE, seed=SEED)
    built.build()
    with pytest.raises(ValueError, match="holds a demo mailbox already"):
        DemoMailbox(tmp_path / "demo", size=MIN_SIZE, seed=SEED).build()


def test_the_config_file_can_be_written_before_the_build(tmp_path: Path) -> None:
    """So a caller can read the accounts at once, as the command line does to check a command's
    usage; the build then keeps that file, and gives the same mailbox as one built at once."""
    first = DemoMailbox(tmp_path / "first", size=MIN_SIZE, seed=SEED)
    first.write_config()
    config = load_config(
        first.backends.config_path, default_vault=first.vault_root, check_vault=False
    )
    assert [account.id for account in config.accounts] == [one.id for one in ACCOUNTS]
    assert config.vault == first.vault_root
    assert not first.vault_root.exists()
    written = first.backends.config_path.read_bytes()
    first.write_config()  # Again: nothing changes.
    first.build()
    assert first.backends.config_path.read_bytes() == written
    at_once = DemoMailbox(tmp_path / "at-once", size=MIN_SIZE, seed=SEED)
    at_once.build()
    assert mailbox_digest(first) == mailbox_digest(at_once)
    with pytest.raises(ValueError, match="holds a demo mailbox already"):
        DemoMailbox(tmp_path / "first", size=MIN_SIZE, seed=SEED).write_config()


def test_the_build_reports_its_progress(tmp_path: Path) -> None:
    """As the sync and archive commands do."""
    events: list[object] = []
    DemoMailbox(tmp_path / "demo", size=MIN_SIZE, seed=SEED).build(progress=events.append)
    assert any(isinstance(event, FolderStarted) for event in events)
    archived = [event for event in events if isinstance(event, ArchiveProgress)]
    assert {event.account for event in archived} == {"personal", "work"}


# The temporary directory.


@pytest.fixture
def system_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the system's temporary directory at one of the test's own.

    Returns:
        The directory.
    """
    path = tmp_path / "tmp"
    path.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(path))
    return path


def test_a_temporary_demo_is_made_fresh_and_removed_at_the_end(system_tmp: Path) -> None:
    """Each one in a new private directory, gone once the block ends."""
    with temporary_demo(size=MIN_SIZE) as first, temporary_demo(size=MIN_SIZE) as second:
        assert first.root != second.root
        for demo in (first, second):
            assert demo.root.parent == system_tmp
            assert demo.root.name.startswith(TEMPORARY_PREFIX)
            assert demo.root.stat().st_mode & 0o077 == 0
        first.build()
        assert first.vault_root.is_dir()
    assert list(system_tmp.iterdir()) == []


@pytest.mark.parametrize("error", [RuntimeError, KeyboardInterrupt])
def test_a_temporary_demo_is_removed_however_the_block_ends(
    system_tmp: Path, error: type[BaseException]
) -> None:
    """An exception, or Ctrl-C, still removes it."""
    with pytest.raises(error), temporary_demo(size=MIN_SIZE) as demo:
        demo.build()
        raise error
    assert list(system_tmp.iterdir()) == []


@pytest.mark.parametrize(
    "interruption",
    [KeyboardInterrupt(), SystemExit(128 + signal.SIGTERM)],
    ids=["ctrl-c", "the-other-signal"],
)
def test_an_interruption_while_it_is_removed_still_removes_all_of_it(
    system_tmp: Path, monkeypatch: pytest.MonkeyPatch, interruption: BaseException
) -> None:
    """A second Ctrl-C, or SIGTERM after SIGHUP, landing while the directory is being removed,
    can't leave half of it (review of #77)."""
    real_rmtree = mailbox.shutil.rmtree
    calls: list[Path] = []

    def interrupted_once(path: Path, **options: object) -> None:
        calls.append(path)
        if len(calls) == 1:
            raise interruption
        real_rmtree(path, **options)

    monkeypatch.setattr(mailbox.shutil, "rmtree", interrupted_once)
    with pytest.raises(type(interruption)), temporary_demo(size=MIN_SIZE) as demo:
        demo.build()
    assert calls.count(calls[0]) == 2  # What the interruption stopped was removed after all.
    assert list(system_tmp.iterdir()) == []


def test_a_size_out_of_range_makes_no_directory(system_tmp: Path) -> None:
    """The size is checked before anything is made."""
    with pytest.raises(ValueError), temporary_demo(size=MAX_SIZE + 1):
        pytest.fail("the block ran")
    assert list(system_tmp.iterdir()) == []


@pytest.fixture
def default_signals() -> Iterator[None]:
    """Give SIGTERM and SIGHUP their default action for a test, and SIGINT Python's, which
    raises KeyboardInterrupt, then put back what they had."""
    before = {signum: signal.getsignal(signum) for signum in (signal.SIGINT, *CLEANUP_SIGNALS)}
    signal.signal(signal.SIGINT, signal.default_int_handler)
    for signum in CLEANUP_SIGNALS:
        signal.signal(signum, signal.SIG_DFL)
    yield
    for signum, handler in before.items():
        signal.signal(signum, handler)


def test_while_a_demo_exists_sigterm_and_sighup_end_the_run_by_raising(
    system_tmp: Path, default_signals: None
) -> None:
    """Each raises SystemExit(128 + its number), so the directory's removal runs. A second
    SIGTERM then ends the run at once, as its default comes back first, while a second SIGHUP,
    such as zsh sends a moment after the kernel's, is ignored, so the removal still finishes
    (re-check of #77). The signals themselves are sent in tests/test_cli_demo.py."""
    hook = sys.unraisablehook
    repeated = {signal.SIGTERM: signal.SIG_DFL, signal.SIGHUP: signal.SIG_IGN}
    with temporary_demo(size=MIN_SIZE):
        assert sys.unraisablehook is not hook
        for signum in CLEANUP_SIGNALS:
            handler = signal.getsignal(signum)
            assert callable(handler)
            with pytest.raises(SystemExit) as exit_info:
                handler(signum, None)
            assert exit_info.value.code == 128 + signum
            assert signal.getsignal(signum) is repeated[signum]
    assert [signal.getsignal(signum) for signum in CLEANUP_SIGNALS] == [signal.SIG_DFL] * 2
    assert sys.unraisablehook is hook
    assert list(system_tmp.iterdir()) == []


def test_a_signal_ignored_or_handled_already_is_left_so(
    system_tmp: Path, default_signals: None
) -> None:
    """Under nohup SIGHUP is ignored, and that holds; a handler someone else put in place
    stays too."""

    def theirs(signum: int, frame: object) -> None:
        pass

    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, theirs)
    with temporary_demo(size=MIN_SIZE):
        assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN
        assert signal.getsignal(signal.SIGTERM) is theirs
    assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN
    assert signal.getsignal(signal.SIGTERM) is theirs


def test_outside_the_main_thread_no_handler_is_touched(
    system_tmp: Path, default_signals: None
) -> None:
    """Python handles signals only in the main thread, so a demo made elsewhere changes none."""
    seen: list[object] = []

    def make() -> None:
        with temporary_demo(size=MIN_SIZE) as demo:
            seen.append(demo.root.is_dir())
            seen.append(signal.getsignal(signal.SIGTERM))

    worker = threading.Thread(target=make)
    worker.start()
    worker.join()
    assert seen == [True, signal.SIG_DFL]
    assert list(system_tmp.iterdir()) == []


#: A demo run in a process of its own, whose SIGTERM comes while a weakref callback runs, where
#: Python can only report the handler's SystemExit as ignored (review of #77, from its probe).
SWALLOWED = """\
import signal
import weakref

from mail_archive.demo import mailbox

signal.signal(signal.{signal}, signal.SIG_DFL)


class Thing:
    pass


def callback(ref):
    signal.raise_signal(signal.{signal})  # As if it came while this callback ran.


with mailbox.temporary_demo(size={size}):
    thing = Thing()
    ref = weakref.ref(thing, callback)
    del thing
    print("the run went on")
"""


@pytest.mark.parametrize("signum", CLEANUP_SIGNALS, ids=lambda signum: signum.name)
def test_a_signal_python_cant_raise_still_ends_the_run(
    tmp_path: Path, signum: signal.Signals
) -> None:
    """Python ignores an exception raised in a weakref callback or ``__del__``, so a SIGTERM or
    SIGHUP handled there would let the run carry on. The signal ends it anyway, at once, and
    the next demo run's sweep removes what it left (reviews of #77, from their probes)."""
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    ended = subprocess.run(  # noqa: S603 - runs this interpreter on code written above
        [sys.executable, "-c", SWALLOWED.format(signal=signum.name, size=MIN_SIZE)],
        capture_output=True,
        check=False,
        cwd=ROOT,
        env={**os.environ, "TMPDIR": str(tmp)},
        text=True,
    )
    assert ended.returncode == -signum, ended.stderr
    assert "the run went on" not in ended.stdout
    assert "Exception ignored" not in ended.stderr
    (left,) = tmp.iterdir()
    assert (left / OWNER_FILE).is_file()
    assert mailbox.remove_stale_demos(tmp) == [left]
    assert list(tmp.iterdir()) == []


@pytest.mark.parametrize(
    ("signum", "error"),
    [(signal.SIGTERM, SystemExit), (signal.SIGINT, KeyboardInterrupt)],
    ids=["SIGTERM", "SIGINT"],
)
def test_a_signal_as_the_directory_is_made_leaves_nothing(
    system_tmp: Path,
    default_signals: None,
    monkeypatch: pytest.MonkeyPatch,
    signum: signal.Signals,
    error: type[BaseException],
) -> None:
    """A signal that comes after the directory is made, but before its owner file is written,
    waits until the removal is sure, so it can't leave a directory that no sweep would ever
    recognize (review of #77, from its probe)."""
    real_mkdtemp = tempfile.mkdtemp

    def made_then_signalled(*args: object, **options: object) -> str:
        made = real_mkdtemp(*args, **options)
        signal.raise_signal(signum)  # As if it came just after the directory was made.
        return made

    monkeypatch.setattr(tempfile, "mkdtemp", made_then_signalled)
    with pytest.raises(error), temporary_demo(size=MIN_SIZE):
        pytest.fail("the block ran")
    assert list(system_tmp.iterdir()) == []


def test_a_signal_handled_as_the_signals_are_held_leaves_none_held(
    system_tmp: Path, default_signals: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A signal that comes just before Ctrl-C, SIGTERM and SIGHUP are held is handled as that
    call returns, and the call raises the handler's exit instead. They must still be let
    through, or in-process callers, the test suite among them, would ignore Ctrl-C from then on
    (delta re-check of #77, from its simulation)."""
    real_sigmask = signal.pthread_sigmask
    held = real_sigmask(signal.SIG_BLOCK, set())
    handled: list[int] = []

    def then_handled(how: int, mask: Iterable[int]) -> set[signal.Signals]:
        previous = real_sigmask(how, mask)
        if how == signal.SIG_BLOCK and mask and not handled:
            handled.append(signal.SIGTERM)
            handler = signal.getsignal(signal.SIGTERM)
            assert callable(handler)
            handler(signal.SIGTERM, None)  # As Python runs it, had SIGTERM come just before.
        return previous

    monkeypatch.setattr(mailbox.signal, "pthread_sigmask", then_handled)
    try:
        with pytest.raises(SystemExit) as exit_info, temporary_demo(size=MIN_SIZE):
            pytest.fail("the block ran")
        assert exit_info.value.code == 128 + signal.SIGTERM
        assert real_sigmask(signal.SIG_BLOCK, set()) == held
    finally:
        real_sigmask(signal.SIG_SETMASK, held)
    assert handled == [signal.SIGTERM]
    assert list(system_tmp.iterdir()) == []


def test_a_demo_records_its_owner(system_tmp: Path) -> None:
    """Its directory holds the PID of the process it belongs to."""
    with temporary_demo(size=MIN_SIZE) as demo:
        assert (demo.root / OWNER_FILE).read_text(encoding="ascii") == f"{os.getpid()}\n"


def dead_pid() -> int:
    """Return the PID of a process that has run and ended."""
    ended = subprocess.run(  # noqa: S603 - runs this interpreter on a fixed one-liner
        [sys.executable, "-c", "import os; print(os.getpid())"],
        capture_output=True,
        check=True,
        text=True,
    )
    return int(ended.stdout)


def test_only_directories_whose_owner_is_gone_are_swept(system_tmp: Path, tmp_path: Path) -> None:
    """A demo first removes the directories killed runs left (SIGKILL can't be caught), and
    nothing else: not a running demo's, not one with no owner recorded yet, not one whose
    record isn't a PID, not a file or a symbolic link, and not another name."""
    gone = dead_pid()

    def directory(name: str, owner: str | None) -> Path:
        path = system_tmp / name
        (path / "vault").mkdir(parents=True)
        if owner is not None:
            (path / OWNER_FILE).write_text(owner, encoding="ascii")
        return path

    killed = directory(f"{TEMPORARY_PREFIX}killed", f"{gone}\n")
    kept = [
        directory(f"{TEMPORARY_PREFIX}running", f"{os.getpid()}\n"),
        directory(f"{TEMPORARY_PREFIX}just-made", None),
        directory(f"{TEMPORARY_PREFIX}garbled", "a pid\n"),
        directory(f"{TEMPORARY_PREFIX}zero", "0\n"),
        directory(f"{TEMPORARY_PREFIX}negative", "-1\n"),
        directory(f"{TEMPORARY_PREFIX}too-big", "99999999999\n"),
        directory("another-name", f"{gone}\n"),
    ]
    plain = system_tmp / f"{TEMPORARY_PREFIX}a-file"
    plain.write_text(f"{gone}\n", encoding="ascii")
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "vault").mkdir(parents=True)
    (elsewhere / OWNER_FILE).write_text(f"{gone}\n", encoding="ascii")
    link = system_tmp / f"{TEMPORARY_PREFIX}a-link"
    link.symlink_to(elsewhere, target_is_directory=True)
    # The killed run's directory holds links out of it, which go without what they point at.
    precious = tmp_path / "precious"
    precious.mkdir()
    (precious / "keep.txt").write_text("keep\n", encoding="ascii")
    (killed / "out").symlink_to(precious, target_is_directory=True)
    (killed / "vault" / "out").symlink_to(precious, target_is_directory=True)

    assert mailbox.remove_stale_demos(system_tmp) == [killed]
    assert not killed.exists()
    assert all(path.is_dir() for path in kept)
    assert plain.is_file() and link.is_symlink() and (elsewhere / "vault").is_dir()
    assert (precious / "keep.txt").is_file()

    directory(f"{TEMPORARY_PREFIX}killed-again", f"{gone}\n")
    with temporary_demo(size=MIN_SIZE) as demo:
        left = sorted(path.name for path in system_tmp.iterdir() if path != demo.root)
    assert f"{TEMPORARY_PREFIX}killed-again" not in left
    assert len(left) == len(kept) + 2


def test_another_users_directory_is_never_swept(
    system_tmp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Even once its owner is gone: only this user's demo directories are this user's runs'
    to remove (review of #77)."""
    theirs = system_tmp / f"{TEMPORARY_PREFIX}theirs"
    (theirs / "vault").mkdir(parents=True)
    (theirs / OWNER_FILE).write_text(f"{dead_pid()}\n", encoding="ascii")
    uid = os.getuid()
    with monkeypatch.context() as patch:
        patch.setattr(mailbox.os, "getuid", lambda: uid + 1)  # As if theirs were another's.
        assert mailbox.remove_stale_demos(system_tmp) == []
    assert (theirs / "vault").is_dir()
    assert mailbox.remove_stale_demos(system_tmp) == [theirs]  # Once it is this user's.


def test_an_owner_file_that_isnt_a_runs_is_left_alone_and_never_waited_on(
    system_tmp: Path, tmp_path: Path
) -> None:
    """The sweep reads only a regular file, a few bytes of it, and never through a symbolic
    link: a FIFO named owner-pid would otherwise stop every later demo run, and a link to
    /dev/zero would be read forever (review of #77, from its probe; /dev/zero itself isn't
    tried here, as a regression would read it until memory ran out). None of them is a run's,
    so each directory stays."""
    gone = dead_pid()
    fifo = system_tmp / f"{TEMPORARY_PREFIX}fifo"
    fifo.mkdir()
    os.mkfifo(fifo / OWNER_FILE)
    linked = system_tmp / f"{TEMPORARY_PREFIX}linked"
    linked.mkdir()
    (tmp_path / "pid").write_text(f"{gone}\n", encoding="ascii")
    (linked / OWNER_FILE).symlink_to(tmp_path / "pid")
    folder = system_tmp / f"{TEMPORARY_PREFIX}folder"
    (folder / OWNER_FILE).mkdir(parents=True)
    swept: list[list[Path]] = []
    worker = threading.Thread(
        target=lambda: swept.append(mailbox.remove_stale_demos(system_tmp)), daemon=True
    )
    worker.start()
    worker.join(10)
    if worker.is_alive():  # Let it go, so that the test can fail rather than hang.
        os.close(os.open(fifo / OWNER_FILE, os.O_WRONLY | os.O_NONBLOCK))
        worker.join(10)
        pytest.fail("the sweep waited on a FIFO")
    assert swept == [[]]
    assert all(path.is_dir() for path in (fifo, linked, folder))


def test_a_removal_cut_short_leaves_the_owner_file_for_the_next_sweep(
    system_tmp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The owner file goes last, so a removal stopped partway, as SIGKILL would stop it, leaves
    a directory that the next demo run's sweep still recognizes, and removes."""
    root = system_tmp / f"{TEMPORARY_PREFIX}cut-short"
    for name in ("config.toml", "data/cache.db", "data/logs/mail-archive.log", "vault/vault.db"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("x", encoding="ascii")
    (root / OWNER_FILE).write_text(f"{dead_pid()}\n", encoding="ascii")
    real_rmtree = mailbox.shutil.rmtree

    def stopped(*args: object, **options: object) -> None:
        raise SystemExit(-signal.SIGKILL)  # Nothing after this runs, as after a SIGKILL.

    monkeypatch.setattr(mailbox.shutil, "rmtree", stopped)
    with pytest.raises(SystemExit):
        mailbox._remove_directory(root)
    assert (root / OWNER_FILE).is_file()
    monkeypatch.setattr(mailbox.shutil, "rmtree", real_rmtree)
    assert mailbox.remove_stale_demos(system_tmp) == [root]
    assert list(system_tmp.iterdir()) == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root can remove files from a read-only directory")
def test_a_directory_that_keeps_something_keeps_its_owner_file(system_tmp: Path) -> None:
    """What the sweep can't remove, as in a directory made read-only, keeps the owner file with
    it, and the directory isn't counted as removed, so it is never left without one; a later
    sweep removes it, once it can (delta re-check of #77, from its probe)."""
    root = system_tmp / f"{TEMPORARY_PREFIX}read-only"
    stuck = root / "vault" / "personal"
    stuck.mkdir(parents=True)
    (stuck / "message.eml").write_text("x", encoding="ascii")
    (root / "config.toml").write_text("x", encoding="ascii")
    (root / OWNER_FILE).write_text(f"{dead_pid()}\n", encoding="ascii")
    stuck.chmod(0o500)
    try:
        assert mailbox.remove_stale_demos(system_tmp) == []
        assert (root / OWNER_FILE).is_file()
        assert (stuck / "message.eml").is_file()
        assert not (root / "config.toml").exists()  # What it could remove, it did.
    finally:
        stuck.chmod(0o700)
    assert mailbox.remove_stale_demos(system_tmp) == [root]
    assert list(system_tmp.iterdir()) == []


def test_the_handlers_are_in_place_before_the_sweep(
    system_tmp: Path, default_signals: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """So a SIGTERM while the sweep runs ends the run as one later would."""
    seen: list[object] = []
    real_sweep = mailbox.remove_stale_demos

    def sweep(directory: Path) -> list[Path]:
        seen.append(signal.getsignal(signal.SIGTERM))
        return real_sweep(directory)

    monkeypatch.setattr(mailbox, "remove_stale_demos", sweep)
    with temporary_demo(size=MIN_SIZE):
        pass
    assert seen == [mailbox._exit_on_signal]


# Gmail's folder size limits.


ALL_MAIL, TRASH, SPAM = "[Gmail]/All Mail", "[Gmail]/Trash", "[Gmail]/Spam"


def gmail_counts(plan: mailbox._Plan) -> dict[str, int]:
    """Count a Gmail plan's mail where sync weighs it against Gmail's folder size limits.

    Returns:
        All Mail at the build's first sync, at its last, and once the new mail has arrived, and
        Trash and Spam, which never change.
    """
    places = [m.folder for n, m in enumerate(plan.messages) if n not in plan.left_out]
    all_mail = places.count(ALL_MAIL)
    return {
        "first sync": all_mail - len(plan.new),
        "last sync": all_mail - len(plan.deleted) - len(plan.new),
        "new mail": all_mail - len(plan.deleted),
        "trash": places.count(TRASH),
        "spam": places.count(SPAM),
    }


@pytest.mark.parametrize("count", ["first sync", "last sync", "new mail", "trash and spam"])
def test_gmails_folder_size_limits_never_keep_the_demos_sweeps_from_completing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    count: str,
) -> None:
    """While All Mail, Trash or Spam holds exactly a count that Gmail's "Folder size limits"
    cut a folder to, sync completes no sweep, so only copy couldn't show.

    Real demos meet the limits only at some sizes and seeds, so they are moved to the counts
    this one would have. The demo dodges each: the first sync waits for one more new message,
    the last has one more archived message deleted, and Trash and Spam leave out their oldest
    ordinary message. Every sync then completes its sweep: the build's, and the next one, once
    the new mail has arrived.
    """
    (personal, _) = ACCOUNTS
    size = account_sizes(LIMITS_SIZE)["personal"]
    plan = mailbox._plan(personal, size, SEED)
    counts = gmail_counts(plan)
    assert counts["trash"] >= 2 and counts["spam"] >= 2
    wanted = ["trash", "spam"] if count == "trash and spam" else [count]
    limits = frozenset(counts[name] for name in wanted)
    assert len(limits) == len(wanted)
    monkeypatch.setattr(mailbox, "GMAIL_FOLDER_LIMITS", limits)
    monkeypatch.setattr(sync_module, "GMAIL_FOLDER_LIMITS", limits)

    dodged = mailbox._plan(personal, size, SEED)
    assert not set(gmail_counts(dodged).values()) & limits
    assert len(dodged.new) == len(plan.new) + (count == "first sync")
    # More deleted, maybe two more: the last sync's count and the next's are one new apart.
    if count in ("last sync", "new mail"):
        assert len(dodged.archived) // 3 < len(dodged.deleted) <= len(dodged.archived)
    else:
        assert len(dodged.deleted) == len(dodged.archived) // 3
    # Each folder leaves out one, or one more where that one count would meet the other limit.
    left_out = [plan.messages[n] for n in sorted(dodged.left_out)]
    expected = {TRASH, SPAM} if count == "trash and spam" else set()
    assert {m.folder for m in left_out} == expected
    assert all(m.case is None for m in left_out)
    # One more new message is one fewer to pick from, so the pick may differ then.
    assert not set(dodged.archived) & set(dodged.new)
    if count != "first sync":
        assert dodged.archived == plan.archived

    built = DemoMailbox(tmp_path / "demo", size=LIMITS_SIZE, seed=SEED)
    with caplog.at_level("WARNING", logger="mail_archive"):
        built.build()  # Raises if the last sync didn't complete its sweep.
    assert not [record for record in caplog.records if "no complete sweep" in record.message]
    assert len(homes(built.servers["personal"])) == (
        len(plan.messages) - len(dodged.deleted) - len(dodged.left_out)
    )
    (account, _) = load_config(built.backends.config_path, default_vault=built.vault_root).accounts
    with closing(connect_database(built.backends.data_dir / CACHE_FILE, CACHE)) as cache:
        with built.backends.open_session(account) as session:
            assert sync_account(session, cache, account.id).swept


def test_without_the_dodge_the_limits_would_stop_the_sweep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check is real: a limit the demo isn't told of, at Trash's count, fails its build."""
    (personal, _) = ACCOUNTS
    plan = mailbox._plan(personal, account_sizes(LIMITS_SIZE)["personal"], SEED)
    trash = gmail_counts(plan)["trash"]
    monkeypatch.setattr(sync_module, "GMAIL_FOLDER_LIMITS", frozenset({trash}))
    with pytest.raises(DemoBuildError, match="didn't complete a sweep"):
        DemoMailbox(tmp_path / "demo", size=LIMITS_SIZE, seed=SEED).build()


def test_the_generated_mail_is_what_the_demo_plans_from() -> None:
    """The plan's messages are the generator's, for the account's share of the size."""
    for spec in ACCOUNTS:
        size = account_sizes(SIZE)[spec.id]
        plan = mailbox._plan(spec, size, SEED)
        assert plan.messages == tuple(generate(spec.shape, seed=SEED, size=size))
