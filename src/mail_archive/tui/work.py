"""Background work: what the TUI does on the network or the disk, on thread workers (D6).

An archive (:mod:`~mail_archive.tui.archiving`), a sync (:mod:`~mail_archive.tui.syncing`) and
indexing for search each run as a :class:`Job`: a function the app runs on a Textual thread
worker, which drives core and tells the app how it goes through a :class:`Reporter`. The UI
thread only renders what it hears, so a key press never waits for a job.

**What a job tells the app** comes as messages, which ``post_message`` delivers from any
thread: :class:`JobProgress` for the status bar, :class:`JobNote` for a notification, and
:class:`JobEnded` once it has finished, however it finished, after which the app reads the
screen's mail again. Every text a job sends is shown on one line, as plain text, never as markup
(D20): it can quote a server or name a folder.

**Errors** never reach the screen as a traceback. A job's body turns the errors it expects into
notes that give the reason; :func:`run_body` turns anything else into one too.

**Cancelling.** :meth:`Job.stop` sets the job's event, which the body checks between steps,
such as an archive, and its indexing for search, between batches. The app stops every job as
it exits, so that none keeps the process waiting for longer than a step.

**For #9 and #13.** Server writes are jobs too: a body, its progress, its notes, and the
refresh that :class:`JobEnded` brings. So is live updates' periodic sync (#13), which is
:attr:`Job.automatic`: the app shows its progress, but only notes that something went wrong.

**Async workers (#276).** The TUI hands every worker a function, never a coroutine object: a
method of no arguments as itself, or :func:`later`'s, which calls one with its arguments once
the worker starts. A worker cancelled before it starts, as one an exclusive worker replaces,
runs nothing; a coroutine object made for it would be left never awaited.

Typical usage example, as the app's :meth:`~mail_archive.tui.app.MailArchiveApp.start_job` does
it:

    def body(reporter: Reporter) -> None:
        reporter.progress("Syncing work: INBOX (1 of 9)")
        if reporter.stopping:
            return
        reporter.note("Synced work: 3 new.")

    job = Job("sync", "Syncing")
    app.run_worker(partial(run_body, app, job, body), thread=True, exit_on_error=False)
"""

import logging
import threading
from collections.abc import Awaitable, Callable, Coroutine
from functools import wraps
from typing import Any, Literal

from textual.message import Message
from textual.message_pump import MessagePump

from mail_archive.tui.text import one_line

logger = logging.getLogger(__name__)

#: How sure a note is: as Textual's notifications grade them.
type Severity = Literal["information", "warning", "error"]


class Job:
    """One piece of background work.

    Attributes:
        kind: What it is, such as ``archive`` or ``sync``: the app runs one of each at a time.
        words: What the status bar calls it while it runs, such as ``Archiving``.
        automatic: Whether the app started it on its own, rather than for a key.
        progress: What the status bar shows of it now, already safe to draw, or None.
    """

    def __init__(self, kind: str, words: str, *, automatic: bool = False) -> None:
        """Describe a job, which hasn't started.

        Args:
            kind: What it is.
            words: What the status bar calls it.
            automatic: Whether the app started it on its own.
        """
        self.kind = kind
        self.words = words
        self.automatic = automatic
        self.progress: str | None = None
        self._stop = threading.Event()

    @property
    def event(self) -> threading.Event:
        """The event that asks it to stop, for core functions that take one."""
        return self._stop

    @property
    def stopping(self) -> bool:
        """Whether it was asked to stop."""
        return self._stop.is_set()

    def stop(self) -> None:
        """Ask it to stop, at its next step. Any thread may call it."""
        self._stop.set()


class JobProgress(Message):
    """A job's progress changed.

    Attributes:
        job: The job.
        text: What the status bar shows of it, safe to draw, or None.
    """

    def __init__(self, job: Job, text: str | None) -> None:
        """Make the message.

        Args:
            job: The job.
            text: Its progress.
        """
        super().__init__()
        self.job = job
        self.text = text


