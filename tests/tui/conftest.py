"""The TUI's tests run on a copy of the shared demo mailbox each.

Opening a message writes: what the reader fetched goes to the On Demand cache, ``bodies/``,
and what it opened to the search index, in ``cache.db`` (#8). So each test gets a copy of the
shared demo, whose sessions reach the shared demo's servers, which they only read; the shared
demo itself stays as it was built.
"""

from pathlib import Path

import pytest

from mail_archive.demo.mailbox import DemoMailbox
from tests.conftest import copy_demo


@pytest.fixture
def demo_mailbox(demo_mailbox: DemoMailbox, tmp_path: Path) -> DemoMailbox:
    """A copy of the shared demo mailbox, for one test, with the shared demo's servers.

    Returns:
        The copy.
    """
    return copy_demo(demo_mailbox, tmp_path / "tui-demo", servers=True)
