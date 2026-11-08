"""The demo mailbox: an in-memory IMAP server and generated mail, for ``--demo`` and the tests.

The generated mail also feeds the benchmarks (decisions D12).

How big the demo mailbox can be, its default seed, and the error raised when it can't be built
are here rather than only in :mod:`mail_archive.demo.mailbox`, which has them too: the command
line shows and checks ``--demo-size`` and ``--demo-seed``, and handles that error, on every run,
and loads the mailbox, with the generator and the fake server it needs, only for a demo run.
"""

#: How many messages the demo mailbox holds when no size is given (D12).
DEFAULT_SIZE = 5_000

#: The most messages it holds, for the benchmarks (D12).
MAX_SIZE = 100_000

#: The fewest messages it holds: enough for each account's edge cases, so twice the
#: generator's :data:`~mail_archive.demo.generator.MIN_SIZE`, as a test checks.
MIN_SIZE = 48

#: The seed when none is given.
DEFAULT_SEED = 1


class DemoBuildError(RuntimeError):
    """The demo mailbox couldn't be built as planned, as when its archive or its last sync fell
    short, which a regression in either would make happen.

    Its message can quote what that sync or archive reported, which is untrusted text, so it
    goes through ``safe_line()`` before it reaches the terminal (docs/decisions.md, D20).
    """


def check_size(size: int) -> int:
    """Check a demo size.

    Args:
        size: How many messages the demo is to hold.

    Returns:
        The size.

    Raises:
        ValueError: If it isn't from :data:`MIN_SIZE` to :data:`MAX_SIZE`.
    """
    if not MIN_SIZE <= size <= MAX_SIZE:
        raise ValueError(f"the demo holds from {MIN_SIZE:,} to {MAX_SIZE:,} messages, not {size:,}")
    return size
