"""Exporting from the TUI (``X``, #17): the list's selection, or the folder or view under the
sidebar's cursor, to an MBOX file or ``.eml`` files, after a dialog that asks which and where."""

import io
from contextlib import closing
from pathlib import Path

from textual.pilot import Pilot
from textual.widgets import Input, RadioButton, Static

from mail_archive.core.db import CACHE, CACHE_FILE
from mail_archive.core.db import connect as connect_database
from mail_archive.core.exchange import listed_keys, mbox_spans, vault_copies
from mail_archive.core.listing import Folder
from mail_archive.core.state import Place, attach_vault
from mail_archive.core.vault import open_vault
from mail_archive.demo.mailbox import DemoMailbox
from mail_archive.tui.app import MailArchiveApp
from mail_archive.tui.screens.export import ExportScreen, checked_path
from mail_archive.tui.widgets.sidebar import Sidebar
from tests.tui.helpers import SIZE, app_on, settle
from tests.tui.test_actions import notes, until
from tests.tui.test_removal import asked
from tests.tui.test_removal_many import choose


def vault_mail_of(demo: DemoMailbox, folder: Folder) -> int:
    """How many vault copies a folder's mail has, as an export finds them."""
    assert folder.source is not None
    vault = open_vault(demo.vault_root)
    with (
        closing(connect_database(demo.backends.data_dir / CACHE_FILE, CACHE)) as cache,
        attach_vault(cache, vault),
    ):
        return len(vault_copies(cache, listed_keys(cache, folder.source)).copies)


async def to_folder(pilot: Pilot[None], app: MailArchiveApp, account: str, name: str) -> Folder:
    """Put the sidebar's cursor on an account's folder, and focus the sidebar."""
    sidebar = app.query_one(Sidebar)
    sidebar.focus()
    for node in sidebar.root.children:
        for below in [node, *node.children]:
            data = below.data
            if isinstance(data, Folder) and (data.account, data.name) == (account, name):
                sidebar.move_cursor(below)
                await settle(pilot)
                return data
    raise AssertionError(f"no folder {name} of {account} in the sidebar")


async def export_to(pilot: Pilot[None], app: MailArchiveApp, path: Path) -> None:
    """Type a path into the export dialog, and press Enter."""
    await asked(pilot, app, ExportScreen)
    app.screen.query_one(Input).value = str(path)
    await settle(pilot)
    await pilot.press("enter")
    await until(pilot, lambda: not isinstance(app.screen, ExportScreen), "the dialog to close")
    await settle(pilot)


async def test_x_on_a_selection_exports_its_vault_copies_to_an_mbox(
    demo_mailbox: DemoMailbox, tmp_path: Path
) -> None:
    """Three chosen, two in the vault: the MBOX holds those two, and the note counts the one
    left out."""
    app = app_on(demo_mailbox)
    destination = tmp_path / "chosen.mbox"
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await choose(pilot, app, {Place.IN_VAULT: 2, Place.SERVER_ONLY: 1})
        await pilot.press("X")
        await asked(pilot, app, ExportScreen)
        dialog = app.screen
        assert "the 3 chosen messages" in str(dialog.query_one("#export-what", Static).render())
        assert dialog.query_one(Input).value.endswith("/messages.mbox")
        await export_to(pilot, app, destination)
        await until(pilot, lambda: destination.exists(), "the MBOX")
        await settle(pilot)
        said = notes(app)
    assert len(list(mbox_spans(io.BytesIO(destination.read_bytes())))) == 2
    assert any(
        "Exported 2 messages of the 3 chosen messages" in note
        and "1 message isn't in your vault, so left out." in note
        for note in said
    ), said


async def test_x_on_a_folder_in_the_sidebar_exports_eml_files(
    demo_mailbox: DemoMailbox, tmp_path: Path
) -> None:
    """The folder's every vault copy, a file each, into the directory given."""
    app = app_on(demo_mailbox)
    directory = tmp_path / "inbox"
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        folder = await to_folder(pilot, app, "work", "INBOX")
        await pilot.press("X")
        await asked(pilot, app, ExportScreen)
        app.screen.query_one("#as-eml", RadioButton).value = True
        await settle(pilot)
        assert app.screen.query_one(Input).value.endswith("/INBOX")
        await export_to(pilot, app, directory)
        await until(pilot, lambda: "Exported" in " ".join(notes(app)), "the note")
    expected = vault_mail_of(demo_mailbox, folder)
    assert expected > 0
    names = [path.name for path in directory.iterdir()]
    assert len(names) == expected
    assert all(name.endswith(".eml") and name[4] == "-" for name in names)


async def test_the_dialog_takes_only_a_full_path(demo_mailbox: DemoMailbox) -> None:
    """A relative path is refused in the dialog, which stays; Esc closes it, exporting
    nothing."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        await to_folder(pilot, app, "work", "INBOX")
        await pilot.press("X")
        await asked(pilot, app, ExportScreen)
        app.screen.query_one(Input).value = "relative/inbox.mbox"
        await settle(pilot)
        await pilot.press("enter")
        await settle(pilot)
        assert isinstance(app.screen, ExportScreen)
        error = str(app.screen.query_one("#export-error", Static).render())
        assert "Give a full path" in error
        await pilot.press("escape")
        await settle(pilot)
        assert not isinstance(app.screen, ExportScreen)
        assert "export" not in app.jobs


def test_a_typed_path_is_read_without_the_disk() -> None:
    """A full path, ~ for the home directory; nothing relative, with .., or with a NUL."""
    assert checked_path(" ~/x.mbox ") == Path.home() / "x.mbox"
    assert checked_path("/data/x.mbox") == Path("/data/x.mbox")
    for typed, why in (
        ("", "Give a path"),
        ("x.mbox", "full path"),
        ("/data/../x", ".."),
        ("/data/\0x", "NUL"),
        ("~nobody-here-at-all/x", "names no home directory"),
    ):
        result = checked_path(typed)
        assert isinstance(result, str) and why in result, typed
