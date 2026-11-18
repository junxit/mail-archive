"""The sidebar: the saved views, All Inboxes, each account, with its color and unread count,
its folder tree, and the scope switch (docs/PLAN.md §6.1). After the config file's accounts
come the retired ones whose mail the vault holds (D7), each marked retired, with the folders the
vault holds its mail from.

**Views and All Inboxes (#12).** Under Views, each saved view by name, in the order made; then
All Inboxes, every account's INBOX in one list (:class:`AllInboxes`), with their unread mail
added up. Moving the cursor onto either opens it, as onto a folder; onto an account's own row,
that account's last folder, which the app keeps.

Folder names come from the server or the vault, and view names from the vault, so every label
is built as Rich ``Text`` from :func:`~mail_archive.tui.text.one_line`, never as markup (D20):
:class:`Sidebar` reads a plain string label as text, too.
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
from mail_archive.core.listing import Folder, Scope, Unified
from mail_archive.core.vault import RetiredAccount
from mail_archive.core.views import View
from mail_archive.tui.text import one_line

#: What the account's own row is called in the tree when it has no folders yet.
NOT_SYNCED = "not synced yet: run mail-archive sync"

#: What All Inboxes is called.
ALL_INBOXES = "All Inboxes"

#: What the views' level is called.
VIEWS = "Views"


@dataclass(frozen=True, slots=True)
class AccountFolders:
    """An account and its folders, for the sidebar.

    Attributes:
        account: The account, from the config file; or a retired one's record (D7), as
            :func:`mail_archive.core.listing.retired_folders` lists it, with no config entry.
        folders: Its folders, as :func:`mail_archive.core.listing.account_folders` lists them;
            a retired account's, as :func:`~mail_archive.core.listing.retired_folders` does.
    """

    account: Account | RetiredAccount
    folders: Sequence[Folder]

    @property
    def id(self) -> str:
        """The account's id."""
        account = self.account
        return account.account if isinstance(account, RetiredAccount) else account.id

    @property
    def retired(self) -> bool:
        """Whether the account is retired (D7): read from the vault alone."""
        return isinstance(self.account, RetiredAccount)

    @property
    def name(self) -> str:
        """What the app calls the account, safe to draw: its name, else its id."""
        account = self.account
        if isinstance(account, RetiredAccount):
            return one_line(account.account)
        return one_line(account.name) or account.id

    @property
    def unread(self) -> int:
        """The account's unread count: its INBOX's."""
        return next((folder.unread for folder in self.folders if folder.is_inbox), 0)

    @property
    def inbox(self) -> Folder | None:
        """The account's INBOX, if it holds mail."""
        return next((f for f in self.folders if f.is_inbox and f.source is not None), None)


@dataclass(frozen=True, slots=True)
class AllInboxes:
    """All Inboxes (#12): each account's INBOX, a retired one's too, in one list.

    Attributes:
        inboxes: The INBOXes, in the sidebar's order of their accounts.
    """

    inboxes: tuple[Folder, ...]

    @property
    def source(self) -> Unified:
        """What the list reads: the INBOXes' rows, merged newest first."""
        return Unified(tuple(f.source for f in self.inboxes if f.source is not None))

    @property
    def unread(self) -> int:
        """Their unread mail, added up."""
        return sum(folder.unread for folder in self.inboxes)

    def inbox_of(self, account: str | None) -> Folder | None:
        """An account's INBOX among them."""
        return next((folder for folder in self.inboxes if folder.account == account), None)


def all_inboxes(accounts: Sequence[AccountFolders]) -> AllInboxes | None:
    """All Inboxes of the sidebar's accounts.

    Args:
        accounts: The accounts, in the sidebar's order.

    Returns:
        Their INBOXes; None when none holds mail yet.
    """
    inboxes = tuple(entry.inbox for entry in accounts if entry.inbox is not None)
    return AllInboxes(inboxes) if inboxes else None


#: What a node holds: its folder, its account, All Inboxes, a view, or None for a level with no
#: folder of its own.
type NodeData = Folder | Account | RetiredAccount | AllInboxes | View | None


