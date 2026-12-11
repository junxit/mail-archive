"""tests/durations.py, which makes tests/durations.toml again from CI's runs (#426): it reads
every test's times from a test job's log, and writes each file's time a test, the median of the
runs', under a header that names them, where conftest.py reads it."""

import json
import tomllib
from pathlib import Path

import pytest

from tests import durations
from tests.conftest import DURATIONS
from tests.durations import Run, read_log, table, text


def prose(table: str) -> str:
    """Give a table's words, each line's ``#`` left out, so that a phrase its header wraps reads
    whole."""
    return " ".join(table.replace("\n#", "\n").split())


def log(*lines: str) -> str:
    """Make a stand-in for a test job's log, as ``gh run view --job ID --log`` prints it.

    Args:
        *lines: What the job wrote, a line each.

    Returns:
        The log: each line after the job's name, the step's and the time it was written, and
        the first line's time after a byte-order mark, as gh prints them.
    """
    return "\n".join(
        f"test (1/4)\tUNKNOWN STEP\t{chr(0xFEFF) * (number == 0)}2026-12-11T14:30:49.{number:07}Z "
        + line
        for number, line in enumerate(lines)
    )


def test_a_jobs_log_gives_each_tests_setup_call_and_teardown_together() -> None:
    """Each test the list of times names, by its node id, with spaces and brackets, counts
    with its phases' seconds added up, skipped ones too, as pytest's last line counts them; a
    line like one of the list before it or after it counts for nothing."""
    tests = read_log(
        log(
            "Current runner version: '2.338.2'",
            "1.00s call     tests/test_cli.py::test_printed_before_the_list",
            "........................................................ [100%]",
            "============================= slowest durations =============================",
            "4.15s call     tests/tui/test_writes.py::test_u_marks_read[a MODSEQ reply]",
            "1.20s setup    tests/tui/test_writes.py::test_u_marks_read[a MODSEQ reply]",
            "0.50s call     tests/core/test_vault.py::TestNames::test_a_name",
            "0.02s teardown tests/tui/test_writes.py::test_u_marks_read[a MODSEQ reply]",
            "0.00s setup    tests/core/test_vault.py::TestNames::test_a_name",
            "0.00s setup    tests/core/test_vault.py::test_skipped",
            "0.00s teardown tests/core/test_vault.py::TestNames::test_a_name",
            "0.00s teardown tests/core/test_vault.py::test_skipped",
            "2 passed, 1 skipped, 4490 deselected in 384.31s (0:06:24)",
            "2.00s call     tests/test_cli.py::test_printed_after_the_list",
            "Post job cleanup.",
        )
    )
    assert tests == pytest.approx(
        {
            "tests/tui/test_writes.py::test_u_marks_read[a MODSEQ reply]": 5.37,
            "tests/core/test_vault.py::TestNames::test_a_name": 0.5,
            "tests/core/test_vault.py::test_skipped": 0.0,
        }
    )


@pytest.mark.parametrize(
    ("lines", "says"),
    [
        (
            [
                "============================ slowest 30 durations ============================",
                "4.15s call     tests/tui/test_writes.py::test_a",
            ],
            "--durations=0",
        ),
        (
            [
                "============================= slowest durations =============================",
                "4.15s call     tests/tui/test_writes.py::test_a",
                "",
                "(2 durations < 0.005s hidden.  Use -vv to show these durations.)",
                "2 passed in 4.16s",
            ],
            "--durations-min=0",
        ),
        (
            [
                "============================= slowest durations =============================",
                "4.15s call     tests/tui/test_writes.py::test_a",
                "4.1s call     tests/tui/test_writes.py::test_b",
                "2 passed in 8.25s",
            ],
            "ends at a line that doesn't count its tests: '4.1s call ",
        ),
    ],
    ids=["only the slowest tests", "not the quickest tests", "a line it can't read"],
)
def test_a_log_that_leaves_any_tests_time_out_is_refused(lines: list[str], says: str) -> None:
    """A job that listed only its slowest tests, or left out its quickest, gives no times, and
    says which option it needs; nor does a list with a line that isn't a time, which would
    leave out the times after it, and which it names."""
    with pytest.raises(ValueError, match=says):
        read_log(log(*lines))


