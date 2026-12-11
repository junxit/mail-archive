"""The TUI's settings (#30): ``,`` with the files and the look, which apply at once and are kept
in config.toml; the add-account screen, its connection test and the add, on a run of your own
whose keychain is the tests' in-memory one; and the narrow layout, where the list and the reader
take turns and ``\\`` shows the sidebar. Driven with Pilot, the work on thread workers (D6)."""

import dataclasses
import io
import re
import sys
import threading
from datetime import UTC
from functools import partial
from pathlib import Path

import keyring
import keyring.errors
import pytest
from rich.cells import cell_len
from rich.style import Style
from textual.pilot import Pilot
from textual.widgets import Button, Input, Select, Static

from mail_archive import config as config_module
from mail_archive.backends import Backends
from mail_archive.cli import describe_server, main, open_session, open_writable_session
from mail_archive.config import (
    Account,
    ConfigError,
    add_account,
    config_path,
    data_dir,
    default_vault,
    make_account,
    remove_account,
)
from mail_archive.core.imap import ImapLoginError
from mail_archive.core.logs import LOG_FILE, configure_logging
from mail_archive.core.state import Place
from mail_archive.core.sync import LOCK_DIR
from mail_archive.credentials import Keychain, get_password, store_password
from mail_archive.demo.mailbox import DemoMailbox
from mail_archive.tui import configuring
from mail_archive.tui.app import MailArchiveApp
from mail_archive.tui.configuring import AccountAdded, LoginTested, NewAccount
from mail_archive.tui.keys import ACTIONS
from mail_archive.tui.screens.add_account import AddAccountScreen
from mail_archive.tui.screens.help import HelpScreen
from mail_archive.tui.screens.settings import SettingsScreen
from mail_archive.tui.theme import (
    ASCII,
    DARK,
    GLYPH_SETS,
    LIGHT,
    NERD,
    SEMANTIC,
    THEMES,
    UNICODE,
    Glyphs,
)
from mail_archive.tui.widgets.message_list import MessageList
from mail_archive.tui.widgets.reader import ReaderPane
from mail_archive.tui.widgets.sidebar import Sidebar
from mail_archive.tui.widgets.status_bar import StatusBar
from mail_archive.tui.work import Job, run_body
from tests.conftest import MemoryKeyring, copy_demo
from tests.tui.helpers import (
    NARROW_SIZE,
    NOW,
    SIZE,
    app_on,
    body_laid_out_late,
    config_of,
    screen_text,
    settle,
)
from tests.tui.test_actions import Recorder, notes, until

SECRET = "tui-" + "pass-" + "5678"

#: A command that would print a password: the tests never run it.
COMMAND = "pass show mail/work"

PERSONAL = make_account({"id": "personal", "email": "jade@example.com", "host": "imap.gmail.com"})


def own_backends(**changes: object) -> Backends:
    """A run of your own, as ``mail-archive`` without ``--demo`` makes it: the config file, data
    dir and vault under the test's home, and the keychain, which is the tests' in-memory one.

    Args:
        **changes: Backends to use instead, such as ``open_session``.
    """
    backends = Backends(
        config_path=config_path(),
        default_vault=default_vault(),
        config_required=False,
        data_dir=data_dir(),
        open_session=open_session,
        open_writable_session=open_writable_session,
        read_password=get_password,
        describe_server=describe_server,
        passwords=Keychain(),
    )
    return dataclasses.replace(backends, **changes)  # type: ignore[arg-type]


async def open_form(pilot: Pilot[None]) -> AddAccountScreen:
    """Open the settings with ``,``, then the add-account screen from them.

    Returns:
        The add-account screen.
    """
    await settle(pilot)
    await pilot.press("comma")
    await pilot.pause()
    assert isinstance(pilot.app.screen, SettingsScreen)
    await press(pilot, "add-account")
    await pilot.pause()
    screen = pilot.app.screen
    assert isinstance(screen, AddAccountScreen)
    return screen


async def fill(pilot: Pilot[None], screen: AddAccountScreen, **chosen: str) -> None:
    """Fill in the form as the user does: the provider and the TLS mode chosen, as ``preset``
    and ``tls``, and each text field typed, by its id with ``_`` for ``-``."""
    for name in ("preset", "tls"):
        if name in chosen:
            screen.query_one(f"#{name}", Select).value = chosen.pop(name)
            await pilot.pause()
    for name, text in chosen.items():
        field = screen.query_one(f"#{name.replace('_', '-')}", Input)
        field.focus()
        field.value = ""
        if text:
            await pilot.press(*text)


