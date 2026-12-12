"""The config file's settings for sending mail (#18): ``[[smtp_servers]]``, ``[[identities]]``
and ``undo_send_seconds``, and the SMTP passwords they lead to."""

import dataclasses

import keyring
import pytest

from mail_archive.config import (
    DEFAULT_UNDO_SEND_SECONDS,
    ConfigError,
    SenderIdentity,
    SmtpServer,
    add_account,
    config_path,
    default_vault,
    load_config,
    make_account,
    make_smtp_server,
    remove_account,
    save_look,
)
from mail_archive.core.sync import LOCK_DIR
from mail_archive.credentials import SERVICE, CredentialError, get_smtp_password
from tests.test_config import write_config

ACCOUNTS = """\
[[accounts]]
id = "personal"
email = "jade@example.com"
host = "imap.gmail.com"

[[accounts]]
id = "work"
email = "jade@work.example"
host = "mail.work.example"
"""

SENDING = (
    "undo_send_seconds = 30\n\n"
    + ACCOUNTS
    + """
# Shared by both work identities.
[[smtp_servers]]
name = "work"
host = "smtp.work.example"
tls = "starttls"
username = "jade@work.example"
password_cmd = "pass show work-smtp"

[[smtp_servers]]
name = "gmail"
host = "smtp.gmail.com"
port = 2465
username = "jade@example.com"

[[identities]]
email = "jade@example.com"
name = "Jade Naaman"
account = "personal"
smtp_server = "gmail"

[[identities]]
email = "Jade@Work.example"
account = "work"
smtp_server = "work"
reply_to = "team@work.example"

[[identities]]
email = "support@work.example"
name = "Support"
account = "work"
smtp_server = "work"
"""
)

SERVER = '[[smtp_servers]]\nname = "s"\nhost = "smtp.example.com"\nusername = "a@example.com"\n'
IDENTITY = '[[identities]]\nemail = "a@example.com"\naccount = "a"\nsmtp_server = "s"\n'
ACCOUNT = '[[accounts]]\nid = "a"\nemail = "a@example.com"\nhost = "imap.example.com"\n'


def test_servers_and_identities_load_with_their_defaults() -> None:
    """Identities share servers; a server's port follows its TLS, 465 or 587, unless given."""
    config = load_config(write_config(SENDING), default_vault=default_vault())
    assert [dataclasses.asdict(server) for server in config.smtp_servers] == [
        {
            "name": "work",
            "host": "smtp.work.example",
            "port": 587,
            "tls": "starttls",
            "username": "jade@work.example",
            "password_cmd": "pass show work-smtp",
        },
        {
            "name": "gmail",
            "host": "smtp.gmail.com",
            "port": 2465,
            "tls": "implicit",
            "username": "jade@example.com",
            "password_cmd": None,
        },
    ]
    assert config.identities == (
        SenderIdentity(
            email="jade@example.com", name="Jade Naaman", account="personal", smtp_server="gmail"
        ),
        SenderIdentity(
            email="Jade@Work.example",
            reply_to="team@work.example",
            account="work",
            smtp_server="work",
        ),
        SenderIdentity(
            email="support@work.example", name="Support", account="work", smtp_server="work"
        ),
    )
    assert config.undo_send_seconds == 30
    assert [server.keychain_user for server in config.smtp_servers] == ["smtp:work", "smtp:gmail"]


def test_a_file_without_them_sends_from_no_one_after_15_seconds() -> None:
    """The settings are optional: no servers, no identities, and the default undo window."""
    config = load_config(write_config(ACCOUNTS), default_vault=default_vault())
    assert (config.smtp_servers, config.identities) == ((), ())
    assert config.undo_send_seconds == DEFAULT_UNDO_SEND_SECONDS == 15
    assert load_config(config_path(), default_vault=default_vault()).sender("a@b.example") is None


def test_an_identity_is_found_by_its_address_in_any_case() -> None:
    """A message's From finds the identity that sends it, as addresses ignore case."""
    config = load_config(write_config(SENDING), default_vault=default_vault())
    assert config.sender("JADE@work.EXAMPLE") == config.identities[1]
    assert config.sender("<support@work.example>") == config.identities[2]
    assert config.sender("someone@else.example") is None
    assert config.smtp_server("gmail") == config.smtp_servers[1]
    assert config.smtp_server("nowhere") is None


def test_identities_addresses_are_mine_too() -> None:
    """Search's "me" takes each identity's address, beside each account's (#12)."""
    config = load_config(write_config(SENDING), default_vault=default_vault())
    assert config.addresses == {"jade@example.com", "jade@work.example", "support@work.example"}
    assert config.me([]) == config.addresses


def test_without_identities_me_is_the_accounts_addresses_alone() -> None:
    """A file with no identities takes as me exactly what it took before #18."""
    config = load_config(write_config(ACCOUNTS), default_vault=default_vault())
    assert config.addresses == {"jade@example.com", "jade@work.example"}


