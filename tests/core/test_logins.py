"""Refused logins (#112): a password a server refused isn't tried again on its own, until it
changes or a login is asked to try again; and nothing of a password is kept but a keyed digest,
in memory, which no repr, error or traceback shows (D16)."""

import base64
import hashlib
import hmac
from collections.abc import Callable

import pytest

from mail_archive.core.imap import ImapLoginError, ImapSession
from mail_archive.core.logins import LoginRefused, Refusal, RefusedLogins
from mail_archive.credentials import CredentialError
from mail_archive.demo.fake_server import FakeImapServer

#: The password the server refuses, and the one it takes. Neither is real.
REFUSED = "refused-" + "Qx7mP2"  # noqa: S105
TAKEN = "taken-" + "Lw4tK9"  # noqa: S105


class Server:
    """A server that refuses one password and takes any other, counting logins.

    Attributes:
        unavailable: What it says as it fails every login only for now, as when its check of
            logins is down; None while it checks them.
    """

    def __init__(self) -> None:
        """Take every password but :data:`REFUSED`."""
        self.fake = FakeImapServer()
        self.logins: list[str] = []
        self.refuses = {REFUSED}
        self.unavailable: str | None = None

    def open_session(self, password: str) -> ImapSession:
        """Log in with a password, or refuse it, as a server would."""
        self.logins.append(password)
        if self.unavailable is not None:
            raise ImapLoginError(f"imap.example.test refused the login: {self.unavailable}")
        if password in self.refuses:
            raise ImapLoginError("imap.example.test refused the login: [AUTHENTICATIONFAILED] no")
        return self.fake.connect()


def reading(password: str) -> Callable[[], str]:
    """A stand-in for reading an account's password from the keychain."""
    return lambda: password


def test_a_refused_password_isnt_tried_again_until_it_changes() -> None:
    """After a refusal, the same password is passed over without a login; another one is tried,
    and a login that works ends the refusal. Each change is reported once."""
    changes: list[Refusal] = []
    refused, server = RefusedLogins(changes.append), Server()
    with pytest.raises(LoginRefused) as first:
        refused.log_in("work", reading(REFUSED), server.open_session)
    assert first.value.tried and "AUTHENTICATIONFAILED" in str(first.value)
    assert "work" in refused and server.logins == [REFUSED]
    for _ in range(3):
        with pytest.raises(LoginRefused) as again:
            refused.log_in("work", reading(REFUSED), server.open_session)
        assert not again.value.tried
    assert server.logins == [REFUSED]
    with refused.log_in("work", reading(TAKEN), server.open_session):
        pass
    assert "work" not in refused and server.logins == [REFUSED, TAKEN]
    reason = "imap.example.test refused the login: [AUTHENTICATIONFAILED] no"
    assert changes == [Refusal("work", reason), Refusal("work", None)]


def test_again_tries_the_refused_password() -> None:
    """Asked to try again, as ctrl+r does, the refused password logs in: refused once more, the
    refusal stays, and is reported again; taken, it ends."""
    changes: list[Refusal] = []
    refused, server = RefusedLogins(changes.append), Server()
    for _ in range(2):
        with pytest.raises(LoginRefused) as error:
            refused.log_in("work", reading(REFUSED), server.open_session, again=True)
        assert error.value.tried
    assert "work" in refused and server.logins == [REFUSED, REFUSED]
    server.refuses.clear()  # As when the provider lets the account in again.
    with refused.log_in("work", reading(REFUSED), server.open_session, again=True):
        pass
    assert "work" not in refused
    assert [change.reason is None for change in changes] == [False, False, True]


