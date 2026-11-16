"""Changing the config from the TUI: the look the settings screen sets, and the account the
add-account screen adds, after a connection test when asked; each a job on a thread worker (D6).

Adding an account does what ``mail-archive account add`` does
(:func:`mail_archive.cli._account_add`). First the account is checked against the config file
as it is now: an id the file has already, or one retired for another user or server (D7), is
refused before the password goes anywhere, so a refused add doesn't replace, then delete, a
password the keychain keeps for another account under that id. Then the password goes to the
run's password store, the keychain for a run of your own, and the account into the config
file through :func:`~mail_archive.config.add_account`, which keeps the file's comments and
writes a new file with mode 0600. If that fails, the password is taken back out of the store.
So it is when ``vault.db`` can't be read, which hides a retirement from the check: then, as
with ``account add``, the password stored may have replaced one the keychain had under the id.
An account with a ``password_cmd`` keeps nothing in the store. The connection test logs in and
says what the server has, as ``mail-archive account test`` does
(:func:`mail_archive.cli._account_test`), through the run's read-only sessions; with a typed
password, it logs in with that, so nothing is saved before the user adds the account.

**One edit at a time.** A look's save and an add each read the config file, then write it,
holding one lock, so that neither writes the file as it read it over the other's edit.

**Passwords never show** (D7, D16). A typed password travels in a :class:`NewAccount`, whose
repr leaves it out, and goes only to the store or to the login. What a failure says comes from
the server, the store or the config, never quoting it, and reaches the screen on one line as
plain text (D20).

**What a job tells the app.** Beside its notes, a job posts :class:`LoginTested` or
:class:`AccountAdded` to the app, which hands it to the add-account screen if it is still
open, a test's result only to the screen that started it; the app takes the accounts an add
leaves in the file, so its sidebar lists the new one at once.

**Looking a server up (#34).** :func:`find_servers` runs auto-detection
(:func:`mail_archive.autodetect.detect`) for the address the form gives, when the user presses
its Look up button: its progress names each service as it is asked (D16), and it posts
:class:`ServersFound`, which the app hands only to the screen that asked. It saves nothing.
"""

import contextlib
import dataclasses
import logging
import sqlite3
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field

from textual.message import Message

from mail_archive.autodetect import Found, Lookups, detect
from mail_archive.backends import Backends
from mail_archive.config import (
    Account,
    Config,
    ConfigError,
    add_account,
    load_config,
    retirement_conflict,
    save_look,
)
from mail_archive.core.db import DatabaseError
from mail_archive.core.imap import ImapError
from mail_archive.core.vault import VaultError, retired_accounts
from mail_archive.credentials import CredentialError
from mail_archive.tui.text import one_line
from mail_archive.tui.work import Reporter

logger = logging.getLogger(__name__)

#: Held while a job reads, then writes, the config file: a look saved and an account added at
#: once would each write the file as it read it, and drop the other's edit.
_CONFIG_LOCK = threading.Lock()

#: What adding an account, or testing its login, can expect to go wrong: each says why.
_EXPECTED = (ConfigError, CredentialError, ImapError, VaultError, DatabaseError, sqlite3.Error)


@dataclass(frozen=True, slots=True)
class NewAccount:
    """An account the add-account screen is about to add or test, with its password.

    Attributes:
        account: The account, as it will be saved.
        password: The password typed for it, which the repr leaves out; None when the account
            has a ``password_cmd``.
    """

    account: Account
    password: str | None = field(default=None, repr=False)


class LoginTested(Message):
    """A connection test has ended: logged in, or why not.

    Attributes:
        account: The account tested.
        server: What the login reached, such as ``imap.example.com:993 with TLS``, safe to
            draw; empty when it failed.
        folders: How many folders it lists.
        problem: Why the login failed, safe to draw on one line; None when it worked.
    """

    def __init__(
        self,
        account: Account,
        *,
        server: str = "",
        folders: int = 0,
        problem: str | None = None,
    ) -> None:
        """Make the message.

        Args:
            account: The account tested.
            server: What the login reached.
            folders: How many folders it lists.
            problem: Why the login failed, if it did.
        """
        super().__init__()
        self.account = account
        self.server = server
        self.folders = folders
        self.problem = problem


class AccountAdded(Message):
    """An add has ended: the account is in the config file, or why not.

    Attributes:
        account: The account to add.
        config: The config file's settings once the account is in it; None when it isn't.
        resumed: Whether its id was retired, so that it carries on with the id's mail in the
            vault (D7).
        problem: Why the account wasn't added, safe to draw on one line; None when it was.
    """

    def __init__(
        self,
        account: Account,
        *,
        config: Config | None = None,
        resumed: bool = False,
        problem: str | None = None,
    ) -> None:
        """Make the message.

        Args:
            account: The account to add.
            config: The config file's settings, with the account in them.
            resumed: Whether its id was retired.
            problem: What went wrong, if anything did.
        """
        super().__init__()
        self.account = account
        self.config = config
        self.resumed = resumed
        self.problem = problem


