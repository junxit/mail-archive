"""``mail-archive --demo``: every command, and the TUI, on the demo mailbox (#5, decisions D12).

A demo run works in a temporary directory of its own, made for the run and removed at its end,
on Ctrl-C too, and never touches the user's config, app data, vault or keychain.
"""

import fcntl
import logging
import os
import pty
import re
import select
import signal
import sqlite3
import struct
import subprocess
import sys
import tempfile
import termios
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import keyring
import pytest
from keyring.backend import KeyringBackend
from textual.pilot import Pilot

from mail_archive import cli
from mail_archive.cli import main
from mail_archive.core import ui_state
from mail_archive.core import vault as vault_module
from mail_archive.core.db import CACHE_FILE
from mail_archive.core.vault import open_vault
from mail_archive.demo import mailbox
from mail_archive.demo.mailbox import (
    ACCOUNTS,
    CLEANUP_SIGNALS,
    DATA_DIR,
    DEFAULT_SEED,
    MAX_SIZE,
    MIN_SIZE,
    OWNER_FILE,
    TEMPORARY_PREFIX,
    account_sizes,
)
from mail_archive.tui import app as tui_app
from mail_archive.tui.app import MailArchiveApp
from mail_archive.tui.widgets.message_list import MessageList
from tests.tui.helpers import SIZE, screen_text, settle

ROOT = Path(__file__).resolve().parents[1]

#: A demo with a little of everything, for the commands' own output.
SMALL = 200
#: The smallest demo, for runs that only need one.
TINY = ["--demo", "--demo-size", str(MIN_SIZE)]

ESC = chr(0x1B)


@pytest.fixture
def system_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the system's temporary directory, where a demo run makes its own, at the test's.

    Returns:
        The directory, which holds nothing once a run has ended.
    """
    path = tmp_path / "tmp"
    path.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(path))
    return path


class FailingKeyring(KeyringBackend):
    """A keychain that fails the test whenever it is used."""

    priority = 1

    def get_password(self, service: str, username: str) -> str | None:
        """Fail: a demo run never reads the keychain."""
        raise AssertionError("a demo run read the keychain")

    def set_password(self, service: str, username: str, password: str) -> None:
        """Fail: a demo run never writes to the keychain."""
        raise AssertionError("a demo run wrote to the keychain")

    def delete_password(self, service: str, username: str) -> None:
        """Fail: a demo run never deletes from the keychain."""
        raise AssertionError("a demo run deleted from the keychain")


@pytest.fixture
def real_locations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Turn the user's own config, app data, vault, keychain and servers into sentinels that
    fail the test if a run uses them.

    The functions that name the real locations raise, and so does the keychain, the password
    sources and a session on a real server. The home and XDG directories point at a directory
    that a run must never make.

    Returns:
        That directory.
    """
    real = tmp_path / "real"
    for name in ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME"):
        monkeypatch.setenv(name, str(real / name.lower()))

    def used(*args: object, **kwargs: object) -> None:
        raise AssertionError("a demo run used a real location, the keychain or a real server")

    for target in (
        "mail_archive.config.config_path",
        "mail_archive.config.data_dir",
        "mail_archive.config.default_vault",
        "mail_archive.cli.config_path",
        "mail_archive.cli.data_dir",
        "mail_archive.cli.default_vault",
        "mail_archive.cli.open_session",
        "mail_archive.cli.get_password",
        "mail_archive.credentials.get_password",
        "mail_archive.credentials.store_password",
        "mail_archive.credentials.delete_password",
        "mail_archive.credentials.run_password_cmd",
        "mail_archive.core.imap_adapter.connect",
        "platformdirs.user_data_dir",
        "platformdirs.user_config_dir",
        "pathlib.Path.home",
    ):
        monkeypatch.setattr(target, used)
    keyring.set_keyring(FailingKeyring())
    return real


# The acceptance criteria.


