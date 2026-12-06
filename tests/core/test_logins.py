"""Refused logins (#112): a password a server refused isn't tried again on its own, until it
changes or a login is asked to try again; and nothing of a password is kept but a keyed digest,
in memory, which no repr, error or traceback shows (D16).

Work that writes before it connects asks first, with ``refuses()``, which makes no login (#151).

A login mail-archive can't send, as the server offers no way to, is passed over as a refusal is,
and says what the server would have to offer (#153). So is one whose password holds a character
mail-archive can't send; and a login passed over after any of mail-archive's own refusals says
that mail-archive couldn't send it, in the log too, never that the server refused it (#271).

One login per account goes to the server at a time (#156): a second, begun meanwhile, waits for
the first's answer and takes its refusal for its own, so that a wrong password goes once. The
tests hold a login open at the server with an event, rather than sleeping, and see the second
wait through the condition it waits on.

While a refusal stands, a read that finds the refused password stands for the logins after it
for a while, so that they read nothing (#152). The tests set the clock it is timed on, rather
than sleeping.

So does a read that raises one of the errors that say a password can't be had, refused or not
(#236): the logins after it raise one of its kind, with its words, without reading. Of it, only
the kind, the words and the moment are kept, never the error or a frame of the read (D16).

A login given a stop sends nothing once it is set (#239): its wait for its turn ends at once, as
a watcher's does as it is stopped, and the other logins wait on as before. refuses() waits for a
login of the account on its way, so that the refusal it brings answers the question too. That
login read the password before the question, so once it is refused, refuses() reads the password
itself, once, and answers from that read: a password changed meanwhile is the one it answers
for (#346).

A watcher whose logins the server fails only for now logs in again on its own, each try reading
the password once, and nothing is recorded (#326).

A login asked not to wait, as a write's or an archive's under the vault's lock is, raises
LoginInFlight at once while another login of the account is on its way, sending nothing (#320).
"""

import base64
import gc
import hashlib
import hmac
import logging
import threading
import time
import weakref
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from functools import partial
from pathlib import Path
from types import FrameType, TracebackType

import pytest

from mail_archive.core import imap_adapter
from mail_archive.core.imap import (
    ImapConnectionError,
    ImapLoginError,
    ImapLoginNotOffered,
    ImapLoginUnsendable,
    ImapSession,
)
from mail_archive.core.live import (
    AccountWatcher,
    Ended,
    LoginsDown,
    NoPassword,
    Offline,
    Refused,
    Watching,
)
from mail_archive.core.logins import (
    LOGIN_WAIT,
    REFUSED_BEFORE,
    REREAD_AFTER,
    STOPPED,
    UNSENT_BEFORE,
    LoginInFlight,
    LoginRefused,
    LoginStop,
    Refusal,
    RefusedLogins,
)
from mail_archive.credentials import CredentialError
from mail_archive.demo.fake_server import FakeImapServer
from tests.core.test_live import Events, until, watching

#: The password the server refuses, and the one it takes. Neither is real.
REFUSED = "refused-" + "Qx7mP2"  # noqa: S105
TAKEN = "taken-" + "Lw4tK9"  # noqa: S105

#: What the server says as it refuses a password.
REASON = "imap.example.test refused the login: [AUTHENTICATIONFAILED] no"

#: What the IMAP adapter says as it sends nothing of a login to a server that disables LOGIN and
#: doesn't offer AUTH=PLAIN, the only other way to send a password (#153).
NOT_OFFERED = (
    "imap.example.test:993 doesn't offer AUTH=PLAIN, so mail-archive can't log in: it disables "
    "LOGIN (LOGINDISABLED), the only other way mail-archive can send a password"
)


class Server:
    """A server that refuses one password and takes any other, counting logins.

    Attributes:
        needs: What it would have to offer for mail-archive to send a login, as when it disables
            LOGIN and doesn't offer AUTH=PLAIN: then every login fails as the IMAP adapter fails
            it, before anything is sent (#153), though this counts it; None while it offers a way.
        unsendable: The passwords that hold a character mail-archive can't send, each with what
            the IMAP adapter says as it fails a login with it, before anything is sent (#271),
            though this counts it.
        unavailable: What it says as it fails every login only for now, as when its check of
            logins is down; None while it checks them.
        gate: While set to an event that isn't set, each login is held at the server, before its
            answer, until the event is: as by a server slow to answer, or one that hangs.
        reached: Set once a login is held at the gate.
        most: The most logins it has had under way at once.
    """

    def __init__(self) -> None:
        """Take every password but :data:`REFUSED`."""
        self.fake = FakeImapServer()
        self.logins: list[str] = []
        self.refuses = {REFUSED}
        self.needs: str | None = None
        self.unsendable: dict[str, str] = {}
        self.unavailable: str | None = None
        self.gate: threading.Event | None = None
        self.reached = threading.Event()
        self.most = 0
        self._under_way = 0
        self._lock = threading.Lock()

    def open_session(self, password: str) -> ImapSession:
        """Log in with a password, or refuse it, as a server would."""
        with self._lock:
            self.logins.append(password)
            self._under_way += 1
            self.most = max(self.most, self._under_way)
        try:
            if self.gate is not None:
                self.reached.set()
                assert self.gate.wait(10), "the test never let the login go"
            if password in self.unsendable:  # As the adapter looks, before what it offers.
                raise ImapLoginUnsendable(self.unsendable[password])
            if self.needs is not None:
                raise ImapLoginNotOffered(NOT_OFFERED, needs=self.needs)
            if self.unavailable is not None:
                raise ImapLoginError(f"imap.example.test refused the login: {self.unavailable}")
            if password in self.refuses:
                raise ImapLoginError(REASON)
            return self.fake.connect()
        finally:
            del password  # As the app's own opener does: out of the traceback's frame (D16).
            with self._lock:
                self._under_way -= 1


class Turns(threading.Condition):
    """The condition that a :class:`RefusedLogins` tells the end of a login's turn through, as
    the test watches it: so that a test knows a login waits for another's answer, without
    sleeping.

    Attributes:
        waiting: Set once a login waits for another's answer.
        waiters: The threads that have waited, by ident, so that a test can tell whose wait it
            sees, as a watcher's from the reader's (#239).
    """

    def __init__(self, lock: threading.Lock) -> None:
        """Watch a condition on the refused logins' own lock."""
        super().__init__(lock)
        self.waiting = threading.Event()
        self.waiters: set[int] = set()

    def wait(self, timeout: float | None = None) -> bool:
        """Wait, as the condition does, once it has said that a login waits, and whose."""
        self.waiters.add(threading.get_ident())
        self.waiting.set()
        return super().wait(timeout)


def watched(refused: RefusedLogins) -> Turns:
    """Watch the turns of a :class:`RefusedLogins`'s logins.

    Returns:
        What tells when a login waits for another's answer.
    """
    turns = refused._ended = Turns(refused._lock)
    return turns


class Clock:
    """A clock that a test sets, for :class:`RefusedLogins` to time the reads of a refused
    password on (#152): it says the same time until the test moves it on.

    Attributes:
        now: The time it says, in seconds.
    """

    def __init__(self, now: float = 5_000.0) -> None:
        """Start the clock at a time of the test's."""
        self.now = now

    def __call__(self) -> float:
        """Say the time."""
        return self.now

    def advance(self, seconds: float) -> None:
        """Move the time on."""
        self.now += seconds


def reading(password: str) -> Callable[[], str]:
    """A stand-in for reading an account's password from the keychain."""
    return lambda: password


def counted(password: str, reads: list[str]) -> Callable[[], str]:
    """A stand-in for reading an account's password that records each read."""

    def read() -> str:
        reads.append(password)
        return password

    return read


def frames(error: BaseException) -> list[FrameType]:
    """The frames of an error's traceback, the oldest first."""
    found = []
    traceback = error.__traceback__
    while traceback is not None:
        found.append(traceback.tb_frame)
        traceback = traceback.tb_next
    return found


def test_a_refused_password_isnt_tried_again_until_it_changes() -> None:
    """After a refusal, the same password is passed over without a login; another one is tried
    once it is read, and a login that works ends the refusal. Each change is reported once."""
    changes: list[Refusal] = []
    clock = Clock()
    refused, server = RefusedLogins(changes.append, clock=clock), Server()
    with pytest.raises(LoginRefused) as first:
        refused.log_in("work", reading(REFUSED), server.open_session)
    assert first.value.tried and "AUTHENTICATIONFAILED" in str(first.value)
    assert "work" in refused and server.logins == [REFUSED]
    for _ in range(3):
        with pytest.raises(LoginRefused) as again:
            refused.log_in("work", reading(REFUSED), server.open_session)
        assert not again.value.tried
    assert server.logins == [REFUSED]
    clock.advance(REREAD_AFTER)  # Read again once the last read's wait is over (#152).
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


def test_a_login_mail_archive_cant_send_is_passed_over_and_tried_again() -> None:
    """A login mail-archive can't send, as the server offers no way to, sends nothing, yet is
    recorded as a refusal is: the logins after it pass the account over, read again or not, and
    one asked to try again, as ctrl+r's is, tries it, since a server's configuration can change.
    Its report, and needs(), say what the server would have to offer; once a login works, the
    refusal ends, and needs() says nothing (#153)."""
    changes: list[Refusal] = []
    clock = Clock()
    refused, server = RefusedLogins(changes.append, clock=clock), Server()
    server.needs = "AUTH=PLAIN"  # As a server that disables LOGIN, and doesn't offer AUTH=PLAIN.
    with pytest.raises(LoginRefused) as first:
        refused.log_in("work", reading(TAKEN), server.open_session)
    assert first.value.tried and str(first.value) == NOT_OFFERED
    assert "work" in refused and refused.needs("work") == "AUTH=PLAIN"
    clock.advance(REREAD_AFTER)  # So the next login reads the password, and finds the same.
    with pytest.raises(LoginRefused) as passed:
        refused.log_in("work", reading(TAKEN), server.open_session)
    assert not passed.value.tried and refused.refuses("work", reading(TAKEN))
    assert server.logins == [TAKEN]
    with pytest.raises(LoginRefused) as again:
        refused.log_in("work", reading(TAKEN), server.open_session, again=True)
    assert again.value.tried and server.logins == [TAKEN, TAKEN]
    server.needs = None  # As once the server offers AUTH=PLAIN.
    with refused.log_in("work", reading(TAKEN), server.open_session, again=True):
        pass
    assert "work" not in refused and refused.needs("work") is None
    assert changes == [
        Refusal("work", NOT_OFFERED, "AUTH=PLAIN"),
        Refusal("work", NOT_OFFERED, "AUTH=PLAIN"),
        Refusal("work", None),
    ]


