"""Server auto-detection (#34): the ISPDB, autoconfig, SRV and MX look-ups in order, each
falling through to the next; the answers checked before use; the network's look-ups, each with
a timeout; and ``account add``'s offer of it in a terminal, which saves nothing until the add.

Every look-up here is faked (D14): :class:`FakeLookups` answers from a table, and the tests of
:class:`~mail_archive.autodetect.Internet` put fakes in place of ``http.client`` and dnspython.
"""

import http.client
import io
import ssl
from collections.abc import Mapping, Sequence
from pathlib import Path

import dns.exception
import dns.resolver
import pytest

from mail_archive.autodetect import (
    AUTOCONFIG_PATH,
    ISPDB_HOST,
    MAX_BYTES,
    MX_PROVIDERS,
    TIMEOUT,
    Found,
    Internet,
    LookupFailed,
    asked,
    describe,
    detect,
    domain_of,
)
from mail_archive.cli import main
from mail_archive.config import PRESETS, config_path, default_vault, load_config
from mail_archive.demo.mailbox import DemoMailbox
from tests.conftest import MemoryKeyring
from tests.test_cli import SECRET, Terminal, answer_prompts

#: Each look-up's service, as the user is told it is asked, for example.com.
ASKED = [
    "the Mozilla ISPDB (autoconfig.thunderbird.net)",
    "autoconfig.example.com",
    "DNS for _imaps._tcp.example.com",
    "DNS for example.com's MX records",
]

#: Where the first two look-ups fetch their documents, for example.com.
ISPDB = (ISPDB_HOST, "/v1.1/example.com")
AUTOCONFIG = ("autoconfig.example.com", AUTOCONFIG_PATH)


def document(
    host: str = "imap.example.com",
    port: str = "993",
    socket_type: str = "SSL",
    username: str = "%EMAILADDRESS%",
    *,
    kind: str = "imap",
) -> bytes:
    """A config document, as the ISPDB and autoconfig servers give one, with a POP3 server and
    an SMTP server beside the one asked for, which must be passed over."""
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<clientConfig version="1.1">
  <emailProvider id="example.com">
    <domain>example.com</domain>
    <incomingServer type="pop3">
      <hostname>pop.example.com</hostname><port>995</port><socketType>SSL</socketType>
      <username>%EMAILADDRESS%</username>
    </incomingServer>
    <incomingServer type="{kind}">
      <hostname>{host}</hostname>
      <port>{port}</port>
      <socketType>{socket_type}</socketType>
      <username>{username}</username>
      <authentication>password-cleartext</authentication>
    </incomingServer>
    <outgoingServer type="smtp">
      <hostname>smtp.example.com</hostname><port>465</port><socketType>SSL</socketType>
    </outgoingServer>
  </emailProvider>
</clientConfig>
""".encode()


class FakeLookups:
    """Look-ups answered from tables, recording each one asked; nothing reaches the network.

    A table's value may be a :class:`LookupFailed`, which the look-up raises, as for a timeout.
    A document not in :attr:`pages` is a 404.

    Attributes:
        pages: Each document, by its host and path.
        services: Each name's SRV records.
        exchangers: Each domain's MX records.
        asked: Each look-up made: ``("fetch", host, path)``, ``("srv", name)`` or
            ``("mx", name)``.
    """

    def __init__(
        self,
        pages: Mapping[tuple[str, str], bytes | LookupFailed] | None = None,
        services: Mapping[str, Sequence[tuple[int, int, int, str]] | LookupFailed] | None = None,
        exchangers: Mapping[str, Sequence[tuple[int, str]] | LookupFailed] | None = None,
    ) -> None:
        """Set the answers.

        Args:
            pages: Each document, by its host and path.
            services: Each name's SRV records.
            exchangers: Each domain's MX records.
        """
        self.pages = dict(pages or {})
        self.services = dict(services or {})
        self.exchangers = dict(exchangers or {})
        self.asked: list[tuple[str, ...]] = []

    def fetch(self, host: str, path: str) -> bytes:
        """A document, or a 404."""
        self.asked.append(("fetch", host, path))
        answer = self.pages.get((host, path), LookupFailed("HTTP 404"))
        if isinstance(answer, LookupFailed):
            raise answer
        return answer

    def srv(self, name: str) -> list[tuple[int, int, int, str]]:
        """A name's SRV records, if any."""
        self.asked.append(("srv", name))
        answer = self.services.get(name, [])
        if isinstance(answer, LookupFailed):
            raise answer
        return list(answer)

    def mx(self, name: str) -> list[tuple[int, str]]:
        """A domain's MX records, if any."""
        self.asked.append(("mx", name))
        answer = self.exchangers.get(name, [])
        if isinstance(answer, LookupFailed):
            raise answer
        return list(answer)


