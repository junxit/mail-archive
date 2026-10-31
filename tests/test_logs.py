"""Tests for logging: daily files in the data dir, hashed addresses, and quiet libraries."""

import hashlib
import logging
import os
import re
import time
from logging.handlers import TimedRotatingFileHandler

from mail_archive.config import data_dir
from mail_archive.core.logs import KEEP_DAYS, LOG_FILE, SALT_FILE, address_hash, configure_logging

log = logging.getLogger("mail_archive.tests")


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
