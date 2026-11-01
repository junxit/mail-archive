"""Tests for logging: daily files in the data dir, hashed addresses, quiet libraries, and server
strings on one line."""

import ast
import hashlib
import logging
import os
import re
import time
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

from mail_archive.config import data_dir
from mail_archive.core.logs import KEEP_DAYS, LOG_FILE, SALT_FILE, address_hash, configure_logging

log = logging.getLogger("mail_archive.tests")

#: The package's source, which the scan for logging calls reads.
SOURCE = Path(__file__).resolve().parents[1] / "src" / "mail_archive"

#: The methods of a logger, and of the logging module, that log a message.
LOG_METHODS = frozenset(
    {"debug", "info", "warning", "warn", "error", "exception", "critical", "fatal", "log"}
)


def log_text() -> str:
    """The current log file's contents."""
    return (data_dir() / "logs" / LOG_FILE).read_text()


def salt() -> bytes:
    """This install's salt, as the log setup stored it."""
    return (data_dir() / SALT_FILE).read_bytes().strip()


def test_logs_go_to_the_data_dir_and_rotate_daily() -> None:
    """One file in <data dir>/logs/, rotated at midnight, keeping seven days."""
    handler = configure_logging(data_dir())
    assert isinstance(handler, TimedRotatingFileHandler)
    assert (handler.when, handler.backupCount, KEEP_DAYS) == ("MIDNIGHT", 7, 7)
    assert handler.baseFilename == str(data_dir() / "logs" / LOG_FILE)
    log.info("hello")
    assert re.search(r"INFO mail_archive\.tests: hello$", log_text(), re.MULTILINE)
    for directory in (data_dir(), data_dir() / "logs"):
        assert os.stat(directory).st_mode & 0o777 == 0o700


def test_addresses_are_hashed_at_the_default_level() -> None:
    """At INFO, every address is replaced by its salted hash; letter case doesn't matter."""
    configure_logging(data_dir())
    log.info("signed in as %s", "Jade.Doe+tag@Example.com")
    log.warning("From: Sam <sam@example.org>, again jade.doe+TAG@example.COM")
    text = log_text()
    jade = address_hash("jade.doe+tag@example.com", salt())
    assert f"signed in as {jade}" in text
    assert f"From: Sam <{address_hash('sam@example.org', salt())}>, again {jade}" in text
    assert "@" not in text


def test_address_hash_is_a_salted_sha256() -> None:
    """The first 8 hex digits of sha256(salt + the lowercased address)."""
    digest = hashlib.sha256(b"salt" + b"jade@example.com").hexdigest()
    assert address_hash("Jade@Example.com", b"salt") == f"<addr:{digest[:8]}>"
    assert address_hash("jade@example.com", b"other salt") != address_hash(
        "jade@example.com", b"salt"
    )


def test_addresses_in_tracebacks_are_hashed() -> None:
    """Exception messages and tracebacks go through the same hashing."""
    configure_logging(data_dir())
    try:
        raise ValueError("no mailbox for jade@example.com")
    except ValueError:
        log.exception("sync failed")
    text = log_text()
    assert f"ValueError: no mailbox for {address_hash('jade@example.com', salt())}" in text
    assert "jade@example.com" not in text


def test_debug_is_dropped_at_the_default_level() -> None:
    """The default level is INFO."""
    configure_logging(data_dir())
    log.debug("a detail")
    log.info("a fact")
    assert "a detail" not in log_text()


def test_verbose_logs_debug_with_raw_addresses() -> None:
    """The verbose setting logs DEBUG lines, and leaves addresses alone."""
    configure_logging(data_dir(), verbose=True)
    log.debug("signed in as %s", "jade@example.com")
    assert "DEBUG mail_archive.tests: signed in as jade@example.com" in log_text()


def test_other_libraries_stay_at_warning_even_when_verbose() -> None:
    """Libraries' DEBUG and INFO lines, which can hold mail, never reach the file."""
    configure_logging(data_dir(), verbose=True)
    imap = logging.getLogger("imapclient")
    imap.debug("< * 1 FETCH (BODY[] {12} Dear Jade...")
    imap.info("< * 2 FETCH (BODY[] {12} Dear Sam...")
    imap.warning("the server closed the connection")
    text = log_text()
    assert "FETCH" not in text
    assert "WARNING imapclient: the server closed the connection" in text