def test_a_refusal_by_the_server_after_one_mail_archive_couldnt_send_is_the_servers() -> None:
    """Once a login can be sent, as with the password changed to one LOGIN carries, a refusal
    by the server is the server's: needs() says nothing, and its report names nothing for the
    server to offer (#153)."""
    changes: list[Refusal] = []
    clock = Clock()
    refused, server = RefusedLogins(changes.append, clock=clock), Server()
    server.needs = "AUTH=PLAIN"
    with pytest.raises(LoginRefused):
        refused.log_in("work", reading(TAKEN), server.open_session)
    server.needs = None
    clock.advance(REREAD_AFTER)  # So the next login reads the password (#152).
    with pytest.raises(LoginRefused) as error:
        refused.log_in("work", reading(REFUSED), server.open_session)  # Changed, and refused.
    assert error.value.tried and "work" in refused and refused.needs("work") is None
    assert changes == [Refusal("work", NOT_OFFERED, "AUTH=PLAIN"), Refusal("work", REASON)]


# --- A login mail-archive never sent, said as its own (#271) -------------------------------------

#: What the IMAP adapter says as it sends nothing of a login whose password holds a control
#: character, or a NUL beside a character outside ASCII, which needs AUTHENTICATE PLAIN (#271).
CONTROL = (
    "the username or password holds a control character other than tab, which LOGIN can't send "
    "safely"
)
NUL = (
    "the username or password holds a NUL or invalid Unicode, which mail-archive can't send in "
    "any login"
)

#: Passwords that mail-archive can't send, each with what the IMAP adapter says of it. Not real.
UNSENDABLE = {
    "control character": ("unsendable-" + "Gf8\x01hN5", CONTROL),
    "NUL": ("ünsendable-" + "Gf8\x00hN5", NUL),
}

#: Each kind of login mail-archive sends nothing of (#153, #271).
OWN = ["not offered", *UNSENDABLE]


def sending_nothing(server: Server, kind: str) -> tuple[str, str]:
    """Have a server's logins fail as the IMAP adapter fails a login it sends nothing of, of a
    kind: as the server offers no way to send it (#153), or as the password holds a character
    mail-archive can't send (#271).

    Returns:
        The password whose logins fail so, and what the adapter says of them.
    """
    if kind == "not offered":
        server.needs = "AUTH=PLAIN"
        return TAKEN, NOT_OFFERED
    password, words = UNSENDABLE[kind]
    server.unsendable[password] = words
    return password, words


@pytest.mark.parametrize("kind", OWN)
def test_a_login_passed_over_after_mail_archives_own_refusal_says_it_sent_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, kind: str
) -> None:
    """A login passed over after mail-archive's own refusal, which sent nothing of the login, as
    the server offers no way to send it (#153) or the password holds a character mail-archive
    can't send, is refused, and logged, in words that say mail-archive couldn't send it before,
    never that the server refused it: read lately or now, and a watcher's, which logs them as it
    waits. unsent() says so while that refusal stands, and no log record holds the password.
    Once the password changes to one the server refuses, the refusal is the server's, and the
    login passed over after it says REFUSED_BEFORE, as ever (#271)."""
    caplog.set_level(logging.DEBUG)
    clock, changes = Clock(), []
    refused, server = RefusedLogins(changes.append, clock=clock), Server()
    password, words = sending_nothing(server, kind)
    assert not refused.unsent("work")
    with pytest.raises(LoginRefused) as first:
        refused.log_in("work", reading(password), server.open_session)
    assert first.value.tried and str(first.value) == words and refused.unsent("work")
    with pytest.raises(LoginRefused) as lately:  # Answered from the first's read (#152).
        refused.log_in("work", reading(password), server.open_session)
    clock.advance(REREAD_AFTER)
    with pytest.raises(LoginRefused) as now:  # Read again, and found the same.
        refused.log_in("work", reading(password), server.open_session)
    for passed in (lately.value, now.value):
        assert not passed.tried and str(passed) == UNSENT_BEFORE
    assert refused.refuses("work", reading(password))
    log_in = partial(refused.log_in, "work", reading(password), server.open_session)
    with watching(log_in, tmp_path) as (_, events):
        assert events.wait_for(Refused) == [Refused("work", UNSENT_BEFORE)]
    assert server.logins == [password] and len(changes) == 1
    logged = [f"{record.getMessage()} {record.args!r}" for record in caplog.records]
    assert len([one for one in logged if UNSENT_BEFORE in one]) >= 3  # Each passed over.
    assert not [one for one in logged if "server refused" in one or "refused this" in one]
    shown = candidates(refused, password)
    assert not [one for one in logged if any(text in one for text in shown)]
    server.needs = None  # As the server offers AUTH=PLAIN by then.
    clock.advance(REREAD_AFTER)
    with pytest.raises(LoginRefused) as by_server:  # Changed, and refused by the server.
        refused.log_in("work", reading(REFUSED), server.open_session)
    assert by_server.value.tried and str(by_server.value) == REASON
    assert not refused.unsent("work") and changes[-1] == Refusal("work", REASON)
    with pytest.raises(LoginRefused) as passed_over:
        refused.log_in("work", reading(REFUSED), server.open_session)
    assert not passed_over.value.tried and str(passed_over.value) == REFUSED_BEFORE
    with refused.log_in("work", reading(TAKEN), server.open_session, again=True):
        pass
    assert not refused.unsent("work") and "work" not in refused


@pytest.mark.parametrize("kind", OWN)
def test_a_login_that_waited_takes_mail_archives_own_refusal_in_its_words(
    caplog: pytest.LogCaptureFixture, kind: str
) -> None:
    """Two logins begun at once with a password mail-archive can't send, or to a server that
    offers no way to, as the reader's and a watcher's are as the app starts: the second waits for
    the first's answer, then takes that refusal for its own, in the first's words, the IMAP
    adapter's, and logs that mail-archive couldn't send the login, not that the server refused
    it (#156, #271)."""
    caplog.set_level(logging.DEBUG)
    changes: list[Refusal] = []
    refused, server = RefusedLogins(changes.append), Server()
    password, words = sending_nothing(server, kind)
    turns = watched(refused)
    server.gate = threading.Event()
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(refused.log_in, "work", reading(password), server.open_session)
        assert server.reached.wait(10)
        second = pool.submit(refused.log_in, "work", reading(password), server.open_session)
        assert turns.waiting.wait(10), "the second login didn't wait for the first's answer"
        server.gate.set()
        answers = [refusal_of(first), refusal_of(second)]
    assert [answer.tried for answer in answers] == [True, False]
    assert [str(answer) for answer in answers] == [words, words]
    assert server.logins == [password] and len(changes) == 1 and refused.unsent("work")
    logged = [record.getMessage() for record in caplog.records]
    assert "mail-archive couldn't send work's login just now; no login" in logged
    assert not [one for one in logged if "server refused" in one or "refused this" in one]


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
    (frame,) = [one for one in frames(error.value) if one.f_code.co_name == "log_in"]
    shown = candidates(refused, TAKEN)
    for value in frame.f_locals.values():
        assert not any(text in repr(value) for text in shown)


def test_asking_whether_a_login_would_be_refused_makes_no_login() -> None:
    """refuses() says whether log_in() would raise without logging in, and tells no server
    anything: False while the account has no refusal recorded, which reads no password at all,
    then True for as long as the password is the one the server refused, and False once it is
    another. It reads the password as log_in() would: not while a read that found the refused
    one stands, and once that read's wait is over, again (#152). Asking leaves the refusal as it
    is (#151)."""
    clock, reads = Clock(), []
    refused, server = RefusedLogins(clock=clock), Server()
    assert not refused.refuses("work", counted(REFUSED, reads))
    assert reads == [] and server.logins == []
    with pytest.raises(LoginRefused):
        refused.log_in("work", reading(REFUSED), server.open_session)
    assert server.logins == [REFUSED]
    for _ in range(3):
        assert refused.refuses("work", counted(REFUSED, reads))
    assert reads == []  # The refused login's read stands for them.
    clock.advance(REREAD_AFTER)
    for _ in range(3):
        assert refused.refuses("work", counted(REFUSED, reads))
    assert reads == [REFUSED]  # Read once the wait was over, to see a password changed since.
    clock.advance(REREAD_AFTER)
    for _ in range(2):  # Changed: log_in() would try it, and would read it each time.
        assert not refused.refuses("work", counted(TAKEN, reads))
    assert reads == [REFUSED, TAKEN, TAKEN]
    assert not refused.refuses("personal", counted(REFUSED, reads))  # Only work was refused.
    assert server.logins == [REFUSED] and "work" in refused


def test_asking_passes_on_what_reading_the_password_raises() -> None:
    """What reading the password raises is the caller's, as log_in()'s is, with no login (#151)."""
    clock = Clock()
    refused, server = RefusedLogins(clock=clock), Server()

    def unreadable() -> str:
        raise CredentialError("the keychain has no password for account 'work'")

    assert not refused.refuses("work", unreadable)  # No refusal recorded: nothing is read.
    with pytest.raises(LoginRefused):
        refused.log_in("work", reading(REFUSED), server.open_session)
    clock.advance(REREAD_AFTER)  # Read again, once the refused login's read no longer stands.
    with pytest.raises(CredentialError):
        refused.refuses("work", unreadable)
    assert server.logins == [REFUSED] and "work" in refused


def test_no_frame_of_asking_holds_the_password_after_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """Once asking has raised, its frame, which a traceback keeps, holds neither the password
    nor its digest, as a login's doesn't (#151, D16)."""
    clock = Clock()
    refused, server = RefusedLogins(clock=clock), Server()
    with pytest.raises(LoginRefused):
        refused.log_in("work", reading(REFUSED), server.open_session)
    clock.advance(REREAD_AFTER)  # So that asking reads the password again (#152).

    def broken(*args: object) -> bool:
        raise RuntimeError("a bug")

    monkeypatch.setattr(RefusedLogins, "_refused_before", broken)
    with pytest.raises(RuntimeError) as error:
        refused.refuses("work", reading(REFUSED))
    kept = [one for one in frames(error.value) if one.f_code.co_name in ("refuses", "_digest")]
    assert [one.f_code.co_name for one in kept] == ["refuses"]  # _digest() left no frame.
    shown = candidates(refused, REFUSED)
    for value in kept[0].f_locals.values():
        assert not any(text in repr(value) for text in shown)


