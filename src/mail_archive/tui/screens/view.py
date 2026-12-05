"""Saving a view (#12): ``N`` saves a new one, from the search shown or a query typed, and ``E``
edits or deletes the one shown or under the sidebar's cursor.

The form takes a name and a query in search's syntax; ``Enter`` in the name goes on to the
query, and in the query saves. What can't be saved, as a query that doesn't read or a name
another view has, is said in the form, which stays open. Delete asks again before it deletes;
the mail a view finds stays as it is.

The write runs on a thread worker (D6), through ``vault.db``'s own connection
(:mod:`mail_archive.core.views`), since views are vault data (D19). With no vault yet, saving
makes one, as the first archive would, so a view is never kept anywhere else.

The name and the query are shown by Textual's ``Input``, as plain text, through ``one_line()``:
a vault from elsewhere can hold controls in them (D20). A field saved as shown keeps what
``vault.db`` holds, not that safe copy. What the form says is drawn as Rich ``Text``.
"""

import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

from rich.text import Text
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Static
from textual.worker import WorkerCancelled, WorkerFailed

from mail_archive.core.db import DatabaseError
from mail_archive.core.vault import VaultError, open_vault
from mail_archive.core.views import (
    MAX_NAME,
    View,
    ViewError,
    add_view,
    change_view,
    check_view,
    delete_view,
)
from mail_archive.tui.text import one_line
from mail_archive.tui.theme import color

#: What can go wrong writing a view, besides what is wrong with it: each says why.
_EXPECTED = (VaultError, DatabaseError, sqlite3.Error, OSError)


@dataclass(frozen=True, slots=True)
class ViewSaved:
    """What the form did.

    Attributes:
        view: The view as saved, or the one deleted.
        deleted: Whether it was deleted.
    """

    view: View
    deleted: bool = False


def save_view(
    vault_root: Path, check_mounts: bool, view: View | None, name: str, query: str
) -> ViewSaved | str:
    """Save a new view, or a view changed, in the vault; run on a thread worker.

    Args:
        vault_root: The vault's directory, from the config file.
        check_mounts: Read ``/etc/fstab`` as the vault is opened, as the run's backends say.
        view: The view changed, or None for a new one.
        name: Its name, as typed.
        query: Its query, as typed.

    Returns:
        What was saved, or why it wasn't, for the user.
    """
    try:
        vault = open_vault(vault_root, create=True, check_mounts=check_mounts)
        with closing(vault.open_db()) as vault_db:
            if view is None:
                return ViewSaved(add_view(vault_db, name, query))
            return ViewSaved(change_view(vault_db, view.id, name, query))
    except ViewError as error:
        return str(error)
    except _EXPECTED as error:
        return f"Can't save the view: {error}"


def remove_view(vault_root: Path, check_mounts: bool, view: View) -> ViewSaved | str:
    """Delete a view from the vault; run on a thread worker.

    Args:
        vault_root: The vault's directory.
        check_mounts: Read ``/etc/fstab`` as the vault is opened.
        view: The view.

    Returns:
        What was deleted, or why it wasn't, for the user.
    """
    try:
        vault = open_vault(vault_root, create=True, check_mounts=check_mounts)
        with closing(vault.open_db()) as vault_db:
            delete_view(vault_db, view.id)
    except _EXPECTED as error:
        return f"Can't delete the view: {error}"
    return ViewSaved(view, deleted=True)


