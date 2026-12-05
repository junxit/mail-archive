"""The TUI's state on this machine, kept in ``cache.db``'s ``ui_state`` table (D19).

What the TUI was left showing, so that the next launch opens on it: the scope switch; the last
folder of each account (#12), ``last_folder:<account id>``, and the account last used,
``last_account``, whose folder the TUI opens in; All Inboxes or a saved view, when the TUI was
left in either (#132), and All Inboxes under a view opened over them (#225), ``left_in``, which
opening a folder takes away; Explorer's mode and position in each folder (#11),
``explorer:<account id>:<folder>``, as JSON (:class:`~mail_archive.core.explorer.Position`),
and in All Inboxes and each saved view (#163), ``explorer_in:all_inboxes`` and
``explorer_in:view:<id>``; and, as later tickets add them, pane sizes.
Each entry is a key and a text value, one row per key (cache migration 0006).

Losing it is harmless, as ``cache.db`` is disposable (D8): an entry that is missing, or holds a
value the app doesn't know, reads as the default. Saved views, tags and templates aren't UI
state but vault data, in ``vault.db``.

Each function takes a connection to ``cache.db`` first, as the TUI's data thread runs it
(:meth:`mail_archive.tui.data.MailData.call`), so the UI thread never touches the disk (D6).

Typical usage example:

    scope = await data.call(ui_state.saved_scope)
    await data.call(ui_state.keep_scope, Scope.VAULT)
"""

import sqlite3

from mail_archive.core.explorer import Position
from mail_archive.core.listing import Scope

#: The scope switch's key.
SCOPE = "scope"

#: The key of the account last used, whose last folder the TUI opens in.
LAST_ACCOUNT = "last_account"

#: Before an account's id, the key of its last folder, whose name is the value.
LAST_FOLDER = "last_folder:"

#: The key of where the TUI was left when that wasn't a folder (#132): All Inboxes, as
#: :data:`ALL_INBOXES`, or a saved view, as :data:`VIEW` and the view's id, then :data:`OVER`
#: and :data:`ALL_INBOXES` when it was opened over them (#225). With none, the TUI opens in the
#: last account's last folder.
LEFT_IN = "left_in"

#: :data:`LEFT_IN`'s value for All Inboxes.
ALL_INBOXES = "all_inboxes"

#: Before a saved view's id, :data:`LEFT_IN`'s value for that view: only its id, since views are
#: vault data (D19), so that renaming one can't leave a stale name here.
VIEW = "view:"

#: Between a view's id and :data:`ALL_INBOXES`, for a view opened over All Inboxes (#225), so
#: that ``Esc`` gives them back after a restart as before one: ``view:3 over all_inboxes``. A
#: view kept without it, as #132's release kept every one, has the last folder under it.
OVER = " over "

#: Where the TUI was left when that wasn't a folder, as :func:`left_in` reads it: All Inboxes, as
#: :data:`ALL_INBOXES`; a view's id, for a view with the last folder under it; or a view's id and
#: :data:`ALL_INBOXES`, for a view opened over All Inboxes (#225).
type Left = str | int | tuple[int, str]

#: Before an account's id, a colon and a folder's name, the key of Explorer's position in that
#: folder. Account ids hold no colon (D7), so the first after this names the folder.
EXPLORER = "explorer:"

#: Before All Inboxes or a saved view, named as :data:`LEFT_IN` names them, the key of
#: Explorer's position there (#163): ``explorer_in:all_inboxes``, or ``explorer_in:view:3``, a
#: view by its id alone. No key of a folder's begins so.
EXPLORER_IN = "explorer_in:"

#: Where Explorer is kept other than in a folder (#163): All Inboxes, as :data:`ALL_INBOXES`, or a
#: saved view, by its id.
type ExplorerPlace = str | int


def get(cache: sqlite3.Connection, key: str) -> str | None:
    """Read an entry.

    Args:
        cache: A connection to ``cache.db``.
        key: The entry's key, such as :data:`SCOPE`.

    Returns:
        Its value, or None when none is kept.

    Raises:
        sqlite3.Error: If the table can't be read.
    """
    row = cache.execute("SELECT value FROM ui_state WHERE key = ?", (key,)).fetchone()
    return None if row is None else row[0]


