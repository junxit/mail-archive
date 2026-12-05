"""Tests for the config file: where it lives, what it accepts, and edits that keep comments."""

import dataclasses
import inspect
import os
from collections.abc import Callable
from pathlib import Path

import pytest

from mail_archive import config as config_module
from mail_archive.config import (
    COLORS,
    Account,
    ConfigError,
    FieldError,
    add_account,
    check_account_field,
    color_for,
    config_path,
    data_dir,
    default_vault,
    load_config,
    make_account,
    remove_account,
    save_look,
    unused_color,
)
from mail_archive.core.sync import LOCK_DIR
from mail_archive.core.vault import RetiredAccount

HAND_WRITTEN = """\
# My mail. Hand-written; mail-archive keeps these comments.
vault = "~/MailArchive"  # on the internal disk

# Personal mail first.
[[accounts]]
id = "personal"  # never rename this
# Gmail wants an app password.
email = "jade@example.com"
host = "imap.gmail.com"

# Work comes second.
[[accounts]]
id = "work"
email = "jade@work.example"
host = "mail.work.example"
tls = "starttls"
# The work server is slow.

[keys]
# Gmail habits.
archive = "e"  # the default anyway
"""

SPARE_TABLE = """\
[[accounts]]
id = "spare"
name = "spare"
email = "spare@example.com"
color = "#e5739a"
host = "imap.example.com"
port = 993
tls = "implicit"
username = "spare@example.com"
"""

SECURITY_COMMAND = "security find-generic-password -s mail-archive-test -w"


def spare() -> Account:
    """The account the edit tests add."""
    return make_account(
        {
            "id": "spare",
            "email": "spare@example.com",
            "host": "imap.example.com",
            "color": COLORS[0],
        }
    )


def write_config(text: str, mode: int = 0o600) -> Path:
    """Write the config file at its default path."""
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(mode)
    return path


def crlf(text: str) -> str:
    """The text with CRLF line endings, as an editor set to them saves it."""
    return text.replace("\n", "\r\n")


# Where things live


def test_config_path_honors_xdg_config_home(tmp_path: Path) -> None:
    """``$XDG_CONFIG_HOME`` decides where the config lives, on macOS too (D7)."""
    assert config_path() == tmp_path / "config" / "mail-archive" / "config.toml"