def test_salt_is_private_stable_and_outside_the_logs() -> None:
    """The salt is created once, readable only by the user, and kept out of logs/."""
    configure_logging(data_dir())
    first = salt()
    configure_logging(data_dir())
    assert salt() == first
    assert len(first) == 64
    path = data_dir() / SALT_FILE
    assert os.stat(path).st_mode & 0o777 == 0o600
    assert not path.is_relative_to(data_dir() / "logs")


def test_configuring_again_replaces_the_handler() -> None:
    """A second setup replaces the first, so lines aren't written twice."""
    first = configure_logging(data_dir())
    second = configure_logging(data_dir(), verbose=True)
    ours = [
        handler for handler in logging.getLogger().handlers if handler.get_name() == "mail-archive"
    ]
    assert ours == [second]
    assert first is not second
    log.info("once")
    assert log_text().count("once") == 1


def test_rotated_logs_older_than_seven_days_are_removed() -> None:
    """Old rotated logs go even when the app hasn't run every day; other files stay."""
    logs = data_dir() / "logs"
    logs.mkdir(parents=True)
    now = time.time()
    ages = {f"{LOG_FILE}.2026-10-01": 10, f"{LOG_FILE}.2026-10-29": 2, "notes.txt": 30}
    for name, days in ages.items():
        path = logs / name
        path.write_text("old\n")
        os.utime(path, (now - days * 86400, now - days * 86400))
    configure_logging(data_dir())
    assert sorted(path.name for path in logs.iterdir()) == [f"{LOG_FILE}.2026-10-29", "notes.txt"]


def _is_get_logger(node: ast.expr) -> bool:
    """Say whether code is a call to ``getLogger``, such as ``logging.getLogger(__name__)``.

    Args:
        node: The code.

    Returns:
        True if it is.
    """
    return isinstance(node, ast.Call) and (
        (isinstance(node.func, ast.Attribute) and node.func.attr == "getLogger")
        or (isinstance(node.func, ast.Name) and node.func.id == "getLogger")
    )


def _log_calls(tree: ast.Module) -> list[ast.Call]:
    """Find the calls in a module that log a message.

    They go through a name the module binds to ``getLogger()``, such as ``logger``, through a
    ``getLogger()`` call itself, or through the logging module.

    Args:
        tree: The module's code.

    Returns:
        The calls.
    """
    loggers = {"logging"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and _is_get_logger(node.value):
            loggers |= {target.id for target in node.targets if isinstance(target, ast.Name)}
    calls = []
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in LOG_METHODS
        ):
            continue
        receiver = node.func.value
        if (isinstance(receiver, ast.Name) and receiver.id in loggers) or _is_get_logger(receiver):
            calls.append(node)
    return calls


def _passes_through(call: ast.Call, function: str) -> bool:
    """Say whether a call passes any of its arguments through a function, however deep inside.

    Args:
        call: The call.
        function: The function's name, such as ``"safe_text"``, called bare or as an attribute.

    Returns:
        True if an argument holds a call to it.
    """
    arguments = [*call.args, *(keyword.value for keyword in call.keywords)]
    return any(
        isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Name) and node.func.id == function)
            or (isinstance(node.func, ast.Attribute) and node.func.attr == function)
        )
        for argument in arguments
        for node in ast.walk(argument)
    )


def test_log_messages_take_server_strings_through_safe_line_alone() -> None:
    """No logging call in the package passes anything through safe_text(), which keeps line breaks.

    Logs never hold message contents (D16), so a server string in a log message, such as a
    folder name or an error, is a one-line field, which goes through safe_line() (D20). Through
    safe_text(), a line break in it could forge a line of the log. A tripwire for logging calls
    added later, as test_cli_sync.py has one for the CLI: it reads each call's arguments, so it
    can't see text that went through safe_text() before the call.
    """
    offenders = []
    sanitized = set()
    for path in sorted(SOURCE.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for call in _log_calls(tree):
            if _passes_through(call, "safe_text"):
                offenders.append(f"{path.relative_to(SOURCE.parent).as_posix()}:{call.lineno}")
            if _passes_through(call, "safe_line"):
                sanitized.add(path.relative_to(SOURCE).as_posix())

    assert offenders == []
    # The scan sees the calls that log server strings, one inside a generator included.
    assert {"core/sync.py", "core/imap_adapter.py"} <= sanitized
    # And it would catch one that used safe_text().
    caught = ast.parse(
        "import logging\n"
        "logger = logging.getLogger(__name__)\n"
        "logger.warning('folders: %s', ', '.join(safe_text(name) for name in names))\n"
        "logging.getLogger(__name__).info('%s', safe_text(name))\n"
    )
    assert [_passes_through(call, "safe_text") for call in _log_calls(caught)] == [True, True]
