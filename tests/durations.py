"""Make ``tests/durations.toml`` again from the times CI's test jobs list (#426).

``--shard`` deals test files out to CI's test jobs by how long a test of each file takes on CI's
runner, from ``tests/durations.toml`` (:func:`tests.conftest.shard_files`). Each of those jobs
lists every test's times in its log, its setup's, call's and teardown's, slowest first
(``--durations=0 --durations-min=0`` in ``.github/workflows/ci.yml``). This reads those lists
from some of CI's runs through ``gh``, and writes each test file's time a test, the median of
the runs', into the table, under a header that names the runs. Run it by hand, never in CI::

    uv run python tests/durations.py RUN RUN RUN

Each RUN is the id of a CI run whose test jobs all passed, as ``gh run list --workflow ci.yml``
lists them: three or more recent ones, so that no one runner's speed sets a file's time. ``gh``
needs only its own login.
"""

import argparse
import json
import re
import shutil
import statistics
import subprocess
import textwrap
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

#: The table, which ``--shard`` reads (``DURATIONS`` in ``tests/conftest.py``).
TABLE = Path(__file__).with_name("durations.toml")

#: What ``gh run view --job ID --log`` puts before each line of a job's log: the job's name, the
#: step's (``UNKNOWN STEP`` where the log doesn't say) and the time the line was written, such as
#: ``test (1/4)<TAB>UNKNOWN STEP<TAB>2026-12-11T14:30:49.8205554Z``, then a space. The first
#: line's time comes after a byte-order mark, which ``\S`` matches too.
PREFIX = re.compile(r"[^\t]*\t[^\t]*\t\S+ ")

#: The line that starts the list of every test's times, as pytest writes it with
#: ``--durations=0``. With ``--durations=30`` it says ``slowest 30 durations``, and lists 30.
START = re.compile(r"=+ slowest durations =+")

#: A line of the list: a phase's seconds, to the hundredth, the phase and the test's node id,
#: such as ``4.15s call     tests/tui/test_writes.py::test_u_marks_read[a MODSEQ reply]``.
LINE = re.compile(r"(\d+\.\d\d)s (setup|call|teardown) +(\S.*)")

#: What pytest writes in place of the phases quicker than ``--durations-min``, unless it is 0.
HIDDEN = re.compile(r"\(\d+ durations < \S+ hidden\.")

#: The counts of tests run in pytest's last line, which follows the list in a job that passed,
#: such as ``1488 passed, 1 skipped, 4490 deselected in 384.31s (0:06:24)``.
RAN = re.compile(r"(\d+) (?:passed|skipped|xfailed|xpassed)\b")

#: The table's header, before it is wrapped: ``{runs}`` names the runs it was made from.
HEADER = """\
How long a test of each test file takes on CI's runner, in milliseconds: its setup, call and
teardown together, the median of the runs below. --shard (tests/conftest.py) deals whole files
out to CI's test jobs by these times, so that the jobs take about as long as each other (#409).
A file not listed counts as the median of its directory's files here.

Times that are out of date only make the jobs take longer or shorter than each other: every
test still runs in exactly one job. Made by tests/durations.py from the times CI's test jobs
listed, each phase to the hundredth of a second, in runs {runs}, each job on a runner of its
own. README's "How to Test" says how to make it again.
"""


@dataclass(frozen=True)
class Run:
    """The times of a CI run's tests.

    Attributes:
        id: The run's id.
        commit: The commit it ran, in full.
        tests: Each test's node id, such as ``tests/test_cli.py::test_version``, with its
            seconds: its setup's, call's and teardown's together.
    """

    id: str
    commit: str
    tests: dict[str, float]


def read_log(log: str) -> dict[str, float]:
    """Read every test's time from a test job's log, as ``gh run view --job ID --log`` prints it.

    Args:
        log: The log.

    Returns:
        Each test's node id, with its seconds: its setup's, call's and teardown's together.

    Raises:
        ValueError: If the log doesn't list every test's times, as from a job that ran pytest
            without ``--durations=0 --durations-min=0``; or if the list ends anywhere but at
            pytest's last line, counting the tests it timed, as at a line this can't read.
    """
    lines = [PREFIX.sub("", line, count=1) for line in log.splitlines()]
    starts = [number for number, line in enumerate(lines) if START.fullmatch(line)]
    if not starts:
        raise ValueError("it lists no time of every test: run pytest with --durations=0")
    after = lines[starts[-1] + 1 :]
    if any(HIDDEN.match(line) for line in after):
        raise ValueError("it leaves out the quickest tests' times: run with --durations-min=0")
    tests: defaultdict[str, float] = defaultdict(float)
    end = ""
    for line in after:
        if (match := LINE.fullmatch(line)) is None:
            end = line
            break
        tests[match[3]] += float(match[1])
    if sum(int(count) for count in RAN.findall(end)) != len(tests):
        raise ValueError(f"its list of times ends at a line that doesn't count its tests: {end!r}")
    return dict(tests)


