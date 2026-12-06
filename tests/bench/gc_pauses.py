"""The UI thread's full collections, timed in a process of its own (#115), for the benchmark in
:mod:`tests.bench.test_gc_bench`.

A full collection walks every object the garbage collector tracks, and its pause falls on the
UI thread, in whatever callback is running. The app runs here as a run of ``mail-archive`` has
it, with nothing else in the process: in pytest's, a collection would walk pytest's own objects
too, about 100,000 of them, nearly as many as the app's own at the start.

The mailbox is made for it, on the fake server: one account, whose INBOX holds a note on its
own, newest, so that the app opens on it; a conversation of :data:`LONG` messages; and
:data:`OTHERS` conversations of :data:`LENGTH`, older. Each reply quotes the one before it and
ends with a signature. The app's moments, each once all it was asked to read has arrived and
is drawn:

- ``start``: the main screen, on the note;
- ``open``: the long conversation in the reader, every body arrived;
- ``left``: the list's cursor moved on, to the next conversation; these three are #115's;
- ``read``: the long conversation again, ``k`` pressed from its newest message to its first,
  as someone reading it all would, which fills the most cards (#114, #133);
- ``read, left``: the cursor moved on from it again.

At each, a first full collection frees what garbage there is, timed on its own; then
:data:`RUNS` more are timed, each walking what is alive then and nothing else, which is the
measure, and before each the reference the thread benches scale their bounds by
(:class:`tests.bench.tooling.Reference`), so that a load that comes and goes meets both (#274).
Times are the UI thread's own CPU time. The collections that came on their own between the
moments are timed too.

Usage: ``python -m tests.bench.gc_pauses ROOT [--untuned] [--summary]``. It makes the mailbox
in ROOT, an empty directory, and prints what it timed as one line of JSON, or with
``--summary`` as lines to read. ``--untuned`` runs the app as it was before #115, freezing
nothing, for the comparison. HOME and the XDG dirs point into ROOT, the keychain is one that
refuses every use, and the vault reads no ``/etc/fstab``.
"""

import asyncio
import dataclasses
import gc
import json
import os
import statistics
import sys
import threading
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from mail_archive.backends import Backends
from mail_archive.config import load_config
from mail_archive.core import vault as vault_module
from mail_archive.core.db import CACHE, CACHE_FILE, connect
from mail_archive.core.imap import ImapConnectionError
from mail_archive.core.sync import sync_account
from mail_archive.demo.fake_server import FakeImapServer
from mail_archive.demo.mailbox import MemoryPasswords
from mail_archive.tui.app import MailArchiveApp
from mail_archive.tui.widgets.message_list import MessageList
from mail_archive.tui.widgets.reader import ReaderPane
from mail_archive.tui.widgets.thread import ThreadView
from tests.bench.tooling import Reference
from tests.messages import crlf
from tests.tui.helpers import NOW, SIZE, settle

#: How many messages the long conversation holds, and each of the others.
LONG, LENGTH = 100, 6

#: How many other conversations there are: for the memory benchmark, a first to open and leave,
#: then 51 more, so that 50 are left after it.
OTHERS = 52

#: The account's own address.
ME = "tobias@example.org"

#: When the long conversation's first message arrived; the others are older.
START = datetime(2026, 6, 1, 9, 0, tzinfo=UTC)

#: How many full collections are timed at each moment.
RUNS = 5


def reply(topic: str, number: int, start: datetime) -> bytes:
    """A conversation's message of a number, an hour after the one before it, the first at a
    start: the first asks, and each after replies to the one before, quoting it; every one ends
    with a signature."""
    me = number % 2 == 1
    name, address = ("Tobias Klein", ME) if me else ("Dana Ortiz", "dana@example.com")
    lines = [
        f"Date: {(start + timedelta(hours=number)).strftime('%a, %d %b %Y %H:%M:%S +0000')}",
        f"From: {name} <{address}>",
        f"To: {'dana@example.com' if me else ME}",
        f"Subject: {'Re: ' if number else ''}The {topic} plans",
        f"Message-ID: <{topic}-{number}@example.com>",
    ]
    if number:
        lines.append(f"References: <{topic}-0@example.com> <{topic}-{number - 1}@example.com>")
        lines.append(f"In-Reply-To: <{topic}-{number - 1}@example.com>")
    lines += [
        "MIME-Version: 1.0",
        "Content-Type: text/plain; charset=utf-8",
        "",
        f"Message {number} of the {topic} plans.",
        "We should settle it before the end of the month.",
        "",
    ]
    if number:
        lines += ["Someone wrote:", f"> Message {number - 1} of the {topic} plans.", ""]
    lines += ["-- ", name, ""]
    return crlf("\n".join(lines))