def found_by(
    lookups: FakeLookups, email: str = "robin@example.com"
) -> tuple[Found | None, list[str]]:
    """Run auto-detection, recording each service it said it was asking."""
    services: list[str] = []
    return detect(email, lookups, asking=services.append), services


# --- The look-ups, in order -------------------------------------------------------------------


def test_the_ispdb_is_asked_first_and_its_imap_server_taken() -> None:
    """The ISPDB's document gives the server, with the login filled in from the address; its
    POP3 and SMTP servers are passed over, and nothing else is asked."""
    lookups = FakeLookups({ISPDB: document(username="%EMAILLOCALPART%")})
    found, services = found_by(lookups)
    assert found == Found("imap.example.com", 993, "implicit", "robin", "the Mozilla ISPDB")
    assert services == ASKED[:1]
    assert lookups.asked == [("fetch", *ISPDB)]


@pytest.mark.parametrize(
    ("host", "port", "socket_type", "preset"),
    [
        ("imap.gmail.com", "993", "SSL", "gmail"),
        ("IMAP.Mail.Me.Com.", "993", "SSL", "icloud"),  # Names are read in lowercase.
        ("imap.gmail.com", "143", "STARTTLS", None),  # Not the preset's TLS or port.
        ("imap.example.com", "993", "SSL", None),
    ],
)
def test_a_presets_server_names_its_preset(
    host: str, port: str, socket_type: str, preset: str | None
) -> None:
    """A server that is a preset's, with its TLS and port, names that preset."""
    found, _ = found_by(FakeLookups({ISPDB: document(host, port, socket_type)}))
    assert found is not None and found.preset == preset


def test_the_providers_own_autoconfig_comes_next() -> None:
    """With nothing in the ISPDB, autoconfig.<domain> is asked, for its document's server."""
    lookups = FakeLookups({AUTOCONFIG: document("mail.example.com", "143", "STARTTLS")})
    found, services = found_by(lookups)
    assert found == Found(
        "mail.example.com", 143, "starttls", "robin@example.com", "autoconfig.example.com"
    )
    assert services == ASKED[:2]
    assert lookups.asked == [("fetch", *ISPDB), ("fetch", *AUTOCONFIG)]


def test_srv_records_come_next_in_rfc_2782s_order() -> None:
    """Then the _imaps._tcp SRV records: the lowest priority, then the heaviest weight."""
    records = [(10, 50, 993, "backup.example.com"), (0, 5, 993, "b.example.com")]
    records.append((0, 20, 9993, "a.example.com"))
    lookups = FakeLookups(services={"_imaps._tcp.example.com": records})
    found, services = found_by(lookups)
    assert found == Found("a.example.com", 9993, "implicit", None, "DNS (_imaps._tcp.example.com)")
    assert services == ASKED[:3]


@pytest.mark.parametrize(
    ("exchanger", "preset"),
    [
        ("aspmx.l.google.com", "gmail"),
        ("alt2.aspmx.l.google.com.", "gmail"),
        ("ASPMX2.GOOGLEMAIL.COM", "gmail"),
        ("mx01.mail.icloud.com", "icloud"),
        ("in1-smtp.messagingengine.com", "fastmail"),
        ("mx1.forwardemail.net", "forward-email"),
    ],
)
def test_mx_records_of_a_known_provider_give_its_preset(exchanger: str, preset: str) -> None:
    """Last, the MX records: a known provider's mail exchanger gives its preset's server, and
    its login for the address."""
    lookups = FakeLookups(exchangers={"example.com": [(10, exchanger)]})
    found, services = found_by(lookups)
    known = PRESETS[preset]
    assert found == Found(
        known.host or "",
        993,
        "implicit",
        known.username_for("robin@example.com"),
        "DNS (example.com's MX records)",
        preset,
    )
    assert services == ASKED


