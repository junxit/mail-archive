"""A sync in a process of its own, as ``mail-archive sync`` in another terminal would run, for the
test that the open TUI shows what it writes (#29).

The demo's servers live in the memory of the process that built them, so this process builds
the same demo again, which is deterministic: the same folders, UIDVALIDITY values, UIDs and
bytes (docs/decisions.md, D12). It delivers one more message to the work account's INBOX, then
sweeps that account into the other demo's header cache, under that demo's sync lock.

Usage: ``python -m tests.tui.other_process DATA_DIR SIZE SEED SUBJECT``
"""

import sys
import tempfile
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from mail_archive.core.db import CACHE, CACHE_FILE, connect
from mail_archive.core.sync import LOCK_DIR, account_lock, sync_account
from mail_archive.demo.mailbox import DemoMailbox

#: When the new message arrived: after every message of the demo, and the tests' clock.
ARRIVED = datetime(2026, 10, 1, 11, 30, tzinfo=UTC)


def message(subject: str) -> bytes:
    """Write a small message with a subject, as a server would send it."""
    lines = [
        "From: Odile Brandt <odile@example.com>",
        "To: Work <work@example.com>",
        f"Subject: {subject}",
        "Date: Thu, 01 Oct 2026 11:30:00 +0000",
        "Message-ID: <other-process@example.com>",
        "",
        "Sent while the TUI was open.",
        "",
    ]
    return "\r\n".join(lines).encode()


def main(argv: list[str]) -> int:
    """Build the twin demo, deliver the message, and sweep the work account into the cache.

    Args:
        argv: The data dir, the demo's size and seed, and the new message's subject.

    Returns:
        0 once the sweep has written the cache.
    """
    data_dir, size, seed, subject = Path(argv[0]), int(argv[1]), int(argv[2]), argv[3]
    with tempfile.TemporaryDirectory(prefix="mail-archive-twin-") as scratch:
        twin = DemoMailbox(Path(scratch) / "demo", size=size, seed=seed)
        twin.build()
        server = twin.servers["work"]
        server.add_message("INBOX", message(subject), internal_date=ARRIVED)
        with (
            closing(connect(data_dir / CACHE_FILE, CACHE)) as cache,
            account_lock(data_dir / LOCK_DIR, "work"),
            server.connect() as session,
        ):
            result = sync_account(session, cache, "work")
    print(f"new: {sum(folder.new for folder in result.folders)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
