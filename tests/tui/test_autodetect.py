"""The add-account screen's Look up (#34): only its press asks anything; the form names what it
asks, before and as it asks (D16); and what it finds goes into the fields for the user to
check, saving nothing until the account is added. Driven with Pilot, the look-ups faked
(:class:`~tests.test_autodetect.FakeLookups`), never the network's (D14)."""

import dataclasses
import threading
from datetime import UTC

from textual.widgets import Input, Select, Static

from mail_archive.config import config_path
from mail_archive.demo.mailbox import DemoMailbox
from mail_archive.tui.app import MailArchiveApp
from mail_archive.tui.screens.add_account import AddAccountScreen
from mail_archive.tui.screens.settings import SettingsScreen
from tests.conftest import MemoryKeyring
from tests.test_autodetect import ASKED, AUTOCONFIG, ISPDB, FakeLookups, document
from tests.tui.helpers import NOW, SIZE, app_on, config_of, settle
from tests.tui.test_actions import until
from tests.tui.test_settings import (
    SECRET,
    fill,
    open_form,
    own_backends,
    press,
    press_and_wait,
    result_line,
)

#: What the result line says once a look-up has found the server, after where.
CHECK_IT = "Check it, then test the connection or add the account."


class GatedLookups(FakeLookups):
    """Look-ups that each wait for the test to let them answer.

    Attributes:
        go: Released once for each look-up the test lets answer.
    """

    def __init__(self, *args: object, **kwargs: object) -> None:
        """Set the answers, as for :class:`FakeLookups`, and close the gate."""
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self.go = threading.Semaphore(0)

    def fetch(self, host: str, path: str) -> bytes:
        """A document, once let through."""
        assert self.go.acquire(timeout=60), "the test never let the look-up answer"
        return super().fetch(host, path)

    def srv(self, name: str) -> list[tuple[int, int, int, str]]:
        """SRV records, once let through."""
        assert self.go.acquire(timeout=60), "the test never let the look-up answer"
        return super().srv(name)

    def mx(self, name: str) -> list[tuple[int, str]]:
        """MX records, once let through."""
        assert self.go.acquire(timeout=60), "the test never let the look-up answer"
        return super().mx(name)


def values(screen: AddAccountScreen, *names: str) -> dict[str, object]:
    """The fields' values, by id: the text fields' text, and the provider's and TLS's choice."""
    return {
        name: screen.query_one(f"#{name}", Select if name in ("preset", "tls") else Input).value
        for name in names
    }


async def test_look_up_fills_in_the_server_to_check_and_saves_nothing(
    memory_keyring: MemoryKeyring,
) -> None:
    """Typing the address asks nothing; Look up fills in the server, the TLS mode, the port and
    the login it found, and saves nothing; the add then saves what the form shows."""
    lookups = FakeLookups(
        {ISPDB: document("mail.example.com", "143", "STARTTLS", "%EMAILLOCALPART%")}
    )
    backends = own_backends(lookups=lookups)
    app = MailArchiveApp(backends, config_of(backends), now=lambda: NOW, tz=UTC, live=False)
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_form(pilot)
        await fill(pilot, screen, email="robin@example.com")
        await pilot.press("enter")  # Moves on to Look up, which asks nothing until pressed.
        await pilot.pause()
        assert app.focused is screen.query_one("#look-up")
        assert lookups.asked == []
        await press_and_wait(pilot, "look-up")
        found = values(screen, "preset", "host", "tls", "port", "username")
        said = result_line(screen)
        assert not config_path().exists()
        assert memory_keyring.passwords == {}
        await fill(pilot, screen, id="work", password=SECRET)
        await press_and_wait(pilot, "add")
        await settle(pilot)
        assert isinstance(app.screen, SettingsScreen)  # Added, so the form has closed.
    assert found == {
        "preset": "custom",
        "host": "mail.example.com",
        "tls": "starttls",
        "port": "143",
        "username": "robin",
    }
    assert said == f"Found by the Mozilla ISPDB: mail.example.com:143 with STARTTLS. {CHECK_IT}"
    assert lookups.asked == [("fetch", *ISPDB)]
    (account,) = app.config.accounts
    assert (account.host, account.port, account.tls, account.username) == (
        "mail.example.com",
        143,
        "starttls",
        "robin",
    )
    assert memory_keyring.passwords == {("mail-archive", "work"): SECRET}


