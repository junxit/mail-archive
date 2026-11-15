"""The add-account screen: the provider presets and an account's fields, a connection test, and
the add itself, as ``mail-archive account add`` and ``account test`` do (docs/PLAN.md §7,
Phase 1).

**The form.** Choosing a provider fills in its server (:meth:`AddAccountScreen.fill`); each
field left empty takes the default ``account add`` gives it, which its placeholder shows: the
provider's name, or the id, for the name; the provider's login for the address, for the
username; a color no account has yet; and the port of the TLS mode. So a form filled in as
``account add``'s options would be writes the same config. The password is typed hidden, or a
command that prints it is given instead, run without a shell (D7).

**Nothing waits on the UI thread** (D6). The connection test and the add are jobs
(:mod:`~mail_archive.tui.configuring`), which the app runs on thread workers and whose ends it
hands back here: the test's result shows under the form, and an added account closes it.

**Passwords never show** (D7, D16): the password field draws dots, and never copies or cuts its
text to the clipboard, which the terminal would hand to the system's; the password goes to the
job in a :class:`~mail_archive.tui.configuring.NewAccount`, whose repr leaves it out, and
nothing on the screen ever quotes it.

**Looking the server up (#34).** On a run that can (:attr:`Backends.lookups
<mail_archive.backends.Backends.lookups>`), a Look up button sits beside the address, and the
line under it says what it asks: the Mozilla ISPDB, ``autoconfig.<domain>`` and DNS (D16).
Nothing is looked up unless it is pressed, so filling in the server instead skips it. The
look-up is a job too (:func:`~mail_archive.tui.configuring.find_servers`), whose progress names
each service as it is asked. What it finds goes into the form through
:meth:`AddAccountScreen.fill`, with the provider chosen when the server is a preset's, for the
user to check: nothing is saved until the account is added.
"""

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any, cast

from rich.text import Text
from textual.actions import SkipAction
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Select, Static

from mail_archive.autodetect import asked, describe, domain_of
from mail_archive.config import (
    DEFAULT_PORTS,
    PRESETS,
    TLS_MODES,
    Account,
    FieldError,
    Preset,
    TlsMode,
    check_account_field,
    make_account,
    unused_color,
)
from mail_archive.tui import configuring
from mail_archive.tui.configuring import AccountAdded, LoginTested, NewAccount, ServersFound
from mail_archive.tui.text import one_line
from mail_archive.tui.theme import color
from mail_archive.tui.work import Job, Reporter

if TYPE_CHECKING:
    from mail_archive.tui.app import MailArchiveApp

#: Each text field: its id on the screen, the account field it fills, and its label.
FIELDS = (
    ("email", "email", "Email"),
    ("id", "id", "Account id"),
    ("name", "name", "Name"),
    ("host", "host", "Server"),
    ("port", "port", "Port"),
    ("username", "username", "Username"),
    ("color", "color", "Color"),
    ("password", "password", "Password"),
    ("password-cmd", "password_cmd", "Or command"),
)

#: Each account field's label, for what the form says is wrong with it.
LABELS = {field: label for _, field, label in FIELDS} | {"tls": "Encryption"}

#: What the TLS choices say.
TLS_WORDS: dict[TlsMode, str] = {"implicit": "TLS", "starttls": "STARTTLS"}


@dataclass(frozen=True, slots=True)
class ServerFields:
    """Server settings to put into the form, for the user to check before adding.

    Attributes:
        host: The IMAP server; empty for none, as for the Custom provider.
        tls: How the connection is encrypted.
        port: The port; None for the TLS mode's own.
        username: The login, or None to leave the field as it is.
    """

    host: str
    tls: TlsMode = "implicit"
    port: int | None = None
    username: str | None = None


class SecretInput(Input):
    """The password field: it draws dots, and its copy and cut keys do nothing, as if it had
    none, since the clipboard would hand the password to the terminal's and the system's."""

    def action_copy(self) -> None:
        """Copy nothing.

        Raises:
            SkipAction: Always, so the key goes on as if the field didn't take it.
        """
        raise SkipAction()

    def action_cut(self) -> None:
        """Cut nothing.

        Raises:
            SkipAction: Always, so the key goes on as if the field didn't take it.
        """
        raise SkipAction()


