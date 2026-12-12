"""The demo mailbox: two made-up accounts on in-memory servers, with a vault of their own.

``mail-archive --demo`` runs every command, and the TUI, against it, so that anyone can try the
app without an account (docs/decisions.md, D12). A :class:`DemoMailbox` lives in one directory,
which holds its config file, its app data dir and its vault; :func:`temporary_demo` makes that
directory fresh for a run and removes it at the end, on Ctrl-C too. Its
:attr:`~DemoMailbox.backends` are what the run works on (:mod:`mail_archive.backends`):
sessions on its servers, and passwords kept in memory. So a demo run never reads or writes the
user's own config, app data, vault or keychain.

**The accounts** (:data:`ACCOUNTS`):

- ``personal``, Gmail-style, with labels (:attr:`AccountShape.GMAIL`);
- ``work``, on a plain IMAP server, with nested folders and ``.`` between their levels
  (:attr:`AccountShape.IMAP`).

Each server holds the generator's mail (:mod:`mail_archive.demo.generator`), and the two share
the demo's size, ``personal`` taking the odd message.

**What it starts with.** :meth:`DemoMailbox.build` takes each account through the same code as
the commands do:

1. Its server is loaded with its mail, but for the newest messages.
2. It is synced into the header cache, as ``mail-archive sync`` does.
3. Some of its mail is archived, through the archive job that ``mail-archive archive`` runs: up
   to :data:`ARCHIVED` messages, picked across its folders and years, never from Trash, Junk or
   Drafts.
4. The oldest third of those are deleted from its server for good (on Gmail, from Trash too),
   and it is synced again, in a complete sweep, after which archived mail is linked to the
   server's by its bytes, and ``vault.db`` records that mail as gone from the server, as
   ``mail-archive sync`` does. It is then only in the vault, and shows as only copy (⊘).
5. Its newest messages, up to :data:`NEW`, arrive after that sync, so the next one finds new
   mail.

The generator's mail has unread and starred messages, threads that run across folders,
attachments, and the edge cases its docstring lists.

**Deterministic.** The same size and seed give the same mailbox: each server's folders,
UIDVALIDITY values, UIDs, flags, labels and bytes, and the vault's files, name for name and
byte for byte. From one build to the next, only these differ, so tests shouldn't compare them:

- what the app records of time, such as when a file was archived or a sweep ended;
- the vault's id, which each new vault draws at random: in its ``.mail-archive-vault`` marker,
  and in the name of its lock file in the app data dir;
- the log salt, which the app data dir gets once logging is set up there;
- paths that name the demo's directory, such as the config file's ``vault``, and the process
  id in a temporary demo's :data:`OWNER_FILE`.

Typical usage example:

    with temporary_demo(size=5_000, seed=1) as demo:
        demo.build()
        config = load_config(demo.backends.config_path, default_vault=demo.vault_root)
"""

import dataclasses
import os
import random
import re
import shutil
import signal
import sqlite3
import stat
import sys
import tempfile
import threading
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from types import FrameType, TracebackType
from typing import NoReturn, Self

import tomlkit

from mail_archive.backends import Backends
from mail_archive.config import (
    COLORS,
    Account,
    SmtpServer,
    load_config,
    make_account,
    make_identity,
    make_smtp_server,
)
from mail_archive.core.db import CACHE, CACHE_FILE
from mail_archive.core.db import connect as connect_database
from mail_archive.core.files import write_atomically
from mail_archive.core.imap import ImapConnectionError, ImapSession, WritableSession
from mail_archive.core.jobs import ArchiveProgress, run_archive, start_archive
from mail_archive.core.links import link_by_bytes
from mail_archive.core.models import SPECIAL_USE
from mail_archive.core.send import Envelope
from mail_archive.core.state import attach_vault, record_server_gone
from mail_archive.core.sync import (
    GMAIL_FOLDER_LIMITS,
    LOCK_DIR,
    AccountResult,
    SyncEvent,
    account_lock,
    sync_account,
)
from mail_archive.core.vault import open_vault, vault_lock

# The demo's sizes and default seed live in the package, so that the command line can read them
# without loading this module; MAX_SIZE and MIN_SIZE are here only to be imported from it.
from mail_archive.demo import DEFAULT_SEED, DEFAULT_SIZE, DemoBuildError, check_size
from mail_archive.demo import MAX_SIZE as MAX_SIZE
from mail_archive.demo import MIN_SIZE as MIN_SIZE
from mail_archive.demo.fake_server import FakeImapServer
from mail_archive.demo.generator import AccountShape, GeneratedMessage, account_spec, generate

#: The demo's SMTP server, which both of its identities send through (#18). Its host is a
#: reserved name, and nothing connects to it: the demo's send sink records what is sent.
SMTP_SERVER = make_smtp_server(
    {"name": "demo", "host": "smtp.example.com", "username": "robin.ashdown@fennick.test"}
)

#: The most messages archived from each account as the demo starts: few enough to start in a few
#: seconds, since each file is flushed to the disk itself as it is written. A small demo
#: archives a quarter of the mail it can.
ARCHIVED = 100

