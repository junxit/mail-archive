"""Server auto-detection (#34): finding an email address's IMAP server, for the user to check
before adding the account.

**The look-ups,** tried in this order until one finds a server:

1. the Mozilla ISPDB, ``https://autoconfig.thunderbird.net/v1.1/<domain>``;
2. the provider's own ``https://autoconfig.<domain>/mail/config-v1.1.xml``;
3. DNS: the RFC 6186 SRV record ``_imaps._tcp.<domain>``;
4. DNS: the domain's MX records, when they name a provider of :data:`MX_PROVIDERS`, which
   gives that provider's preset.

A look-up that fails, times out or finds nothing falls through to the next; when none finds a
server, :func:`detect` returns None, and the user gives the server by hand.

**Privacy (D16).** Nothing here runs unless the user starts it: the add-account screen's Look
up button, or ``account add``'s question in a terminal. Those name what is asked before asking
(:func:`asked`), and each step's service as it is asked. The first two look-ups send only the
domain, never the address, over HTTPS with the certificate checked; a redirect, which would
reach a service nobody named, counts as a failed look-up. DNS goes to the system's DNS servers.

**Only a proposal.** :func:`detect` saves nothing and changes nothing on any server (D9): the
form, or the prompts, show what it found, and nothing is saved until the user adds the account,
whose connection test still runs through the read-only session.

**Untrusted answers (D20).** What a server or DNS says is checked before it is used: a host
must be a valid host name, a port a number from 1 to 65535, and a login must print as itself
(``safe_line()``). Anything else in an answer is skipped. Config documents are parsed by
ElementTree from at most :data:`MAX_BYTES`; its expat (2.9.0 with Python 3.15.2) refuses the
entity expansions that would blow one up, and fetches no external entities.

**Where the look-ups go** is a :class:`Lookups`: :class:`Internet` for a run of your own, the
only code under ``src/`` that may open HTTPS connections or ask DNS (see
``tests/core/test_no_unguarded_io.py``); tests give fakes. A demo run has none, and offers no
auto-detection (D12).

Typical usage example:

    found = detect("robin@example.com", Internet(), asking=lambda service: print(service))
    if found is not None:
        print(found.host, found.port, found.tls)
"""

import http.client
import logging
import re
import ssl
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Protocol
from xml.etree import ElementTree

from mail_archive import __version__
from mail_archive.config import PRESETS, TlsMode
from mail_archive.core.text import safe_line

logger = logging.getLogger(__name__)

#: The Mozilla ISPDB's server, which Thunderbird asks too.
ISPDB_HOST = "autoconfig.thunderbird.net"

#: Where a provider's own server keeps its config document, under ``autoconfig.<domain>``.
AUTOCONFIG_PATH = "/mail/config-v1.1.xml"

#: How long a look-up may wait on the network, in seconds: for each connection, read and DNS
#: query.
TIMEOUT = 5.0

#: The most a config document may hold, in bytes: one is a few kilobytes.
MAX_BYTES = 256 * 1024

#: The MX host names of the providers whose servers a domain's MX records point to, by preset:
#: an MX record of ``aspmx.l.google.com`` means Gmail. Yahoo's business mail, which uses another
#: server than the preset's, is left out.
MX_PROVIDERS: Mapping[str, tuple[str, ...]] = {
    "gmail": ("google.com", "googlemail.com"),
    "icloud": ("mail.icloud.com",),
    "fastmail": ("messagingengine.com",),
    "forward-email": ("forwardemail.net",),
}

#: The TLS mode of each ``socketType`` a config document may give; ``plain`` isn't one.
_SOCKET_TYPES: Mapping[str, TlsMode] = {"SSL": "implicit", "STARTTLS": "starttls"}

#: A host name: dot-separated labels of letters, digits and hyphens, at least two of them.
_HOSTNAME = re.compile(
    r"(?=.{1,253}\Z)(?:(?!-)[a-z0-9-]{1,63}(?<!-)\.)+(?!-)[a-z0-9-]{1,63}(?<!-)", re.ASCII
)


class LookupFailed(Exception):
    """A look-up couldn't get an answer: no such host, an error, a timeout or a redirect."""


