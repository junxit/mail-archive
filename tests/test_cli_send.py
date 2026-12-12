"""``mail-archive send``, ``outbox`` and ``smtp password`` (#18). The SMTP server is a fake, and
the account's a fake IMAP server, so nothing is sent; no mail here is real."""

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import keyring
import pytest

from mail_archive import cli
from mail_archive.cli import main
from mail_archive.config import (
    ConfigError,
    add_account,
    config_path,
    data_dir,
    default_vault,
    load_config,
    make_account,
)
from mail_archive.core.send import Failure, SendError
from mail_archive.core.vault import retired_accounts
from mail_archive.credentials import SERVICE
from mail_archive.demo import MIN_SIZE
from mail_archive.demo.fake_server import FakeImapServer
from tests.core.test_outbox import FakeSmtp
from tests.test_config import write_config

ROOT = Path(__file__).parents[1]

CONFIG = """\
undo_send_seconds = {undo}

[[accounts]]
id = "work"
email = "jade@work.example"
host = "mail.work.example"

[[smtp_servers]]
name = "work"
host = "smtp.work.example"
username = "jade@work.example"
password_cmd = "printf 'the SMTP password'"

[[identities]]
email = "jade@work.example"
name = "Jade"
account = "work"
smtp_server = "work"
"""

MESSAGE = (
    b"From: Jade <jade@work.example>\n"
    b"To: ines@example.com\n"
    b"Bcc: secret@example.com\n"
    b"Subject: Lunch\n"
    b"\n"
    b"Friday?\n"
)


@pytest.fixture
def eml(tmp_path: Path) -> Path:
    """The message to send, as an .eml file."""
    path = tmp_path / "lunch.eml"
    path.write_bytes(MESSAGE)
    return path


@pytest.fixture
def smtp(monkeypatch: pytest.MonkeyPatch) -> FakeSmtp:
    """The SMTP server a real run would connect to, faked: it records what it takes."""
    fake = FakeSmtp()
    passwords: list[str] = []

    def connect(server: object, *, password: str, timeout: float) -> FakeSmtp:
        passwords.append(password)
        return fake(timeout=timeout)

    monkeypatch.setattr(cli, "connect_smtp", connect)
    fake.passwords = passwords
    return fake


@pytest.fixture
def imap(monkeypatch: pytest.MonkeyPatch) -> FakeImapServer:
    """The work account's server, with a Sent folder, and its password in the keychain."""
    server = FakeImapServer()
    server.add_folder("Sent", special_use="\\Sent")
    keyring.set_password(SERVICE, "work", "the IMAP password")
    monkeypatch.setattr(
        cli, "open_writable_session", lambda account, *, password: server.connect_writable()
    )
    return server


