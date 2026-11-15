"""The settings screen (``,``): the files the app uses, the theme and the glyph set, and the
accounts, with the way to add one (docs/PLAN.md §6.2 and §6.4).

A new theme or glyph set applies at once, and is saved in the config file as ``theme`` or
``glyphs`` (:meth:`~mail_archive.tui.app.MailArchiveApp.set_look`), which keeps the file's
comments. Nothing here reads the disk: the paths and the accounts are the app's own, and the
saving is a job on a thread worker (D6). Account names and addresses, and the paths, are drawn
as plain ``Text`` through :func:`~mail_archive.tui.text.one_line` (D20).
"""

from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from rich.style import Style
from rich.table import Table
from rich.text import Text
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, RadioButton, RadioSet, Static

from mail_archive.config import Account
from mail_archive.core.state import Place
from mail_archive.tui.screens.add_account import AddAccountScreen
from mail_archive.tui.text import one_line
from mail_archive.tui.theme import GLYPH_SETS, THEMES, Glyphs

if TYPE_CHECKING:
    from mail_archive.tui.app import MailArchiveApp

#: Each theme's and glyph set's words on the screen, by its name in ``config.toml``.
THEME_WORDS = {"dark": "Dark", "light": "Light"}
GLYPH_WORDS = {"unicode": "Unicode", "nerd": "Nerd Font", "ascii": "ASCII"}


class SettingsScreen(ModalScreen[None]):
    """The settings; ``Esc`` or ``q`` closes them."""

    DEFAULT_CSS = """
    SettingsScreen { align: center middle; }
    SettingsScreen > #settings {
        width: 80; max-width: 100%; height: auto; max-height: 100%;
        border: round $accent; background: $surface; padding: 0 1;
    }
    SettingsScreen .heading { text-style: bold; color: $accent; }
    SettingsScreen .gap { margin-top: 1; }
    SettingsScreen .row { height: auto; }
    SettingsScreen .label { width: 9; }
    SettingsScreen RadioSet { layout: horizontal; width: 1fr; background: transparent; }
    SettingsScreen RadioSet > RadioButton { width: auto; margin-right: 2; }
    SettingsScreen #add-account { margin-top: 1; }
    SettingsScreen #settings-note { color: $text-muted; margin-top: 1; }
    """

    BINDINGS = [
        Binding("escape", "dismiss", "Close", show=False),
        Binding("q", "dismiss", "Close", show=False),
    ]

    AUTO_FOCUS = "#theme"

    @property
    def mail_app(self) -> MailArchiveApp:
        """The app, with its config and backends."""
        return cast("MailArchiveApp", self.app)

    def compose(self) -> Any:
        """Lay out the look, the files and the accounts.

        Yields:
            The scrolling box of settings.
        """
        app = self.mail_app
        with VerticalScroll(id="settings") as box:
            box.can_focus = False  # Tab goes from one setting to the next.
            box.border_title = "Settings"
            yield Static("Look", classes="heading")
            with Horizontal(classes="row"):
                yield Static("Theme", classes="label")
                with RadioSet(id="theme", compact=True):
                    for name in THEMES:
                        yield RadioButton(
                            Text(THEME_WORDS[name]),
                            value=name == app.config.theme,
                            id=f"theme-{name}",
                        )
            with Horizontal(classes="row"):
                yield Static("Glyphs", classes="label")
                with RadioSet(id="glyphs", compact=True):
                    for name, glyphs in GLYPH_SETS.items():
                        yield RadioButton(
                            _glyph_label(GLYPH_WORDS[name], glyphs),
                            value=name == app.config.glyphs,
                            id=f"glyphs-{name}",
                        )
            yield Static("Files", classes="heading gap")
            yield Static(self._files(), id="files")
            yield Static("Accounts", classes="heading gap")
            yield Static(self._accounts(), id="accounts")
            yield Button("Add an account", id="add-account", compact=True)
            yield Static(self._note(), id="settings-note")

    def _files(self) -> Table:
        """Say where the config file, the vault and the app data are, each path folded onto
        the lines below rather than cut short."""
        app = self.mail_app
        table = Table(box=None, show_header=False, padding=(0, 1, 0, 0), expand=True)
        table.add_column(style="bold", no_wrap=True, width=8)
        table.add_column(overflow="fold", ratio=1)
        for what, path in (
            ("Config", app.backends.config_path),
            ("Vault", app.config.vault),
            ("App data", app.backends.data_dir),
        ):
            table.add_row(Text(what), Text(one_line(_shown(path))))
        return table

    def _accounts(self) -> Text:
        """List the accounts: each one's color, name, id, address and server."""
        return accounts_text(self.mail_app.config.accounts)

    def _note(self) -> Text:
        """Say how to close the screen, and where the changes go."""
        where = "the demo's own config file" if self.mail_app.backends.demo else "the config file"
        return Text(f"Esc closes. A change applies at once, and is saved in {where}.")

    def on_screen_resume(self) -> None:
        """List the accounts again, as after one was added."""
        self.query_one("#accounts", Static).update(self._accounts())

    def on_radio_set_changed(self, event: RadioSet.Changed) -> None:
        """Change the theme or the glyph set, at once."""
        event.stop()
        pressed = event.pressed.id or ""
        kind, _, name = pressed.partition("-")
        if kind == "theme":
            self.mail_app.set_look(theme=name)
        elif kind == "glyphs":
            self.mail_app.set_look(glyphs=name)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Open the add-account screen."""
        event.stop()
        if event.button.id == "add-account":
            app = self.mail_app
            self.app.push_screen(
                AddAccountScreen(
                    taken=tuple(account.id for account in app.config.accounts),
                    accounts=app.config.accounts,
                    stored_in=app.backends.passwords.where,
                )
            )


def accounts_text(accounts: tuple[Account, ...]) -> Text:
    """List accounts, one a line: a dot in its color, its name, id, address and server.

    Args:
        accounts: The accounts, in the config file's order.

    Returns:
        The lines, safe to draw.
    """
    if not accounts:
        return Text("No accounts yet.", style="dim")
    text = Text()
    for number, account in enumerate(accounts):
        if number:
            text.append("\n")
        text.append("● ", style=Style(color=account.color))
        text.append(one_line(account.name) or account.id, style="bold")
        text.append(f"  {account.id} · {one_line(account.email)} · {one_line(account.host)}")
    return text


def _glyph_label(words: str, glyphs: Glyphs) -> Text:
    """Name a glyph set, with its state glyphs and the backup mark as a sample."""
    sample = " ".join(glyphs.places[place] for place in Place)
    return Text(f"{words} {sample} {glyphs.backup}")


def _shown(path: Path) -> str:
    """Show a path as the config file names one: under ``~`` when it is in the home directory."""
    home = Path.home()
    if path == home:
        return "~"
    return f"~/{path.relative_to(home).as_posix()}" if path.is_relative_to(home) else str(path)
