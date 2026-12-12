"""The config file: where the vault is, the TUI's look, the mail accounts, key overrides, how
often the TUI syncs, how long the vault bin keeps what leaves the vault, and, for sending (#18),
the SMTP servers, the identities mail is sent from, and how long the outbox waits to send.

The file is TOML, at ``$XDG_CONFIG_HOME/mail-archive/config.toml``, else
``~/.config/mail-archive/config.toml``, on macOS as on Linux (D7). It never holds a secret: each
account's and SMTP server's password is in the OS keychain, or comes from its ``password_cmd``
(:mod:`mail_archive.credentials`). New files get mode 0600, and loading a file that other users
can read or change adds a warning to the result.

Reading uses :mod:`tomllib`. Edits go through tomlkit, so ``account add``, ``account remove``
and the TUI's settings keep the user's comments and layout. The lines an edit adds end as the
file's first line does, in CRLF or in LF. Each edit is read back before it is written, and the
file is left alone if anything besides what was edited would change.

**Account ids are permanent.** An id is a lowercase slug, unique within the file: letters, digits
and hyphens (``[a-z0-9-]+``), starting with a letter or digit, at most 64 characters. It names the
account's directories in the vault (``Maildir/<id>/`` and ``Local/<id>/``, D2 and D7), so it must
never change once mail from the account has been archived. Loading enforces this: it fails when
the vault holds mail for an account the file doesn't list, naming the account, unless the caller
asks it not to check, as the ``account`` commands do so that the file can be put right. Removing
such an account retires its id in the vault instead: its mail stays, loading no longer asks for
it, and adding the id again, for the same user on the same server, carries on with that mail.
``imported`` is reserved, because on a case-insensitive disk ``Local/imported/`` is the same
directory as ``Local/Imported/``.

Unknown keys are errors, so a misspelled setting is reported instead of silently ignored. A new
setting must be added to the validation here.

The functions that read or change the file, and the vault's lock, take the run's paths, from
:class:`mail_archive.backends.Backends`, with no default, so that a ``--demo`` run can't reach
the real ones by leaving an argument out: the file, the lock's directory, and the vault to use
when the file names none or doesn't exist. :func:`config_path`, :func:`data_dir` and
:func:`default_vault` are where the real ones are, for the run that isn't a demo. A demo run's
file must exist and name its vault (``required``), and one that doesn't is refused.

Typical usage example:

    config = load_config(backends.config_path, default_vault=backends.default_vault)
    for account in config.accounts:
        print(account.id, account.host, account.port)
"""

import dataclasses
import logging
import os
import re
import shlex
import sqlite3
import stat
import tomllib
import zlib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import platformdirs
import tomlkit
import tomlkit.exceptions
from tomlkit.container import Container
from tomlkit.items import AoT, Comment, Item, Null, Table, Whitespace
from tomlkit.toml_document import TOMLDocument

from mail_archive.core.db import DatabaseError
from mail_archive.core.files import write_atomically
from mail_archive.core.identity import normalize_address
from mail_archive.core.text import safe_line
from mail_archive.core.vault import (
    DB_FILE,
    RetiredAccount,
    VaultBusy,
    VaultError,
    archived_accounts,
    hold_vault_lock,
    records_advice,
    resume_account,
    retire_account,
    retired_accounts,
    vault_accounts,
)

APP_NAME = "mail-archive"

type TlsMode = Literal["implicit", "starttls"]

TLS_MODES: tuple[TlsMode, ...] = ("implicit", "starttls")
"""``implicit`` speaks TLS from the first byte; ``starttls`` upgrades a plain connection."""

DEFAULT_PORTS: Mapping[TlsMode, int] = {"implicit": 993, "starttls": 143}

#: SMTP's usual ports: 465 for implicit TLS (RFC 8314), and 587 for STARTTLS (RFC 6409).
SMTP_PORTS: Mapping[TlsMode, int] = {"implicit": 465, "starttls": 587}

#: How many seconds a message waits in the outbox before it is sent, so that it can still be
#: cancelled, unless ``undo_send_seconds`` says (#18).
DEFAULT_UNDO_SEND_SECONDS = 15

#: The most seconds ``undo_send_seconds`` may be: five minutes.
MAX_UNDO_SEND_SECONDS = 300

MAX_ACCOUNT_ID_LENGTH = 64
RESERVED_ACCOUNT_IDS = frozenset({"imported"})

COLORS = ("#e5739a", "#46b8a6", "#e89a4f", "#5fa8e8", "#b08ee8", "#a3be5a")
"""Account colors, handed out in turn: pink, teal, orange, sky, lilac and olive."""

THEMES = ("dark", "light")
"""The TUI's themes, by the name ``theme`` takes; the first is the default (docs/PLAN.md §6.4)."""

GLYPH_SETS = ("unicode", "nerd", "ascii")
"""The TUI's glyph sets, by the name ``glyphs`` takes; the first is the default: ``nerd`` is for
patched fonts, and ``ascii`` for terminals that draw ambiguous-width glyphs badly."""

#: The settings the TUI's settings screen changes: each one's name, with the values it takes.
LOOK: Mapping[str, tuple[str, ...]] = {"theme": THEMES, "glyphs": GLYPH_SETS}

_SETTINGS = (
    "vault",
    "theme",
    "glyphs",
    "accounts",
    "keys",
    "prefer_html",
    "body_cache_mb",
    "sync_minutes",
    "thread_order",
    "bin_retention_days",
    "mark_read_on_open",
    "smtp_servers",
    "identities",
    "undo_send_seconds",
)

type ThreadOrder = Literal["oldest", "newest"]

THREAD_ORDERS: tuple[ThreadOrder, ...] = ("oldest", "newest")
"""How a conversation's messages run in the thread view (#10): oldest first, or newest first."""

#: How much the On Demand cache keeps by default, in megabytes (docs/PLAN.md §5.3).
DEFAULT_BODY_CACHE_MB = 500

#: The most it may keep: a terabyte, far past any disk it should fill.
MAX_BODY_CACHE_MB = 1000 * 1000

#: How often the open TUI syncs every account, in minutes, unless ``sync_minutes`` says (#13).
DEFAULT_SYNC_MINUTES = 5

#: The most minutes ``sync_minutes`` may be: a day.
MAX_SYNC_MINUTES = 1440

#: How long the vault bin keeps what leaves the vault before it is purged, in days (D2).
DEFAULT_BIN_RETENTION_DAYS = 30

#: The most days ``bin_retention_days`` may be: a hundred years, past any vault's life.
MAX_BIN_RETENTION_DAYS = 36500
_REQUIRED_FIELDS = ("id", "email", "host")
_ACCOUNT_ID = re.compile(r"[a-z0-9][a-z0-9-]*")
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+")
# An address mail is sent from or replied to: one a header and SMTP's envelope can carry as it
# is, with none of the characters that would end it or start another (RFC 5322's specials).
_SENDER = re.compile(r'[^\s@<>()\[\],;:"\\]+@[^\s@<>()\[\],;:"\\]+')
_HOST = re.compile(r"[^\s/]+")
_COLOR = re.compile(r"#[0-9a-fA-F]{6}")

#: An LF that isn't part of a CRLF, as tomlkit ends each line it adds.
_BARE_LF = re.compile(r"(?<!\r)\n")

#: A new config file, before its first account: :func:`_new_file` fills in the vault.
_NEW_FILE = """\
# mail-archive settings. Passwords never go in this file: each account's password is in
# the keychain, or comes from its password_cmd.

vault = {vault}
"""

#: Why a run that needs its config file (``required``) refuses one that doesn't exist, or one
#: that names no vault.
_NEEDED = "doesn't exist, and this run needs it"
_VAULT_NEEDED = "missing, and this run needs the file to name the vault"

logger = logging.getLogger(__name__)