class JobNote(Message):
    """A job has something to say, as a notification.

    Attributes:
        job: The job.
        text: What it says, safe to draw, on one line.
        severity: How it is shown.
    """

    def __init__(self, job: Job, text: str, severity: Severity) -> None:
        """Make the message.

        Args:
            job: The job.
            text: What it says.
            severity: How it is shown.
        """
        super().__init__()
        self.job = job
        self.text = text
        self.severity: Severity = severity


class JobEnded(Message):
    """A job has finished: done, stopped or failed.

    Attributes:
        job: The job.
    """

    def __init__(self, job: Job) -> None:
        """Make the message.

        Args:
            job: The job.
        """
        super().__init__()
        self.job = job


class Reporter:
    """What a job's body, on its thread, tells the app, and asks of it.

    Attributes:
        job: The job.
    """

    def __init__(self, app: MessagePump, job: Job) -> None:
        """Make a reporter for one job.

        Args:
            app: The app, which gets the messages.
            job: The job.
        """
        self._app = app
        self.job = job

    @property
    def stopping(self) -> bool:
        """Whether the job was asked to stop: a body checks between its steps."""
        return self.job.stopping

    def progress(self, text: str | None) -> None:
        """Show how the job goes in the status bar, on one line.

        Args:
            text: Its progress, such as ``INBOX 53% (128/240)``; None to show only its name.
        """
        self.post(JobProgress(self.job, None if text is None else one_line(text)))

    def note(self, text: str, severity: Severity = "information") -> None:
        """Say something in a notification, on one line.

        Args:
            text: What to say. It may quote a server or name a folder.
            severity: How it is shown.
        """
        self.post(JobNote(self.job, one_line(text), severity))

    def post(self, message: Message) -> None:
        """Hand a message to the app, unless it has stopped.

        Args:
            message: The message.
        """
        try:
            self._app.post_message(message)
        except RuntimeError:  # The app's loop has closed: nothing is left to show it.
            logger.debug("a job's %s came after the app stopped", type(message).__name__)


def run_body(
    app: MessagePump,
    job: Job,
    body: Callable[[Reporter], None],
    *,
    after: Callable[[Reporter], None] | None = None,
) -> None:
    """Run a job's body on the current thread, then ``after``, then tell the app it has ended.

    This is a thread worker's function. Whatever the body raises that it didn't turn into a
    note becomes one, with the reason, never a traceback.

    Args:
        app: The app.
        job: The job.
        body: What it does, given its reporter.
        after: What to do on the same thread once the body has ended, however it ended, before
            the app is told, as the app makes the renames a busy vault left owed (#420). It says
            nothing; what it raises is logged, by its kind alone.
    """
    reporter = Reporter(app, job)
    try:
        body(reporter)
    except Exception as error:  # Shown as a notification, never as a traceback.
        # Only the kind in the log: what it says could quote mail (D16).
        logger.warning("%s stopped: %s", job.kind, type(error).__name__)
        reason = str(error) or type(error).__name__
        reporter.note(f"{job.words} stopped: {reason}", "error")
    finally:
        try:
            if after is not None:
                after(reporter)
        except Exception as error:  # The job's own end comes all the same.
            logger.warning("what follows %s failed: %s", job.kind, type(error).__name__)
        reporter.post(JobEnded(job))


def later[**P, R](
    function: Callable[P, Awaitable[R]], /, *args: P.args, **kwargs: P.kwargs
) -> Callable[[], Coroutine[Any, Any, R]]:
    """Make a coroutine function and its arguments into what ``run_worker()`` is handed: a
    function of none, which calls it with them once the worker starts (#276).

    Calling it at once would make a coroutine object, which a worker cancelled before it
    starts, as one an exclusive worker replaces, leaves never awaited; Python warns of that as
    it frees it, in whatever runs then. Unlike a ``partial()`` of it, what this makes has its
    name, which Textual names the worker after, as it did the coroutine's; and a ``repr()`` as
    short as the coroutine's, which Textual describes the worker by, so the arguments, such as
    a search's hits, aren't written out on the UI thread.

    Args:
        function: What the worker awaits, such as a method of the app.
        *args: Its positional arguments.
        **kwargs: Its keyword arguments.

    Returns:
        A coroutine function of no arguments, named as ``function`` is.
    """

    @wraps(function)
    async def work() -> R:
        return await function(*args, **kwargs)

    return work
