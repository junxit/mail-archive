"""The suite's own tooling in conftest.py: copy_demo() copies the shared demo safely while other
connections have its databases open (#7), and --shard runs a part of the suite, as each of CI's
test jobs does (#409). And pyproject.toml's pytest options, by which a run keeps only its failed
tests' temporary directories (#426)."""

import argparse
import sqlite3
import statistics
import subprocess
import sys
import tomllib
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from mail_archive.core.db import CACHE_FILE
from mail_archive.demo.mailbox import DATA_DIR, DemoMailbox
from tests.conftest import (
    DURATIONS,
    copy_demo,
    file_durations,
    pytest_collection_modifyitems,
    shard,
    shard_files,
)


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


def test_each_test_file_goes_whole_into_one_shard_and_the_shards_take_about_as_long() -> None:
    """However many shards, each file, listed in durations.toml or not, goes into exactly one,
    and no shard takes longer than the quickest by more than the slowest file takes."""
    listed = tomllib.loads(DURATIONS.read_text())
    tests = {name: number for number, name in enumerate(sorted(listed), 1)}
    tests |= {"tests/tui/test_new.py": 7, "tests/new/test_new.py": 3}
    durations = file_durations(tests)
    for count in range(1, 7):
        parts = shard_files(tests, count)
        assert len(parts) == count
        assert sorted(name for part in parts for name in part) == sorted(tests)
        loads = [sum(durations[name] for name in part) for part in parts]
        assert max(loads) - min(loads) <= max(durations.values())


def test_a_file_durations_toml_doesnt_list_takes_its_directorys_median_per_test() -> None:
    """A new test file in a directory that durations.toml lists counts as its files' median, a
    file in a new directory as the median of all files, and a listed file as itself."""
    listed = tomllib.loads(DURATIONS.read_text())
    tui = {
        name: milliseconds for name, milliseconds in listed.items() if name.startswith("tests/tui/")
    }
    known = max(tui)
    durations = file_durations({"tests/tui/test_new.py": 3, "tests/new/test_new.py": 2, known: 2})
    assert durations == {
        "tests/tui/test_new.py": 3 * statistics.median_low(tui.values()),
        "tests/new/test_new.py": 2 * statistics.median_low(listed.values()),
        known: 2 * listed[known],
    }


def test_the_shards_run_each_test_once_in_the_order_collected() -> None:
    """With --shard K/N, a run keeps its shard's tests, in the order collected, and passes the
    others to pytest_deselected, which the summary counts; the N shards keep each test once.
    Without --shard, it keeps them all."""
    names = ["tests/tui/test_writes.py", "tests/core/test_vault.py", "tests/test_new.py"]
    collected = [SimpleNamespace(nodeid=f"{name}::test_{n}") for n in range(3) for name in names]
    kept_by_any: list[SimpleNamespace] = []
    for chosen in [(1, 2), (2, 2), None]:
        deselected: list[SimpleNamespace] = []
        config = SimpleNamespace(
            getoption={"shard": chosen}.__getitem__,
            hook=SimpleNamespace(pytest_deselected=lambda items, to=deselected: to.extend(items)),
        )
        items = list(collected)
        pytest_collection_modifyitems(config, items)  # type: ignore[arg-type]
        assert items == [item for item in collected if item in items]
        assert sorted(items + deselected, key=collected.index) == collected
        if chosen is None:
            assert items == collected
        else:
            files = {item.nodeid.partition("::")[0] for item in items}
            assert files in shard_files(dict.fromkeys(names, 3), 2)
            kept_by_any += items
    assert sorted(kept_by_any, key=collected.index) == collected


@pytest.mark.parametrize("value", ["1/1", "1/4", "4/4", "12/16"])
def test_shard_takes_k_of_n(value: str) -> None:
    """--shard K/N takes K from 1 to N."""
    number, _, count = value.partition("/")
    assert shard(value) == (int(number), int(count))


@pytest.mark.parametrize("value", ["0/4", "5/4", "1/0", "4", "1/4/4", "one/4", "-1/4", " 1/4", ""])
def test_shard_refuses_anything_but_k_of_n(value: str) -> None:
    """Anything else stops the run before it starts, with an example."""
    with pytest.raises(argparse.ArgumentTypeError, match="isn't K/N with 1 <= K <= N, such as 1/4"):
        shard(value)


#: The pytest options every run of the suite takes.
PYPROJECT = Path(__file__).parents[1] / "pyproject.toml"

#: A test file for a run of its own: one test that passes and one that fails, each writing a
#: file into its tmp_path.
STAND_IN = """
def test_passes(tmp_path):
    (tmp_path / "written").write_text("by a test that passes")


def test_fails(tmp_path):
    (tmp_path / "written").write_text("by a test that fails")
    raise AssertionError("fails on purpose")
"""


@pytest.mark.parametrize(
    ("options", "kept"),
    [
        ([], ["test_fails0"]),
        (["-o", "tmp_path_retention_policy=all"], ["test_fails0", "test_passes0"]),
    ],
    ids=["pyproject's", "all kept"],
)
def test_a_run_keeps_only_its_failed_tests_tmp_paths(
    tmp_path: Path, options: list[str], kept: list[str]
) -> None:
    """With pyproject.toml's pytest options, a run removes a passing test's tmp_path as the test
    ends, and keeps a failed one's, file and all; -o tmp_path_retention_policy=all keeps both."""
    (tmp_path / "test_stand_in.py").write_text(STAND_IN)
    base = tmp_path / "base"
    result = subprocess.run(  # noqa: S603 - runs this interpreter's pytest on the file above
        [
            *(sys.executable, "-m", "pytest", "-c", str(PYPROJECT), "--rootdir", str(tmp_path)),
            *("--confcutdir", str(tmp_path), "--basetemp", str(base), "-p", "no:cacheprovider"),
            *options,
            "test_stand_in.py",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert "1 failed, 1 passed" in result.stdout, result.stdout + result.stderr
    # Each beside a link to it, such as test_fails0's test_failscurrent, which isn't one.
    assert sorted(path.name for path in base.iterdir() if not path.is_symlink()) == kept
    assert (base / "test_fails0" / "written").read_text() == "by a test that fails"