def config_path() -> Path:
    """Return the config file's path (D7).

    Returns:
        ``$XDG_CONFIG_HOME/mail-archive/config.toml`` when that variable holds an absolute path,
        else ``~/.config/mail-archive/config.toml``, on macOS too.
    """
    base = os.environ.get("XDG_CONFIG_HOME", "").strip()
    root = Path(base) if os.path.isabs(base) else Path.home() / ".config"
    return root / APP_NAME / "config.toml"


def data_dir() -> Path:
    """Return the app data dir, which holds the logs and, later, the caches (D7).

    Returns:
        ``platformdirs.user_data_dir("mail-archive")``: ``~/Library/Application Support/``
        on macOS and ``~/.local/share/`` on Linux, or ``$XDG_DATA_HOME`` on either when set.
    """
    return Path(platformdirs.user_data_dir(APP_NAME))


def default_vault() -> Path:
    """Return the vault's location when the config doesn't set one: ``~/MailArchive``."""
    return Path.home() / "MailArchive"


@dataclass(frozen=True, kw_only=True)
class Account:
    """One IMAP account from the config file.

    Attributes:
        id: The account's permanent slug, which names its vault directories.
        name: What the app calls the account.
        email: The account's address.
        color: The account's color, written ``#rrggbb``.
        host: The IMAP server.
        port: The IMAP port.
        tls: How the connection is encrypted; plain text isn't offered.
        username: The IMAP login.
        password_cmd: A command that prints the password, run without a shell. ``None`` means
            the password is in the OS keychain.
        server_delete: Where archive & delete puts the server's copy of mail it has archived
            and verified (#14, D10): ``"trash"``, the server's Trash folder, or ``"expunge"``,
            gone for good, as for clearing quota. ``None``, when the config doesn't say, means
            ``"trash"``, so a new account's table doesn't spell it out. On Gmail, deleting moves
            mail to Trash either way (D2).
    """

    id: str
    name: str
    email: str
    color: str
    host: str
    port: int
    tls: TlsMode
    username: str
    password_cmd: str | None = None
    server_delete: str | None = None


@dataclass(frozen=True, kw_only=True)
class SmtpServer:
    """One SMTP server from the config file, which any number of identities can send through
    (#18).

    Attributes:
        name: The server's name, which identities give as their ``smtp_server``. It names the
            server's keychain item too (:attr:`keychain_user`).
        host: The SMTP server.
        port: Its port: 465 with implicit TLS and 587 with STARTTLS, unless the file says.
        tls: How the connection is encrypted; plain text isn't offered.
        username: The SMTP login.
        password_cmd: A command that prints the password, run without a shell. ``None`` means
            the password is in the OS keychain.
    """

    name: str
    host: str
    port: int
    tls: TlsMode
    username: str
    password_cmd: str | None = None

    @property
    def keychain_user(self) -> str:
        """The keychain user its password is saved under: ``smtp:<name>`` (D7)."""
        return f"smtp:{self.name}"


@dataclass(frozen=True, kw_only=True)
class SenderIdentity:
    """One identity from the config file: an address mail is sent from (#18).

    Not a message's identity, which :mod:`mail_archive.core.identity` defines.

    Attributes:
        email: The address: the From header's, and SMTP's envelope sender.
        name: The display name that goes with it in From, or ``None`` for the address alone.
        reply_to: Where replies should go, for the Reply-To header, or ``None``.
        account: The id of the account it belongs to. Its outbox is that account's,
            ``Local/<account>/Outbox/`` in the vault (D2), and what it sends is added to that
            account's Sent folder.
        smtp_server: The name of the SMTP server it sends through.
    """

    email: str
    name: str | None = None
    reply_to: str | None = None
    account: str
    smtp_server: str


@dataclass(frozen=True, kw_only=True)
class Config:
    """The settings from the config file, with defaults filled in.

    Attributes:
        path: The file they came from. It may not exist yet.
        vault: The vault directory.
        theme: The TUI's theme, one of :data:`THEMES`.
        glyphs: The TUI's glyph set, one of :data:`GLYPH_SETS`.
        accounts: The accounts, in file order.
        keys: Key overrides from ``[keys]``, action name to key (D11). The TUI applies them.
        prefer_html: Whether the reader shows a message's HTML part, converted to text, rather
            than its plain text, when it has both.
        body_cache_mb: How much mail fetched to be read the On Demand cache (``bodies/``)
            keeps, in megabytes (10^6 bytes); 0 keeps none.
        sync_minutes: How often the open TUI syncs every account, in minutes; new INBOX mail
            comes sooner, through IDLE (#13).
        thread_order: How a conversation's messages run in the thread view and the list's
            expanded conversation: ``oldest`` first, or ``newest`` first.
        bin_retention_days: How many days the vault bin keeps a file before it is purged
            (#33).
        mark_read_on_open: Whether opening a message sets ``\\Seen`` on the server, as other
            mail clients do (D21, #9). On by default; false leaves the server alone, and a
            message read here stays unread there.
        smtp_servers: The SMTP servers mail is sent through, in file order (#18).
        identities: The addresses mail is sent from, in file order (#18).
        undo_send_seconds: How many seconds a message waits in the outbox before it is sent,
            so that it can still be cancelled: from 0 to 300 (#18).
        warnings: Problems worth telling the user about that don't stop the app.
    """

    path: Path
    vault: Path
    theme: str = THEMES[0]
    glyphs: str = GLYPH_SETS[0]
    accounts: tuple[Account, ...] = ()
    keys: dict[str, str] = field(default_factory=dict)
    prefer_html: bool = False
    body_cache_mb: int = DEFAULT_BODY_CACHE_MB
    sync_minutes: int = DEFAULT_SYNC_MINUTES
    thread_order: ThreadOrder = "oldest"
    bin_retention_days: int = DEFAULT_BIN_RETENTION_DAYS
    mark_read_on_open: bool = True
    smtp_servers: tuple[SmtpServer, ...] = ()
    identities: tuple[SenderIdentity, ...] = ()
    undo_send_seconds: int = DEFAULT_UNDO_SEND_SECONDS
    warnings: tuple[str, ...] = ()

    @property
    def body_cache_bytes(self) -> int:
        """The On Demand cache's limit, in bytes."""
        return self.body_cache_mb * 1000 * 1000

    @property
    def addresses(self) -> frozenset[str]:
        """My addresses, which search's ``from:me``, ``to:me`` and ``is:needs-reply`` take as me
        (#12), with the retired accounts' (:meth:`me`): each account's address and each
        identity's (#18), as :func:`~mail_archive.core.identity.normalize_address` writes it."""
        emails = (
            *(account.email for account in self.accounts),
            *(identity.email for identity in self.identities),
        )
        return frozenset(
            address
            for address in (normalize_address(email) for email in emails)
            if address is not None
        )

    def sender(self, address: str) -> SenderIdentity | None:
        """Find the identity that sends from an address.

        Args:
            address: The address, such as a message's From address. Case doesn't matter.

        Returns:
            The identity, or None if no identity has the address.
        """
        wanted = normalize_address(address)
        return next(
            (each for each in self.identities if normalize_address(each.email) == wanted), None
        )

    def smtp_server(self, name: str) -> SmtpServer | None:
        """Find an SMTP server by its name.

        Args:
            name: The server's name.

        Returns:
            The server, or None if the file has none by that name.
        """
        return next((server for server in self.smtp_servers if server.name == name), None)

    def me(self, retired: Iterable[RetiredAccount]) -> frozenset[str]:
        """Who search's ``from:me``, ``to:me`` and ``is:needs-reply`` take as me: my accounts'
        addresses (:attr:`addresses`), and each retired account's own, as ``vault.db`` recorded
        it when the account was retired (D7, #223). An id this file lists again is its
        account's, whose address is the file's; a record with no address, as one made before
        ``vault.db`` kept it, adds none.

        Args:
            retired: The retired accounts, as ``vault.db`` records them. The caller reads them,
                as it does for search's retired ids, since search never reads the config file.

        Returns:
            The addresses, each as :func:`~mail_archive.core.identity.normalize_address`
            writes it.
        """
        listed = {account.id for account in self.accounts}
        recorded = (
            normalize_address(record.email) for record in retired if record.account not in listed
        )
        return self.addresses | {address for address in recorded if address is not None}