def test_each_file_takes_the_median_of_its_runs_seconds_a_test() -> None:
    """In each run, a file's seconds a test are its tests' seconds over their number; the
    table takes the median of the runs', in milliseconds, for each file any of them ran."""
    runs = [
        Run("101", "a" * 40, {"tests/test_a.py::test_1": 1.0, "tests/test_a.py::test_2": 3.0}),
        Run("102", "b" * 40, {"tests/test_a.py::test_1": 2.0, "tests/test_a.py::test_2": 4.0}),
        Run("103", "c" * 40, {"tests/test_a.py::test_1": 9.0, "tests/test_a.py::test_2": 9.0}),
    ]
    runs[0].tests["tests/tui/test_b.py::test_1"] = 0.5
    runs[1].tests["tests/tui/test_b.py::test_1"] = 0.7
    runs[2].tests["tests/tui/test_new.py::test_1"] = 0.25
    assert table(runs) == {
        "tests/test_a.py": 3000,
        "tests/tui/test_b.py": 600,
        "tests/tui/test_new.py": 250,
    }


def test_the_table_reads_back_as_written_under_a_header_that_names_its_runs() -> None:
    """The table is TOML that reads back as each file's milliseconds, as conftest.py reads it,
    under a commented header, no line of it wider than 100 columns, that names each run and its
    commit."""
    runs = [Run(run, commit * 40, {}) for run, commit in [("101", "a"), ("102", "b"), ("103", "c")]]
    times = {"tests/test_a.py": 3000, "tests/tui/test_b.py": 600}
    written = text(times, runs)
    assert tomllib.loads(written) == times
    lines = written.splitlines()
    assert all(line.startswith("#") for line in lines[: -len(times)])
    assert max(len(line) for line in lines) <= 100
    assert "runs 101 (aaaaaaa), 102 (bbbbbbb) and 103 (ccccccc)," in prose(written)


def test_the_script_reads_each_runs_test_jobs_through_gh_and_writes_the_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It asks gh for each run's commit and jobs, reads the logs of its test jobs only, and
    writes the table where conftest.py reads it, here a stand-in; a run with a test job that
    didn't pass gives no times."""
    assert durations.TABLE == DURATIONS
    conclusions = {"test (1/2)": "success", "test (2/2)": "success", "bench": "failure"}
    asked: list[tuple[str, ...]] = []

    def gh(*arguments: str) -> str:
        asked.append(arguments)
        match arguments:
            case ("run", "view", run, "--json", "headSha,jobs"):
                jobs = [
                    {"name": name, "conclusion": conclusion, "databaseId": f"{run}{number}"}
                    for number, (name, conclusion) in enumerate(conclusions.items())
                ]
                return json.dumps({"headSha": f"{run}cafe" * 5, "jobs": jobs})
            case ("run", "view", "--job", job, "--log"):
                seconds = int(job[:3]) - 100 + int(job[3])  # The run's last digit, then the job's.
                return log(
                    "============================= slowest durations =============================",
                    f"{seconds}.00s call     tests/test_{job[3]}.py::test_one",
                    f"1 passed, 9 deselected in {seconds}.01s",
                )
        raise AssertionError(arguments)

    monkeypatch.setattr(durations, "gh", gh)
    monkeypatch.setattr(durations, "TABLE", tmp_path / "durations.toml")
    durations.main(["101", "102", "105"])
    assert tomllib.loads(durations.TABLE.read_text()) == {
        "tests/test_0.py": 2000,  # The median of 1, 2 and 5 seconds, from each run's first job.
        "tests/test_1.py": 3000,  # And of 2, 3 and 6, from each run's second.
    }
    assert "runs 101 (101cafe), 102 (102cafe) and 105 (105cafe)," in prose(
        durations.TABLE.read_text()
    )
    assert ("run", "view", "--job", "1012", "--log") not in asked  # The bench job's.

    conclusions["test (2/2)"] = "failure"
    with pytest.raises(SystemExit, match=r"run 101: test \(2/2\) didn't pass"):
        durations.main(["101"])
