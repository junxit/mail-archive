"""Command-line entry point for ``mail-archive``.

With no command it opens the TUI. The commands work without it, for scripts and quick changes.
Exit codes: 0 on success, 1 on an error, 2 on a usage error, and 130 when interrupted.

Typical usage example:

    mail-archive                     # open the TUI
    mail-archive --version
    mail-archive account add         # in a terminal, asks for each field
    mail-archive account add --preset gmail --id personal --email me@gmail.com
    mail-archive account list
    mail-archive account remove personal
"""

import argparse
import contextlib
import functools
import getpass
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

from mail_archive import __version__
from mail_archive.config import (
    DEFAULT_PORTS,
    PRESETS,
    TLS_MODES,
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
from mail_archive.core.logs import configure_logging
from mail_archive.credentials import CredentialError, delete_password, store_password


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
