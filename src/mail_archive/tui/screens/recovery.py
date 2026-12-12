"""The recovery banner (#15, PLAN §6.3): at the start, the jobs a run left unfinished, each to
resume or to cancel.

A crash, a kill or a lost connection leaves a job active in ``vault.db``'s journal, each item
where its last transaction left it (D9, invariant 6). As the app starts, the banner lists every
such job, of every kind the engine reports (:func:`mail_archive.tui.clearing.unfinished`), along
the top of the screen: ``r`` resumes the one highlighted, ``c`` cancels it for good, and ``Esc``
leaves them all for the next start. A kind this build can't run can only be cancelled.

It is a :class:`~mail_archive.tui.screens.Confirmation`, so a key typed ahead as the app starts,
before the banner could be read, does nothing. A job's words come from its params, account and
folder names among them, drawn through ``one_line()`` as Rich ``Text`` (D20).
"""

from collections.abc import Sequence
from typing import Any

from rich.text import Text
from textual.binding import Binding
from textual.containers import Vertical
from textual.widgets import OptionList, Static
from textual.widgets.option_list import Option

from mail_archive.tui.clearing import Unfinished
from mail_archive.tui.screens import Confirmation
from mail_archive.tui.text import count, one_line

#: What the banner answers: resume or cancel, with the job's id.
RESUME, CANCEL = "resume", "cancel"


class RecoveryBanner(Confirmation[tuple[str, int] | None]):
    """The unfinished jobs, along the top: ``r`` resumes, ``c`` cancels, ``Esc`` waits.

    Attributes:
        jobs: The unfinished jobs, oldest first.
    """

    DEFAULT_CSS = """
    RecoveryBanner { align: center top; }
    RecoveryBanner > Vertical {
        width: 100%; height: auto; max-height: 50%;
        border: round $warning; background: $surface; padding: 0 1;
    }
    RecoveryBanner OptionList { height: auto; max-height: 8; border: none; padding: 0; }
    RecoveryBanner .recovery-keys { color: $text-muted; }
    """

    BINDINGS = [
        Binding("r", "resume", "Resume", show=False),
        Binding("c", "cancel_job", "Cancel it", show=False),
        Binding("escape", "later", "Not now", show=False),
    ]

    def __init__(self, jobs: Sequence[Unfinished], **options: Any) -> None:
        """Make the banner.

        Args:
            jobs: The unfinished jobs, oldest first; at least one.
            **options: Textual's screen options.
        """
        super().__init__(**options)
        self.jobs = list(jobs)
        self._answered = False

    def compose(self) -> Any:
        """Lay out what didn't finish, the jobs, and the keys.

        Yields:
            The box.
        """
        lead = (
            "A job didn't finish when mail-archive last stopped."
            if len(self.jobs) == 1
            else f"{len(self.jobs)} jobs didn't finish when mail-archive last stopped."
        )
        with Vertical() as box:
            box.border_title = "Unfinished"
            yield Static(Text(lead, style="bold"))
            yield OptionList(*(Option(self._line(job)) for job in self.jobs))
            yield Static(
                Text("r resume · c cancel it for good · esc not now"), classes="recovery-keys"
            )

    @staticmethod
    def _line(job: Unfinished) -> Text:
        """One job's line: what it was asked to do, and how much of it is left."""
        left = f"{job.left:,} of {count(job.total, 'message')} left"
        cannot = "" if job.runnable else "; this version can't carry it on"
        return Text(f"{one_line(job.words)} · {left} · job {job.job}{cannot}")

    def on_mount(self) -> None:
        """Highlight the first job."""
        options = self.query_one(OptionList)
        options.highlighted = 0
        options.focus()

    @property
    def _job(self) -> Unfinished:
        """The job highlighted."""
        index = self.query_one(OptionList).highlighted
        return self.jobs[index if index is not None else 0]

    def action_resume(self) -> None:
        """Resume the job highlighted, once the banner can have been read; one this build
        can't run rings the bell."""
        if self._answered or not self.is_active:
            return
        if not self._job.runnable:
            self.app.bell()
            return
        if self.ready():
            self._answer((RESUME, self._job.job))

    def action_cancel_job(self) -> None:
        """Cancel the job highlighted for good, once the banner can have been read."""
        if not self._answered and self.is_active and self.ready():
            self._answer((CANCEL, self._job.job))

    def action_later(self) -> None:
        """Leave the jobs for the next start."""
        if not self._answered and self.is_active:
            self._answer(None)

    def _answer(self, answer: tuple[str, int] | None) -> None:
        """Close with an answer, once: a second key in the same read, after the first has
        answered, does nothing, rather than dismiss another screen."""
        self._answered = True
        self.dismiss(answer)
