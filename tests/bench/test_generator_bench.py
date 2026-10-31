"""Benchmarks for the synthetic mail generator. CI's bench job runs them."""

import time

import pytest

from mail_archive.demo.generator import AccountShape, generate

pytestmark = pytest.mark.bench


@pytest.mark.parametrize("shape", list(AccountShape), ids=str)
def test_100k_messages_generate_in_under_a_minute(
    shape: AccountShape, capsys: pytest.CaptureFixture[str]
) -> None:
    """The largest demo mailbox, 100,000 messages, generates in under a minute (#27)."""
    start = time.perf_counter()
    count = size = 0
    for message in generate(shape, seed=2026, size=100_000):
        count += 1
        size += len(message.raw)
    elapsed = time.perf_counter() - start
    with capsys.disabled():
        print(
            f"\n{shape}: {count:,} messages, {size / 2**20:,.0f} MiB, in {elapsed:.1f} s "
            f"({count / elapsed:,.0f} messages/s)"
        )
    assert count == 100_000
    assert elapsed < 60