class Lookups(Protocol):
    """Where auto-detection's look-ups go: the network (:class:`Internet`), or a test's fakes."""

    def fetch(self, host: str, path: str) -> bytes:
        """Fetch a document over HTTPS, following no redirect.

        Args:
            host: The server, such as ``autoconfig.thunderbird.net``.
            path: The path on it, such as ``/v1.1/example.com``.

        Returns:
            The body of a ``200 OK`` answer.

        Raises:
            LookupFailed: If there's no such host, the answer is another one, or it took too
                long.
        """
        ...

    def srv(self, name: str) -> list[tuple[int, int, int, str]]:
        """Look up a name's SRV records.

        Args:
            name: The name, such as ``_imaps._tcp.example.com``.

        Returns:
            Each record's priority, weight, port and target, the target without its final dot:
            ``.`` for one that says there is no such service. None at all when there is no
            such name, or it has none.

        Raises:
            LookupFailed: If DNS doesn't answer in time, or can't be asked.
        """
        ...

    def mx(self, name: str) -> list[tuple[int, str]]:
        """Look up a domain's MX records.

        Args:
            name: The domain.

        Returns:
            Each record's preference and mail exchanger, without its final dot; none at all
            when there is no such name, or it has none.

        Raises:
            LookupFailed: If DNS doesn't answer in time, or can't be asked.
        """
        ...


@dataclass(frozen=True, slots=True)
class Found:
    """An IMAP server auto-detection found for an address, for the user to check.

    Attributes:
        host: The server: a valid host name, in lowercase.
        port: Its port.
        tls: How the connection is encrypted.
        username: The login that the answer gives for the address, which prints as itself;
            None when it gives none, and the usual default applies.
        source: What answered, for messages: ``the Mozilla ISPDB``, ``autoconfig.example.com``,
            ``DNS (_imaps._tcp.example.com)`` or ``DNS (example.com's MX records)``.
        preset: The provider whose server it is, by its name in
            :data:`~mail_archive.config.PRESETS`; None for another server.
    """

    host: str
    port: int
    tls: TlsMode
    username: str | None
    source: str
    preset: str | None = None


def domain_of(email: str) -> str:
    """Return the domain to look an address's server up by.

    Args:
        email: The address, such as ``robin@example.com``.

    Returns:
        Its domain, in lowercase, without a final dot.

    Raises:
        ValueError: If it isn't an address whose domain is a host name of ASCII letters,
            digits and hyphens, as ``example.com`` is, with a part before the ``@``.
    """
    local, at, domain = email.strip().rpartition("@")
    domain = domain.rstrip(".").lower()
    if not at or not local or not _HOSTNAME.fullmatch(domain):
        raise ValueError("give an address such as me@example.com to look its server up")
    return domain


def asked(domain: str) -> str:
    """Say what auto-detection asks about a domain, before it asks (D16).

    Args:
        domain: The domain, or a stand-in for it, such as ``<domain>``.

    Returns:
        Such as ``the Mozilla ISPDB, autoconfig.example.com and DNS``.
    """
    return f"the Mozilla ISPDB, autoconfig.{domain} and DNS"


def describe(found: Found) -> str:
    """Say where a found server is, as the connection test says where it logged in.

    Args:
        found: The server.

    Returns:
        Such as ``imap.example.com:993 with TLS``.
    """
    return f"{found.host}:{found.port} with {'TLS' if found.tls == 'implicit' else 'STARTTLS'}"


def detect(
    email: str,
    lookups: Lookups,
    *,
    asking: Callable[[str], object] | None = None,
    stopping: Callable[[], bool] | None = None,
) -> Found | None:
    """Find an address's IMAP server: ask each look-up in turn, until one finds it.

    Args:
        email: The address.
        lookups: Where the look-ups go.
        asking: Told each service as it is asked, such as ``the Mozilla ISPDB
            (autoconfig.thunderbird.net)``, for the user to see (D16).
        stopping: Asked before each look-up whether to stop.

    Returns:
        The server the first look-up to find one found; None when none found one, or when
        asked to stop.

    Raises:
        ValueError: If the address's domain can't be looked up (:func:`domain_of`).
    """
    domain = domain_of(email)
    autoconfig = f"autoconfig.{domain}"
    srv = f"_imaps._tcp.{domain}"
    steps: tuple[tuple[str, str, Callable[[], Found | None]], ...] = (
        (
            "the ISPDB",
            f"the Mozilla ISPDB ({ISPDB_HOST})",
            lambda: _from_config(
                lookups.fetch(ISPDB_HOST, f"/v1.1/{domain}"), email, domain, "the Mozilla ISPDB"
            ),
        ),
        (
            "autoconfig",
            autoconfig,
            lambda: _from_config(
                lookups.fetch(autoconfig, AUTOCONFIG_PATH), email, domain, autoconfig
            ),
        ),
        ("SRV", f"DNS for {srv}", lambda: _from_srv(lookups.srv(srv), f"DNS ({srv})")),
        (
            "MX",
            f"DNS for {domain}'s MX records",
            lambda: _from_mx(lookups.mx(domain), email, f"DNS ({domain}'s MX records)"),
        ),
    )
    for kind, service, find in steps:
        if stopping is not None and stopping():
            return None
        if asking is not None:
            asking(service)
        try:
            found = find()
        except LookupFailed as error:
            # The kind of look-up and why, never the domain, which can name the user (D16).
            logger.info("auto-detection: %s failed: %s", kind, error)
            continue
        if found is not None:
            logger.info("auto-detection: %s found the server", kind)
            return found
        logger.info("auto-detection: %s found no server", kind)
    return None