@pytest.mark.parametrize(
    ("text", "key", "problem"),
    [
        ('smtp_servers = "work"', "smtp_servers", "must be [[smtp_servers]] tables, not a string"),
        ("smtp_servers = [1]", "smtp_servers[0]", "must be a table, not a whole number"),
        (SERVER.replace('name = "s"\n', ""), "smtp_servers[0].name", "missing, and required"),
        (SERVER.replace('host = "smtp.example.com"\n', ""), "smtp_servers[0].host", "missing"),
        (SERVER.replace('username = "a@example.com"\n', ""), "smtp_servers[0].username", "missing"),
        (SERVER.replace('"s"', '"My Server"'), "smtp_servers[0].name", "isn't a valid SMTP server"),
        (SERVER + "port = 0", "smtp_servers[0].port", "must be from 1 to 65535, not 0"),
        (SERVER + 'tls = "ssl"', "smtp_servers[0].tls", 'must be "implicit" or "starttls"'),
        (SERVER + 'user = "a"', "smtp_servers[0].user", "unknown key; an SMTP server can have"),
        (SERVER + SERVER, "smtp_servers[1].name", "'s' is already the name of smtp_servers[0]"),
        (
            SERVER.replace('"smtp.example.com"', '"smtps://smtp.example.com"'),
            "smtp_servers[0].host",
            "isn't a server name",
        ),
        ('identities = "me"', "identities", "must be [[identities]] tables, not a string"),
        (
            ACCOUNT + SERVER + IDENTITY.replace('email = "a@example.com"\n', ""),
            "identities[0].email",
            "missing",
        ),
        (
            ACCOUNT + SERVER + IDENTITY.replace('account = "a"\n', ""),
            "identities[0].account",
            "missing",
        ),
        (
            ACCOUNT + SERVER + IDENTITY.replace('smtp_server = "s"\n', ""),
            "identities[0].smtp_server",
            "missing",
        ),
        (
            ACCOUNT + SERVER + IDENTITY.replace('account = "a"', 'account = "b"'),
            "identities[0].account",
            "there's no account with the id 'b'",
        ),
        (
            ACCOUNT + SERVER + IDENTITY.replace('smtp_server = "s"', 'smtp_server = "t"'),
            "identities[0].smtp_server",
            "there's no SMTP server named 't' under [[smtp_servers]]",
        ),
        (
            ACCOUNT + SERVER + IDENTITY.replace('"a@example.com"', '"a@example.com, b@example.c"'),
            "identities[0].email",
            "isn't an email address that mail can be sent from",
        ),
        (
            ACCOUNT + SERVER + IDENTITY.replace('"a@example.com"', '"<a@example.com>"'),
            "identities[0].email",
            "isn't an email address that mail can be sent from",
        ),
        (
            ACCOUNT + SERVER + IDENTITY + 'reply_to = "nobody"',
            "identities[0].reply_to",
            "isn't an email address that mail can be sent from",
        ),
        (
            ACCOUNT + SERVER + IDENTITY + 'name = "Jade\\r\\nBcc: x@example.com"',
            "identities[0].name",
            "can't be a display name: it holds a control or format character",
        ),
        (
            ACCOUNT + SERVER + IDENTITY + 'name = "Jade \\u202Egnp.exe"',
            "identities[0].name",
            "can't be a display name",
        ),
        (
            ACCOUNT + SERVER + IDENTITY + IDENTITY.replace('"a@example.com"', '"A@Example.COM"'),
            "identities[1].email",
            "'A@Example.COM' is already the address of identities[0]",
        ),
        (ACCOUNT + SERVER + IDENTITY + "from = 1", "identities[0].from", "unknown key"),
        ("undo_send_seconds = -1", "undo_send_seconds", "must be from 0 to 300 seconds, not -1"),
        ("undo_send_seconds = 301", "undo_send_seconds", "must be from 0 to 300 seconds, not 301"),
        ("undo_send_seconds = 1.5", "undo_send_seconds", "must be a whole number, not a decimal"),
        ("undo_send_seconds = true", "undo_send_seconds", "must be a whole number, not true or"),
    ],
)
def test_each_mistake_names_the_file_key_and_problem(text: str, key: str, problem: str) -> None:
    """Each mistake in the sending settings fails the load, naming where it is and what's wrong."""
    path = write_config(text)
    with pytest.raises(ConfigError) as caught:
        load_config(config_path(), default_vault=default_vault())
    assert (caught.value.path, caught.value.key) == (path, key)
    assert problem in caught.value.problem


def test_a_password_in_the_file_is_refused_without_repeating_it() -> None:
    """SMTP passwords come only from the keychain or a password_cmd: the file never holds one
    (D7), and the error says where it goes instead, without echoing it."""
    write_config(SERVER + 'password = "hunter2"\n')
    with pytest.raises(ConfigError) as caught:
        load_config(config_path(), default_vault=default_vault())
    assert caught.value.key == "smtp_servers[0].password"
    assert "passwords never go in the config file" in caught.value.problem
    assert "mail-archive smtp password NAME, or give a password_cmd" in caught.value.problem
    assert "hunter2" not in str(caught.value)