class AddAccountScreen(ModalScreen[Account | None]):
    """The add-account form; ``Esc`` closes it. It closes with the account once added.

    Attributes:
        taken: The ids the config file has already.
        accounts: Its accounts, so that a new one gets a color none has.
        stored_in: Where a typed password goes, such as ``the keychain``.
        sent: The account the form last sent to a test or an add, which the result names; None
            until it sends one.
        asked: The address the form last looked up (#34); None until it looks one up.
    """

    DEFAULT_CSS = """
    AddAccountScreen { align: center middle; }
    AddAccountScreen > #add-form {
        width: 80; max-width: 100%; height: auto; max-height: 100%;
        border: round $accent; background: $surface; padding: 0 1;
    }
    AddAccountScreen .row { height: 1; }
    AddAccountScreen .label { width: 12; }
    AddAccountScreen Input { width: 1fr; }
    AddAccountScreen #preset { width: 24; }
    AddAccountScreen #tls { width: 16; }
    AddAccountScreen #port-label { width: 6; margin-left: 2; }
    AddAccountScreen #port { width: 8; }
    AddAccountScreen #look-up { margin-left: 1; }
    AddAccountScreen #look-up-note { color: $text-muted; margin-left: 12; }
    AddAccountScreen #hint { color: $text-muted; margin-top: 1; }
    AddAccountScreen #buttons { height: 1; margin-top: 1; }
    AddAccountScreen #buttons > Button { margin-right: 2; }
    AddAccountScreen #result { margin-top: 1; }
    """

    BINDINGS = [Binding("escape", "dismiss", "Close", show=False)]

    AUTO_FOCUS = "#email"

    def __init__(
        self,
        *,
        taken: tuple[str, ...],
        accounts: tuple[Account, ...],
        stored_in: str,
        **options: Any,
    ) -> None:
        """Make the form.

        Args:
            taken: The ids the config file has already.
            accounts: Its accounts.
            stored_in: Where a typed password goes.
            **options: Textual's screen options.
        """
        super().__init__(**options)
        self.taken = taken
        self.accounts = accounts
        self.stored_in = stored_in
        self.sent: Account | None = None
        self.asked: str | None = None
        self._waiting = False
        self._adding = False

    @property
    def mail_app(self) -> MailArchiveApp:
        """The app, with its backends and its jobs."""
        return cast("MailArchiveApp", self.app)

    @property
    def can_look_up(self) -> bool:
        """Whether the run looks servers up (#34): not the demo's, which looks nothing up."""
        return self.mail_app.backends.lookups is not None

    def compose(self) -> Any:
        """Lay out the provider, the fields, the buttons and the line that says how it went.

        Yields:
            The scrolling form.
        """
        with VerticalScroll(id="add-form") as form:
            form.can_focus = False  # Tab goes from one field to the next.
            form.border_title = "Add an account"
            with Horizontal(classes="row"):
                yield Static("Provider", classes="label")
                yield Select(
                    [(preset.name, key) for key, preset in PRESETS.items()],
                    value="custom",
                    allow_blank=False,
                    compact=True,
                    id="preset",
                )
            for field_id, _, label in FIELDS:
                if field_id == "port":
                    continue  # Beside the TLS mode.
                if field_id == "username":
                    with Horizontal(classes="row"):
                        yield Static("Encryption", classes="label")
                        yield Select(
                            [(TLS_WORDS[mode], mode) for mode in TLS_MODES],
                            value="implicit",
                            allow_blank=False,
                            compact=True,
                            id="tls",
                        )
                        yield Static("Port", id="port-label")
                        yield Input(str(DEFAULT_PORTS["implicit"]), compact=True, id="port")
                with Horizontal(classes="row"):
                    yield Static(label, classes="label")
                    kind = SecretInput if field_id == "password" else Input
                    yield kind(
                        compact=True,
                        password=kind is SecretInput,
                        placeholder=self._placeholder(field_id),
                        id=field_id,
                    )
                    if field_id == "email" and self.can_look_up:
                        yield Button("Look up", id="look-up", compact=True)
                if field_id == "email" and self.can_look_up:
                    yield Static(self._look_up_note(), id="look-up-note")
            yield Static(Text(), id="hint")
            with Horizontal(id="buttons"):
                yield Button("Test the connection", id="test", compact=True)
                yield Button("Add the account", id="add", compact=True, variant="primary")
            yield Static(Text("Esc closes, and adds nothing.", style="dim"), id="result")

    def on_mount(self) -> None:
        """Start with no provider's hint: Custom has none."""
        self.query_one("#hint", Static).display = False

    async def action_dismiss(self, result: Account | None = None) -> None:
        """Close the form, adding nothing; but not while an add runs, which would add the
        account all the same.

        Args:
            result: What the form closes with.
        """
        if self._adding:
            self._say("Adding the account: wait for it to end.")
            return
        await super().action_dismiss(result)

    # --- Filling in the form ----------------------------------------------------------------

    def fill(self, server: ServerFields) -> None:
        """Put server settings into the form: a provider's, as it is chosen, or, with #34, what
        auto-detection finds from the email address. The user checks them before adding.

        Args:
            server: The settings.
        """
        self.query_one("#host", Input).value = server.host
        self.query_one("#tls", Select).value = server.tls
        port = server.port if server.port is not None else DEFAULT_PORTS[server.tls]
        self.query_one("#port", Input).value = str(port)
        if server.username is not None:
            self.query_one("#username", Input).value = server.username

    def _placeholder(self, field_id: str) -> str:
        """What an empty field says: the default it takes, or an example."""
        email = self._value("email") if self.is_mounted else ""
        preset = PRESETS[self._preset()] if self.is_mounted else PRESETS["custom"]
        match field_id:
            case "email":
                return "me@example.com"
            case "id":
                return "permanent: it names the account's folders in the vault"
            case "name":
                return preset.name if preset.host else "the account id"
            case "host":
                return "imap.example.com"
            case "username":
                return preset.username_for(email) if email else "the email address"
            case "color":
                return unused_color(self.accounts)
            case "password":
                return f"kept in {self.stored_in}"
            case _:
                return "a command that prints the password, run without a shell"

    def _look_up_note(self) -> Text:
        """Say what Look up asks about the address typed so far (D16)."""
        try:
            domain = domain_of(self._value("email")) if self.is_mounted else "<domain>"
        except ValueError:
            domain = "<domain>"
        return Text(one_line(f"Look up asks {asked(domain)}."))

    def _value(self, field_id: str) -> str:
        """A text field's value, as typed."""
        return self.query_one(f"#{field_id}", Input).value

    def _preset(self) -> str:
        """The provider chosen, by its name in :data:`~mail_archive.config.PRESETS`."""
        value = self.query_one("#preset", Select).value
        return value if isinstance(value, str) and value in PRESETS else "custom"

    def _tls(self) -> TlsMode:
        """The TLS mode chosen."""
        value = self.query_one("#tls", Select).value
        return next((mode for mode in TLS_MODES if mode == value), "implicit")

    def on_select_changed(self, event: Select.Changed) -> None:
        """Fill in a provider's server as it is chosen; with another TLS mode, its port."""
        event.stop()
        if event.select.id == "preset":
            preset = PRESETS[self._preset()]
            self.fill(ServerFields(host=preset.host or ""))
            self._show_provider(preset)
        elif event.select.id == "tls":
            port = self.query_one("#port", Input)
            if port.value.strip() in {str(each) for each in DEFAULT_PORTS.values()}:
                port.value = str(DEFAULT_PORTS[self._tls()])

    def _show_provider(self, preset: Preset) -> None:
        """Show a provider's hint, if it has one, and the defaults it gives."""
        hint = self.query_one("#hint", Static)
        hint.update(Text(preset.hint))
        hint.display = bool(preset.hint)
        self._show_defaults()

    def on_input_changed(self, event: Input.Changed) -> None:
        """Show the defaults that follow from the address, and what looking it up asks."""
        event.stop()
        if event.input.id == "email":
            self._show_defaults()
            if self.can_look_up:
                self.query_one("#look-up-note", Static).update(self._look_up_note())

    def on_input_submitted(self, event: Input.Submitted) -> None:
        """Move to the next field, as a form does."""
        event.stop()
        self.focus_next()

    def _show_defaults(self) -> None:
        """Show what the name and the username default to, in their placeholders."""
        for field_id in ("name", "username"):
            self.query_one(f"#{field_id}", Input).placeholder = self._placeholder(field_id)

    # --- Reading the form -------------------------------------------------------------------

    def new_account(self) -> NewAccount | None:
        """Read the form as ``account add`` reads its options: each field checked, and each one
        left empty given its default.

        Returns:
            The account, with its password; or None, once the form says what is wrong.
        """
        preset = PRESETS[self._preset()]
        tls = self._tls()
        text = {
            field: self._value(field_id).strip()
            for field_id, field, _ in FIELDS
            if field != "password"
        }
        try:
            email = _checked("email", text["email"])
            account_id = _checked("id", text["id"])
            if account_id in self.taken:
                raise FieldError("id", f"there's already an account with the id {account_id!r}")
            fields: dict[str, object] = {
                "id": account_id,
                "name": text["name"] or (preset.name if preset.host else account_id),
                "email": email,
                "color": text["color"] or unused_color(self.accounts),
                "host": text["host"],
                "port": _port(text["port"]) if text["port"] else DEFAULT_PORTS[tls],
                "tls": tls,
                "username": text["username"] or preset.username_for(email),
            }
            if text["password_cmd"]:
                fields["password_cmd"] = text["password_cmd"]
            account = make_account(fields)
        except FieldError as error:
            self._refuse(error.field, error.problem)
            return None
        # The password is read as typed, since white space can be part of it, and never held in
        # a local variable, which Textual's crash report would print.
        if account.password_cmd is None and not self._value("password"):
            self._refuse("password", f"give it, to keep in {self.stored_in}, or a command")
            return None
        if account.password_cmd is not None and self._value("password"):
            self._refuse("password", "give it or a command that prints it, not both")
            return None
        return NewAccount(account, self._value("password") or None)

    def _refuse(self, field: str, problem: str) -> None:
        """Say what is wrong with a field, and put the cursor in it."""
        self._say(f"{LABELS.get(field, field)}: {problem}", "danger")
        field_id = next((each for each, name, _ in FIELDS if name == field), field)
        found = self.query(f"#{field_id}")
        if found:
            found.first().focus()

    def _say(self, text: str, variable: str | None = None) -> None:
        """Say how it went, on the line under the buttons, in a semantic color if given."""
        style = color(self, variable) if variable else ""
        self.query_one("#result", Static).update(Text(one_line(text), style=style))

    # --- Testing and adding: jobs -----------------------------------------------------------

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Look up the server, test the connection, or add the account."""
        event.stop()
        if event.button.id == "look-up":
            self._look_up()
        elif event.button.id == "test":
            self._run("Testing the connection", configuring.try_login)
        elif event.button.id == "add":
            self._run("Adding the account", configuring.add)

    def _busy(self) -> bool:
        """Whether a look-up, test or add is running: then say to wait for it."""
        if "account" in self.mail_app.jobs:
            self._say("Wait for the look-up, test or add that is running to end.")
            return True
        return False

    def _look_up(self) -> None:
        """Look up the address's server as a job, unless one is running (#34). Only this, the
        user's press of Look up, starts one (D16)."""
        app = self.mail_app
        lookups = app.backends.lookups
        if lookups is None or self._busy():
            return
        email = self._value("email").strip()
        try:
            domain = domain_of(email)
        except ValueError as error:
            self._refuse("email", str(error))
            return
        self.asked = email
        self._waiting = True
        self._buttons(enabled=False)
        self._say(f"Looking up {domain}'s server…")
        body = partial(configuring.find_servers, lookups=lookups, email=email)
        app.start_job(Job("account", "Looking up the server"), body)

    def _run(self, words: str, body: Callable[..., None]) -> None:
        """Run the test or the add as a job, unless one is running, once the form reads."""
        app = self.mail_app
        if self._busy():
            return
        new = self.new_account()
        if new is None:
            return
        self.sent = new.account
        self._waiting = True
        self._adding = body is configuring.add
        self._buttons(enabled=False)
        self._say(f"{words}…")
        job_body: Callable[[Reporter], None] = partial(body, backends=app.backends, new=new)
        app.start_job(Job("account", words), job_body)

    def _buttons(self, *, enabled: bool) -> None:
        """Let the buttons be pressed, or not while a job runs."""
        for button in self.query(Button):
            button.disabled = not enabled

    def show_login(self, tested: LoginTested) -> None:
        """Say what a connection test found.

        Args:
            tested: What it found.
        """
        self._waiting = False
        if tested.problem is not None:
            self._say(f"Can't log in: {tested.problem}", "danger")
            return
        folders = f"{tested.folders:,} folder{'' if tested.folders == 1 else 's'}"
        self._say(f"Logged in to {tested.server}: {folders}. Nothing was saved yet.", "state-vault")

    def show_progress(self, text: str) -> None:
        """Say how the job the form waits for goes, such as which service a look-up is asking
        (D16).

        Args:
            text: Its progress, safe to draw on one line.
        """
        if self._waiting:
            self._say(text)

    def show_found(self, looked_up: ServersFound) -> None:
        """Put the server a look-up found into the form, for the user to check before adding;
        else say what happened.

        A preset's server chooses that provider, as choosing it would, with its hint. The login
        goes into the username only when it isn't the default the placeholder shows already;
        else the username stays as the user left it, as choosing a provider leaves it.

        Args:
            looked_up: How the look-up went.
        """
        self._waiting = False
        domain = domain_of(looked_up.email)
        found = looked_up.found
        if found is None:
            if looked_up.stopped:
                self._say("Stopped looking the server up.")
            else:
                self._say(f"Found nothing for {domain}: give the server yourself.", "warning")
                self.query_one("#host", Input).focus()
            return
        key = found.preset or "custom"
        with self.prevent(Select.Changed):  # Else choosing it would fill in its server again.
            self.query_one("#preset", Select).value = key
        self._show_provider(PRESETS[key])
        default = PRESETS[key].username_for(looked_up.email.strip())
        login = None if found.username in (None, default) else found.username
        self.fill(ServerFields(host=found.host, tls=found.tls, port=found.port, username=login))
        provider = f" ({PRESETS[key].name})" if found.preset else ""
        self._say(
            f"Found by {found.source}: {describe(found)}{provider}. Check it, then test the "
            "connection or add the account.",
            "state-vault",
        )

    def added(self, added: AccountAdded) -> None:
        """Close once the account is added; else say why it wasn't.

        Args:
            added: How the add went.
        """
        self._waiting = self._adding = False
        if added.config is not None:
            self.dismiss(added.account)
        else:
            self._say(f"Not added: {added.problem}", "danger")

    def job_ended(self) -> None:
        """Let the buttons be pressed again once the test or the add has ended, and say so if
        it ended without saying how it went, as when it failed in a way no one expected."""
        self._adding = False
        self._buttons(enabled=True)
        if self._waiting:
            self._waiting = False
            self._say("It stopped; the notification says why.", "danger")


def _checked(field: str, value: str) -> str:
    """Check a text field as ``account add`` checks its answer to a prompt."""
    return str(check_account_field(field, value))


def _port(text: str) -> int:
    """Read a port, as ``account add`` reads ``--port``."""
    try:
        return int(text)
    except ValueError:
        raise FieldError("port", "must be a whole number") from None
