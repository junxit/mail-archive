"""The command palette's commands: every action in the key table, by what it does (D11).

The palette (``ctrl+p``) lists each action of :data:`~mail_archive.tui.keys.ACTIONS` but the
palette itself, with its keys, so anything a key does can be found by name.
"""

from functools import partial
from typing import TYPE_CHECKING, cast

from textual.command import DiscoveryHit, Hit, Hits, Provider

from mail_archive.tui.keys import ACTIONS, Action

if TYPE_CHECKING:
    from mail_archive.tui.app import MailArchiveApp


def _offered() -> list[Action]:
    """The actions the palette offers: all but the palette itself, which is open."""
    return [action for action in ACTIONS if action.name != "command_palette"]


class ActionCommands(Provider):
    """Every action, found by its description."""

    async def discover(self) -> Hits:
        """List every action, for the palette before anything is typed.

        Yields:
            A hit per action.
        """
        app = cast("MailArchiveApp", self.app)
        for action in _offered():
            yield DiscoveryHit(
                action.description,
                partial(app.run_action, action.name),
                help=app.keys.shown(action.name) or None,
            )

    async def search(self, query: str) -> Hits:
        """Find the actions whose descriptions match what was typed.

        Args:
            query: What was typed.

        Yields:
            A hit per match, best first.
        """
        app = cast("MailArchiveApp", self.app)
        matcher = self.matcher(query)
        for action in _offered():
            score = matcher.match(action.description)
            if score > 0:
                yield Hit(
                    score,
                    matcher.highlight(action.description),
                    partial(app.run_action, action.name),
                    help=app.keys.shown(action.name) or None,
                )