def test_demo_sync_works_end_to_end(system_tmp: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """mail-archive --demo sync syncs both accounts, finding the mail that arrived since the
    demo's last sync, and says it is a demo."""
    assert main(["--demo", "--demo-size", str(SMALL), "sync"]) == 0

    captured = capsys.readouterr()
    assert captured.err.startswith(
        f"mail-archive: DEMO: {SMALL} made-up messages (seed {DEFAULT_SEED}) in two accounts, "
        "personal and work, on in-memory servers"
    )
    out = captured.out.splitlines()
    assert out[0] == "Syncing personal (imap.example.com)"
    assert "Synced personal: 3 folders, 1 new." in out
    assert "Syncing work (imap.fennick.test)" in out
    assert out[-1] == "Synced work: 14 folders, 1 new."
    assert list(system_tmp.iterdir()) == []


def test_demo_archive_of_personal_works_end_to_end(
    system_tmp: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """mail-archive --demo archive --account personal saves every message the demo's last sync
    found in All Mail that isn't in the vault yet."""
    assert main(["--demo", "--demo-size", str(SMALL), "archive", "--account", "personal"]) == 0

    (personal, _) = ACCOUNTS
    plan = mailbox._plan(personal, account_sizes(SMALL)["personal"], DEFAULT_SEED)
    all_mail = sum(1 for m in plan.messages if m.folder == "[Gmail]/All Mail")
    expected = all_mail - len(plan.new) - len(plan.archived)
    out = capsys.readouterr().out.splitlines()
    assert re.fullmatch(
        rf"Archiving personal \(imap\.example\.com\) into .+/{TEMPORARY_PREFIX}[^/]+/vault: "
        rf"{expected} messages, .+",
        out[0],
    )
    assert out[1:-1] == [f"  [Gmail]/All Mail: {expected} archived"]
    assert re.fullmatch(rf"Archived personal: {expected} messages, [0-9.]+ [KM]B\.", out[-1])
    assert list(system_tmp.iterdir()) == []


def test_a_demo_run_touches_no_real_location_and_not_the_keychain(
    real_locations: Path,
    system_tmp: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Every command, and the TUI, works on the demo's own config, data dir, vault, passwords
    and servers, so none of the sentinels for the real ones is ever used.

    The TUI runs for real, headless, until a pilot presses q, so whatever the app does as it
    starts and quits runs under the sentinels too.
    """
    opened: list[MailArchiveApp] = []
    real_run = MailArchiveApp.run

    def run_until_q(app: MailArchiveApp) -> None:
        async def press_q(pilot: Pilot[None]) -> None:
            await pilot.press("q")

        opened.append(app)
        real_run(app, headless=True, size=(120, 40), auto_pilot=press_q)

    monkeypatch.setattr(MailArchiveApp, "run", run_until_q)
    monkeypatch.setattr("getpass.getpass", lambda prompt="": "app-" + "pass")
    for argv in (
        [],
        ["sync"],
        ["sync", "--account", "work", "--folder", "INBOX"],
        ["archive", "--account", "work"],
        ["search", "invoice"],
        ["search", "-is:read", "state:only"],
        ["doctor"],
        ["rebuild-index"],
        ["account", "list"],
        ["account", "test"],
        ["account", "add", "--preset", "fastmail", "--id", "extra", "--email", "r@example.org"],
        ["account", "remove", "personal"],
    ):
        assert main([*TINY, *argv]) == 0, argv
    assert main(["--verbose", *TINY, "sync"]) == 0

    (app,) = opened
    assert app.backends.demo
    assert app.return_code == 0  # It ran, and quit on q.
    out = capsys.readouterr().out
    assert "Its password is in the demo's memory." in out
    assert "The demo's memory had no password for it." in out
    assert "keychain" not in out
    assert not real_locations.exists()
    assert list(system_tmp.iterdir()) == []


def test_a_demo_run_keeps_its_scope_in_its_own_cache_db(
    real_locations: Path, system_tmp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The TUI of a demo run reads the scope it opens in from the demo's own cache.db, and keeps
    the one picked there, never in the user's (D12, D19); that cache.db goes with the demo's
    directory at the end of the run."""
    used: list[tuple[str, Path]] = []

    def watched(name: str) -> Any:
        real = getattr(ui_state, name)

        def call(cache: sqlite3.Connection, *args: Any) -> Any:
            (main_file,) = [
                row[2] for row in cache.execute("PRAGMA database_list") if row[1] == "main"
            ]
            used.append((name, Path(main_file).resolve()))
            return real(cache, *args)

        return call

    for name in ("saved_scope", "keep_scope"):
        monkeypatch.setattr(ui_state, name, watched(name))
    caches: list[Path] = []
    real_run = MailArchiveApp.run

    def run(app: MailArchiveApp) -> None:
        async def pick_then_quit(pilot: Pilot[None]) -> None:
            await settle(pilot)
            await pilot.press("z")
            await settle(pilot)
            caches.append((app.backends.data_dir / CACHE_FILE).resolve())
            await pilot.press("q")

        real_run(app, headless=True, size=SIZE, auto_pilot=pick_then_quit)

    monkeypatch.setattr(MailArchiveApp, "run", run)
    assert main(TINY) == 0
    (cache,) = caches
    assert used == [("saved_scope", cache), ("keep_scope", cache)]
    assert cache.is_relative_to(system_tmp.resolve())
    assert not real_locations.exists()
    assert list(system_tmp.iterdir()) == []


def test_account_test_names_the_demos_in_memory_servers(
    system_tmp: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Nothing connects in a demo run, so account test says where its sessions really went,
    rather than claim a login to the host the config names, over TLS."""
    assert main([*TINY, "account", "test"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert "personal: logged in to the demo's in-memory server for imap.example.com." in out
    assert "work: logged in to the demo's in-memory server for imap.fennick.test." in out
    assert not [line for line in out if "with TLS" in line]


@pytest.mark.parametrize(
    ("target", "changes", "said"),
    [
        (
            "sync_account",
            {"swept": False, "incomplete": f"[Gmail]/Trash{ESC}[2J\nheld 1,000"},
            re.escape(
                "the demo's sync of personal didn't complete a sweep, which only copy needs: "
                "[Gmail]/Trash[2J held 1,000"
            ),
        ),
        (
            "run_archive",
            {"error": f"lost{ESC}]0;owned\nthe connection"},
            r"the demo archived \d+ of \d+ messages of personal: lost\]0;owned the connection",
        ),
    ],
    ids=["sweep", "archive"],
)
def test_a_demo_that_cant_be_built_says_why_on_one_line(
    system_tmp: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    target: str,
    changes: dict[str, object],
    said: str,
) -> None:
    """A build that falls short, as a regression in sync or the archive job would make it, ends
    in an error line rather than a traceback, through safe_line(), since it quotes what that
    sync or archive reported (D20). It exits 1, and leaves nothing behind."""
    real = getattr(mailbox, target)

    def short(*args: object, **options: object) -> object:
        result = real(*args, **options)
        for name, value in changes.items():
            setattr(result, name, value)
        return result

    monkeypatch.setattr(mailbox, target, short)
    assert main([*TINY, "sync"]) == 1
    err = capsys.readouterr().err
    assert re.fullmatch(f"mail-archive: error: {said}", err.splitlines()[-1])
    assert ESC not in err
    assert list(system_tmp.iterdir()) == []


@pytest.mark.parametrize("how", ["deleted", "vault-less"])
@pytest.mark.parametrize(
    "argv",
    [
        ["doctor"],
        ["rebuild-index"],
        [
            "account",
            "add",
            "--id",
            "extra",
            "--email",
            "r@example.org",
            "--host",
            "imap.example.org",
        ],
    ],
    ids=["doctor", "rebuild-index", "account-add"],
)
def test_a_demo_refuses_a_config_file_it_lost(
    real_locations: Path,
    system_tmp: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    how: str,
) -> None:
    """If the demo's config file goes, or stops naming the vault, as a cleaner of the temporary
    directory could make happen, the run refuses it, rather than read the defaults, whose vault
    is the real one (D12; review of #77, from its probe). The real locations are sentinels."""
    real_build = mailbox.DemoMailbox.build

    def build_then_lose(demo: mailbox.DemoMailbox, **options: object) -> None:
        real_build(demo, **options)
        config = demo.backends.config_path
        if how == "deleted":
            config.unlink()
        else:
            config.write_text(re.sub(r"(?m)^vault = .*\n", "", config.read_text()))

    monkeypatch.setattr(mailbox.DemoMailbox, "build", build_then_lose)
    monkeypatch.setattr("getpass.getpass", lambda prompt="": "app-" + "pass")
    assert main([*TINY, *argv]) == 1
    said = {
        "deleted": "doesn't exist, and this run needs it",
        "vault-less": "vault: missing, and this run needs the file to name the vault",
    }[how]
    assert capsys.readouterr().err.splitlines()[-1].endswith(f"config.toml: {said}")
    assert not real_locations.exists()
    assert list(system_tmp.iterdir()) == []


# The mount check, which the demo's own vault skips (#89).


def tui_until_settled(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, list[str]]]:
    """Have each run's TUI run for real, headless, until it has read and drawn the mail, then
    quit on q.

    Returns:
        What each TUI showed once it had: how many rows its list held, and its screen's lines.
    """
    shown: list[tuple[int, list[str]]] = []
    real_run = MailArchiveApp.run

    def run(app: MailArchiveApp) -> None:
        async def look_then_quit(pilot: Pilot[None]) -> None:
            await settle(pilot)
            shown.append((app.query_one(MessageList).rows, screen_text(app)))
            await pilot.press("q")

        real_run(app, headless=True, size=SIZE, auto_pilot=look_then_quit)

    monkeypatch.setattr(MailArchiveApp, "run", run)
    return shown


def test_a_demo_run_goes_on_with_an_fstab_that_cant_be_read(
    system_tmp: Path,
    fstab: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An /etc/fstab that can't be read stops a vault of your own being made or searched (#66),
    but the demo's vault is a throwaway one in its own temporary directory, so a demo run goes
    on: it builds, its TUI shows the mail, and search finds archived mail. Each run's directory
    is removed at its end, as before (#89)."""
    fstab.mkdir(parents=True)  # Reading it fails, as for a file that can't be read.
    shown = tui_until_settled(monkeypatch)

    assert main(TINY) == 0
    ((rows, screen),) = shown
    assert rows > 0
    assert not [line for line in screen if "Can't read the mail" in line]
    assert list(system_tmp.iterdir()) == []
    capsys.readouterr()

    assert main([*TINY, "search", "state:vault"]) == 0
    hits = capsys.readouterr().out.splitlines()
    assert hits and all("  ▣  " in hit for hit in hits)
    assert list(system_tmp.iterdir()) == []


def test_a_demo_run_never_reads_fstab(
    system_tmp: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Building the demo, its TUI and search leave /etc/fstab alone: the demo's backends say
    its vault skips the mount check (#89). A vault of your own is still checked as it is made,
    which shows that a read would be seen."""
    read: list[Path] = []
    real_read = vault_module._fstab_mount_points

    def reading(path: Path) -> list[vault_module._MountPoint]:
        read.append(path)
        return real_read(path)

    monkeypatch.setattr(vault_module, "_fstab_mount_points", reading)
    shown = tui_until_settled(monkeypatch)

    assert main(TINY) == 0
    assert main([*TINY, "search", "state:vault"]) == 0
    ((rows, _),) = shown
    assert rows > 0
    assert read == []
    assert list(system_tmp.iterdir()) == []

    open_vault(tmp_path / "own", create=True)
    assert read == [vault_module._FSTAB]


# The temporary directory.


def test_demo_without_a_command_opens_the_tui_on_the_demo_mailbox(
    system_tmp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The TUI gets the demo's backends, whose directory lasts until the TUI quits."""
    seen: list[tuple[bool, bool, str]] = []

    def run(app: MailArchiveApp) -> None:
        config = app.backends.config_path
        seen.append((app.backends.demo, config.is_file(), config.parent.name))

    monkeypatch.setattr(MailArchiveApp, "run", run)
    assert main(TINY) == 0
    ((demo, there, directory),) = seen
    assert demo and there
    assert directory.startswith(TEMPORARY_PREFIX)
    assert list(system_tmp.iterdir()) == []


@pytest.mark.parametrize("signum", [signal.SIGHUP, signal.SIGTERM], ids=["SIGHUP", "SIGTERM"])
@pytest.mark.parametrize("demo", [True, False], ids=["demo", "own-mail"])
def test_a_tui_a_signal_stopped_ends_the_run_by_that_signal(
    system_tmp: Path, monkeypatch: pytest.MonkeyPatch, signum: int, demo: bool
) -> None:
    """Once the TUI has exited for SIGTERM or SIGHUP, which it takes itself (#7), the run ends
    by that signal, after the demo's directory is gone, demo or not. The signal is recorded
    here instead, since it would end pytest."""
    raised: list[int] = []
    monkeypatch.setattr("mail_archive.cli.signal.raise_signal", raised.append)
    before = signal.getsignal(signum)

    def run(app: MailArchiveApp) -> None:
        app.signalled = signum

    monkeypatch.setattr(MailArchiveApp, "run", run)
    try:
        with pytest.raises(SystemExit) as exit_info:
            main(TINY if demo else [])
    finally:
        signal.signal(signum, before)  # The run put the signal's default back, to end by it.
    assert exit_info.value.code == 128 + signum
    assert raised == [signum]
    assert list(system_tmp.iterdir()) == []


def test_the_tui_and_the_demo_end_by_the_same_signals() -> None:
    """The signals the command line ends by are the demo's cleanup signals and the TUI's."""
    assert set(cli._ENDING_SIGNALS) == set(CLEANUP_SIGNALS) == set(tui_app.SIGNALS)


def test_each_run_gets_a_demo_of_its_own(system_tmp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The directory is made fresh for every run, and what one run did is gone in the next."""
    roots: list[Path] = []
    real_build = mailbox.DemoMailbox.build

    def build(demo: mailbox.DemoMailbox, **options: object) -> None:
        roots.append(demo.root)
        real_build(demo, **options)

    monkeypatch.setattr(mailbox.DemoMailbox, "build", build)
    assert main([*TINY, "archive", "--account", "work"]) == 0
    assert main([*TINY, "archive", "--account", "work"]) == 0
    assert len(set(roots)) == 2
    assert not any(root.exists() for root in roots)


@pytest.mark.parametrize(
    "target", ["mail_archive.demo.mailbox.run_archive", "mail_archive.cli.sync_account"]
)
def test_ctrl_c_removes_the_demo(
    system_tmp: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    target: str,
) -> None:
    """Ctrl-C while the demo is made, or while the command runs, still removes it, and exits 130."""

    def interrupt(*args: object, **kwargs: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(target, interrupt)
    assert main([*TINY, "sync"]) == 130
    assert list(system_tmp.iterdir()) == []


def default_signals() -> None:
    """In a child, before it runs: SIGINT, SIGTERM and SIGHUP as a terminal would leave them.

    So the tests don't depend on what the test runner ignores, as a CI job may SIGHUP.
    """
    signal.signal(signal.SIGINT, signal.default_int_handler)
    for signum in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, signal.SIG_DFL)


#: How long after the kernel's SIGHUP to send a second, as zsh, macOS's default shell, sends its
#: foreground job its own within a few milliseconds of the kernel's as their terminal closes
#: (0.05 to 3.9 ms, measured in the re-checks of #77). One sent much sooner tends to arrive
#: before Python has handled the first, and the two count as one.
ZSH_SECOND_HANGUP_NS = 1_000_000


def send_signal(process: subprocess.Popen[Any], signum: int, *, times: int = 1) -> None:
    """Send a process a signal, then again every :data:`ZSH_SECOND_HANGUP_NS`, as zsh repeats
    the kernel's SIGHUP, until it has been sent ``times`` times or the process has ended."""
    process.send_signal(signum)
    for _ in range(times - 1):
        again = time.perf_counter_ns() + ZSH_SECOND_HANGUP_NS
        while time.perf_counter_ns() < again:  # Spin, as a sleep can overshoot.
            pass
        if process.poll() is not None:
            return
        process.send_signal(signum)


def signal_a_demo_run(
    tmp: Path, signum: int, *, times: int = 1, run: tuple[str, ...] = ("-m", "mail_archive")
) -> tuple[subprocess.Popen[str], str]:
    """Run ``mail-archive --demo --demo-size 20000 sync`` in a process of its own, with ``tmp``
    as its temporary directory, and send it a signal while the demo's first sync runs.

    Args:
        tmp: Its temporary directory.
        signum: The signal.
        times: How many times to send it, as :func:`send_signal` does.
        run: What runs mail-archive, after the interpreter: by default its package.

    Returns:
        The process, ended, and what it wrote to stderr.
    """
    process = subprocess.Popen(  # noqa: S603 - runs this interpreter's own package
        [sys.executable, *run, "--demo", "--demo-size", "20000", "sync"],
        cwd=ROOT,
        env={**os.environ, "TMPDIR": str(tmp)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        preexec_fn=default_signals,
    )
    try:
        deadline = time.monotonic() + 60
        while not list(tmp.glob(f"{TEMPORARY_PREFIX}*/{DATA_DIR}/{CACHE_FILE}")):
            assert process.poll() is None, process.communicate()
            assert time.monotonic() < deadline, "the demo's first sync never started"
            time.sleep(0.01)
        send_signal(process, signum, times=times)
        _, err = process.communicate(timeout=60)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    return process, err


def left_in(tmp: Path) -> list[str]:
    """Everything a run left in its temporary directory, at every level: as an assertion's
    message, it shows whether a demo's directory stayed whole, as when the run ended before its
    cleanup, or kept only its owner file and what couldn't be removed (#245)."""
    return sorted(str(path.relative_to(tmp)) for path in tmp.rglob("*"))


@pytest.mark.parametrize(
    ("signum", "times", "status"),
    [
        (signal.SIGINT, 1, 130),
        (signal.SIGTERM, 1, -signal.SIGTERM),
        (signal.SIGHUP, 1, -signal.SIGHUP),
        (signal.SIGHUP, 2, -signal.SIGHUP),
        (signal.SIGHUP, 1000, -signal.SIGHUP),
    ],
    ids=["SIGINT", "SIGTERM", "SIGHUP", "SIGHUP-twice-as-zsh-sends-it", "SIGHUP-until-it-ends"],
)
def test_a_signal_in_a_real_run_removes_the_demo(
    tmp_path: Path, signum: int, times: int, status: int
) -> None:
    """A real Ctrl-C, SIGTERM or SIGHUP, while the demo's first sync runs, leaves nothing
    behind. Ctrl-C exits with 130; SIGTERM and SIGHUP, once the directory is gone, end the run
    by the signal itself, which a shell reports as 143 or 129. So do SIGHUP twice, 1 ms apart,
    as zsh sends it within a few milliseconds when its terminal closes, and SIGHUP every
    millisecond until the run ends: while the demo exists, each repeat is ignored. A repeat
    that ended the run mid-cleanup would fail the last case every time, and the twice case only
    when its repeat lands in the cleanup, about half the time (re-checks of #77)."""
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    process, err = signal_a_demo_run(tmp, signum, times=times)
    assert process.returncode == status, err
    assert "Traceback" not in err
    left = left_in(tmp)
    assert left == [], "\n".join(left)


#: Run mail-archive with the demo's header cache made inside a finalizer, which then waits
#: there: the signal sent once cache.db is there is handled inside it, where Python can't raise
#: its exit, as when a signal lands while one of Python's own finalizers runs (#245).
IN_A_FINALIZER = """
import runpy, time
from mail_archive.demo import mailbox

connect = mailbox.connect_database


def connect_in_a_finalizer(*args, **kwargs):
    made = []

    class Waits:
        def __del__(self):
            made.append(connect(*args, **kwargs))
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                time.sleep(0.001)

    Waits()  # Dropped at once: its __del__ runs, and waits, here.
    return made[0]


mailbox.connect_database = connect_in_a_finalizer
runpy.run_module("mail_archive", run_name="__main__")
"""


@pytest.mark.parametrize(
    ("signum", "times"),
    [(signal.SIGTERM, 1), (signal.SIGHUP, 2)],
    ids=["SIGTERM", "SIGHUP-twice-as-zsh-sends-it"],
)
def test_a_signal_handled_in_a_finalizer_removes_the_demo_too(
    tmp_path: Path, signum: int, times: int
) -> None:
    """A signal handled inside a finalizer, where Python can't raise its exit, still leaves
    nothing behind: the run removes the demo's directory, then ends by the signal at once.
    Without the removal, the run ended at once and left the directory whole, its status and
    stderr as they should be: the signature of the test above's three failures in CI (#245)."""
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    process, err = signal_a_demo_run(tmp, signum, times=times, run=("-c", IN_A_FINALIZER))
    assert process.returncode == -signum, err
    assert "Traceback" not in err
    left = left_in(tmp)
    assert left == [], "\n".join(left)


def test_the_next_demo_run_removes_what_a_killed_one_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SIGKILL can't be caught, so its run's directory stays, recording its owner's PID; the
    next demo run, finding that owner gone, removes it before it makes its own."""
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    process, _ = signal_a_demo_run(tmp, signal.SIGKILL)
    assert process.returncode == -signal.SIGKILL
    (left,) = tmp.iterdir()
    assert (left / OWNER_FILE).read_text() == f"{process.pid}\n"
    assert (left / "vault").is_dir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp))
    assert main([*TINY, "account", "list"]) == 0
    assert list(tmp.iterdir()) == []


def test_the_demos_log_is_closed_before_its_directory_goes(system_tmp: Path) -> None:
    """Nothing logged once a demo run's directory is removed, as asyncio's last reports on the
    way out may be, can reach a log file that is gone."""
    assert main([*TINY, "account", "list"]) == 0
    handlers = [h for h in logging.getLogger().handlers if h.get_name() == "mail-archive"]
    assert handlers == []
    assert list(system_tmp.iterdir()) == []


def read_some(fd: int) -> bytes:
    """Read what a pseudo-terminal has for us, waiting a little for it.

    Returns:
        The bytes, or none.
    """
    ready, _, _ = select.select([fd], [], [], 0.05)
    if not ready:
        return b""
    try:
        return os.read(fd, 1 << 16)
    except OSError:  # EIO on Linux, once the child has closed its side.
        return b""


@pytest.mark.parametrize(
    ("signum", "times"),
    [(signal.SIGHUP, 1), (signal.SIGHUP, 2), (signal.SIGTERM, 1)],
    ids=["once", "twice-as-zsh-sends-it", "sigterm"],
)
def test_sighup_to_the_tui_removes_the_demo(tmp_path: Path, signum: int, times: int) -> None:
    """Closing the terminal window sends the TUI SIGHUP: once the demo's directory is gone, the
    run ends by the signal itself, which a shell reports as 129. The real TUI, on a
    pseudo-terminal. Under zsh, macOS's default shell, the job gets SIGHUP twice, within a few
    milliseconds: the second is ignored, so the directory goes all the same (re-checks of #77).
    SIGTERM does the same, and the shell reports 143.

    The TUI takes both signals and exits, so Textual restores the terminal, and nothing
    interrupts its tasks: no traceback is printed, and nothing reaches the demo's log once it
    is gone (#7).
    """
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    controller, terminal = pty.openpty()
    fcntl.ioctl(terminal, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
    process = subprocess.Popen(  # noqa: S603 - runs this interpreter's own package
        [sys.executable, "-m", "mail_archive", "--demo", "--demo-size", str(MIN_SIZE)],
        cwd=ROOT,
        env={**os.environ, "TMPDIR": str(tmp), "TERM": "xterm-256color"},
        stdin=terminal,
        stdout=terminal,
        stderr=terminal,
        start_new_session=True,
        preexec_fn=default_signals,
    )
    os.close(terminal)
    shown = bytearray()
    try:
        deadline = time.monotonic() + 60
        while b"on backup drive" not in shown:  # The status bar's legend: it's up.
            assert process.poll() is None, shown.decode(errors="replace")
            assert time.monotonic() < deadline, "the TUI never came up"
            shown += read_some(controller)
        assert list(tmp.glob(f"{TEMPORARY_PREFIX}*/{DATA_DIR}/{CACHE_FILE}"))
        send_signal(process, signum, times=times)
        deadline = time.monotonic() + 30
        while process.poll() is None:  # Read on, so that its output never blocks it.
            assert time.monotonic() < deadline, "the TUI didn't end on the signal"
            shown += read_some(controller)
        shown += read_some(controller)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        os.close(controller)
    assert process.returncode == -signum
    assert b"Logging error" not in shown
    assert b"Traceback" not in shown
    assert b"\x1b[?1049l" in shown  # Textual left the alternate screen: the terminal is back.
    assert list(tmp.iterdir()) == []


#: How soon the TUI ends once its terminal has gone, in seconds, at most (#93).
GONE_SECONDS = 5

#: Run mail-archive as Linux can leave it as its terminal goes: a read of the terminal fails
#: with EIO rather than find its end, which Textual takes for an error in its input thread and
#: reports as the app ends; and the app is busy then, so the report comes before its exit.
READS_FAIL = """
import errno, os, runpy, time
from mail_archive.tui.app import MailArchiveApp

read = os.read


def read_or_fail(fd, size):
    data = read(fd, size)
    if fd == 0 and not data:
        raise OSError(errno.EIO, os.strerror(errno.EIO))
    return data


def busy_on_hangup(app, on_hangup=MailArchiveApp._on_hangup):
    time.sleep(0.2)  # Long enough for Textual to report the EIO first.
    on_hangup(app)


os.read = read_or_fail
MailArchiveApp._on_hangup = busy_on_hangup
runpy.run_module("mail_archive", run_name="__main__")
"""


def sighup_ignored() -> None:
    """In a child, before it runs: the signals as :func:`default_signals` leaves them, but with
    SIGHUP ignored, as under ``nohup``."""
    default_signals()
    signal.signal(signal.SIGHUP, signal.SIG_IGN)


@pytest.mark.parametrize(
    ("run", "prepare", "key"),
    [
        (["-m", "mail_archive"], default_signals, True),
        (["-m", "mail_archive"], sighup_ignored, True),
        # As on Linux, where a read can fail so, and a key doesn't hide the hangup.
        (["-c", READS_FAIL], default_signals, False),
    ],
    ids=["sighup-default", "sighup-ignored", "reads-fail-with-eio"],
)
def test_a_terminal_gone_without_a_sighup_ends_the_tui(
    tmp_path: Path, run: list[str], prepare: Callable[[], None], key: bool
) -> None:
    """A terminal can go away without a SIGHUP, as this pseudo-terminal does: the TUI isn't in
    its session, so the kernel signals no one as it closes. Reading it then finds its end, and
    Textual's input thread would spin on that for ever; but the TUI sees it go, even just after
    a key, which on macOS hides the hangup from the watch's ``poll()`` under way, and ends
    within a few seconds as the first SIGHUP ends it: once the demo's directory is gone, by
    SIGHUP, which a shell reports as 129 (#93). So does a TUI that ignores SIGHUP, as under
    ``nohup``, which no SIGHUP could end; and one whose reads of the terminal fail with EIO as
    it goes, which Textual reports as an error: the report is printed to ``/dev/null``, as the
    terminal is gone, rather than fail.
    """
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    controller, terminal = pty.openpty()
    fcntl.ioctl(terminal, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
    process = subprocess.Popen(  # noqa: S603 - runs this interpreter's own package
        [sys.executable, *run, "--demo", "--demo-size", str(MIN_SIZE)],
        cwd=ROOT,
        env={**os.environ, "TMPDIR": str(tmp), "TERM": "xterm-256color"},
        stdin=terminal,
        stdout=terminal,
        stderr=terminal,
        start_new_session=True,  # So the terminal isn't its controlling one, and can't SIGHUP it.
        preexec_fn=prepare,
    )
    os.close(terminal)
    shown = bytearray()
    try:
        deadline = time.monotonic() + 60
        while b"on backup drive" not in shown:  # The status bar's legend: it's up.
            assert process.poll() is None, shown.decode(errors="replace")
            assert time.monotonic() < deadline, "the TUI never came up"
            shown += read_some(controller)
        assert list(tmp.glob(f"{TEMPORARY_PREFIX}*/{DATA_DIR}/{CACHE_FILE}"))
        if key:
            os.write(controller, b"j")
            typed = time.monotonic()
            while time.monotonic() < typed + 0.2:
                shown += read_some(controller)
        os.close(controller)  # The terminal goes away.
        controller = -1
        deadline = time.monotonic() + GONE_SECONDS
        while process.poll() is None:
            assert time.monotonic() < deadline, "the TUI didn't end once its terminal had gone"
            time.sleep(0.05)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        if controller != -1:
            os.close(controller)
    assert process.returncode == -signal.SIGHUP
    assert list(tmp.iterdir()) == []


# A terminal to read keys from (#137).

#: What a run that is to open the TUI says when its standard input isn't a terminal.
NO_TERMINAL = (
    "mail-archive: error: the TUI needs a terminal to read keys from, and the standard input "
    "isn't one; commands such as mail-archive sync don't need one\n"
)


def no_stdin() -> None:
    """In a child, before it runs: no standard input at all, as ``<&-`` leaves it."""
    os.close(0)


@pytest.mark.parametrize(
    ("stdin", "prepare"),
    [(subprocess.DEVNULL, None), (subprocess.PIPE, None), (subprocess.DEVNULL, no_stdin)],
    ids=["dev-null", "pipe", "none"],
)
def test_without_a_terminal_the_tui_starts_nothing(
    tmp_path: Path, stdin: int, prepare: Callable[[], None] | None
) -> None:
    """Textual reads the TUI's keys from the standard input. Given one that isn't a terminal,
    as ``< /dev/null`` or the end of a pipe gives it, its input thread would find the input's
    end and spin on it at full CPU, and no key could reach the app. So ``mail-archive --demo``
    refuses at once: it makes no demo, which takes seconds, says why on one line, and exits
    with 2, as a usage error does, without drawing the screen, and leaves nothing in the
    temporary directory. With no standard input at all, as ``<&-`` leaves it, Textual couldn't
    start, and the run refuses the same way. The real run, on each standard input.
    """
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    result = subprocess.run(  # noqa: S603 - runs this interpreter's own package
        [sys.executable, "-m", "mail_archive", "--demo"],
        cwd=ROOT,
        env={**os.environ, "TMPDIR": str(tmp)},
        stdin=stdin,  # A pipe's other end closes at once: the input ends, as /dev/null's does.
        capture_output=True,
        text=True,
        timeout=60,  # Rather than spin for ever, if the TUI starts.
        preexec_fn=prepare,
    )
    assert result.returncode == 2, result.stderr
    assert result.stderr == NO_TERMINAL  # Without the DEMO notice: nothing was made or drawn.
    assert result.stdout == ""
    assert list(tmp.iterdir()) == []


def test_with_a_terminal_the_tui_starts_as_before(tmp_path: Path) -> None:
    """With a terminal for its standard input, here a pseudo-terminal, the real TUI starts as
    it did before the check (#137): it comes up, quits on q with status 0, putting the
    terminal back, and the demo's directory goes."""
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    controller, terminal = pty.openpty()
    fcntl.ioctl(terminal, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
    process = subprocess.Popen(  # noqa: S603 - runs this interpreter's own package
        [sys.executable, "-m", "mail_archive", *TINY],
        cwd=ROOT,
        env={**os.environ, "TMPDIR": str(tmp), "TERM": "xterm-256color"},
        stdin=terminal,
        stdout=terminal,
        stderr=terminal,
        start_new_session=True,
        preexec_fn=default_signals,
    )
    os.close(terminal)
    shown = bytearray()
    try:
        deadline = time.monotonic() + 60
        while b"on backup drive" not in shown:  # The status bar's legend: it's up.
            assert process.poll() is None, shown.decode(errors="replace")
            assert time.monotonic() < deadline, "the TUI never came up"
            shown += read_some(controller)
        os.write(controller, b"q")
        deadline = time.monotonic() + 30
        while process.poll() is None:  # Read on, so that its output never blocks it.
            assert time.monotonic() < deadline, "the TUI didn't quit on q"
            shown += read_some(controller)
        shown += read_some(controller)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        os.close(controller)
    assert process.returncode == 0, shown.decode(errors="replace")
    assert b"\x1b[?1049l" in shown  # Textual left the alternate screen: the terminal is back.
    assert list(tmp.iterdir()) == []


def test_a_command_runs_without_a_terminal(tmp_path: Path) -> None:
    """Only the TUI needs a terminal: a command, such as search, runs with ``/dev/null`` for
    its standard input, as from a script or a scheduled job (#137). The real run."""
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    result = subprocess.run(  # noqa: S603 - runs this interpreter's own package
        [sys.executable, "-m", "mail_archive", *TINY, "search", "state:vault"],
        cwd=ROOT,
        env={**os.environ, "TMPDIR": str(tmp)},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    hits = result.stdout.splitlines()
    assert hits and all("  ▣  " in hit for hit in hits)
    assert list(tmp.iterdir()) == []


# Usage.


@pytest.mark.parametrize("argv", [["--demo-size", "500", "sync"], ["--demo-seed", "3"]])
def test_the_demo_options_need_demo(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    """--demo-size and --demo-seed alone are a usage error, rather than ignored."""
    with pytest.raises(SystemExit) as exit_info:
        main(argv)
    assert exit_info.value.code == 2
    assert "--demo-size and --demo-seed need --demo" in capsys.readouterr().err


#: Commands that the demo's config file alone shows can't work, with the status each exits with
#: and the end of its error.
MISTYPED = {
    "sync-folder-without-account": (
        ["sync", "--folder", "INBOX"],
        2,
        "--folder needs --account, to say which account the folder is in",
    ),
    "sync-of-no-such-account": (
        ["sync", "--account", "nosuch"],
        1,
        "accounts: there's no account with the id 'nosuch'",
    ),
    "archive-of-no-such-account": (
        ["archive", "--account", "nosuch"],
        1,
        "accounts: there's no account with the id 'nosuch'",
    ),
    "archive-after-not-before-before": (
        ["archive", "--account", "work", "--after", "2025-01-01", "--before", "2024-01-01"],
        2,
        "--after must be a day before --before",
    ),
    "account-test-of-no-such-account": (
        ["account", "test", "nosuch"],
        1,
        "accounts: there's no account with the id 'nosuch'",
    ),
    "account-remove-of-no-such-account": (
        ["account", "remove", "nosuch"],
        1,
        "accounts: there's no account with the id 'nosuch'",
    ),
}


@pytest.mark.parametrize(("argv", "status", "error"), list(MISTYPED.values()), ids=list(MISTYPED))
def test_a_usage_error_comes_before_the_build(
    system_tmp: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    status: int,
    error: str,
) -> None:
    """A mistyped command says so at once, rather than after the seconds that building the demo
    takes, and with the error that the command itself gives once the demo is built."""
    real_build = mailbox.DemoMailbox.build

    def unbuilt(demo: mailbox.DemoMailbox, **options: object) -> None:
        raise AssertionError("the demo was built before the command's usage was checked")

    monkeypatch.setattr(mailbox.DemoMailbox, "build", unbuilt)
    assert main([*TINY, *argv]) == status
    early = capsys.readouterr().err.splitlines()[-1]
    assert early.startswith("mail-archive: error: ")
    assert early.endswith(error)
    assert list(system_tmp.iterdir()) == []

    # Without the early check, the command finds the same once the demo is built.
    monkeypatch.setattr(mailbox.DemoMailbox, "build", real_build)
    monkeypatch.setattr(cli, "_check_usage", lambda args, backends: None)
    assert main([*TINY, *argv]) == status
    late = capsys.readouterr().err.splitlines()[-1]
    each_run = rf"{TEMPORARY_PREFIX}[^/]+"  # Its own directory.
    assert re.sub(each_run, TEMPORARY_PREFIX, late) == re.sub(each_run, TEMPORARY_PREFIX, early)
    assert list(system_tmp.iterdir()) == []


@pytest.mark.parametrize("size", [str(MIN_SIZE - 1), str(MAX_SIZE + 1), "lots", "1e4", ""])
def test_the_demo_size_is_one_it_can_hold(
    size: str, system_tmp: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """From each account's edge cases to 100,000 messages; anything else makes no demo."""
    with pytest.raises(SystemExit) as exit_info:
        main(["--demo", "--demo-size", size, "sync"])
    assert exit_info.value.code == 2
    assert f"isn't a whole number from {MIN_SIZE:,} to {MAX_SIZE:,}" in capsys.readouterr().err
    assert list(system_tmp.iterdir()) == []


def test_the_seed_picks_the_mailbox(system_tmp: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """The same seed gives the same run; the notice says which seed it was."""
    outputs = []
    for _ in range(2):
        assert main([*TINY, "--demo-seed", "7", "archive", "--account", "work"]) == 0
        captured = capsys.readouterr()
        assert "(seed 7)" in captured.err
        outputs.append(re.sub(r"/[^ ]+/vault", "VAULT", captured.out))
    assert outputs[0] == outputs[1]


# What a run loads.


def test_only_a_demo_run_loads_the_demo_mailbox(tmp_path: Path) -> None:
    """Every run builds the parser, which shows the demo's sizes, but the demo mailbox, with its
    generator and fake server, loads only for --demo, so that other runs don't pay for it.

    In an interpreter of its own, since this one has loaded them already. The home and XDG
    directories, and the temporary one, are the test's.
    """
    code = (
        "import sys\n"
        "from mail_archive.cli import main\n"
        "def loaded():\n"
        "    names = [name for name in sys.modules if name.startswith('mail_archive.demo.')]\n"
        "    print('loaded:', *sorted(names))\n"
        "assert main(['account', 'list']) == 0\n"
        "loaded()\n"
        f"assert main([{', '.join(map(repr, TINY))}, 'account', 'list']) == 0\n"
        "loaded()\n"
    )
    home = tmp_path / "home"
    environment = {
        **os.environ,
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / "config"),
        "XDG_DATA_HOME": str(home / "data"),
        "TMPDIR": str(tmp_path),
    }
    result = subprocess.run(  # noqa: S603 - runs this interpreter on code written above
        [sys.executable, "-c", code],
        capture_output=True,
        check=True,
        cwd=ROOT,
        env=environment,
        text=True,
    )
    plain, demo = [
        line.split()[1:] for line in result.stdout.splitlines() if line.startswith("loaded:")
    ]
    assert plain == []
    assert {"mail_archive.demo.mailbox", "mail_archive.demo.generator"} <= set(demo)
    assert "mail_archive.demo.fake_server" in demo