# --- One login in flight (#156) ------------------------------------------------------------------


def refusal_of(future: Future[ImapSession]) -> LoginRefused:
    """The refusal that a login on another thread raised.

    Raises:
        AssertionError: If it raised something else, or nothing.
    """
    error = future.exception(10)
    assert isinstance(error, LoginRefused), repr(error)
    return error


def test_two_logins_at_once_send_a_wrong_password_once() -> None:
    """Two logins of an account begun at the same moment with a password its server refuses, as
    the reader's and a watcher's are as the app starts, make one login to the server: the second
    waits for the first's answer, then takes the same refusal without logging in, and the
    refusal is reported once (#156)."""
    changes: list[Refusal] = []
    refused, server = RefusedLogins(changes.append), Server()
    turns = watched(refused)
    server.gate = threading.Event()
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(refused.log_in, "work", reading(REFUSED), server.open_session)
        assert server.reached.wait(10)
        second = pool.submit(refused.log_in, "work", reading(REFUSED), server.open_session)
        assert turns.waiting.wait(10), "the second login didn't wait for the first's answer"
        assert server.logins == [REFUSED]
        server.gate.set()
        answers = [refusal_of(first), refusal_of(second)]
    assert server.logins == [REFUSED] and server.most == 1
    assert [answer.tried for answer in answers] == [True, False]
    assert [str(answer) for answer in answers] == [REASON, REASON]  # The same refusal.
    assert changes == [Refusal("work", REASON)] and "work" in refused