def made_server() -> FakeImapServer:
    """The fake server with the mailbox: the note, newest, the long conversation, then the
    others, each a day older than the one before."""
    server = FakeImapServer()
    topics = [("harbor", LONG, START)]
    topics += [(f"orchard{n}", LENGTH, START - timedelta(days=n + 1)) for n in range(OTHERS)]
    for topic, length, start in topics:
        for number in range(length):
            when = start + timedelta(hours=number)
            server.add_message("INBOX", reply(topic, number, start), internal_date=when)
    note = crlf(
        f"Date: Mon, 05 Oct 2026 08:00:00 +0000\nFrom: Sam Lee <sam@example.com>\nTo: {ME}\n"
        "Subject: A note\nMessage-ID: <note@example.com>\nMIME-Version: 1.0\n"
        "Content-Type: text/plain; charset=utf-8\n\nA note on its own.\n"
    )
    server.add_message("INBOX", note, internal_date=START + timedelta(days=30))
    return server


def _no_writes(account: object, *, password: str) -> object:
    """Refuse a writable session: the benchmark only reads (D9, invariant 7)."""
    raise ImapConnectionError("the GC benchmark has no session that writes")


def made_backends(root: Path, server: FakeImapServer) -> Backends:
    """A run's backends on the fake server, with its config file and app data dir, synced.

    Args:
        root: Where they go; it must not exist.
        server: The server.

    Returns:
        The backends.
    """
    root.mkdir()
    config = root / "config.toml"
    config.write_text(
        f'vault = "{root / "vault"}"\n\n[[accounts]]\nid = "work"\nname = "Work"\n'
        f'email = "{ME}"\nhost = "imap.example.org"\n'
    )
    config.chmod(0o600)
    backends = Backends(
        config_path=config,
        default_vault=root / "vault",
        config_required=True,
        data_dir=root / "data",
        open_session=lambda account, **_: server.connect(),
        open_writable_session=_no_writes,  # type: ignore[arg-type]
        read_password=lambda account: "",
        describe_server=lambda account: "the benchmark's fake server",
        passwords=MemoryPasswords(),
        check_mounts=False,
    )
    backends.data_dir.mkdir(mode=0o700)
    with closing(connect(backends.data_dir / CACHE_FILE, CACHE)) as cache:
        with server.connect() as session:
            if not sync_account(session, cache, "work").swept:
                raise RuntimeError("the mailbox's sync didn't sweep")
    return backends


def app_of(backends: Backends) -> MailArchiveApp:
    """The app on the backends, with the tests' clock and UTC dates, no live updates, and
    ``mark_read_on_open`` off (#9), so that opening a conversation times a collection and not a
    write job."""
    config = load_config(backends.config_path, default_vault=backends.default_vault, required=True)
    config = dataclasses.replace(config, mark_read_on_open=False)
    return MailArchiveApp(backends, config, now=lambda: NOW, tz=UTC, live=False)


def conversation_rows(app: MailArchiveApp, length: int) -> list[int]:
    """The list's rows that are conversations of a length, from the top."""
    messages = app.query_one(MessageList)
    return [
        index
        for index in range(messages.rows)
        if (row := messages.row_at(index)) is not None and row.messages == length
    ]


def untune() -> None:
    """Run the app as before #115, freezing nothing."""
    MailArchiveApp._freeze = lambda self: None  # type: ignore[method-assign]


def referenced(reference: Reference) -> None:
    """Run the reference once, with collection held off, as the thread benches time it: an
    automatic collection is no part of its work (#274). Its work leaves no garbage for the
    collection after it to free."""
    enabled = gc.isenabled()
    gc.disable()
    try:
        reference.run()
    finally:
        if enabled:
            gc.enable()


