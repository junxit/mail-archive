"""The sidebar: each account, with its color and unread count, its folder tree, and the scope
switch (docs/PLAN.md §6.1).

Folder names come from the server or the vault, so every label is built as Rich ``Text`` from
:func:`~mail_archive.tui.text.one_line`, never as markup (D20): :class:`Sidebar` reads a plain
string label as text, too.
"""

from collections.abc import Sequence
from dataclasses import dataclass

from rich.style import Style
from rich.text import Text
from textual.events import Click
from textual.message import Message
from textual.reactive import reactive
from textual.widget import Widget
from textual.widgets import Tree
from textual.widgets.tree import TreeNode

from mail_archive.config import Account
from mail_archive.core.listing import Folder, Scope
from mail_archive.tui.text import one_line

#: What the account's own row is called in the tree when it has no folders yet.
NOT_SYNCED = "not synced yet: run mail-archive sync"


@dataclass(frozen=True, slots=True)
class AccountFolders:
    """An account and its folders, for the sidebar.

    Attributes:
        account: The account, from the config file.
        folders: Its folders, as :func:`mail_archive.core.listing.account_folders` lists them.
    """

    account: Account
    folders: Sequence[Folder]

    @property
    def unread(self) -> int:
        """The account's unread count: its INBOX's."""
        return next((folder.unread for folder in self.folders if folder.is_inbox), 0)


class Sidebar(Tree[Folder | Account | None]):
    """The accounts and their folder trees.

    Each node's data is its :class:`~mail_archive.core.listing.Folder`, its account's
    :class:`~mail_archive.config.Account`, or None for a level that holds no folder of its own.
    Moving the cursor onto a folder opens it.
    """

    DEFAULT_CSS = """
    Sidebar { background: transparent; }
    Sidebar > .tree--cursor { background: $accent 30%; }
    Sidebar:focus > .tree--cursor { background: $accent 55%; }
    """

    class Opened(Message):
        """The cursor moved onto a folder that holds mail.

        Attributes:
            folder: The folder.
        """

        def __init__(self, folder: Folder) -> None:
            """Make the message.

            Args:
                folder: The folder.
            """
            super().__init__()
            self.folder = folder

    def __init__(self, **options: object) -> None:
        """Make an empty sidebar, which :meth:`fill` fills.

        Args:
            **options: Textual's widget options, such as ``id``.
        """
        super().__init__("Accounts", **options)  # type: ignore[arg-type]
        self.show_root = False
        self.guide_depth = 2
        self._folder_nodes: dict[tuple[str, str], TreeNode[Folder | Account | None]] = {}
        self._account_nodes: dict[str, TreeNode[Folder | Account | None]] = {}
        self._shape: list[tuple[str, tuple[str, ...]]] = []

    def process_label(self, label: str | Text) -> Text:
        """Take a label as plain text, never as markup (D20).

        Args:
            label: The label.

        Returns:
            It, as Rich text, on one line.
        """
        text = Text(label) if isinstance(label, str) else label
        return text.split()[0] if text.plain else text

    def fill(self, accounts: Sequence[AccountFolders]) -> None:
        """Show the accounts and their folders, replacing what was shown.

        Args:
            accounts: Each account with its folders, in the config file's order.
        """
        self.clear()
        self._folder_nodes.clear()
        self._account_nodes.clear()
        self._shape = _shape(accounts)
        if not accounts:
            self.root.add_leaf(Text("No accounts yet: add one with mail-archive account add"))
        for entry in accounts:
            account = entry.account
            node = self.root.add(_account_label(account, entry.unread), account, expand=True)
            self._account_nodes[account.id] = node
            if not entry.folders:
                node.add_leaf(Text(NOT_SYNCED, style="italic"), None)
            levels: dict[tuple[str, ...], TreeNode[Folder | Account | None]] = {(): node}
            for folder in entry.folders:
                parent = node
                for depth in range(1, len(folder.path)):
                    above = folder.path[:depth]
                    if above not in levels:
                        levels[above] = parent.add(_level_label(above[-1]), None, expand=True)
                    parent = levels[above]
                existing = levels.get(folder.path)
                if existing is not None and existing.data is None:  # A level, now a folder.
                    existing.data = folder
                    existing.set_label(_folder_label(folder))
                    leaf = existing
                else:
                    leaf = parent.add(_folder_label(folder), folder, expand=True)
                    levels[folder.path] = leaf
                if not leaf.children:
                    leaf.allow_expand = False
                self._folder_nodes[folder.account, folder.name] = leaf
        for node in self._folder_nodes.values():
            node.allow_expand = bool(node.children)

    def update(self, accounts: Sequence[AccountFolders]) -> None:
        """Show the accounts' folders as read again, as after a sync: their unread counts in
        place, so the cursor and the folds stay; or, when folders came or went, afresh.

        Args:
            accounts: Each account with its folders, in the config file's order.
        """
        if _shape(accounts) != self._shape:
            self.fill(accounts)
            return
        for entry in accounts:
            account = self._account_nodes[entry.account.id]
            label = _account_label(entry.account, entry.unread)
            if account.label.plain != label.plain:
                account.set_label(label)
            for folder in entry.folders:
                node = self._folder_nodes[folder.account, folder.name]
                if node.data != folder:  # Only what changed is drawn again.
                    node.data = folder
                    node.set_label(_folder_label(folder))

    def show_folder(self, folder: Folder) -> None:
        """Move the cursor onto a folder that is open already, once the tree has laid out its
        lines. The :class:`Opened` that follows names that folder, which the app ignores.

        Args:
            folder: The folder.
        """
        node = self._folder_nodes.get((folder.account, folder.name))
        if node is not None:
            self.call_after_refresh(self._move_to, node)

    def _move_to(self, node: TreeNode[Folder | Account | None]) -> None:
        """Move the cursor onto a node, unless it is there already."""
        if self.cursor_node is not node:
            self.move_cursor(node)

    def on_tree_node_highlighted(
        self, event: Tree.NodeHighlighted[Folder | Account | None]
    ) -> None:
        """Open a folder as the cursor lands on it."""
        event.stop()
        data = event.node.data
        if isinstance(data, Folder) and data.source is not None:
            self.post_message(self.Opened(data))

    def on_tree_node_selected(self, event: Tree.NodeSelected[Folder | Account | None]) -> None:
        """Choosing a folder, with Enter or a click, opens it too."""
        event.stop()
        data = event.node.data
        if isinstance(data, Folder) and data.source is not None:
            self.post_message(self.Opened(data))


