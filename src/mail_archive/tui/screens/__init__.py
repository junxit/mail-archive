"""The TUI's other screens: the keys screen (``?``); the reader's: its links, its source and
saving an attachment (#8); the settings (``,``), with the add-account form (#30); and the form
that saves a view (#12). Later tickets add Explorer, bulk operations and compose (docs/PLAN.md
§6).

A screen that asks before something leaves the app, a link opening or a file being written, is a
:class:`Confirmation`: it ignores ``Enter`` until it has been drawn, then for
:data:`CONFIRM_DELAY` seconds, and so again each time it is uncovered, so that a key typed ahead,
before what it shows could be read, never says yes. Each ``Enter`` that comes too soon starts the
wait again, so a held ``Enter``, repeating, never says yes either.
"""

import time

from textual.screen import ModalScreen

#: How long a confirmation ignores Enter once it has been drawn, in seconds.
CONFIRM_DELAY = 0.4


class Confirmation[ResultType](ModalScreen[ResultType]):
    """A modal screen whose ``Enter`` says yes only once what it shows can have been read.

    The wait starts once the screen has been drawn, not when it is mounted: a screen whose first
    layout takes a moment, as a link of megabytes does, would otherwise be armed before anyone
    could see it. It starts again each time the screen is uncovered, as when a screen pushed
    over it closes, and when :meth:`ask_again` says that what it shows has changed.
    """

    _armed_at: float | None = None
    _shown = 0

    def on_screen_resume(self) -> None:
        """Ignore Enter until the screen, shown or uncovered, has been drawn."""
        self.ask_again()

    def on_screen_suspend(self) -> None:
        """Ignore Enter while another screen covers this one."""
        self._shown += 1
        self._armed_at = None

    def ask_again(self) -> None:
        """Ignore Enter until the screen has been drawn again, then for :data:`CONFIRM_DELAY`:
        for what it shows having changed."""
        self._shown += 1
        self._armed_at = None
        self.call_after_refresh(self._arm, self._shown)

    def _arm(self, shown: int) -> None:
        """Start the wait, unless the screen has been covered or changed since it was drawn."""
        if shown == self._shown and self.is_active:
            self._armed_at = time.monotonic() + CONFIRM_DELAY

    def ready(self) -> bool:
        """Say whether an Enter pressed now says yes. One that comes too soon rings the bell,
        and starts the wait again.

        Returns:
            Whether it does.
        """
        armed_at, now = self._armed_at, time.monotonic()
        if armed_at is not None and now >= armed_at:
            return True
        self.app.bell()
        if armed_at is not None:
            self._armed_at = now + CONFIRM_DELAY
        return False