async def test_a_presets_server_chooses_its_provider_and_another_server_custom(
    demo_mailbox: DemoMailbox,
) -> None:
    """A server that is a preset's chooses that provider, with its hint and its defaults, as
    choosing it would; another server then chooses Custom, keeping the server found."""
    lookups = FakeLookups(exchangers={"example.com": [(10, "aspmx.l.google.com")]})
    app = app_on(demo_mailbox, backends=dataclasses.replace(demo_mailbox.backends, lookups=lookups))
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_form(pilot)
        await fill(pilot, screen, preset="fastmail", email="robin@example.com")
        await press_and_wait(pilot, "look-up")
        await pilot.pause()
        gmail = values(screen, "preset", "host", "tls", "port", "username")
        hint = screen.query_one("#hint", Static)
        hinted = (hint.display, str(hint.content), screen.query_one("#name", Input).placeholder)
        said_gmail = result_line(screen)

        lookups.exchangers.clear()
        lookups.pages[AUTOCONFIG] = document("mail.example.com")
        await press_and_wait(pilot, "look-up")
        await pilot.pause()
        custom = values(screen, "preset", "host", "tls", "port")
        unhinted = (hint.display, screen.query_one("#name", Input).placeholder)
    assert gmail == {
        "preset": "gmail",
        "host": "imap.gmail.com",
        "tls": "implicit",
        "port": "993",
        "username": "",  # The placeholder shows Gmail's login: the address.
    }
    assert (
        hinted[0] and hinted[1].startswith("Gmail needs an app password") and hinted[2] == "Gmail"
    )
    assert said_gmail == (
        f"Found by DNS (example.com's MX records): imap.gmail.com:993 with TLS (Gmail). {CHECK_IT}"
    )
    assert custom == {
        "preset": "custom",
        "host": "mail.example.com",
        "tls": "implicit",
        "port": "993",
    }
    assert unhinted == (False, "the account id")


async def test_finding_nothing_leaves_the_server_to_the_user(demo_mailbox: DemoMailbox) -> None:
    """When no look-up finds a server, the form says so and puts the cursor in the server's
    field, as it was; every look-up was asked, in order."""
    lookups = FakeLookups()
    app = app_on(demo_mailbox, backends=dataclasses.replace(demo_mailbox.backends, lookups=lookups))
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_form(pilot)
        await fill(pilot, screen, email="robin@example.com", host="imap.typed.example")
        await press_and_wait(pilot, "look-up")
        said, host = result_line(screen), values(screen, "host")
        focused = app.focused
        assert focused is screen.query_one("#host")
    assert said == "Found nothing for example.com: give the server yourself."
    assert host == {"host": "imap.typed.example"}
    assert [each[0] for each in lookups.asked] == ["fetch", "fetch", "srv", "mx"]


async def test_a_typed_username_stays_unless_the_answer_gives_one(
    demo_mailbox: DemoMailbox,
) -> None:
    """A username typed before Look up stays when the answer gives none, or only the default
    the placeholder shows, as choosing a provider leaves it; a login the answer gives replaces
    it, for the user to check."""
    lookups = FakeLookups(services={"_imaps._tcp.example.com": [(0, 0, 993, "imap.example.com")]})
    app = app_on(demo_mailbox, backends=dataclasses.replace(demo_mailbox.backends, lookups=lookups))
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_form(pilot)
        await fill(pilot, screen, email="robin@example.com", username="rsmith")
        await press_and_wait(pilot, "look-up")  # SRV, which gives no login.
        no_login = values(screen, "host", "username")
        lookups.pages[ISPDB] = document("mail.example.com", username="%EMAILADDRESS%")
        await press_and_wait(pilot, "look-up")
        the_default = values(screen, "host", "username")
        lookups.pages[ISPDB] = document("mail.example.com", username="robin.smith")
        await press_and_wait(pilot, "look-up")
        a_login = values(screen, "username")
    assert no_login == {"host": "imap.example.com", "username": "rsmith"}
    assert the_default == {"host": "mail.example.com", "username": "rsmith"}
    assert a_login == {"username": "robin.smith"}