async def press(pilot: Pilot[None], button: str) -> None:
    """Click a button of the screen on top, by its id."""
    pressed = pilot.app.screen.query_one(f"#{button}", Button)
    # A button ignores a press while it still shows the last one, for a fifth of a second.
    await until(pilot, lambda: not pressed.has_class("-active"), f"the {button} button")
    await pilot.click(pressed)


async def press_and_wait(pilot: Pilot[None], button: str) -> None:
    """Press one of the form's buttons, and wait for its job to end."""
    app = pilot.app
    assert isinstance(app, MailArchiveApp)
    await press(pilot, button)
    await until(pilot, lambda: not app.jobs, f"the {button} button's job")
    await settle(pilot)


def result_line(screen: AddAccountScreen) -> str:
    """What the line under the form's buttons says."""
    return str(screen.query_one("#result", Static).content)


# --- The look --------------------------------------------------------------------------------


def test_both_themes_set_the_semantic_colors_and_each_glyph_set_marks_every_state() -> None:
    """The light theme sets the dark one's semantic variables; every glyph set has a glyph for
    each state, one cell wide, plain ASCII in ``ascii``; and the names are the config file's."""
    assert set(LIGHT.variables) == set(DARK.variables) == set(SEMANTIC)
    assert (DARK.dark, LIGHT.dark) == (True, False)
    assert tuple(THEMES) == config_module.THEMES
    assert tuple(GLYPH_SETS) == config_module.GLYPH_SETS
    for glyphs in GLYPH_SETS.values():
        marks = [*glyphs.places.values(), glyphs.backup, glyphs.star, glyphs.cursor]
        assert set(glyphs.places) == set(Place)
        assert all(cell_len(mark) == 1 for mark in marks), glyphs.name
    assert "".join(ASCII.places[place] for place in Place) == "SVL"
    values = [getattr(ASCII, field.name) for field in dataclasses.fields(ASCII)]
    assert all(value.isascii() for value in values if isinstance(value, str))
    assert all(0xE000 <= ord(mark) <= 0xF8FF for mark in NERD.places.values())


class HeldSaves:
    """Stands in for config.save_look(): holds the first save at a gate until it is opened."""

    def __init__(self) -> None:
        """Hold the first save."""
        self.reached = threading.Event()
        self.opened = threading.Event()
        self.saved: list[dict[str, str]] = []
        self._real = configuring.save_look

    def __call__(self, settings: dict[str, str], path: Path, **options: object) -> None:
        """Save, on the job's thread, once the gate is open."""
        self.reached.set()
        assert self.opened.wait(60), "the test never opened the gate"
        self.saved.append(dict(settings))
        self._real(settings, path, **options)  # type: ignore[arg-type]


