"""Tests for the command-line entry point and the account commands."""

import dataclasses
import io
import shlex
import sys
from importlib.metadata import version
from pathlib import Path

import pytest

from mail_archive import __version__
from mail_archive import config as config_module
from mail_archive.cli import main
from mail_archive.config import (
    Account,
    config_path,
    data_dir,
    default_vault,
    load_config,
    make_account,
)
from mail_archive.core.logs import LOG_FILE
from mail_archive.credentials import CredentialError, get_password
from tests.conftest import MemoryKeyring
from tests.test_config import HAND_WRITTEN, write_config

SECRET = "app-" + "pass-" + "1234"


class Terminal(io.StringIO):
    """A stand-in for stdin when it is a terminal."""

    def isatty(self) -> bool:
        """Claim to be a terminal."""
        return True


@pytest.fixture(autouse=True)
def no_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run commands as a script would, even under ``pytest -s`` in a terminal."""
    monkeypatch.setattr("sys.stdin", io.StringIO())


@pytest.fixture
def typed_password(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Answer the hidden password prompt with SECRET, recording each prompt."""
    prompts: list[str] = []

    def getpass(prompt: str = "") -> str:
        prompts.append(prompt)
        return SECRET

    monkeypatch.setattr("getpass.getpass", getpass)
    return prompts


def answer_prompts(monkeypatch: pytest.MonkeyPatch, *answers: str) -> list[str]:
    """Make stdin a terminal and answer its prompts in order, recording them."""
    replies = iter(answers)
    prompts: list[str] = []

    def fake_input(prompt: str = "") -> str:
        prompts.append(prompt)
        return next(replies)

    monkeypatch.setattr("sys.stdin", Terminal())
    monkeypatch.setattr("builtins.input", fake_input)
    return prompts


GMAIL = ["--preset", "gmail", "--id", "personal", "--email", "jade@example.com"]


def add_gmail(*extra: str) -> int:
    """Run account add for a Gmail account with options only, as a script would."""
    return main(["account", "add", *GMAIL, *extra])


def test_version_prints_name_and_version(capsys: pytest.CaptureFixture[str]) -> None:
    """``--version`` prints the program name and version, then exits cleanly."""
    with pytest.raises(SystemExit) as exit_info:
        main(["--version"])
    assert exit_info.value.code == 0
    assert capsys.readouterr().out.strip() == f"mail-archive {__version__}"


def test_version_matches_package_metadata() -> None:
    """``__version__`` and the version in pyproject.toml never drift apart."""
    assert __version__ == version("mail-archive")


def test_no_command_opens_the_tui(monkeypatch: pytest.MonkeyPatch) -> None:
    """``mail-archive`` on its own still opens the TUI, with logging set up first."""
    opened: list[object] = []
    monkeypatch.setattr("mail_archive.tui.app.MailArchiveApp.run", lambda app: opened.append(app))
    assert main([]) == 0
    assert len(opened) == 1
    assert (data_dir() / "logs").is_dir()


def test_a_tui_an_error_stopped_exits_with_its_return_code(monkeypatch: pytest.MonkeyPatch) -> None:
    """A TUI that an unhandled error stopped, which Textual gives return code 1, fails the run
    rather than exiting 0 (#86's known limit)."""

    def crash(app: object) -> None:
        app._return_code = 1  # type: ignore[attr-defined]  # As Textual's _handle_exception does.

    monkeypatch.setattr("mail_archive.tui.app.MailArchiveApp.run", crash)
    assert main([]) == 1