@pytest.mark.parametrize(
    "said",
    [
        "[UNAVAILABLE] Temporary authentication failure.",  # Dovecot's.
        "[unavailable] User's backend down for maintenance",  # RFC 5530's, in lower case.
    ],
)
def test_a_failure_only_for_now_isnt_a_refusal(said: str) -> None:
    """A server that can't check logins just now, and says so with RFC 5530's [UNAVAILABLE],
    hasn't refused the password: its error goes through as it is, nothing is recorded or
    reported, and the next login tries the same password again. Nor does it end a refusal that
    was recorded before (#112)."""
    changes: list[Refusal] = []
    refused, server = RefusedLogins(changes.append), Server()
    server.unavailable = said
    for _ in range(2):
        with pytest.raises(ImapLoginError, match=r"(?i)\[UNAVAILABLE\]") as error:
            refused.log_in("work", reading(TAKEN), server.open_session)
        assert type(error.value) is ImapLoginError  # Not LoginRefused: nothing to pass over.
    assert server.logins == [TAKEN, TAKEN] and "work" not in refused and changes == []
    server.unavailable = None
    with refused.log_in("work", reading(TAKEN), server.open_session):
        pass
    with pytest.raises(LoginRefused):
        refused.log_in("work", reading(REFUSED), server.open_session)
    server.unavailable = said
    with pytest.raises(ImapLoginError) as error:
        refused.log_in("work", reading(REFUSED), server.open_session, again=True)
    assert type(error.value) is ImapLoginError and "work" in refused
    assert [change.reason is None for change in changes] == [False]


def test_one_accounts_refusal_leaves_the_others_alone() -> None:
    """Only the account whose login was refused is passed over, even with the same password."""
    refused, server = RefusedLogins(), Server()
    with pytest.raises(LoginRefused):
        refused.log_in("work", reading(REFUSED), server.open_session)
    server.refuses.clear()
    with refused.log_in("personal", reading(REFUSED), server.open_session):
        pass
    assert "work" in refused and "personal" not in refused


def test_a_password_that_cant_be_had_goes_through_and_logs_in_to_nothing() -> None:
    """What reading the password raises is the caller's, with no login and nothing recorded;
    so is any other error from logging in."""
    refused, server = RefusedLogins(), Server()

    def unreadable() -> str:
        raise CredentialError("the keychain has no password for account 'work'")

    with pytest.raises(CredentialError):
        refused.log_in("work", unreadable, server.open_session)
    assert server.logins == [] and "work" not in refused

    def broken(password: str) -> ImapSession:
        raise RuntimeError("a bug")

    with pytest.raises(RuntimeError):
        refused.log_in("work", reading(REFUSED), broken)
    assert "work" not in refused


def candidates(refused: RefusedLogins, password: str) -> list[str]:
    """Ways a password, or a digest of it, could show in text."""
    raw = password.encode()
    digests = [hmac.digest(refused._key, raw, "sha256")]
    digests += [hashlib.new(name, raw).digest() for name in ("sha256", "sha1", "md5")]
    shown = [password, repr(refused._key), refused._key.hex()]
    for digest in digests:
        shown += [digest.hex(), repr(digest), base64.b64encode(digest).decode()]
    return shown


def test_nothing_of_a_password_is_kept_but_a_keyed_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What is kept of a refused password is its digest, keyed with bytes of the run's own, so
    it isn't any plain hash of it; no repr or error shows the password, the key or a digest."""
    refused, server = RefusedLogins(), Server()
    with pytest.raises(LoginRefused) as error:
        refused.log_in("work", reading(REFUSED), server.open_session)
    kept = refused._digests["work"]
    assert kept == hmac.digest(refused._key, REFUSED.encode(), "sha256")
    assert kept not in [hashlib.new(n, REFUSED.encode()).digest() for n in ("sha256", "sha1")]
    assert RefusedLogins()._key != refused._key
    said = [repr(refused), str(error.value), repr(error.value), repr(error.value.args)]
    for text in said:
        for shown in candidates(refused, REFUSED):
            assert shown not in text


def test_no_frame_of_a_login_holds_the_password_after_it() -> None:
    """Once a login has failed, its frame, which a traceback keeps, holds neither the password
    nor its digest: a crash report that shows local variables can't show them (D16)."""
    refused = RefusedLogins()

    def broken(password: str) -> ImapSession:
        del password
        raise RuntimeError("a bug")

    with pytest.raises(RuntimeError) as error:
        refused.log_in("work", reading(TAKEN), broken)
    frames = []
    traceback = error.value.__traceback__
    while traceback is not None:
        frames.append(traceback.tb_frame)
        traceback = traceback.tb_next
    (frame,) = [one for one in frames if one.f_code.co_name == "log_in"]
    shown = candidates(refused, TAKEN)
    for value in frame.f_locals.values():
        assert not any(text in repr(value) for text in shown)