class ViewScreen(ModalScreen[ViewSaved | None]):
    """The form that saves a view, or changes or deletes one; ``Esc`` closes it, saving
    nothing.

    Attributes:
        view: The view it edits, or None for a new one.
    """

    DEFAULT_CSS = """
    ViewScreen { align: center middle; }
    ViewScreen > #view-form {
        width: 80; max-width: 100%; height: auto; max-height: 90%;
        border: round $accent; background: $surface; padding: 0 1;
    }
    ViewScreen .row { height: 1; }
    ViewScreen .label { width: 8; }
    ViewScreen Input { width: 1fr; }
    ViewScreen #view-hint { color: $text-muted; margin-top: 1; }
    ViewScreen #view-buttons { height: 1; margin-top: 1; }
    ViewScreen #view-buttons > Button { margin-right: 2; }
    ViewScreen #view-result { margin-top: 1; }
    """

    BINDINGS = [Binding("escape", "close", "Cancel", show=False)]

    def __init__(
        self,
        *,
        vault_root: Path,
        check_mounts: bool,
        view: View | None = None,
        query: str = "",
        **options: Any,
    ) -> None:
        """Make the form.

        Args:
            vault_root: The vault's directory, where the view is kept.
            check_mounts: Read ``/etc/fstab`` as the vault is opened, as the run's backends say.
            view: The view to edit; None for a new one.
            query: A new view's query to start from, such as the search shown.
            **options: Textual's screen options.
        """
        super().__init__(**options)
        self.view = view
        self._vault_root = vault_root
        self._check_mounts = check_mounts
        self._name = view.name if view is not None else ""
        self._query = view.query if view is not None else query
        self._writing = False
        self._deleting = False

    def compose(self) -> Any:
        """Lay out the name, the query, the buttons and the line that says how it went.

        Yields:
            The form.
        """
        with VerticalScroll(id="view-form") as form:
            form.can_focus = False  # Tab goes from one field to the next.
            form.border_title = "Save a view" if self.view is None else "Edit the view"
            with Horizontal(classes="row"):
                yield Static("Name", classes="label")
                name = one_line(self._name)
                yield Input(name, compact=True, max_length=MAX_NAME, id="view-name")
            with Horizontal(classes="row"):
                yield Static("Query", classes="label")
                yield Input(one_line(self._query), compact=True, id="view-query")
            hint = "As in search: from:me, to:me, is:needs-reply, after:30d, has:attachment"
            yield Static(Text(hint), id="view-hint")
            with Horizontal(id="view-buttons"):
                yield Button("Save the view", id="view-save", compact=True, variant="primary")
                if self.view is not None:
                    yield Button("Delete the view", id="view-delete", compact=True)
            yield Static(Text("Esc closes, and saves nothing.", style="dim"), id="view-result")

    def on_mount(self) -> None:
        """Start in the name; to edit a view, at its end."""
        self.query_one("#view-name", Input).focus()

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        """Go on from the name to the query; save from the query."""
        event.stop()
        if event.input.id == "view-name":
            self.query_one("#view-query", Input).focus()
            return
        await self._save()

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        """Save the view, or delete it once asked again."""
        event.stop()
        if event.button.id == "view-save":
            await self._save()
        elif event.button.id == "view-delete":
            await self._delete()

    async def _save(self) -> None:
        """Save what the form says, once it reads; a view keeps the name it has, though it
        holds a format character (#217)."""
        name = self._typed("#view-name", self._name)
        query = self._typed("#view-query", self._query)
        try:
            check_view(name, query, saved=self.view.name if self.view is not None else None)
        except ViewError as error:
            self._say(str(error), "danger")
            return
        write = partial(save_view, self._vault_root, self._check_mounts, self.view, name, query)
        await self._write(write)

    def _typed(self, field: str, given: str) -> str:
        """Read a field: what was typed, or, where it is as shown, what it was given, never its
        safe copy, so that saving changes nothing the user didn't."""
        value = self.query_one(field, Input).value
        return given if value == one_line(given) else value

    async def _delete(self) -> None:
        """Ask again; on the second press, delete the view."""
        if self.view is None:
            return
        if not self._deleting:
            self._deleting = True
            self._say(
                f'Press Delete again to delete "{one_line(self.view.name)}". The mail it finds '
                "stays as it is.",
                "warning",
            )
            return
        await self._write(partial(remove_view, self._vault_root, self._check_mounts, self.view))

    async def _write(self, write: Callable[[], ViewSaved | str]) -> None:
        """Write on a thread worker, then close with what was written, or say why not; say
        nothing if the run ends first."""
        if self._writing:
            return
        self._writing = True
        for button in self.query(Button):
            button.disabled = True
        worker = self.run_worker(write, thread=True, group="view", exit_on_error=False)
        try:
            result = await worker.wait()
        except WorkerCancelled:  # The run is ending: nothing to say it in; the write goes on.
            return  # After the finally, which gives the buttons back.
        except WorkerFailed as failed:  # A bug: said in the form, never a crash.
            result = f"Can't save the view: {failed.error or type(failed.error).__name__}."
        finally:
            self._writing = False
            for button in self.query(Button):
                button.disabled = False
        if isinstance(result, ViewSaved):
            self.dismiss(result)
        else:
            self._deleting = False
            self._say(result, "danger")

    def _say(self, message: str, variable: str) -> None:
        """Say how it went, under the buttons, in a semantic color."""
        style = color(self, variable)
        self.query_one("#view-result", Static).update(Text(one_line(message), style=style))

    def action_close(self) -> None:
        """Close the form, saving nothing; not while a write runs, which would save all the
        same."""
        if not self._writing:
            self.dismiss(None)