#: The most messages that arrive in each account after the demo's last sync: one in a hundred
#: of a small demo's, and at least one.
NEW = 20

#: The directory that :func:`temporary_demo` makes, in the system's temporary directory, starts
#: with this.
TEMPORARY_PREFIX = "mail-archive-demo-"

#: The file in that directory that records its owner's process id, so that a later run can tell
#: a directory that a run killed outright left behind, and remove it.
OWNER_FILE = "owner-pid"

#: The signals that would end a demo run without removing its directory, but for the handlers
#: :func:`temporary_demo` puts in place: SIGTERM, and SIGHUP, which closing a terminal sends.
CLEANUP_SIGNALS = (signal.SIGTERM, signal.SIGHUP)

#: The demo's directory holds its config file, its app data dir and its vault, by these names.
CONFIG_FILE = "config.toml"
DATA_DIR = "data"
VAULT_DIR = "vault"

_CONFIG_COMMENT = (
    "The demo mailbox's settings, for mail-archive --demo. This file, the vault beside it and the",
    "app data are deleted when the demo run ends.",
)


@dataclass(frozen=True, slots=True)
class DemoAccount:
    """One of the demo's accounts.

    Attributes:
        id: Its account id.
        name: What the app calls it.
        shape: The shape of its mail and of its server.
        host: Its server's name in the config file. It is a reserved name, and nothing
            connects to it: sessions go to the in-memory server.
        color: Its color.
    """

    id: str
    name: str
    shape: AccountShape
    host: str
    color: str


#: The demo's accounts, in the config file's order.
ACCOUNTS = (
    DemoAccount("personal", "Personal", AccountShape.GMAIL, "imap.example.com", COLORS[0]),
    DemoAccount("work", "Work", AccountShape.IMAP, "imap.fennick.test", COLORS[1]),
)

#: The account the demo's identity sends from, through the send sink (#18).
SENDING_ACCOUNT = ACCOUNTS[1]


class MemoryPasswords:
    """Passwords kept in memory for one demo run, so that the keychain is never used.

    Attributes:
        where: ``"the demo's memory"``, for messages.
    """

    where = "the demo's memory"

    def __init__(self) -> None:
        """Start with no passwords."""
        self._passwords: dict[str, str] = {}

    def store(self, user: str, password: str) -> None:
        """Keep a password, replacing any kept before for the same user.

        Args:
            user: The account id.
            password: The password.
        """
        self._passwords[user] = password

    def delete(self, user: str) -> bool:
        """Forget a password.

        Args:
            user: The account id.

        Returns:
            True if there was one to forget.
        """
        return self._passwords.pop(user, None) is not None


def describe_server(account: Account) -> str:
    """Say what a demo session logs in to for an account: the demo's in-memory server, since
    nothing connects to the host the config file names.

    Args:
        account: The account.

    Returns:
        The description, such as ``the demo's in-memory server for imap.example.com``.
    """
    return f"the demo's in-memory server for {account.host}"


def _no_password(account: Account) -> str:
    """Read a demo account's password: there is none, since the in-memory servers ask for none,
    so nothing reads the keychain or runs a ``password_cmd``.

    Args:
        account: The account.

    Returns:
        The empty string.
    """
    return ""


def _no_smtp_password(server: SmtpServer) -> str:
    """Read the demo's SMTP password: there is none, since its send sink asks for none, so
    nothing reads the keychain or runs a ``password_cmd`` (D12).

    Args:
        server: The SMTP server.

    Returns:
        The empty string.
    """
    return ""


@dataclass(frozen=True, slots=True)
class SentMail:
    """A message the demo's send sink recorded instead of sending it (D12, #18).

    Attributes:
        server: The SMTP server it would have gone through, by name.
        envelope: Who it would have gone from and to.
        data: The bytes that would have been handed over.
    """

    server: str
    envelope: Envelope
    data: bytes = dataclasses.field(repr=False)


class SendSink:
    """The demo's SMTP opener (:class:`~mail_archive.core.send.SmtpOpener`): its connections
    record what they are handed, and send nothing, so a demo run never sends mail (D12).

    Attributes:
        sent: What was handed over, in order.
    """

    def __init__(self) -> None:
        """Start with nothing recorded."""
        self.sent: list[SentMail] = []

    def __call__(self, server: SmtpServer, *, password: str, timeout: float) -> _SinkConnection:
        """Open a connection that records what it is handed.

        Args:
            server: The SMTP server, by which what is recorded is named.
            password: Asked for by no server here, and kept in no frame (D16).
            timeout: Unused: nothing is waited for.

        Returns:
            The connection.
        """
        del password
        return _SinkConnection(self.sent, server.name)


