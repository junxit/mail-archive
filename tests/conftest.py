"""Isolation for every test: an in-memory keychain, and a throwaway home, config and data dir.

Nothing in the suite may touch the real keychain, ``~/.config``, the app data dir or the vault.
"""

import logging
from collections.abc import Iterator
from pathlib import Path

import keyring
import pytest
from keyring.backend import KeyringBackend
from keyring.errors import PasswordDeleteError


class MemoryKeyring(KeyringBackend):
    """A keyring backend that keeps passwords in a dict."""

    priority = 1

    def __init__(self) -> None:
        """Start with no passwords."""
        super().__init__()
        self.passwords: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        """Return a saved password, or ``None``."""
        return self.passwords.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        """Save a password."""
        self.passwords[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        """Delete a saved password, as real backends do: an error if there is none."""
        if self.passwords.pop((service, username), None) is None:
            raise PasswordDeleteError("no such password")


# Set at import, before any test module loads, so no code can ever reach the real keychain.
keyring.set_keyring(MemoryKeyring())


@pytest.fixture(autouse=True)
def memory_keyring() -> MemoryKeyring:
    """Give each test an empty in-memory keychain.

    Returns:
        The keychain the code under test uses.
    """
    backend = MemoryKeyring()
    keyring.set_keyring(backend)
    return backend


@pytest.fixture(autouse=True)
def isolated_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Point HOME and the XDG dirs into tmp_path, and undo any logging setup afterwards.

    HOME covers ``~/.config``, ``~/MailArchive`` and the macOS data dir; ``XDG_DATA_HOME`` covers
    the data dir wherever platformdirs reads it.
    """
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    yield
    root = logging.getLogger()
    for handler in [handler for handler in root.handlers if handler.get_name() == "mail-archive"]:
        root.removeHandler(handler)
        handler.close()
    logging.getLogger("mail_archive").setLevel(logging.NOTSET)