def test_the_most_preferred_known_exchanger_counts() -> None:
    """MX records are read most preferred first; one of another provider is passed over."""
    exchangers = [(30, "mx01.mail.icloud.com"), (20, "mx.other.example"), (10, "smtp.google.com")]
    found, _ = found_by(FakeLookups(exchangers={"example.com": exchangers}))
    assert found is not None and found.preset == "gmail"


def test_an_unknown_domain_falls_back_to_manual_entry() -> None:
    """With nothing found anywhere, nothing is proposed: each look-up was asked, in order, and
    the user gives the server."""
    exchangers = {"example.com": [(10, "mx.unknown-provider.example"), (0, ".")]}
    lookups = FakeLookups(
        services={"_imaps._tcp.example.com": [(0, 0, 0, ".")]}, exchangers=exchangers
    )
    found, services = found_by(lookups)
    assert found is None
    assert services == ASKED
    assert lookups.asked == [
        ("fetch", *ISPDB),
        ("fetch", *AUTOCONFIG),
        ("srv", "_imaps._tcp.example.com"),
        ("mx", "example.com"),
    ]


@pytest.mark.parametrize("failing", range(3))
def test_a_failed_look_up_falls_through_to_the_next(failing: int) -> None:
    """A look-up that times out, or fails another way, is passed over for the next."""
    timeout = LookupFailed("TimeoutError")
    answers = [
        FakeLookups({ISPDB: timeout, AUTOCONFIG: document("found.example.com")}),
        FakeLookups(
            {ISPDB: timeout, AUTOCONFIG: timeout},
            services={"_imaps._tcp.example.com": [(0, 0, 993, "found.example.com")]},
        ),
        FakeLookups(
            {ISPDB: timeout, AUTOCONFIG: timeout},
            services={"_imaps._tcp.example.com": LookupFailed("LifetimeTimeout")},
            exchangers={"example.com": [(10, "aspmx.l.google.com")]},
        ),
    ]
    found, services = found_by(answers[failing])
    assert found is not None
    assert found.host == ("imap.gmail.com" if failing == 2 else "found.example.com")
    assert services == ASKED[: failing + 2]


def test_an_mx_look_up_that_fails_finds_nothing() -> None:
    """The last look-up failing leaves nothing found."""
    found, services = found_by(
        FakeLookups(exchangers={"example.com": LookupFailed("NoNameservers")})
    )
    assert found is None
    assert services == ASKED


def test_a_stop_ends_before_the_next_look_up() -> None:
    """Asked to stop, detection asks nothing more."""
    lookups = FakeLookups()
    stops = iter([False, True])
    assert detect("robin@example.com", lookups, stopping=lambda: next(stops)) is None
    assert lookups.asked == [("fetch", *ISPDB)]


# --- Answers that can't be used ---------------------------------------------------------------


@pytest.mark.parametrize(
    "answer",
    [
        document(socket_type="plain"),  # No TLS: never offered.
        document(port="0"),
        document(port="99999"),
        document(port="993a"),
        document(port="9" * 4301),  # Too long for int(), which reads at most 4,300 digits.
        document(kind="pop3"),
        document(host="imap.example.com/admin"),
        document(host="imap example.com"),
        document(host="-imap.example.com"),
        document(host="localhost"),
        document(host="imap" + chr(0x202E) + ".example.com"),
        document(host="imap" + chr(0x1B) + "[31m.example.com"),
        b"<html><body>Sign in to this network</body></html>",
        b"not a document",
        b'<?xml version="1.0"?><clientConfig xmlns="urn:other"/>',
        b'<?xml version="1.0" encoding="no-such-codec"?><clientConfig/>',  # LookupError.
        b'<?xml version="1.0" encoding="shift_jis"?><clientConfig/>',  # Multi-byte: ValueError.
    ],
)
def test_a_document_this_app_cant_use_falls_through(answer: bytes) -> None:
    """A server without TLS, with a port or a host name that isn't one, or a document that
    isn't a config document this app can read, is passed over: the next look-up is asked."""
    lookups = FakeLookups({ISPDB: answer, AUTOCONFIG: document("next.example.com")})
    found, _ = found_by(lookups)
    assert found is not None and found.host == "next.example.com"


