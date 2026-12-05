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
letter case, with no format character but the joiners. Its query, as typed, which must parse
when it is saved (:func:`~mail_archive.core.search.parse_query`); one a later release saved, and
this one can't read, says why when it runs. Both are the user's text, but a vault can come from
elsewhere, so the TUI draws them through ``safe_line()``, as Rich ``Text`` (D20).

**No format characters (#217).** A name can't hold a Unicode format character (category Cf),
such as a left-to-right mark (U+200E) or a zero-width space (U+200B): most don't show, so a name
with one would be listed just as the name without it is. The message names the character by its
code point, never holding it. The bidirectional controls, format characters too, are refused as
before, with the other controls ``safe_line()`` strips. Two are allowed, the zero-width
non-joiner and joiner (U+200C, U+200D): Persian and some Indic scripts spell with them, and the
joiner makes several emoji one, such as a family. Names compare without them (:func:`_folded`),
and a name of nothing else is no name.

**Unique names (#135, #217).** Two names are one view's when they differ only in letter case,
in any script, in how an accent is encoded, or in the joiners: ``Äpfel`` and ``äpfel``, or
``é`` composed and decomposed. A name is kept as typed; only the comparison folds
(:func:`_folded`). SQLite's ``NOCASE`` folds ASCII letters alone, so the rule isn't in the
schema (vault migration 0010): :func:`add_view` and :func:`change_view` compare the name with
every other view's inside the write transaction that saves it, which holds ``vault.db``'s write
lock from its start, so no other writer can save a name between the look and the write. Views
that already clash, as a ``vault.db`` an earlier release wrote can hold, are kept as they are;
only a new clash is refused. A view whose name holds a format character, as such a ``vault.db``
can hold too, keeps that name as well; any other name it is given is checked as any.

Nothing here imports Textual (D6).

Typical usage example:

    with closing(vault.open_db()) as vault_db:
        view = add_view(vault_db, "From Ines", "from:ines after:6m")
    for view in views(cache):  # On the data thread, vault.db attached.
        print(view.name, view.query)
"""

import sqlite3
import unicodedata
from dataclasses import dataclass

from mail_archive.core.db import transaction
from mail_archive.core.search import QueryError, parse_query
from mail_archive.core.state import VAULT_SCHEMA
from mail_archive.core.text import safe_line

#: The longest a view's name can be, in characters.
MAX_NAME = 64

# The only format characters a view's name can hold, the zero-width non-joiner and joiner
# (U+200C, U+200D), as str.translate() takes them to leave them out (#217).
_JOINERS = dict.fromkeys((0x200C, 0x200D))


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


def check_view(name: str, query: str, *, saved: str | None = None) -> tuple[str, str]:
    """Check a view's name and query, as typed.

    Args:
        name: Its name.
        query: Its query.
        saved: The name the view has, as saved, which it can keep though it holds a format
            character or nothing but the joiners, as an earlier release could save it; None for
            a new view.

    Returns:
        Both, without the white space around them.

    Raises:
        ViewError: If the name is empty, too long or more than one line of plain text, holds a
            format character but the joiners, which the message names by its code point, or
            nothing but them; or if the query can't be read.
    """
    name, query = name.strip(), query.strip()
    if not name:
        raise ViewError("Give the view a name.")
    if len(name) > MAX_NAME:
        raise ViewError(f"A view's name can be {MAX_NAME} characters at most.")
    if safe_line(name) != name:
        raise ViewError("A view's name is one line of plain text.")
    if name != saved:  # The view keeps the name it has (#217).
        if not name.translate(_JOINERS).strip():
            raise ViewError("Give the view a name.")
        for character in name:
            if unicodedata.category(character) == "Cf" and ord(character) not in _JOINERS:
                code, called = ord(character), unicodedata.name(character)
                raise ViewError(
                    f"A view's name can't hold U+{code:04X} ({called}), which may not show."
                )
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
            name, in any letter case.
        sqlite3.Error: If ``vault.db`` can't be written.
    """
    name, query = check_view(name, query)
    with transaction(vault_db):
        _refuse_a_taken_name(vault_db, name)
        cursor = vault_db.execute("INSERT INTO views (name, query) VALUES (?, ?)", (name, query))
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
        ViewError: If it is gone, as when another window deleted it, it can't be saved as given,
            or another view has the name in any letter case. A view that keeps its name exactly
            as it is, as when only its query changes, isn't refused for it, even where that name
            already clashes with another view's, or holds a format character (#217); so the
            name is checked once the one saved is read, under the write lock.
        sqlite3.Error: If ``vault.db`` can't be written.
    """
    with transaction(vault_db):
        row = vault_db.execute("SELECT name FROM views WHERE id = ?", (view_id,)).fetchone()
        if row is None:
            raise ViewError("That view is gone: it was deleted elsewhere.")
        name, query = check_view(name, query, saved=row[0])
        if name != row[0]:
            _refuse_a_taken_name(vault_db, name, view_id)
        vault_db.execute(
            "UPDATE views SET name = ?, query = ? WHERE id = ?", (name, query, view_id)
        )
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


def _folded(name: str) -> str:
    """Fold a view's name for comparing: two names that fold alike are one view's.

    This is its canonical caseless form (the Unicode Standard, section 3.13): decomposed (NFD),
    casefolded, then decomposed again, since casefolding can leave a string out of its normal
    form. So letter case doesn't count, in any script, nor whether an accent is composed or
    decomposed; and casefolding is full, so ``Straße`` and ``STRASSE`` are one name too.

    The zero-width non-joiner and joiner (U+200C, U+200D) are left out (#217). They are the
    only format characters a new name can hold (:func:`check_view`), as they don't always go
    unseen: the joiner makes several emoji one, such as a family, and Persian, and some Indic
    scripts, spell with the non-joiner. Between most letters, though, neither shows, so
    ``Work`` with one inside would be listed as ``Work`` is. Left out, they make the two one
    name, and so, too, two names that draw differently, as an emoji family and its people side
    by side do. Folder names leave them out as well, with the other format characters HFS+
    ignores (:func:`~mail_archive.core.vault.fold_key`), and as there, they go first, so that
    no combining mark is left out of its canonical order.

    Args:
        name: The name.

    Returns:
        Its folded form, only ever compared, never stored.
    """
    kept = name.translate(_JOINERS)
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", kept).casefold())


def _refuse_a_taken_name(
    vault_db: sqlite3.Connection, name: str, view_id: int | None = None
) -> None:
    """Refuse a name if another view has it, in any letter case, or but for the joiners
    (:func:`_folded`).

    Call it inside the write transaction that saves the name: no other connection can then
    save one like it between this look and that write. Every name is read, as views are few.

    Args:
        vault_db: ``vault.db``'s own connection, in a write transaction.
        name: The name to save, checked (:func:`check_view`).
        view_id: The view that is to have it, which isn't another; None for a new view.

    Raises:
        ViewError: If another view has the name.
    """
    folded = _folded(name)
    others = vault_db.execute("SELECT name FROM views WHERE id IS NOT ?", (view_id,)).fetchall()
    if any(_folded(other) == folded for (other,) in others):
        raise ViewError(f'There is a view called "{name}" already.')