def test_without_a_terminal_no_tui_opens_and_nothing_is_made(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """On your own mail too, a standard input that isn't a terminal opens no TUI, and the run
    makes nothing, its logs included: it says why, and exits with 2 (#137). The demo's real
    runs, in tests/test_cli_demo.py, have each standard input for real."""
    opened: list[object] = []
    monkeypatch.setattr("mail_archive.tui.app.MailArchiveApp.run", lambda app: opened.append(app))
    monkeypatch.setattr("mail_archive.cli._reads_a_terminal", lambda: False)
    assert main([]) == 2
    error = "mail-archive: error: the TUI needs a terminal to read keys from"
    assert capsys.readouterr().err.startswith(error)
    assert opened == []
    assert not data_dir().exists()


def test_add_list_remove_with_a_preset(
    typed_password: list[str], memory_keyring: MemoryKeyring, capsys: pytest.CaptureFixture[str]
) -> None:
    """add writes the account and keeps the password in the keychain; remove deletes both."""
    assert add_gmail() == 0
    assert typed_password == ["Password for jade@example.com: "]
    out = capsys.readouterr().out
    assert "Gmail needs an app password" in out
    assert f"Added account 'personal' (jade@example.com) to {config_path()}." in out
    (account,) = load_config(config_path(), default_vault=default_vault()).accounts
    assert account == Account(
        id="personal",
        name="Gmail",
        email="jade@example.com",
        color="#e5739a",
        host="imap.gmail.com",
        port=993,
        tls="implicit",
        username="jade@example.com",
    )
    assert memory_keyring.passwords == {("mail-archive", "personal"): SECRET}
    assert SECRET not in config_path().read_text()

    assert main(["account", "list"]) == 0
    listing = capsys.readouterr().out
    assert listing.splitlines() == [
        "ID        NAME   EMAIL             SERVER              TLS       PASSWORD",
        "personal  Gmail  jade@example.com  imap.gmail.com:993  implicit  keychain",
    ]

    archived = (
        Path.home() / "MailArchive" / "Maildir" / "personal" / "INBOX" / "cur" / "1-1:2,S.eml"
    )
    archived.parent.mkdir(parents=True)
    archived.write_bytes(b"Subject: kept\r\n\r\nstill here\r\n")
    assert main(["account", "remove", "personal"]) == 0
    out = capsys.readouterr().out
    assert "Removed account 'personal'" in out
    assert "Deleted its password from the keychain." in out
    assert load_config(config_path(), default_vault=default_vault()).accounts == ()
    assert memory_keyring.passwords == {}
    assert archived.read_bytes() == b"Subject: kept\r\n\r\nstill here\r\n"


@pytest.mark.usefixtures("typed_password")
def test_add_and_remove_keep_hand_written_comments() -> None:
    """Comments in config.toml survive account add and account remove."""
    path = write_config(HAND_WRITTEN)
    assert add_gmail("--id", "spare") == 0
    text = path.read_text()
    for line in HAND_WRITTEN.splitlines():
        assert line in text
    assert main(["account", "remove", "spare"]) == 0
    assert path.read_text() == HAND_WRITTEN


def test_add_with_password_cmd(
    monkeypatch: pytest.MonkeyPatch,
    memory_keyring: MemoryKeyring,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """With --password-cmd nothing is asked or stored; list shows the source, not the command."""
    monkeypatch.setattr("getpass.getpass", lambda prompt="": pytest.fail("asked for a password"))
    command = "security find-generic-password -s mail-archive-test -w"
    assert add_gmail("--password-cmd", command) == 0
    assert (
        load_config(config_path(), default_vault=default_vault()).accounts[0].password_cmd
        == command
    )
    assert memory_keyring.passwords == {}
    capsys.readouterr()
    assert main(["account", "list"]) == 0
    listing = capsys.readouterr().out
    assert listing.splitlines()[1].endswith("password_cmd")
    assert "security" not in listing
    assert main(["account", "remove", "personal"]) == 0
    assert "keychain" not in capsys.readouterr().out


def test_interactive_add_asks_for_each_field(
    monkeypatch: pytest.MonkeyPatch, typed_password: list[str], memory_keyring: MemoryKeyring
) -> None:
    """In a terminal, every field is asked for, with defaults, and bad answers are asked again."""
    prompts = answer_prompts(
        monkeypatch,
        "",  # Provider: custom
        "jade@work.example",
        "Work Mail",  # not a valid id
        "work",
        "",  # Name: the id
        "no",  # Look up the server: no (#34; tests/test_autodetect.py says yes)
        "mail.work.example",
        "starttls",
        "",  # Port: 143, for STARTTLS
        "me",
        "",  # Color: the first unused
        "",  # Password command: none, so the keychain
    )
    assert main(["account", "add"]) == 0
    assert prompts == [
        "Provider (gmail, icloud, fastmail, yahoo, forward-email, custom) [custom]: ",
        "Email address: ",
        "Account id (permanent): ",
        "Account id (permanent): ",
        "Name [work]: ",
        "Look up work.example's server? It asks the Mozilla ISPDB, autoconfig.work.example "
        "and DNS (yes, no) [yes]: ",
        "IMAP server: ",
        "TLS: implicit or starttls [implicit]: ",
        "Port [143]: ",
        "Username [jade@work.example]: ",
        "Color [#e5739a]: ",
        "Password command (leave empty to keep the password in the keychain): ",
    ]
    assert load_config(config_path(), default_vault=default_vault()).accounts == (
        make_account(
            {
                "id": "work",
                "name": "work",
                "email": "jade@work.example",
                "color": "#e5739a",
                "host": "mail.work.example",
                "port": 143,
                "tls": "starttls",
                "username": "me",
            }
        ),
    )
    assert memory_keyring.passwords == {("mail-archive", "work"): SECRET}


@pytest.mark.usefixtures("typed_password")
def test_interactive_icloud_login_is_the_local_part(monkeypatch: pytest.MonkeyPatch) -> None:
    """iCloud's login is the name before the @, and a taken id is asked for again."""
    write_config('[[accounts]]\nid = "me"\nemail = "x@example.com"\nhost = "h"\n')
    prompts = answer_prompts(monkeypatch, "jade@icloud.com", "me", "icloud", "", "", "", "")
    assert main(["account", "add", "--preset", "icloud"]) == 0
    assert "Username [jade]: " in prompts
    account = load_config(config_path(), default_vault=default_vault()).accounts[1]
    assert (account.id, account.host, account.username) == ("icloud", "imap.mail.me.com", "jade")


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--preset", "gmail", "--id", "a"], "--email is needed when not run in a terminal"),
        (["--preset", "gmail", "--email", "a@example.com"], "--id is needed"),
        (["--id", "a", "--email", "a@example.com"], "--host is needed"),
        (
            ["--preset", "gmail", "--id", "a", "--email", "a@b.example", "--port", "0"],
            "--port: must be from 1",
        ),
        (["--preset", "gmail", "--id", "A", "--email", "a@b.example"], "--id: 'A' isn't a valid"),
    ],
)
def test_usage_errors(
    args: list[str], message: str, typed_password: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    """Without a terminal, missing or invalid options fail with status 2, before the password."""
    assert main(["account", "add", *args]) == 2
    assert message in capsys.readouterr().err
    assert typed_password == []
    assert not config_path().exists()


def test_add_refuses_a_taken_id(
    typed_password: list[str], memory_keyring: MemoryKeyring, capsys: pytest.CaptureFixture[str]
) -> None:
    """A second account with the same id fails before asking for its password."""
    assert add_gmail() == 0
    assert add_gmail("--email", "other@example.com") == 1
    assert "there's already an account with the id 'personal'" in capsys.readouterr().err
    assert len(typed_password) == 1
    assert memory_keyring.passwords == {("mail-archive", "personal"): SECRET}


def test_failed_config_write_takes_the_password_back(
    monkeypatch: pytest.MonkeyPatch,
    typed_password: list[str],
    memory_keyring: MemoryKeyring,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """If the config can't be written, the password just stored is deleted again."""

    def fail(*args: object, **kwargs: object) -> None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(config_module, "write_atomically", fail)
    assert add_gmail() == 1
    assert "can't be written: Permission denied" in capsys.readouterr().err
    assert memory_keyring.passwords == {}


def test_empty_password_saves_nothing(
    monkeypatch: pytest.MonkeyPatch, memory_keyring: MemoryKeyring
) -> None:
    """Pressing Enter at the password prompt cancels the add."""
    monkeypatch.setattr("getpass.getpass", lambda prompt="": "")
    assert add_gmail() == 1
    assert memory_keyring.passwords == {}
    assert not config_path().exists()


def test_invalid_config_fails_with_file_key_and_problem(capsys: pytest.CaptureFixture[str]) -> None:
    """A broken config stops a command with a message naming the file, the key and the problem."""
    path = write_config('[[accounts]]\nid = "a"\nemail = "a@example.com"\nhost = "h"\nport = 0\n')
    assert main(["account", "list"]) == 1
    assert capsys.readouterr().err == (
        f"mail-archive: error: {path}: accounts[0].port: must be from 1 to 65535, not 0\n"
    )


def test_list_without_accounts(capsys: pytest.CaptureFixture[str]) -> None:
    """With no accounts, list says how to add one."""
    assert main(["account", "list"]) == 0
    assert capsys.readouterr().out == "No accounts yet. Add one with: mail-archive account add\n"


def test_remove_unknown_account(capsys: pytest.CaptureFixture[str]) -> None:
    """Removing an id that doesn't exist is an error."""
    assert main(["account", "remove", "nope"]) == 1
    assert "there's no account with the id 'nope'" in capsys.readouterr().err


def test_permissive_config_warns_on_stderr(capsys: pytest.CaptureFixture[str]) -> None:
    """Commands print the warning about a config other users can read."""
    write_config(HAND_WRITTEN, mode=0o644)
    assert main(["account", "list"]) == 0
    assert "mail-archive: warning: other users can read" in capsys.readouterr().err


def test_credentials_never_reach_the_log_even_when_verbose(
    typed_password: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """At DEBUG, the log shows the work but never a password or a password_cmd's output."""
    monkeypatch.setenv("MAIL_ARCHIVE_TEST_SECRET", SECRET)
    python = shlex.quote(sys.executable)
    prints = shlex.quote("import os; print(os.environ['MAIL_ARCHIVE_TEST_SECRET'])")
    fails = shlex.quote(
        "import os, sys; print(os.environ['MAIL_ARCHIVE_TEST_SECRET']); sys.exit(1)"
    )
    work = ["--id", "work", "--email", "me@work.example", "--host", "imap.work.example"]

    assert main(["--verbose", "account", "add", *GMAIL]) == 0
    assert (
        main(["--verbose", "account", "add", *work, "--password-cmd", f"{python} -c {prints}"]) == 0
    )
    assert main(["--verbose", "account", "list"]) == 0
    personal, work_account = load_config(config_path(), default_vault=default_vault()).accounts
    assert get_password(personal) == get_password(work_account) == SECRET
    with pytest.raises(CredentialError, match="exited with status 1"):
        get_password(dataclasses.replace(work_account, password_cmd=f"{python} -c {fails}"))
    assert main(["--verbose", "account", "remove", "personal"]) == 0

    text = (data_dir() / "logs" / LOG_FILE).read_text()
    assert "DEBUG mail_archive.credentials: running the password_cmd for account 'work'" in text
    assert "INFO mail_archive.config: added account personal (jade@example.com)" in text
    assert SECRET not in text
