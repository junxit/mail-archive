"""The TUI's tests run on a copy of the shared demo mailbox each.

Opening a message writes: what the reader fetched goes to the On Demand cache, ``bodies/``,
and what it opened to the search index, in ``cache.db`` (#8). So each test gets a copy of the
shared demo, whose sessions reach the shared demo's servers, which they only read; the shared
demo itself stays as it was built.

Confirmations take ``Enter`` at once in these tests, rather than after
:data:`~mail_archive.tui.screens.CONFIRM_DELAY`; the test of keys typed ahead puts a delay back.
"""

from pathlib import Path

import pytest

from mail_archive.demo.mailbox import DemoMailbox
from mail_archive.tui import screens
from tests.conftest import copy_demo


@pytest.fixture(autouse=True)
def prompt_confirmations(monkeypatch: pytest.MonkeyPatch) -> None:
    """Confirmations take Enter at once, as a person who read them would press it; the test of
    keys typed ahead puts the delay back."""
    monkeypatch.setattr(screens, "CONFIRM_DELAY", 0.0)


@pytest.fixture
def demo_mailbox(demo_mailbox: DemoMailbox, tmp_path: Path) -> DemoMailbox:
    """A copy of the shared demo mailbox, for one test, with the shared demo's servers.

    Returns:
        The copy.
    """
    return copy_demo(demo_mailbox, tmp_path / "tui-demo", servers=True)
