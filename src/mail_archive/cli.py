"""Command-line entry point for ``mail-archive``.

With no command it opens the TUI. The commands work without it, for scripts and quick changes.
Exit codes: 0 on success, 1 on an error, 2 on a usage error, and 130 when interrupted. For
``sync`` (docs/PLAN.md §8), 2 means it finished but some account or folder failed.

Every string from a server, folder names and error messages included, is printed through
``safe_line()``, which keeps it to one line (docs/decisions.md, D20).

Typical usage example:

    mail-archive                     # open the TUI
    mail-archive --version
    mail-archive account add         # in a terminal, asks for each field
    mail-archive account add --preset gmail --id personal --email me@gmail.com
    mail-archive account list
    mail-archive account test personal
    mail-archive account remove personal
    mail-archive sync
    mail-archive sync --account personal --folder INBOX
"""

import argparse
import contextlib
import functools
import getpass
import shutil
import sqlite3
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Literal, TextIO

from mail_archive import __version__
from mail_archive.config import (
    DEFAULT_PORTS,
    PRESETS,
    TLS_MODES,
    Account,
    Config,
    ConfigError,
    FieldError,
    add_account,
    check_account_field,
    config_path,
    data_dir,
    load_config,
    make_account,
    remove_account,
    unused_color,
)
from mail_archive.core.db import CACHE, CACHE_FILE, DatabaseError
from mail_archive.core.db import connect as connect_database
from mail_archive.core.imap import ImapError, ImapSession
from mail_archive.core.logs import configure_logging
from mail_archive.core.sync import (
    LOCK_DIR,
    FolderResult,
    FolderStarted,
    HeadersFetched,
    HeadersFetchedAgain,
    SyncAlreadyRunning,
    SyncEvent,
    account_lock,
    sync_account,
)
from mail_archive.core.text import safe_line
from mail_archive.credentials import (
    CredentialError,
    delete_password,
    get_password,
    store_password,
)


