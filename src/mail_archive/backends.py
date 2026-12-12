"""What a run of mail-archive works on: its config file, app data dir and vault, where it keeps
passwords, and how it opens IMAP sessions.

Every command and the TUI reach these only through a :class:`Backends`, which the command line
picks once per run, so ``--demo`` is one swap rather than a test in each command
(docs/decisions.md, D12):

- **The user's own**, built by :func:`mail_archive.cli.main`: the config file at
  :func:`~mail_archive.config.config_path`, the app data dir at
  :func:`~mail_archive.config.data_dir`, the vault the config names, or else
  :func:`~mail_archive.config.default_vault`, the OS keychain
  (:class:`~mail_archive.credentials.Keychain`), read-only sessions on real servers, and
  server auto-detection's look-ups on the network (:class:`~mail_archive.autodetect.Internet`).
- **The demo mailbox's**, from :class:`mail_archive.demo.mailbox.DemoMailbox`: a config file,
  data dir and vault in a temporary directory, passwords kept in memory, and sessions on
  in-memory servers. A demo run never reads or writes the user's own config, app data, vault or
  keychain, and looks no server up.

The vault is where the config file says, or the run's default vault when it names none, so
swapping the two swaps the vault too.

Typical usage example:

    with backends.open_session(account) as session:
        result = sync_account(session, cache, account.id)
"""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from mail_archive.autodetect import Lookups
from mail_archive.config import Account, SmtpServer
from mail_archive.core.imap import ImapSession, WritableSession
from mail_archive.core.send import Failure, SendError, SmtpConnection, SmtpOpener


class SessionOpener(Protocol):
    """How a run logs in to an account's server: :attr:`Backends.open_session`."""

    def __call__(self, account: Account, *, password: str | None = None) -> ImapSession:
        """Log in to an account's server, read-only.

        Args:
            account: The account.
            password: The password to log in with, in place of the account's own from the
                keychain or its ``password_cmd``: the add-account screen's connection test logs
                in with the password typed, before anything is saved (#30). None for the
                account's own.

        Returns:
            The session, to be used in a ``with`` block.

        Raises:
            ImapError: If the server can't be reached or refuses the login.
            CredentialError: If the account's own password can't be had.
        """
        ...


class WritableSessionOpener(Protocol):
    """How a run logs in to change mail: :attr:`Backends.open_writable_session` (#9).

    It is a factory of its own, apart from :class:`SessionOpener`, so that sync and archive,
    which take an :class:`~mail_archive.core.imap.ImapSession`, can't open a session that
    writes (docs/decisions.md, D9, invariants 1 and 7). It logs in only with the password it is
    handed, and has no way to read the account's own (#320), so that a write logs in only with
    a password the run's refused logins read for it (#238).
    """

    def __call__(self, account: Account, *, password: str) -> WritableSession:
        """Log in to an account's server, with the writes the TUI's actions need.

        Args:
            account: The account.
            password: The password to log in with, which the caller must give, never the
                account's own as read here (#320): the TUI's writes give the one the run's
                refused logins read for them, as every other login of the TUI's does (#238).

        Returns:
            The session, to be used in a ``with`` block.

        Raises:
            ImapError: If the server can't be reached or refuses the login.
        """
        ...


class PasswordStore(Protocol):
    """Where the account commands keep the passwords of accounts without a ``password_cmd``.

    Attributes:
        where: Where that is, for messages, such as ``"the keychain"``: what follows "in" in
            "Its password is in the keychain."
    """

    where: str

    def store(self, user: str, password: str) -> None:
        """Save a password, replacing any saved before for the same user.

        Args:
            user: The account id.
            password: The password.

        Raises:
            CredentialError: If it can't be saved. The message never holds the password.
        """
        ...

    def delete(self, user: str) -> bool:
        """Delete a password.

        Args:
            user: The account id.

        Returns:
            True if a password was deleted, False if there was none to delete.

        Raises:
            CredentialError: If the store can't be used.
        """
        ...


