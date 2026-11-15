"""The search box: ``/`` opens it above the list, Enter searches, and ``Esc`` closes it
(docs/PLAN.md §6.2). The query uses #6's syntax (:mod:`mail_archive.core.search`), which the
placeholder sketches. While it has the focus, it takes every printable key, so ``j`` or ``q``
types a letter rather than moving or quitting."""

from typing import Any

from textual.widgets import Input

#: What the box says while it is empty: a reminder of the syntax.
PLACEHOLDER = 'Search: words, "a phrase", from:, to:, subject:, is:unread, state:only, in:inbox'


class SearchBox(Input):
    """The query line. The app runs the search when it is submitted."""

    DEFAULT_CSS = """
    SearchBox { border: none; height: 1; padding: 0 1; background: $boost; }
    SearchBox:focus { border: none; background: $accent 20%; }
    """

    def __init__(self, **options: Any) -> None:
        """Make the box, hidden until ``/`` shows it.

        Args:
            **options: Textual's widget options, such as ``id``.
        """
        super().__init__(placeholder=PLACEHOLDER, **options)
        self.display = False