@pytest.mark.parametrize(
    ("template", "login"),
    [
        ("%EMAILADDRESS%", "robin@example.com"),
        ("%EMAILLOCALPART%", "robin"),
        ("%EMAILLOCALPART%@%EMAILDOMAIN%", "robin@example.com"),
        ("mail-%EMAILLOCALPART%", "mail-robin"),
        ("%REALNAME%", None),  # Not one this app can fill in.
        ("", None),
        ("robin" + chr(0x202E), None),  # Wouldn't print as itself (D20).
    ],
)
def test_a_documents_login_is_filled_in_or_left_to_the_default(
    template: str, login: str | None
) -> None:
    """The login's template is filled in from the address, as Thunderbird fills it in; one
    that can't be, or that wouldn't print as itself, leaves the default to apply."""
    found, _ = found_by(FakeLookups({ISPDB: document(username=template)}))
    assert found is not None and found.username == login


def test_a_host_template_takes_the_domain() -> None:
    """A host name may hold the domain, as ``imap.%EMAILDOMAIN%``."""
    found, _ = found_by(FakeLookups({ISPDB: document(host="imap.%EMAILDOMAIN%")}))
    assert found is not None and found.host == "imap.example.com"


@pytest.mark.parametrize(
    "records",
    [
        [(0, 0, 0, ".")],  # RFC 2782: decidedly no such service here.
        [(0, 0, 993, "imap.example.com/x")],
        [(0, 0, 0, "imap.example.com")],
        [(0, 0, 70000, "imap.example.com")],
    ],
)
def test_srv_records_this_app_cant_use_fall_through(
    records: list[tuple[int, int, int, str]],
) -> None:
    """An SRV record that says there's no service, or names no host or port, is passed over."""
    exchangers = {"example.com": [(10, "aspmx.l.google.com")]}
    lookups = FakeLookups(services={"_imaps._tcp.example.com": records}, exchangers=exchangers)
    found, _ = found_by(lookups)
    assert found is not None and found.preset == "gmail"


def test_entity_attacks_are_refused_and_expand_nothing() -> None:
    """A document with an entity bomb, or an external entity naming a file, is refused by the
    parser rather than expanded or read; the next look-up is asked."""
    entities = "".join(f'<!ENTITY e{n} "{(f"&e{n - 1};" if n else "ha") * 10}">' for n in range(10))
    bomb = f"<?xml version='1.0'?><!DOCTYPE c [{entities}]><clientConfig>&e9;</clientConfig>"
    external = (
        "<?xml version='1.0'?><!DOCTYPE c [<!ENTITY x SYSTEM 'file:///etc/passwd'>]>"
        "<clientConfig><emailProvider><incomingServer type='imap'><hostname>imap.example.com"
        "</hostname><port>993</port><socketType>SSL</socketType><username>&x;</username>"
        "</incomingServer></emailProvider></clientConfig>"
    )
    for answer in (bomb, external):
        lookups = FakeLookups({ISPDB: answer.encode(), AUTOCONFIG: document("next.example.com")})
        found, services = found_by(lookups)
        assert found is not None and found.host == "next.example.com"
        assert services == ASKED[:2]


# --- Addresses --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("email", "domain"),
    [
        ("robin@example.com", "example.com"),
        ("  Robin.Ashdown@Mail.Example.COM. ", "mail.example.com"),
        ("first@last@example.com", "example.com"),
        ("robin@xn--bcher-kva.example", "xn--bcher-kva.example"),
    ],
)
def test_the_domain_looked_up_is_the_addresses(email: str, domain: str) -> None:
    """The domain is the part after the last ``@``, in lowercase, without a final dot."""
    assert domain_of(email) == domain


@pytest.mark.parametrize(
    "email",
    [
        "robin",
        "@example.com",
        "robin@",
        "robin@localhost",
        "robin@example.com/v1.1/other",  # Would ask for another path.
        "robin@example.com?x",
        "robin@example.com#x",
        "robin@exa mple.com",
        "robin@exa_mple.com",
        "robin@-example.com",
        "robin@bücher.example",  # Not ASCII: give it in its xn-- form.
        "robin@" + "a" * 64 + ".example",
    ],
)
def test_an_address_whose_domain_cant_be_looked_up_is_refused(email: str) -> None:
    """Only a host name of ASCII letters, digits and hyphens is looked up, so an address can't
    make a look-up ask for another path or host."""
    with pytest.raises(ValueError, match="give an address such as me@example.com"):
        domain_of(email)
    with pytest.raises(ValueError):
        detect(email, FakeLookups())


