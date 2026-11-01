"""Tests for passwords: the in-memory keychain, and password_cmd run without a shell."""

import logging
import shlex
import sys
import time
import traceback
from pathlib import Path

import keyring
import keyring.errors
import pytest

from mail_archive import credentials
from mail_archive.config import Account, make_account
from mail_archive.credentials import (
    SERVICE,
    CredentialError,
    delete_password,
    get_password,
    run_password_cmd,
    store_password,
)
from tests.conftest import MemoryKeyring

SECRET = "hunter2-" + "s3cret"  # Built here, so no source line that raises contains it.

# The commands read the secret from the environment, so it is in their output but never in the
# command line, which the config file holds anyway.
PRELUDE = "import os, sys; secret = os.environ['MAIL_ARCHIVE_TEST_SECRET']; "


@pytest.fixture
def secret_in_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hand SECRET to the commands through their environment."""
    monkeypatch.setenv("MAIL_ARCHIVE_TEST_SECRET", SECRET)


def python_command(code: str) -> str:
    """A password_cmd that runs a snippet of Python."""
    return f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}"


def account(password_cmd: str | None = None) -> Account:
    """An account whose password is in the keychain, or comes from password_cmd."""
    fields = {"id": "personal", "email": "jade@example.com", "host": "imap.example.com"}
    return make_account(fields | ({"password_cmd": password_cmd} if password_cmd else {}))


def assert_secret_never_escapes(error: BaseException, *secrets: str) -> None:
    """Check the error's message, arguments, chain, traceback and frame locals for secrets.

    Textual's crash report prints every frame's locals, so they count too.
    """
    assert error.__cause__ is None
    assert error.__context__ is None
    shown = repr(error) + repr(error.args) + "".join(traceback.format_exception(error))
    frame = error.__traceback__
    while frame is not None:
        if frame.tb_frame.f_code.co_filename == credentials.__file__:
            shown += repr(dict(frame.tb_frame.f_locals))
        frame = frame.tb_next
    for secret in secrets:
        assert secret not in shown


# The keychain


def test_keychain_round_trip(memory_keyring: MemoryKeyring) -> None:
    """Passwords are stored under service mail-archive, with the account id as the user."""
    store_password("personal", SECRET)
    assert memory_keyring.passwords == {(SERVICE, "personal"): SECRET}
    assert SERVICE == "mail-archive"
    assert get_password(account()) == SECRET
    assert delete_password("personal") is True
    assert memory_keyring.passwords == {}
    assert delete_password("personal") is False


def test_missing_keychain_password_names_the_account() -> None:
    """An account without a stored password fails with a message naming it."""
    with pytest.raises(CredentialError, match="no password for account 'personal'"):
        get_password(account())


class LockedKeyring(MemoryKeyring):
    """A keychain that refuses everything, as a locked one does."""

    def get_password(self, service: str, username: str) -> str | None:
        """Refuse."""
        raise keyring.errors.KeyringLocked("the keychain is locked")

    def set_password(self, service: str, username: str, password: str) -> None:
        """Refuse."""
        raise keyring.errors.PasswordSetError("the keychain is locked")

    def delete_password(self, service: str, username: str) -> None:
        """Refuse."""
        raise keyring.errors.KeyringLocked("the keychain is locked")


def test_keychain_failures_become_credential_errors() -> None:
    """Keychain errors arrive as CredentialError, and a failed save keeps the password hidden."""
    keyring.set_keyring(LockedKeyring())
    with pytest.raises(
        CredentialError, match="couldn't save the password for 'personal'"
    ) as caught:
        store_password("personal", SECRET)
    assert_secret_never_escapes(caught.value, SECRET)
    with pytest.raises(CredentialError, match="couldn't read the password"):
        get_password(account())
    with pytest.raises(CredentialError, match="couldn't delete the password"):
        delete_password("personal")


# password_cmd


def test_password_cmd_like_security_works(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A command with arguments, found on PATH, gives its output, less its line ending, as the
    password.

    The stand-in for macOS's ``security`` only answers for this exact command line, so the test
    also proves the words reach it unchanged. The real keychain is never touched.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "security"
    fake.write_text(
        "#!/bin/sh\n"
        'if [ "$*" = "find-generic-password -s mail-archive-test -w" ]; then\n'
        "  printf 'app-password-1234\\n'\n"
        "  exit 0\n"
        "fi\n"
        "exit 44\n"
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{Path(sys.executable).parent}:/usr/bin:/bin")
    command = "security find-generic-password -s mail-archive-test -w"
    assert run_password_cmd(command, account_id="personal") == "app-password-1234"
    assert get_password(account(command)) == "app-password-1234"


def test_password_cmd_wins_over_the_keychain() -> None:
    """An account with a password_cmd never reads the keychain."""
    store_password("personal", "stale keychain password")
    assert get_password(account(python_command("print('from-the-command')"))) == "from-the-command"


def test_password_cmd_runs_without_a_shell(tmp_path: Path) -> None:
    """Variables, separators, pipes and backticks reach the program as plain words."""
    marker = tmp_path / "shell-ran"
    words = ["$HOME", ";", f"touch {marker}", "|", "`id`"]
    command = python_command("import sys; print(' '.join(sys.argv[1:]))") + " " + shlex.join(words)
    assert run_password_cmd(command, account_id="personal") == " ".join(words)
    assert not marker.exists()


def test_password_cmd_times_out() -> None:
    """A command that hangs is stopped after the timeout."""
    started = time.monotonic()
    with pytest.raises(CredentialError, match="timed out after 0.5 seconds"):
        run_password_cmd(python_command("import time; time.sleep(30)"), account_id="a", timeout=0.5)
    assert time.monotonic() - started < 10


@pytest.mark.usefixtures("secret_in_environment")
def test_failing_password_cmd_never_shows_its_output(caplog: pytest.LogCaptureFixture) -> None:
    """Neither output of a failing command appears in the error, its traceback, or the logs."""
    printing = "print(secret); print(secret, file=sys.stderr); sys.exit(3)"
    command = python_command(PRELUDE + printing)
    caplog.set_level(logging.DEBUG)
    with pytest.raises(CredentialError) as caught:
        get_password(account(command))
    error = caught.value
    assert str(error).startswith("password_cmd for account 'personal' exited with status 3.")
    assert_secret_never_escapes(error, SECRET)
    assert SECRET not in caplog.text
    assert "password_cmd for account 'personal' exited with status 3" in caplog.text


@pytest.mark.usefixtures("secret_in_environment")
def test_timed_out_password_cmd_never_shows_partial_output() -> None:
    """Output printed before a timeout stays hidden too."""
    command = python_command(PRELUDE + "import time; print(secret, flush=True); time.sleep(30)")
    with pytest.raises(CredentialError, match="timed out") as caught:
        run_password_cmd(command, account_id="a", timeout=1)
    assert_secret_never_escapes(caught.value, SECRET)


@pytest.mark.usefixtures("secret_in_environment")
@pytest.mark.parametrize(
    ("code", "problem"),
    [
        ("print('   ')", "printed nothing"),
        ("print(secret); print('user: jade')", "printed more than one line"),
        # Only one line ending comes off, and a lone CR isn't one.
        ("print(secret); print()", "printed more than one line"),
        ("sys.stdout.buffer.write((secret + '\\r').encode())", "printed more than one line"),
        ("sys.stdout.buffer.write(b'\\xff\\xfe' + secret.encode())", "isn't UTF-8 text"),
        (
            "import signal; print(secret, flush=True); os.kill(os.getpid(), signal.SIGTERM)",
            "signal 15",
        ),
    ],
)
def test_unusable_output_is_an_error(code: str, problem: str) -> None:
    """Output that can't be a password is refused, without being quoted."""
    with pytest.raises(CredentialError, match=problem) as caught:
        run_password_cmd(python_command(PRELUDE + code), account_id="a")
    assert_secret_never_escapes(caught.value, SECRET)