def _sends_nothing(server: SmtpServer, *, password: str, timeout: float) -> SmtpConnection:
    """The SMTP opener of backends built without one, such as a test's: it sends nothing.

    Raises:
        SendError: Always, before anything is sent.
    """
    del password  # Kept in no frame (D16).
    raise SendError(
        f"this run can't send mail, so nothing went to {server.host}", Failure.PERMANENT
    )


def _no_smtp_password(server: SmtpServer) -> str:
    """The SMTP password reader of backends built without one: it reads none, and gives none."""
    return ""


@dataclass(frozen=True, kw_only=True)
class Backends:
    """What a run works on.

    Attributes:
        config_path: The config file, which lists the accounts and names the vault. It may not
            exist yet.
        default_vault: The vault when the config file names none, or doesn't exist yet:
            ``~/MailArchive`` for the user's own run, and the demo's own vault for a demo run,
            so that no fallback reaches the real vault (D12).
        config_required: Whether the config file must exist and name the vault, as the demo's
            always does: then one that has gone, or names no vault, is refused rather than read
            as the defaults.
        data_dir: The app data dir, for ``cache.db``, ``locks/``, ``logs/`` and the log salt.
        open_session: Logs in to an account's server, read-only, and returns the session, to be
            used in a ``with`` block (:class:`SessionOpener`). It raises ``ImapError`` if the
            server can't be reached or refuses the login, and ``CredentialError`` if the
            password can't be had. Given a password, it logs in with that one instead.
        open_writable_session: Logs in to an account's server with the writes the TUI's
            actions need (:class:`WritableSessionOpener`, #9). It is a factory of its own, so
            sync and archive can't reach it (D9): they take ``open_session``. It logs in with
            the password it is given, which the TUI's writes read through the run's refused
            logins (#238), and reads none of its own (#320).
        read_password: Reads an account's own password, from the keychain or its
            ``password_cmd``, as ``open_session`` does before it logs in, but logging in to
            nothing. It raises ``CredentialError`` if the password can't be had. Live updates
            read it to tell whether a password the server refused has changed, and log in with
            what it read (#112).
        describe_server: Says what ``open_session`` logs in to for an account, for messages:
            what follows "logged in to" in "work: logged in to imap.example.com:993 with
            TLS.", which is the account's server, port and TLS, or the demo's in-memory server.
        passwords: Where ``account add`` and ``account remove`` keep and delete passwords.
        check_mounts: Whether making the vault, and searching it, read ``/etc/fstab``, so that
            no vault is made or searched on the disk below a drive's mount point while the
            drive isn't mounted (#66). Only the demo's backends say no: its vault is a
            throwaway one in its own temporary directory, which the run removes (#89).
        demo: Whether this is the demo mailbox, so that the command line and the TUI can say so.
            It is for display only: everything a demo run does differently comes from the
            other attributes.
        lookups: Where server auto-detection asks for an address's server (#34): the Mozilla
            ISPDB, the provider's autoconfig server and DNS, for a run of your own. None for a
            run that looks nothing up, as the demo's, which never leaves the machine (D12):
            then neither ``account add`` nor the add-account screen offers it. Only the user
            starts a look-up (D16).
        open_smtp: Connects to an SMTP server and logs in, to send what the outbox holds (#18,
            :class:`~mail_archive.core.send.SmtpOpener`): smtplib over verified TLS for a run
            of your own, and a send sink for the demo's, which records what it is given and
            sends nothing (D12). Backends built without one, as a test's, send nothing.
        read_smtp_password: Reads an SMTP server's password, from the keychain under
            ``smtp:<name>`` or its ``password_cmd`` (#18), raising ``CredentialError`` if it
            can't be had. The demo's reads none, so nothing reads the keychain.
    """

    config_path: Path
    default_vault: Path
    config_required: bool
    data_dir: Path
    open_session: SessionOpener
    open_writable_session: WritableSessionOpener
    read_password: Callable[[Account], str]
    describe_server: Callable[[Account], str]
    passwords: PasswordStore
    check_mounts: bool = True
    demo: bool = False
    lookups: Lookups | None = None
    open_smtp: SmtpOpener = _sends_nothing
    read_smtp_password: Callable[[SmtpServer], str] = _no_smtp_password