def _from_config(document: bytes, email: str, domain: str, source: str) -> Found | None:
    """Read the first IMAP server of a config document that this app can use: one with TLS,
    whose host name, port and login are valid."""
    try:
        # Safe without defusedxml: the expat Python 3.15.2 ships refuses entity expansions that
        # amplify the input, ElementTree fetches no external entity, and the input is at most
        # MAX_BYTES (tests/test_autodetect.py tries both attacks).
        root = ElementTree.fromstring(document)  # noqa: S314
    except ElementTree.ParseError, LookupError, ValueError:
        # Also an XML declaration naming an encoding Python doesn't know (LookupError), or a
        # multi-byte one, which expat can't read (ValueError).
        raise LookupFailed("not a config document") from None
    if root.tag != "clientConfig":
        return None
    for server in root.iterfind("emailProvider/incomingServer"):
        if server.get("type") != "imap":
            continue
        tls = _SOCKET_TYPES.get(_text(server, "socketType").upper())
        host = _hostname(_fill_in(_text(server, "hostname"), email, domain))
        port = _port(_text(server, "port"))
        if tls is None or host is None or port is None:
            continue
        return _found(host, port, tls, _login(_text(server, "username"), email, domain), source)
    return None


def _from_srv(records: Iterable[tuple[int, int, int, str]], source: str) -> Found | None:
    """Pick the SRV record to use, by RFC 2782's order: the lowest priority, then the heaviest
    weight; a target of ``.`` says there's no such service."""
    usable = [record for record in records if record[3] != "."]
    if not usable:
        return None
    _, _, port, target = min(usable, key=lambda record: (record[0], -record[1]))
    host = _hostname(target)
    if host is None or not 1 <= port <= 65535:
        return None
    return _found(host, port, "implicit", None, source)


def _from_mx(records: Iterable[tuple[int, str]], email: str, source: str) -> Found | None:
    """Map a domain's mail exchangers, most preferred first, to the first known provider."""
    for _, exchange in sorted(records):
        name = exchange.rstrip(".").lower()
        for key, suffixes in MX_PROVIDERS.items():
            if any(name == suffix or name.endswith(f".{suffix}") for suffix in suffixes):
                preset = PRESETS[key]
                host = preset.host or ""
                return Found(host, 993, "implicit", preset.username_for(email), source, key)
    return None


def _found(host: str, port: int, tls: TlsMode, username: str | None, source: str) -> Found:
    """Make the result, naming the preset whose server it is: a preset's is its host, with
    implicit TLS on port 993."""
    preset = next(
        (
            key
            for key, each in PRESETS.items()
            if each.host == host and tls == "implicit" and port == 993
        ),
        None,
    )
    return Found(host, port, tls, username, source, preset)


def _text(element: ElementTree.Element, tag: str) -> str:
    """A child element's text, stripped; empty when there's no such child."""
    return (element.findtext(tag) or "").strip()


def _fill_in(template: str, email: str, domain: str) -> str:
    """Put the address into a config document's template, as Thunderbird does."""
    local = email.strip().rpartition("@")[0]
    return (
        template.replace("%EMAILADDRESS%", email.strip())
        .replace("%EMAILLOCALPART%", local)
        .replace("%EMAILDOMAIN%", domain)
    )