@pytest.mark.parametrize("value", [None, "", "relative/dir"])
def test_config_path_falls_back_to_dot_config(
    value: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without an absolute ``$XDG_CONFIG_HOME``, the config is in ``~/.config``."""
    if value is None:
        monkeypatch.delenv("XDG_CONFIG_HOME")
    else:
        monkeypatch.setenv("XDG_CONFIG_HOME", value)
    assert config_path() == Path.home() / ".config" / "mail-archive" / "config.toml"


def test_tests_never_reach_real_locations(tmp_path: Path) -> None:
    """The fixtures point the config, the data dir and the default vault into tmp_path."""
    for path in (config_path(), data_dir(), default_vault()):
        assert path.is_relative_to(tmp_path)


@pytest.mark.parametrize(
    ("function", "names"),
    [
        (load_config, ["path", "default_vault"]),
        (add_account, ["path", "default_vault"]),
        (remove_account, ["path", "lock_dir", "default_vault"]),
    ],
    ids=["load_config", "add_account", "remove_account"],
)
def test_the_file_and_the_locks_are_the_callers_to_name(
    function: Callable[..., object], names: list[str]
) -> None:
    """No default for the config file, the lock directory or the vault to fall back on, so a
    caller, such as the TUI in a --demo run, can't reach the real ones by leaving one out
    (reviews of #77)."""
    parameters = inspect.signature(function).parameters
    assert [parameters[name].default for name in names] == [inspect.Parameter.empty] * len(names)


# Loading


def test_missing_file_gives_defaults() -> None:
    """With no config file there are no accounts, the vault is ~/MailArchive, and the TUI is
    dark with the unicode glyphs and syncs every 5 minutes."""
    config = load_config(config_path(), default_vault=default_vault())
    assert config.path == config_path()
    assert config.vault == Path.home() / "MailArchive"
    assert (config.theme, config.glyphs) == ("dark", "unicode")
    assert config.accounts == ()
    assert config.keys == {}
    assert config.prefer_html is False
    assert (config.body_cache_mb, config.body_cache_bytes) == (500, 500_000_000)
    assert config.sync_minutes == 5
    assert config.bin_retention_days == 30
    assert config.mark_read_on_open is True
    assert config.warnings == ()


@pytest.mark.parametrize("theme", config_module.THEMES)
@pytest.mark.parametrize("glyphs", config_module.GLYPH_SETS)
def test_the_look_loads(theme: str, glyphs: str) -> None:
    """``theme`` and ``glyphs`` take any of their names."""
    write_config(f'theme = "{theme}"\nglyphs = "{glyphs}"\n')
    config = load_config(config_path(), default_vault=default_vault())
    assert (config.theme, config.glyphs) == (theme, glyphs)


def test_the_vault_to_fall_back_on_is_the_callers(tmp_path: Path) -> None:
    """With no file, or one that names no vault, the vault is the one the caller names, as a
    demo run names its own, so no fallback reaches ~/MailArchive (D12; review of #77)."""
    elsewhere = tmp_path / "elsewhere" / "vault"
    assert load_config(config_path(), default_vault=elsewhere).vault == elsewhere
    write_config('[keys]\narchive = "e"\n')
    assert load_config(config_path(), default_vault=elsewhere).vault == elsewhere


def test_a_file_the_run_needs_is_refused_once_gone_or_without_a_vault() -> None:
    """With ``required``, as for a demo run, a file that doesn't exist, or names no vault, is
    refused rather than read as the defaults; a file that names its vault loads as ever."""
    with pytest.raises(ConfigError) as gone:
        load_config(config_path(), default_vault=default_vault(), required=True)
    assert (gone.value.key, gone.value.problem) == (None, "doesn't exist, and this run needs it")
    write_config('[keys]\narchive = "e"\n')
    with pytest.raises(ConfigError) as vaultless:
        load_config(config_path(), default_vault=default_vault(), required=True)
    assert vaultless.value.key == "vault"
    assert vaultless.value.problem == "missing, and this run needs the file to name the vault"
    write_config('vault = "~/Mail"\n')
    loaded = load_config(config_path(), default_vault=default_vault(), required=True)
    assert loaded.vault == Path.home() / "Mail"


def test_an_edit_that_needs_the_file_makes_none() -> None:
    """add_account and remove_account refuse a missing file the same way, and create none."""
    with pytest.raises(ConfigError, match="doesn't exist, and this run needs it"):
        add_account(spare(), config_path(), default_vault=default_vault(), required=True)
    with pytest.raises(ConfigError, match="doesn't exist, and this run needs it"):
        remove_account(
            "spare",
            config_path(),
            lock_dir=data_dir() / LOCK_DIR,
            default_vault=default_vault(),
            required=True,
        )
    assert not config_path().exists()


def test_a_new_file_names_the_callers_vault(tmp_path: Path) -> None:
    """A file add_account makes names the vault to fall back on: under ~ when it is in the home
    directory, as ``~/MailArchive``, and as it is when it isn't."""
    elsewhere = tmp_path / "elsewhere" / "vault"
    add_account(spare(), config_path(), default_vault=elsewhere)
    assert f'\nvault = "{elsewhere}"\n' in config_path().read_text()
    assert load_config(config_path(), default_vault=default_vault()).vault == elsewhere
    config_path().unlink()
    add_account(spare(), config_path(), default_vault=Path.home() / "Mail" / "Vault")
    assert '\nvault = "~/Mail/Vault"\n' in config_path().read_text()


def test_full_config_loads() -> None:
    """Every field is read, ~ is expanded, and [keys] is kept for the TUI."""
    write_config(
        """\
vault = "~/Mail Vault"
prefer_html = true
body_cache_mb = 0
sync_minutes = 15
bin_retention_days = 7
mark_read_on_open = false

[[accounts]]
id = "work-2"
name = "Work"
email = "me@work.example"
color = "#123456"
host = "mail.work.example"
port = 1143
tls = "starttls"
username = "me"
password_cmd = "security find-generic-password -s mail-archive-test -w"

[keys]
archive = "e"
quit = "ctrl+q"
"""
    )
    config = load_config(config_path(), default_vault=default_vault())
    assert config.vault == Path.home() / "Mail Vault"
    assert config.accounts == (
        Account(
            id="work-2",
            name="Work",
            email="me@work.example",
            color="#123456",
            host="mail.work.example",
            port=1143,
            tls="starttls",
            username="me",
            password_cmd=SECURITY_COMMAND,
        ),
    )
    assert config.keys == {"archive": "e", "quit": "ctrl+q"}
    assert config.prefer_html is True
    assert config.body_cache_mb == 0
    assert config.sync_minutes == 15
    assert config.bin_retention_days == 7
    assert config.mark_read_on_open is False


def test_me_is_the_accounts_addresses_and_each_retired_ones_recorded() -> None:
    """Search's "me" (#12) is each account's address, and each retired account's that vault.db
    recorded as it was retired (#223), every one as normalize_address() writes it. A record with
    none, as one made before vault.db kept it, adds none, and an id the file lists again is its
    entry's account, whose address is the file's."""
    write_config(HAND_WRITTEN)
    config = load_config(config_path(), default_vault=default_vault())
    mine = {"jade@example.com", "jade@work.example"}
    assert config.addresses == mine
    assert config.me(()) == mine
    records = [
        RetiredAccount("old", "imap.old.example", "jade", 1, "Jade@Old.Example"),
        RetiredAccount("older", "imap.older.example", "jade@older.example", 2),
        RetiredAccount("work", "mail.work.example", "jade@work.example", 3, "jade@then.example"),
    ]
    assert config.me(records) == {*mine, "jade@old.example"}


def test_account_defaults() -> None:
    """Only id, email and host are required; the rest have defaults."""
    write_config(
        """\
[[accounts]]
id = "personal"
email = "jade@example.com"
host = "imap.example.com"

[[accounts]]
id = "old"
email = "jade@old.example"
host = "imap.old.example"
tls = "starttls"
"""
    )
    personal, old = load_config(config_path(), default_vault=default_vault()).accounts
    assert personal == Account(
        id="personal",
        name="personal",
        email="jade@example.com",
        color=color_for("personal"),
        host="imap.example.com",
        port=993,
        tls="implicit",
        username="jade@example.com",
        password_cmd=None,
    )
    assert old.port == 143


ACCOUNT = '[[accounts]]\nid = "a"\nemail = "a@example.com"\nhost = "imap.example.com"\n'


@pytest.mark.parametrize(
    ("text", "key", "problem"),
    [
        ("vault = 5", "vault", "must be a string, not a whole number"),
        ('vault = "Mail"', "vault", "must be an absolute path, or start with ~"),
        ('vault = "/Mail\\u0000Archive"', "vault", "holds a NUL character, which no path can"),
        ('colour = "red"', "colour", "unknown key"),
        ('accounts = "personal"', "accounts", "must be [[accounts]] tables, not a string"),
        ("accounts = [1]", "accounts[0]", "must be a table, not a whole number"),
        ('[[accounts]]\nemail = "a@example.com"\nhost = "h"', "accounts[0].id", "missing"),
        (ACCOUNT.replace('"a"', '"Work"'), "accounts[0].id", "isn't a valid account id"),
        (ACCOUNT.replace('"a"', '"-work"'), "accounts[0].id", "isn't a valid account id"),
        (ACCOUNT.replace('"a"', f'"{"a" * 65}"'), "accounts[0].id", "isn't a valid account id"),
        (ACCOUNT.replace('"a"', '"imported"'), "accounts[0].id", "is reserved"),
        (ACCOUNT + "port = 0", "accounts[0].port", "must be from 1 to 65535, not 0"),
        (ACCOUNT + "port = 99999", "accounts[0].port", "must be from 1 to 65535, not 99999"),
        (ACCOUNT + 'port = "993"', "accounts[0].port", "must be a whole number, not a string"),
        (ACCOUNT + "port = true", "accounts[0].port", "must be a whole number, not true or false"),
        (
            ACCOUNT + 'tls = "ssl"',
            "accounts[0].tls",
            'must be "implicit" or "starttls", not \'ssl\'',
        ),
        (ACCOUNT.replace('"a@example.com"', '"nobody"'), "accounts[0].email", "isn't an email"),
        (ACCOUNT + 'color = "green"', "accounts[0].color", "isn't a color written as #rrggbb"),
        (ACCOUNT + 'username = " "', "accounts[0].username", "must not be empty"),
        (ACCOUNT + 'password_cmd = "pass show \'mail"', "accounts[0].password_cmd", "split"),
        (ACCOUNT + 'pasword_cmd = "pass mail"', "accounts[0].pasword_cmd", "unknown key"),
        (
            ACCOUNT.replace('"imap.example.com"', '"imaps://imap.example.com"'),
            "accounts[0].host",
            "isn't a server name",
        ),
        (ACCOUNT + ACCOUNT, "accounts[1].id", "'a' is already the id of accounts[0]"),
        ('keys = "e"', "keys", "must be a table, not a string"),
        ("[keys]\narchive = 1", "keys.archive", 'must be a key in quotes, such as "e"'),
        ('prefer_html = "yes"', "prefer_html", "must be true or false, not a string"),
        (
            "mark_read_on_open = 1",
            "mark_read_on_open",
            "must be true or false, not a whole number",
        ),
        ("body_cache_mb = -1", "body_cache_mb", "must be from 0 to 1,000,000, not -1"),
        ("body_cache_mb = 2000000", "body_cache_mb", "must be from 0 to 1,000,000, not 2,000,000"),
        ("body_cache_mb = true", "body_cache_mb", "must be a whole number, not true or false"),
        ('body_cache_mb = "500"', "body_cache_mb", "must be a whole number, not a string"),
        ("sync_minutes = 0", "sync_minutes", "must be from 1 to 1,440 minutes, not 0"),
        ("sync_minutes = 1441", "sync_minutes", "must be from 1 to 1,440 minutes, not 1441"),
        ('sync_minutes = "5"', "sync_minutes", "must be a whole number, not a string"),
        ("sync_minutes = 2.5", "sync_minutes", "must be a whole number, not a decimal number"),
        ("sync_minutes = true", "sync_minutes", "must be a whole number, not true or false"),
        ("bin_retention_days = 0", "bin_retention_days", "must be from 1 to 36,500 days, not 0"),
        (
            "bin_retention_days = 36501",
            "bin_retention_days",
            "must be from 1 to 36,500 days, not 36,501",
        ),
        ('bin_retention_days = "30"', "bin_retention_days", "must be a whole number, not a string"),
        ("bin_retention_days = false", "bin_retention_days", "must be a whole number, not true or"),
        ('theme = "solarized"', "theme", 'must be "dark" or "light", not \'solarized\''),
        ("theme = true", "theme", 'must be "dark" or "light", not true or false'),
        ('glyphs = "emoji"', "glyphs", 'must be "unicode", "nerd" or "ascii", not \'emoji\''),
    ],
)
def test_invalid_config_names_file_key_and_problem(text: str, key: str, problem: str) -> None:
    """Each mistake fails with a message naming the file, the key and the problem."""
    path = write_config(text)
    with pytest.raises(ConfigError) as caught:
        load_config(config_path(), default_vault=default_vault())
    error = caught.value
    assert (error.path, error.key) == (path, key)
    assert problem in error.problem
    assert str(error) == f"{path}: {key}: {error.problem}"


def test_toml_syntax_error_names_file_and_line() -> None:
    """A file that isn't TOML fails with tomllib's description, which gives the line."""
    path = write_config('vault = "~/MailArchive"\n[[accounts]\n')
    with pytest.raises(ConfigError, match="isn't valid TOML") as caught:
        load_config(config_path(), default_vault=default_vault())
    assert str(caught.value).startswith(f"{path}: ")
    assert "line 2" in str(caught.value)


def test_non_utf8_file_is_an_error() -> None:
    """The file must be UTF-8."""
    path = config_path()
    path.parent.mkdir(parents=True)
    path.write_bytes(b'vault = "\xff"\n')
    with pytest.raises(ConfigError, match="isn't UTF-8 text"):
        load_config(config_path(), default_vault=default_vault())


def test_password_cmd_error_does_not_echo_the_command() -> None:
    """In case a password was typed into the command, its error doesn't repeat it."""
    write_config(ACCOUNT + 'password_cmd = "printf \'hunter2"')
    with pytest.raises(ConfigError) as caught:
        load_config(config_path(), default_vault=default_vault())
    assert "hunter2" not in str(caught.value)


@pytest.mark.parametrize(
    ("mode", "warning"),
    [(0o600, None), (0o640, "can read"), (0o604, "can read"), (0o660, "read and change")],
)
def test_permissive_file_warns(mode: int, warning: str | None) -> None:
    """A config file that other users can read or change brings a warning."""
    path = write_config(ACCOUNT, mode)
    warnings = load_config(config_path(), default_vault=default_vault()).warnings
    if warning is None:
        assert warnings == ()
    else:
        (text,) = warnings
        assert warning in text
        assert f"chmod 600 {path}" in text


# Editing


def test_add_creates_a_private_file() -> None:
    """A new config file gets mode 0600, in a directory only the user can open."""
    add_account(spare(), config_path(), default_vault=default_vault())
    path = config_path()
    assert os.stat(path).st_mode & 0o777 == 0o600
    assert os.stat(path.parent).st_mode & 0o777 == 0o700
    assert path.read_text().endswith('vault = "~/MailArchive"\n\n' + SPARE_TABLE)
    assert load_config(config_path(), default_vault=default_vault()).accounts == (spare(),)


def test_add_and_remove_keep_hand_written_comments() -> None:
    """Comments and layout survive account add, and add then remove restores the file."""
    path = write_config(HAND_WRITTEN)
    add_account(spare(), config_path(), default_vault=default_vault())
    added = path.read_text()
    work_ends = "# The work server is slow.\n\n"
    assert added == HAND_WRITTEN.replace(work_ends, work_ends + SPARE_TABLE + "\n")
    remove_account(
        "spare", config_path(), lock_dir=data_dir() / LOCK_DIR, default_vault=default_vault()
    )
    assert path.read_text() == HAND_WRITTEN


def test_remove_keeps_comments_outside_the_account() -> None:
    """Removing an account drops its own lines only; the comment above the next one stays."""
    path = write_config(HAND_WRITTEN)
    removed, retired = remove_account(
        "personal", config_path(), lock_dir=data_dir() / LOCK_DIR, default_vault=default_vault()
    )
    assert (removed.id, retired) == ("personal", None)
    assert path.read_text() == HAND_WRITTEN.replace(
        '[[accounts]]\nid = "personal"  # never rename this\n# Gmail wants an app password.\n'
        'email = "jade@example.com"\nhost = "imap.gmail.com"\n',
        "",
    )
    assert [
        account.id for account in load_config(config_path(), default_vault=default_vault()).accounts
    ] == ["work"]


def test_remove_last_account_keeps_its_trailing_comment() -> None:
    """Comment lines after an account's last key are kept, in case they introduce what follows."""
    path = write_config(HAND_WRITTEN)
    remove_account(
        "work", config_path(), lock_dir=data_dir() / LOCK_DIR, default_vault=default_vault()
    )
    assert path.read_text() == HAND_WRITTEN.replace(
        '[[accounts]]\nid = "work"\nemail = "jade@work.example"\nhost = "mail.work.example"\n'
        'tls = "starttls"\n',
        "",
    )


@pytest.mark.parametrize(
    "text",
    [
        "",
        '# top\nvault = "~/M"\n',
        'vault = "~/M"\n\n# Key overrides.\n[keys]\narchive = "e"\n',
    ],
)
def test_adding_then_removing_the_only_account_restores_the_file(text: str) -> None:
    """With no other account, add then remove leaves no trace, not even a blank line."""
    path = write_config(text)
    add_account(spare(), config_path(), default_vault=default_vault())
    remove_account(
        "spare", config_path(), lock_dir=data_dir() / LOCK_DIR, default_vault=default_vault()
    )
    assert path.read_text() == text


def test_removing_the_only_account_before_a_table() -> None:
    """The comments after the only account stay, and no empty accounts key is left behind."""
    path = write_config(
        'vault = "~/M"\n\n' + ACCOUNT + "# about a\n\n# Key overrides.\n[keys]\narchive = 'e'\n"
    )
    remove_account(
        "a", config_path(), lock_dir=data_dir() / LOCK_DIR, default_vault=default_vault()
    )
    assert (
        path.read_text()
        == "vault = \"~/M\"\n\n# about a\n\n# Key overrides.\n[keys]\narchive = 'e'\n"
    )


def test_inline_array_of_accounts_can_be_edited() -> None:
    """Accounts written as an inline array are edited in place, keeping the line's comment."""
    path = write_config('accounts = [{id = "a", email = "a@example.com", host = "h"}]  # mine\n')
    add_account(spare(), config_path(), default_vault=default_vault())
    assert [
        account.id for account in load_config(config_path(), default_vault=default_vault()).accounts
    ] == ["a", "spare"]
    remove_account(
        "a", config_path(), lock_dir=data_dir() / LOCK_DIR, default_vault=default_vault()
    )
    remove_account(
        "spare", config_path(), lock_dir=data_dir() / LOCK_DIR, default_vault=default_vault()
    )
    assert path.read_text() == "accounts = []  # mine\n"


def test_add_refuses_a_duplicate_id() -> None:
    """Ids are unique: adding one that exists fails and leaves the file alone."""
    path = write_config(HAND_WRITTEN)
    with pytest.raises(ConfigError, match="already an account with the id 'work'") as caught:
        add_account(
            make_account({"id": "work", "email": "x@example.com", "host": "h"}),
            config_path(),
            default_vault=default_vault(),
        )
    assert caught.value.key == "accounts"
    assert path.read_text() == HAND_WRITTEN


def test_add_refuses_an_invalid_account_built_by_hand() -> None:
    """add_account checks the account too, even one built without make_account."""
    path = write_config(HAND_WRITTEN)
    with pytest.raises(ConfigError, match=r"accounts\[2\]\.id: 'Bad Id' isn't a valid account id"):
        add_account(
            dataclasses.replace(spare(), id="Bad Id"), config_path(), default_vault=default_vault()
        )
    assert path.read_text() == HAND_WRITTEN


def test_remove_unknown_account() -> None:
    """Removing an id that isn't there fails with a message naming it."""
    write_config(HAND_WRITTEN)
    with pytest.raises(ConfigError, match="no account with the id 'nope'"):
        remove_account(
            "nope", config_path(), lock_dir=data_dir() / LOCK_DIR, default_vault=default_vault()
        )


def test_invalid_file_is_never_edited() -> None:
    """An edit first checks the whole file, and refuses to change an invalid one."""
    path = write_config(ACCOUNT + "port = 0\n")
    with pytest.raises(ConfigError, match="accounts\\[0\\].port"):
        add_account(spare(), config_path(), default_vault=default_vault())
    assert path.read_text() == ACCOUNT + "port = 0\n"


def test_edit_that_would_change_more_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """If an edit would change anything besides the account, the file is left as it was."""
    path = write_config(HAND_WRITTEN)
    real_append = config_module._append_account

    def append_and_change_the_vault(document, fields) -> None:
        real_append(document, fields)
        document["vault"] = "/elsewhere"

    monkeypatch.setattr(config_module, "_append_account", append_and_change_the_vault)
    with pytest.raises(ConfigError, match="without changing other settings"):
        add_account(spare(), config_path(), default_vault=default_vault())
    assert path.read_text() == HAND_WRITTEN


def test_failed_write_leaves_the_file(monkeypatch: pytest.MonkeyPatch) -> None:
    """A write that fails is reported with the path, and the file is unchanged."""
    path = write_config(HAND_WRITTEN)

    def fail(*args: object, **kwargs: object) -> None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(config_module, "write_atomically", fail)
    with pytest.raises(ConfigError, match="can't be written: Permission denied"):
        remove_account(
            "work", config_path(), lock_dir=data_dir() / LOCK_DIR, default_vault=default_vault()
        )
    assert path.read_text() == HAND_WRITTEN


def test_the_look_is_saved_among_the_settings_keeping_the_comments() -> None:
    """A new setting goes after the file's other top-level ones, before its tables; one the
    file has changes in place, keeping its comment; nothing else changes (#30)."""
    path = write_config(HAND_WRITTEN)
    save_look({"theme": "light"}, config_path(), default_vault=default_vault())
    vault_line = 'vault = "~/MailArchive"  # on the internal disk\n'
    assert path.read_text() == HAND_WRITTEN.replace(vault_line, vault_line + 'theme = "light"\n')
    save_look({"glyphs": "ascii", "theme": "dark"}, config_path(), default_vault=default_vault())
    assert path.read_text() == HAND_WRITTEN.replace(
        vault_line, vault_line + 'theme = "dark"\nglyphs = "ascii"\n'
    )
    config = load_config(config_path(), default_vault=default_vault())
    assert (config.theme, config.glyphs) == ("dark", "ascii")
    assert [account.id for account in config.accounts] == ["personal", "work"]

    path.write_text(path.read_text().replace('theme = "dark"', 'theme = "dark"  # mine'))
    save_look({"theme": "light"}, config_path(), default_vault=default_vault())
    assert 'theme = "light"  # mine\n' in path.read_text()


def test_the_look_makes_a_private_file_when_there_is_none() -> None:
    """With no config file, saving the look makes one, mode 0600, that names the vault."""
    save_look({"glyphs": "nerd"}, config_path(), default_vault=default_vault())
    path = config_path()
    assert os.stat(path).st_mode & 0o777 == 0o600
    assert path.read_text().endswith('vault = "~/MailArchive"\nglyphs = "nerd"\n')


def test_the_look_starts_a_line_of_its_own_after_a_last_line_with_no_line_break() -> None:
    """A new setting after a last line that has no line break goes on the next line (#198)."""
    line = 'vault = "~/MailArchive"  # the last line, with no line break'
    path = write_config(line)
    save_look({"theme": "light"}, config_path(), default_vault=default_vault())
    assert path.read_text() == line + '\ntheme = "light"\n'


@pytest.mark.parametrize(
    ("settings", "key", "problem"),
    [
        ({"theme": "solarized"}, "theme", 'must be "dark" or "light", not \'solarized\''),
        ({"vault": "/elsewhere"}, "vault", "isn't a setting of the look"),
    ],
)
def test_the_look_refuses_what_it_doesnt_know(
    settings: dict[str, str], key: str, problem: str
) -> None:
    """Only the look's settings, and only their names, are saved; the file stays as it was."""
    path = write_config(HAND_WRITTEN)
    with pytest.raises(ConfigError) as caught:
        save_look(settings, config_path(), default_vault=default_vault())
    assert caught.value.key == key
    assert problem in caught.value.problem
    assert path.read_text() == HAND_WRITTEN


def test_the_look_isnt_saved_in_a_file_that_isnt_valid() -> None:
    """A file with a mistake isn't edited, as for the account commands."""
    path = write_config('vault = "Mail"\n')
    with pytest.raises(ConfigError, match="must be an absolute path"):
        save_look({"theme": "light"}, config_path(), default_vault=default_vault())
    assert path.read_text() == 'vault = "Mail"\n'


def test_edit_keeps_the_mode_and_the_symlink(tmp_path: Path) -> None:
    """A symlinked config stays a symlink, and its target keeps its mode."""
    target = tmp_path / "dotfiles" / "config.toml"
    target.parent.mkdir()
    target.write_text(HAND_WRITTEN)
    target.chmod(0o640)
    link = config_path()
    link.parent.mkdir(parents=True)
    link.symlink_to(target)
    add_account(spare(), config_path(), default_vault=default_vault())
    assert link.is_symlink()
    assert os.stat(target).st_mode & 0o777 == 0o640
    assert "spare" in [
        account.id for account in load_config(config_path(), default_vault=default_vault()).accounts
    ]


# Line endings: the files are read back as bytes, since reading text would hide them.


def test_the_look_keeps_a_crlf_files_line_endings() -> None:
    """In a file whose lines end in CRLF, a new setting's line, after the last setting, ends in
    CRLF too, and one the file has keeps its comment and its line ending (#216)."""
    vault_line = 'vault = "~/MailArchive"  # on the internal disk\n'
    with_theme = HAND_WRITTEN.replace(vault_line, vault_line + 'theme = "dark"  # mine\n')
    path = write_config(crlf(with_theme))
    save_look({"glyphs": "ascii", "theme": "light"}, config_path(), default_vault=default_vault())
    saved = 'theme = "light"  # mine\nglyphs = "ascii"\n'
    assert path.read_bytes() == crlf(HAND_WRITTEN.replace(vault_line, vault_line + saved)).encode()


@pytest.mark.parametrize(
    ("text", "saved"),
    [
        # No top-level setting: before the first table, after the comment line above it.
        (
            "# My mail.\n\n# Personal mail first.\n" + ACCOUNT,
            '# My mail.\n\n# Personal mail first.\ntheme = "light"\n' + ACCOUNT,
        ),
        # No top-level setting and a table first: tomlkit puts a blank line between them.
        ('[keys]\narchive = "e"\n', 'theme = "light"\n\n[keys]\narchive = "e"\n'),
        # A last line with no line break gets one before the new setting.
        (
            '# My mail.\nvault = "~/MailArchive"',
            '# My mail.\nvault = "~/MailArchive"\ntheme = "light"\n',
        ),
    ],
)
def test_the_look_ends_its_lines_as_a_crlf_files_lines_end(text: str, saved: str) -> None:
    """In a file whose lines end in CRLF, a new setting's line ends in CRLF, as does each line
    break added with it, and every other line is as it was (#216)."""
    path = write_config(crlf(text))
    save_look({"theme": "light"}, config_path(), default_vault=default_vault())
    assert path.read_bytes() == crlf(saved).encode()


@pytest.mark.parametrize(
    ("text", "added"),
    [
        # After the last account and the comment line that hugs it, before the blank line.
        (
            HAND_WRITTEN,
            HAND_WRITTEN.replace(
                "# The work server is slow.\n\n",
                "# The work server is slow.\n\n" + SPARE_TABLE + "\n",
            ),
        ),
        # The first account, after the blank line tomlkit adds before it.
        ('vault = "~/MailArchive"\n', 'vault = "~/MailArchive"\n\n' + SPARE_TABLE),
        # The first account, after a last line with no line break.
        ('# top\nvault = "~/MailArchive"', '# top\nvault = "~/MailArchive"\n\n' + SPARE_TABLE),
    ],
)
def test_add_ends_the_accounts_lines_as_a_crlf_files_lines_end(text: str, added: str) -> None:
    """In a file whose lines end in CRLF, the account's lines end in CRLF, as does each line
    break added with them, and no other line changes (#216)."""
    path = write_config(crlf(text))
    add_account(spare(), config_path(), default_vault=default_vault())
    assert path.read_bytes() == crlf(added).encode()


# HAND_WRITTEN up to the last account's last key, with no line break after it.
WORK_ENDS = HAND_WRITTEN[: HAND_WRITTEN.index("\n# The work server is slow.")]


@pytest.mark.parametrize(
    ("text", "added"),
    [
        (WORK_ENDS, WORK_ENDS + "\n\n" + SPARE_TABLE),
        # A comment that hugs the account's keys stays with them.
        (
            WORK_ENDS + "\n# The work server is slow.",
            WORK_ENDS + "\n# The work server is slow.\n\n" + SPARE_TABLE,
        ),
        # One after a blank line introduces what follows, so it goes after the new account.
        (
            WORK_ENDS + "\n\n# More to come.",
            WORK_ENDS + "\n\n" + SPARE_TABLE + "\n# More to come.\n",
        ),
    ],
    ids=["key", "comment", "comment-after-a-blank-line"],
)
@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["LF", "CRLF"])
def test_add_leaves_a_blank_line_after_a_last_line_with_no_line_break(
    newline: str, text: str, added: str
) -> None:
    """After a last line with no line break, the last account's key or a comment after it,
    account add leaves one blank line before the new account, and gives the text it gives on
    that file with a line break at its end; in a file whose lines end in CRLF, every new line
    ends in CRLF (#288)."""
    path = write_config(text.replace("\n", newline))
    add_account(spare(), config_path(), default_vault=default_vault())
    assert path.read_bytes() == added.replace("\n", newline).encode()
    write_config((text + "\n").replace("\n", newline))
    add_account(spare(), config_path(), default_vault=default_vault())
    assert path.read_bytes() == added.replace("\n", newline).encode()


@pytest.mark.parametrize(
    ("text", "saved"),
    [
        (
            '# top\r\nvault = "~/MailArchive"\n',
            '# top\r\nvault = "~/MailArchive"\ntheme = "light"\r\n',
        ),
        (
            '# top\nvault = "~/MailArchive"\r\n',
            '# top\nvault = "~/MailArchive"\r\ntheme = "light"\n',
        ),
    ],
)
def test_a_new_line_ends_as_the_first_line_does_in_a_file_whose_lines_end_both_ways(
    text: str, saved: str
) -> None:
    """In a file whose lines end both ways, a new line ends as the file's first line does, and
    the file's own lines keep their endings (#216)."""
    path = write_config(text)
    save_look({"theme": "light"}, config_path(), default_vault=default_vault())
    assert path.read_bytes() == saved.encode()


def test_a_multi_line_strings_line_breaks_stay_as_they_are() -> None:
    """A multi-line string's line breaks are the file's own, so they stay as they are, LF ones
    in a file whose lines end in CRLF too, even with the new account right after them (#216)."""
    text = crlf('vault = "~/MailArchive"\n\n' + ACCOUNT) + 'name = """\nHome\nmail"""\r\n'
    path = write_config(text)
    add_account(spare(), config_path(), default_vault=default_vault())
    assert path.read_bytes() == (text + "\r\n" + crlf(SPARE_TABLE)).encode()


# Field helpers


def test_check_account_field() -> None:
    """One field at a time, as the prompts check them."""
    assert check_account_field("port", 993) == 993
    with pytest.raises(FieldError) as caught:
        check_account_field("id", "My Mail")
    assert caught.value.field == "id"
    assert "isn't a valid account id" in caught.value.problem


def test_make_account_rejects_unknown_fields() -> None:
    """A misspelled field is an error, not a setting silently ignored."""
    with pytest.raises(FieldError, match="unknown key") as caught:
        make_account({"id": "a", "email": "a@example.com", "host": "h", "prot": 993})
    assert caught.value.field == "prot"


def test_colors() -> None:
    """New accounts get a color nobody uses yet; others get a stable one from their id."""
    assert color_for("personal") == color_for("personal")
    assert color_for("personal") in COLORS
    first = make_account({"id": "a", "email": "a@example.com", "host": "h", "color": COLORS[0]})
    assert unused_color([]) == COLORS[0]
    assert unused_color([first]) == COLORS[1]
    everyone = [
        make_account({"id": f"a{n}", "email": "a@example.com", "host": "h", "color": color})
        for n, color in enumerate(COLORS)
    ]
    assert unused_color(everyone) in COLORS