def _shape(accounts: Sequence[AccountFolders]) -> list[tuple[str, tuple[str, ...]]]:
    """What the tree's nodes are: each account, with its folders' names in order."""
    return [
        (entry.account.id, tuple(folder.name for folder in entry.folders)) for entry in accounts
    ]


def _account_label(account: Account, unread: int) -> Text:
    """Label an account: a dot in its color, its name, and its unread count."""
    label = Text()
    label.append("● ", style=Style(color=account.color))
    label.append(one_line(account.name) or account.id, style="bold")
    if unread:
        label.append(f"  {unread:,}", style="dim")
    return label


def _folder_label(folder: Folder) -> Text:
    """Label a folder: the last level of its name, and its unread count."""
    label = Text(one_line(folder.path[-1]) if folder.path else one_line(folder.name))
    if folder.unread:
        label.append(f"  {folder.unread:,}", style="bold")
    return label


def _level_label(name: str) -> Text:
    """Label a level of the tree that holds no folder of its own."""
    return Text(one_line(name), style="dim")


class ScopeSwitch(Widget):
    """The All / Server / Vault switch under the folders: which of a folder's rows the list
    shows. ``z`` steps through them; a click picks one."""

    DEFAULT_CSS = """
    ScopeSwitch { height: 1; padding: 0 1; }
    """

    COMPONENT_CLASSES = {"scope-switch--active"}

    #: The scopes in the order ``z`` steps through them, with their words.
    WORDS = ((Scope.ALL, "All"), (Scope.SERVER, "Server"), (Scope.VAULT, "Vault"))

    scope: reactive[Scope] = reactive(Scope.ALL)

    class Changed(Message):
        """A click picked a scope.

        Attributes:
            scope: The scope.
        """

        def __init__(self, scope: Scope) -> None:
            """Make the message.

            Args:
                scope: The scope.
            """
            super().__init__()
            self.scope = scope

    def render(self) -> Text:
        """Draw the three words, the chosen one bracketed and highlighted.

        Returns:
            The switch.
        """
        active = self.get_component_rich_style("scope-switch--active")
        text = Text()
        for scope, word in self.WORDS:
            if scope is self.scope:
                text.append(f"[{word}]", style=active)
            else:
                text.append(f" {word} ", style="dim")
            text.append(" ")
        return text

    def next_scope(self) -> Scope:
        """The scope after the chosen one, back to All after Vault."""
        scopes = [scope for scope, _ in self.WORDS]
        return scopes[(scopes.index(self.scope) + 1) % len(scopes)]

    def on_click(self, event: Click) -> None:
        """Pick the scope whose word was clicked."""
        x = event.x - 1  # The padding.
        for scope, word in self.WORDS:
            width = len(word) + 3
            if 0 <= x < width:
                self.post_message(self.Changed(scope))
                return
            x -= width
