"""Benchmarks for the demo mailbox. CI's bench job runs them."""

import time
from collections.abc import Callable

import pytest

from mail_archive import cli
from mail_archive.cli import main
from mail_archive.core.sync import AccountResult
from mail_archive.demo import mailbox
from mail_archive.demo.mailbox import MAX_SIZE, NEW

pytestmark = pytest.mark.bench

#: Generous, for a shared machine: the whole run took 33 seconds in CI's bench job, and 25 on a
#: Mac, when #5 added it.
LIMIT = 600


def test_a_100000_message_demo_syncs(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """``mail-archive --demo --demo-size 100000 sync`` completes, and says how long it took (#5).

    The run makes the demo first: it generates the mail, syncs all of it into the header cache,
    archives some, deletes some of that, and syncs again. Then the command syncs the mail that
    arrived since. Each of those syncs is timed, as is the whole run.
    """
    timings: list[tuple[str, str, float, int]] = []

    def timed(step: str, sync: Callable[..., AccountResult]) -> Callable[..., AccountResult]:
        def run(*args: object, **options: object) -> AccountResult:
            start = time.perf_counter()
            result = sync(*args, **options)
            new = sum(folder.new for folder in result.folders)
            timings.append((step, result.account, time.perf_counter() - start, new))
            return result

        return run

    monkeypatch.setattr(mailbox, "sync_account", timed("making the demo", mailbox.sync_account))
    monkeypatch.setattr(cli, "sync_account", timed("the sync command", cli.sync_account))

    start = time.perf_counter()
    code = main(["--demo", "--demo-size", str(MAX_SIZE), "sync"])
    elapsed = time.perf_counter() - start

    captured = capsys.readouterr()
    with capsys.disabled():
        print(f"\nmail-archive --demo --demo-size {MAX_SIZE:,} sync: {elapsed:.1f} s in all")
        for step, account, seconds, new in timings:
            print(f"  {step}, {account}: {new:,} new in {seconds:.1f} s")
    assert code == 0, captured.err
    made = sum(new for step, _, _, new in timings if step == "making the demo")
    synced = sum(new for step, _, _, new in timings if step == "the sync command")
    # A message or two more arrive late, and fewer reach the server, only where the demo
    # dodges Gmail's folder size limits.
    assert synced >= 2 * NEW
    assert MAX_SIZE - 10 <= made + synced <= MAX_SIZE
    assert elapsed < LIMIT