def test_what_detection_asks_and_finds_is_said_plainly() -> None:
    """The services named before asking, and a found server as the connection test names one."""
    assert asked("example.com") == "the Mozilla ISPDB, autoconfig.example.com and DNS"
    tls = Found("imap.example.com", 993, "implicit", None, "the Mozilla ISPDB")
    assert describe(tls) == "imap.example.com:993 with TLS"
    starttls = Found("mail.example.com", 143, "starttls", None, "autoconfig.example.com")
    assert describe(starttls) == "mail.example.com:143 with STARTTLS"


def test_every_mx_provider_is_a_preset_with_a_server() -> None:
    """The MX table names presets that have a server, and implicit TLS on 993 is theirs."""
    assert MX_PROVIDERS
    for key in MX_PROVIDERS:
        assert PRESETS[key].host


# --- The network's look-ups, faked below http.client and dnspython ----------------------------


class FakeResponse:
    """An HTTP response with a status and a body."""

    def __init__(self, status: int, body: bytes) -> None:
        """Make it."""
        self.status = status
        self._body = io.BytesIO(body)

    def read(self, amount: int) -> bytes:
        """Read up to an amount of the body."""
        return self._body.read(amount)


class FakeConnection:
    """An HTTPS connection that answers from a class attribute, recording what it was given."""

    answer: FakeResponse | Exception = FakeResponse(200, b"<clientConfig/>")
    made: list[FakeConnection] = []

    def __init__(self, host: str, *, timeout: float, context: ssl.SSLContext) -> None:
        """Record the connection's settings."""
        self.host, self.timeout, self.context = host, timeout, context
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.closed = False
        FakeConnection.made.append(self)

    def request(self, method: str, path: str, headers: dict[str, str]) -> None:
        """Record the request."""
        self.requests.append((method, path, headers))

    def getresponse(self) -> FakeResponse:
        """Answer, or fail."""
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    def close(self) -> None:
        """Record the close."""
        self.closed = True


@pytest.fixture
def connection(monkeypatch: pytest.MonkeyPatch) -> type[FakeConnection]:
    """Put a fake HTTPS connection in http.client's place."""
    FakeConnection.made = []
    monkeypatch.setattr(http.client, "HTTPSConnection", FakeConnection)
    return FakeConnection


def test_a_fetch_is_verified_https_with_a_timeout(connection: type[FakeConnection]) -> None:
    """A document comes over HTTPS that checks the certificate and the host name, with the
    timeout, asking for the path and giving no address; the connection is closed after."""
    connection.answer = FakeResponse(200, b"<clientConfig/>")
    assert Internet().fetch(ISPDB_HOST, "/v1.1/example.com") == b"<clientConfig/>"
    (made,) = connection.made
    assert (made.host, made.timeout) == (ISPDB_HOST, TIMEOUT)
    assert made.context.verify_mode == ssl.CERT_REQUIRED and made.context.check_hostname
    ((method, path, headers),) = made.requests
    assert (method, path) == ("GET", "/v1.1/example.com")
    assert set(headers) == {"User-Agent", "Accept"} and "@" not in str(headers)
    assert made.closed


@pytest.mark.parametrize(
    ("answer", "why"),
    [
        (FakeResponse(404, b"Not Found"), "HTTP 404"),
        (FakeResponse(301, b""), "HTTP 301"),  # A redirect would reach a service nobody named.
        (FakeResponse(200, b"x" * (MAX_BYTES + 1)), "longer than"),
        (TimeoutError("timed out"), "TimeoutError"),
        (ssl.SSLCertVerificationError("bad certificate"), "SSLCertVerificationError"),
        (http.client.RemoteDisconnected("closed"), "RemoteDisconnected"),
        (OSError("no such host"), "OSError"),
    ],
)
def test_a_fetch_that_doesnt_get_a_document_fails(
    connection: type[FakeConnection], answer: FakeResponse | Exception, why: str
) -> None:
    """Another answer than 200, one too long, a timeout or a bad certificate fails the look-up,
    and the connection is closed all the same."""
    connection.answer = answer
    with pytest.raises(LookupFailed, match=why):
        Internet().fetch("autoconfig.example.com", AUTOCONFIG_PATH)
    assert all(made.closed for made in connection.made)


class FakeResolver:
    """A DNS resolver that answers from a class attribute, recording each query."""

    answer: list[object] | Exception = []
    queries: list[tuple[str, str, float | None, bool]] = []

    def resolve(
        self, name: str, kind: str, *, lifetime: float | None, raise_on_no_answer: bool
    ) -> list[object]:
        """Record the query, and answer or fail."""
        FakeResolver.queries.append((name, kind, lifetime, raise_on_no_answer))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.fixture