@pytest.fixture
def no_waiting(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The CLI's waits, taken at once and noted."""
    waits: list[float] = []
    monkeypatch.setattr(cli, "sleep", waits.append)
    return waits


def sent_folder(server: FakeImapServer) -> list[bytes]:
    with server.connect() as session:
        session.examine("Sent")
        return [each.data for each in session.fetch_messages(session.search_all_uids())]


def outbox_files() -> list[Path]:
    vault = load_config(config_path(), default_vault=default_vault()).vault
    return sorted((vault / "Local" / "work" / "Outbox" / "cur").iterdir())


def test_send_stages_sends_and_files_the_message(
    eml: Path,
    smtp: FakeSmtp,
    imap: FakeImapServer,
    no_waiting: list[float],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """After the undo window, the server gets it without Bcc, the Sent folder and the vault
    keep it whole, and nothing waits in the outbox."""
    write_config(CONFIG.format(undo=2))
    assert main(["send", str(eml)]) == 0
    out, err = capsys.readouterr()
    assert "Staged message 1 in the outbox" in out
    assert 'from jade@work.example to 2 recipients, "Lunch"' in out
    assert "It had no Message-ID or Date: the staged copy has them now." in out
    assert "Sending in 2 s; Ctrl-C cancels it." in err
    assert "Sent message 1: the server said '250 2.0.0 queued'." in out
    assert "Added it to Sent on work" in out
    assert no_waiting == [1, 1]
    [(envelope, data)] = smtp.sent
    assert envelope.recipients == ("ines@example.com", "secret@example.com")
    assert b"secret@example.com" not in data
    assert smtp.passwords == ["the SMTP password"]
    [file] = outbox_files()
    assert file.name.endswith(":2,S.eml")
    assert sent_folder(imap) == [file.read_bytes()]
    assert b"Bcc: secret@example.com\r\n" in file.read_bytes()
    assert main(["outbox", "list"]) == 0
    assert capsys.readouterr().out == "Nothing waits in the outbox.\n"
    assert main(["outbox", "list", "--all"]) == 0
    assert "sent and filed" in capsys.readouterr().out
    assert not list((data_dir() / "locks").glob("outbox-*.lock"))


def test_ctrl_c_in_the_undo_window_cancels_and_leaves_it_to_retry(
    eml: Path,
    smtp: FakeSmtp,
    imap: FakeImapServer,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Cancelled, nothing is sent and the message waits; retry sends it, once."""
    write_config(CONFIG.format(undo=15))

    def interrupt(seconds: float) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "sleep", interrupt)
    assert main(["send", str(eml)]) == 130
    assert "Cancelled: message 1 wasn't sent, and waits in the outbox." in capsys.readouterr().err
    assert smtp.sent == []
    assert main(["outbox", "list"]) == 0
    listed = capsys.readouterr().out
    assert "not sent: mail-archive stopped during its undo window" in listed
    assert "mail-archive outbox retry sends it, discard cancels it" in listed
    assert main(["outbox", "retry", "1"]) == 0
    assert len(smtp.sent) == 1
    assert len(sent_folder(imap)) == 1
    assert main(["outbox", "retry", "1"]) == 0
    assert "sent and filed already" in capsys.readouterr().out
    assert len(smtp.sent) == 1


#: Run the command line in a process of its own as the suite runs it in this one: the vault
#: reads the stand-in fstab given first (conftest.py's ``fstab``) rather than the machine's.
CHILD = """
import sys
from pathlib import Path

from mail_archive.cli import main
from mail_archive.core import vault

vault._FSTAB = Path(sys.argv[1])
sys.exit(main(sys.argv[2:]))
"""


def test_killing_the_app_in_the_undo_window_leaves_it_ready_to_send_or_cancel(
    eml: Path,
    smtp: FakeSmtp,
    imap: FakeImapServer,
    fstab: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A run killed (SIGKILL) while counting down sends nothing; after it, the outbox lists the
    message as stopped in its undo window, and retry sends it. The run's keychain is keyring's
    fail backend, and its fstab the suite's stand-in, so it reads neither of the machine's."""
    write_config(CONFIG.format(undo=300))
    process = subprocess.Popen(  # noqa: S603 - runs this interpreter's own package
        [sys.executable, "-c", CHILD, str(fstab), "send", str(eml)],
        cwd=ROOT,
        env={**os.environ, "PYTHON_KEYRING_BACKEND": "keyring.backends.fail.Keyring"},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 60
        while not list((data_dir() / "locks").glob("outbox-*-1.lock")):
            assert process.poll() is None, "the run ended before its undo window"
            assert time.monotonic() < deadline, "the run never staged the message"
            time.sleep(0.02)
        time.sleep(0.2)  # Into the countdown.
        process.send_signal(signal.SIGKILL)
        process.wait(timeout=30)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    assert process.returncode == -signal.SIGKILL
    assert main(["outbox", "list"]) == 0
    assert "not sent: mail-archive stopped during its undo window" in capsys.readouterr().out
    assert smtp.sent == []
    assert main(["outbox", "retry", "1"]) == 0
    assert len(smtp.sent) == 1
    assert len(sent_folder(imap)) == 1


def test_a_failed_send_waits_for_retry_or_discard(
    eml: Path,
    smtp: FakeSmtp,
    imap: FakeImapServer,
    no_waiting: list[float],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A refusal leaves it failed, said so; discard moves its file to the vault bin."""
    write_config(CONFIG.format(undo=0))
    smtp.failures.append(SendError("550 5.7.1 relaying denied", Failure.PERMANENT, code=550))
    assert main(["send", str(eml)]) == 1
    err = capsys.readouterr().err
    assert "message 1 wasn't sent: 550 5.7.1 relaying denied." in err
    assert "mail-archive outbox retry 1 tries again" in err
    [file] = outbox_files()
    assert main(["outbox", "discard", "1"]) == 0
    assert "Discarded message 1" in capsys.readouterr().out
    assert outbox_files() == []
    assert main(["bin", "list"]) == 0
    assert "Local/work/Outbox/cur/" + file.name in capsys.readouterr().out
    assert main(["outbox", "retry", "1"]) == 1
    assert "was discarded, so it won't be sent" in capsys.readouterr().err
    assert smtp.sent == []


def test_a_transient_failure_is_tried_again_and_said_so(
    eml: Path,
    smtp: FakeSmtp,
    imap: FakeImapServer,
    no_waiting: list[float],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The wait before each attempt is said; the message goes once."""
    write_config(CONFIG.format(undo=0))
    smtp.failures.append(SendError("421 busy", Failure.TRANSIENT, code=421))
    assert main(["send", str(eml)]) == 0
    assert "Not sent yet: 421 busy. Trying again in 5 s." in capsys.readouterr().err
    assert no_waiting == [5.0]
    assert len(smtp.sent) == 1


def test_a_message_that_may_have_been_sent_goes_again_only_with_resend(
    eml: Path,
    smtp: FakeSmtp,
    imap: FakeImapServer,
    no_waiting: list[float],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Lost on its way, it stays sending; retry refuses it until --resend."""
    write_config(CONFIG.format(undo=0))
    smtp.failures.append(SendError("lost it, so it may have been sent", Failure.UNKNOWN))
    assert main(["send", str(eml)]) == 1
    assert "message 1 may have been sent" in capsys.readouterr().err
    assert main(["outbox", "retry", "1"]) == 1
    assert "outbox retry 1 --resend sends it" in capsys.readouterr().err
    assert smtp.sent == []
    assert main(["outbox", "retry", "1", "--resend"]) == 0
    assert len(smtp.sent) == 1


def test_a_sent_message_that_couldnt_be_filed_is_filed_by_retry_never_resent(
    eml: Path,
    smtp: FakeSmtp,
    imap: FakeImapServer,
    no_waiting: list[float],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Sent, it exits 2 when the Sent folder can't be had; retry files it, sending nothing."""
    write_config(CONFIG.format(undo=0))
    keyring.delete_password(SERVICE, "work")
    assert main(["send", str(eml)]) == 2
    err = capsys.readouterr().err
    assert "message 1 was sent, but couldn't add it to the Sent folder" in err
    assert "it won't be sent again" in err
    keyring.set_password(SERVICE, "work", "the IMAP password")
    assert main(["outbox", "retry", "1"]) == 0
    assert len(smtp.sent) == 1
    assert len(sent_folder(imap)) == 1


def test_sending_one_file_twice_is_refused_while_the_first_is_in_the_outbox(
    eml: Path,
    smtp: FakeSmtp,
    imap: FakeImapServer,
    no_waiting: list[float],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The file has no Message-ID, so each run adds another; its bytes still tell that it is
    the same, so the second send stages nothing and sends nothing (#461)."""
    write_config(CONFIG.format(undo=0))
    assert main(["send", str(eml)]) == 0
    capsys.readouterr()
    assert main(["send", str(eml)]) == 1
    err = capsys.readouterr().err
    assert "the outbox holds this message already (the same file" in err
    assert "as message 1, filed" in err
    assert len(smtp.sent) == 1
    assert len(outbox_files()) == 1


def test_a_from_that_is_no_identity_stages_nothing(
    tmp_path: Path, smtp: FakeSmtp, capsys: pytest.CaptureFixture[str]
) -> None:
    """The From picks the identity, so mail from any other address is refused before staging,
    and exits 1, as mail that wasn't sent does; 2 says it was sent but not filed (#461)."""
    write_config(CONFIG.format(undo=0))
    other = tmp_path / "other.eml"
    other.write_bytes(MESSAGE.replace(b"jade@work.example", b"someone@example.com"))
    assert main(["send", str(other)]) == 1
    err = capsys.readouterr().err
    assert "isn't the address of any identity in the config file" in err
    assert "nothing was staged or sent" in err
    assert smtp.sent == []


def interrupt(*args: object, **kwargs: object) -> None:
    """Ctrl-C, as it reaches whatever the run was waiting on."""
    raise KeyboardInterrupt


def test_ctrl_c_while_the_message_is_on_its_way_says_it_may_have_been_sent(
    eml: Path,
    smtp: FakeSmtp,
    imap: FakeImapServer,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """After the countdown, Ctrl-C leaves the message sending: it says it may have been sent,
    and exits 1 as for a lost connection, not 130, which says it was cancelled (#461)."""
    write_config(CONFIG.format(undo=0))
    smtp.failures.append(KeyboardInterrupt())
    assert main(["send", str(eml)]) == 1
    err = capsys.readouterr().err
    assert "message 1 may have been sent: Ctrl-C stopped mail-archive while it was on its" in err
    assert "mail-archive outbox retry 1 --resend sends it again" in err
    assert main(["outbox", "list"]) == 0
    assert "may have been sent" in capsys.readouterr().out


def test_ctrl_c_while_waiting_to_try_again_leaves_it_unsent(
    eml: Path,
    smtp: FakeSmtp,
    imap: FakeImapServer,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Between attempts nothing is on its way: it wasn't sent, it says so, and exits 1."""
    write_config(CONFIG.format(undo=0))
    smtp.failures.append(SendError("421 busy", Failure.TRANSIENT, code=421))
    monkeypatch.setattr(cli, "sleep", interrupt)
    assert main(["send", str(eml)]) == 1
    assert "message 1 wasn't sent: 421 busy; Ctrl-C stopped mail-archive." in (
        capsys.readouterr().err
    )
    assert smtp.sent == []


def test_ctrl_c_while_filing_leaves_it_sent_for_retry_to_file(
    eml: Path,
    smtp: FakeSmtp,
    imap: FakeImapServer,
    no_waiting: list[float],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Sent, then stopped before the Sent folder: exits 2, as for any filing that failed, and
    retry files it without sending it again (#461)."""
    write_config(CONFIG.format(undo=0))
    monkeypatch.setattr(cli, "open_writable_session", interrupt)
    assert main(["send", str(eml)]) == 2
    err = capsys.readouterr().err
    assert "message 1 was sent, but Ctrl-C stopped mail-archive before it was added to" in err
    monkeypatch.setattr(
        cli, "open_writable_session", lambda account, *, password: imap.connect_writable()
    )
    assert main(["outbox", "retry", "1"]) == 0
    assert len(smtp.sent) == 1
    assert len(sent_folder(imap)) == 1


def test_smtp_password_saves_it_in_the_keychain_under_the_server(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The keychain user is smtp:<name>; a server with a password_cmd needs none."""
    command = "password_cmd = \"printf 'the SMTP password'\"\n"
    write_config(CONFIG.format(undo=0).replace(command, ""))
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: "typed")
    assert main(["smtp", "password", "work"]) == 0
    assert "Saved the password for SMTP server 'work' in the keychain." in capsys.readouterr().out
    assert keyring.get_password(SERVICE, "smtp:work") == "typed"
    assert keyring.get_password(SERVICE, "work") is None
    write_config(CONFIG.format(undo=0))
    assert main(["smtp", "password", "work"]) == 1
    assert "gets its password from its password_cmd" in capsys.readouterr().err


def test_the_demo_records_what_it_sends_and_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A demo run's send sink takes the message: nothing reaches a network or the keychain."""
    monkeypatch.setattr(cli, "sleep", lambda seconds: None)
    monkeypatch.setattr(keyring, "get_password", lambda *args: pytest.fail("read the keychain"))
    eml = tmp_path / "demo.eml"
    eml.write_bytes(
        b"From: robin.ashdown@fennick.test\r\nTo: someone@example.com\r\nSubject: Hi\r\n\r\nHi\r\n"
    )
    assert main(["--demo", "--demo-size", str(MIN_SIZE), "send", str(eml)]) == 0
    out = capsys.readouterr().out
    assert "Recorded by the demo's send sink; nothing was sent" in out
    assert "Added it to Sent on work" in out


def test_an_account_whose_only_vault_mail_is_its_outbox_keeps_its_id_retired(
    eml: Path, smtp: FakeSmtp, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Its outbox is the account's mail in the vault (D7): removing it retires its id, so another
    account can't take the id, and that outbox with it (#461)."""
    write_config(CONFIG.format(undo=15))
    monkeypatch.setattr(cli, "sleep", interrupt)
    assert main(["send", str(eml)]) == 130
    capsys.readouterr()
    assert main(["account", "remove", "work"]) == 0
    assert "the id 'work' is retired" in capsys.readouterr().out
    assert "work" in retired_accounts(default_vault())
    other = make_account(
        {"id": "work", "email": "jade@new-job.example", "host": "imap.new-job.example"}
    )
    with pytest.raises(ConfigError, match="the id is retired"):
        add_account(other, config_path(), default_vault=default_vault())
    assert smtp.sent == []


def test_removing_an_account_with_mail_waiting_in_its_outbox_warns_and_lists_it_so(
    eml: Path, smtp: FakeSmtp, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without the account nothing can send or file its outbox's mail: account remove warns of
    it, and outbox list and retry say so rather than offer a retry that fails (#461)."""
    write_config(CONFIG.format(undo=15))
    monkeypatch.setattr(cli, "sleep", interrupt)
    assert main(["send", str(eml)]) == 130
    capsys.readouterr()
    assert main(["account", "remove", "work"]) == 0
    err = capsys.readouterr().err
    assert "its outbox holds 1 message not sent or not filed yet (number 1)" in err
    assert main(["outbox", "list"]) == 0
    listed = capsys.readouterr().out
    assert "its account, 'work', isn't in the config file any more: add it again" in listed
    assert "retry sends it, discard cancels it" not in listed
    assert main(["outbox", "retry", "1"]) == 1
    assert "message 1 can't be sent: its account, 'work', isn't in the config" in (
        capsys.readouterr().err
    )
    assert smtp.sent == []


def test_removing_the_account_removes_its_identity_and_says_so(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An identity can't outlive its account in the file, so account remove takes it too."""
    write_config(CONFIG.format(undo=0))
    assert main(["account", "remove", "work"]) == 0
    out = capsys.readouterr().out
    assert "Removed the identities that sent from it too: jade@work.example." in out
    config = load_config(config_path(), default_vault=default_vault())
    assert (config.accounts, config.identities) == ((), ())
    assert [server.name for server in config.smtp_servers] == ["work"]