@dataclass(frozen=True, kw_only=True)
class Preset:
    """A mail provider's server settings, used to fill in a new account.

    Every preset uses implicit TLS on port 993, the defaults for an account.

    Attributes:
        name: The provider's name. It is also the default name for its accounts.
        host: The IMAP server, or ``None`` for Custom, where the user gives it.
        login_is_local_part: The login is the part of the address before the ``@``.
        hint: A note to show before asking for the password.
    """

    name: str
    host: str | None = None
    login_is_local_part: bool = False
    hint: str = ""

    def username_for(self, email: str) -> str:
        """Return the provider's usual login for an address.

        Args:
            email: The account's address.

        Returns:
            The address, or the part before its ``@``.
        """
        return email.partition("@")[0] if self.login_is_local_part else email


PRESETS: Mapping[str, Preset] = {
    "gmail": Preset(
        name="Gmail",
        host="imap.gmail.com",
        hint="Gmail needs an app password: https://myaccount.google.com/apppasswords",
    ),
    "icloud": Preset(
        name="iCloud",
        host="imap.mail.me.com",
        login_is_local_part=True,
        hint="iCloud needs an app-specific password: https://account.apple.com",
    ),
    "fastmail": Preset(
        name="Fastmail",
        host="imap.fastmail.com",
        hint="Fastmail needs an app password, made in Fastmail's settings.",
    ),
    "yahoo": Preset(
        name="Yahoo",
        host="imap.mail.yahoo.com",
        hint="Yahoo needs an app password, made under Account security.",
    ),
    "forward-email": Preset(
        name="Forward Email",
        host="imap.forwardemail.net",
        hint="Forward Email needs the alias's generated password: My Account > Domains > Aliases.",
    ),
    "custom": Preset(name="Custom"),
}
"""Provider presets by name. Custom has no server, so the user supplies one."""


class ConfigError(Exception):
    """The config file can't be read, isn't valid, or can't be changed as asked.

    The message names the file, the key when there is one, and the problem, as in
    ``/home/me/.config/mail-archive/config.toml: accounts[1].port: must be from 1 to 65535``.

    Attributes:
        path: The config file.
        key: Where in the file the problem is, such as ``accounts[1].port``, or ``None``.
        problem: What's wrong.
    """

    def __init__(self, path: Path, key: str | None, problem: str) -> None:
        """Create the error.

        Args:
            path: The config file.
            key: Where in the file the problem is, or ``None``.
            problem: What's wrong.
        """
        super().__init__(f"{path}: {key}: {problem}" if key else f"{path}: {problem}")
        self.path = path
        self.key = key
        self.problem = problem


class FieldError(ValueError):
    """An account field is unknown, missing or invalid.

    Attributes:
        field: The field's name, such as ``port``.
        problem: What's wrong with it.
    """

    def __init__(self, field: str, problem: str) -> None:
        """Create the error.

        Args:
            field: The field's name.
            problem: What's wrong with it.
        """
        super().__init__(f"{field}: {problem}")
        self.field = field
        self.problem = problem


class _Invalid(Exception):
    """A value's problem, raised before the caller adds which key it belongs to."""


def _kind(value: object) -> str:
    """Name a TOML value's type, for messages."""
    match value:
        case bool():
            return "true or false"
        case int():
            return "a whole number"
        case float():
            return "a decimal number"
        case str():
            return "a string"
        case list():
            return "an array"
        case dict():
            return "a table"
        case _:
            return "a date or time"


def _string(value: object) -> str:
    if not isinstance(value, str):
        raise _Invalid(f"must be a string, not {_kind(value)}")
    if not value.strip():
        raise _Invalid("must not be empty")
    return value


def _matching(pattern: re.Pattern[str], description: str) -> Callable[[object], str]:
    def check(value: object) -> str:
        text = _string(value)
        if not pattern.fullmatch(text):
            raise _Invalid(f"{text!r} isn't {description}")
        return text

    return check


def _check_id(value: object) -> str:
    text = _string(value)
    if not _ACCOUNT_ID.fullmatch(text) or len(text) > MAX_ACCOUNT_ID_LENGTH:
        raise _Invalid(
            f"{text!r} isn't a valid account id: use up to {MAX_ACCOUNT_ID_LENGTH} lowercase "
            "letters, digits and hyphens, starting with a letter or digit"
        )
    if text in RESERVED_ACCOUNT_IDS:
        raise _Invalid(f"{text!r} is reserved; choose another id")
    return text


def _check_host(value: object) -> str:
    # A server name must print as itself, since messages show it (D20): no white space, no
    # "/", and nothing that safe_line() would strip or replace, such as ESC or U+202E.
    text = _string(value)
    if not _HOST.fullmatch(text) or safe_line(text) != text:
        raise _Invalid(f"{text!r} isn't a server name, such as imap.example.com")
    return text


def _check_username(value: object) -> str:
    # A user name must print as itself too, since messages and prompts show it (D20).
    text = _string(value)
    if safe_line(text) != text:
        raise _Invalid(f"{text!r} can't be a user name: it holds a control or format character")
    return text