def resolver(monkeypatch: pytest.MonkeyPatch) -> type[FakeResolver]:
    """Put a fake resolver in dnspython's place."""
    FakeResolver.queries = []
    monkeypatch.setattr(dns.resolver, "Resolver", FakeResolver)
    return FakeResolver


def test_dns_is_asked_with_a_timeout_for_absolute_names(resolver: type[FakeResolver]) -> None:
    """SRV and MX queries have the timeout as their lifetime, and absolute names, so that no
    search domain is tried; their records come back as text."""
    import dns.rdata

    resolver.answer = [dns.rdata.from_text("IN", "SRV", "0 5 993 imap.example.com.")]
    assert Internet().srv("_imaps._tcp.example.com") == [(0, 5, 993, "imap.example.com")]
    resolver.answer = [dns.rdata.from_text("IN", "MX", "10 aspmx.l.google.com.")]
    assert Internet().mx("example.com") == [(10, "aspmx.l.google.com")]
    resolver.answer = [dns.rdata.from_text("IN", "SRV", "0 0 0 .")]
    assert Internet().srv("_imaps._tcp.example.com") == [(0, 0, 0, ".")]
    assert resolver.queries == [
        ("_imaps._tcp.example.com.", "SRV", TIMEOUT, False),
        ("example.com.", "MX", TIMEOUT, False),
        ("_imaps._tcp.example.com.", "SRV", TIMEOUT, False),
    ]


@pytest.mark.parametrize(
    ("error", "why"),
    [
        (dns.resolver.LifetimeTimeout(timeout=5.0, errors=[]), "LifetimeTimeout"),
        (dns.resolver.NoNameservers(), "NoNameservers"),
        (dns.resolver.NoResolverConfiguration(), "NoResolverConfiguration"),
        (dns.exception.DNSException(), "DNSException"),
        (OSError("network is unreachable"), "OSError"),
    ],
)
def test_dns_that_doesnt_answer_fails_the_look_up(
    resolver: type[FakeResolver], error: Exception, why: str
) -> None:
    """A timeout, or DNS that can't be asked, fails the look-up."""
    resolver.answer = error
    with pytest.raises(LookupFailed, match=why):
        Internet().mx("example.com")


def test_a_name_that_doesnt_exist_has_no_records(resolver: type[FakeResolver]) -> None:
    """NXDOMAIN is no records, not a failure."""
    resolver.answer = dns.resolver.NXDOMAIN()
    assert Internet().srv("_imaps._tcp.example.com") == []


def test_no_test_reaches_the_network(no_lookups: list[str]) -> None:
    """The suite's guard refuses an HTTPS connection and a DNS resolver alike (D14)."""
    for look_up in (
        lambda: Internet().fetch(ISPDB_HOST, "/v1.1/example.com"),
        lambda: Internet().mx("example.com"),
    ):
        with pytest.raises(AssertionError, match="reached the network"):
            look_up()
    assert len(no_lookups) == 2
    no_lookups.clear()  # Else the guard fails this test as it ends.


def test_a_demo_run_looks_nothing_up(tmp_path: Path) -> None:
    """The demo's backends have no look-ups, so a demo run offers no auto-detection (D12)."""
    assert DemoMailbox(tmp_path / "demo").backends.lookups is None


# --- account add, in a terminal ---------------------------------------------------------------


@pytest.fixture(autouse=True)
def no_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run commands as a script would, even under ``pytest -s``, unless a test answers prompts."""
    monkeypatch.setattr("sys.stdin", io.StringIO())


@pytest.fixture
def typed_password(monkeypatch: pytest.MonkeyPatch) -> None:
    """Answer the hidden password prompt with SECRET."""
    monkeypatch.setattr("getpass.getpass", lambda prompt="": SECRET)


@pytest.fixture
def lookups(monkeypatch: pytest.MonkeyPatch) -> FakeLookups:
    """A run of your own's look-ups, answered from tables: example.com has an SRV record."""
    fake = FakeLookups(services={"_imaps._tcp.example.com": [(0, 0, 993, "imap.example.com")]})
    monkeypatch.setattr("mail_archive.cli.Internet", lambda: fake)
    return fake


