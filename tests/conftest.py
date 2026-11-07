"""Isolation for every test: an in-memory keychain, and a throwaway home, config and data dir.

Nothing in the suite may touch the real keychain, ``~/.config``, the app data dir or the vault,
or depend on the machine's own ``/etc/fstab``.
"""

import logging
import os
from collections.abc import Iterator
from pathlib import Path

import keyring
import pytest
from keyring.backend import KeyringBackend
from keyring.errors import PasswordDeleteError

from mail_archive.core import vault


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


@pytest.fixture(autouse=True)
def fstab(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Have the vault read ``/etc/fstab`` from tmp_path, where there's none until a test writes it.

    So the machine's own mount points never decide whether a test can make a vault, and the
    suite runs alike on macOS, which usually has no ``/etc/fstab``, and on Linux, which has one.

    Returns:
        The file the vault reads in place of ``/etc/fstab``. Its directory doesn't exist yet.
    """
    assert vault._FSTAB == Path("/etc/fstab")  # What the app reads, which no test does.
    path = tmp_path / "etc" / "fstab"
    monkeypatch.setattr(vault, "_FSTAB", path)
    return path


@pytest.fixture
def mounted(monkeypatch: pytest.MonkeyPatch) -> set[Path]:
    """Fake which directories have a drive mounted on them, as ``os.path.ismount()`` sees it.

    The vault still goes into each such directory, as it does to mount an automount point's
    drive, so each must be one.

    Returns:
        The directories that count as mounted: none at first. Tests add and remove them.
    """
    mounts: set[Path] = set()
    monkeypatch.setattr(vault, "_ismount", lambda path: Path(path) in mounts)
    return mounts


@pytest.fixture
def bound(monkeypatch: pytest.MonkeyPatch) -> dict[Path, Path]:
    """Fake which bind mounts are mounted, as ``os.path.samefile()`` sees them.

    No test can mount anything. While a bind mount is mounted, its mount point is the same
    directory as its source, which is all the vault asks of one, so for each mount point here
    this says so of its source, and of no other path. It compares any other two for real.

    Returns:
        Each mounted bind's mount point, with its source: none at first. Tests add and remove
        them.
    """
    assert vault._samefile is os.path.samefile  # What the app asks.
    binds: dict[Path, Path] = {}

    def samefile(source: str, mount_point: Path) -> bool:
        if Path(mount_point) in binds:
            return Path(source) == binds[Path(mount_point)]
        return os.path.samefile(source, mount_point)

    monkeypatch.setattr(vault, "_samefile", samefile)
    return binds


def write_fstab(path: Path, *mount_points: Path, options: str = "defaults,nofail") -> None:
    """Write an fstab file that mounts a drive at each of some directories, as a system's does.

    Args:
        path: The file, such as the ``fstab`` fixture's.
        *mount_points: Where each drive mounts. A space, tab, newline or backslash in one is
            written as fstab's octal escape, such as ``\\040`` for a space.
        options: Each entry's mount options.
    """
    lines = ["# <file system> <mount point> <type> <options> <dump> <pass>"]
    for number, mount_point in enumerate(mount_points, 1):
        lines.append(f"LABEL=drive{number}\t{escaped(mount_point)}\text4\t{options}\t0\t2")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n")


def write_bind(path: Path, source: Path, mount_point: Path, options: str = "bind,nofail") -> None:
    """Add an fstab entry that bind-mounts a directory at another, as a system's does.

    Args:
        path: The file, such as the ``fstab`` fixture's.
        source: The directory mounted there. A space, tab, newline or backslash in it is
            written as fstab's octal escape, as in the mount point.
        mount_point: Where it is mounted.
        options: The entry's mount options, which make it a bind mount: ``bind`` or ``rbind``.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as file:
        file.write(f"{escaped(source)}\t{escaped(mount_point)}\tnone\t{options}\t0\t0\n")


def escaped(path: Path) -> str:
    """Write a path as fstab does.

    Args:
        path: The path.

    Returns:
        It, with each space, tab, newline or backslash as an octal escape, such as ``\\040``
        for a space.
    """
    return "".join(
        f"\\{ord(character):03o}" if character in " \t\n\\" else character
        for character in str(path)
    )
