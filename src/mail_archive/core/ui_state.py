"""The TUI's state on this machine, kept in ``cache.db``'s ``ui_state`` table (D19).

What the TUI was left showing, so that the next launch opens on it: the scope switch, and, as
later tickets add them, the last folder for each account (#12), Explorer's mode and position,
and pane sizes. Each entry is a key and a text value, one row per key (cache migration 0006).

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

from mail_archive.core.listing import Scope

#: The scope switch's key.
SCOPE = "scope"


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