def _check_port(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _Invalid(f"must be a whole number, not {_kind(value)}")
    if not 1 <= value <= 65535:
        raise _Invalid(f"must be from 1 to 65535, not {value}")
    return value


def _check_tls(value: object) -> TlsMode:
    for mode in TLS_MODES:
        if value == mode:
            return mode
    shown = repr(value) if isinstance(value, str) else _kind(value)
    raise _Invalid(f'must be "implicit" or "starttls", not {shown}')


def _check_password_cmd(value: object) -> str:
    # Its value is never echoed, in case someone wrote a password into the command itself.
    text = _string(value)
    try:
        words = shlex.split(text)
    except ValueError as error:
        raise _Invalid(f"can't be split into words ({error})") from None
    if not words or not words[0]:
        raise _Invalid("doesn't name a command")
    return text


#: Where archive & delete can put the server's copy (#14, D10): Trash, the default, or nowhere.
SERVER_DELETE_MODES = ("trash", "expunge")


def _check_server_delete(value: object) -> str:
    for mode in SERVER_DELETE_MODES:
        if value == mode:
            return mode
    shown = repr(value) if isinstance(value, str) else _kind(value)
    raise _Invalid(f'must be "trash" or "expunge", not {shown}')


_FIELDS: Mapping[str, Callable[[object], object]] = {
    "id": _check_id,
    "name": _string,
    "email": _matching(_EMAIL, "an email address"),
    "color": _matching(_COLOR, "a color written as #rrggbb"),
    "host": _check_host,
    "port": _check_port,
    "tls": _check_tls,
    "username": _check_username,
    "password_cmd": _check_password_cmd,
    "server_delete": _check_server_delete,
}


def check_account_field(name: str, value: object) -> object:
    """Check one account field, as a prompt for it would.

    Args:
        name: The field's name, such as ``port``.
        value: The value, typed as in TOML: a port is an ``int``.

    Returns:
        The value, if it is valid.

    Raises:
        FieldError: If it isn't.
    """
    try:
        return _FIELDS[name](value)
    except _Invalid as error:
        raise FieldError(name, str(error)) from None


def color_for(account_id: str) -> str:
    """Return the color an account gets when the config doesn't give it one.

    Args:
        account_id: The account's id. The same id always gets the same color.

    Returns:
        One of :data:`COLORS`.
    """
    return COLORS[zlib.crc32(account_id.encode()) % len(COLORS)]


def unused_color(accounts: Iterable[Account]) -> str:
    """Return a color for a new account, preferring one that no account uses yet.

    Args:
        accounts: The existing accounts.

    Returns:
        One of :data:`COLORS`.
    """
    used = {account.color.lower() for account in accounts}
    return next((color for color in COLORS if color not in used), COLORS[len(used) % len(COLORS)])


def make_account(fields: Mapping[str, object]) -> Account:
    """Build an account from its fields, checking each one and filling in the defaults.

    Only ``id``, ``email`` and ``host`` are required. ``name`` defaults to the id, ``tls`` to
    ``"implicit"``, ``port`` to 993 (143 with STARTTLS), ``username`` to the address and the color
    to :func:`color_for`. Without a ``password_cmd``, the password is in the keychain.

    Args:
        fields: Field names and values, as in an ``[[accounts]]`` table.

    Returns:
        The account.

    Raises:
        FieldError: If a field is unknown, missing or invalid.
    """
    for name in fields:
        if name not in _FIELDS:
            raise FieldError(name, f"unknown key; an account can have {', '.join(_FIELDS)}")
    for name in _REQUIRED_FIELDS:
        if name not in fields:
            raise FieldError(name, "missing, and required")
    checked = {name: check_account_field(name, value) for name, value in fields.items()}
    tls = checked.get("tls", "implicit")
    return Account(
        id=checked["id"],
        name=checked.get("name", checked["id"]),
        email=checked["email"],
        color=checked.get("color", color_for(checked["id"])),
        host=checked["host"],
        port=checked.get("port", DEFAULT_PORTS[tls]),
        tls=tls,
        username=checked.get("username", checked["email"]),
        password_cmd=checked.get("password_cmd"),
        server_delete=checked.get("server_delete"),
    )


def _check_server_name(value: object) -> str:
    # It names the server's keychain item, smtp:<name>, and messages show it (D20).
    text = _string(value)
    if not _ACCOUNT_ID.fullmatch(text) or len(text) > MAX_ACCOUNT_ID_LENGTH:
        raise _Invalid(
            f"{text!r} isn't a valid SMTP server name: use up to {MAX_ACCOUNT_ID_LENGTH} "
            "lowercase letters, digits and hyphens, starting with a letter or digit"
        )
    return text


def _check_sender(value: object) -> str:
    # It goes into a header and into SMTP's envelope as it is, and messages show it (D20).
    text = _string(value)
    if not _SENDER.fullmatch(text) or safe_line(text) != text:
        raise _Invalid(f"{text!r} isn't an email address that mail can be sent from")
    return text


def _check_display_name(value: object) -> str:
    # A line break in a display name would start another header (D20 too).
    text = _string(value)
    if safe_line(text) != text:
        raise _Invalid(f"{text!r} can't be a display name: it holds a control or format character")
    return text


_SMTP_FIELDS: Mapping[str, Callable[[object], object]] = {
    "name": _check_server_name,
    "host": _check_host,
    "port": _check_port,
    "tls": _check_tls,
    "username": _check_username,
    "password_cmd": _check_password_cmd,
}

_IDENTITY_FIELDS: Mapping[str, Callable[[object], object]] = {
    "email": _check_sender,
    "name": _check_display_name,
    "reply_to": _check_sender,
    "account": _string,
    "smtp_server": _string,
}

#: Why ``password`` isn't a key of an SMTP server: the file never holds a secret (D7).
_NO_PASSWORDS_HERE = (
    "passwords never go in the config file: save this one in the keychain with "
    "mail-archive smtp password NAME, or give a password_cmd"
)


def _checked(
    fields: Mapping[str, object],
    checks: Mapping[str, Callable[[object], object]],
    required: tuple[str, ...],
    what: str,
) -> dict[str, object]:
    """Check a table's fields: that each is known and valid, and that none required is missing.

    Raises:
        FieldError: If a field is unknown, missing or invalid.
    """
    for name in fields:
        if name not in checks:
            raise FieldError(name, f"unknown key; {what} can have {', '.join(checks)}")
    for name in required:
        if name not in fields:
            raise FieldError(name, "missing, and required")
    checked: dict[str, object] = {}
    for name, value in fields.items():
        try:
            checked[name] = checks[name](value)
        except _Invalid as error:
            raise FieldError(name, str(error)) from None
    return checked


def make_smtp_server(fields: Mapping[str, object]) -> SmtpServer:
    """Build an SMTP server from its fields, checking each one and filling in the defaults.

    ``name``, ``host`` and ``username`` are required. ``tls`` defaults to ``"implicit"``, and
    ``port`` to 465 (587 with STARTTLS). Without a ``password_cmd``, the password is in the
    keychain, under the user ``smtp:<name>``. A ``password`` key is refused: passwords never go
    in the file (D7).

    Args:
        fields: Field names and values, as in an ``[[smtp_servers]]`` table.

    Returns:
        The server.

    Raises:
        FieldError: If a field is unknown, missing or invalid.
    """
    if "password" in fields:
        raise FieldError("password", _NO_PASSWORDS_HERE)
    checked = _checked(fields, _SMTP_FIELDS, ("name", "host", "username"), "an SMTP server")
    tls = checked.get("tls", "implicit")
    return SmtpServer(
        name=checked["name"],
        host=checked["host"],
        port=checked.get("port", SMTP_PORTS[tls]),
        tls=tls,
        username=checked["username"],
        password_cmd=checked.get("password_cmd"),
    )


def make_identity(fields: Mapping[str, object]) -> SenderIdentity:
    """Build an identity from its fields, checking each one.

    ``email``, ``account`` and ``smtp_server`` are required; ``name`` and ``reply_to`` are not.
    Whether the account and the server exist is the config's to check (:func:`load_config`).

    Args:
        fields: Field names and values, as in an ``[[identities]]`` table.

    Returns:
        The identity.

    Raises:
        FieldError: If a field is unknown, missing or invalid.
    """
    checked = _checked(fields, _IDENTITY_FIELDS, ("email", "account", "smtp_server"), "an identity")
    return SenderIdentity(
        email=checked["email"],
        name=checked.get("name"),
        reply_to=checked.get("reply_to"),
        account=checked["account"],
        smtp_server=checked["smtp_server"],
    )


def load_config(
    path: Path, *, default_vault: Path, required: bool = False, check_vault: bool = True
) -> Config:
    """Read and check the config file. A missing file gives the defaults and no accounts.

    Args:
        path: The file to read: the run's (:attr:`mail_archive.backends.Backends.config_path`),
            which is :func:`config_path` unless the run is a demo. It has no default, so that
            no caller reads the real file by leaving it out.
        default_vault: The vault when the file names none, or doesn't exist: the run's
            (:attr:`mail_archive.backends.Backends.default_vault`), which is the function
            :func:`default_vault` unless the run is a demo. It has no default either, so that no
            caller falls back on the real vault by leaving it out.
        required: Refuse a file that doesn't exist or names no vault, rather than read it as
            the defaults, as a demo run does (``Backends.config_required``).
        check_vault: Also check that the file lists every account whose mail the vault holds,
            as :func:`check_vault_accounts` does.

    Returns:
        The settings. Its ``warnings`` say if other users can read or change the file.

    Raises:
        ConfigError: If the file can't be read or isn't valid, leaves out an account whose
            mail the vault holds, or, when ``required``, doesn't exist or names no vault. The
            message names the file, the key and the problem.
    """
    text = _read(path)
    if text is None:
        if required:
            raise ConfigError(path, None, _NEEDED)
        config = Config(path=path, vault=default_vault)
    else:
        config = _from_data(
            _parse(text, path), path, default_vault=default_vault, required=required
        )
        warnings = _permission_warnings(path)
        for warning in warnings:
            logger.warning("%s", warning)
        config = dataclasses.replace(config, warnings=warnings)
    if check_vault:
        check_vault_accounts(config)
    return config


def check_vault_accounts(config: Config) -> None:
    """Check that the config lists every account whose mail is in the vault, unless retired.

    An account id names its directories in the vault, so it can't change once mail is
    archived (D7). An id the vault knows, but that the config doesn't list and the vault doesn't
    record as retired, means one was changed, or the account was taken out of the file by hand
    rather than with :func:`remove_account`, which retires it. And a listed account whose id is
    retired must be the account it was retired for: the same user on the same server. However
    it was listed again (with ``account add`` while the vault's drive wasn't connected, or by
    hand), another would mix two accounts' mail under one id. A vault that can't be reached has
    nothing to check, and costs one lookup (:func:`vault_accounts`).

    Args:
        config: The settings.

    Raises:
        ConfigError: If an account is missing, or listed under an id retired for another,
            naming it; or if ``vault.db`` can't be read.
    """
    try:
        held, retired = vault_accounts(config.vault)
    except sqlite3.Error as error:
        raise ConfigError(
            config.path,
            "vault",
            f"{config.vault / DB_FILE} can't be read: {error}{records_advice(error)}",
        ) from None
    for account in config.accounts:
        record = retired.get(account.id)
        if record is not None and not record.matches(account.host, account.username):
            raise ConfigError(config.path, "accounts", _not_retired_one(account, record, config))
    missing = sorted(held - retired.keys() - {account.id for account in config.accounts})
    if not missing:
        return
    names = ", ".join(repr(account) for account in missing)
    add = (
        f"add it back, with mail-archive account add --id {missing[0]}"
        if _ACCOUNT_ID.fullmatch(missing[0])
        else "add it back"
    )
    raise ConfigError(
        config.path,
        "accounts",
        f"the vault at {config.vault} holds mail archived from "
        f"{'accounts' if len(missing) > 1 else 'account'} {names}, which this file doesn't "
        "list. An account id can't change once its mail is archived (decision D7): if you "
        f"changed an id, change it back; if you took an account out of the file, {add}. To "
        "stop using an account and keep its mail, take it out with mail-archive account "
        "remove, which retires its id",
    )


def retirement_conflict(
    account: Account,
    retired: RetiredAccount | None,
    vault: Path,
    *,
    filled_in: Mapping[str, str] | None = None,
) -> str | None:
    """Say why an account can't be added under a retired id, if it can't.

    Args:
        account: The account to add.
        retired: Its id's retirement, if the id is retired.
        vault: The vault's directory, for the message.
        filled_in: Where the ``host`` or ``username`` came from when the caller wasn't given it,
            such as ``"from the email address"``, so the message doesn't name it as given.

    Returns:
        Why, if the account isn't the one the id was retired for; else None.
    """
    if retired is None or retired.matches(account.host, account.username):
        return None
    origin = filled_in or {}

    def shown(field: str, value: str) -> str:
        return f"{value!r} ({origin[field]})" if field in origin else repr(value)

    return (
        f"can't add account {account.id!r}: the id is retired, and its mail in the vault at "
        f"{vault} came from user {retired.username!r} on {retired.host!r}, not "
        f"{shown('username', account.username)} on {shown('host', account.host)}"
        f"{_user_case_note(retired.username, account.username)}. Add that user on that server "
        "to carry on with that mail, or choose another id, so that two accounts' mail never "
        "mixes under one (decision D7)"
    )


def _not_retired_one(account: Account, record: RetiredAccount, config: Config) -> str:
    """Say that a listed account isn't the one its id was retired for.

    Args:
        account: The account in the config file.
        record: Its id's retirement.
        config: The settings.

    Returns:
        The message.
    """
    return (
        f"account {account.id!r} is user {account.username!r} on {account.host!r}, but its id "
        f"is retired for user {record.username!r} on {record.host!r}, whose mail the vault at "
        f"{config.vault} keeps under it{_user_case_note(record.username, account.username)}. "
        "Two accounts' mail must never mix under one id (decision D7): set this entry's host "
        "and user name back to the recorded ones, or give this account another id"
    )


def _user_case_note(recorded: str, given: str) -> str:
    """Point out user names that differ only in letter case, which a server may tell apart.

    Args:
        recorded: The user name recorded.
        given: The one given.

    Returns:
        A clause to add to a message, or an empty string.
    """
    if recorded != given and recorded.casefold() == given.casefold():
        return " (the user names differ only in letter case, which a server may tell apart)"
    return ""


def add_account(
    account: Account, path: Path, *, default_vault: Path, required: bool = False
) -> RetiredAccount | None:
    """Add an account after the others, creating the config file if there isn't one.

    An account added under a retired id carries on with that id's mail in the vault, and the id
    is no longer retired; but only the same user on the same server can, so that two accounts'
    mail never mixes under one id (D7).

    Args:
        account: The account to add.
        path: The run's config file (:attr:`mail_archive.backends.Backends.config_path`). It
            has no default, so that no caller edits the real file by leaving it out.
        default_vault: The vault when the file names none, or doesn't exist, which a new file
            then names: the run's, as for :func:`load_config`, with no default either.
        required: Refuse a file that doesn't exist or names no vault, as :func:`load_config`
            does.

    Returns:
        The retirement it ended, if the id was retired; else None.

    Raises:
        ConfigError: If the file isn't valid, already has an account with this id, or can't be
            written; if the id is retired for another user or server; if ``vault.db`` can't be
            read; or, when ``required``, if the file doesn't exist or names no vault. The file
            is left as it was.
    """
    document, before, config, existed = _open_for_edit(
        path, default_vault=default_vault, required=required
    )
    if any(existing.id == account.id for existing in config.accounts):
        raise ConfigError(
            path, "accounts", f"there's already an account with the id {account.id!r}"
        )
    try:
        retired = retired_accounts(config.vault).get(account.id)
    except sqlite3.Error as error:
        raise ConfigError(
            path,
            "vault",
            f"{config.vault / DB_FILE} can't be read: {error}{records_advice(error)}",
        ) from None
    conflict = retirement_conflict(account, retired, config.vault)
    if conflict is not None:
        raise ConfigError(path, "accounts", conflict)
    fields = {
        name: value for name, value in dataclasses.asdict(account).items() if value is not None
    }
    text = document.as_string()
    _append_account(document, fields)
    document = _end_added_lines(text, document)
    expected = {**before, "accounts": [*before.get("accounts", []), fields]}
    _save(document, path, expected, existed, default_vault=default_vault)
    logger.info("added account %s (%s) to %s", account.id, account.email, path)
    if retired is not None:
        # After the file is saved, so that the id is never both unlisted and not retired. If
        # this fails, the id is listed and retired at once, which the check allows, since the
        # account is the one retired; and the add itself has succeeded, so it isn't undone.
        try:
            resume_account(config.vault, account.id)
        except (sqlite3.Error, DatabaseError) as error:
            logger.warning("couldn't take %s off the retired list: %s", account.id, error)
    return retired


def remove_account(
    account_id: str, path: Path, *, lock_dir: Path, default_vault: Path, required: bool = False
) -> tuple[Account, RetiredAccount | None]:
    """Remove an account from the config file, leaving the keychain alone.

    An account whose mail is in the vault is retired first (D7). Its mail stays as it is, and
    ``vault.db`` records the id as retired, with the account's server and login, so that
    loading no longer asks for it, and only that user on that server can carry on with its mail
    (:func:`add_account`); and with its address, which search still takes as mine
    (:meth:`Config.me`, #223). An entry under an id retired already for another user or server,
    which loading refuses, as one added while the vault's drive wasn't connected, never
    archived any mail: it is taken out, and the retirement stays as it was recorded. The
    vault's lock is held meanwhile, so an archive under way can't write the account's first
    records between the check and the save. The identities that send from the account are
    removed with it, since the file can't name an account it doesn't list (#18); the SMTP
    servers stay.

    Args:
        account_id: The id of the account to remove.
        path: The run's config file (:attr:`mail_archive.backends.Backends.config_path`).
        lock_dir: The directory of the vault's lock file: the ``locks/`` of the run's app data
            dir (:attr:`mail_archive.backends.Backends.data_dir`). Neither has a default, so that
            no caller reaches the real ones by leaving one out.
        default_vault: The vault when the file names none: the run's, as for
            :func:`load_config`, with no default either.
        required: Refuse a file that doesn't exist or names no vault, as :func:`load_config`
            does.

    Returns:
        The account that was removed, and its id's retirement if the vault holds mail under
        it: the account's own, or, when it doesn't match the account, another's that stays.

    Raises:
        ConfigError: If the file isn't valid, has no account with this id, or can't be
            written; if it can't be told whether the vault holds the account's mail, as when
            the vault's drive isn't connected or mounted, ``/etc/fstab`` can't be read, or
            ``vault.db`` is lost; if another command is using the vault; or, when ``required``,
            if the file doesn't exist or names no vault. The file is left as it was.
    """
    document, before, config, existed = _open_for_edit(
        path, default_vault=default_vault, required=required
    )
    index = next((n for n, account in enumerate(config.accounts) if account.id == account_id), None)
    if index is None:
        raise ConfigError(path, "accounts", f"there's no account with the id {account_id!r}")
    removed = config.accounts[index]
    # The identities that send from it go with it, as the file can't name an account it doesn't
    # list (#18). An SMTP server they used stays, for any other identity to share.
    linked = [n for n, identity in enumerate(config.identities) if identity.account == account_id]
    try:
        with hold_vault_lock(config.vault, lock_dir):
            # Retired before the file is saved, so the id is never both unlisted and not retired.
            retired = None
            if account_id in archived_accounts(config.vault, strict=True):
                retired = retired_accounts(config.vault).get(account_id)
                if retired is None or retired.matches(removed.host, removed.username):
                    retired = retire_account(
                        config.vault,
                        account_id,
                        host=removed.host,
                        username=removed.username,
                        email=removed.email,
                    )
                # Else the id is retired for another account, whose mail the vault keeps under
                # it: this entry, which loading refuses, never archived any, so it goes, and
                # the record stays as it is.
            _remove_entry(document, "accounts", index)
            for number in reversed(linked):
                _remove_entry(document, "identities", number)
            expected = dict(before)
            if "accounts" in document:
                expected["accounts"] = [
                    *before["accounts"][:index],
                    *before["accounts"][index + 1 :],
                ]
            else:
                del expected["accounts"]
            if linked and "identities" in document:  # Kept, if only as identities = [].
                expected["identities"] = [
                    table for n, table in enumerate(before["identities"]) if n not in linked
                ]
            elif linked:
                del expected["identities"]
            _save(document, path, expected, existed, default_vault=default_vault)
    except (VaultError, VaultBusy) as error:
        raise ConfigError(path, "vault", f"can't remove account {account_id!r}: {error}") from None
    except (sqlite3.Error, DatabaseError) as error:
        raise ConfigError(
            path,
            "vault",
            f"{config.vault / DB_FILE} can't be read or written: {error}{records_advice(error)}",
        ) from None
    logger.info("removed account %s (%s) from %s", removed.id, removed.email, path)
    if linked:
        logger.info("removed %d identities that sent from account %s", len(linked), removed.id)
    return removed, retired


def save_look(
    settings: Mapping[str, str], path: Path, *, default_vault: Path, required: bool = False
) -> None:
    """Set the TUI's look, as its settings screen changes it, creating the file if there isn't
    one. A setting the file has keeps its place and its comment; a new one goes after the file's
    other top-level settings, before its tables.

    Args:
        settings: Each setting of :data:`LOOK` to set, such as ``{"theme": "light"}``, with its
            new value.
        path: The run's config file (:attr:`mail_archive.backends.Backends.config_path`). It
            has no default, so that no caller edits the real file by leaving it out.
        default_vault: The vault a new file names, as for :func:`add_account`, with no default
            either.
        required: Refuse a file that doesn't exist or names no vault, as :func:`load_config`
            does.

    Raises:
        ConfigError: If a setting or its value isn't one of :data:`LOOK`'s; if the file isn't
            valid or can't be written; or, when ``required``, if it doesn't exist or names no
            vault. The file is left as it was.
    """
    for key, value in settings.items():
        if key not in LOOK:
            raise ConfigError(path, key, f"isn't a setting of the look; they are {', '.join(LOOK)}")
        _choice(value, path, key)
    document, before, _config, existed = _open_for_edit(
        path, default_vault=default_vault, required=required
    )
    for key, value in settings.items():
        if key in document:
            document[key] = value  # In place, keeping its comment and its line ending.
            continue
        last = _last_setting(document)
        text = document.as_string()
        if last is None:
            document[key] = value  # Before the first table.
        else:
            document = _add_after(document, last, key, value)
        document = _end_added_lines(text, document)
    _save(document, path, {**before, **settings}, existed, default_vault=default_vault)
    logger.info(
        "set %s in %s", ", ".join(f"{key} = {value}" for key, value in settings.items()), path
    )


def _last_setting(document: TOMLDocument) -> Item | None:
    """Give the document's last top-level setting, such as ``vault``'s value, which come before
    its tables; None if it has none."""
    values = [
        item for key, item in document.body if key is not None and not isinstance(item, Table | AoT)
    ]
    return values[-1] if values else None


def _add_after(document: TOMLDocument, last: Item, key: str, value: str) -> TOMLDocument:
    """Give the document again with a new setting on the line after ``last``, one of its
    top-level settings.

    tomlkit's ``document[key] = value`` would put the setting just before the first table,
    between the table and the comment lines above it, and no public call of tomlkit puts it
    anywhere else. So the line goes into the text instead, at the end of ``last``'s line, which
    tomlkit keeps as that item's trail, and the text is parsed again. Checked on tomlkit 0.15.2
    and 0.15.3, which removed the private method that did this (#198).
    """
    if "\n" not in last.trivia.trail:  # The file's last line, with no line break after it.
        last.trivia.trail += "\n"
    last.trivia.trail += tomlkit.dumps({key: value})
    return tomlkit.parse(tomlkit.dumps(document))


def _end_added_lines(text: str, document: TOMLDocument) -> TOMLDocument:
    """Give the document again with the lines an edit added ending as its first line does.

    ``text`` is the document's text before the edit, which only added text. Each line it added
    ends in LF, as tomlkit renders it, as do the line break added after a last line that has
    none and the blank line tomlkit may add before a table. So when the first line ends in CRLF,
    each bare LF in what the edit added becomes CRLF, and the text is parsed again. What it
    added lies between the start and the end the edited text has in common with ``text``; the
    rest is the file's own text, each line break as it was, in a multi-line string too.
    """
    first = text.find("\n")
    if first < 1 or text[first - 1] != "\r":
        return document  # The first line ends in LF, as tomlkit's do, or there's no line break.
    edited = document.as_string()
    start = _same_start(text, edited)
    # The two ends in common can't overlap in ``text``, even where what was added repeats the
    # text after it, as a blank line added before another would.
    end = len(edited) - min(_same_start(text[::-1], edited[::-1]), len(text) - start)
    return tomlkit.parse(
        _BARE_LF.sub(lambda lf: "\r\n" if start <= lf.start() < end else lf.group(), edited)
    )


def _same_start(text: str, other: str) -> int:
    """Count the characters two texts have in common at their start."""
    pairs = zip(text, other, strict=False)
    return next((n for n, (a, b) in enumerate(pairs) if a != b), min(len(text), len(other)))


def _read(path: Path) -> str | None:
    """Return the file's text, keeping its line endings, or ``None`` if it doesn't exist."""
    try:
        return path.read_bytes().decode()
    except FileNotFoundError:
        return None
    except UnicodeDecodeError:
        raise ConfigError(path, None, "isn't UTF-8 text") from None
    except OSError as error:
        raise ConfigError(path, None, f"can't be read: {error.strerror}") from None


def _parse(text: str, path: Path) -> dict[str, object]:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(path, None, f"isn't valid TOML: {error}") from None


def _from_data(
    data: Mapping[str, object], path: Path, *, default_vault: Path, required: bool
) -> Config:
    for key in data:
        if key not in _SETTINGS:
            raise ConfigError(path, key, f"unknown key; the file can have {', '.join(_SETTINGS)}")
    accounts = _accounts(data.get("accounts", []), path)
    smtp_servers = _smtp_servers(data.get("smtp_servers", []), path)
    return Config(
        path=path,
        vault=_vault(data.get("vault"), path, default_vault=default_vault, required=required),
        theme=_choice(data.get("theme", THEMES[0]), path, "theme"),
        glyphs=_choice(data.get("glyphs", GLYPH_SETS[0]), path, "glyphs"),
        accounts=accounts,
        smtp_servers=smtp_servers,
        identities=_identities(data.get("identities", []), path, accounts, smtp_servers),
        undo_send_seconds=_undo_send_seconds(
            data.get("undo_send_seconds", DEFAULT_UNDO_SEND_SECONDS), path
        ),
        keys=_keys(data.get("keys", {}), path),
        prefer_html=_prefer_html(data.get("prefer_html", False), path),
        body_cache_mb=_body_cache_mb(data.get("body_cache_mb", DEFAULT_BODY_CACHE_MB), path),
        sync_minutes=_sync_minutes(data.get("sync_minutes", DEFAULT_SYNC_MINUTES), path),
        thread_order=_thread_order(data.get("thread_order", "oldest"), path),
        bin_retention_days=_bin_retention_days(
            data.get("bin_retention_days", DEFAULT_BIN_RETENTION_DAYS), path
        ),
        mark_read_on_open=_boolean(data.get("mark_read_on_open", True), path, "mark_read_on_open"),
    )


def _choice(value: object, path: Path, key: str) -> str:
    """Check a setting that takes one of a few names, as :data:`LOOK` lists them."""
    options = LOOK[key]
    if value in options:
        return str(value)
    shown = repr(value) if isinstance(value, str) else _kind(value)
    names = ", ".join(f'"{option}"' for option in options[:-1]) + f' or "{options[-1]}"'
    raise ConfigError(path, key, f"must be {names}, not {shown}")


def _prefer_html(value: object, path: Path) -> bool:
    return _boolean(value, path, "prefer_html")


def _boolean(value: object, path: Path, key: str) -> bool:
    """Check a setting that takes true or false."""
    if not isinstance(value, bool):
        raise ConfigError(path, key, f"must be true or false, not {_kind(value)}")
    return value


def _thread_order(value: object, path: Path) -> ThreadOrder:
    for order in THREAD_ORDERS:
        if value == order:
            return order
    shown = repr(value) if isinstance(value, str) else _kind(value)
    raise ConfigError(path, "thread_order", f'must be "oldest" or "newest", not {shown}')


def _body_cache_mb(value: object, path: Path) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(path, "body_cache_mb", f"must be a whole number, not {_kind(value)}")
    if not 0 <= value <= MAX_BODY_CACHE_MB:
        raise ConfigError(
            path, "body_cache_mb", f"must be from 0 to {MAX_BODY_CACHE_MB:,}, not {value:,}"
        )
    return value


def _vault(value: object, path: Path, *, default_vault: Path, required: bool) -> Path:
    if value is None:
        if required:
            raise ConfigError(path, "vault", _VAULT_NEEDED)
        return default_vault
    try:
        text = _string(value)
    except _Invalid as error:
        raise ConfigError(path, "vault", str(error)) from None
    if "\0" in text:
        raise ConfigError(path, "vault", f"{text!r} holds a NUL character, which no path can")
    vault = Path(text).expanduser()
    if not vault.is_absolute():
        raise ConfigError(path, "vault", f"{text!r} must be an absolute path, or start with ~")
    return vault


def _accounts(value: object, path: Path) -> tuple[Account, ...]:
    if not isinstance(value, list):
        raise ConfigError(path, "accounts", f"must be [[accounts]] tables, not {_kind(value)}")
    accounts: list[Account] = []
    first_index: dict[str, int] = {}
    for index, table in enumerate(value):
        key = f"accounts[{index}]"
        if not isinstance(table, dict):
            raise ConfigError(path, key, f"must be a table, not {_kind(table)}")
        try:
            account = make_account(table)
        except FieldError as error:
            raise ConfigError(path, f"{key}.{error.field}", error.problem) from None
        if account.id in first_index:
            raise ConfigError(
                path,
                f"{key}.id",
                f"{account.id!r} is already the id of accounts[{first_index[account.id]}]",
            )
        first_index[account.id] = index
        accounts.append(account)
    return tuple(accounts)


def _tables(value: object, path: Path, key: str) -> list[dict[str, object]]:
    """Check that a setting is an array of tables, as ``[[key]]`` writes one."""
    if not isinstance(value, list):
        raise ConfigError(path, key, f"must be [[{key}]] tables, not {_kind(value)}")
    for index, table in enumerate(value):
        if not isinstance(table, dict):
            raise ConfigError(path, f"{key}[{index}]", f"must be a table, not {_kind(table)}")
    return value


def _smtp_servers(value: object, path: Path) -> tuple[SmtpServer, ...]:
    servers: list[SmtpServer] = []
    first_index: dict[str, int] = {}
    for index, table in enumerate(_tables(value, path, "smtp_servers")):
        key = f"smtp_servers[{index}]"
        try:
            server = make_smtp_server(table)
        except FieldError as error:
            raise ConfigError(path, f"{key}.{error.field}", error.problem) from None
        if server.name in first_index:
            raise ConfigError(
                path,
                f"{key}.name",
                f"{server.name!r} is already the name of smtp_servers[{first_index[server.name]}]",
            )
        first_index[server.name] = index
        servers.append(server)
    return tuple(servers)


def _identities(
    value: object, path: Path, accounts: tuple[Account, ...], servers: tuple[SmtpServer, ...]
) -> tuple[SenderIdentity, ...]:
    account_ids = {account.id for account in accounts}
    server_names = {server.name for server in servers}
    identities: list[SenderIdentity] = []
    first_index: dict[str | None, int] = {}
    for index, table in enumerate(_tables(value, path, "identities")):
        key = f"identities[{index}]"
        try:
            identity = make_identity(table)
        except FieldError as error:
            raise ConfigError(path, f"{key}.{error.field}", error.problem) from None
        if identity.account not in account_ids:
            raise ConfigError(
                path, f"{key}.account", f"there's no account with the id {identity.account!r}"
            )
        if identity.smtp_server not in server_names:
            raise ConfigError(
                path,
                f"{key}.smtp_server",
                f"there's no SMTP server named {identity.smtp_server!r} under [[smtp_servers]]",
            )
        # One identity an address, so that a message's From names the one that sends it.
        address = normalize_address(identity.email)
        if address in first_index:
            raise ConfigError(
                path,
                f"{key}.email",
                f"{identity.email!r} is already the address of identities[{first_index[address]}]",
            )
        first_index[address] = index
        identities.append(identity)
    return tuple(identities)


def _undo_send_seconds(value: object, path: Path) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(path, "undo_send_seconds", f"must be a whole number, not {_kind(value)}")
    if not 0 <= value <= MAX_UNDO_SEND_SECONDS:
        raise ConfigError(
            path,
            "undo_send_seconds",
            f"must be from 0 to {MAX_UNDO_SEND_SECONDS} seconds, not {value:,}",
        )
    return value


def _keys(value: object, path: Path) -> dict[str, str]:
    if not isinstance(value, dict):
        raise ConfigError(path, "keys", f"must be a table, not {_kind(value)}")
    for action, key in value.items():
        if not isinstance(key, str):
            raise ConfigError(
                path, f"keys.{action}", f'must be a key in quotes, such as "e", not {_kind(key)}'
            )
    return dict(value)


def _sync_minutes(value: object, path: Path) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(path, "sync_minutes", f"must be a whole number, not {_kind(value)}")
    if not 1 <= value <= MAX_SYNC_MINUTES:
        raise ConfigError(
            path, "sync_minutes", f"must be from 1 to {MAX_SYNC_MINUTES:,} minutes, not {value}"
        )
    return value


def _bin_retention_days(value: object, path: Path) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(path, "bin_retention_days", f"must be a whole number, not {_kind(value)}")
    if not 1 <= value <= MAX_BIN_RETENTION_DAYS:
        raise ConfigError(
            path,
            "bin_retention_days",
            f"must be from 1 to {MAX_BIN_RETENTION_DAYS:,} days, not {value:,}",
        )
    return value


def _permission_warnings(path: Path) -> tuple[str, ...]:
    mode = stat.S_IMODE(path.stat().st_mode)
    can = [verb for verb, bits in (("read", 0o044), ("change", 0o022)) if mode & bits]
    if not can:
        return ()
    return (
        f"other users can {' and '.join(can)} {path} (mode {mode:o}). "
        f"To fix it, run: chmod 600 {shlex.quote(str(path))}",
    )


def _open_for_edit(
    path: Path, *, default_vault: Path, required: bool
) -> tuple[TOMLDocument, dict[str, object], Config, bool]:
    """Read the file for an edit: its document, data and settings, and whether it exists.

    An invalid file is never edited. A missing one starts from a short template, which names
    ``default_vault``, unless the file is ``required``.
    """
    text = _read(path)
    existed = text is not None
    if text is None:
        if required:
            raise ConfigError(path, None, _NEEDED)
        text = _new_file(default_vault)
    data = _parse(text, path)
    config = _from_data(data, path, default_vault=default_vault, required=required)
    try:
        document = tomlkit.parse(text)
    except tomlkit.exceptions.TOMLKitError as error:
        raise ConfigError(path, None, f"can't be edited: {error}") from None
    return document, data, config, existed


def _new_file(vault: Path) -> str:
    """Give the text of a new config file, naming its vault: under ``~`` when it is in the home
    directory, as ``~/MailArchive``."""
    home = Path.home()
    named = f"~/{vault.relative_to(home).as_posix()}" if vault.is_relative_to(home) else str(vault)
    return _NEW_FILE.format(vault=tomlkit.string(named).as_string())


def _save(
    document: TOMLDocument,
    path: Path,
    expected: Mapping[str, object],
    existed: bool,
    *,
    default_vault: Path,
) -> None:
    """Write an edited document, but only if reading it back gives exactly the expected data."""
    text = tomlkit.dumps(document)
    try:
        written = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        written = None
    if written != expected:
        raise ConfigError(
            path,
            None,
            "couldn't be edited without changing other settings, so it was left as it was",
        )
    # An Account built by hand may not be valid. Whether the file must name the vault was
    # checked as it was opened, and the edit leaves the vault as it was.
    _from_data(written, path, default_vault=default_vault, required=False)
    if existed:
        mode = stat.S_IMODE(path.stat().st_mode)
    else:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        mode = 0o600
    try:
        write_atomically(path, text.encode(), mode=mode)
    except OSError as error:
        raise ConfigError(path, None, f"can't be written: {error.strerror}") from None


# tomlkit files the comment and blank lines that follow a table's last key under that table, but in
# a hand-written file they often introduce whatever comes next, such as a comment about the next
# account. So a removal keeps them where they are, and an addition goes after the comment lines
# that hug the last account's keys but before the first blank line.


def _pop_trailing(
    container: Container, kinds: tuple[type[Item], ...] = (Comment, Whitespace)
) -> list[Item]:
    """Remove the comment and blank lines at the end of a container, and return them in order.

    The ``Null`` placeholders that tomlkit leaves where a key was deleted are dropped on the way.
    """
    body = container.body
    lines: list[Item] = []
    while body and body[-1][0] is None and isinstance(body[-1][1], (*kinds, Null)):
        item = body.pop()[1]
        if not isinstance(item, Null):
            lines.append(item)
    lines.reverse()
    return lines


def _ends_with_blank_line(item: Item | None) -> bool:
    """Say whether a top-level item, as rendered, ends with a blank line: an array of tables,
    such as the ``[[smtp_servers]]`` before the identities, by its last table's."""
    if isinstance(item, AoT):
        item = item[-1] if len(item) else None
    if isinstance(item, Table):
        body = item.value.body
        return bool(body) and isinstance(body[-1][1], Whitespace)
    return isinstance(item, Whitespace)


def _append_account(document: TOMLDocument, fields: Mapping[str, object]) -> None:
    """Add an account after the last one, with a blank line before it."""
    accounts = document.get("accounts")
    if accounts is None:
        tables = tomlkit.aot()
        tables.append(dict(fields))
        document.append("accounts", tables)
    elif isinstance(accounts, AoT):
        table = tomlkit.table()
        table.update(fields)
        table.trivia.indent = "\n"
        last = accounts[-1].value
        end = last.body[-1][1]
        if not isinstance(end, Whitespace) and "\n" not in end.trivia.trail:
            # The file's last line, a key or a comment after the account's keys, gets the line
            # break it lacks, so the edit gives what it gives when the file has one: else the
            # indent could only end that line, and leave no blank line before the account (#288).
            end.trivia.trail += "\n"
        lines = _pop_trailing(last)
        blank = next(
            (n for n, item in enumerate(lines) if isinstance(item, Whitespace)), len(lines)
        )
        for item in lines[:blank]:
            last.append(None, item)
        accounts.append(table)
        for item in lines[blank:]:
            table.value.append(None, item)
    else:  # accounts = [{...}, ...]
        accounts.append(dict(fields))


def _remove_entry(document: TOMLDocument, key: str, index: int) -> None:
    """Remove an entry of an array of tables, such as an account (``key`` is ``"accounts"``) or
    an identity: its header, keys and the comments between them, and nothing else."""
    accounts = document[key]
    if not isinstance(accounts, AoT):  # accounts = [{...}, ...], whose line may have a comment
        del accounts[index]
        return
    lines = _pop_trailing(accounts[index].value)
    del accounts[index]
    if index:
        previous = accounts[index - 1].value
        at_end = index == len(accounts) and document.body[-1][1] is accounts
        if (lines and isinstance(lines[0], Whitespace)) or (not lines and at_end):
            _pop_trailing(previous, (Whitespace,))  # The blank lines between the two tables.
        for item in lines:
            previous.append(None, item)
        return
    # It was the first account, so the lines above it belong to whatever came before the accounts,
    # and tomlkit only lets us change a container at its end. Its trailing lines go in front of
    # whatever followed it instead.
    position = next(n for n, (_, item) in enumerate(document.body) if item is accounts)
    before = document.body[position - 1][1] if position else None
    if _ends_with_blank_line(before):
        while lines and isinstance(lines[0], Whitespace):
            del lines[0]
    following: Item | None
    if len(accounts):
        following = accounts[0]
    else:
        later = (item for _, item in document.body[position + 1 :] if isinstance(item, Table | AoT))
        following = next(later, None)
        if isinstance(following, AoT):
            following = following[0]
        del document[key]
    if following is not None:
        following.trivia.indent = (
            "".join(item.as_string() for item in lines) + following.trivia.indent
        )
    elif lines:
        for item in lines:
            document.append(None, item)
    else:  # Nothing follows: drop the blank lines that separated it from what came before.
        if isinstance(before, AoT) and len(before):
            before = before[-1]  # Its last table holds them.
        _pop_trailing(before.value if isinstance(before, Table) else document, (Whitespace,))
