"""Account and SMTP passwords: the OS keychain through keyring, or a command that prints the
password.

Keychain items use the service ``mail-archive`` and the account id as the user (D7); an SMTP
server's use ``smtp:<server name>`` (#18). An account or SMTP server with a ``password_cmd``
gets its password by running that command, without a shell and with a timeout. Its standard
output is the password, less one line ending at the end; white space is kept, since a password
can start or end with it.

Nothing here logs, prints or raises with a password or a command's output. Every failure is a
:class:`CredentialError` whose message names the account and the problem, never the secret, and
that carries no chained exception that could hold one.

A note for callers: Textual's crash report prints the local variables of every frame. Hold a
password only for the call that needs it, such as an IMAP login, and handle
:class:`CredentialError` instead of letting it end the app.

Typical usage example:

    store_password(account.id, getpass.getpass())
    password = get_password(account)
"""

import logging
import shlex
import subprocess

import keyring
import keyring.errors

from mail_archive.config import Account, SmtpServer

SERVICE = "mail-archive"
"""The keychain service for every password this app stores."""

PASSWORD_CMD_TIMEOUT = 30.0
"""Seconds a ``password_cmd`` may run, which leaves time for a Touch ID or passphrase prompt."""

logger = logging.getLogger(__name__)


class CredentialError(Exception):
    """A password couldn't be stored, found or fetched. The message never holds a secret."""


def store_password(user: str, password: str) -> None:
    """Save a password in the OS keychain, replacing any saved before for the same user.

    Args:
        user: The keychain user: the account id, or ``smtp:<name>`` for an SMTP server.
        password: The password.

    Raises:
        CredentialError: If the keychain can't be used.
    """
    try:
        keyring.set_password(SERVICE, user, password)
    except keyring.errors.KeyringError as error:
        problem = str(error)
    else:
        problem = None
    del password  # Keep it out of tracebacks that show local variables.
    if problem is not None:
        raise CredentialError(f"couldn't save the password for {user!r} in the keychain: {problem}")
    logger.info("saved the password for %s in the keychain", user)


def delete_password(user: str) -> bool:
    """Delete a password from the OS keychain.

    Args:
        user: The keychain user, which is the account id.

    Returns:
        ``True`` if a password was deleted, ``False`` if the keychain had none to delete.

    Raises:
        CredentialError: If the keychain can't be used.
    """
    try:
        keyring.delete_password(SERVICE, user)
    except keyring.errors.PasswordDeleteError:
        return False
    except keyring.errors.KeyringError as error:
        raise CredentialError(
            f"couldn't delete the password for {user!r} from the keychain: {error}"
        ) from None
    logger.info("deleted the password for %s from the keychain", user)
    return True


class Keychain:
    """The OS keychain, as the store the account commands keep passwords in
    (:class:`~mail_archive.backends.PasswordStore`).

    Attributes:
        where: ``"the keychain"``, for messages.
    """

    where = "the keychain"

    def store(self, user: str, password: str) -> None:
        """Save a password in the keychain, as :func:`store_password` does.

        Args:
            user: The account id.
            password: The password.

        Raises:
            CredentialError: If the keychain can't be used.
        """
        try:
            store_password(user, password)
        finally:
            del password  # Keep it out of tracebacks that show local variables.

    def delete(self, user: str) -> bool:
        """Delete a password from the keychain, as :func:`delete_password` does.

        Args:
            user: The account id.

        Returns:
            True if a password was deleted, False if the keychain had none.

        Raises:
            CredentialError: If the keychain can't be used.
        """
        return delete_password(user)


def get_password(account: Account, *, timeout: float = PASSWORD_CMD_TIMEOUT) -> str:
    """Return an account's password, from its ``password_cmd`` or else from the keychain.

    Args:
        account: The account.
        timeout: Seconds to let the ``password_cmd`` run.

    Returns:
        The password.

    Raises:
        CredentialError: If the keychain has no password for the account, or the command fails.
    """
    if account.password_cmd is not None:
        return run_password_cmd(account.password_cmd, account_id=account.id, timeout=timeout)
    try:
        password = keyring.get_password(SERVICE, account.id)
    except keyring.errors.KeyringError as error:
        raise CredentialError(
            f"couldn't read the password for {account.id!r} from the keychain: {error}"
        ) from None
    if password is None:
        raise CredentialError(
            f"the keychain has no password for account {account.id!r}; "
            "remove the account and add it again to store one"
        )
    return password