def put(cache: sqlite3.Connection, key: str, value: str) -> None:
    """Keep an entry, in place of the one kept before.

    It is one statement in autocommit mode, so it is atomic on its own and locks only
    ``cache.db``. :func:`~mail_archive.core.db.transaction`'s ``BEGIN IMMEDIATE`` would take
    the write lock of every database the connection has attached as well: on the TUI's data
    thread, ``vault.db``'s, which would make a pick wait out another writer there, such as an
    archive, for up to :data:`~mail_archive.core.db.BUSY_TIMEOUT`.

    Args:
        cache: A connection to ``cache.db``, in autocommit mode with no transaction open.
        key: The entry's key, such as :data:`SCOPE`.
        value: Its value.

    Raises:
        sqlite3.Error: If it can't be written.
    """
    cache.execute(
        "INSERT INTO ui_state (key, value) VALUES (?, ?)"
        " ON CONFLICT (key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def saved_scope(cache: sqlite3.Connection) -> Scope:
    """Read the scope switch as it was left.

    Args:
        cache: A connection to ``cache.db``.

    Returns:
        The scope kept, or All when none is kept, or the one kept isn't a scope this app knows.

    Raises:
        sqlite3.Error: If the table can't be read.
    """
    value = get(cache, SCOPE)
    try:
        return Scope.ALL if value is None else Scope(value)
    except ValueError:  # A word this app doesn't know.
        return Scope.ALL


def keep_scope(cache: sqlite3.Connection, scope: Scope) -> None:
    """Keep the scope switch as picked, for the next launch.

    Args:
        cache: A connection to ``cache.db``, in autocommit mode.
        scope: The scope.

    Raises:
        sqlite3.Error: If it can't be written.
    """
    put(cache, SCOPE, scope.value)


def last_folders(cache: sqlite3.Connection) -> tuple[str | None, dict[str, str]]:
    """Read where the TUI was left: the account last used, and each account's last folder.

    Args:
        cache: A connection to ``cache.db``.

    Returns:
        The account's id, or None when none is kept; and each account's last folder's name, by
        the account's id. A folder or account gone since is the caller's to pass over.

    Raises:
        sqlite3.Error: If the table can't be read.
    """
    folders = {
        key.removeprefix(LAST_FOLDER): value
        for key, value in cache.execute(
            "SELECT key, value FROM ui_state WHERE substr(key, 1, ?) = ?",
            (len(LAST_FOLDER), LAST_FOLDER),
        )
    }
    return get(cache, LAST_ACCOUNT), folders


def keep_folder(cache: sqlite3.Connection, account: str, folder: str) -> None:
    """Keep a folder as its account's last, and its account as the one last used.

    Args:
        cache: A connection to ``cache.db``, in autocommit mode.
        account: The account's id.
        folder: The folder's name, as the sidebar lists it.

    Raises:
        sqlite3.Error: If it can't be written.
    """
    put(cache, LAST_FOLDER + account, folder)
    put(cache, LAST_ACCOUNT, account)


def left_in(cache: sqlite3.Connection) -> Left | None:
    """Read where the TUI was left, when that was All Inboxes or a saved view (#132), and what
    a view was opened over (#225).

    Args:
        cache: A connection to ``cache.db``.

    Returns:
        :data:`ALL_INBOXES`; the view's id, for a view with the last folder under it, as #132's
        release kept every view; or the view's id and :data:`ALL_INBOXES`, for a view opened
        over All Inboxes. None for the last folder: when none is kept, as once a folder was
        opened, or the value kept isn't one this app writes. A view gone since is the caller's
        to pass over.

    Raises:
        sqlite3.Error: If the table can't be read.
    """
    value = get(cache, LEFT_IN)
    if value == ALL_INBOXES:
        return ALL_INBOXES
    if value is None or not value.startswith(VIEW):
        return None
    digits, over, under = value.removeprefix(VIEW).partition(OVER)
    if over and under != ALL_INBOXES:
        return None
    view = _view_id(digits)
    if view is None:
        return None
    return (view, ALL_INBOXES) if over else view


def _view_id(digits: str) -> int | None:
    """Read a view's id as this app writes it: plain digits, from 1; None for anything else."""
    try:
        view = int(digits)
    except ValueError:
        return None
    # int() also takes signs, spaces, underscores and other scripts' digits.
    if view <= 0 or str(view) != digits:
        return None
    return view


def keep_left_in(cache: sqlite3.Connection, left: Left | None) -> None:
    """Keep where the TUI is left, for the next launch, when that is All Inboxes or a saved
    view, with All Inboxes when the view was opened over them (#225); or take it away, as once
    a folder opens, so that the TUI opens in the last folder. Either is one statement in
    autocommit mode, as :func:`put` is.

    Args:
        cache: A connection to ``cache.db``, in autocommit mode.
        left: :data:`ALL_INBOXES`; a view's id, for a view with the last folder under it; or a
            view's id and :data:`ALL_INBOXES`, for a view opened over All Inboxes. None for the
            last folder.

    Raises:
        sqlite3.Error: If it can't be written.
    """
    if left is None:
        cache.execute("DELETE FROM ui_state WHERE key = ?", (LEFT_IN,))
    elif left == ALL_INBOXES:
        put(cache, LEFT_IN, ALL_INBOXES)
    elif isinstance(left, tuple):
        view, under = left
        put(cache, LEFT_IN, f"{VIEW}{view}{OVER}{under}")
    else:
        put(cache, LEFT_IN, f"{VIEW}{left}")


def explorer_positions(cache: sqlite3.Connection) -> dict[tuple[str, str], Position]:
    """Read where Explorer was left in each folder (#11).

    Args:
        cache: A connection to ``cache.db``.

    Returns:
        Each folder's position, by its account's id and its name. One that can't be read
        reads as the default, the List; a folder or account gone since is the caller's to
        pass over.

    Raises:
        sqlite3.Error: If the table can't be read.
    """
    found = {}
    for key, value in cache.execute(
        "SELECT key, value FROM ui_state WHERE substr(key, 1, ?) = ?",
        (len(EXPLORER), EXPLORER),
    ):
        account, colon, folder = key.removeprefix(EXPLORER).partition(":")
        if colon:
            found[account, folder] = Position.loads(value)
    return found


def keep_explorer(cache: sqlite3.Connection, account: str, folder: str, position: Position) -> None:
    """Keep where Explorer is in a folder, for the next launch.

    Args:
        cache: A connection to ``cache.db``, in autocommit mode.
        account: The account's id.
        folder: The folder's name, as the sidebar lists it.
        position: The position.

    Raises:
        sqlite3.Error: If it can't be written.
    """
    put(cache, f"{EXPLORER}{account}:{folder}", position.dumps())


def explorer_places(cache: sqlite3.Connection) -> dict[ExplorerPlace, Position]:
    """Read where Explorer was left in All Inboxes and in each saved view (#163).

    Args:
        cache: A connection to ``cache.db``.

    Returns:
        Each one's position: All Inboxes' by :data:`ALL_INBOXES`, and a view's by its id. One
        that can't be read reads as the default, the List; a key this app doesn't write is
        passed over, and a view gone since is the caller's to pass over.

    Raises:
        sqlite3.Error: If the table can't be read.
    """
    found: dict[ExplorerPlace, Position] = {}
    for key, value in cache.execute(
        "SELECT key, value FROM ui_state WHERE substr(key, 1, ?) = ?",
        (len(EXPLORER_IN), EXPLORER_IN),
    ):
        place = key.removeprefix(EXPLORER_IN)
        if place == ALL_INBOXES:
            found[ALL_INBOXES] = Position.loads(value)
        elif place.startswith(VIEW) and (view := _view_id(place.removeprefix(VIEW))) is not None:
            found[view] = Position.loads(value)
    return found


def keep_explorer_in(cache: sqlite3.Connection, place: ExplorerPlace, position: Position) -> None:
    """Keep where Explorer is in All Inboxes or a saved view, for the next launch (#163).

    Args:
        cache: A connection to ``cache.db``, in autocommit mode.
        place: :data:`ALL_INBOXES`, or the view's id.
        position: The position.

    Raises:
        sqlite3.Error: If it can't be written.
    """
    named = ALL_INBOXES if place == ALL_INBOXES else f"{VIEW}{place}"
    put(cache, f"{EXPLORER_IN}{named}", position.dumps())
