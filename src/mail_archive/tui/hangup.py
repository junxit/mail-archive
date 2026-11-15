"""The terminal going away without a SIGHUP (#93).

Closing a terminal window sends SIGHUP, which asks the app to exit (#7). A terminal can go away
without one, as when the TUI isn't in the terminal's session: reading it then finds its end,
and Textual's input thread, which reads it, spins on that at full CPU, so the app never exits.

**The watch.** :class:`HangupWatch` sees the hangup without reading the terminal, so it takes no
key from Textual: a thread of its own waits in ``poll()`` for ``POLLHUP`` alone on the
terminal's input. The kernel sets it once the terminal has gone, on macOS and Linux alike, and
nothing typed wakes the thread. On macOS, though, a ``poll()`` that input arrives during sees
no hangup after it, so each wait lasts :data:`WAIT_SECONDS` before the next begins: the watch
sees the terminal go at once, or within that long of a key press. The app then exits as it
does for the first SIGHUP (:meth:`~mail_archive.tui.app.MailArchiveApp.run_async`).

**Writes.** Once the terminal has gone, every write to it fails with EIO. On Linux, a read of
it can fail so as well, just as it goes; Textual takes that for an error in its input thread,
and reports it as the app ends, if the report comes before the app's exit. Printed to the
terminal, the report would fail too, and the run end with status 120 rather than by SIGHUP. So
the watch first points the standard output and error, where they are on that terminal, at
``/dev/null``: what is written to them goes nowhere.
"""

import os
import select
import threading
from collections.abc import Callable, Sequence

#: The streams pointed at ``/dev/null`` once their terminal has gone: the standard output and
#: error, where Textual draws the screen.
STREAMS = (1, 2)

#: How long each of the watch's waits for the hangup lasts, in seconds, before the next begins.
WAIT_SECONDS = 0.5


class HangupWatch:
    """A watch on a terminal, from :meth:`start` to :meth:`stop`, for its going away.

    Once the terminal has gone, the watch points the streams that are on it at ``/dev/null``,
    calls back, and ends.
    """

    def __init__(
        self, fd: int, on_hangup: Callable[[], None], *, streams: Sequence[int] = STREAMS
    ) -> None:
        """Prepare a watch on the terminal that ``fd`` is on.

        Args:
            fd: The terminal's input, which Textual reads: the standard input.
            on_hangup: What to call once the terminal has gone, on the watch's thread.
            streams: The streams to point at ``/dev/null`` then, those of them that are on the
                terminal.
        """
        self._fd = fd
        self._on_hangup = on_hangup
        self._streams = tuple(streams)
        self._woken, self._wake = os.pipe()  # Closing its write end wakes the thread.
        self._thread = threading.Thread(target=self._watch, name="hangup-watch", daemon=True)

    def start(self) -> None:
        """Start watching."""
        self._thread.start()

    def stop(self) -> None:
        """Stop watching, and wait for the watch's thread to end, as it does at once."""
        os.close(self._wake)
        self._thread.join()
        os.close(self._woken)

    def _watch(self) -> None:
        """Wait, on the watch's thread, until the terminal has gone or the watch is stopped."""
        poller = select.poll()
        # POLLHUP alone, which input never sets: macOS reports a hangup only to a poll that
        # asks for one, and Linux to every poll.
        poller.register(self._fd, select.POLLHUP)
        poller.register(self._woken, select.POLLIN)
        while True:
            ready = dict(poller.poll(WAIT_SECONDS * 1000))
            if self._woken in ready:
                return
            if self._fd in ready:  # Hung up, or no longer open.
                break
        _point_at_null(self._fd, self._streams)
        self._on_hangup()


def _point_at_null(fd: int, streams: Sequence[int]) -> None:
    """Point each of the streams that is on the same terminal as ``fd`` at ``/dev/null``.

    Args:
        fd: The terminal's input.
        streams: The streams.
    """
    try:
        terminal = os.fstat(fd)
        null = os.open(os.devnull, os.O_WRONLY)
    except OSError:
        return
    try:
        for stream in streams:
            try:
                if os.path.samestat(os.fstat(stream), terminal):
                    os.dup2(null, stream)
            except OSError:  # Not open.
                continue
    finally:
        os.close(null)