class ServersFound(Message):
    """A look-up of an address's server has ended (#34): what it found, if anything.

    Attributes:
        email: The address looked up, as the form gave it.
        found: The server found; None when nothing was, or the look-up was stopped.
        stopped: Whether it was stopped before it found one.
    """

    def __init__(self, email: str, found: Found | None, *, stopped: bool = False) -> None:
        """Make the message.

        Args:
            email: The address looked up.
            found: The server found, if any.
            stopped: Whether it was stopped.
        """
        super().__init__()
        self.email = email
        self.found = found
        self.stopped = stopped


def find_servers(reporter: Reporter, *, lookups: Lookups, email: str) -> None:
    """Look up an address's server, as ``account add`` offers to: a job's body. Its progress
    names each service as it is asked (D16). Nothing is saved.

    Args:
        reporter: The job's reporter.
        lookups: Where the look-ups go.
        email: The address, whose domain :func:`~mail_archive.autodetect.domain_of` reads.
    """
    found = detect(
        email,
        lookups,
        asking=lambda service: reporter.progress(f"Asking {service}…"),
        stopping=lambda: reporter.stopping,
    )
    reporter.post(ServersFound(email, found, stopped=found is None and reporter.stopping))


def save(reporter: Reporter, *, backends: Backends, settings: Mapping[str, str]) -> None:
    """Save the look in the config file: a job's body.

    Args:
        reporter: The job's reporter.
        backends: What the run works on: its config file.
        settings: The settings to save, such as ``{"theme": "light"}``.
    """
    try:
        with _CONFIG_LOCK:
            save_look(
                settings,
                backends.config_path,
                default_vault=backends.default_vault,
                required=backends.config_required,
            )
    except ConfigError as error:
        reporter.note(f"Couldn't save the settings: {error}", "error")


def try_login(reporter: Reporter, *, backends: Backends, new: NewAccount) -> None:
    """Test a new account's connection: log in to its server, and count its folders, as
    ``mail-archive account test`` does; a job's body. Nothing is saved, and nothing on the
    server changes.

    Args:
        reporter: The job's reporter.
        backends: What the run works on: its sessions.
        new: The account, with the password typed for it, if any.
    """
    account = new.account
    try:
        with backends.open_session(account, password=new.password) as session:
            folders = session.list_folders()
    except _EXPECTED as error:
        # Only the kind in the log: what a server says may name the account (D16).
        logger.info("the connection test of %s failed: %s", account.id, type(error).__name__)
        reporter.post(LoginTested(account, problem=one_line(str(error) or type(error).__name__)))
        return
    server = one_line(backends.describe_server(account))
    reporter.post(LoginTested(account, server=server, folders=len(folders)))


def add(reporter: Reporter, *, backends: Backends, new: NewAccount) -> None:
    """Add an account, as ``mail-archive account add`` does: a job's body.

    Args:
        reporter: The job's reporter.
        backends: What the run works on: its config file, its vault and its password store.
        new: The account, with the password typed for it, if any.
    """
    account = new.account
    try:
        with _CONFIG_LOCK:  # From the check to the add, or the password taken back.
            config, resumed = _add(backends, new)
    except _EXPECTED as error:
        logger.info("adding %s failed: %s", account.id, type(error).__name__)
        reporter.post(AccountAdded(account, problem=one_line(str(error) or type(error).__name__)))
        return
    reporter.post(AccountAdded(account, config=config, resumed=resumed))


def _add(backends: Backends, new: NewAccount) -> tuple[Config, bool]:
    """Check the account against the config file, store the password, then add the account;
    take the password back if the add fails.

    Returns:
        The file's settings with the account added after the others, as
        :func:`~mail_archive.config.add_account` adds it; and whether the account's id was
        retired, so that it now carries on with the id's mail.

    Raises:
        ConfigError: If the file can't be read or written, has an account with the id
            already, or its id is retired for another user or server.
        CredentialError: If the password can't be stored, or none was given.
    """
    account, passwords = new.account, backends.passwords
    config = load_config(
        backends.config_path,
        default_vault=backends.default_vault,
        required=backends.config_required,
        check_vault=False,
    )
    # Before the password is stored, as account add checks before it asks for one: the store
    # would replace the password of the account that has the id, then the refused add delete it.
    if any(existing.id == account.id for existing in config.accounts):
        raise ConfigError(
            config.path, "accounts", f"there's already an account with the id {account.id!r}"
        )
    try:
        retired = retired_accounts(config.vault).get(account.id)
    except sqlite3.Error:
        retired = None  # add_account says what's wrong with vault.db.
    conflict = retirement_conflict(account, retired, config.vault)
    if conflict is not None:
        raise ConfigError(config.path, "accounts", conflict)
    if account.password_cmd is None:
        if not new.password:
            raise CredentialError(f"no password was given for {account.id!r}, so nothing was saved")
        passwords.store(account.id, new.password)
    try:
        resumed = add_account(
            account,
            backends.config_path,
            default_vault=backends.default_vault,
            required=backends.config_required,
        )
    except BaseException:
        if account.password_cmd is None:
            with contextlib.suppress(CredentialError):
                passwords.delete(account.id)
        raise
    return dataclasses.replace(config, accounts=(*config.accounts, account)), resumed is not None