class _SinkConnection:
    """A connection of the demo's send sink: it records each message, and sends none."""

    def __init__(self, sent: list[SentMail], server: str) -> None:
        self._sent = sent
        self._server = server

    def submit(self, envelope: Envelope, data: bytes) -> str:
        """Record a message instead of sending it.

        Args:
            envelope: Who it would go from and to.
            data: Its bytes.

        Returns:
            What a server says once it takes a message, naming the sink.
        """
        self._sent.append(SentMail(self._server, envelope, data))
        return "2.0.0 Recorded by the demo's send sink; nothing was sent"

    def close(self) -> None:
        """Nothing to close."""

    def __enter__(self) -> Self:
        """Use the connection in a ``with`` block."""
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Nothing to close."""


def account_sizes(size: int) -> dict[str, int]:
    """Share a demo size between the accounts.

    Args:
        size: How many messages the demo holds.

    Returns:
        How many each account gets, by id: half each, ``personal`` taking the odd one.
    """
    return {"personal": size - size // 2, "work": size // 2}


class DemoMailbox:
    """The demo mailbox, in a directory of its own.

    Attributes:
        root: The directory. It holds the config file, the app data dir and the vault.
        size: How many messages the demo holds.
        seed: The generator's seed.
        servers: Each account's in-memory server, by account id, once :meth:`build` has made
            them. Tests may change their mail as another client would.
        backends: What a run on the demo works on: its config file, its app data dir, sessions
            on its servers, which :func:`describe_server` names, passwords kept in memory, and
            its send sink.
        sink: The send sink, which records the mail the demo sends instead of sending it.
    """

    def __init__(self, root: Path, *, size: int = DEFAULT_SIZE, seed: int = DEFAULT_SEED) -> None:
        """Lay out a demo mailbox in a directory, making nothing yet.

        Args:
            root: The directory: one that doesn't exist yet, or holds no demo mailbox. Its
                app data dir may be there already, as when logging was set up first.
            size: How many messages the demo is to hold.
            seed: The generator's seed: any integer.

        Raises:
            ValueError: If the size isn't from :data:`MIN_SIZE` to :data:`MAX_SIZE`.
        """
        self.root = root
        self.size = check_size(size)
        self.seed = seed
        self.servers: dict[str, FakeImapServer] = {}
        self.sink = SendSink()
        self.backends = Backends(
            config_path=root / CONFIG_FILE,
            # The config file always names the vault, and a demo run refuses one that doesn't;
            # whatever falls back stays in the demo's own directory all the same (D12).
            default_vault=root / VAULT_DIR,
            config_required=True,
            data_dir=root / DATA_DIR,
            open_session=self._open_session,
            open_writable_session=self._open_writable_session,
            read_password=_no_password,
            describe_server=describe_server,
            passwords=MemoryPasswords(),
            # Its vault is a throwaway one in this directory, so whichever disk that is on
            # doesn't matter: making it and searching it don't read /etc/fstab (#89).
            check_mounts=False,
            demo=True,
            open_smtp=self.sink,
            read_smtp_password=_no_smtp_password,
        )
        self._config_written = False

    @property
    def vault_root(self) -> Path:
        """The vault's directory, which the config file names."""
        return self.root / VAULT_DIR

    def build(
        self, *, progress: Callable[[SyncEvent | ArchiveProgress], object] | None = None
    ) -> None:
        """Make the demo mailbox: its servers, config file, header cache and vault.

        The steps are in the module's docstring. The config file is written first, unless
        :meth:`write_config` wrote it already. The servers' call logs are cleared at the end,
        so that they hold only what the run does.

        Args:
            progress: Called with each sync's events and the archive's progress, as the
                ``sync`` and ``archive`` commands report them.

        Raises:
            ValueError: If the directory holds a vault or a header cache already, or a config
                file that this demo didn't write, as when it was built before.
            DemoBuildError: If the demo can't be made as planned, as when an account's archive
                or its last sync falls short, which a regression in either would make happen.
            OSError: If the directory or a file in it can't be written.
        """
        made = (self.vault_root, self.backends.data_dir / CACHE_FILE)
        if any(path.exists() for path in made):
            raise ValueError(f"{self.root} holds a demo mailbox already")
        self.write_config()
        self.backends.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        sizes = account_sizes(self.size)
        plans = {demo.id: _plan(demo, sizes[demo.id], self.seed) for demo in ACCOUNTS}
        config = load_config(
            self.backends.config_path,
            default_vault=self.backends.default_vault,
            required=self.backends.config_required,
        )
        accounts = {account.id: account for account in config.accounts}
        uids: dict[str, dict[int, int]] = {}
        for demo in ACCOUNTS:
            plan = plans[demo.id]
            self.servers[demo.id] = server = _server(demo.shape)
            later = set(plan.new) | plan.left_out
            uids[demo.id] = _deliver(
                server, plan.messages, (n for n in range(len(plan.messages)) if n not in later)
            )
        data_dir = self.backends.data_dir
        vault = open_vault(self.vault_root, create=True, check_mounts=self.backends.check_mounts)
        with (
            closing(connect_database(data_dir / CACHE_FILE, CACHE)) as cache,
            vault_lock(data_dir / LOCK_DIR, vault),
            closing(vault.open_db()) as vault_db,
        ):
            for demo in ACCOUNTS:
                account, plan, server = accounts[demo.id], plans[demo.id], self.servers[demo.id]
                self._sync(account, cache, progress)
                found = _cache_ids(cache, account.id)
                ids = [found[plan.messages[n].folder, uids[demo.id][n]] for n in plan.archived]
                job = start_archive(vault, vault_db, cache, account.id, ids=ids)
                with self.backends.open_session(account) as session:
                    archived = run_archive(session, vault, vault_db, job, progress=progress)
                if archived.archived != len(ids) or archived.error is not None:
                    raise DemoBuildError(
                        f"the demo archived {archived.archived:,} of {len(ids):,} messages of "
                        f"{account.id}: {archived.error or archived.problems}"
                    )
                _delete(server, plan, uids[demo.id])
                swept = self._sync(account, cache, progress)
                if not swept.swept:
                    raise DemoBuildError(
                        f"the demo's sync of {account.id} didn't complete a sweep, which only "
                        f"copy needs: {swept.incomplete}"
                    )
                with attach_vault(cache, vault):  # As the sync command does after a sweep.
                    with self.backends.open_session(account) as session:
                        link_by_bytes(session, cache, vault_db, account.id)
                    record_server_gone(cache, vault_db, account.id)
                _deliver(server, plan.messages, plan.new)
        for server in self.servers.values():
            server.calls.clear()

    def _sync(
        self,
        account: Account,
        cache: sqlite3.Connection,
        progress: Callable[[SyncEvent | ArchiveProgress], object] | None,
    ) -> AccountResult:
        """Sweep an account into the header cache, as the ``sync`` command does.

        Args:
            account: The account.
            cache: The header cache.
            progress: Called with the sync's events.

        Returns:
            What the sync did.
        """
        with account_lock(self.backends.data_dir / LOCK_DIR, account.id):
            with self.backends.open_session(account) as session:
                return sync_account(session, cache, account.id, progress=progress)

    def write_config(self) -> None:
        """Write the demo's config file: its vault and its accounts, private to the user.

        :meth:`build` writes it, unless this did first. Written first, it lets a caller read
        the demo's accounts at once, rather than after the seconds a build takes: the command
        line checks a command's usage against them. Writing it again changes nothing.

        Raises:
            ValueError: If the directory holds a config file that this demo didn't write, as
                when it was built before.
            OSError: If the directory or the file can't be written.
        """
        if self._config_written:
            return
        if self.backends.config_path.exists():
            raise ValueError(f"{self.root} holds a demo mailbox already")
        self.root.mkdir(parents=True, exist_ok=True)
        document = tomlkit.document()
        for line in _CONFIG_COMMENT:
            document.add(tomlkit.comment(line))
        document.add(tomlkit.nl())
        document["vault"] = str(self.vault_root)
        # One SMTP server, the send sink's, and an identity for the work account, so that the
        # demo sends as an account of your own would, records what it sends, and adds it to the
        # work server's Sent folder (#18, D12). They come before the accounts, so that work's
        # table stays the file's last, where a key written at the end goes.
        servers = tomlkit.aot()
        fields = dataclasses.asdict(SMTP_SERVER)
        servers.append({name: value for name, value in fields.items() if value is not None})
        document["smtp_servers"] = servers
        spec = account_spec(SENDING_ACCOUNT.shape)
        identity = make_identity(
            {
                "email": spec.owner_address,
                "name": spec.owner_name,
                "account": SENDING_ACCOUNT.id,
                "smtp_server": SMTP_SERVER.name,
            }
        )
        identities = tomlkit.aot()
        fields = dataclasses.asdict(identity)
        identities.append({name: value for name, value in fields.items() if value is not None})
        document["identities"] = identities
        tables = tomlkit.aot()
        for demo in ACCOUNTS:
            account = make_account(
                {
                    "id": demo.id,
                    "name": demo.name,
                    "email": account_spec(demo.shape).owner_address,
                    "color": demo.color,
                    "host": demo.host,
                }
            )
            fields = dataclasses.asdict(account)
            tables.append({name: value for name, value in fields.items() if value is not None})
        document["accounts"] = tables
        write_atomically(self.backends.config_path, tomlkit.dumps(document).encode(), mode=0o600)
        self._config_written = True

    def _open_session(self, account: Account, *, password: str | None = None) -> ImapSession:
        """Open a session on an account's in-memory server: the demo's session factory.

        Args:
            account: The account.
            password: A password typed for the login, which the in-memory servers don't ask
                for.

        Returns:
            The session.

        Raises:
            ImapConnectionError: If the demo has no server for the account, as for one added
                during the run.
        """
        return self._server(account).connect()

    def _open_writable_session(self, account: Account, *, password: str) -> WritableSession:
        """Open a session on an account's in-memory server that may also change mail (#9).

        Args:
            account: The account.
            password: The password read for the login, as the TUI's writes give it (#238),
                which the in-memory servers don't ask for. It must be given, as to a real
                run's opener, which reads none of its own (#320).

        Returns:
            The session.

        Raises:
            ImapConnectionError: If the demo has no server for the account.
        """
        del password  # Asked for by no server here, and kept in no frame (D16).
        return self._server(account).connect_writable()

    def _server(self, account: Account) -> FakeImapServer:
        """Find an account's in-memory server.

        Args:
            account: The account.

        Returns:
            Its server.

        Raises:
            ImapConnectionError: If the demo has no server for the account, as for one added
                during the run.
        """
        server = self.servers.get(account.id)
        if server is None:
            have = ", ".join(sorted(self.servers)) or "none yet"
            raise ImapConnectionError(
                f"the demo mailbox has no server for account {account.id!r}; the accounts it "
                f"has servers for: {have}"
            )
        return server