def test_a_login_that_tries_again_takes_a_refusal_it_waited_for() -> None:
    """ctrl+r's login, which tries even a password the server refused, takes the refusal of a
    login that was on its way to the server as it began, rather than send the password a second
    time; one begun once nothing is on its way tries the password again, as ever (#156)."""
    changes: list[Refusal] = []
    refused, server = RefusedLogins(changes.append), Server()
    turns = watched(refused)
    server.gate = threading.Event()
    again = partial(refused.log_in, "work", reading(REFUSED), server.open_session, again=True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(refused.log_in, "work", reading(REFUSED), server.open_session)
        assert server.reached.wait(10)
        second = pool.submit(again)
        assert turns.waiting.wait(10)
        server.gate.set()
        answers = [refusal_of(first), refusal_of(second)]
    assert [answer.tried for answer in answers] == [True, False]
    assert server.logins == [REFUSED] and len(changes) == 1
    with pytest.raises(LoginRefused) as later:
        again()
    assert later.value.tried and server.logins == [REFUSED, REFUSED] and len(changes) == 2


@pytest.mark.parametrize("lately", [True, False], ids=["read lately", "read again"])
def test_a_login_passed_over_doesnt_wait_for_one_on_its_way(lately: bool) -> None:
    """While ctrl+r's login tries a refused password again, another login with that password is
    passed over at once, as before, without waiting for the answer (#156): with no read while
    ctrl+r's read of the password stands, and once it has read it itself after that (#152)."""
    clock, reads = Clock(), []
    refused, server = RefusedLogins(clock=clock), Server()
    with pytest.raises(LoginRefused):
        refused.log_in("work", reading(REFUSED), server.open_session)
    turns = watched(refused)
    server.gate = threading.Event()
    again = partial(refused.log_in, "work", reading(REFUSED), server.open_session, again=True)
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            trying = pool.submit(again)
            assert server.reached.wait(10)
            if not lately:
                clock.advance(REREAD_AFTER)  # Ctrl+r's read, on its way, no longer stands.
            with pytest.raises(LoginRefused) as passed:
                refused.log_in("work", counted(REFUSED, reads), server.open_session)
            assert not passed.value.tried and not turns.waiting.is_set()
            assert reads == ([] if lately else [REFUSED])
        finally:
            server.gate.set()
        assert refusal_of(trying).tried
    assert server.logins == [REFUSED, REFUSED]


def test_a_right_password_logs_both_logins_in_each_with_its_own_session() -> None:
    """With a password the server takes, the second of two logins begun at once waits for the
    first's answer, then logs in itself: two logins, one after the other, each with a session of
    its own, which both stay open (#156)."""
    refused, server = RefusedLogins(), Server()
    turns = watched(refused)
    server.gate = threading.Event()
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(refused.log_in, "work", reading(TAKEN), server.open_session)
        assert server.reached.wait(10)
        second = pool.submit(refused.log_in, "work", reading(TAKEN), server.open_session)
        assert turns.waiting.wait(10)
        assert server.logins == [TAKEN]
        server.gate.set()
        sessions = [first.result(10), second.result(10)]
    assert server.logins == [TAKEN, TAKEN] and server.most == 1
    assert sessions[0] is not sessions[1]
    for session in sessions:
        assert session.examine("INBOX").exists == 0
    for session in sessions:
        session.logout()


def test_a_login_with_another_password_isnt_answered_by_the_refusal() -> None:
    """A login begun with another password than the one on its way to be refused, as once the
    keychain holds a new one, waits its turn, then logs in with its own, which ends the refusal
    (#156)."""
    changes: list[Refusal] = []
    refused, server = RefusedLogins(changes.append), Server()
    turns = watched(refused)
    server.gate = threading.Event()
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(refused.log_in, "work", reading(REFUSED), server.open_session)
        assert server.reached.wait(10)
        second = pool.submit(refused.log_in, "work", reading(TAKEN), server.open_session)
        assert turns.waiting.wait(10)
        server.gate.set()
        assert refusal_of(first).tried
        with second.result(10):
            pass
    assert server.logins == [REFUSED, TAKEN] and server.most == 1
    assert changes == [Refusal("work", REASON), Refusal("work", None)] and "work" not in refused


@pytest.mark.parametrize(
    "error",
    [
        ImapLoginError("imap.example.test refused the login: [UNAVAILABLE] Try again later."),
        ImapConnectionError("couldn't connect to imap.example.test:993: timed out"),
    ],
    ids=["for now", "unreachable"],
)
def test_an_answer_that_isnt_a_refusal_lets_the_next_login_go(error: Exception) -> None:
    """When the login on its way fails only for now, or never reaches the server, the one that
    waited for it isn't refused: it logs in, with a session of its own, once the first has
    ended (#156)."""
    refused, server = RefusedLogins(), Server()
    turns = watched(refused)
    gate, reached = threading.Event(), threading.Event()

    def failing(password: str) -> ImapSession:
        del password
        reached.set()
        assert gate.wait(10), "the test never let the login go"
        raise error

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(refused.log_in, "work", reading(TAKEN), failing)
        assert reached.wait(10)
        second = pool.submit(refused.log_in, "work", reading(TAKEN), server.open_session)
        assert turns.waiting.wait(10)
        assert server.logins == []
        gate.set()
        assert first.exception(10) is error
        with second.result(10):
            pass
    assert server.logins == [TAKEN] and "work" not in refused


def test_a_login_that_hangs_holds_another_no_longer_than_its_own_timeout() -> None:
    """While a login hangs at the server, another of the same account waits for its answer no
    longer than its own timeout, the refused logins' wait, then fails as a login the server
    didn't answer does, without being sent. Another account's login goes meanwhile, and once
    the first has its answer, the account's logins go as before (#156)."""
    refused, server, other = RefusedLogins(wait=0.5), Server(), Server()
    server.gate = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            hung = pool.submit(refused.log_in, "work", reading(TAKEN), server.open_session)
            assert server.reached.wait(10)
            began = time.monotonic()
            with pytest.raises(ImapConnectionError, match="another login in 0.5 seconds"):
                refused.log_in("work", reading(TAKEN), server.open_session)
            took = time.monotonic() - began
            assert 0.4 < took < 3, f"held {took:.1f} s by the login that hangs"
            with refused.log_in("personal", reading(TAKEN), other.open_session):
                pass
            assert server.logins == [TAKEN] and other.logins == [TAKEN]
        finally:
            server.gate.set()
        with hung.result(10):
            pass
    with refused.log_in("work", reading(TAKEN), server.open_session):
        pass
    assert server.logins == [TAKEN, TAKEN]


def test_a_login_waits_for_another_as_long_as_for_its_server() -> None:
    """By default a login waits for another's answer as long as it would wait for its server:
    the IMAP adapter's timeout (#156)."""
    assert LOGIN_WAIT == imap_adapter.DEFAULT_TIMEOUT
    assert RefusedLogins().wait == LOGIN_WAIT


def test_a_login_under_way_holds_up_no_question_and_no_other_account() -> None:
    """While a login is held at the server, whether its account is refused, whether its last
    read failed and the repr answer at once, as the TUI's status bar and its reader ask on its
    UI thread, as does refuses() of another account, and another account's login goes to its
    server: the wait for a turn holds the refused logins' lock no longer than a look (#156,
    #266). refuses() of the account itself waits for that login's answer, on its caller's
    thread (#239), as the tests of a stopped login show, below."""
    refused, server, other = RefusedLogins(), Server(), Server()
    server.gate = threading.Event()

    def ask() -> tuple[bool, str, bool, bool]:
        return (
            "work" in refused,
            repr(refused),
            refused.refuses("personal", reading(REFUSED)),
            refused.last_read_failed("work"),
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            held = pool.submit(refused.log_in, "work", reading(REFUSED), server.open_session)
            assert server.reached.wait(10)
            said = pool.submit(ask).result(5)
            assert said == (False, "<RefusedLogins: 0 refused>", False, False)
            with refused.log_in("personal", reading(TAKEN), other.open_session):
                pass
        finally:
            server.gate.set()
        assert refusal_of(held).tried
    assert "work" in refused and other.logins == [TAKEN]


def test_a_password_read_holds_up_no_other_login() -> None:
    """A login that waits for its password, as in a keychain prompt nobody has answered, holds
    up no other login of the account, which goes to the server meanwhile: each reads its
    password before it waits for a turn. Answered with the password that the other's login had
    refused, it makes no login of its own (#156)."""
    changes: list[Refusal] = []
    refused, server = RefusedLogins(changes.append), Server()
    asked, answered = threading.Event(), threading.Event()

    def prompt() -> str:
        asked.set()
        assert answered.wait(10), "the test never answered the prompt"
        return REFUSED

    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            prompted = pool.submit(refused.log_in, "work", prompt, server.open_session)
            assert asked.wait(10)
            with pytest.raises(LoginRefused) as error:
                refused.log_in("work", reading(REFUSED), server.open_session)
            assert error.value.tried and server.logins == [REFUSED]
        finally:
            answered.set()
        assert not refusal_of(prompted).tried
    assert server.logins == [REFUSED] and changes == [Refusal("work", REASON)]


def test_no_frame_or_turn_of_a_login_that_waited_holds_the_password() -> None:
    """A login that gave up waiting for another's answer leaves the password, and its digest, in
    no frame that its traceback keeps, and chains no other error; nor does what is kept of the
    account's logins, its last answered, hold either (#156, D16)."""
    refused, server = RefusedLogins(wait=0.1), Server()
    server.gate = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            held = pool.submit(refused.log_in, "work", reading(REFUSED), server.open_session)
            assert server.reached.wait(10)
            with pytest.raises(ImapConnectionError) as error:
                refused.log_in("work", reading(REFUSED), server.open_session)
        finally:
            server.gate.set()
        assert refusal_of(held).tried
    assert error.value.__cause__ is None and error.value.__context__ is None
    kept = [one for one in frames(error.value) if one.f_code.co_name in ("log_in", "_take_turn")]
    assert [one.f_code.co_name for one in kept] == ["log_in", "_take_turn"]
    values = [value for frame in kept for value in frame.f_locals.values()]
    assert refused._answered and not refused._turns
    for turn in refused._answered.values():
        values += [getattr(turn, name) for name in turn.__slots__]
    shown = candidates(refused, REFUSED)
    for value in values:
        assert not any(text in repr(value) for text in shown), repr(value)


# --- A stopped login (#239) ----------------------------------------------------------------------


def test_a_stopped_watchers_wait_for_its_turn_ends_at_once_with_no_login_sent(
    tmp_path: Path,
) -> None:
    """A watcher whose login waits for its account's turn behind another login, held at the
    server as by one that hangs, ends within a second of stop(), as the app's q asks, with no
    login sent: the stop ends the wait at once, rather than that login's answer, and the watcher
    says it was asked to stop, not that it is offline (#239). The other login goes on, and is
    answered as ever."""
    refused, server, stop, events = RefusedLogins(), Server(), LoginStop(), Events()
    turns = watched(refused)
    server.gate = threading.Event()
    log_in = partial(refused.log_in, "work", reading(TAKEN), server.open_session, stop=stop)
    watcher = AccountWatcher("work", log_in, tmp_path, events, login_stop=stop)
    thread = threading.Thread(target=watcher.run, daemon=True)  # No failure keeps the run.
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            held = pool.submit(refused.log_in, "work", reading(TAKEN), server.open_session)
            assert server.reached.wait(10)
            thread.start()
            assert turns.waiting.wait(10), "the watcher's login didn't wait for its turn"
            stopped = time.monotonic()
            watcher.stop()
            thread.join(5)
            took = time.monotonic() - stopped
            assert not thread.is_alive(), "the watcher's thread didn't end"
            assert took < 1, f"the watcher ended {took:.1f} s after it was stopped"
            assert server.logins == [TAKEN]  # The held login's alone.
        finally:
            watcher.stop()  # Whatever failed above, so that its thread ends too.
            server.gate.set()
        with held.result(10):
            pass
    assert server.logins == [TAKEN] and server.most == 1
    assert events.of(Ended) == [Ended("work", None)] and events.of(Offline) == []


def test_the_logins_waiting_with_a_stopped_one_wait_on_and_take_the_refusal() -> None:
    """While a login with the password the server refuses is held at the server, a watcher's
    waiting behind it, once stopped, ends its wait at once, while the reader's, waiting for the
    same answer with no stop, waits on: once the server refuses the first, it takes that
    refusal for its own, without logging in. One login reaches the server, and its refusal is
    reported once, as before (#156, #239)."""
    changes: list[Refusal] = []
    refused, server, stop = RefusedLogins(changes.append), Server(), LoginStop()
    turns = watched(refused)
    server.gate = threading.Event()
    stopping = partial(refused.log_in, "work", reading(REFUSED), server.open_session, stop=stop)
    with ThreadPoolExecutor(max_workers=3) as pool:
        try:
            first = pool.submit(refused.log_in, "work", reading(REFUSED), server.open_session)
            assert server.reached.wait(10)
            stopped = pool.submit(stopping)
            other = pool.submit(refused.log_in, "work", reading(REFUSED), server.open_session)
            until(lambda: len(turns.waiters) == 2, "both logins waiting for the first's answer")
            stop.set()
            error = stopped.exception(5)
            assert isinstance(error, ImapConnectionError) and str(error) == STOPPED, repr(error)
            assert not other.done() and server.logins == [REFUSED]
        finally:
            server.gate.set()
        answers = [refusal_of(first), refusal_of(other)]
    assert [answer.tried for answer in answers] == [True, False]
    assert [str(answer) for answer in answers] == [REASON, REASON]  # The same refusal.
    assert server.logins == [REFUSED] and changes == [Refusal("work", REASON)]


def test_a_login_stopped_once_its_turn_has_come_sends_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A login stopped once its turn has come, before it is sent, as a watcher is whose turn
    comes just as the app ends, sends none: it gives the turn back unused, so nothing is
    recorded of it, and the next login goes as ever (#239). The look at the last answer, which
    a login makes once it has its turn, stands for the moment the stop comes."""
    refused, server, stop = RefusedLogins(), Server(), LoginStop()
    look = RefusedLogins._last_answered

    def looking(self: RefusedLogins, account: str) -> object:
        if account in self._turns:  # Its turn has come: the stop comes now.
            stop.set()
        return look(self, account)

    monkeypatch.setattr(RefusedLogins, "_last_answered", looking)
    with pytest.raises(ImapConnectionError, match=STOPPED):
        refused.log_in("work", reading(TAKEN), server.open_session, stop=stop)
    assert stop.is_set() and server.logins == []
    assert refused._turns == {} and refused._answered == {}
    with refused.log_in("work", reading(TAKEN), server.open_session):
        pass
    assert server.logins == [TAKEN]


def test_a_login_stopped_before_it_begins_reads_and_sends_nothing() -> None:
    """A login whose stop is set before it begins, as a watcher's that begins just as the app
    ends, reads no password, which could ask the keychain, and sends nothing, even one that
    tries again (#239)."""
    refused, server, stop, reads = RefusedLogins(), Server(), LoginStop(), []
    stop.set()
    for again in (False, True):
        with pytest.raises(ImapConnectionError, match=STOPPED):
            refused.log_in(
                "work", counted(TAKEN, reads), server.open_session, again=again, stop=stop
            )
    assert reads == [] and server.logins == [] and refused._turns == {}


def test_no_frame_or_stop_of_a_stopped_wait_holds_the_password() -> None:
    """A login whose wait for its turn was stopped leaves the password, and its digest, in no
    frame that its traceback keeps, and chains no other error; nor does its stop hold either,
    while the wait has told it of itself or once it has ended (#239, D16)."""
    refused, server, stop = RefusedLogins(), Server(), LoginStop()
    turns = watched(refused)
    server.gate = threading.Event()
    stopping = partial(refused.log_in, "work", reading(REFUSED), server.open_session, stop=stop)
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            held = pool.submit(refused.log_in, "work", reading(REFUSED), server.open_session)
            assert server.reached.wait(10)
            stopped = pool.submit(stopping)
            assert turns.waiting.wait(10)
            assert stop._waits == [turns]  # Told of the wait, so that setting it ends it.
            said = [repr(getattr(stop, name)) for name in stop.__slots__]
            stop.set()
            error = stopped.exception(5)
        finally:
            server.gate.set()
        assert refusal_of(held).tried
    assert isinstance(error, ImapConnectionError) and str(error) == STOPPED, repr(error)
    assert error.__cause__ is None and error.__context__ is None
    kept = [one for one in frames(error) if one.f_code.co_name in ("log_in", "_take_turn")]
    assert [one.f_code.co_name for one in kept] == ["log_in", "_take_turn"]
    said += [repr(value) for frame in kept for value in frame.f_locals.values()]
    said += [repr(getattr(stop, name)) for name in stop.__slots__]
    shown = candidates(refused, REFUSED)
    for text in said:
        assert not any(one in text for one in shown), text
    assert stop._waits == []  # The wait is over: nothing of it is held.


@pytest.mark.parametrize("answer", ["refused", "taken"])
def test_asking_waits_for_a_login_on_its_way_and_answers_from_it(answer: str) -> None:
    """Asked while a login of the account is on its way to the server, as an archive asks while
    the watcher logs in as the app starts, refuses() waits for that login's answer, on its
    caller's thread, and answers from it, as a login begun then would: refused, though nothing
    was recorded as it asked, as a wrong password's first login is; or no longer refused, though
    a refusal was recorded, once ctrl+r's login with a changed password has ended it. Refused,
    it reads the password itself, once, as that login read it before the question was asked,
    and finds the one refused (#346); no longer refused, it reads nothing. Either way it logs in
    to nothing, and tells the server nothing (#151, #152, #239)."""
    clock, reads = Clock(), []
    refused, server = RefusedLogins(clock=clock), Server()
    password = REFUSED if answer == "refused" else TAKEN
    if answer == "taken":  # Refused before, so ctrl+r's login tries again, with another.
        with pytest.raises(LoginRefused):
            refused.log_in("work", reading(REFUSED), server.open_session)
    before = list(server.logins)
    turns = watched(refused)
    server.gate = threading.Event()
    again = answer == "taken"
    on_its_way = partial(refused.log_in, "work", reading(password), server.open_session)
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            first = pool.submit(on_its_way, again=again)
            assert server.reached.wait(10)
            asked = pool.submit(refused.refuses, "work", counted(password, reads))
            assert turns.waiting.wait(10), "refuses() didn't wait for the login on its way"
            assert not asked.done()
        finally:
            server.gate.set()
        if answer == "refused":
            assert refusal_of(first).tried
        else:
            with first.result(10):
                pass
        assert asked.result(10) is (answer == "refused")
    assert reads == ([password] if answer == "refused" else [])  # Its own read, once (#346).
    assert server.logins == [*before, password]


def test_asking_waits_for_a_login_that_hangs_no_longer_than_a_login_would() -> None:
    """refuses() waits for a login of the account that hangs at the server no longer than a
    login of the account waits for its turn, then raises as that login would, so that the
    archive that asked journals nothing; asked of another account meanwhile, it answers at once
    (#239)."""
    refused, server = RefusedLogins(wait=0.5), Server()
    server.gate = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            hung = pool.submit(refused.log_in, "work", reading(TAKEN), server.open_session)
            assert server.reached.wait(10)
            began = time.monotonic()
            with pytest.raises(ImapConnectionError, match="another login in 0.5 seconds"):
                refused.refuses("work", reading(TAKEN))
            took = time.monotonic() - began
            assert 0.4 < took < 3, f"held {took:.1f} s by the login that hangs"
            assert not refused.refuses("personal", reading(TAKEN))
        finally:
            server.gate.set()
        with hung.result(10):
            pass
    assert server.logins == [TAKEN]


# --- Asking once the login it waited for is refused (#346) ---------------------------------------


@pytest.mark.parametrize("keychain", ["changed", "unchanged", "unreadable"])
def test_asking_reads_the_password_itself_once_the_login_it_waited_for_is_refused(
    keychain: str,
) -> None:
    """A login on its way to the server read the password before refuses() was asked, as a
    watcher's does as the app starts. Once the server refuses it, refuses() reads the password
    itself, once, rather than answer from that login's read, which stands for the logins after
    it (#152), and answers from its own read, which is recorded as any read is: a password
    changed in the keychain meanwhile isn't the one refused, so the next login reads it and
    tries it; the same password is, and its read starts the half-minute over; one that can't be
    had raises, and stands for the logins after it (#236). The server sees the refused login
    alone (#346)."""
    clock, reads = Clock(), []
    refused, server = keeping(clock), Server()
    turns = watched(refused)
    server.gate = threading.Event()
    read = {
        "changed": counted(TAKEN, reads),
        "unchanged": counted(REFUSED, reads),
        "unreadable": unreadable(reads),
    }[keychain]
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            held = pool.submit(refused.log_in, "work", reading(REFUSED), server.open_session)
            assert server.reached.wait(10)
            clock.advance(REREAD_AFTER / 2)  # Asked a while after that login read the password.
            asked = pool.submit(refused.refuses, "work", read)
            assert turns.waiting.wait(10), "refuses() didn't wait for the login on its way"
            assert not asked.done() and reads == []  # Nothing read while it waits.
        finally:
            server.gate.set()
        assert refusal_of(held).tried
        if keychain == "unreadable":
            with pytest.raises(CredentialError, match="exited with status 3"):
                asked.result(10)
        else:
            assert asked.result(10) is (keychain == "unchanged")
    assert reads == [{"changed": TAKEN, "unchanged": REFUSED, "unreadable": UNREADABLE}[keychain]]
    if keychain == "changed":  # Its read ended the refused login's, whose half-minute isn't over:
        with refused.log_in("work", counted(TAKEN, reads), server.open_session):  # so this reads.
            pass
        assert reads == [TAKEN, TAKEN] and "work" not in refused
    else:
        clock.advance(REREAD_AFTER * 3 / 4)  # Past the refused login's read's half-minute; not its.
        if keychain == "unchanged":  # Its read stands: the next login is passed over unread.
            with pytest.raises(LoginRefused) as passed:
                refused.log_in("work", counted(REFUSED, reads), server.open_session)
            assert not passed.value.tried and reads == [REFUSED] and "work" in refused
        else:  # Its read that raised stands: the next login raises it again, reading nothing.
            with pytest.raises(CredentialError, match="exited with status 3"):
                refused.log_in("work", unreadable(reads), server.open_session)
            assert reads == [UNREADABLE] and "work" in refused
    assert server.logins == ([REFUSED, TAKEN] if keychain == "changed" else [REFUSED])


@pytest.mark.parametrize(
    "error",
    [
        ImapLoginError("imap.example.test refused the login: [UNAVAILABLE] Try again later."),
        ImapConnectionError("couldn't connect to imap.example.test:993: timed out"),
    ],
    ids=["for now", "unreachable"],
)
def test_asking_answers_from_a_read_that_stands_once_the_login_it_waited_for_isnt_refused(
    error: Exception,
) -> None:
    """While work's refusal stands, and the read that found its password stands, refuses() asked
    while ctrl+r's login of that password is on its way waits for that login's answer: failed
    only for now, or not reaching the server, that answer is no refusal, so refuses() answers
    from the read that stands, reading nothing, as before (#152, #346)."""
    clock, reads = Clock(), []
    refused, server = RefusedLogins(clock=clock), Server()
    with pytest.raises(LoginRefused):
        refused.log_in("work", reading(REFUSED), server.open_session)
    turns = watched(refused)
    gate, reached = threading.Event(), threading.Event()

    def failing(password: str) -> ImapSession:
        del password
        reached.set()
        assert gate.wait(10), "the test never let the login go"
        raise error

    again = partial(refused.log_in, "work", reading(REFUSED), failing, again=True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            trying = pool.submit(again)
            assert reached.wait(10)
            asked = pool.submit(refused.refuses, "work", counted(REFUSED, reads))
            assert turns.waiting.wait(10), "refuses() didn't wait for the login on its way"
        finally:
            gate.set()
        assert trying.exception(10) is error
        assert asked.result(10) is True
    assert reads == [] and server.logins == [REFUSED] and "work" in refused


def test_asking_reads_nothing_more_once_the_login_it_waited_for_is_stopped_unsent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """While work's refusal stands, and the read that found its password stands, refuses() asked
    while a login of that password has the turn, one that tries it again so as to take the turn
    while that read stands, waits for it. Stopped before it is sent, as a watcher's login is as
    the app ends, that login gives the turn back unanswered: a login not sent is no answer, so
    refuses() answers from the read that stands, reading nothing, as before (#239, #346)."""
    clock, reads = Clock(), []
    refused, server, stop = RefusedLogins(clock=clock), Server(), LoginStop()
    with pytest.raises(LoginRefused):
        refused.log_in("work", reading(REFUSED), server.open_session)
    turns = watched(refused)
    look, turned, stopped = RefusedLogins._last_answered, threading.Event(), threading.Event()

    def looking(self: RefusedLogins, account: str) -> object:
        if account in self._turns and threading.current_thread().name.startswith("stopping"):
            turned.set()  # Its turn has come: it is held here, before it is sent.
            assert stopped.wait(10), "the test never stopped the login"
        return look(self, account)

    monkeypatch.setattr(RefusedLogins, "_last_answered", looking)
    again = partial(refused.log_in, "work", reading(REFUSED), server.open_session, again=True)
    with (
        ThreadPoolExecutor(max_workers=1, thread_name_prefix="stopping") as logging_in,
        ThreadPoolExecutor(max_workers=1) as asking,
    ):
        try:
            login = logging_in.submit(again, stop=stop)
            assert turned.wait(10), "the login's turn never came"
            asked = asking.submit(refused.refuses, "work", counted(REFUSED, reads))
            assert turns.waiting.wait(10), "refuses() didn't wait for the login with the turn"
            stop.set()
        finally:
            stopped.set()
        error = login.exception(10)
        assert isinstance(error, ImapConnectionError) and str(error) == STOPPED, repr(error)
        assert asked.result(10) is True
    assert reads == [] and server.logins == [REFUSED] and "work" in refused


def test_no_frame_of_asking_holds_the_password_it_read_once_the_login_was_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """refuses()'s own read once the login it waited for is refused leaves the password, and its
    digest, in no frame that a traceback keeps, as its read always has: a crash report that
    shows local variables can't show them (#346, D16)."""
    refused, server = RefusedLogins(), Server()
    turns = watched(refused)
    server.gate = threading.Event()
    compare = RefusedLogins._refused_before
    asking: set[int] = set()

    def broken(
        self: RefusedLogins, account: str, digest: bytes, read: float | None = None
    ) -> bool:  # A bug, as refuses() compares; the held login's own compare as ever.
        if threading.get_ident() in asking:
            raise RuntimeError("a bug")
        return compare(self, account, digest, read)

    def ask() -> bool:
        asking.add(threading.get_ident())
        return refused.refuses("work", reading(REFUSED))

    monkeypatch.setattr(RefusedLogins, "_refused_before", broken)
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            held = pool.submit(refused.log_in, "work", reading(REFUSED), server.open_session)
            assert server.reached.wait(10)
            asked = pool.submit(ask)
            assert turns.waiting.wait(10), "refuses() didn't wait for the login on its way"
        finally:
            server.gate.set()
        assert refusal_of(held).tried
        error = asked.exception(10)
    assert isinstance(error, RuntimeError), repr(error)  # It read, and compared.
    kept = [one for one in frames(error) if one.f_code.co_name in ("refuses", "_digest")]
    assert [one.f_code.co_name for one in kept] == ["refuses"]  # _digest() left no frame.
    shown = candidates(refused, REFUSED)
    for value in kept[0].f_locals.values():
        assert not any(text in repr(value) for text in shown), repr(value)


# --- A login that doesn't wait (#320) ------------------------------------------------------------


@pytest.mark.parametrize("password", [TAKEN, REFUSED], ids=["taken", "refused"])
def test_a_login_that_doesnt_wait_raises_at_once_while_another_is_on_its_way(
    password: str,
) -> None:
    """While a login of the account is held at the server, one asked not to wait for its turn,
    as an archive's under the vault's lock is, raises LoginInFlight at once, with the same
    password or another: it never waits on the turns' condition, sends nothing, records nothing,
    and leaves the turn to the held login, which is answered as ever. Asking then waits for that
    answer, as the archive does once it has let the lock go, and answers from it; and with no
    login on its way, one that doesn't wait logs in as any login does, here with a changed
    password once the refused one's read no longer stands (#152, #320)."""
    changes: list[Refusal] = []
    clock = Clock()
    refused, server = RefusedLogins(changes.append, clock=clock), Server()
    turns = watched(refused)
    server.gate = threading.Event()
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            held = pool.submit(refused.log_in, "work", reading(password), server.open_session)
            assert server.reached.wait(10)
            began = time.monotonic()
            with pytest.raises(LoginInFlight) as error:
                refused.log_in("work", reading(password), server.open_session, waits=False)
            took = time.monotonic() - began
            assert took < 1, f"held {took:.1f} s by the login on its way"
            assert not turns.waiting.is_set(), "the login that doesn't wait waited"
            assert server.logins == [password] and "work" in refused._turns
            asked = pool.submit(refused.refuses, "work", reading(password))
            assert turns.waiting.wait(10), "asking didn't wait for the login on its way"
        finally:
            server.gate.set()
        if password == REFUSED:
            assert refusal_of(held).tried
        else:
            with held.result(10):
                pass
        assert asked.result(10) is (password == REFUSED)
    assert isinstance(error.value, ImapConnectionError) and "wasn't sent" in str(error.value)
    assert server.logins == [password] and refused._turns == {}
    assert changes == ([Refusal("work", REASON)] if password == REFUSED else [])
    clock.advance(REREAD_AFTER)
    with refused.log_in("work", reading(TAKEN), server.open_session, waits=False):
        pass
    assert server.logins == [password, TAKEN] and refused._turns == {}


def test_no_frame_of_a_login_that_didnt_wait_holds_the_password() -> None:
    """A login that didn't wait for its turn leaves the password, and its digest, in no frame
    that its traceback keeps, and chains no other error (#320, D16)."""
    refused, server = RefusedLogins(), Server()
    server.gate = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            held = pool.submit(refused.log_in, "work", reading(REFUSED), server.open_session)
            assert server.reached.wait(10)
            with pytest.raises(LoginInFlight) as error:
                refused.log_in("work", reading(REFUSED), server.open_session, waits=False)
        finally:
            server.gate.set()
        assert refusal_of(held).tried
    assert error.value.__cause__ is None and error.value.__context__ is None
    kept = [one for one in frames(error.value) if one.f_code.co_name in ("log_in", "_take_turn")]
    assert [one.f_code.co_name for one in kept] == ["log_in", "_take_turn"]
    shown = candidates(refused, REFUSED)
    for value in [value for frame in kept for value in frame.f_locals.values()]:
        assert not any(text in repr(value) for text in shown), repr(value)


# --- One read while refused (#152) ---------------------------------------------------------------


def test_logins_one_after_another_read_a_refused_password_once() -> None:
    """While work's login is refused, logins one after another, as the reader's are when five
    messages that are only on the server open in a row, answer from the record without a
    login: none of them reads the password while the last read of it stands, and once that
    read's wait is over, the first reads it, finding the refused one, and the rest answer from
    that read, whose wait starts there (#152)."""
    clock, reads = Clock(), []
    refused, server = RefusedLogins(clock=clock), Server()
    with pytest.raises(LoginRefused):
        refused.log_in("work", counted(REFUSED, reads), server.open_session)
    assert reads == [REFUSED] and server.logins == [REFUSED]
    for _ in range(5):
        clock.advance(REREAD_AFTER / 10)  # All within the wait of the refused login's read.
        with pytest.raises(LoginRefused) as passed:
            refused.log_in("work", counted(REFUSED, reads), server.open_session)
        assert not passed.value.tried and str(passed.value) == REFUSED_BEFORE
    assert reads == [REFUSED]
    clock.advance(REREAD_AFTER)
    for _ in range(5):
        with pytest.raises(LoginRefused) as passed:
            refused.log_in("work", counted(REFUSED, reads), server.open_session)
        assert not passed.value.tried
    assert reads == [REFUSED, REFUSED] and server.logins == [REFUSED]
    clock.advance(REREAD_AFTER / 2)  # Past a wait from the first read; not from the last.
    with pytest.raises(LoginRefused):
        refused.log_in("work", counted(REFUSED, reads), server.open_session)
    assert reads == [REFUSED, REFUSED]


def test_trying_again_reads_the_password_and_logs_in_while_a_read_stands() -> None:
    """A login that tries again, as ctrl+r's does, reads the password and logs in with it, even
    while the last read of the refused one stands; refused once more, its read stands for the
    logins after it (#152)."""
    clock, reads, changes = Clock(), [], []
    refused, server = RefusedLogins(changes.append, clock=clock), Server()
    with pytest.raises(LoginRefused):
        refused.log_in("work", counted(REFUSED, reads), server.open_session)
    clock.advance(REREAD_AFTER / 2)
    with pytest.raises(LoginRefused) as tried:
        refused.log_in("work", counted(REFUSED, reads), server.open_session, again=True)
    assert tried.value.tried and reads == [REFUSED, REFUSED]
    assert server.logins == [REFUSED, REFUSED] and len(changes) == 2
    clock.advance(REREAD_AFTER * 3 / 4)  # Past the first read's wait, within the second's.
    with pytest.raises(LoginRefused) as passed:
        refused.log_in("work", counted(REFUSED, reads), server.open_session)
    assert not passed.value.tried and reads == [REFUSED, REFUSED]
    server.refuses.clear()  # The provider lets the account in again.
    with refused.log_in("work", counted(REFUSED, reads), server.open_session, again=True):
        pass
    assert "work" not in refused and reads == [REFUSED] * 3 and len(changes) == 3


def test_a_password_changed_outside_is_tried_once_the_wait_is_over() -> None:
    """A password changed outside the app while work's login is refused, as in the keychain, is
    read and tried by the first login once the wait since the last read is over, with no login,
    and no read, before it: the server takes it, and the refusal ends (#152)."""
    clock, reads, changes = Clock(), [], []
    refused, server = RefusedLogins(changes.append, clock=clock), Server()
    with pytest.raises(LoginRefused):
        refused.log_in("work", counted(REFUSED, reads), server.open_session)
    changed, start = counted(TAKEN, reads), clock.now  # The keychain's password from now on.
    for after in (1.0, REREAD_AFTER / 2, REREAD_AFTER - 0.001):
        clock.now = start + after
        with pytest.raises(LoginRefused) as passed:
            refused.log_in("work", changed, server.open_session)
        assert not passed.value.tried
        assert refused.refuses("work", changed)
    assert reads == [REFUSED] and server.logins == [REFUSED]
    clock.now = start + REREAD_AFTER
    with refused.log_in("work", changed, server.open_session):
        pass
    assert reads == [REFUSED, TAKEN] and server.logins == [REFUSED, TAKEN]
    assert changes == [Refusal("work", REASON), Refusal("work", None)] and "work" not in refused


def test_a_read_that_finds_another_password_ends_the_wait() -> None:
    """Once a read finds another password than the one refused, as ctrl+r's does once the
    keychain has a new one, the logins after it read again, though the wait since the last read
    of the refused one isn't over: so while the new one's login can't reach the server, which
    leaves the refusal as it was, each login reads and tries it, as before (#152)."""
    clock, reads = Clock(), []
    refused, server = RefusedLogins(clock=clock), Server()
    with pytest.raises(LoginRefused):
        refused.log_in("work", counted(REFUSED, reads), server.open_session)

    def unreachable(password: str) -> ImapSession:
        del password
        raise ImapConnectionError("couldn't connect to imap.example.test:993: timed out")

    for again in (True, False):  # Ctrl+r's, then one on its own, within the wait.
        with pytest.raises(ImapConnectionError):
            refused.log_in("work", counted(TAKEN, reads), unreachable, again=again)
    assert not refused.refuses("work", counted(TAKEN, reads))
    assert reads == [REFUSED, TAKEN, TAKEN, TAKEN] and "work" in refused
    with refused.log_in("work", counted(TAKEN, reads), server.open_session):
        pass
    assert server.logins == [REFUSED, TAKEN] and "work" not in refused


def test_forgetting_the_reads_has_each_refused_accounts_next_login_read_again() -> None:
    """Once the reads are forgotten, as the TUI has them be as it reads its config again, the
    next login of each refused account reads the password, though the wait isn't over, and
    that read stands for the ones after it; the refusals stand meanwhile, and a password read
    another is tried (#152)."""
    clock, reads = Clock(), []
    refused = RefusedLogins(clock=clock)
    servers = {"work": Server(), "home": Server()}
    for account, server in servers.items():
        with pytest.raises(LoginRefused):
            refused.log_in(account, reading(REFUSED), server.open_session)
    refused.forget_reads()
    assert "work" in refused and "home" in refused and repr(refused) == "<RefusedLogins: 2 refused>"
    for _ in range(2):
        assert refused.refuses("home", counted(REFUSED, reads))
        with pytest.raises(LoginRefused) as passed:
            refused.log_in("work", counted(REFUSED, reads), servers["work"].open_session)
        assert not passed.value.tried
    assert reads == [REFUSED, REFUSED]  # One each.
    refused.forget_reads()
    with refused.log_in("work", counted(TAKEN, reads), servers["work"].open_session):
        pass
    assert "work" not in refused and servers["work"].logins == [REFUSED, TAKEN]


def test_a_read_that_stands_is_said_nowhere_and_kept_as_its_moment(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A login answered from the record says what one passed over always has: the repr says how
    many accounts are refused, the report hears nothing, and the log holds no password, digest
    or moment. Of the read it answers from, the moment is all that is kept, and only while the
    refusal stands (#152, D16)."""
    caplog.set_level(logging.DEBUG)
    clock, changes = Clock(7_351.625), []  # A moment the test can look for in what is said.
    refused, server = RefusedLogins(changes.append, clock=clock), Server()
    with pytest.raises(LoginRefused):
        refused.log_in("work", reading(REFUSED), server.open_session)
    said = []
    for _ in range(3):
        with pytest.raises(LoginRefused) as passed:
            refused.log_in("work", reading(REFUSED), server.open_session)
        assert refused.refuses("work", reading(REFUSED))
        said += [str(passed.value), repr(passed.value), repr(passed.value.args)]
    assert repr(refused) == "<RefusedLogins: 1 refused>"
    assert changes == [Refusal("work", REASON)]
    assert refused._read == {"work": 7_351.625}
    kept = {name: getattr(refused, name) for name in RefusedLogins.__slots__}
    assert set(kept) == {
        *("_answered", "_digests", "_ended", "_key", "_lock", "_needs", "_no_password"),
        *("_read", "_report", "_turns", "_unread", "_unsent", "clock", "reread_after", "wait"),
    }
    shown = candidates(refused, REFUSED)
    for name, value in kept.items():
        if name not in ("_digests", "_key"):  # The digest, and its key, are kept where they were.
            assert not [text for text in shown if text in repr(value)], name
    said += [repr(refused)]
    said += [f"{record.getMessage()} {record.args!r}" for record in caplog.records]
    for text in said:
        assert not [one for one in [*shown, "7351", "7_351"] if one in text], text
    server.refuses.clear()  # The provider lets the account in again.
    with refused.log_in("work", reading(REFUSED), server.open_session, again=True):
        pass
    assert refused._read == {} and refused._digests == {} and refused._needs == {}


def test_no_frame_of_a_login_that_read_the_password_holds_its_moment() -> None:
    """A login that read the password, then was refused, tried again or passed over, leaves the
    moment of its read in no frame that its traceback keeps, as a crash report shows them: the
    record alone keeps it, which no repr shows (#152, D16)."""
    clock = Clock(7_351.625)
    refused, server = RefusedLogins(clock=clock), Server()
    errors = []
    for again in (False, True):  # Refused; then tried again, and refused.
        with pytest.raises(LoginRefused) as error:
            refused.log_in("work", reading(REFUSED), server.open_session, again=again)
        errors.append(error.value)
    clock.advance(REREAD_AFTER)
    with pytest.raises(LoginRefused) as error:
        refused.log_in("work", reading(REFUSED), server.open_session)  # Read, then passed over.
    errors.append(error.value)
    assert [one.tried for one in errors] == [True, True, False]
    for one in errors:
        (frame,) = [each for each in frames(one) if each.f_code.co_name == "log_in"]
        assert "read" not in frame.f_locals
        for value in frame.f_locals.values():
            assert not [moment for moment in ("7351", "7381") if moment in repr(value)]


# --- One read while it can't be read (#236) ------------------------------------------------------

#: What reading work's password says while its password_cmd fails, as credentials.py says it: the
#: command's label and the problem alone, never what the command printed.
CMD_FAILED = (
    "password_cmd for account 'work' exited with status 3. Run it in a terminal to see why; "
    "mail-archive never shows its output, which may hold the password"
)

#: What a stand-in for reading a password records as it raises.
UNREADABLE = "unreadable"


class Dismissed(CredentialError):
    """A password that can't be had, of a kind of its own, as a keychain prompt dismissed might
    say: for a caller that names its parent, ``CredentialError``."""


def unreadable(
    reads: list[str], kind: type[Exception] = CredentialError, words: str = CMD_FAILED
) -> Callable[[], str]:
    """A stand-in for reading an account's password that can't be had, as from a password_cmd
    that fails, which records each read."""

    def read() -> str:
        reads.append(UNREADABLE)
        raise kind(words)

    return read


def keeping(
    clock: Clock, report: Callable[[Refusal], object] = lambda change: None
) -> RefusedLogins:
    """Refused logins on a test's clock that keep a read that raises a ``CredentialError``, as
    the TUI's do (#236)."""
    return RefusedLogins(report, clock=clock, no_password=(CredentialError,))


@pytest.mark.parametrize("kind", [CredentialError, Dismissed])
def test_logins_one_after_another_read_a_password_that_cant_be_had_once(
    kind: type[CredentialError],
) -> None:
    """Logins of an account whose password can't be had, one after another, as the reader's
    are for a conversation's messages, read it once while the read that raised stands: each
    raises an error of that read's kind, its own class even where the caller named the parent,
    with the same words, and none logs in. Once the wait is over, the first reads again, and the
    rest answer from that read, whose wait starts there (#236)."""
    clock, reads = Clock(), []
    refused, server = keeping(clock), Server()
    errors = []
    for _ in range(5):
        with pytest.raises(CredentialError) as error:
            refused.log_in("work", unreadable(reads, kind), server.open_session)
        errors.append(error.value)
        clock.advance(REREAD_AFTER / 10)  # All within the wait of the first one's read.
    assert reads == [UNREADABLE]
    assert [type(one) for one in errors] == [kind] * 5
    assert [str(one) for one in errors] == [CMD_FAILED] * 5
    assert len({id(one) for one in errors}) == 5  # Each made anew: no error is kept.
    clock.advance(REREAD_AFTER)
    for _ in range(5):
        with pytest.raises(kind, match="exited with status 3"):
            refused.log_in("work", unreadable(reads, kind), server.open_session)
    assert reads == [UNREADABLE] * 2
    clock.advance(REREAD_AFTER / 2)  # Past a wait from the first read; not from the last.
    with pytest.raises(kind):
        refused.log_in("work", unreadable(reads, kind), server.open_session)
    assert reads == [UNREADABLE] * 2
    assert server.logins == [] and "work" not in refused
    assert repr(refused) == "<RefusedLogins: 0 refused>"


def test_asking_answers_from_a_read_that_raised_without_reading() -> None:
    """refuses() reads the password only where a refusal is recorded (#151): there, while the
    last read raised, a login's or its own, it raises an error of the same kind with the same
    words, without reading, and log_in() answers from its read too. With no refusal recorded it
    says False, reading nothing, as ever (#236)."""
    clock, reads = Clock(), []
    refused, server = keeping(clock), Server()
    with pytest.raises(CredentialError):
        refused.log_in("work", unreadable(reads), server.open_session)
    assert not refused.refuses("work", unreadable(reads))  # No refusal recorded: no read.
    assert reads == [UNREADABLE]
    clock.advance(REREAD_AFTER)
    with pytest.raises(LoginRefused):
        refused.log_in("work", counted(REFUSED, reads), server.open_session)
    clock.advance(REREAD_AFTER)  # The refused login's read no longer stands: a login reads.
    with pytest.raises(CredentialError):
        refused.log_in("work", unreadable(reads), server.open_session)
    for _ in range(3):
        clock.advance(REREAD_AFTER / 4)
        with pytest.raises(CredentialError) as asked:
            refused.refuses("work", unreadable(reads))
        assert type(asked.value) is CredentialError and str(asked.value) == CMD_FAILED
    assert reads == [UNREADABLE, REFUSED, UNREADABLE]
    clock.advance(REREAD_AFTER / 4)  # The login's read no longer stands: asking reads.
    with pytest.raises(CredentialError):
        refused.refuses("work", unreadable(reads))
    for _ in range(2):
        with pytest.raises(CredentialError, match="exited with status 3"):
            refused.log_in("work", unreadable(reads), server.open_session)
    assert reads == [UNREADABLE, REFUSED, UNREADABLE, UNREADABLE]
    assert server.logins == [REFUSED] and "work" in refused


@pytest.mark.parametrize("how", ["again", "forget_reads", "the wait"])
def test_again_forgetting_or_the_wait_reads_a_password_that_couldnt_be_had(how: str) -> None:
    """While the last read of work's password raised, a login that tries again, as ctrl+r's
    does, reads it anyway; so does the next login once the reads are forgotten, as the TUI has
    them be as it reads its config again, or once the wait is over. A read that raises again
    starts the wait over, from that read (#236)."""
    clock, reads = Clock(), []
    refused, server = keeping(clock), Server()
    with pytest.raises(CredentialError):
        refused.log_in("work", unreadable(reads), server.open_session)
    clock.advance(REREAD_AFTER / 2)
    if how == "forget_reads":
        refused.forget_reads()
    elif how == "the wait":
        clock.advance(REREAD_AFTER / 2)
    with pytest.raises(CredentialError):
        refused.log_in("work", unreadable(reads), server.open_session, again=how == "again")
    assert reads == [UNREADABLE] * 2
    clock.advance(REREAD_AFTER - 1)  # Past the first read's wait; within the second's.
    with pytest.raises(CredentialError):
        refused.log_in("work", unreadable(reads), server.open_session)
    assert reads == [UNREADABLE] * 2
    clock.advance(1)
    with pytest.raises(CredentialError):
        refused.log_in("work", unreadable(reads), server.open_session)
    assert reads == [UNREADABLE] * 3 and server.logins == []


def test_a_read_that_works_ends_the_wait_of_one_that_raised() -> None:
    """Once a read works, as ctrl+r's does once the keychain is unlocked, the logins after it
    read again, though the wait of the read that raised isn't over: each reads, and logs in, as
    before; and once a read raises again, the logins after it answer from that one (#236)."""
    clock, reads = Clock(), []
    refused, server = keeping(clock), Server()
    with pytest.raises(CredentialError):
        refused.log_in("work", unreadable(reads), server.open_session)
    clock.advance(1)
    with refused.log_in("work", counted(TAKEN, reads), server.open_session, again=True):
        pass
    clock.advance(1)  # Within the wait of the read that raised.
    with refused.log_in("work", counted(TAKEN, reads), server.open_session):
        pass
    with pytest.raises(CredentialError):  # Locked again: read, and raised.
        refused.log_in("work", unreadable(reads), server.open_session)
    with pytest.raises(CredentialError):  # Answered from that read.
        refused.log_in("work", counted(TAKEN, reads), server.open_session)
    assert reads == [UNREADABLE, TAKEN, TAKEN, UNREADABLE]
    assert server.logins == [TAKEN, TAKEN]


def test_the_last_read_answers_whether_it_found_the_refused_password_or_raised() -> None:
    """While work's login is refused, the last read of its password is the one that answers:
    one that raises, as ctrl+r's does with the keychain locked, has the logins after it raise
    that error again, rather than pass the account over as refused, and asking does the same.
    Once a read finds the refused password again, they pass it over again, reading nothing
    (#152, #236). Nothing logs in but the first."""
    clock, reads, changes = Clock(), [], []
    refused, server = keeping(clock, changes.append), Server()
    with pytest.raises(LoginRefused):
        refused.log_in("work", counted(REFUSED, reads), server.open_session)
    clock.advance(REREAD_AFTER / 6)
    with pytest.raises(CredentialError):  # Ctrl+r's, with the keychain locked.
        refused.log_in("work", unreadable(reads), server.open_session, again=True)
    clock.advance(REREAD_AFTER / 6)
    for _ in range(2):
        with pytest.raises(CredentialError, match="exited with status 3"):
            refused.log_in("work", counted(REFUSED, reads), server.open_session)
        with pytest.raises(CredentialError):
            refused.refuses("work", counted(REFUSED, reads))
    assert reads == [REFUSED, UNREADABLE]
    clock.advance(REREAD_AFTER)  # The read that raised no longer stands: the next reads.
    for _ in range(2):
        with pytest.raises(LoginRefused) as passed:
            refused.log_in("work", counted(REFUSED, reads), server.open_session)
        assert not passed.value.tried and str(passed.value) == REFUSED_BEFORE
        assert refused.refuses("work", counted(REFUSED, reads))
    assert reads == [REFUSED, UNREADABLE, REFUSED]
    assert server.logins == [REFUSED] and len(changes) == 1 and "work" in refused


def test_a_login_that_waited_for_its_turn_leaves_a_later_read_that_raised() -> None:
    """A login that read the password, then waited for another's answer (#156), doesn't end a
    read that raised after its own, as it looks at the refusals again once its turn comes: the
    last read is the one that answers, so the login after them raises that read's error again,
    reading nothing (#236)."""
    clock, reads = Clock(), []
    refused, server = keeping(clock), Server()
    turns = watched(refused)
    server.gate = threading.Event()
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            first = pool.submit(refused.log_in, "work", reading(TAKEN), server.open_session)
            assert server.reached.wait(10)
            second = pool.submit(refused.log_in, "work", reading(TAKEN), server.open_session)
            assert turns.waiting.wait(10), "the second login didn't wait for the first's answer"
            clock.advance(1)
            with pytest.raises(CredentialError):  # Locked meanwhile.
                refused.log_in("work", unreadable(reads), server.open_session)
        finally:
            server.gate.set()
        for login in (first, second):
            with login.result(10):
                pass
    with pytest.raises(CredentialError):
        refused.log_in("work", unreadable(reads), server.open_session)
    assert reads == [UNREADABLE] and server.logins == [TAKEN, TAKEN]


@pytest.mark.parametrize("later", ["raised", "refused"])
def test_a_read_that_raised_before_the_last_one_recorded_doesnt_answer(later: str) -> None:
    """A read that raised, but is recorded only after a later read was, as when its thread
    paused between the two, doesn't take that one's place: the later read answers, whether it
    raised too, with other words, or found the refused password (#152, #236). The clock, set
    back, stands for the pause."""
    clock, reads = Clock(), []
    refused, server = keeping(clock), Server()
    locked = "the keychain is locked"
    if later == "refused":
        with pytest.raises(LoginRefused):
            refused.log_in("work", counted(REFUSED, reads), server.open_session)
    else:
        with pytest.raises(CredentialError):
            refused.log_in("work", unreadable(reads, words=locked), server.open_session)
    clock.advance(-1)  # The read below ended before the one above, and is recorded after it.
    with pytest.raises(CredentialError, match="exited with status 3"):
        refused.log_in("work", unreadable(reads), server.open_session, again=True)
    clock.advance(2)
    if later == "refused":
        with pytest.raises(LoginRefused) as passed:
            refused.log_in("work", unreadable(reads), server.open_session)
        assert not passed.value.tried
    else:
        with pytest.raises(CredentialError, match=locked):
            refused.log_in("work", unreadable(reads), server.open_session)
    assert len(reads) == 2


@pytest.mark.parametrize(
    ("named", "kind"),
    [((CredentialError,), RuntimeError), ((), CredentialError)],
    ids=["another kind", "none named"],
)
def test_a_read_that_raises_what_the_caller_didnt_name_is_kept_nowhere(
    named: tuple[type[Exception], ...], kind: type[Exception]
) -> None:
    """Only the errors that the caller names as saying a password can't be had are kept: a read
    that raises another, as a bug might, goes through as it did, and the next login reads
    again; with none named, as by default, nothing is kept at all (#236)."""
    reads: list[str] = []
    refused, server = RefusedLogins(clock=Clock(), no_password=named), Server()
    for _ in range(3):
        with pytest.raises(kind):
            refused.log_in("work", unreadable(reads, kind), server.open_session)
    assert reads == [UNREADABLE] * 3 and refused._unread == {} and server.logins == []


class Held:
    """What a read had got before it failed, as a password_cmd's half-read output might be,
    which nothing may keep once the read is over (D16)."""


def test_a_read_that_raised_is_kept_as_its_kind_its_words_and_its_moment(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Of a read that raised, the record keeps the error's class, its words and the moment, and
    nothing else: not the error, its traceback, or a frame of the read, which could hold what
    the read had got before it failed, so that both go once the caller lets the error go. What
    is raised again is made from the words, and chains nothing; the moment is said nowhere: not
    in a repr, the log, or a frame of the logins answered (#236, D16)."""
    caplog.set_level(logging.DEBUG)
    clock = Clock(7_351.625)  # A moment the test can look for in what is said.
    refused, server = keeping(clock), Server()
    held: list[weakref.ref[Held]] = []

    def read() -> str:
        got = Held()  # In the read's frame, which the error's traceback keeps.
        held.append(weakref.ref(got))
        raise CredentialError(CMD_FAILED)

    def first() -> weakref.ref[BaseException]:
        with pytest.raises(CredentialError) as error:
            refused.log_in("work", read, server.open_session)
        return weakref.ref(error.value)

    raised = first()
    gc.collect()
    assert raised() is None, "something keeps the error that the read raised"
    assert held[0]() is None, "something keeps the frame of the read"
    (kept,) = refused._unread.values()
    assert {name: getattr(kept, name) for name in kept.__slots__} == {
        "kind": CredentialError,
        "words": CMD_FAILED,
        "moment": 7_351.625,
    }
    assert type(kept.words) is str
    kinds = (BaseException, TracebackType, FrameType)
    assert not [one for one in gc.get_referents(kept) if isinstance(one, kinds)]
    errors = []
    for _ in range(2):
        clock.advance(1)
        with pytest.raises(CredentialError) as again:
            refused.log_in("work", read, server.open_session)
        errors.append(again.value)
    assert len(held) == 1  # Read once.
    moments = ("7351.625", "7381.625")
    for error in errors:
        assert error.args == (CMD_FAILED,)
        assert error.__cause__ is None and error.__context__ is None
        names = [frame.f_code.co_name for frame in frames(error)]
        assert "read" not in names  # Made from its words: no frame of a read.
        for frame in frames(error):
            if frame.f_code.co_name in ("log_in", "_raise_unread"):
                for value in frame.f_locals.values():
                    assert not [one for one in moments if one in repr(value)], repr(value)
    said = [repr(refused), repr(refused._unread), repr(kept), *map(repr, errors)]
    logged = [f"{record.getMessage()} {record.args!r}" for record in caplog.records]
    assert logged and not [text for text in logged if "exited with status" in text]
    for text in said + logged:
        assert not [one for one in moments if one in text], text
    with refused.log_in("work", reading(TAKEN), server.open_session, again=True):
        pass
    assert refused._unread == {}


def test_a_watcher_answered_from_a_read_that_raised_waits_for_a_sweeps_login(
    tmp_path: Path,
) -> None:
    """A watcher whose login is answered from a read that raised, as when the reader's read of
    the password failed just before, tells the error apart by its kind, as it does its own
    read's: it says why, in the read's words, and waits for a sweep's login rather than end. It
    reads nothing itself (#126, #236)."""
    clock, reads = Clock(), []
    refused, server = keeping(clock), Server()
    with pytest.raises(CredentialError):  # The reader's, say, as the app starts.
        refused.log_in("work", unreadable(reads), server.open_session)
    log_in = partial(refused.log_in, "work", unreadable(reads), server.open_session)
    with watching(log_in, tmp_path, no_password=(CredentialError,)) as (_, events):
        assert events.wait_for(NoPassword) == [NoPassword("work", CMD_FAILED)]
        assert events.of(Ended) == []
    assert reads == [UNREADABLE] and server.logins == []


# --- A watcher's logins failed only for now (#326) -----------------------------------------------


def test_a_watcher_whose_logins_are_failed_only_for_now_tries_again_recording_nothing(
    tmp_path: Path,
) -> None:
    """A watcher whose logins go through RefusedLogins, to a server that fails each only for now,
    as its check of logins is down, logs in again on its own, each try reading the password
    once, and nothing is recorded or reported of any; once the server checks logins again, the
    watcher's own next login works (#326, D16)."""
    changes: list[Refusal] = []
    reads: list[str] = []
    refused, server = RefusedLogins(changes.append), Server()
    server.unavailable = "[UNAVAILABLE] Temporary authentication failure."
    log_in = partial(refused.log_in, "work", counted(TAKEN, reads), server.open_session)
    timings = {"unavailable_backoff": 0.02, "max_backoff": 0.05}
    with watching(log_in, tmp_path, **timings) as (_, events):
        events.wait_for(LoginsDown, 3)
        assert "work" not in refused and changes == []
        server.unavailable = None  # Its check of logins is back.
        events.wait_for(Watching)
    assert len(server.logins) >= 4 and len(reads) == len(server.logins)
    assert set(server.logins) == {TAKEN} and changes == [] and "work" not in refused


# --- Whether the last read failed (#266) ---------------------------------------------------------


def test_whether_the_last_read_failed_is_said_from_what_is_kept_reading_nothing() -> None:
    """last_read_failed() says whether the last read of an account's password raised one of the
    errors that say it can't be had, from what #236 keeps of that read, reading nothing and
    keeping nothing more: from a read that raised until a read works, whatever its login meets,
    or the reads are forgotten. A read whose wait is over still counts until a login looks at
    it, as each does before it reads again, so that the TUI's reader, which asks before it opens
    a message again, has the password read no more often than before (#266)."""
    clock, reads = Clock(), []
    refused, server = keeping(clock), Server()
    assert not refused.last_read_failed("work")
    with pytest.raises(CredentialError):
        refused.log_in("work", unreadable(reads), server.open_session)
    assert refused.last_read_failed("work") and not refused.last_read_failed("personal")
    clock.advance(REREAD_AFTER)  # Its wait is over, but no login has looked.
    assert refused.last_read_failed("work") and len(refused._unread) == 1
    with refused.log_in("work", counted(TAKEN, reads), server.open_session):  # Looks, reads.
        pass
    assert not refused.last_read_failed("work")
    with pytest.raises(CredentialError):
        refused.log_in("work", unreadable(reads), server.open_session)
    refused.forget_reads()  # As ctrl+r does.
    assert not refused.last_read_failed("work")
    with pytest.raises(CredentialError):
        refused.log_in("work", unreadable(reads), server.open_session)
    with pytest.raises(LoginRefused):  # A read that works, whose login the server refuses.
        refused.log_in("work", counted(REFUSED, reads), server.open_session, again=True)
    assert not refused.last_read_failed("work")
    clock.advance(1)
    with pytest.raises(CredentialError):  # Raised while the refusal stands.
        refused.log_in("work", unreadable(reads), server.open_session, again=True)
    assert refused.last_read_failed("work")
    clock.advance(REREAD_AFTER)
    assert not refused.refuses("work", counted(TAKEN, reads))  # Looks, reads another.
    assert not refused.last_read_failed("work")
    assert reads == [UNREADABLE, TAKEN, UNREADABLE, UNREADABLE, REFUSED, UNREADABLE, TAKEN]
    assert server.logins == [TAKEN, REFUSED] and "work" in refused