def per_test(tests: Mapping[str, float]) -> dict[str, float]:
    """Give each test file's seconds a test, from its tests' times in one run.

    Args:
        tests: Each test's node id, with its seconds.

    Returns:
        Each file, as the node ids name it, with its tests' seconds over how many there are.
    """
    by_file: defaultdict[str, list[float]] = defaultdict(list)
    for node, seconds in tests.items():
        by_file[node.partition("::")[0]].append(seconds)
    return {name: statistics.fmean(times) for name, times in by_file.items()}


def table(runs: Sequence[Run]) -> dict[str, int]:
    """Give each test file's milliseconds a test: the median of the runs that ran it.

    The median, rather than the mean, so that one run on a slow runner doesn't set a file's
    time. A file only some runs ran, as one added or removed between them, takes theirs.

    Args:
        runs: The runs.

    Returns:
        Each file any of them ran, in order, with its milliseconds.
    """
    each: defaultdict[str, list[float]] = defaultdict(list)
    for run in runs:
        for name, seconds in per_test(run.tests).items():
            each[name].append(seconds)
    return {name: round(1000 * statistics.median(each[name])) for name in sorted(each)}


def text(times: Mapping[str, int], runs: Sequence[Run]) -> str:
    """Write the table: its header, which names the runs, then each file's milliseconds a test.

    Args:
        times: Each file's milliseconds, from :func:`table`.
        runs: The runs it was made from.

    Returns:
        The table, as TOML.
    """
    named = [f"{run.id} ({run.commit[:7]})" for run in runs]
    listed = ", ".join(named[:-1]) + " and " + named[-1] if len(named) > 1 else named[0]
    paragraphs = [
        textwrap.fill(
            paragraph,
            width=100,
            initial_indent="# ",
            subsequent_indent="# ",
            break_long_words=False,
            break_on_hyphens=False,
        )
        for paragraph in HEADER.format(runs=listed).split("\n\n")
    ]
    lines = [f"{json.dumps(name)} = {milliseconds}" for name, milliseconds in times.items()]
    return "\n#\n".join(paragraphs) + "\n" + "\n".join(lines) + "\n"


def gh(*arguments: str) -> str:
    """Run gh, GitHub's command line, in the repository, and give what it prints.

    Args:
        *arguments: Its arguments.

    Returns:
        What it printed.

    Raises:
        SystemExit: If gh isn't installed, or fails.
    """
    path = shutil.which("gh")
    if path is None:
        raise SystemExit("this needs gh, GitHub's command line: https://cli.github.com")
    result = subprocess.run(  # noqa: S603 - gh, with the arguments this script gives it
        [path, *arguments], capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        raise SystemExit(f"gh {' '.join(arguments)}: {result.stderr.strip()}")
    return result.stdout


def fetch(run: str) -> Run:
    """Read the times of a CI run's tests from its test jobs' logs, through gh.

    Args:
        run: The run's id.

    Returns:
        The run.

    Raises:
        SystemExit: If it has no test jobs, one of them didn't pass, so that its times may stop
            short, or one's log doesn't list every test's times.
    """
    shown = json.loads(gh("run", "view", run, "--json", "headSha,jobs"))
    jobs = [job for job in shown["jobs"] if job["name"].startswith("test (")]
    if not jobs:
        raise SystemExit(f"run {run} has no test jobs")
    if failed := [job["name"] for job in jobs if job["conclusion"] != "success"]:
        raise SystemExit(f"run {run}: {', '.join(failed)} didn't pass")
    tests: dict[str, float] = {}
    for job in jobs:
        try:
            tests |= read_log(gh("run", "view", "--job", str(job["databaseId"]), "--log"))
        except ValueError as error:
            raise SystemExit(f"run {run}: {job['name']}'s log: {error}") from error
    return Run(run, shown["headSha"], tests)


def main(arguments: Sequence[str] | None = None) -> None:
    """Write the table from the runs the command line names.

    Args:
        arguments: The command line's arguments, without the script's name; None for this
            process's own.
    """
    parser = argparse.ArgumentParser(
        description="Make tests/durations.toml again from the times CI's test jobs list."
    )
    parser.add_argument(
        "runs", nargs="+", metavar="RUN", help="a CI run's id, whose test jobs all passed"
    )
    runs = [fetch(run) for run in parser.parse_args(arguments).runs]
    times = table(runs)
    TABLE.write_text(text(times, runs))
    print(f"{TABLE}: {len(times)} test files, from {len(runs)} runs")


if __name__ == "__main__":
    main()