@contextmanager
def temporary_demo(*, size: int = DEFAULT_SIZE, seed: int = DEFAULT_SEED) -> Iterator[DemoMailbox]:
    """Lay out a demo mailbox in a new temporary directory, which is removed when the block ends.

    The directory is made fresh, private to the user, in the system's temporary directory, its
    name starting with :data:`TEMPORARY_PREFIX`. It is removed however the block ends: normally,
    by an exception, by Ctrl-C, even a second one while it is being removed, and by SIGTERM or
    SIGHUP, which closing a terminal window sends. SIGTERM and SIGHUP would end the process
    without its ``finally`` blocks, so while the block runs the first of each raises
    ``SystemExit(128 + signal)``, 143 or 129, as a shell reports a process they ended. A second
    SIGTERM ends the run at once, as it would without the demo; a second SIGHUP, which zsh
    sends on its own as its terminal closes, is ignored; and a signal whose exit Python can't
    raise, as in a weakref callback, removes the directory and ends the run at once. A signal
    that is ignored, as under ``nohup``, or handled already, is left so, and the handlers come
    back when the block ends (:data:`CLEANUP_SIGNALS`).

    A run that a signal ends at once, as SIGKILL does, can't remove its directory, so the
    directory records its owner's PID in :data:`OWNER_FILE`, and each temporary demo first
    removes the directories that runs no longer running left. Ctrl-C, SIGTERM and SIGHUP wait
    while the directory is made and that file written, so that none can leave a directory
    without one.

    Args:
        size: How many messages the demo is to hold.
        seed: The generator's seed.

    Yields:
        The demo mailbox, not yet built.

    Raises:
        ValueError: If the size isn't from :data:`MIN_SIZE` to :data:`MAX_SIZE`.
    """
    check_size(size)
    temporary = Path(tempfile.gettempdir())
    root: Path | None = None

    def remove_root() -> None:
        # What the finally does, for a signal whose exit can't be raised to reach it.
        if root is not None:
            _remove(root)

    with _exiting_on(CLEANUP_SIGNALS, remove_root):
        # With the handlers in place, so that a signal during the sweep ends the run as one
        # later would; what it cuts short keeps its owner file for the next sweep.
        remove_stale_demos(temporary)
        # Signals wait while the directory is made and its owner file written, so that none
        # can leave a directory that no sweep would recognize; then they land in the try. They
        # are held inside it, as a handler can raise before that call returns, and the finally
        # must still let them through.
        held = signal.pthread_sigmask(signal.SIG_BLOCK, set())  # Only reads the mask.
        try:
            signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, *CLEANUP_SIGNALS})
            root = Path(tempfile.mkdtemp(prefix=TEMPORARY_PREFIX, dir=temporary))
            (root / OWNER_FILE).write_text(f"{os.getpid()}\n", encoding="ascii")
            signal.pthread_sigmask(signal.SIG_SETMASK, held)
            yield DemoMailbox(root, size=size, seed=seed)
        finally:
            if root is not None:
                _remove(root)
            signal.pthread_sigmask(signal.SIG_SETMASK, held)


