"""The TUI opens in the scope it was left in (#91), kept in cache.db's ui_state table
(decisions D19), which it reads and writes on its data thread, never the UI thread (D6)."""

import sqlite3
import threading
from collections.abc import Callable
from contextlib import closing
from typing import Any

import pytest

from mail_archive.core import ui_state
from mail_archive.core.db import BUSY_TIMEOUT, CACHE, CACHE_FILE, connect, transaction
from mail_archive.core.listing import SERVER, VAULT, Scope
from mail_archive.core.vault import DB_FILE
from mail_archive.demo.mailbox import DemoMailbox
from mail_archive.tui.app import MailArchiveApp
from mail_archive.tui.widgets.message_list import MessageList
from mail_archive.tui.widgets.sidebar import ScopeSwitch
from tests.tui.helpers import SIZE, app_on, screen_text, settle
from tests.tui.test_actions import until

#: Where a click on the switch lands on Server: past its padding and "[All] ".
SERVER_WORD = (9, 0)


def cache_of(demo: DemoMailbox) -> sqlite3.Connection:
    """Open a demo's cache.db, as another process would."""
    return connect(demo.backends.data_dir / CACHE_FILE, CACHE)


def kept(demo: DemoMailbox) -> list[tuple[str, str]]:
    """Read what a demo's cache.db keeps in ui_state."""
    with closing(cache_of(demo)) as cache:
        return cache.execute("SELECT key, value FROM ui_state").fetchall()


def shown(app: MailArchiveApp) -> tuple[Scope, Scope, Scope]:
    """The app's scope, the switch's, and the list's."""
    return app.scope, app.query_one(ScopeSwitch).scope, app.query_one(MessageList).scope


async def test_the_tui_opens_in_the_scope_it_was_left_in(demo_mailbox: DemoMailbox) -> None:
    """The scope picked with z, or by clicking the switch, is the one the next launch opens in:
    the switch shows it, and the list the first INBOX's rows in it."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert shown(app) == (Scope.ALL,) * 3  # Nothing kept yet.
        await pilot.press("z", "z")
        await settle(pilot)
        assert app.scope is Scope.VAULT

    again = app_on(demo_mailbox)
    async with again.run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert shown(again) == (Scope.VAULT,) * 3
        current = again.query_one(MessageList).current
        assert current is not None and current.kind == VAULT
        assert again.folder is not None and again.folder.name == "INBOX"
        assert "[Vault]" in "\n".join(screen_text(again))
        await pilot.click(ScopeSwitch, offset=SERVER_WORD)
        await settle(pilot)
        assert again.scope is Scope.SERVER

    third = app_on(demo_mailbox)
    async with third.run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert shown(third) == (Scope.SERVER,) * 3
        current = third.query_one(MessageList).current
        assert current is not None and current.kind == SERVER
        assert "[Server]" in "\n".join(screen_text(third))


async def test_the_scope_is_kept_in_ui_state_off_the_ui_thread(
    demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The start reads the scope from cache.db's ui_state, and each pick writes it there, on
    the data thread, never the UI thread (D6). The last pick is the one kept."""
    calls: list[tuple[str, threading.Thread]] = []

    def watched(name: str) -> Callable[..., Any]:
        real = getattr(ui_state, name)

        def call(cache: sqlite3.Connection, *args: Any) -> Any:
            calls.append((name, threading.current_thread()))
            return real(cache, *args)

        return call

    for name in ("saved_scope", "keep_scope"):
        monkeypatch.setattr(ui_state, name, watched(name))
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        assert [name for name, _ in calls] == ["saved_scope"]
        assert kept(demo_mailbox) == []
        await pilot.press("z")
        await settle(pilot)
        assert kept(demo_mailbox) == [("scope", "server")]
        await pilot.press("z", "z", "z", "z")
        await settle(pilot)
        assert app.scope is Scope.VAULT
    assert kept(demo_mailbox) == [("scope", "vault")]
    assert {name for name, _ in calls[1:]} == {"keep_scope"}
    assert all(thread is not threading.main_thread() for _, thread in calls)