def test_removing_an_account_removes_the_identities_that_send_from_it() -> None:
    """The file can't name an account it doesn't list, so they go together; the other
    account's identity and every SMTP server stay, and so do the file's comments."""
    path = write_config(SENDING)
    remove_account("work", path, lock_dir=path.parent / LOCK_DIR, default_vault=default_vault())
    config = load_config(path, default_vault=default_vault())
    assert [account.id for account in config.accounts] == ["personal"]
    assert [identity.email for identity in config.identities] == ["jade@example.com"]
    assert [server.name for server in config.smtp_servers] == ["work", "gmail"]
    assert "# Shared by both work identities." in path.read_text()


def test_removing_the_last_identitys_account_leaves_no_identities() -> None:
    """With its only identity gone, the file has no [[identities]] left, and loads."""
    path = write_config(ACCOUNT + SERVER + IDENTITY)
    remove_account("a", path, lock_dir=path.parent / LOCK_DIR, default_vault=default_vault())
    config = load_config(path, default_vault=default_vault())
    assert (config.accounts, config.identities) == ((), ())
    assert [server.name for server in config.smtp_servers] == ["s"]
    assert "[[identities]]" not in path.read_text()


def test_removing_every_identity_written_inline_leaves_an_empty_list() -> None:
    """identities = [...] on one line, each of whose identities goes with the account: the list
    is left empty, as an inline list of accounts is, and the file loads (#461)."""
    path = write_config(
        'identities = [{email = "a@example.com", account = "a", smtp_server = "s"}, '
        '{email = "b@example.com", account = "a", smtp_server = "s"}]\n\n' + ACCOUNT + SERVER
    )
    remove_account("a", path, lock_dir=path.parent / LOCK_DIR, default_vault=default_vault())
    config = load_config(path, default_vault=default_vault())
    assert (config.accounts, config.identities) == ((), ())
    assert path.read_text().startswith("identities = []\n")


def test_removing_the_first_identity_leaves_one_blank_line_after_the_servers() -> None:
    """The blank line before the identity that went is the servers', so the one that follows
    keeps a single blank line above it, not two (#461)."""
    work = '[[accounts]]\nid = "w"\nemail = "w@example.com"\nhost = "imap.example.com"\n'
    first = IDENTITY.replace('"a"', '"w"').replace("a@example.com", "w@example.com")
    path = write_config(ACCOUNT + "\n" + work + "\n" + SERVER + "\n" + first + "\n" + IDENTITY)
    remove_account("w", path, lock_dir=path.parent / LOCK_DIR, default_vault=default_vault())
    assert path.read_text() == ACCOUNT + "\n" + SERVER + "\n" + IDENTITY
    config = load_config(path, default_vault=default_vault())
    assert [identity.email for identity in config.identities] == ["a@example.com"]


def test_edits_keep_the_sending_settings_as_they_are() -> None:
    """Adding an account and saving the look leave the servers and identities untouched."""
    path = write_config(SENDING)
    before = load_config(path, default_vault=default_vault())
    spare = make_account({"id": "spare", "email": "spare@example.com", "host": "imap.example.com"})
    add_account(spare, path, default_vault=default_vault())
    save_look({"theme": "light"}, path, default_vault=default_vault())
    after = load_config(path, default_vault=default_vault())
    assert (after.smtp_servers, after.identities) == (before.smtp_servers, before.identities)
    assert (after.theme, after.undo_send_seconds) == ("light", 30)
    assert [account.id for account in after.accounts] == ["personal", "work", "spare"]
    assert "# Shared by both work identities." in path.read_text()


def test_an_smtp_password_comes_from_the_keychain_under_its_server() -> None:
    """The keychain item's user is smtp:<name> (D7), apart from any account's."""
    server = SmtpServer(
        name="gmail", host="smtp.gmail.com", port=465, tls="implicit", username="a@example.com"
    )
    keyring.set_password(SERVICE, "gmail", "the account's")
    keyring.set_password(SERVICE, "smtp:gmail", "the server's")
    assert get_smtp_password(server) == "the server's"


def test_an_smtp_password_missing_from_the_keychain_says_how_to_save_it() -> None:
    """The error names the server and the command that saves its password."""
    server = SmtpServer(
        name="work", host="smtp.example.com", port=465, tls="implicit", username="a@example.com"
    )
    with pytest.raises(CredentialError, match="no password for SMTP server 'work'") as caught:
        get_smtp_password(server)
    assert "mail-archive smtp password work" in str(caught.value)


def test_an_smtp_password_cmd_runs_without_the_keychain() -> None:
    """A server with a password_cmd gets its password from it, and its errors name the server."""
    fields = {"name": "work", "host": "smtp.example.com", "username": "a@example.com"}
    server = make_smtp_server({**fields, "password_cmd": "printf 'from the command\\n'"})
    keyring.set_password(SERVICE, "smtp:work", "from the keychain")
    assert get_smtp_password(server) == "from the command"
    failing = make_smtp_server({**fields, "password_cmd": "false"})
    with pytest.raises(CredentialError, match="password_cmd for SMTP server 'work' exited"):
        get_smtp_password(failing)
