"""Fixtures that run each contract test once per server in :data:`servers.SERVERS`."""

from collections.abc import Callable, Iterator

import pytest

from mail_archive.core.imap import ImapSession
from tests.contract.servers import SERVERS, ContractServer


@pytest.fixture(params=SERVERS)
def server(request: pytest.FixtureRequest) -> Iterator[ContractServer]:
    """Build a fresh server for one test, and release it afterwards.

    Args:
        request: Holds the server's factory, from ``SERVERS``.

    Yields:
        The server.
    """
    factory: Callable[[], ContractServer] = request.param
    built = factory()
    try:
        yield built
    finally:
        built.close()


@pytest.fixture
def session(server: ContractServer) -> Iterator[ImapSession]:
    """Open a session on the test's server, and log out afterwards.

    Args:
        server: The test's server.

    Yields:
        The session.
    """
    with server.connect() as opened:
        yield opened