class _UsageError(Exception):
    """The command line asks for something that can't be done; exits with status 2."""


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser for the ``mail-archive`` command.

    Returns:
        The configured parser.
    """
    parser = argparse.ArgumentParser(
        prog="mail-archive",
        description=(
            "A terminal mail client that keeps every message as a plain .eml file. "
            "With no command, it opens the TUI."
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="log at DEBUG level, with email addresses shown instead of hashed",
    )
    commands = parser.add_subparsers(dest="command", metavar="COMMAND", title="commands")

    account = commands.add_parser(
        "account",
        help="add, list or remove mail accounts",
        description="Manage the mail accounts in the config file.",
    )
    actions = account.add_subparsers(
        dest="action", metavar="ACTION", title="actions", required=True
    )

    add = actions.add_parser(
        "add",
        help="add an account",
        description=(
            "Add an account. In a terminal it asks for anything not given as an option; "
            "otherwise the defaults apply. The password is read with a hidden prompt and kept "
            "in the keychain, unless --password-cmd is given."
        ),
    )
    add.add_argument("--preset", choices=list(PRESETS), help="the provider (default: custom)")
    add.add_argument(
        "--id",
        help=(
            "a permanent id: lowercase letters, digits and hyphens. It names the account's "
            "folders in the vault, so it can't change once mail is archived"
        ),
    )
    add.add_argument("--name", help="the name to show (default: the provider's name, or the id)")
    add.add_argument("--email", help="the account's email address")
    add.add_argument("--host", help="the IMAP server (set by --preset)")
    add.add_argument("--tls", choices=TLS_MODES, help="implicit TLS (the default) or STARTTLS")
    add.add_argument("--port", type=int, help="the IMAP port (default: 993, or 143 for STARTTLS)")
    add.add_argument("--username", help="the IMAP login (default: the email address)")
    add.add_argument("--color", help="the account's color, as #rrggbb")
    add.add_argument(
        "--password-cmd",
        metavar="COMMAND",
        help="get the password by running COMMAND, without a shell, instead of from the keychain",
    )
    add.set_defaults(handler=_account_add)

    listing = actions.add_parser(
        "list", help="list the accounts", description="List the accounts. Passwords never show."
    )
    listing.set_defaults(handler=_account_list)

    remove = actions.add_parser(
        "remove",
        help="remove an account",
        description=(
            "Remove an account from the config file, and its password from the keychain. "
            "Mail already archived from it stays in the vault."
        ),
    )
    remove.add_argument("id", help="the account's id")
    remove.set_defaults(handler=_account_remove)

    test = actions.add_parser(
        "test",
        help="log in to an account's server and report what it offers",
        description=(
            "Log in to each account's IMAP server, or to the one named, and report its "
            "capabilities and how many folders it has. Nothing on the server changes."
        ),
    )
    test.add_argument("id", nargs="?", help="the account's id (default: every account)")
    test.set_defaults(handler=_account_test)

    sync = commands.add_parser(
        "sync",
        help="update the header cache from the server",
        description=(
            "Bring the local header cache up to date with each account's folders. It only reads "
            "the server, never changing anything there. Exits 0 when everything synced, 2 when "
            "it finished but something failed, 1 when nothing could be synced, and 130 when "
            "interrupted."
        ),
    )
    sync.add_argument("--account", metavar="A", help="sync only this account (default: every one)")
    sync.add_argument(
        "--folder",
        metavar="F",
        help=(
            "sync only this folder; a sync of one folder never counts as a full sweep of the "
            "account, so it can't show a message as only in your vault"
        ),
    )
    sync.set_defaults(handler=_sync)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command line: a command, or the TUI when there is none.

    Args:
        argv: Arguments to parse instead of ``sys.argv[1:]``.

    Returns:
        The process exit code.
    """
    args = build_parser().parse_args(argv)
    try:
        configure_logging(data_dir(), verbose=args.verbose)
        if args.command is None:
            return _open_tui()
        return args.handler(args, config_path())
    except _UsageError as error:
        print(f"mail-archive: error: {error}", file=sys.stderr)
        return 2
    except (ConfigError, CredentialError, OSError) as error:
        print(f"mail-archive: error: {error}", file=sys.stderr)
        return 1
    except (DatabaseError, sqlite3.Error) as error:
        print(f"mail-archive: error: the header cache: {error}", file=sys.stderr)
        return 1
    except EOFError:
        print("\nmail-archive: error: input ended, so nothing was saved", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print(file=sys.stderr)
        return 130


def _open_tui() -> int:
    # Imported here so that the commands don't pay for loading Textual.
    from mail_archive.tui.app import MailArchiveApp

    MailArchiveApp().run()
    return 0


def _load(path: Path) -> Config:
    """Load the config, printing its warnings."""
    config = load_config(path)
    for warning in config.warnings:
        print(f"mail-archive: warning: {warning}", file=sys.stderr)
    return config


def _account_list(args: argparse.Namespace, path: Path) -> int:
    config = _load(path)
    if not config.accounts:
        print("No accounts yet. Add one with: mail-archive account add")
        return 0
    rows = [("ID", "NAME", "EMAIL", "SERVER", "TLS", "PASSWORD")]
    rows += [
        (
            account.id,
            account.name,
            account.email,
            f"{account.host}:{account.port}",
            account.tls,
            "keychain" if account.password_cmd is None else "password_cmd",
        )
        for account in config.accounts
    ]
    widths = [max(len(row[column]) for row in rows) for column in range(len(rows[0]))]
    for row in rows:
        print(
            "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip()
        )
    return 0


def _account_remove(args: argparse.Namespace, path: Path) -> int:
    config = _load(path)
    account = remove_account(args.id, path)
    print(f"Removed account {account.id!r} from {path}.")
    if account.password_cmd is None:
        if delete_password(account.id):
            print("Deleted its password from the keychain.")
        else:
            print("The keychain had no password for it.")
    print(f"Any mail archived from it is still in {config.vault}.")
    return 0


def open_session(account: Account) -> ImapSession:
    """Log in to an account's IMAP server, read-only.

    The password is fetched for the login and not kept. The TUI opens sessions the same way.

    Args:
        account: The account.

    Returns:
        The session. Use it in a ``with`` block, which logs out at the end.

    Raises:
        CredentialError: If the password can't be had.
        ImapError: If the server can't be reached, its certificate doesn't verify, or it
            refuses the login.
    """
    # Imported here, so that commands that never connect don't pay for loading IMAPClient.
    from mail_archive.core.imap_adapter import PasswordLogin, connect

    return connect(
        account.host,
        account.port,
        tls=account.tls,
        login=PasswordLogin(account.username, get_password(account)),
    )


def _chosen(config: Config, account_id: str | None, path: Path) -> list[Account]:
    """Pick the accounts a command works on: the one named, or every one.

    Raises:
        ConfigError: If no account has the id.
    """
    if account_id is None:
        return list(config.accounts)
    for account in config.accounts:
        if account.id == account_id:
            return [account]
    raise ConfigError(path, "accounts", f"there's no account with the id {account_id!r}")


def _account_test(args: argparse.Namespace, path: Path) -> int:
    accounts = _chosen(_load(path), args.id, path)
    if not accounts:
        print("No accounts yet. Add one with: mail-archive account add", file=sys.stderr)
        return 1
    passed = True
    for account in accounts:
        try:
            with open_session(account) as session:
                capabilities = sorted(session.capabilities())
                folders = session.list_folders()
        except (ImapError, CredentialError) as error:
            print(f"mail-archive: error: {account.id}: {safe_line(str(error))}", file=sys.stderr)
            passed = False
            continue
        how = "TLS" if account.tls == "implicit" else "STARTTLS"
        print(f"{account.id}: logged in to {account.host}:{account.port} with {how}.")
        print(f"  Capabilities: {safe_line(' '.join(capabilities))}")
        print(f"  Folders: {len(folders):,}")
    return 0 if passed else 1


def _sync(args: argparse.Namespace, path: Path) -> int:
    accounts = _chosen(_load(path), args.account, path)
    if not accounts:
        print("No accounts yet. Add one with: mail-archive account add", file=sys.stderr)
        return 1
    if args.folder is not None and len(accounts) > 1:
        raise _UsageError("--folder needs --account, to say which account the folder is in")
    progress = _Progress(sys.stderr) if sys.stderr.isatty() else None
    with contextlib.closing(connect_database(data_dir() / CACHE_FILE, CACHE)) as cache:
        outcomes = [_sync_account(account, cache, args.folder, progress) for account in accounts]
    if all(outcome == "ok" for outcome in outcomes):
        return 0
    if all(outcome == "failed" for outcome in outcomes):
        return 1
    return 2


def _sync_account(
    account: Account,
    cache: sqlite3.Connection,
    folder: str | None,
    progress: _Progress | None,
) -> Literal["ok", "partial", "failed"]:
    """Sync one account and print what happened.

    Returns:
        ``ok`` if everything asked for synced, ``failed`` if nothing did, else ``partial``.
    """
    print(f"Syncing {account.id} ({account.host})")
    try:
        with account_lock(data_dir() / LOCK_DIR, account.id):
            with open_session(account) as session:
                result = sync_account(session, cache, account.id, folder=folder, progress=progress)
    except SyncAlreadyRunning as error:
        print(f"mail-archive: error: {error}", file=sys.stderr)
        return "failed"
    except (ImapError, CredentialError) as error:
        print(f"mail-archive: error: {account.id}: {safe_line(str(error))}", file=sys.stderr)
        return "failed"
    synced = [one for one in result.folders if one.error is None]
    for one in result.folders:
        if one.error is not None:
            print(f"  {safe_line(one.folder)}: failed: {safe_line(one.error)}")
            continue
        said = [_changes([one])] if one.new or one.changed or one.removed or one.reset else []
        if one.unreadable:
            said.append(_unreadable(one.unreadable))
        if said:
            print(f"  {safe_line(one.folder)}: {'; '.join(said)}")
    if result.folders:
        noun = "folder" if len(synced) == 1 else "folders"
        line = f"Synced {account.id}: {len(synced):,} {noun}, {_changes(synced)}"
        if unreadable := sum(one.unreadable for one in synced):
            line += f"; {_unreadable(unreadable)}"
        if result.failed:
            line += f"; {len(result.failed):,} failed"
        print(f"{line}.")
    if result.error is not None:
        print(f"mail-archive: error: {account.id}: {safe_line(result.error)}", file=sys.stderr)
        return "partial" if synced else "failed"
    if result.failed:
        return "partial" if synced else "failed"
    if folder is None and not result.swept and result.incomplete is not None:
        warning = safe_line(result.incomplete)
        print(f"mail-archive: warning: {account.id}: {warning}", file=sys.stderr)
    return "ok"


def _changes(folders: list[FolderResult]) -> str:
    """Say what changed in some folders, such as ``3 new, 1 changed``."""
    totals = [
        (sum(one.new for one in folders), "new"),
        (sum(one.changed for one in folders), "changed"),
        (sum(one.removed for one in folders), "removed"),
    ]
    said = [f"{count:,} {what}" for count, what in totals if count]
    if any(one.reset for one in folders):
        said.append("UIDVALIDITY changed, so it was fetched again")
    return ", ".join(said) or "nothing changed"


def _unreadable(count: int) -> str:
    """Say how many messages have headers that can't be read, which the cache knows only by
    their identity: ``1 message whose headers can't be read``."""
    return f"{count:,} message{'' if count == 1 else 's'} whose headers can't be read"


class _Progress:
    """Shows a sync's progress on one line of a terminal, rewriting it as the sync goes."""

    def __init__(self, stream: TextIO) -> None:
        self._stream = stream
        self._width = 0

    def __call__(self, event: SyncEvent) -> None:
        if isinstance(event, FolderStarted):
            self._show(f"  {safe_line(event.folder)} ({event.number:,} of {event.count:,})")
        elif isinstance(event, HeadersFetched):
            self._show(f"  {safe_line(event.folder)}: fetched {event.fetched:,} of {event.total:,}")
        elif isinstance(event, HeadersFetchedAgain):
            folder, done, total = safe_line(event.folder), event.fetched, event.total
            self._show(f"  {folder}: fetched {done:,} of {total:,} headers again")
        else:
            self._show("")

    def _show(self, text: str) -> None:
        # Kept to one line, since a line that wraps can't be rewritten.
        text = text[: shutil.get_terminal_size().columns - 1]
        self._stream.write("\r" + text.ljust(self._width) + ("" if text else "\r"))
        self._stream.flush()
        self._width = len(text)


def _account_add(args: argparse.Namespace, path: Path) -> int:
    config = _load(path)
    taken = {account.id for account in config.accounts}
    interactive = sys.stdin.isatty()
    if interactive:
        print("Adding an account. Press Enter to accept the [default].")
    if args.preset is not None:
        preset = PRESETS[args.preset]
    else:
        preset = PRESETS[_choose("Provider", list(PRESETS), "custom") if interactive else "custom"]
    field = functools.partial(_field, interactive=interactive)

    email = field("email", args.email, label="Email address")
    while (account_id := field("id", args.id, label="Account id (permanent)")) in taken:
        if args.id is not None or not interactive:
            raise ConfigError(
                path, "accounts", f"there's already an account with the id {account_id!r}"
            )
        print(f"  {account_id!r} is already taken.")
    name = field(
        "name", args.name, label="Name", default=preset.name if preset.host else account_id
    )
    if preset.host is None:
        host = field("host", args.host, label="IMAP server")
        tls = field("tls", args.tls, label="TLS: implicit or starttls", default="implicit")
        port = field("port", args.port, label="Port", default=str(DEFAULT_PORTS[tls]), parse=_port)
    else:  # The preset's server, unless an option overrides it.
        host = preset.host if args.host is None else args.host
        tls = "implicit" if args.tls is None else args.tls
        port = DEFAULT_PORTS[tls] if args.port is None else args.port
    username = field(
        "username", args.username, label="Username", default=preset.username_for(email)
    )
    color = field("color", args.color, label="Color", default=unused_color(config.accounts))
    password_cmd = args.password_cmd
    if password_cmd is None and interactive:
        password_cmd = _ask(
            "Password command (leave empty to keep the password in the keychain)", ""
        )
    fields = {
        "id": account_id,
        "name": name,
        "email": email,
        "color": color,
        "host": host,
        "port": port,
        "tls": tls,
        "username": username,
    }
    if password_cmd:
        fields["password_cmd"] = password_cmd
    try:
        account = make_account(fields)
    except FieldError as error:
        raise _UsageError(f"--{error.field.replace('_', '-')}: {error.problem}") from None

    if account.password_cmd is None:
        if preset.hint:
            print(preset.hint)
        password = getpass.getpass(f"Password for {account.email}: ")
        if not password:
            print("mail-archive: error: no password given, so nothing was saved", file=sys.stderr)
            return 1
        store_password(account.id, password)
        del password
    try:
        add_account(account, path)
    except BaseException:
        if account.password_cmd is None:
            with contextlib.suppress(CredentialError):
                delete_password(account.id)
        raise
    print(f"Added account {account.id!r} ({account.email}) to {path}.")
    if account.password_cmd is None:
        print("Its password is in the keychain.")
    else:
        print("Its password comes from its password_cmd.")
    return 0


def _field[T](
    name: str,
    given: T | None,
    *,
    label: str,
    interactive: bool,
    default: str | None = None,
    parse: Callable[[str], T] = str,
) -> T:
    """Return a field's value: the option if given, else an answer to a prompt, else the default.

    An answer to a prompt is checked as it is given, and asked for again if it isn't valid.

    Raises:
        _UsageError: If the field has no default and there's no terminal to ask in.
    """
    if given is not None:
        return given
    if not interactive:
        if default is None:
            raise _UsageError(f"--{name.replace('_', '-')} is needed when not run in a terminal")
        return parse(default)
    while True:
        try:
            return check_account_field(name, parse(_ask(label, default)))
        except FieldError as error:
            print(f"  {error.problem}")


def _ask(label: str, default: str | None) -> str:
    """Ask until there's an answer. An empty answer takes the default, when there is one."""
    prompt = f"{label} [{default}]: " if default else f"{label}: "
    while True:
        answer = input(prompt).strip()
        if answer or default is not None:
            return answer or default or ""
        print("  This one is needed.")


def _choose(label: str, options: list[str], default: str) -> str:
    while (answer := _ask(f"{label} ({', '.join(options)})", default)) not in options:
        print(f"  Choose one of: {', '.join(options)}")
    return answer


def _port(text: str) -> int:
    try:
        return int(text)
    except ValueError:
        raise FieldError("port", "must be a whole number") from None