async def test_the_form_names_what_look_up_asks_before_and_as_it_asks(
    demo_mailbox: DemoMailbox,
) -> None:
    """The line under the address names the services before anything is asked, and the line
    under the buttons names each one as it is asked (D16)."""
    lookups = GatedLookups()
    app = app_on(demo_mailbox, backends=dataclasses.replace(demo_mailbox.backends, lookups=lookups))
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_form(pilot)
        note = screen.query_one("#look-up-note", Static)
        before = str(note.content)
        await fill(pilot, screen, email="robin@example.com")
        await pilot.pause()
        typed = str(note.content)
        await press(pilot, "look-up")
        shown = []
        for service in ASKED:
            await until(pilot, lambda s=service: result_line(screen) == f"Asking {s}…", service)
            shown.append(result_line(screen))
            lookups.go.release()
        await until(pilot, lambda: not app.jobs, "the look-up")
    assert before == "Look up asks the Mozilla ISPDB, autoconfig.<domain> and DNS."
    assert typed == "Look up asks the Mozilla ISPDB, autoconfig.example.com and DNS."
    assert shown == [f"Asking {service}…" for service in ASKED]


async def test_a_stopped_look_up_asks_nothing_more_and_says_so(demo_mailbox: DemoMailbox) -> None:
    """Stopping the jobs, as the app does as it exits and its cancel key does, stops a look-up
    before its next service, which is never asked."""
    lookups = GatedLookups()
    app = app_on(demo_mailbox, backends=dataclasses.replace(demo_mailbox.backends, lookups=lookups))
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_form(pilot)
        await fill(pilot, screen, email="robin@example.com")
        await press(pilot, "look-up")
        await until(pilot, lambda: result_line(screen).startswith("Asking the Mozilla"), "an ask")
        app.action_cancel()
        lookups.go.release()
        await until(pilot, lambda: not app.jobs, "the look-up")
        await pilot.pause()
        said = result_line(screen)
    assert said == "Stopped looking the server up."
    assert lookups.asked == [("fetch", *ISPDB)]


async def test_a_look_up_whose_form_has_closed_fills_in_no_other_form(
    demo_mailbox: DemoMailbox,
) -> None:
    """A look-up still running as its form closes fills in nothing: not the form opened since,
    which asked nothing."""
    lookups = GatedLookups({ISPDB: document()})
    app = app_on(demo_mailbox, backends=dataclasses.replace(demo_mailbox.backends, lookups=lookups))
    async with app.run_test(size=SIZE) as pilot:
        first = await open_form(pilot)
        await fill(pilot, first, email="robin@example.com")
        await press(pilot, "look-up")
        await until(pilot, lambda: result_line(first).startswith("Asking"), "the first ask")
        await pilot.press("escape")  # A look-up doesn't hold the form open.
        await pilot.pause()
        await press(pilot, "add-account")
        await pilot.pause()
        second = app.screen
        assert isinstance(second, AddAccountScreen) and second is not first
        await fill(pilot, second, email="robin@example.com")
        lookups.go.release()
        await until(pilot, lambda: not app.jobs, "the look-up")
        await settle(pilot)
        line, host = result_line(second), values(second, "host")
    assert line == "Esc closes, and adds nothing."
    assert host == {"host": ""}


async def test_an_address_that_cant_be_looked_up_asks_nothing(demo_mailbox: DemoMailbox) -> None:
    """Without an address whose domain can be looked up, Look up says why, with the cursor in
    the address, and starts nothing."""
    lookups = FakeLookups()
    app = app_on(demo_mailbox, backends=dataclasses.replace(demo_mailbox.backends, lookups=lookups))
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_form(pilot)
        for typed in ("", "robin", "robin@example.com/v1.1/other"):
            await fill(pilot, screen, email=typed)
            await press(pilot, "look-up")
            await pilot.pause()
            assert result_line(screen) == (
                "Email: give an address such as me@example.com to look its server up"
            )
            assert app.focused is screen.query_one("#email")
            assert not app.jobs
    assert lookups.asked == []


async def test_a_demo_run_offers_no_look_up(demo_mailbox: DemoMailbox) -> None:
    """The demo looks nothing up (D12), so its form has no Look up, nor the line about it."""
    app = app_on(demo_mailbox)
    async with app.run_test(size=SIZE) as pilot:
        screen = await open_form(pilot)
        assert not screen.query("#look-up") and not screen.query("#look-up-note")