def remove_stale_demos(directory: Path) -> list[Path]:
    """Remove the demo directories that runs killed outright, as by SIGKILL, left behind.

    Only a directory in ``directory`` that is named with :data:`TEMPORARY_PREFIX`, isn't a
    symbolic link, belongs to this user, and whose :data:`OWNER_FILE` names a process that is no
    longer running. One without that file, or whose owner can't be told, is left alone, and so
    is one whose owner file isn't a regular file, as a run writes it: a FIFO or a symbolic link
    is never read (:func:`_owner`).

    Args:
        directory: The directory that holds them: the system's temporary directory.

    Returns:
        The directories removed. One that keeps something the sweep couldn't remove keeps its
        owner file too, for a later sweep, and isn't among them (:func:`_remove_directory`).
    """
    removed: list[Path] = []
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return removed
    for entry in entries:
        if not entry.name.startswith(TEMPORARY_PREFIX):
            continue
        path = Path(entry.path)
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
            if entry.stat(follow_symlinks=False).st_uid != os.getuid():
                continue
        except OSError:
            continue
        owner = _owner(path)
        if owner is None or _running(owner):
            continue
        if _remove_directory(path):
            removed.append(path)
    return removed


#: What :data:`OWNER_FILE` holds: a process id, then a line break.
_PID = re.compile(rb"[1-9][0-9]{0,9}\n")


