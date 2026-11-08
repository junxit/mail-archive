"""The suite's own tooling in conftest.py: copy_demo() copies the shared demo safely while other
connections have its databases open (#7)."""

import sqlite3
from contextlib import closing
from pathlib import Path

from mail_archive.core.db import CACHE_FILE
from mail_archive.demo.mailbox import DATA_DIR, DemoMailbox
from tests.conftest import copy_demo


def test_a_copy_holds_what_is_in_the_wal_but_none_of_the_files_beside_its_databases(
    demo_mailbox: DemoMailbox, tmp_path: Path
) -> None:
    """A copy made while a connection to the demo's cache.db is open, with commits in its WAL,
    has those commits, and no -wal, -shm or -journal file: other tests' connections make and
    delete those, even in the middle of a copy."""
    source = copy_demo(demo_mailbox, tmp_path / "source")  # The shared demo is only read.
    cache = source.root / DATA_DIR / CACHE_FILE
    with closing(sqlite3.connect(cache, autocommit=True)) as connection:
        connection.execute("CREATE TABLE written_to_the_wal (n INTEGER)")
        connection.execute("INSERT INTO written_to_the_wal VALUES (1)")
        assert Path(f"{cache}-wal").stat().st_size > 0
        copy = copy_demo(source, tmp_path / "copy")
    assert not list(copy.root.rglob("*.db-*"))
    with closing(sqlite3.connect(copy.root / DATA_DIR / CACHE_FILE, autocommit=True)) as copied:
        assert copied.execute("SELECT n FROM written_to_the_wal").fetchall() == [(1,)]
        assert copied.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
