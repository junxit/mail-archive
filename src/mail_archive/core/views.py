"""Saved views (#12): named queries in search's syntax, which the TUI lists under Views and runs
through the search engine (:func:`mail_archive.core.listing.found`), so a view is always what
the mail says now, after a sync too.

**Where they live.** Views are vault data, not UI state (D19): ``vault.db``'s ``views`` table
(vault migration 0006), so they travel with the vault, to another machine or a copy of it. A
new ``vault.db`` starts with the defaults: Needs reply (``is:needs-reply after:30d``), Starred
(``is:starred``) and Attachments (``has:attachment``). The stand-in that the TUI reads before
there is a vault has them too, so they show from the first launch.

**Reading and writing.** :func:`views` reads them through a connection with ``vault.db``
attached, as the TUI's data thread has, which never writes it. :func:`add_view`,
:func:`change_view` and :func:`delete_view` write through ``vault.db``'s own connection
(:meth:`~mail_archive.core.vault.Vault.open_db`), each in one write transaction, which the TUI
runs on a thread worker (D6).

**What a view holds.** Its name: one line of at most :data:`MAX_NAME` characters, unique in any
letter case. Its query, as typed, which must parse when it is saved
(:func:`~mail_archive.core.search.parse_query`); one a later release saved, and this one can't
read, says why when it runs. Both are the user's text, but a vault can come from elsewhere, so
the TUI draws them through ``safe_line()``, as Rich ``Text`` (D20).

Nothing here imports Textual (D6).

Typical usage example:

    with closing(vault.open_db()) as vault_db:
        view = add_view(vault_db, "From Ines", "from:ines after:6m")
    for view in views(cache):  # On the data thread, vault.db attached.
        print(view.name, view.query)
"""

import sqlite3
from dataclasses import dataclass

from mail_archive.core.db import transaction
from mail_archive.core.search import QueryError, parse_query
from mail_archive.core.state import VAULT_SCHEMA
from mail_archive.core.text import safe_line

#: The longest a view's name can be, in characters.
MAX_NAME = 64


@dataclass(frozen=True, slots=True)
class View:
    """One saved view.

    Attributes:
        id: Its row in ``vault.db``'s ``views``.
        name: What the sidebar calls it.
        query: Its query, in search's syntax, as typed.
    """

    id: int
    name: str
    query: str


class ViewError(ValueError):
    """A view that can't be saved as given. The message says why, for the user."""


def views(cache: sqlite3.Connection) -> list[View]:
    """Read the saved views, in the order they were made.

    Args:
        cache: A connection with ``vault.db`` attached
            (:func:`~mail_archive.core.state.attach_vault`).

    Returns:
        The views.

    Raises:
        sqlite3.Error: If they can't be read.
    """
    rows = cache.execute(f"SELECT id, name, query FROM {VAULT_SCHEMA}.views ORDER BY id")  # noqa: S608
    return [View(row_id, name, query) for row_id, name, query in rows]


def check_view(name: str, query: str) -> tuple[str, str]:
    """Check a view's name and query, as typed.

    Args:
        name: Its name.
        query: Its query.

    Returns:
        Both, without the white space around them.

    Raises:
        ViewError: If the name is empty, too long or more than one line of plain text, or the
            query can't be read.
    """
    name, query = name.strip(), query.strip()
    if not name:
        raise ViewError("Give the view a name.")
    if len(name) > MAX_NAME:
        raise ViewError(f"A view's name can be {MAX_NAME} characters at most.")
    if safe_line(name) != name:
        raise ViewError("A view's name is one line of plain text.")
    try:
        parse_query(query)
    except QueryError as error:
        raise ViewError(f"Can't read the query: {error}") from None
    return name, query


def add_view(vault_db: sqlite3.Connection, name: str, query: str) -> View:
    """Save a new view, after the others.

    Args:
        vault_db: ``vault.db``'s own connection.
        name: Its name, as typed.
        query: Its query, as typed.

    Returns:
        The view saved.

    Raises:
        ViewError: If it can't be saved as given (:func:`check_view`), or another view has the
            name.
        sqlite3.Error: If ``vault.db`` can't be written.
    """
    name, query = check_view(name, query)
    try:
        with transaction(vault_db):
            cursor = vault_db.execute(
                "INSERT INTO views (name, query) VALUES (?, ?)", (name, query)
            )
    except sqlite3.IntegrityError:
        raise ViewError(f'There is a view called "{name}" already.') from None
    return View(cursor.lastrowid or 0, name, query)  # An INSERT always gives a row id.


def change_view(vault_db: sqlite3.Connection, view_id: int, name: str, query: str) -> View:
    """Give a view another name or query.

    Args:
        vault_db: ``vault.db``'s own connection.
        view_id: The view's id.
        name: Its name, as typed.
        query: Its query, as typed.

    Returns:
        The view as saved.

    Raises:
        ViewError: If it can't be saved as given, another view has the name, or it is gone, as
            when another window deleted it.
        sqlite3.Error: If ``vault.db`` can't be written.
    """
    name, query = check_view(name, query)
    try:
        with transaction(vault_db):
            cursor = vault_db.execute(
                "UPDATE views SET name = ?, query = ? WHERE id = ?", (name, query, view_id)
            )
    except sqlite3.IntegrityError:
        raise ViewError(f'There is a view called "{name}" already.') from None
    if cursor.rowcount == 0:
        raise ViewError("That view is gone: it was deleted elsewhere.")
    return View(view_id, name, query)


def delete_view(vault_db: sqlite3.Connection, view_id: int) -> bool:
    """Delete a view. The mail it finds stays as it is.

    Args:
        vault_db: ``vault.db``'s own connection.
        view_id: The view's id.

    Returns:
        Whether it was there to delete.

    Raises:
        sqlite3.Error: If ``vault.db`` can't be written.
    """
    with transaction(vault_db):
        cursor = vault_db.execute("DELETE FROM views WHERE id = ?", (view_id,))
    return cursor.rowcount > 0