async def timed(backends: Backends) -> dict[str, Any]:
    """Run the app through its moments, timing the UI thread's full collections at each.

    Returns:
        For each moment, how many objects a collection walked and how many were frozen, how
        many the first collection found to be garbage, and the time of that collection, of
        each after it and of the reference run before each of those, in seconds; and the time
        of each collection that came on its own, with its generation.
    """
    found: dict[str, Any] = {"moments": {}, "own": []}
    began: list[float] = []
    timing = False  # Whether the collections under way are the timed ones.

    def collection(phase: str, info: dict[str, int]) -> None:
        if threading.current_thread() is not threading.main_thread() or timing:
            return
        if phase == "start":
            began.append(time.thread_time())
        elif began:
            found["own"].append((info["generation"], time.thread_time() - began.pop()))

    def moment(name: str) -> None:
        nonlocal timing
        timing = True
        try:
            started = time.thread_time()
            garbage = gc.collect()
            first = time.thread_time() - started
            runs = []
            reference = Reference()
            for _ in range(RUNS):
                referenced(reference)  # Between the collections: a load meets both.
                started = time.thread_time()
                gc.collect()
                runs.append(time.thread_time() - started)
            found["moments"][name] = {
                "objects": len(gc.get_objects()),
                "frozen": gc.get_freeze_count(),
                "garbage": garbage,
                "first": first,
                "runs": runs,
                "reference": reference.runs,
            }
        finally:
            timing = False

    app = app_of(backends)
    async with app.run_test(size=SIZE) as pilot:
        await settle(pilot, seconds=60)
        moment("start")
        gc.callbacks.append(collection)
        try:
            messages = app.query_one(MessageList)
            view = app.query_one(ReaderPane).query_one(ThreadView)
            long = conversation_rows(app, LONG)[0]

            async def to_row(index: int) -> None:
                messages.move_to(index)
                await settle(pilot, seconds=120)

            await to_row(long)
            if len(view.rows) != LONG or view.current != LONG - 1:
                raise RuntimeError(f"the long conversation shows {len(view.rows)} messages")
            moment("open")
            await to_row(long + 1)
            moment("left")
            await to_row(long)
            await pilot.press("l")
            for place in reversed(range(LONG - 1)):
                app.simulate_key("k")
                for _ in range(5_000):
                    await asyncio.sleep(0.001)
                    if view.current == place and view.current_card is not None:
                        break
            await settle(pilot, seconds=120)
            if view.current != 0:
                raise RuntimeError(f"k stopped at message {view.current}")
            moment("read")
            await pilot.press("h")
            await to_row(long + 1)
            moment("read, left")
        finally:
            gc.callbacks.remove(collection)
    return found


def main(argv: list[str]) -> int:
    """Make the mailbox, run the app through its moments, and print what was timed.

    Args:
        argv: The directory to make the mailbox in, and ``--untuned`` for the app as before
            #115.

    Returns:
        0 once it has printed the timings.
    """
    import keyring
    import keyring.backends.fail

    root = Path(argv[0])
    # Nothing here reaches the user's own config, data, keychain or /etc/fstab.
    for name in ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        os.environ[name] = str(root / name.lower())
    keyring.set_keyring(keyring.backends.fail.Keyring())
    vault_module._FSTAB = root / "etc" / "fstab"
    if "--untuned" in argv[1:]:
        untune()
    backends = made_backends(root / "mailbox", made_server())
    found = asyncio.run(timed(backends))
    found["python"] = sys.version
    found["tuned"] = "--untuned" not in argv[1:]
    print("\n".join(summary(found)) if "--summary" in argv[1:] else json.dumps(found))
    return 0


def reference_of(found: dict[str, Any]) -> Reference:
    """The reference as a run timed it, at all its moments together."""
    runs = [run for moment in found["moments"].values() for run in moment["reference"]]
    return Reference(runs=runs)


def summary(found: dict[str, Any]) -> list[str]:
    """Say what a run timed, a line for each moment, with the reference's median there, then the
    collections that came on their own, and the reference at all the moments together."""
    lines = []
    for name, moment in found["moments"].items():
        runs = moment["runs"]
        lines.append(
            f"{name:<10} {moment['objects']:>8,} objects walked, {moment['frozen']:>7,} frozen:"
            f" median {statistics.median(runs) * 1000:5.1f} ms, longest {max(runs) * 1000:5.1f} ms"
            f" (the first {moment['first'] * 1000:5.1f} ms, freeing {moment['garbage']:,});"
            f" the reference {statistics.median(moment['reference']) * 1000:.2f} ms"
        )
    by_generation: dict[int, list[float]] = {}
    for generation, spent in found["own"]:
        by_generation.setdefault(generation, []).append(spent)
    for generation, runs in sorted(by_generation.items()):
        lines.append(
            f"on their own, generation {generation}: {len(runs):4} collections, longest"
            f" {max(runs) * 1000:5.1f} ms, {sum(runs) * 1000:5.0f} ms in all"
        )
    lines.append(reference_of(found).said())
    return lines


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