def get_smtp_password(server: SmtpServer, *, timeout: float = PASSWORD_CMD_TIMEOUT) -> str:
    """Return an SMTP server's password, from its ``password_cmd`` or else from the keychain,
    where it is saved under the user ``smtp:<name>`` (#18, D7).

    Args:
        server: The SMTP server.
        timeout: Seconds to let the ``password_cmd`` run.

    Returns:
        The password.

    Raises:
        CredentialError: If the keychain has no password for the server, or the command fails.
    """
    if server.password_cmd is not None:
        return run_password_cmd(
            server.password_cmd, account_id=server.name, what="SMTP server", timeout=timeout
        )
    user = server.keychain_user
    try:
        password = keyring.get_password(SERVICE, user)
    except keyring.errors.KeyringError as error:
        raise CredentialError(
            f"couldn't read the password for {user!r} from the keychain: {error}"
        ) from None
    if password is None:
        raise CredentialError(
            f"the keychain has no password for SMTP server {server.name!r}; save one with "
            f"mail-archive smtp password {server.name}"
        )
    return password


def run_password_cmd(
    command: str,
    *,
    account_id: str,
    what: str = "account",
    timeout: float = PASSWORD_CMD_TIMEOUT,
) -> str:
    """Run a ``password_cmd`` and return what it prints.

    The command is split into words as a shell would split it (:func:`shlex.split`), but no shell
    runs it, so pipes, ``$VARIABLES`` and wildcards reach the program as plain text. Its standard
    input is empty. Both of its outputs are captured, and neither is ever shown or logged,
    because either may hold the password.

    Args:
        command: The command line.
        account_id: The account it belongs to, or the SMTP server's name, for messages.
        what: What ``account_id`` names, for messages: ``"account"`` or ``"SMTP server"``.
        timeout: Seconds to let it run before stopping it.

    Returns:
        The password: standard output, decoded as UTF-8, without the one LF or CRLF that may
        end it. Everything else is kept, white space included, such as a space or U+00A0 at
        either end.

    Raises:
        CredentialError: If the command can't start, fails or times out, or if it prints
            nothing or only white space, more than one line, or something that isn't UTF-8.
    """
    label = f"password_cmd for {what} {account_id!r}"
    try:
        argv = shlex.split(command)
    except ValueError as error:
        raise CredentialError(f"{label} can't be split into words ({error})") from None
    if not argv or not argv[0]:
        raise CredentialError(f"{label} doesn't name a command")
    logger.debug("running the %s", label)
    output, problem = _run(argv, timeout)
    password, problem = _password(output) if problem is None else ("", problem)
    del output  # Keep it out of tracebacks that show local variables.
    if problem is not None:
        logger.warning("the %s %s", label, problem)
        raise CredentialError(f"{label} {problem}")
    return password


def _run(argv: list[str], timeout: float) -> tuple[bytes, str | None]:
    """Run a command and return its standard output, or a problem.

    Nothing that holds the command's output, such as a ``TimeoutExpired``, outlives this call.
    """
    try:
        # The user's own command from their own config, run as a word list with no shell.
        completed = subprocess.run(  # noqa: S603
            argv,
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return b"", f"timed out after {timeout:g} seconds"
    except OSError as error:
        return b"", f"couldn't run {argv[0]!r}: {error.strerror or type(error).__name__}"
    if completed.returncode < 0:
        return b"", f"was stopped by signal {-completed.returncode}"
    if completed.returncode:
        return b"", (
            f"exited with status {completed.returncode}. Run it in a terminal to see why; "
            "mail-archive never shows its output, which may hold the password"
        )
    return completed.stdout, None


def _password(output: bytes) -> tuple[str, str | None]:
    """Turn a command's output into a password, or a problem that doesn't quote it.

    Only one line ending, LF or CRLF, comes off the end. White space at either end, such as
    U+00A0 (Option-Space on a Mac) or U+3000, can be part of a password, so trimming it would
    turn a correct password into a wrong one. Output that is only white space still counts as
    printing nothing.
    """
    try:
        text = output.decode()
    except UnicodeDecodeError:
        return "", "printed something that isn't UTF-8 text"
    password = text[:-2] if text.endswith("\r\n") else text.removesuffix("\n")
    if not password or password.isspace():
        return "", "printed nothing"
    if "\n" in password or "\r" in password:
        return "", "printed more than one line, but should print only the password"
    return password, None