def _owner(directory: Path) -> int | None:
    """Read the process id that a demo directory's :data:`OWNER_FILE` records.

    The file is opened without following a symbolic link or waiting on a FIFO, and only the
    first bytes of a regular file are read, so that nothing put in its place can stall the
    sweep.

    Args:
        directory: The demo directory.

    Returns:
        The process id, or None if there's no such file yet, as a run makes its directory
        before it writes one, or it doesn't hold a process id as a run writes it.
    """
    try:
        descriptor = os.open(directory / OWNER_FILE, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return None
        text = os.read(descriptor, 16)
    except OSError:
        return None
    finally:
        os.close(descriptor)
    return int(text) if _PID.fullmatch(text) else None


def _running(pid: int) -> bool:
    """Say whether a process may be running, so that its demo directory must stay.

    Args:
        pid: The process id.

    Returns:
        False only when no process has that id; True when one has, even another user's.
    """
    try:
        os.kill(pid, 0)  # Signal 0 sends nothing: it only asks whether the process exists.
    except ProcessLookupError:
        return False
    except OSError, OverflowError:
        return True  # Another user's process has that id, or it can't be told: keep it.
    return True


@contextmanager
def _exiting_on(signals: Iterable[signal.Signals], cleanup: Callable[[], object]) -> Iterator[None]:
    """Make some signals raise ``SystemExit(128 + signal)`` while a block runs.

    Only a signal whose default action would end the process at once is changed: one that is
    ignored, or that has a handler already, keeps it. Each comes back when the block ends.
    Signals are handled only in the main thread, so elsewhere this changes nothing.

    Python can't raise an exception out of a weakref callback or ``__del__``: it reports one
    raised there as ignored, through ``sys.unraisablehook``, and goes on. So while the handlers
    are in place, that hook runs ``cleanup``, which the block's ``finally`` blocks can't now,
    then puts the signal's default back and sends it again, and the run ends at once rather
    than carry on (:func:`_exit_on_signal`).

    Args:
        signals: The signals.
        cleanup: What must happen before such a signal ends the run: the demo's, removing its
            directory.

    Yields:
        Nothing; the handlers are in place until the block ends.
    """
    replaced: dict[signal.Signals, signal.Handlers] = {}
    if threading.current_thread() is threading.main_thread():
        for signum in signals:
            if signal.getsignal(signum) is signal.SIG_DFL:
                signal.signal(signum, _exit_on_signal)
                replaced[signum] = signal.SIG_DFL
    previous = sys.unraisablehook
    hook = _signal_unless_raised(previous, cleanup) if replaced else None
    if hook is not None:
        sys.unraisablehook = hook
    try:
        yield
    finally:
        if hook is not None and sys.unraisablehook is hook:
            sys.unraisablehook = previous
        for signum, handler in replaced.items():
            signal.signal(signum, handler)


class _SignalExit(SystemExit):
    """What SIGTERM or SIGHUP raises while a demo exists: ``SystemExit(128 + signal)``.

    Attributes:
        signum: The signal's number.
    """

    def __init__(self, signum: int) -> None:
        """Make the exit for a signal.

        Args:
            signum: The signal's number.
        """
        super().__init__(128 + signum)
        self.signum = signum


def _exit_on_signal(signum: int, frame: FrameType | None) -> NoReturn:
    """End the run as the signal would, but by raising, so that ``finally`` blocks run.

    What the same signal does if it comes again changes first. A second SIGTERM ends the run at
    once, as it would without the demo, so it stays the way to make a run quit; the next demo
    run's sweep removes what that leaves (:func:`remove_stale_demos`). A second SIGHUP is
    ignored: zsh, macOS's default shell, sends its foreground job a SIGHUP of its own within a
    few milliseconds of the kernel's as their terminal closes, which mustn't stop the removal.

    Args:
        signum: The signal's number.
        frame: Where the main thread was.

    Raises:
        SystemExit: Always, with 128 plus the signal's number.
    """
    signal.signal(signum, signal.SIG_IGN if signum == signal.SIGHUP else signal.SIG_DFL)
    raise _SignalExit(signum)


def _signal_unless_raised(
    previous: Callable[[sys.UnraisableHookArgs], object], cleanup: Callable[[], object]
) -> Callable[[sys.UnraisableHookArgs], None]:
    """Wrap ``sys.unraisablehook``, so that a signal's exit that Python couldn't raise, as in a
    weakref callback or ``__del__``, still ends the run, once ``cleanup`` has run.

    Args:
        previous: The hook to pass every other exception to.
        cleanup: What must happen first, as the ``finally`` blocks the exit skips would have.

    Returns:
        The hook.
    """

    def hook(unraisable: sys.UnraisableHookArgs) -> None:
        if isinstance(unraisable.exc_value, _SignalExit):
            signum = unraisable.exc_value.signum
            try:
                # As in the finally it stands for: a second SIGTERM meanwhile ends the run at
                # once, a second SIGHUP is ignored, and Ctrl-C or the other signal is raised
                # once the removal has finished, to be dropped here.
                cleanup()
            finally:
                # With its default back, which its handler may have left ignored, as for
                # SIGHUP, the signal ends the run at once.
                signal.signal(signum, signal.SIG_DFL)
                signal.raise_signal(signum)
        previous(unraisable)

    return hook


def _remove(root: Path) -> None:
    """Remove the demo's directory and everything in it, its owner file last.

    Args:
        root: The directory.
    """
    try:
        _remove_directory(root)
    except BaseException:
        # Ctrl-C, or the other of SIGTERM and SIGHUP, while it was being removed: finish, then
        # stop. A second SIGTERM ends the run at once, which leaves the owner file; a second
        # SIGHUP is ignored.
        _remove_directory(root)
        raise


def _remove_directory(root: Path) -> bool:
    """Remove a demo's directory and everything in it, its :data:`OWNER_FILE` last.

    The owner file goes only once everything else has. So a removal cut short, as by SIGKILL,
    or one that leaves something it can't remove, as in a directory made read-only, still
    leaves a directory that the next demo run's sweep recognizes, and tries again
    (:func:`remove_stale_demos`). As with ``shutil.rmtree``, which removes what is in it, a
    symbolic link is removed, never followed, and the directory itself isn't one.

    Args:
        root: The directory.

    Returns:
        Whether it removed the directory: False if anything in it stays, or it wasn't there.
    """
    try:
        directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return False  # Gone already, or not a directory of its own.
    try:
        with os.scandir(directory) as entries:
            found = [
                (entry.name, entry.is_dir(follow_symlinks=False))
                for entry in entries
                if entry.name != OWNER_FILE
            ]
        for name, is_directory in found:
            if is_directory:
                shutil.rmtree(name, dir_fd=directory, ignore_errors=True)
            else:
                with suppress(OSError):
                    os.unlink(name, dir_fd=directory)
        with os.scandir(directory) as entries:
            if any(entry.name != OWNER_FILE for entry in entries):
                return False  # Something couldn't go, so the owner file stays with it.
        with suppress(FileNotFoundError):
            os.unlink(OWNER_FILE, dir_fd=directory)
    except OSError:
        return False  # As rmtree(ignore_errors=True) would: what can't go stays.
    finally:
        os.close(directory)
    try:
        os.rmdir(root)
    except OSError:
        return False
    return True


@dataclass(frozen=True, slots=True)
class _Plan:
    """What the demo does with one account's mail, by place in ``messages``.

    Attributes:
        messages: The account's mail, oldest first, as the generator made it.
        new: The messages that arrive after the last sync.
        archived: The messages archived, oldest first.
        deleted: The archived messages deleted from the server.
        left_out: Messages never delivered: on Gmail, the fewest of Trash's or Spam's oldest
            that keep it from holding exactly a count that Gmail's folder size limits cut a
            folder to, which would keep every sync from completing a sweep. Usually none.
    """

    messages: tuple[GeneratedMessage, ...]
    new: tuple[int, ...]
    archived: tuple[int, ...]
    deleted: tuple[int, ...]
    left_out: frozenset[int]


def _plan(demo: DemoAccount, size: int, seed: int) -> _Plan:
    """Generate an account's mail, and choose which is new, archived, deleted or left out.

    Args:
        demo: The account.
        size: How many messages it holds.
        seed: The generator's seed.

    Returns:
        The plan.
    """
    messages = tuple(generate(demo.shape, seed=seed, size=size))
    uses = {folder.name: set(folder.flags) for folder in account_spec(demo.shape).folders}
    gmail = demo.shape is AccountShape.GMAIL

    def placed(message: GeneratedMessage, *wanted: str) -> bool:
        return not uses[message.folder].isdisjoint(wanted)

    # On Gmail, sync completes no sweep while All Mail, Trash or Spam holds exactly a count that
    # Gmail's "Folder size limits" cut a folder to (GMAIL_FOLDER_LIMITS). So each sync of the
    # build, and the next one, finds none: Trash and Spam leave out their oldest ordinary
    # messages, the first sync waits for one more new message, and the second has one more
    # message deleted, until each count is clear.
    left_out: set[int] = set()
    new_count = min(NEW, max(1, size // 100))
    all_mail = sum(1 for m in messages if placed(m, "\\All"))
    if gmail:
        for use in ("\\Trash", "\\Junk"):
            held = [n for n, m in enumerate(messages) if placed(m, use)]
            spare = iter(n for n in held if messages[n].case is None)
            count = len(held)
            while count in GMAIL_FOLDER_LIMITS:
                left_out.add(next(spare))
                count -= 1
        while all_mail - new_count in GMAIL_FOLDER_LIMITS:
            new_count += 1
    arriving = [n for n, m in enumerate(messages) if not placed(m, "\\Trash", "\\Junk")]
    candidates = [
        n
        for n in arriving[: len(arriving) - new_count]
        if not placed(messages[n], "\\Drafts") and "\\Draft" not in messages[n].flags
    ]
    archived = _pick(candidates, min(ARCHIVED, len(candidates) // 4), seed=f"{demo.id}/{seed}")
    deleted_count = len(archived) // 3
    if gmail:
        while {all_mail - deleted_count - new_count, all_mail - deleted_count} & (
            GMAIL_FOLDER_LIMITS
        ):
            deleted_count += 1
        if deleted_count > len(archived):
            raise DemoBuildError("the demo can't keep Gmail's All Mail clear of its size limits")
    return _Plan(
        messages=messages,
        new=tuple(arriving[len(arriving) - new_count :]),
        archived=archived,
        deleted=archived[:deleted_count],
        left_out=frozenset(left_out),
    )


def _pick(candidates: list[int], count: int, *, seed: str) -> tuple[int, ...]:
    """Pick some of the candidates at random, the same ones for the same seed.

    A partial Fisher-Yates shuffle that uses only ``random()``, whose output for a seed is the
    same in every version of Python, as the generator's shuffle does.

    Args:
        candidates: Places in an account's mail.
        count: How many to pick.
        seed: The seed.

    Returns:
        The places picked, in ascending order: oldest first.
    """
    r = random.Random(f"mail-archive demo/{seed}").random  # noqa: S311 - demo data, not secrets
    pool = list(candidates)
    for i in range(count):
        j = i + int(r() * (len(pool) - i))
        pool[i], pool[j] = pool[j], pool[i]
    return tuple(sorted(pool[:count]))


def _server(shape: AccountShape) -> FakeImapServer:
    """Make an account's in-memory server, with every folder its shape lists.

    Args:
        shape: The account's shape.

    Returns:
        The server, holding no mail yet.
    """
    spec = account_spec(shape)
    if shape is AccountShape.GMAIL:
        server = FakeImapServer(gmail=True)
        for folder in spec.folders:
            # INBOX and Gmail's own folders are there already; the rest are labels.
            if folder.name != "INBOX" and not folder.name.startswith("[Gmail]"):
                server.add_folder(folder.name)
        return server
    server = FakeImapServer(delimiter=spec.folders[0].delimiter)
    for folder in spec.folders:
        if folder.name != "INBOX":
            use = next((flag for flag in folder.flags if flag in SPECIAL_USE), None)
            server.add_folder(folder.name, special_use=use)
    return server


def _deliver(
    server: FakeImapServer, messages: tuple[GeneratedMessage, ...], places: Iterable[int]
) -> dict[int, int]:
    """Deliver some of an account's mail to its server, in order.

    Args:
        server: The server.
        messages: The account's mail.
        places: Which of it to deliver.

    Returns:
        Each message's UID in its folder, by its place. On Gmail its folder is All Mail, Trash
        or Spam.
    """
    uids = {}
    for n in places:
        message = messages[n]
        uids[n] = server.add_message(
            message.folder,
            message.raw,
            flags=message.flags,
            internal_date=message.internal_date,
            labels=message.gm_labels,
            gm_msgid=message.gm_msgid,
            gm_thrid=message.gm_thrid,
        )
    return uids


def _cache_ids(cache: sqlite3.Connection, account: str) -> dict[tuple[str, int], int]:
    """Find the header cache's rows for an account's messages on the server.

    Args:
        cache: The header cache.
        account: The account id.

    Returns:
        Each row's id, by its folder's name and its UID.
    """
    rows = cache.execute(
        "SELECT f.name, m.uid, m.id FROM server_messages m JOIN folders f ON f.id = m.folder_id "
        "WHERE m.account = ? AND m.present = 1",
        (account,),
    )
    return {(name, uid): row_id for name, uid, row_id in rows}


def _delete(server: FakeImapServer, plan: _Plan, uids: dict[int, int]) -> None:
    """Delete the plan's archived messages from the server for good, as another client would.

    On Gmail, deleting from All Mail moves a message to Trash, so it is deleted from Trash too.

    Args:
        server: The server.
        plan: The plan.
        uids: Each delivered message's UID in its folder, by its place.
    """
    folders: dict[str, list[int]] = {}
    for n in plan.deleted:
        folders.setdefault(plan.messages[n].folder, []).append(uids[n])
    if not server.gmail:
        for folder, gone in sorted(folders.items()):
            server.expunge(folder, gone)
        return
    trash = server.special_folder("\\Trash")
    before = set(_uids(server, trash))
    for folder, gone in sorted(folders.items()):
        server.expunge(folder, gone)
    server.expunge(trash, sorted(set(_uids(server, trash)) - before))


def _uids(server: FakeImapServer, folder: str) -> list[int]:
    """List the UIDs in one of a server's folders.

    Args:
        server: The server.
        folder: The folder.

    Returns:
        The UIDs, ascending.
    """
    with server.connect() as session:
        session.examine(folder)
        return session.search_all_uids()
