"""Isolation for every test: an in-memory keychain, and a throwaway home, config and data dir.

Nothing in the suite may touch the real keychain, ``~/.config``, the app data dir or the vault,
or depend on the machine's own ``/etc/fstab``, or on whether pytest's standard input is a
terminal; nor ask the real ISPDB, autoconfig servers or DNS for a domain's servers (#34, D14).

It also lets through the one warning that isn't ours: see :func:`pytest_sessionfinish`. And
``--shard`` runs a part of the suite, as each of CI's test jobs does: see
:func:`pytest_collection_modifyitems`.
"""

import argparse
import http.client
import itertools
import logging
import os
import re
import shutil
import sqlite3
import statistics
import threading
import time
import tomllib
import warnings
from collections import Counter, defaultdict
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping, MutableMapping
from contextlib import closing, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import dns.resolver
import keyring
import pytest
from keyring.backend import KeyringBackend
from keyring.errors import PasswordDeleteError

from mail_archive import cli
from mail_archive.core import vault

if TYPE_CHECKING:
    from mail_archive.demo.mailbox import DemoMailbox
    from tests.tls_imap import Certificates


class MemoryKeyring(KeyringBackend):
    """A keyring backend that keeps passwords in a dict."""

    priority = 1

    def __init__(self) -> None:
        """Start with no passwords."""
        super().__init__()
        self.passwords: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        """Return a saved password, or ``None``."""
        return self.passwords.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        """Save a password."""
        self.passwords[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        """Delete a saved password, as real backends do: an error if there is none."""
        if self.passwords.pop((service, username), None) is None:
            raise PasswordDeleteError("no such password")


# Set at import, before any test module loads, so no code can ever reach the real keychain.
keyring.set_keyring(MemoryKeyring())

#: The one warning the suite lets through: pytest-textual-snapshot dates its HTML report with
#: ``datetime.utcnow()``, which Python deprecated in 3.12. It is raised only when a snapshot
#: test fails, as the report is written.
SNAPSHOT_UTCNOW = r"datetime\.datetime\.utcnow\(\) is deprecated"


@pytest.hookimpl(wrapper=True, trylast=True)
def pytest_sessionfinish() -> Generator[None, object, object]:
    """Let the snapshot plugin's own ``utcnow`` warning through while the report is written.

    ``uv run pytest -W error`` (CONTRIBUTING.md) would otherwise end a run with a failed
    snapshot test in :data:`SNAPSHOT_UTCNOW` rather than in the report that says what changed.
    The filter can't live in ``pyproject.toml``: pytest applies the command line's ``-W`` after
    the ``filterwarnings`` option, so ``-W error`` takes precedence over it. Applied here, it is
    narrower than that: this message, this category, this module, and only while the hook runs.

    Yields:
        Nothing; the hook's other implementations run inside.

    Returns:
        What they return.
    """
    with warnings.catch_warnings():
        warnings.filterwarnings(
            "default",
            message=SNAPSHOT_UTCNOW,
            category=DeprecationWarning,
            module=r"pytest_textual_snapshot",
        )
        return (yield)


#: How long a test of each test file takes on CI's runner, which ``--shard`` deals files out by.
#: ``tests/durations.py`` makes it from CI's runs (#426).
DURATIONS = Path(__file__).with_name("durations.toml")


def pytest_addoption(parser: pytest.Parser) -> None:
    """Add ``--shard K/N``, which runs the Kth of N parts of the tests (#409)."""
    parser.addoption(
        "--shard",
        type=shard,
        metavar="K/N",
        help="run only the Kth of N parts of the tests, each a set of whole test files that "
        "takes about as long on CI as the others (tests/durations.toml); CI's test jobs each "
        "run one",
    )


def shard(value: str) -> tuple[int, int]:
    """Read ``--shard``'s value.

    Args:
        value: ``K/N``, such as ``1/4``.

    Returns:
        K and N.

    Raises:
        argparse.ArgumentTypeError: Unless K and N are whole numbers with 1 <= K <= N.
    """
    match = re.fullmatch(r"([1-9][0-9]*)/([1-9][0-9]*)", value)
    if match is None or int(match[1]) > int(match[2]):
        raise argparse.ArgumentTypeError(f"{value!r} isn't K/N with 1 <= K <= N, such as 1/4")
    return int(match[1]), int(match[2])


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """With ``--shard K/N``, run only the Kth part's tests, and report the others deselected.

    It runs once ``-m`` and ``-k`` have chosen, so the N parts divide a run's tests between
    them, and each runs in exactly one. A test file goes whole into one part, so its tests
    share a process, in their order, as in a run of the whole suite (:func:`shard_files`).
    """
    chosen = config.getoption("shard")
    if chosen is None:
        return
    number, count = chosen
    mine = shard_files(Counter(file_of(item) for item in items), count)[number - 1]
    config.hook.pytest_deselected(items=[item for item in items if file_of(item) not in mine])
    items[:] = [item for item in items if file_of(item) in mine]


def file_of(item: pytest.Item) -> str:
    """Give the file a test is in, as its node id names it, such as ``tests/test_cli.py``."""
    return item.nodeid.partition("::")[0]


def shard_files(tests: Mapping[str, int], count: int) -> list[set[str]]:
    """Deal test files out into parts that each take about as long on CI's runner.

    The files go out slowest first, by :func:`file_durations`, each to the part with the least
    time so far, the first such part on a tie, so every process deals the same parts from the
    same tests.

    Args:
        tests: How many tests of each file were collected, by :func:`file_of`.
        count: How many parts.

    Returns:
        Each part's files, in order.
    """
    durations = file_durations(tests)
    parts: list[set[str]] = [set() for _ in range(count)]
    loads = [0] * count
    for name in sorted(durations, key=lambda name: (-durations[name], name)):
        lightest = loads.index(min(loads))
        parts[lightest].add(name)
        loads[lightest] += durations[name]
    return parts


def file_durations(tests: Mapping[str, int]) -> dict[str, int]:
    """Say how long each test file's tests take on CI's runner, from :data:`DURATIONS`.

    Args:
        tests: How many tests of each file were collected, by :func:`file_of`.

    Returns:
        Each file's milliseconds: its number of tests times what :data:`DURATIONS` gives a test
        of it, or, for a file it doesn't list, the median of its directory's files there, or of
        all its files for a directory it doesn't list.
    """
    each: dict[str, int] = tomllib.loads(DURATIONS.read_text())
    by_directory: defaultdict[str, list[int]] = defaultdict(list)
    for name, milliseconds in each.items():
        by_directory[name.rpartition("/")[0]].append(milliseconds)
    medians = {folder: statistics.median_low(times) for folder, times in by_directory.items()}
    everywhere = statistics.median_low(each.values())
    return {
        name: number * each.get(name, medians.get(name.rpartition("/")[0], everywhere))
        for name, number in tests.items()
    }


@pytest.fixture(autouse=True)
def memory_keyring() -> MemoryKeyring:
    """Give each test an empty in-memory keychain.

    Returns:
        The keychain the code under test uses.
    """
    backend = MemoryKeyring()
    keyring.set_keyring(backend)
    return backend


@pytest.fixture(autouse=True)
def isolated_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Point HOME and the XDG dirs into tmp_path, and undo any logging setup afterwards.

    HOME covers ``~/.config``, ``~/MailArchive`` and the macOS data dir; ``XDG_DATA_HOME`` covers
    the data dir wherever platformdirs reads it.
    """
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    yield
    root = logging.getLogger()
    for handler in [handler for handler in root.handlers if handler.get_name() == "mail-archive"]:
        root.removeHandler(handler)
        handler.close()
    logging.getLogger("mail_archive").setLevel(logging.NOTSET)


@pytest.fixture(autouse=True)
def fstab(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Have the vault read ``/etc/fstab`` from tmp_path, where there's none until a test writes it.

    So the machine's own mount points never decide whether a test can make a vault, and the
    suite runs alike on macOS, which usually has no ``/etc/fstab``, and on Linux, which has one.

    Returns:
        The file the vault reads in place of ``/etc/fstab``. Its directory doesn't exist yet.
    """
    assert vault._FSTAB == Path("/etc/fstab")  # What the app reads, which no test does.
    path = tmp_path / "etc" / "fstab"
    monkeypatch.setattr(vault, "_FSTAB", path)
    return path


@pytest.fixture(autouse=True)
def no_lookups(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Fail any test that would reach the network for server auto-detection (#34, D14): an
    HTTPS connection, or a DNS resolver. A test of the look-ups puts fakes of its own there.

    The failure is also checked once the test ends, since a job's thread turns what it raises
    into a notification.

    Yields:
        What each refused one was given; a test of this fixture clears it.
    """
    reached: list[str] = []

    class Refused:
        def __init__(self, *args: object, **kwargs: object) -> None:
            reached.append(f"{args} {kwargs}")
            raise AssertionError("a test reached the network to look a server up")

    monkeypatch.setattr(http.client, "HTTPSConnection", Refused)
    monkeypatch.setattr(dns.resolver, "Resolver", Refused)
    yield reached
    assert reached == [], "a test reached the network to look a server up"


@pytest.fixture(autouse=True)
def terminal_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    """Have a run that opens the TUI find a terminal on its standard input, as in a terminal
    window, whatever pytest's own is: so a test that opens it through ``main()`` passes in CI
    too, whose standard input isn't one (#137). The check itself is tested by real runs, in
    processes of their own, each with a real standard input."""
    monkeypatch.setattr(cli, "_reads_a_terminal", lambda: True)


#: The time zones a test of the local zone's dates runs in, set as the process's own: one west
#: of UTC, then one east.
LOCAL_ZONES = ("America/Chicago", "Asia/Tokyo")


@pytest.fixture(params=LOCAL_ZONES)
def local_zone(request: pytest.FixtureRequest) -> Iterator[str]:
    """Run in a time zone set as the local one, as the app runs in the machine's (D18): ``TZ``,
    then ``time.tzset()``, for each zone of :data:`LOCAL_ZONES`, or those a test gives it
    (``indirect``), so that no test depends on the machine's own. Both are restored afterwards.

    Yields:
        The zone's name, by which ``zoneinfo`` reads the zone the test checks against.
    """
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("TZ", request.param)
        time.tzset()
        yield request.param
    time.tzset()


# Tells which of two fake mounts, a drive's or a bind's, was mounted first.
_CLOCK = itertools.count()


class Mounts(set[Path]):
    """The directories the ``mounted`` fixture has a drive mounted on, each with when it was."""

    def __init__(self) -> None:
        """Start with nothing mounted."""
        super().__init__()
        self.since: dict[Path, int] = {}

    def add(self, path: Path) -> None:
        """Mount a drive at a directory now, unless one is mounted there already."""
        if path not in self:
            self.since[path] = next(_CLOCK)
        super().add(path)

    def update(self, *paths: Iterable[Path]) -> None:
        """Mount a drive at each of some directories now, as :meth:`add` does."""
        for each in paths:
            for path in each:
                self.add(path)


@dataclass(frozen=True)
class _Bind:
    """A bind mount the ``bound`` fixture has mounted."""

    source: Path
    recursive: bool
    since: int


class Binds(MutableMapping[Path, Path]):
    """The bind mounts the ``bound`` fixture has mounted: each mount point, with its source.

    Setting one mounts a plain bind there now, as ``mount --bind`` does; :meth:`mount` mounts
    an rbind too. Deleting one, or clearing them, unmounts it.
    """

    def __init__(self, drives: Mounts) -> None:
        """Start with no bind mounted.

        Args:
            drives: The drives that are mounted, from the ``mounted`` fixture.
        """
        self._drives = drives
        self._binds: dict[Path, _Bind] = {}

    def __getitem__(self, mount_point: Path) -> Path:
        """Give the source of the bind mounted at a directory."""
        return self._binds[mount_point].source

    def __setitem__(self, mount_point: Path, source: Path) -> None:
        """Mount a plain bind of a directory at another now."""
        self.mount(mount_point, source)

    def __delitem__(self, mount_point: Path) -> None:
        """Unmount the bind at a directory."""
        del self._binds[mount_point]

    def __iter__(self) -> Iterator[Path]:
        """Go through the binds' mount points."""
        return iter(self._binds)

    def __len__(self) -> int:
        """Count the binds."""
        return len(self._binds)

    def mount(self, mount_point: Path, source: Path, *, recursive: bool = False) -> None:
        """Mount a bind of a directory at another now, in place of any bind there.

        Args:
            mount_point: Where.
            source: The directory it shows there.
            recursive: Mount an rbind, as ``mount --rbind`` does, rather than a plain bind.
        """
        self._binds[mount_point] = _Bind(source, recursive, next(_CLOCK))

    def samefile(self, first: str, second: Path) -> bool:
        """Say whether two paths are one directory, as ``os.path.samefile()`` would.

        A bind shows its source at its mount point, so the two are one directory, and so is
        each path below the source with the same path below the mount point, as long as the
        bind shows whatever is mounted between them (:meth:`_shows`). Any other two are
        compared for real.
        """
        one, other = Path(first), Path(second)
        for mount_point, bind in self._binds.items():
            for view, path in ((one, other), (other, one)):
                below = path.relative_to(bind.source) if path.is_relative_to(bind.source) else None
                if below is not None and view == mount_point / below:
                    return self._shows(bind, path)
        return os.path.samefile(one, other)

    def _shows(self, bind: _Bind, path: Path) -> bool:
        """Say whether a bind shows each drive or bind mounted along a path below its source.

        As Linux does with shared propagation, systemd's default: an rbind shows each, from
        before it or after; a plain bind shows only those mounted after it, and in place of one
        mounted before it, shows the directory that is mounted over, on the disk below.
        """
        drives = [(point, self._drives.since[point]) for point in self._drives]
        binds = [(point, other.since) for point, other in self._binds.items() if other is not bind]
        return all(
            bind.recursive or since > bind.since
            for point, since in drives + binds
            if point != bind.source and point.is_relative_to(bind.source)
            if path.is_relative_to(point)
        )


@pytest.fixture
def mounted(monkeypatch: pytest.MonkeyPatch) -> Mounts:
    """Fake which directories have a drive mounted on them, as ``os.path.ismount()`` sees it.

    The vault still goes into each such directory, as it does to mount an automount point's
    drive, so each must be one.

    Returns:
        The directories that count as mounted: none at first. Tests add and remove them, and
        each is mounted when it is added, for the ``bound`` fixture.
    """
    mounts = Mounts()
    monkeypatch.setattr(vault, "_ismount", lambda path: Path(path) in mounts)
    return mounts


@pytest.fixture
def bound(mounted: Mounts, monkeypatch: pytest.MonkeyPatch) -> Binds:
    """Fake which bind mounts are mounted, and what each shows, as ``os.path.samefile()`` sees it.

    No test can mount anything. While a bind mount is mounted, its mount point is the same
    directory as its source, which is what the vault asks of one, and each path below the
    mount point is the same directory as the path below the source, if the bind shows what is
    mounted along it, which the vault asks of a mount point below the source (round 6 of #75).
    An rbind shows every drive and bind mounted there; a plain bind only what was mounted
    after it, as with systemd's shared propagation (:meth:`Binds.samefile`). The paths are
    compared as the tests give them, which have no symbolic links in them.

    Returns:
        The mounted binds: none at first. Tests mount and unmount them.
    """
    assert vault._samefile is os.path.samefile  # What the app asks.
    binds = Binds(mounted)
    monkeypatch.setattr(vault, "_samefile", binds.samefile)
    return binds


def write_fstab(path: Path, *mount_points: Path, options: str = "defaults,nofail") -> None:
    """Write an fstab file that mounts a drive at each of some directories, as a system's does.

    Args:
        path: The file, such as the ``fstab`` fixture's.
        *mount_points: Where each drive mounts. A space, tab, newline or backslash in one is
            written as fstab's octal escape, such as ``\\040`` for a space.
        options: Each entry's mount options.
    """
    lines = ["# <file system> <mount point> <type> <options> <dump> <pass>"]
    for number, mount_point in enumerate(mount_points, 1):
        lines.append(f"LABEL=drive{number}\t{escaped(mount_point)}\text4\t{options}\t0\t2")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n")


def write_bind(path: Path, source: Path, mount_point: Path, options: str = "bind,nofail") -> None:
    """Add an fstab entry that bind-mounts a directory at another, as a system's does.

    Args:
        path: The file, such as the ``fstab`` fixture's.
        source: The directory mounted there. A space, tab, newline or backslash in it is
            written as fstab's octal escape, as in the mount point.
        mount_point: Where it is mounted.
        options: The entry's mount options, which make it a bind mount: ``bind`` or ``rbind``.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as file:
        file.write(f"{escaped(source)}\t{escaped(mount_point)}\tnone\t{options}\t0\t0\n")


def escaped(path: Path) -> str:
    """Write a path as fstab does.

    Args:
        path: The path.

    Returns:
        It, with each space, tab, newline or backslash as an octal escape, such as ``\\040``
        for a space.
    """
    return "".join(
        f"\\{ord(character):03o}" if character in " \t\n\\" else character
        for character in str(path)
    )


def at_once[T](call: Callable[[], T], *fifos: Path) -> T:
    """Run a call that must never wait on a FIFO, so that one that does fails rather than hangs.

    The call runs on a thread of its own. If it hasn't returned within 10 seconds, each FIFO is
    opened for writing once, which lets a reader waiting in its open go on, and the test fails,
    as the demo's sweep test does (#215).

    Args:
        call: The call. It runs on another thread, so it opens its own database connections.
        *fifos: The FIFOs it might wait on.

    Returns:
        What it returned.
    """
    returned: list[T] = []
    raised: list[BaseException] = []

    def run() -> None:
        try:
            returned.append(call())
        except BaseException as error:
            raised.append(error)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(10)
    if worker.is_alive():  # Let it go, so that the test can fail rather than hang.
        for fifo in fifos:
            with suppress(OSError):
                os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
        worker.join(10)
        pytest.fail("it waited on a FIFO")
    if raised:
        raise raised[0]
    return returned[0]


#: The shared demo mailbox's size and seed: big enough that its folders hold mail of every state
#: and fill a 40-line screen, small enough to build in a couple of seconds.
DEMO_SIZE = 400
DEMO_SEED = 11


@pytest.fixture(scope="session")
def demo_mailbox(tmp_path_factory: pytest.TempPathFactory) -> Iterator[DemoMailbox]:
    """A demo mailbox built once for the session, for the tests that only read it: the list's
    queries and the TUI (#7).

    The home and XDG directories point elsewhere while it is built, as for every test. Tests
    that change it work on a copy (:func:`copy_demo`).

    Yields:
        The demo, built: synced, partly archived, and with only-copy mail.
    """
    from mail_archive.demo.mailbox import DemoMailbox  # Only the tests that ask load the demo.

    root = tmp_path_factory.mktemp("demo-mailbox")
    with pytest.MonkeyPatch.context() as patch:
        for name in ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
            patch.setenv(name, str(root / "elsewhere" / name))
        built = DemoMailbox(root / "demo", size=DEMO_SIZE, seed=DEMO_SEED)
        built.build()
    yield built


def copy_demo(demo: DemoMailbox, root: Path, *, servers: bool = False) -> DemoMailbox:
    """Copy a built demo mailbox into a directory, for a test that changes it.

    Each database is copied through SQLite's backup API, which reads one consistent snapshot,
    WAL included, whatever connections are open; the files SQLite keeps beside it (``-wal``,
    ``-shm`` and ``-journal``) are left out. Other tests' connections to the shared demo make
    and delete the WAL and its index as they open and close, even in the middle of a copy.

    Its config file names its vault by path, so the copy's is rewritten to name the copy's own.

    Args:
        demo: The demo.
        root: Where the copy goes; it must not exist.
        servers: Whether the copy's sessions reach the demo's own servers, as the TUI's
            reader fetches mail through them. Those tests only read the servers: the call
            logs they add to are the shared demo's. Without, the copy has no servers, as
            with the network off.

    Returns:
        The copy.
    """
    from mail_archive.demo.mailbox import CONFIG_FILE, VAULT_DIR, DemoMailbox

    shutil.copytree(
        demo.root,
        root,
        symlinks=True,
        ignore=shutil.ignore_patterns("*.db", "*.db-wal", "*.db-shm", "*.db-journal"),
    )
    for database in demo.root.rglob("*.db"):
        copy = root / database.relative_to(demo.root)
        with (
            closing(sqlite3.connect(database, autocommit=True)) as source,
            closing(sqlite3.connect(copy, autocommit=True)) as target,
        ):
            source.backup(target)
    config = root / CONFIG_FILE
    config.write_text(config.read_text().replace(str(demo.root / VAULT_DIR), str(root / VAULT_DIR)))
    copy = DemoMailbox(root, size=demo.size, seed=demo.seed)
    if servers:
        copy.servers = demo.servers
    return copy


@pytest.fixture(scope="session")
def smtp_certificates(tmp_path_factory: pytest.TempPathFactory) -> Certificates:
    """A test CA and its server certificates, made once per run for the SMTP tests (#18), or a
    skip without openssl.

    Returns:
        The certificates.
    """
    from tests.tls_imap import make_certificates  # Only the tests that ask make certificates.

    try:
        return make_certificates(tmp_path_factory.mktemp("smtp-tls"))
    except FileNotFoundError:
        pytest.skip("openssl isn't on PATH; these tests use it to make certificates")
