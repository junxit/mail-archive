"""The terminal going away without a SIGHUP (#93): the watch that sees it go, on a
pseudo-terminal, and the app's exit then. tests/test_cli_demo.py runs the real TUI on one."""

import os
import pty
import signal
import sys
import threading
import time
import tty
from collections.abc import Iterator

import pytest

from mail_archive.demo.mailbox import DemoMailbox
from mail_archive.tui.hangup import HangupWatch
from tests.tui.helpers import SIZE, app_on, settle

#: How long a test waits for the watch to call back, in seconds, at most.
WAIT = 5.0


class Terminal:
    """A pseudo-terminal: its controller, which a terminal window holds, and its terminal side,
    which the TUI reads and draws on.

    Attributes:
        controller: The controller's file descriptor, or -1 once it has hung up.
        fd: The terminal side's.
    """

    def __init__(self) -> None:
        """Open one, in raw mode, as Textual leaves it: what is typed is readable at once."""
        self.controller, self.fd = pty.openpty()
        tty.setraw(self.fd)

    def hang_up(self) -> None:
        """Close the controller, as a terminal window does when it closes."""
        os.close(self.controller)
        self.controller = -1

    def close(self) -> None:
        """Close what is still open."""
        if self.controller != -1:
            os.close(self.controller)
        os.close(self.fd)


@pytest.fixture
def terminal() -> Iterator[Terminal]:
    """A pseudo-terminal, closed after the test."""
    opened = Terminal()
    try:
        yield opened
    finally:
        opened.close()


def watches() -> set[threading.Thread]:
    """The watches' threads running now."""
    return {thread for thread in threading.enumerate() if thread.name == "hangup-watch"}


def test_the_watch_calls_back_once_its_terminal_has_gone(terminal: Terminal) -> None:
    """Typing doesn't wake the watch, even left unread; the terminal's going does: on macOS,
    after typing, at the watch's next wait, within ``WAIT_SECONDS``."""
    gone = threading.Event()
    watch = HangupWatch(terminal.fd, gone.set, streams=())
    watch.start()
    try:
        os.write(terminal.controller, b"typed")
        assert not gone.wait(0.2)
        terminal.hang_up()
        assert gone.wait(WAIT)
    finally:
        watch.stop()


def test_then_the_streams_on_the_terminal_write_to_dev_null(terminal: Terminal) -> None:
    """Once the terminal has gone, writing to it fails, but the streams on it, as the standard
    error is, then write to ``/dev/null``; a stream elsewhere, as a pipe, is left as it was."""
    on_it = os.dup(terminal.fd)
    pipe_out, elsewhere = os.pipe()
    gone = threading.Event()
    watch = HangupWatch(terminal.fd, gone.set, streams=(on_it, elsewhere))
    watch.start()
    try:
        terminal.hang_up()
        assert gone.wait(WAIT)
        with pytest.raises(OSError):
            os.write(terminal.fd, b"drawn")
        assert os.path.samestat(os.fstat(on_it), os.stat(os.devnull))
        assert os.write(on_it, b"drawn") == len(b"drawn")
        assert os.write(elsewhere, b"kept") == len(b"kept")
        assert os.read(pipe_out, 16) == b"kept"
    finally:
        watch.stop()
        for fd in (on_it, pipe_out, elsewhere):
            os.close(fd)


def test_a_stopped_watch_ends_at_once_and_calls_back_no_more(terminal: Terminal) -> None:
    """Stopping the watch ends its thread before it returns; the terminal's going then calls
    nothing."""
    before = watches()
    called: list[bool] = []
    watch = HangupWatch(terminal.fd, lambda: called.append(True), streams=())
    watch.start()
    watch.stop()
    assert watches() == before
    terminal.hang_up()
    time.sleep(0.1)
    assert called == []


async def test_the_app_exits_as_on_the_first_sighup_when_its_terminal_goes(
    demo_mailbox: DemoMailbox, terminal: Terminal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the standard input on a terminal that goes away without a SIGHUP, the app exits as
    on the first SIGHUP, which it records, so that the run ends by SIGHUP too."""
    with open(terminal.fd, closefd=False) as stdin:
        monkeypatch.setattr(sys, "__stdin__", stdin)
        app = app_on(demo_mailbox)
        async with app.run_test(size=SIZE) as pilot:
            await settle(pilot)
            watch = app._watch_terminal()
            assert watch is not None
            try:
                terminal.hang_up()
                deadline = time.monotonic() + WAIT
                while app.signalled is None:
                    assert time.monotonic() < deadline, "the app didn't see the terminal go"
                    await pilot.pause(0.05)
            finally:
                watch.stop()
        assert app.signalled == signal.SIGHUP


def test_the_app_watches_only_a_terminal(
    demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A standard input that isn't a terminal, or none, has nothing to watch."""
    app = app_on(demo_mailbox)
    with open(os.devnull) as null:  # As a redirected standard input.
        monkeypatch.setattr(sys, "__stdin__", null)
        assert app._watch_terminal() is None
    monkeypatch.setattr(sys, "__stdin__", None)
    assert app._watch_terminal() is None