class Sidebar(Tree[NodeData]):
    """The views, All Inboxes, and the accounts with their folder trees.

    Each node's data is its :class:`~mail_archive.core.listing.Folder`, its account's
    :class:`~mail_archive.config.Account`, a retired account's
    :class:`~mail_archive.core.vault.RetiredAccount`, :class:`AllInboxes`, a
    :class:`~mail_archive.core.views.View`, or None for a level that holds no folder of its own.
    Moving the cursor onto a folder, All Inboxes, a view or an account opens it.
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

    class InboxesOpened(Message):
        """The cursor moved onto All Inboxes.

        Attributes:
            inboxes: All Inboxes.
        """

        def __init__(self, inboxes: AllInboxes) -> None:
            """Make the message.

            Args:
                inboxes: All Inboxes.
            """
            super().__init__()
            self.inboxes = inboxes

    class ViewOpened(Message):
        """The cursor moved onto a saved view.

        Attributes:
            view: The view.
        """

        def __init__(self, view: View) -> None:
            """Make the message.

            Args:
                view: The view.
            """
            super().__init__()
            self.view = view

    class AccountOpened(Message):
        """The cursor moved onto an account's own row.

        Attributes:
            account: The account's id.
        """

        def __init__(self, account: str) -> None:
            """Make the message.

            Args:
                account: The account's id.
            """
            super().__init__()
            self.account = account

    def __init__(self, **options: object) -> None:
        """Make an empty sidebar, which :meth:`fill` fills.

        Args:
            **options: Textual's widget options, such as ``id``.
        """
        super().__init__("Accounts", **options)  # type: ignore[arg-type]
        self.show_root = False
        self.guide_depth = 2
        self._folder_nodes: dict[tuple[str, str], TreeNode[NodeData]] = {}
        self._account_nodes: dict[str, TreeNode[NodeData]] = {}
        self._view_nodes: dict[int, TreeNode[NodeData]] = {}
        self._inboxes_node: TreeNode[NodeData] | None = None
        self._shape: _Shape = ([], [], False)

    def process_label(self, label: str | Text) -> Text:
        """Take a label as plain text, never as markup (D20).

        Args:
            label: The label.

        Returns:
            It, as Rich text, on one line.
        """
        text = Text(label) if isinstance(label, str) else label
        return text.split()[0] if text.plain else text

    def fill(self, accounts: Sequence[AccountFolders], views: Sequence[View] = ()) -> None:
        """Show the views, All Inboxes, and the accounts and their folders, replacing what was
        shown.

        Args:
            accounts: Each account with its folders, in the config file's order, then the
                retired ones.
            views: The saved views, in the order made.
        """
        self.clear()
        self._folder_nodes.clear()
        self._account_nodes.clear()
        self._view_nodes.clear()
        self._shape = _shape(accounts, views)
        if views:
            level = self.root.add(_level_label(VIEWS), None, expand=True)
            for view in views:
                self._view_nodes[view.id] = level.add_leaf(_view_label(view), view)
        inboxes = all_inboxes(accounts)
        self._inboxes_node = None
        if inboxes is not None:
            self._inboxes_node = self.root.add_leaf(_inboxes_label(inboxes), inboxes)
        if not accounts:
            self.root.add_leaf(Text("No accounts yet: add one with mail-archive account add"))
        for entry in accounts:
            node = self.root.add(_account_label(entry), entry.account, expand=True)
            self._account_nodes[entry.id] = node
            if not entry.folders:
                node.add_leaf(Text(NOT_SYNCED, style="italic"), None)
            levels: dict[tuple[str, ...], TreeNode[NodeData]] = {(): node}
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

    def update(self, accounts: Sequence[AccountFolders], views: Sequence[View] = ()) -> None:
        """Show the accounts' folders as read again, as after a sync: their unread counts in
        place, so the cursor and the folds stay; or, when folders or views came, went or
        changed, afresh.

        Args:
            accounts: Each account with its folders, in the config file's order, then the
                retired ones.
            views: The saved views, in the order made.
        """
        if _shape(accounts, views) != self._shape:
            self.fill(accounts, views)
            return
        inboxes = all_inboxes(accounts)
        node = self._inboxes_node
        if node is not None and inboxes is not None and node.data != inboxes:
            node.data = inboxes
            node.set_label(_inboxes_label(inboxes))
        for view in views:  # The same names, but perhaps another query.
            self._view_nodes[view.id].data = view
        for entry in accounts:
            account = self._account_nodes[entry.id]
            label = _account_label(entry)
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

    def show_inboxes(self) -> None:
        """Move the cursor onto All Inboxes, open already, as :meth:`show_folder` does."""
        if self._inboxes_node is not None:
            self.call_after_refresh(self._move_to, self._inboxes_node)

    def show_view(self, view: View) -> None:
        """Move the cursor onto a view, open already, as :meth:`show_folder` does."""
        node = self._view_nodes.get(view.id)
        if node is not None:
            self.call_after_refresh(self._move_to, node)

    @property
    def view(self) -> View | None:
        """The view under the cursor, if it is on one."""
        node = self.cursor_node
        return node.data if node is not None and isinstance(node.data, View) else None

    def on_account(self, account: str) -> bool:
        """Whether the cursor is on an account's own row, which opens the account's last
        folder and stays: the app then leaves it there as it reads the folder again.

        Args:
            account: The account's id.

        Returns:
            Whether it is.
        """
        node = self.cursor_node
        data = node.data if node is not None else None
        if isinstance(data, RetiredAccount):
            return data.account == account
        return isinstance(data, Account) and data.id == account

    def _move_to(self, node: TreeNode[NodeData]) -> None:
        """Move the cursor onto a node, unless it is there already."""
        if self.cursor_node is not node:
            self.move_cursor(node)

    def on_tree_node_highlighted(self, event: Tree.NodeHighlighted[NodeData]) -> None:
        """Open a folder, All Inboxes, a view or an account as the cursor lands on it."""
        event.stop()
        self._open(event.node.data)

    def on_tree_node_selected(self, event: Tree.NodeSelected[NodeData]) -> None:
        """Choosing one, with Enter or a click, opens it too."""
        event.stop()
        self._open(event.node.data)

    def _open(self, data: NodeData) -> None:
        """Say that what a node holds is to open."""
        if isinstance(data, Folder):
            if data.source is not None:
                self.post_message(self.Opened(data))
        elif isinstance(data, AllInboxes):
            self.post_message(self.InboxesOpened(data))
        elif isinstance(data, View):
            self.post_message(self.ViewOpened(data))
        elif isinstance(data, Account):
            self.post_message(self.AccountOpened(data.id))
        elif isinstance(data, RetiredAccount):
            self.post_message(self.AccountOpened(data.account))


#: What the tree's nodes are: each account, retired or not, with its folders' names in order;
#: each view's id and name; and whether All Inboxes shows.
type _Shape = tuple[list[tuple[str, bool, tuple[str, ...]]], list[tuple[int, str]], bool]


def _shape(accounts: Sequence[AccountFolders], views: Sequence[View]) -> _Shape:
    """Describe the tree's nodes, so that a change to them fills it afresh."""
    folders = [
        (entry.id, entry.retired, tuple(folder.name for folder in entry.folders))
        for entry in accounts
    ]
    named = [(view.id, view.name) for view in views]
    return folders, named, all_inboxes(accounts) is not None


def _account_label(entry: AccountFolders) -> Text:
    """Label an account: a dot in its color, its name, and its unread count; a retired one, an
    open dot, its id, and the word "retired", all dimmed."""
    label = Text()
    account = entry.account
    if isinstance(account, RetiredAccount):
        label.append("○ ", style="dim")
        label.append(entry.name, style="bold dim")
        label.append("  retired", style="dim italic")
        return label
    label.append("● ", style=Style(color=account.color))
    label.append(entry.name, style="bold")
    if entry.unread:
        label.append(f"  {entry.unread:,}", style="dim")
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


def _inboxes_label(inboxes: AllInboxes) -> Text:
    """Label All Inboxes: its name, and the INBOXes' unread mail."""
    label = Text(ALL_INBOXES, style="bold")
    if inboxes.unread:
        label.append(f"  {inboxes.unread:,}", style="dim")
    return label


def _view_label(view: View) -> Text:
    """Label a saved view: its name, from the vault, as plain text (D20)."""
    return Text(one_line(view.name))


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