#: Answers to account add's prompts for robin@example.com, up to the look-up's question.
UP_TO_THE_QUESTION = ["", "robin@example.com", "work", ""]  # Custom; the address; id; name.


@pytest.mark.usefixtures("typed_password")
def test_account_add_offers_to_look_the_server_up_and_offers_what_it_found(
    lookups: FakeLookups,
    memory_keyring: MemoryKeyring,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """For a custom provider, account add names what a look-up asks, asks before asking it,
    says each service as it asks, and offers what it found as each answer's default."""
    prompts = answer_prompts(monkeypatch, *UP_TO_THE_QUESTION, *[""] * 7)
    assert main(["account", "add"]) == 0
    assert prompts[4:9] == [
        "Look up example.com's server? It asks the Mozilla ISPDB, autoconfig.example.com and "
        "DNS (yes, no) [yes]: ",
        "IMAP server [imap.example.com]: ",
        "TLS: implicit or starttls [implicit]: ",
        "Port [993]: ",
        "Username [robin@example.com]: ",
    ]
    out = capsys.readouterr().out
    for service in ASKED[:3]:
        assert f"  Asking {service}…\n" in out
    assert "Found by DNS (_imaps._tcp.example.com): imap.example.com:993 with TLS." in out
    (account,) = load_config(config_path(), default_vault=default_vault()).accounts
    assert (account.host, account.port, account.tls) == ("imap.example.com", 993, "implicit")
    assert memory_keyring.passwords == {("mail-archive", "work"): SECRET}


@pytest.mark.usefixtures("typed_password")
def test_saying_no_skips_the_look_up(lookups: FakeLookups, monkeypatch: pytest.MonkeyPatch) -> None:
    """Answering no asks nothing, and the server is asked for as before."""
    answers = [*UP_TO_THE_QUESTION, "no", "mail.example.com", *[""] * 5]
    prompts = answer_prompts(monkeypatch, *answers)
    assert main(["account", "add"]) == 0
    assert lookups.asked == []
    assert prompts[5] == "IMAP server: "


def test_nothing_is_saved_before_the_add_ends(
    lookups: FakeLookups, monkeypatch: pytest.MonkeyPatch, memory_keyring: MemoryKeyring
) -> None:
    """What a look-up found is only a proposal: Ctrl-C at the first answer it proposed saves
    nothing."""
    replies = iter([*UP_TO_THE_QUESTION, ""])  # Up to yes, look it up.

    def typing(prompt: str = "") -> str:
        if prompt.startswith("IMAP server"):
            raise KeyboardInterrupt
        return next(replies)

    monkeypatch.setattr("sys.stdin", Terminal())
    monkeypatch.setattr("builtins.input", typing)
    assert main(["account", "add"]) == 130
    assert lookups.asked  # It looked the server up,
    assert not config_path().exists()  # but wrote nothing,
    assert memory_keyring.passwords == {}  # and kept no password.


@pytest.mark.usefixtures("typed_password")
def test_a_presets_server_found_gives_its_hint(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A server found to be a preset's, as Gmail's by the MX records, gets the preset's hint
    before the password, as choosing the preset would."""
    fake = FakeLookups(exchangers={"example.com": [(5, "smtp.google.com")]})
    monkeypatch.setattr("mail_archive.cli.Internet", lambda: fake)
    answer_prompts(monkeypatch, *UP_TO_THE_QUESTION, *[""] * 7)
    assert main(["account", "add"]) == 0
    out = capsys.readouterr().out
    assert "Found by DNS (example.com's MX records): imap.gmail.com:993 with TLS." in out
    assert "Gmail needs an app password" in out


@pytest.mark.usefixtures("typed_password")
def test_nothing_is_looked_up_without_a_terminal_or_given_a_server(
    lookups: FakeLookups, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A script's add, which can't confirm a proposal, looks nothing up and still needs
    --host; nor does a terminal's add that names its server or its preset."""
    assert main(["account", "add", "--id", "work", "--email", "robin@example.com"]) == 2
    answer_prompts(monkeypatch, "", "robin@example.com", "work", *[""] * 6)
    assert main(["account", "add", "--host", "mail.example.com"]) == 0
    answer_prompts(monkeypatch, "robin@example.com", "home", "", "", "", "")
    assert main(["account", "add", "--preset", "fastmail"]) == 0
    assert lookups.asked == []
