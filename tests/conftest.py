"""Isolation for every test: an in-memory keychain, and a throwaway home, config and data dir.

Nothing in the suite may touch the real keychain, ``~/.config``, the app data dir or the vault,
or depend on the machine's own ``/etc/fstab`` or mount table.
"""

import logging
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


@pytest.fixture(autouse=True)
def mountinfo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Have the vault read Linux's mount table from tmp_path, where there's none until a test
    writes it, as on macOS.

    Returns:
        The file the vault reads in place of ``/proc/self/mountinfo``. Its directory doesn't
        exist yet.
    """
    assert vault._MOUNTINFO == Path("/proc/self/mountinfo")  # What the app reads.
    path = tmp_path / "proc" / "self" / "mountinfo"
    monkeypatch.setattr(vault, "_MOUNTINFO", path)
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


def write_mountinfo(path: Path, *mount_points: Path, onto_itself: bool = False) -> None:
    """Write a mount table as Linux's ``/proc/self/mountinfo`` gives it, with ``/`` mounted, and
    a directory of the same file system bind-mounted at each of some others.

    Args:
        path: The file, such as the ``mountinfo`` fixture's.
        *mount_points: Where each is mounted. A space, tab, newline or backslash in one is
            written as an octal escape, as the kernel writes it.
        onto_itself: Bind each of them onto itself instead, as systemd's ``ReadWritePaths=``
            and ``BindPaths=`` do to a directory that isn't a mount point yet.
    """
    options = "rw,relatime shared:1 - ext4 /dev/sda1 rw,errors=remount-ro"
    lines = [f"22 1 8:1 / / {options}"]
    for number, mount_point in enumerate(mount_points, 40):
        root = escaped(mount_point) if onto_itself else f"/srv/mail{number}"
        lines.append(f"{number} 22 8:1 {root} {escaped(mount_point)} {options}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n")


def escaped(path: Path) -> str:
    """Write a path as fstab and Linux's mount table do.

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