def _hostname(text: str) -> str | None:
    """A host name from an answer, in lowercase without a final dot; None if it isn't one."""
    name = text.strip().rstrip(".").lower()
    return name if _HOSTNAME.fullmatch(name) else None


def _port(text: str) -> int | None:
    """A port from a config document, of at most five digits; None if it isn't one."""
    if len(text) > 5 or not (text.isascii() and text.isdigit()):
        return None  # Checked before int(), which refuses a number of over 4,300 digits.
    port = int(text)
    return port if 1 <= port <= 65535 else None


def _login(template: str, email: str, domain: str) -> str | None:
    """The login a config document gives for an address; None when it gives none this app can
    fill in, or one that wouldn't print as itself (D20)."""
    login = _fill_in(template, email, domain)
    if not login or "%" in login or safe_line(login) != login:
        return None
    return login


class Internet:
    """The look-ups on the network, for a run of your own: HTTPS with the certificate and host
    name checked, and DNS through the system's DNS servers, each with a timeout.

    The HTTPS connection's host name is resolved by the system, as for every connection, so
    the system resolver's own timeout applies to that part.

    Attributes:
        timeout: How long each connection, read and DNS query may wait, in seconds.
    """

    def __init__(self, timeout: float = TIMEOUT) -> None:
        """Set the timeout.

        Args:
            timeout: How long each connection, read and DNS query may wait, in seconds.
        """
        self.timeout = timeout

    def fetch(self, host: str, path: str) -> bytes:
        """Fetch a document over HTTPS, following no redirect (:meth:`Lookups.fetch`).

        Args:
            host: The server.
            path: The path on it.

        Returns:
            The body of a ``200 OK`` answer, of at most :data:`MAX_BYTES`.

        Raises:
            LookupFailed: If there's no such host, the certificate isn't valid for it, the
                answer is another one or too long, or it took too long.
        """
        connection = http.client.HTTPSConnection(
            host, timeout=self.timeout, context=ssl.create_default_context()
        )
        try:
            connection.request(
                "GET",
                path,
                headers={"User-Agent": f"mail-archive/{__version__}", "Accept": "text/xml"},
            )
            response = connection.getresponse()
            if response.status != 200:
                raise LookupFailed(f"HTTP {response.status}")
            body = response.read(MAX_BYTES + 1)
        except (OSError, http.client.HTTPException) as error:
            raise LookupFailed(type(error).__name__) from None
        finally:
            connection.close()
        if len(body) > MAX_BYTES:
            raise LookupFailed(f"the answer is longer than {MAX_BYTES:,} bytes")
        return body

    def srv(self, name: str) -> list[tuple[int, int, int, str]]:
        """Look up a name's SRV records (:meth:`Lookups.srv`).

        Args:
            name: The name.

        Returns:
            Each record's priority, weight, port and target.

        Raises:
            LookupFailed: If DNS doesn't answer in time, or can't be asked.
        """
        return [
            (record.priority, record.weight, record.port, _name(record.target))
            for record in self._resolve(name, "SRV")
        ]

    def mx(self, name: str) -> list[tuple[int, str]]:
        """Look up a domain's MX records (:meth:`Lookups.mx`).

        Args:
            name: The domain.

        Returns:
            Each record's preference and mail exchanger.

        Raises:
            LookupFailed: If DNS doesn't answer in time, or can't be asked.
        """
        return [(record.preference, _name(record.exchange)) for record in self._resolve(name, "MX")]

    def _resolve(self, name: str, kind: str) -> list[object]:
        """Ask the system's DNS servers for a name's records of a kind, within the timeout.

        Raises:
            LookupFailed: If DNS doesn't answer in time, or can't be asked.
        """
        # Loaded here, not with the module: dnspython takes about 50 ms to load, which only a
        # look-up should pay, never every command's start (D15).
        import dns.exception
        import dns.resolver

        try:
            resolver = dns.resolver.Resolver()
            # Absolute, so that no search domain of the system's is tried.
            answer = resolver.resolve(
                f"{name}.", kind, lifetime=self.timeout, raise_on_no_answer=False
            )
        except dns.resolver.NXDOMAIN:
            return []
        except (dns.exception.DNSException, OSError) as error:
            raise LookupFailed(type(error).__name__) from None
        return list(answer)


def _name(name: object) -> str:
    """A DNS name in a record, as text without its final dot: ``.`` for the root."""
    return name.to_text(omit_final_dot=True)  # type: ignore[attr-defined]