def _kept_unknown(demo: DemoMailbox) -> None:
    """Keep a scope this app doesn't know, as a later version might."""
    with closing(cache_of(demo)) as cache, transaction(cache):
        cache.execute("INSERT INTO ui_state (key, value) VALUES ('scope', 'explorer')")


def _new_cache(demo: DemoMailbox) -> None:
    """Delete cache.db, as the user may: it is disposable (D8)."""
    for path in demo.backends.data_dir.glob(f"{CACHE_FILE}*"):
        path.unlink()


def _unreadable(demo: DemoMailbox) -> None:
    """Leave ui_state out of a cache.db that says it has it, so reading and writing it fail."""
    with closing(cache_of(demo)) as cache:
        cache.execute("DROP TABLE ui_state")


@pytest.mark.parametrize(
    ("change", "after"),
    [
        (lambda demo: None, [("scope", "server")]),
        (_kept_unknown, [("scope", "server")]),
        (_new_cache, [("scope", "server")]),
        (_unreadable, None),
    ],
    ids=["none-kept", "unknown", "new-cache", "unreadable"],
)
async def test_without_a_scope_it_can_use_the_tui_opens_in_all_and_says_nothing(
    demo_mailbox: DemoMailbox,
    change: Callable[[DemoMailbox], None],
    after: list[tuple[str, str]] | None,
) -> None:
    """With no scope kept, one this app doesn't know, a new cache.db, or a ui_state table that
    can't be read, the TUI opens in All, as before, and no notification says a word, even when
    the next pick can't be kept either; losing this state is harmless (D19)."""
    change(demo_mailbox)
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE, notifications=True) as pilot:
        await settle(pilot)
        assert shown(app) == (Scope.ALL,) * 3
        assert "[All]" in "\n".join(screen_text(app))
        await pilot.press("z")
        await settle(pilot)
        assert shown(app) == (Scope.SERVER,) * 3
        assert [notification.message for notification in app._notifications] == []
    if after is None:
        with pytest.raises(sqlite3.OperationalError):
            kept(demo_mailbox)
    else:
        assert kept(demo_mailbox) == after


async def test_a_scope_picked_while_the_tui_starts_stands(
    demo_mailbox: DemoMailbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """z pressed before the start has read the kept scope wins over it: the list opens in the
    scope picked, and that is the one kept."""
    with closing(cache_of(demo_mailbox)) as cache:
        ui_state.keep_scope(cache, Scope.VAULT)
    reading, go_on = threading.Event(), threading.Event()
    real = ui_state.saved_scope

    def held(cache: sqlite3.Connection) -> Scope:
        reading.set()
        go_on.wait(10)
        return real(cache)

    monkeypatch.setattr(ui_state, "saved_scope", held)
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await until(pilot, reading.is_set, "the start to read the scope", seconds=10)
        await pilot.press("z")
        go_on.set()
        await settle(pilot)
        assert shown(app) == (Scope.SERVER,) * 3
        assert app.folder is not None
    assert kept(demo_mailbox) == [("scope", "server")]


async def test_a_pick_is_kept_at_once_while_another_connection_writes_vault_db(
    demo_mailbox: DemoMailbox,
) -> None:
    """Keeping a pick locks only cache.db, though the data thread's connection has vault.db
    attached: while another connection holds vault.db's write lock, as an archive's planning
    does, the pick is kept at once rather than after BUSY_TIMEOUT, and the list shows the new
    scope's rows."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot)
        with closing(sqlite3.connect(app.config.vault / DB_FILE, autocommit=True)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            try:
                await pilot.press("z")
                await until(
                    pilot,
                    lambda: kept(demo_mailbox) == [("scope", "server")],
                    "the pick to be kept",
                    seconds=BUSY_TIMEOUT / 4,
                )
                await settle(pilot, seconds=BUSY_TIMEOUT / 4)
                assert shown(app) == (Scope.SERVER,) * 3
                current = app.query_one(MessageList).current
                assert current is not None and current.kind == SERVER
            finally:
                writer.execute("ROLLBACK")