async def test_the_theme_and_glyphs_change_at_once_and_are_kept(
    demo_mailbox: DemoMailbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A theme or glyph set picked in the settings shows at once, while the file is still being
    written; changes made meanwhile are saved after, the last one last; the file keeps its
    comments, and the next run starts with what was picked."""
    demo = copy_demo(demo_mailbox, tmp_path / "demo")
    path = demo.backends.config_path
    path.write_text("# My settings.\n" + path.read_text())
    held = HeldSaves()
    monkeypatch.setattr(configuring, "save_look", held)
    app = app_on(demo)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await pilot.press("comma")
        await pilot.pause()
        await pilot.click("#theme-light")
        await until(pilot, held.reached.is_set, "the first save")
        assert app.theme == LIGHT.name  # At once, while the file is being written.
        status = app.query_one(StatusBar)
        light = Style(color=LIGHT.to_color_system().generate()["accent"])
        # The save's glyph in the status bar takes the new theme's accent once Textual sets it.
        await until(
            pilot,
            lambda: bool(status.progress and status.progress.spans[0].style == light),
            "the save in the light theme's accent",
            seconds=10,
        )
        await pilot.click("#glyphs-ascii")
        await pilot.click("#theme-dark")
        await pilot.click("#theme-light")
        assert app.glyphs is ASCII and app.theme == LIGHT.name
        assert (app.config.theme, app.config.glyphs) == ("light", "ascii")
        held.opened.set()
        await until(pilot, lambda: not app.jobs, "the saves")
        await pilot.press("escape")
        await settle(pilot)
        # The first row is a conversation's (#10): the thread view opens at its newest message,
        # below the banner, and its cards' lines are drawn with the glyphs too.
        app.query_one(ReaderPane).scroll_home(animate=False, immediate=True)
        await settle(pilot)
        shown = screen_text(app)
    assert any(">S  " in line for line in shown), shown  # The list's cursor and state.
    assert any("S server only  V in your vault  L only copy" in line for line in shown), shown
    assert any("#####---" in line for line in shown), shown  # The header's bar.
    assert any("S On the server" in line for line in shown), shown  # The reader's banner.
    assert not any("☁" in line or "▣" in line for line in shown), shown
    assert held.saved == [{"theme": "light"}, {"glyphs": "ascii", "theme": "light"}]
    assert path.read_text().startswith("# My settings.\n")
    kept = config_of(demo.backends)
    assert (kept.theme, kept.glyphs) == ("light", "ascii")
    again = app_on(demo)
    assert (again.theme, again.glyphs) == (LIGHT.name, ASCII)


async def test_a_look_that_cant_be_saved_says_why_and_still_applies(
    demo_mailbox: DemoMailbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the file can't be written, a notification says why, and the run keeps the look."""
    demo = copy_demo(demo_mailbox, tmp_path / "demo")
    path = demo.backends.config_path

    def refuse(settings: object, where: Path, **options: object) -> None:
        raise ConfigError(where, None, "can't be written: Permission denied")

    monkeypatch.setattr(configuring, "save_look", refuse)
    app = app_on(demo)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await pilot.press("comma")
        await pilot.pause()
        await pilot.click("#glyphs-nerd")
        await until(pilot, lambda: not app.jobs, "the save")
        await settle(pilot)
        said = notes(app)
        assert app.glyphs is NERD
    assert said == [f"Couldn't save the settings: {path}: can't be written: Permission denied"]
    assert config_of(demo.backends).glyphs == "unicode"


@pytest.mark.parametrize(
    ("picks", "glyphs"),
    [(("theme-light",), UNICODE), (("theme-light", "glyphs-ascii"), ASCII)],
    ids=["theme", "theme-and-glyphs"],
)
async def test_a_look_picked_draws_the_screen_as_a_run_started_with_it(
    demo_mailbox: DemoMailbox, picks: tuple[str, ...], glyphs: Glyphs
) -> None:
    """Once the settings close, a theme, alone or with a glyph set, picked in them draws the main
    screen exactly as a run that starts with it does: no part keeps the old look's colors or
    glyphs, the reader's banner included, which a new theme's colors reach only once Textual has
    set them, after the click."""

    def drawn(svg: str) -> str:
        return re.sub(r"terminal-\d+", "terminal", svg)  # The export's own id.

    # The On Demand cache keeps nothing, so both runs fetch the reader's message from the server,
    # and its banner says the same.
    path = demo_mailbox.backends.config_path
    path.write_text("body_cache_mb = 0\n" + path.read_text())
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("comma")
        await pilot.pause()
        for pick in picks:
            await pilot.click(f"#{pick}")
        await until(pilot, lambda: not app.jobs, "the saves")
        await pilot.press("escape")
        await settle(pilot)
        picked = app.export_screenshot()
    again = app_on(demo_mailbox)
    assert (again.theme, again.glyphs) == (LIGHT.name, glyphs)
    async with again.run_test(size=SIZE) as pilot:
        await settle(pilot)
        started = again.export_screenshot()
    assert drawn(picked) == drawn(started)


async def test_a_body_laid_out_late_leaves_a_picked_theme_drawn_as_a_run_started_with_it(
    demo_mailbox: DemoMailbox,
) -> None:
    """The theme test's failure, made on demand (#411): in the run that picks the light theme, a
    body above the current card is laid out late, by Textual's layout of what is in view alone
    after a scroll, which sets the reader's height without its watcher. The reader goes on
    holding the newest message's card at the end of the view, so the screen draws as a run
    started in the theme does; it was left short of the card for good, by the rows the body
    added, as CI's failed run showed it 12 rows short."""

    def drawn(svg: str) -> str:
        return re.sub(r"terminal-\d+", "terminal", svg)  # The export's own id.

    # As in the theme test: both runs fetch the reader's message, and its banner says the same.
    path = demo_mailbox.backends.config_path
    path.write_text("body_cache_mb = 0\n" + path.read_text())
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await body_laid_out_late(pilot)
        await pilot.press("comma")
        await pilot.pause()
        await pilot.click("#theme-light")
        await until(pilot, lambda: not app.jobs, "the save")
        await pilot.press("escape")
        await settle(pilot)
        picked = app.export_screenshot()
    again = app_on(demo_mailbox)
    async with again.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await body_laid_out_late(pilot, overtaken=False)  # The same body, nothing between.
        started = again.export_screenshot()
    assert drawn(picked) == drawn(started)


async def test_the_settings_show_the_runs_files_and_accounts(
    demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``,`` shows this run's config file, vault and app data, and its accounts; Esc closes."""
    monkeypatch.setenv("HOME", str(demo_mailbox.root.parent))  # So that the paths are short.
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        await pilot.press("comma")
        await pilot.pause()
        shown = "\n".join(screen_text(app))
        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, SettingsScreen)
    demo = f"~/{demo_mailbox.root.name}"
    for what, path in (
        ("Config", f"{demo}/config.toml"),
        ("Vault", f"{demo}/vault"),
        ("App data", f"{demo}/data"),
    ):
        assert f"{what.ljust(8)} {path}" in shown, shown
    assert "Personal  personal · robin.ashdown@example.com · imap.example.com" in shown
    assert "A change applies at once, and is saved in the demo's own config" in shown


# --- Adding an account -----------------------------------------------------------------------

#: Each way to fill the form, with the account add options that give the same account, and
#: what the keychain holds after.
ADDS = [
    pytest.param(
        {"preset": "gmail", "email": "jade@example.com", "id": "personal", "password": SECRET},
        ["--preset", "gmail", "--id", "personal", "--email", "jade@example.com"],
        {("mail-archive", "personal"): SECRET},
        "Gmail",
        id="gmail-password",
    ),
    pytest.param(
        {
            "email": "me@work.example",
            "id": "work",
            "name": "Work",
            "host": "mail.work.example",
            "tls": "starttls",
            "port": "1143",
            "username": "me",
            "color": "#46b8a6",
            "password_cmd": COMMAND,
        },
        [
            *("--id", "work", "--email", "me@work.example", "--name", "Work"),
            *("--host", "mail.work.example", "--tls", "starttls", "--port", "1143"),
            *("--username", "me", "--color", "#46b8a6", "--password-cmd", COMMAND),
        ],
        {},
        "Work",
        id="custom-password-cmd",
    ),
]


@pytest.mark.parametrize(("form", "options", "kept", "name"), ADDS)
async def test_an_account_added_in_the_tui_is_the_one_account_add_writes(
    form: dict[str, str],
    options: list[str],
    kept: dict[tuple[str, str], str],
    name: str,
    memory_keyring: MemoryKeyring,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The form writes the config file ``account add`` writes from the same answers, and keeps
    the password where it does: in the keychain, as service mail-archive and the account id, or
    nowhere for a password_cmd. The password shows nowhere: not on the screen, in the file, in
    a notification, in the log or in a worker's description. The sidebar lists the account at
    once."""
    configure_logging(data_dir(), verbose=True)
    backends = own_backends()
    # Without live updates (#13), which would log in to the new account's real server.
    app = MailArchiveApp(backends, config_of(backends), now=lambda: NOW, tz=UTC, live=False)
    seen: list[str] = []
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        screen = await open_form(pilot)
        await fill(pilot, screen, **form)
        seen += screen_text(app)
        await press(pilot, "add")
        seen += [f"{worker!r} {worker.description}" for worker in app.workers]
        await until(pilot, lambda: not app.jobs, "the add")
        await settle(pilot)
        assert isinstance(app.screen, SettingsScreen)  # The form has closed.
        seen += screen_text(app)
        await pilot.press("escape")
        await settle(pilot)
        sidebar = "\n".join(screen_text(app))
        said = notes(app)
    account_id = form["id"]
    assert [account.id for account in app.config.accounts] == [account_id]
    assert said[0].startswith(f"Added account {account_id!r} ({form['email']}).")
    assert f"● {name}" in sidebar, sidebar
    written = config_path().read_text()
    assert memory_keyring.passwords == kept
    log = (data_dir() / "logs" / LOG_FILE).read_text()
    for where in (written, log, "\n".join(said), "\n".join(seen), sidebar):
        assert SECRET not in where

    config_path().unlink()
    memory_keyring.passwords.clear()
    monkeypatch.setattr("sys.stdin", io.StringIO())  # As a script runs it.
    monkeypatch.setattr("getpass.getpass", lambda prompt="": SECRET)
    assert main(["account", "add", *options]) == 0
    assert config_path().read_text() == written
    assert memory_keyring.passwords == kept


async def test_the_form_says_whats_wrong_and_adds_nothing(
    demo_mailbox: DemoMailbox, memory_keyring: MemoryKeyring
) -> None:
    """A field that isn't right is named, with the cursor put in it, and nothing is saved; Esc
    closes the form, adding nothing."""
    app = app_on(demo_mailbox)
    before = demo_mailbox.backends.config_path.read_text()
    cases: list[tuple[dict[str, str], str, str]] = [
        ({"email": "not an address"}, "Email: ", "email"),
        ({"email": "a@b.example", "id": "Has Caps"}, "Account id: ", "id"),
        ({"id": "personal"}, "Account id: there's already an account with the id 'personal'", "id"),
        (
            {"id": "new", "host": "imap.b.example"},
            "Password: give it, to keep in the demo's memory, or a command",
            "password",
        ),
        ({"password": SECRET, "password_cmd": COMMAND}, "Password: give it or a", "password"),
        ({"password": "", "port": "nine"}, "Port: must be a whole number", "port"),
    ]
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_form(pilot)
        for chosen, said, field in cases:
            await fill(pilot, screen, **chosen)
            await press(pilot, "add")
            await pilot.pause()
            assert result_line(screen).startswith(said), result_line(screen)
            assert app.focused is screen.query_one(f"#{field}")
            assert not app.jobs
        await pilot.press("escape")
        await pilot.pause()
        assert isinstance(app.screen, SettingsScreen)
    assert demo_mailbox.backends.config_path.read_text() == before
    assert memory_keyring.passwords == {}


async def test_the_connection_test_logs_in_with_the_typed_password_and_saves_nothing(
    demo_mailbox: DemoMailbox, tmp_path: Path, memory_keyring: MemoryKeyring
) -> None:
    """Test the connection logs in with the password typed, through the run's read-only
    sessions, and says how many folders the server has; then, when the login is refused, why,
    on one line and inert (D20). Nothing is saved either way."""
    demo = copy_demo(demo_mailbox, tmp_path / "demo")
    demo.servers.update(demo_mailbox.servers)
    given: list[tuple[str, str | None]] = []
    refuse = threading.Event()

    def logging_in(account: Account, *, password: str | None = None) -> object:
        given.append((account.id, password))
        if refuse.is_set():
            raise ImapLoginError("[AUTHENTICATIONFAILED] Invalid" + chr(0x1B) + "[31m\ncredentials")
        return demo.servers["personal"].connect()

    with demo.servers["personal"].connect() as session:
        folders = len(session.list_folders())
    backends = dataclasses.replace(demo.backends, open_session=logging_in)
    before = backends.config_path.read_text()
    app = app_on(demo, backends=backends)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        screen = await open_form(pilot)
        await fill(pilot, screen, email="new@example.com", id="new", host="imap.new.example")
        await fill(pilot, screen, password=SECRET)
        await press_and_wait(pilot, "test")
        logged_in = result_line(screen)
        refuse.set()
        await press_and_wait(pilot, "test")
        refused = result_line(screen)
        assert isinstance(app.screen, AddAccountScreen)
        shown = screen_text(app)
    assert logged_in == (
        "Logged in to the demo's in-memory server for imap.new.example: "
        f"{folders} folders. Nothing was saved yet."
    )
    assert refused == "Can't log in: [AUTHENTICATIONFAILED] Invalid[31m credentials"
    assert not any(SECRET in line for line in shown)
    # The typed password goes to the test's two logins only; the reader's own logins, for the
    # message the main screen shows, take the account's own password, as read for it (#125).
    assert [login for login in given if login[0] == "new"] == [("new", SECRET), ("new", SECRET)]
    own = {account.id: backends.read_password(account) for account in app.config.accounts}
    assert all(password == own[account_id] for account_id, password in given if account_id != "new")
    assert backends.config_path.read_text() == before
    assert memory_keyring.passwords == {}


async def test_a_test_whose_form_has_closed_says_nothing_on_the_next_form(
    demo_mailbox: DemoMailbox,
) -> None:
    """A connection test still running as its form closes says how it went in a notification,
    as with no form open, never on the add-account form opened since, which tested nothing."""
    reached, gate = threading.Event(), threading.Event()
    real = demo_mailbox.backends.open_session

    def logging_in(account: Account, *, password: str | None = None) -> object:
        if account.id != "new":  # The reader's own logins, for the main screen's message.
            return real(account, password=password)
        reached.set()
        assert gate.wait(60), "the test never opened the gate"
        raise ImapLoginError("[AUTHENTICATIONFAILED] Invalid credentials")

    backends = dataclasses.replace(demo_mailbox.backends, open_session=logging_in)
    app = app_on(demo_mailbox, backends=backends)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        first = await open_form(pilot)
        await fill(pilot, first, email="new@example.com", id="new", host="imap.new.example")
        await fill(pilot, first, password=SECRET)
        await press(pilot, "test")
        await until(pilot, reached.is_set, "the test's login")
        await pilot.press("escape")  # Closes the form, which a test doesn't hold open.
        await pilot.pause()
        assert isinstance(app.screen, SettingsScreen)
        await press(pilot, "add-account")
        await pilot.pause()
        second = app.screen
        assert isinstance(second, AddAccountScreen) and second is not first
        gate.set()
        await until(pilot, lambda: not app.jobs, "the test")
        await settle(pilot)
        said, line = notes(app), result_line(second)
    assert line == "Esc closes, and adds nothing."
    assert said == ["Can't log in: [AUTHENTICATIONFAILED] Invalid credentials"]


async def test_the_password_field_never_reaches_the_clipboard(demo_mailbox: DemoMailbox) -> None:
    """Selected, the password copies and cuts to nothing, where another field's text copies,
    since the terminal hands the clipboard to the system's."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_form(pilot)
        await fill(pilot, screen, email="new@example.com")
        await pilot.press("ctrl+shift+a", "ctrl+c")
        assert app.clipboard == "new@example.com"  # What an ordinary field does.
        await fill(pilot, screen, password=SECRET)
        for key in ("ctrl+c", "ctrl+x"):
            await pilot.press("ctrl+shift+a", key)
            assert app.clipboard == "new@example.com"
        assert screen.query_one("#password", Input).value == SECRET  # Not cut, either.


async def test_escape_waits_for_an_add_under_way(
    demo_mailbox: DemoMailbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While an add runs, Esc doesn't close the form, which says it adds nothing; once the
    account is in, the form closes, and a notification says where its password is."""
    demo = copy_demo(demo_mailbox, tmp_path / "demo")
    gate = threading.Event()
    real = configuring.add_account

    def held(account: Account, path: Path, **options: object) -> object:
        assert gate.wait(60), "the test never opened the gate"
        return real(account, path, **options)  # type: ignore[arg-type]

    monkeypatch.setattr(configuring, "add_account", held)
    app = app_on(demo)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        screen = await open_form(pilot)
        await fill(pilot, screen, email="new@example.com", id="new", host="imap.new.example")
        await fill(pilot, screen, password=SECRET)
        await press(pilot, "add")
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause()
        assert app.screen is screen
        assert result_line(screen) == "Adding the account: wait for it to end."
        gate.set()
        await until(pilot, lambda: not app.jobs, "the add")
        await settle(pilot)
        assert isinstance(app.screen, SettingsScreen)
        said = notes(app)
    assert [account.id for account in app.config.accounts] == ["personal", "work", "new"]
    assert said == [
        "Added account 'new' (new@example.com). Its password is in the demo's memory. "
        "Press ctrl+r to sync it."
    ]


# --- The add's body, on its own ---------------------------------------------------------------


def run_add(backends: Backends, account: Account, password: str | None = SECRET) -> AccountAdded:
    """Run the add's body as the job's thread does.

    Returns:
        What it told the app.
    """
    recorder = Recorder()
    body = partial(configuring.add, backends=backends, new=NewAccount(account, password))
    run_body(recorder, Job("account", "Adding the account"), body)  # type: ignore[arg-type]
    assert recorder.notes == []
    (added,) = [message for message in recorder.messages if isinstance(message, AccountAdded)]
    return added


def test_an_id_taken_since_the_form_opened_keeps_the_other_accounts_password(
    memory_keyring: MemoryKeyring,
) -> None:
    """An id another run added after the form opened is refused before the password is kept,
    so the other account's password stays as it was."""
    add_account(PERSONAL, config_path(), default_vault=default_vault())
    store_password("personal", "theirs")
    before = config_path().read_text()
    added = run_add(own_backends(), dataclasses.replace(PERSONAL, email="other@example.com"))
    assert added.config is None
    assert added.problem == (
        f"{config_path()}: accounts: there's already an account with the id 'personal'"
    )
    assert memory_keyring.passwords == {("mail-archive", "personal"): "theirs"}
    assert config_path().read_text() == before


def test_an_add_that_fails_takes_its_password_back(
    memory_keyring: MemoryKeyring, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A password kept for an add that then fails is deleted again; one that can't be kept
    stops the add before the file changes."""

    def unwritable(account: Account, path: Path, **options: object) -> None:
        raise ConfigError(path, None, "can't be written: Permission denied")

    with monkeypatch.context() as patch:
        patch.setattr(configuring, "add_account", unwritable)
        added = run_add(own_backends(), PERSONAL)
    assert added.problem == f"{config_path()}: can't be written: Permission denied"
    assert memory_keyring.passwords == {}

    class Locked(MemoryKeyring):
        def set_password(self, service: str, username: str, password: str) -> None:
            raise keyring.errors.PasswordSetError("the keychain is locked")

    keyring.set_keyring(Locked())
    added = run_add(own_backends(), PERSONAL)
    assert added.problem == (
        "couldn't save the password for 'personal' in the keychain: the keychain is locked"
    )
    assert not config_path().exists()


def test_a_retired_id_is_added_back_only_for_its_own_user_and_server(
    demo_mailbox: DemoMailbox, tmp_path: Path
) -> None:
    """An id retired with mail in the vault comes back for the same user on the same server,
    and says it resumed; another server under it is refused before the password is kept
    (D7)."""
    demo = copy_demo(demo_mailbox, tmp_path / "demo")
    backends = demo.backends
    removed, retired = remove_account(
        "work",
        backends.config_path,
        lock_dir=backends.data_dir / LOCK_DIR,
        default_vault=backends.default_vault,
        required=True,
    )
    assert retired is not None
    added = run_add(backends, dataclasses.replace(removed, host="imap.elsewhere.example"))
    assert added.problem is not None and "the id is retired" in added.problem
    assert backends.passwords.delete("work") is False  # Never kept.
    added = run_add(backends, removed)
    assert added.problem is None and added.resumed
    assert added.config is not None
    assert [account.id for account in added.config.accounts] == ["personal", "work"]
    assert [account.id for account in config_of(backends).accounts] == ["personal", "work"]


@pytest.mark.parametrize("first", ["add", "look"])
def test_a_look_saved_and_an_account_added_at_once_keep_both(
    first: str, memory_keyring: MemoryKeyring, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A look's save and an add that run at once take turns: the second waits for the first to
    write the config file, then edits what it wrote. Neither writes the file as it read it over
    the other's edit, which would drop the look, or the account and keep its password."""
    bodies = {
        "add": partial(configuring.add, backends=own_backends(), new=NewAccount(PERSONAL, SECRET)),
        "look": partial(configuring.save, backends=own_backends(), settings={"theme": "light"}),
    }
    told = {kind: Recorder() for kind in bodies}

    def run(kind: str) -> None:
        run_body(told[kind], Job(kind, kind), bodies[kind])  # type: ignore[arg-type]

    second = threading.Thread(target=run, args=("look" if first == "add" else "add",))
    real = config_module._save

    def held(*args: object, **options: object) -> None:
        if second.ident is None:  # The first job's write, of the file as it read it.
            second.start()
            second.join(0.5)  # Time for the second to edit the file meanwhile, if it may.
        real(*args, **options)  # type: ignore[arg-type]

    monkeypatch.setattr(config_module, "_save", held)
    run(first)
    second.join(10)
    assert not second.is_alive() and told["add"].notes == told["look"].notes == []
    (added,) = [message for message in told["add"].messages if isinstance(message, AccountAdded)]
    assert added.problem is None
    kept = config_of(own_backends())
    assert ([one.id for one in kept.accounts], kept.theme) == (["personal"], "light")
    assert memory_keyring.passwords == {("mail-archive", "personal"): SECRET}


def test_the_connection_tests_body_says_why_a_login_fails(demo_mailbox: DemoMailbox) -> None:
    """A login that fails is said on one line, inert; an account with a password_cmd is tested
    with its command's password, as account test does, so none is handed over."""
    given: list[str | None] = []

    def refused(account: Account, *, password: str | None = None) -> object:
        given.append(password)
        raise ImapLoginError("no" + chr(0x9B) + "\rway")

    backends = dataclasses.replace(demo_mailbox.backends, open_session=refused)
    new = NewAccount(dataclasses.replace(PERSONAL, password_cmd=COMMAND))
    recorder = Recorder()
    body = partial(configuring.try_login, backends=backends, new=new)
    run_body(recorder, Job("account", "Testing the connection"), body)  # type: ignore[arg-type]
    (tested,) = [m for m in recorder.messages if isinstance(m, LoginTested)]
    assert (tested.problem, tested.server, given) == ("no way", "", [None])
    assert SECRET not in repr(NewAccount(PERSONAL, SECRET))


# --- Narrow terminals --------------------------------------------------------------------------


def shown_panes(app: MailArchiveApp) -> list[str]:
    """The panes that show, left to right."""
    names = ("sidebar-pane", "list-pane", "reader")
    return [name for name in names if app.query_one(f"#{name}").display]


async def test_at_80_columns_the_list_and_the_reader_take_turns(demo_mailbox: DemoMailbox) -> None:
    """Below 100 columns the list shows alone; Enter reads the cursor's message in its place,
    and Esc goes back; ``\\`` shows the sidebar beside it, and hides it again."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=NARROW_SIZE) as pilot:
        await settle(pilot)
        messages, reader = app.query_one(MessageList), app.query_one(ReaderPane)
        assert shown_panes(app) == ["list-pane"] and app.focused is messages
        await pilot.press("j", "enter")
        await settle(pilot)
        assert shown_panes(app) == ["reader"] and app.focused is reader
        assert reader.row is messages.current and messages.cursor == 1
        await pilot.press("j")  # The next message, read in place.
        await settle(pilot)
        assert shown_panes(app) == ["reader"] and reader.row is messages.current
        await pilot.press("escape")
        assert shown_panes(app) == ["list-pane"] and app.focused is messages
        assert messages.cursor == 2
        await pilot.press("backslash")
        assert shown_panes(app) == ["sidebar-pane", "list-pane"]
        assert app.focused is app.query_one(Sidebar)
        await pilot.press("l", "l")  # To the list, then the reader in its place.
        assert shown_panes(app) == ["sidebar-pane", "reader"] and app.focused is reader
        await pilot.press("backslash")
        assert shown_panes(app) == ["reader"] and app.focused is reader


async def test_at_80_columns_the_keys_screen_shows_each_name_in_keys_whole(
    demo_mailbox: DemoMailbox,
) -> None:
    """At 80 columns the ``?`` screen's table fits: the long descriptions are cut short, so that
    each key, and each name in [keys], at the end of its row, shows whole."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=(NARROW_SIZE[0], 60)) as pilot:  # Tall enough for every row.
        await settle(pilot)
        await pilot.press("question_mark")
        # Settle, not pause: the table is laid out for the width it is drawn at, and Pilot's
        # pause gives up once the process's own CPU time stops advancing, which on a loaded
        # machine it does while that layout is still queued.
        await settle(pilot)
        assert isinstance(app.screen, HelpScreen)
        text = "\n".join(screen_text(app))
    for action in ACTIONS:
        assert re.search(rf"  {re.escape(action.name)} *│$", text, re.MULTILINE), action.name
    assert re.search(r"j, ↓ +Next message or folder +List, sidebar", text)
    assert re.search(r"⏎, space +Show or hide quoted text…  Reader", text)


async def test_the_layout_follows_the_terminals_width(demo_mailbox: DemoMailbox) -> None:
    """At 120 columns ``\\`` hides and shows the sidebar beside the list and the reader; at
    80, the pane that had the focus shows alone; back at 120, all three show again."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert shown_panes(app) == ["sidebar-pane", "list-pane", "reader"]
        await pilot.press("backslash")
        assert shown_panes(app) == ["list-pane", "reader"]
        await pilot.press("backslash")
        assert shown_panes(app) == ["sidebar-pane", "list-pane", "reader"]
        await pilot.press("l", "l")
        assert app.focused is app.query_one(ReaderPane)
        await pilot.resize_terminal(*NARROW_SIZE)
        await settle(pilot)
        assert shown_panes(app) == ["reader"]
        await pilot.press("escape")
        assert shown_panes(app) == ["list-pane"]
        await pilot.resize_terminal(*SIZE)
        await settle(pilot)
        assert shown_panes(app) == ["sidebar-pane", "list-pane", "reader"]
        assert app.focused is app.query_one(MessageList)


# --- The UI thread --------------------------------------------------------------------------------

#: The audit events of opening a file, a socket or a database, or listing a directory.
_IO_EVENTS = frozenset({"open", "socket.connect", "sqlite3.connect", "os.listdir", "os.scandir"})

#: What the audit hook records while the test watches the UI thread; None while it doesn't.
_watched: list[str] | None = None
_hooked = False


def _audit(event: str, args: tuple[object, ...]) -> None:
    """Record the UI thread's file, socket and database opens, while the test watches."""
    watched = _watched
    if (
        watched is not None
        and event in _IO_EVENTS
        and threading.current_thread() is threading.main_thread()
    ):
        watched.append(f"{event} {args!r:.200}")


async def test_settings_and_adding_an_account_leave_the_disk_to_the_jobs(
    demo_mailbox: DemoMailbox, tmp_path: Path
) -> None:
    """Through the settings, a new look, the add-account form, its connection test and the add,
    the UI thread opens no file, socket or database (D6): the jobs' threads do it all."""
    global _watched, _hooked
    if not _hooked:
        sys.addaudithook(_audit)  # It can't be removed, so it only records while _watched is set.
        _hooked = True
    demo = copy_demo(demo_mailbox, tmp_path / "demo")
    app = app_on(demo)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        _watched = []
        try:
            screen = await open_form(pilot)
            await pilot.press("escape")
            await pilot.click("#theme-light")
            await pilot.click("#glyphs-ascii")
            await until(pilot, lambda: not app.jobs, "the save")
            await press(pilot, "add-account")
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, AddAccountScreen)
            await fill(pilot, screen, email="new@example.com", id="new", host="imap.new.example")
            await fill(pilot, screen, password=SECRET)
            await press_and_wait(pilot, "test")
            await press_and_wait(pilot, "add")
            await pilot.press("escape")
            await settle(pilot)
        finally:
            watched, _watched = _watched, None
    assert watched == [], watched
    assert "new" in [account.id for account in config_of(demo.backends).accounts]
