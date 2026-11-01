"""Logging to a file in the app data dir's ``logs/``, rotated daily and kept for seven days.

At the default level (INFO), every email address in a log line is replaced by a salted hash such
as ``<addr:1a2b3c4d>``: the first 8 hex digits of the sha256 of a per-install salt plus the
lowercased address (D16). One address always gets the same hash on one machine, so lines can still
be matched up. The salt is the ``log-salt`` file in the app data dir, outside ``logs/``, so sharing
the logs doesn't share the salt.

The verbose setting logs this package at DEBUG, with raw addresses.

Credentials and message contents are never logged, at any level:

- this package never passes them to a logger;
- other libraries' loggers stay at WARNING even when verbose, because some log at DEBUG everything
  they send and receive, mail included.

A server string in this package's log messages, such as a folder name or an error, goes through
:func:`~mail_archive.core.text.safe_line`, so a line break in it can't forge a line of the log.

Typical usage example:

    configure_logging(data_dir(), verbose=args.verbose)
    logging.getLogger(__name__).info("synced %s", account.id)
"""

import contextlib
import hashlib
import logging
import re
import secrets
import time
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

from mail_archive.core.files import write_atomically

LOG_FILE = "mail-archive.log"
"""The current log's name. Rotated logs add the date, as in ``mail-archive.log.2026-10-29``."""

SALT_FILE = "log-salt"
"""The salt's file name, in the app data dir."""

KEEP_DAYS = 7
"""How long rotated logs are kept."""

_HANDLER_NAME = "mail-archive"
_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

# Deliberately broad: anything shaped like local@domain is hashed, Message-IDs included.
_ADDRESS = re.compile(r"[\w.!#$%&'*+/=?^`{|}~-]+@[\w-]+(?:\.[\w-]+)*")


def address_hash(address: str, salt: bytes) -> str:
    """Return the token that stands for an address in the logs.

    Args:
        address: An email address. Letter case doesn't change the result.
        salt: This install's salt.

    Returns:
        A token such as ``<addr:1a2b3c4d>``.
    """
    digest = hashlib.sha256(salt + address.lower().encode()).hexdigest()
    return f"<addr:{digest[:8]}>"


class AddressHashingFormatter(logging.Formatter):
    """A formatter that hashes every email address in the finished line.

    It works on the whole formatted line, so addresses in arguments, exception messages and
    tracebacks are all hashed. Records reaching other handlers are left as they were.
    """

    def __init__(self, fmt: str, salt: bytes) -> None:
        """Create the formatter.

        Args:
            fmt: A ``logging`` format string.
            salt: The salt for :func:`address_hash`.
        """
        super().__init__(fmt)
        self._salt = salt

    def format(self, record: logging.LogRecord) -> str:
        """Format a record, then replace each address with its hash.

        Args:
            record: The record to format.

        Returns:
            The log line, with no raw address in it.
        """
        line = super().format(record)
        return _ADDRESS.sub(lambda match: address_hash(match.group(), self._salt), line)


def configure_logging(data_dir: Path, *, verbose: bool = False) -> logging.Handler:
    """Send log records to ``<data_dir>/logs/``, replacing any setup from an earlier call.

    The data dir and ``logs/`` are created, private to the user, if they don't exist. Rotated logs
    older than :data:`KEEP_DAYS` are deleted.

    Args:
        data_dir: The app data dir (``mail_archive.config.data_dir()``).
        verbose: Log this package at DEBUG with raw addresses, instead of at INFO with hashed
            ones.

    Returns:
        The file handler, attached to the root logger.

    Raises:
        OSError: If the directories or the salt can't be created.
    """
    data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    log_dir = data_dir / "logs"
    log_dir.mkdir(mode=0o700, exist_ok=True)
    _remove_old_logs(log_dir)

    handler = TimedRotatingFileHandler(
        log_dir / LOG_FILE, when="midnight", backupCount=KEEP_DAYS, encoding="utf-8", delay=True
    )
    handler.set_name(_HANDLER_NAME)
    if verbose:
        handler.setFormatter(logging.Formatter(_FORMAT))
    else:
        handler.setFormatter(AddressHashingFormatter(_FORMAT, _salt(data_dir)))

    root = logging.getLogger()
    for old in [old for old in root.handlers if old.get_name() == _HANDLER_NAME]:
        root.removeHandler(old)
        old.close()
    root.addHandler(handler)
    # The root logger keeps its WARNING level, which holds other libraries back.
    logging.getLogger("mail_archive").setLevel(logging.DEBUG if verbose else logging.INFO)
    return handler


def _remove_old_logs(log_dir: Path) -> None:
    """Delete rotated logs older than KEEP_DAYS, however rarely the app runs.

    The handler's own clean-up counts files rather than days, so it keeps old logs for as long as
    the app goes unused.
    """
    cutoff = time.time() - KEEP_DAYS * 24 * 60 * 60
    for old in log_dir.glob(f"{LOG_FILE}.*"):
        with contextlib.suppress(OSError):
            if old.stat().st_mtime < cutoff:
                old.unlink()


def _salt(data_dir: Path) -> bytes:
    """Return this install's address salt, creating it on first use."""
    path = data_dir / SALT_FILE
    try:
        salt = path.read_bytes().strip()
    except FileNotFoundError:
        salt = b""
    if not salt:
        salt = secrets.token_hex(32).encode()
        write_atomically(path, salt + b"\n", mode=0o600)
    return salt