#: White space that can end a password, by name. Built from code points, since an editor shows
#: most of them as a plain space, or not at all.
WHITE_SPACE = {
    "space": " ",
    "U+00A0": chr(0xA0),  # NO-BREAK SPACE, which Option-Space types on a Mac
    "U+3000": chr(0x3000),  # IDEOGRAPHIC SPACE
    "U+2003": chr(0x2003),  # EM SPACE
    "U+0085": chr(0x85),  # NEXT LINE
}


@pytest.mark.usefixtures("secret_in_environment")
@pytest.mark.parametrize("ending", ["\n", "\r\n", ""], ids=["LF", "CRLF", "no line ending"])
@pytest.mark.parametrize("space", WHITE_SPACE.values(), ids=WHITE_SPACE.keys())
def test_white_space_at_the_ends_is_part_of_the_password(space: str, ending: str) -> None:
    """One LF or CRLF comes off the end, and nothing else does: white space at either end is
    part of the password, which would fail without it."""
    write = f"sys.stdout.buffer.write(({space!r} + secret + {space!r} + {ending!r}).encode())"
    password = run_password_cmd(python_command(PRELUDE + write), account_id="a")
    assert password == space + SECRET + space


@pytest.mark.parametrize(
    "output",
    ["", "\n", "\r\n", "\n\n", " \t \n", chr(0xA0) + "\r\n", chr(0x3000) + chr(0x2003) + chr(0x85)],
    ids=["empty", "LF", "CRLF", "two LFs", "spaces and a tab", "U+00A0", "U+3000, U+2003, U+0085"],
)
def test_output_of_only_white_space_prints_nothing(output: str) -> None:
    """Output that is empty, or only white space once one line ending comes off, still fails,
    saying the command printed nothing."""
    write = f"import sys; sys.stdout.buffer.write({output.encode()!r})"
    with pytest.raises(CredentialError, match="printed nothing"):
        run_password_cmd(python_command(write), account_id="a")


def test_missing_program() -> None:
    """A command that isn't installed is named in the error."""
    with pytest.raises(CredentialError, match="couldn't run 'no-such-program-here'"):
        run_password_cmd("no-such-program-here --flag", account_id="a")


@pytest.mark.parametrize(
    ("command", "problem"),
    [("pass show 'mail", "can't be split"), ("''", "doesn't name a command")],
)
def test_command_that_cannot_be_run(command: str, problem: str) -> None:
    """A command line that can't be split into a program and arguments is refused."""
    with pytest.raises(CredentialError, match=problem):
        run_password_cmd(command, account_id="a")
