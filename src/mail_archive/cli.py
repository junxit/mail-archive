"""Command-line entry point for ``mail-archive``.

With no command it opens the TUI. The commands work without it, for scripts and quick changes.
Exit codes: 0 on success, 1 on an error, 2 on a usage error, and 130 when interrupted. For
``sync``, ``archive`` and ``import`` (docs/PLAN.md §8), 2 means they finished but something
failed; for ``export``, that a vault file couldn't be read; for
``doctor``, that it found a problem; for ``rebuild-index``, that it left a file out, a
record's file is missing or changed, or the vault holds mail of an id the config neither lists
nor has retired; and for ``bin purge``, that an entry due couldn't be deleted. ``search``
exits 0 whether or not anything matches, and 2 when the query can't be read. ``send`` and
``outbox retry`` exit 2 when a message was sent but not filed, and 1 when it wasn't sent, or
may have been, Ctrl-C after the countdown included; ``send`` exits 130 only when Ctrl-C
cancelled the message during it (#18). A ``--demo`` run
that SIGTERM or SIGHUP stops ends by that signal once its demo is removed, as it would without
the demo, so a shell reports 143 or 129; so does the TUI, demo or not, once it has restored the
terminal.

Every string from a server or from mail, folder names, vault paths, subjects, senders and error
messages included, is printed through ``safe_line()``, which keeps it to one line
(docs/decisions.md, D20).

**What a run works on.** :func:`main` picks it once, as a :class:`~mail_archive.backends.Backends`,
and every command and the TUI reach the config file, the app data dir, the vault, passwords and
servers only through that: the user's own, or with ``--demo`` the demo mailbox's, made for the
run in a temporary directory that is removed when it ends (docs/decisions.md, D12).

Typical usage example:

    mail-archive                     # open the TUI
    mail-archive --demo              # open the TUI on the demo mailbox
    mail-archive --demo sync         # or run any command on it
    mail-archive --demo --demo-size 20000 --demo-seed 7 archive --account personal
    mail-archive --version
    mail-archive account add         # in a terminal, asks for each field
    mail-archive account add --email me@example.com    # and offers to look its server up
    mail-archive account add --preset gmail --id personal --email me@gmail.com
    mail-archive account list
    mail-archive account test personal
    mail-archive account remove personal
    mail-archive sync
    mail-archive sync --account personal --folder INBOX
    mail-archive archive --account work --folder INBOX --after 2024-01-01 --before 2025-01-01
    mail-archive export --mbox ~/Downloads/inbox.mbox --account work --folder INBOX
    mail-archive export --eml ~/Downloads/starred --view Starred
    mail-archive import mbox ~/Downloads/Takeout/Mail/Inbox.mbox --name takeout
    mail-archive import eml ~/gmail-archiver/emails --name gmail-archiver
    mail-archive search 'from:ines "lunch on friday" -is:read'
    mail-archive doctor
    mail-archive rebuild-index
    mail-archive bin list            # what was removed from the vault, oldest first
    mail-archive bin restore 12
    mail-archive bin purge --older-than 7
    mail-archive smtp password work  # an SMTP server's password, saved in the keychain
    mail-archive send ~/Desktop/lunch.eml    # through the outbox, after the undo window
    mail-archive outbox list
    mail-archive outbox retry 3
    mail-archive outbox discard 3
"""

import argparse
import contextlib
import functools
import getpass
import logging
import re
import shutil
import signal
import sqlite3
import sys
import unicodedata
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import closing
from datetime import UTC, date, datetime, time, timedelta
from functools import partial
from pathlib import Path
from time import sleep
from typing import Literal, TextIO

from mail_archive import __version__
from mail_archive.autodetect import Found, Internet, Lookups, asked, describe, detect, domain_of
from mail_archive.backends import Backends
from mail_archive.config import (
    DEFAULT_PORTS,
    MAX_BIN_RETENTION_DAYS,
    PRESETS,
    TLS_MODES,
    Account,
    Config,
    ConfigError,
    FieldError,
    SmtpServer,
    add_account,
    check_account_field,
    config_path,
    data_dir,
    default_vault,
    load_config,
    make_account,
    remove_account,
    retirement_conflict,
    unused_color,
)
from mail_archive.core import bin as vault_bin
from mail_archive.core.bin import REASON_WORDS, BinCheck, BinError, Entry
from mail_archive.core.clearing import (
    Remover,
    deletes_by,
    no_trash,
    overridden_on_gmail,
    trash_folder,
    why_no_delete,
)
from mail_archive.core.conversations import update_indexed
from mail_archive.core.db import CACHE, CACHE_FILE, DatabaseError, is_corrupt, read_transaction
from mail_archive.core.db import connect as connect_database
from mail_archive.core.exchange import (
    ExchangeError,
    ExportProgress,
    ExportResult,
    ImportProgress,
    ImportResult,
    Kind,
    Quoting,
    export_eml,
    export_mbox,
    listed_keys,
    run_import,
    start_import,
    vault_copies,
)
from mail_archive.core.imap import ImapError, ImapSession, WritableSession
from mail_archive.core.jobs import (
    ARCHIVE_DELETE,
    EXPUNGE,
    HASH,
    REFETCH,
    TRASH,
    ArchivePlan,
    ArchiveProgress,
    ArchiveResult,
    DeletePlan,
    DeleteResult,
    JobSummary,
    cancel_job,
    job_summaries,
    job_summary,
    load_job,
    plan_archive_delete,
    resume_job,
    run_archive,
    run_archive_delete,
    start_archive,
    start_archive_delete,
)
from mail_archive.core.links import Linked, LinkProgress, link_by_bytes, mark_renumbered
from mail_archive.core.listing import (
    Gathered,
    Matching,
    Source,
    account_folders,
    gathered,
    retired_folders,
)
from mail_archive.core.logs import configure_logging
from mail_archive.core.mime import read_document
from mail_archive.core.outbox import (
    OutboxError,
    OutboxMessage,
    State,
    discard,
    file_sent,
    forget_lock,
    is_held,
    note_problem,
    outbox_lock,
    outbox_message,
    outbox_messages,
    prepare,
    send_staged,
    stage,
)
from mail_archive.core.search import (
    BodyText,
    Hit,
    IndexProgress,
    QueryError,
    SearchResults,
    index_vault,
    parse_query,
    search,
)
from mail_archive.core.send import connect_smtp
from mail_archive.core.state import (
    BACKUP_GLYPH,
    GLYPHS,
    NAMES,
    Detail,
    Sweep,
    attach_vault,
    record_server_gone,
    sweeps,
)
from mail_archive.core.sync import (
    LOCK_DIR,
    FolderResult,
    FolderStarted,
    HeadersFetched,
    HeadersFetchedAgain,
    SyncAlreadyRunning,
    SyncEvent,
    account_lock,
    sync_account,
)
from mail_archive.core.text import safe_line
from mail_archive.core.vault import (
    BIN,
    DB_FILE,
    MARKER,
    MOVE_ASIDE,
    Checked,
    RetiredAccount,
    Vault,
    VaultBusy,
    VaultError,
    _unreachable,
    archived_accounts,
    doctor,
    open_vault,
    rebuild_index,
    retired_accounts,
    vault_lock,
)
from mail_archive.core.views import views
from mail_archive.core.writes import flags_for_vault, owe_renames, renames_owed
from mail_archive.credentials import CredentialError, Keychain, get_password, get_smtp_password
from mail_archive.demo import (
    DEFAULT_SEED,
    DEFAULT_SIZE,
    MAX_SIZE,
    MIN_SIZE,
    DemoBuildError,
    check_size,
)

logger = logging.getLogger(__name__)


class _UsageError(Exception):
    """The command line asks for something that can't be done; exits with status 2."""


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser for the ``mail-archive`` command.

    Returns:
        The configured parser.
    """
    parser = argparse.ArgumentParser(
        prog="mail-archive",
        description=(
            "A terminal mail client that keeps every message as a plain .eml file. "
            "With no command, it opens the TUI."
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="log at DEBUG level, with email addresses shown instead of hashed",
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help=(
            "run the command, or the TUI, on a demo mailbox: made-up mail in two accounts on "
            "in-memory servers, with a vault of its own, all deleted when the run ends. Your own "
            "config, data, vault and keychain are never touched"
        ),
    )
    parser.add_argument(
        "--demo-size",
        metavar="N",
        type=_demo_size,
        help=(
            f"how many messages the demo mailbox holds, from {MIN_SIZE:,} to {MAX_SIZE:,} "
            f"(default: {DEFAULT_SIZE:,})"
        ),
    )
    parser.add_argument(
        "--demo-seed",
        metavar="S",
        type=int,
        help=(
            "which demo mailbox: the same seed always gives the same mail "
            f"(default: {DEFAULT_SEED})"
        ),
    )
    commands = parser.add_subparsers(dest="command", metavar="COMMAND", title="commands")

    account = commands.add_parser(
        "account",
        help="add, list or remove mail accounts",
        description="Manage the mail accounts in the config file.",
    )
    actions = account.add_subparsers(
        dest="action", metavar="ACTION", title="actions", required=True
    )

    add = actions.add_parser(
        "add",
        help="add an account",
        description=(
            "Add an account. In a terminal it asks for anything not given as an option; "
            "otherwise the defaults apply. For a custom provider without --host, it first "
            "offers to look the address's server up, asking the Mozilla ISPDB, the domain's "
            "autoconfig server and DNS, and offers what it finds as the answers. The password "
            "is read with a hidden prompt and kept in the keychain, unless --password-cmd is "
            "given."
        ),
    )
    add.add_argument("--preset", choices=list(PRESETS), help="the provider (default: custom)")
    add.add_argument(
        "--id",
        help=(
            "a permanent id: lowercase letters, digits and hyphens. It names the account's "
            "folders in the vault, so it can't change once mail is archived"
        ),
    )
    add.add_argument("--name", help="the name to show (default: the provider's name, or the id)")
    add.add_argument("--email", help="the account's email address")
    add.add_argument("--host", help="the IMAP server (set by --preset)")
    add.add_argument("--tls", choices=TLS_MODES, help="implicit TLS (the default) or STARTTLS")
    add.add_argument("--port", type=int, help="the IMAP port (default: 993, or 143 for STARTTLS)")
    add.add_argument("--username", help="the IMAP login (default: the email address)")
    add.add_argument("--color", help="the account's color, as #rrggbb")
    add.add_argument(
        "--password-cmd",
        metavar="COMMAND",
        help="get the password by running COMMAND, without a shell, instead of from the keychain",
    )
    add.set_defaults(handler=_account_add)

    listing = actions.add_parser(
        "list", help="list the accounts", description="List the accounts. Passwords never show."
    )
    listing.set_defaults(handler=_account_list)

    remove = actions.add_parser(
        "remove",
        help="remove an account",
        description=(
            "Remove an account from the config file, and its password from the keychain. An "
            "account whose mail is in the vault keeps it there, and its id is retired: adding "
            "an account with that id again, for the same user on the same server, carries on "
            "with that mail."
        ),
    )
    remove.add_argument("id", help="the account's id")
    remove.set_defaults(handler=_account_remove, check=_named_account)

    test = actions.add_parser(
        "test",
        help="log in to an account's server and report what it offers",
        description=(
            "Log in to each account's IMAP server, or to the one named, and report its "
            "capabilities and how many folders it has. Nothing on the server changes."
        ),
    )
    test.add_argument("id", nargs="?", help="the account's id (default: every account)")
    test.set_defaults(handler=_account_test, check=_named_account)

    sync = commands.add_parser(
        "sync",
        help="update the header cache from the server",
        description=(
            "Bring the local header cache up to date with each account's folders. It only reads "
            "the server, never changing anything there. Exits 0 when everything synced, 2 when "
            "it finished but something failed, 1 when nothing could be synced, and 130 when "
            "interrupted."
        ),
    )
    sync.add_argument("--account", metavar="A", help="sync only this account (default: every one)")
    sync.add_argument(
        "--folder",
        metavar="F",
        help=(
            "sync only this folder; a sync of one folder never counts as a full sweep of the "
            "account, so it can't show a message as only in your vault"
        ),
    )
    sync.set_defaults(handler=_sync, check=_sync_accounts)

    archive = commands.add_parser(
        "archive",
        help="save an account's mail to the vault, as .eml files",
        description=(
            "Save the messages that the last sync found on the server to the vault, each as a "
            ".eml file holding exactly the bytes the server sent, checked by re-reading it. "
            "Mail already in the vault is left alone, and nothing on the server changes. Mail "
            "you removed from your vault is left alone too, and counted, while the server still "
            "has it. On Gmail, each message is saved once, from All Mail, with its labels. "
            "An interrupted "
            "archive carries on where it stopped when run again. Exits 0 when everything was "
            "saved, 2 when it finished but something failed, 1 when nothing could be saved, "
            "and 130 when interrupted."
        ),
    )
    archive.add_argument("--account", metavar="A", required=True, help="the account to archive")
    archive.add_argument(
        "--folder",
        metavar="F",
        help="only this folder (default: every folder that sync covers)",
    )
    archive.add_argument(
        "--after",
        metavar="D",
        type=_day,
        help="only mail the server received on or after this day, written YYYY-MM-DD",
    )
    archive.add_argument(
        "--before",
        metavar="D",
        type=_day,
        help="only mail the server received before this day, written YYYY-MM-DD",
    )
    archive.set_defaults(handler=_archive, check=_archive_account)

    export = commands.add_parser(
        "export",
        help="write a folder's or a view's vault mail to an MBOX file or .eml files",
        description=(
            "Write the vault's copies of a folder's mail, or of what a saved view finds, to a "
            "new MBOX file, oldest first, or to .eml files named YYYY-MM-DD subject.eml. The "
            "MBOX uses mboxrd quoting and LF line endings, and each message's From line gives "
            "the day the server received it; each .eml file holds the vault file's bytes "
            "exactly. Mail that isn't in the vault is counted and left out, and nothing is ever "
            "replaced: a taken .eml name gets a number. Exits 0 when every message in the vault "
            "was written, 2 when a vault file couldn't be read, 1 on an error, and 130 when "
            "interrupted, which leaves no MBOX file."
        ),
    )
    written = export.add_mutually_exclusive_group(required=True)
    written.add_argument("--mbox", metavar="FILE", type=Path, help="write one new MBOX file")
    written.add_argument(
        "--eml",
        metavar="DIR",
        type=Path,
        help="write .eml files into this directory, made if it isn't there",
    )
    export.add_argument("--account", metavar="A", help="the folder's account")
    export.add_argument("--folder", metavar="F", help="export this folder of --account's")
    export.add_argument("--view", metavar="NAME", help="export what this saved view finds")
    export.set_defaults(handler=_export, check=_export_usage)

    importing = commands.add_parser(
        "import",
        help="bring mail into the vault from an MBOX file or a directory of .eml files",
        description=(
            "Bring mail into the vault that exists only here: from an MBOX file, such as Google "
            "Takeout's, or from a directory of .eml files, at any depth. Each source's mail "
            "goes into Local/Imported/<name>/ in the vault, one file for the same bytes, dated "
            "by its MBOX From line, else its Date header, else the file's time. An interrupted "
            "import carries on where it stopped when run again, and importing the same source "
            "again adds nothing. Exits 0 when every message was imported, 2 when it finished "
            "but something failed, 1 when it couldn't finish, and 130 when interrupted."
        ),
    )
    sources = importing.add_subparsers(
        dest="kind", metavar="KIND", title="what to import", required=True
    )
    from_mbox = sources.add_parser(
        "mbox", help="an MBOX file", description="Import the messages of an MBOX file."
    )
    from_mbox.add_argument("path", metavar="FILE", type=Path, help="the MBOX file")
    from_mbox.add_argument(
        "--mboxo",
        action="store_true",
        help=(
            "read the file as mboxo, which quoted only lines starting 'From ', rather than "
            "mboxrd; a line that read '>From ' before it was quoted then loses its '>'"
        ),
    )
    from_eml = sources.add_parser(
        "eml",
        help="a directory of .eml files",
        description=(
            "Import the .eml files in a directory and the directories below it, such as "
            "gmail-archiver's emails/ tree. Hidden files and symbolic links are left out."
        ),
    )
    from_eml.add_argument("path", metavar="DIR", type=Path, help="the directory")
    for source in (from_mbox, from_eml):
        source.add_argument(
            "--name",
            metavar="NAME",
            help=(
                "what to call the source, which names its directory under Local/Imported/ "
                "(default: the file's name less .mbox, or the directory's)"
            ),
        )
        source.set_defaults(handler=_import_mail)

    clear = commands.add_parser(
        "archive-delete",
        help="archive a folder's mail, verify each copy, then take the mail off the server",
        description=(
            "Save a folder's messages that the last sync found on the server to the vault, as "
            "archive does, check each vault copy by re-reading it from the disk, then take the "
            "messages off the server: to its Trash, where they still count as on the server, or "
            'for good where the account sets server_delete = "expunge". Nothing leaves the '
            "server without a copy verified in the vault, mail you removed from your vault "
            "stays on the server, and on Gmail, deleting moves mail from All Mail to Trash. "
            "Every step is journaled, so an interrupted run carries on when run again, or with "
            "mail-archive jobs resume ID. Exits 0 when everything was taken off the server, 2 "
            "when it finished but something failed, 1 when nothing could be done, and 130 when "
            "interrupted."
        ),
    )
    clear.add_argument("--account", metavar="A", required=True, help="the account")
    clear.add_argument(
        "--folder",
        metavar="F",
        required=True,
        help="the folder, as sync lists it; on Gmail, All Mail",
    )
    clear.add_argument(
        "--after",
        metavar="D",
        type=_day,
        help="only mail the server received on or after this day, written YYYY-MM-DD",
    )
    clear.add_argument(
        "--before",
        metavar="D",
        type=_day,
        help="only mail the server received before this day, written YYYY-MM-DD",
    )
    clear.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "say what it would do, and change nothing: counts by state, and the size on the "
            "server; it only reads from the server"
        ),
    )
    clear.add_argument(
        "--verify",
        choices=[REFETCH],
        help="also fetch each message again, and compare it with its vault copy, before deleting",
    )
    clear.set_defaults(handler=_archive_delete, check=_archive_account)

    jobs = commands.add_parser(
        "jobs",
        help="list the jobs, or resume or cancel one",
        description=(
            "List the active jobs, and the latest that finished, each with its id, kind, "
            "account, state, and how many of its messages are at each step. An archive or "
            "archive & delete that a crash, Ctrl-C or a lost connection stopped stays active, "
            "and resume carries it on; cancel stops it for good, keeping what it did."
        ),
    )
    job_actions = jobs.add_subparsers(dest="action", metavar="ACTION", title="actions")
    jobs.set_defaults(handler=_jobs_list)
    resume = job_actions.add_parser(
        "resume",
        help="carry an active job on from where it stopped",
        description=(
            "Carry an active job on from where it stopped: an archive with its own selection, "
            "an archive & delete with the items it has, in the mode it was started in. Exits "
            "as archive and archive-delete do."
        ),
    )
    resume.add_argument("id", type=_job_id, help="the job's id, as jobs shows it")
    resume.set_defaults(handler=_jobs_resume)
    cancel = job_actions.add_parser(
        "cancel",
        help="stop an active job for good",
        description=(
            "Stop an active job for good: it never runs again. What it archived stays in the "
            "vault, and mail it hadn't taken off the server stays there."
        ),
    )
    cancel.add_argument("id", type=_job_id, help="the job's id, as jobs shows it")
    cancel.set_defaults(handler=_jobs_cancel)

    finder = commands.add_parser(
        "search",
        help="search every message, offline",
        # Abbreviations off: a query term after an option's prefix would be taken for its value.
        allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            "Search the mail the last sync found and the mail in the vault, without the "
            "network, newest first. Each message shows the day the server received it, its "
            "account and folder, where it lives, its sender and its subject. The matches of "
            "one conversation show together, indented below a line for it, as the TUI's list "
            "shows its row: when its newest match was received, its account, who wrote it, "
            "how many messages it holds, and its subject; --flat shows one message a line "
            "instead. Every term must match, and a term matches inside words, ignoring case "
            "and accents. Archived mail not yet indexed is indexed first, and threaded into "
            "its conversations.\n\n"
            '  word, "a phrase"      anywhere: subject, names, addresses, body\n'
            "  from:, to:, subject:  in that field; to: covers Cc too\n"
            "  has:attachment        is:unread, is:read, is:starred\n"
            "  state:server          server only (also vault, only and backup)\n"
            "  in:FOLDER             a folder; inbox, sent, trash, junk... or a Gmail label\n"
            "  after:YYYY-MM-DD      received that day or later; before: is before the day\n"
            "  -term                 leave out what the term matches\n\n"
            "Quote the whole query in the shell when it holds spaces or quotes, as in: "
            "mail-archive search 'from:ines \"lunch on friday\"'. Bodies are searched for "
            "terms of three characters or more."
        ),
    )
    # "*", so that a missing query gets search's own error, which says how to write one.
    finder.add_argument("query", nargs="*", metavar="QUERY", help="what to find")
    finder.add_argument(
        "--account", metavar="A", help="search only this account (default: every one)"
    )
    finder.add_argument(
        "--limit",
        metavar="N",
        type=int,
        default=50,
        help="show at most N messages, the newest (default: 50)",
    )
    finder.add_argument(
        "--flat",
        action="store_true",
        help=(
            "show one message a line, newest first, never gathered into conversations, for "
            "scripts (default: a conversation's matches together, below a line for it)"
        ),
    )
    finder.set_defaults(handler=_search)

    check = commands.add_parser(
        "doctor",
        help="check every vault file against the vault's records",
        description=(
            "Re-read every file in the vault, and check it against vault.db: report files that "
            "are missing, whose bytes have changed, or that vault.db doesn't know, and folder "
            "directories renamed since. The vault bin, .bin/, is left out of that, and listed "
            "after it, with any of its files that are missing, changed or not in vault.db. "
            "Nothing changes. Exits 0 when it finds no problem, and 2 when it finds one."
        ),
    )
    check.set_defaults(handler=_doctor)

    rebuild = commands.add_parser(
        "rebuild-index",
        help="rebuild the vault's records from its files",
        description=(
            "Rebuild vault.db's records from the vault's files, such as after vault.db was "
            "lost. It keeps what the files can't tell, such as when each was archived, from "
            "the records it has, and never deletes one: a file that is gone keeps its record, "
            "marked missing, and a file whose bytes changed keeps the checksum of the bytes "
            "the server sent. The files themselves never change. Then it records again each "
            "entry of the vault bin that vault.db lacks, from the record beside its file in "
            ".bin/, and names any whose record can't be read. Retired ids are kept only in "
            "vault.db, so it names each account the vault holds mail of that the config file "
            "neither lists nor has retired, and how to retire it again. Exits 0 when every file "
            "was indexed, every record's file is there, unchanged, every entry of the bin was "
            "recorded again, and every such account is listed or retired, and 2 otherwise."
        ),
    )
    rebuild.set_defaults(handler=_rebuild_index)

    bin_command = commands.add_parser(
        "bin",
        help="list, restore or purge what was removed from the vault",
        description=(
            "The vault bin, .bin/ in the vault, holds what leaves the vault: mail removed from "
            "it, superseded draft revisions, and copies of deleted mail. Each waits there for "
            "bin_retention_days (30 by default), then the TUI purges it as it starts."
        ),
    )
    bin_actions = bin_command.add_subparsers(
        dest="action", metavar="ACTION", title="actions", required=True
    )
    bin_list = bin_actions.add_parser(
        "list",
        help="list what the vault bin holds",
        description=(
            "List what the vault bin holds, oldest first: each entry's id, when it was removed, "
            "why, its size, when it may be purged, its sender and subject, and the path it had "
            "in the vault. Nothing changes."
        ),
    )
    bin_list.set_defaults(handler=_bin_list)
    bin_restore = bin_actions.add_parser(
        "restore",
        help="put an entry back where it was in the vault",
        description=(
            "Put an entry of the vault bin back where it was in the vault, byte for byte, with "
            "its record, and its links to the folders it was archived from. It refuses, and "
            "changes nothing, while the vault holds the message again, as after it was "
            "archived again."
        ),
    )
    bin_restore.add_argument("id", type=_entry_id, help="the entry's id, as bin list shows it")
    bin_restore.set_defaults(handler=_bin_restore)
    bin_purge = bin_actions.add_parser(
        "purge",
        help="delete what has waited long enough",
        description=(
            "Delete for good the entries of the vault bin removed at least D days ago: "
            "bin_retention_days in the config file (30 by default) unless --older-than says. "
            "--older-than 0 empties the bin. Exits 0 when it deleted every entry due, and 2 "
            "when one couldn't be deleted."
        ),
    )
    bin_purge.add_argument(
        "--older-than",
        metavar="D",
        type=_days,
        help="purge the entries removed at least D days ago (default: bin_retention_days)",
    )
    bin_purge.set_defaults(handler=_bin_purge)
    _add_sending(commands)
    return parser


def _add_sending(commands: argparse._SubParsersAction) -> None:
    """Add the commands that send mail (#18): send, outbox and smtp."""
    sending = commands.add_parser(
        "send",
        help="send an .eml file through the outbox",
        description=(
            "Send a message from an .eml file. Its From must be the address of an identity in "
            "the config file, which names the SMTP server and the account. The message is "
            "staged in the account's outbox in the vault first, Local/<account>/Outbox/, with a "
            "Message-ID and a Date added if it has none; after undo_send_seconds (15 by "
            "default) it is sent, unless Ctrl-C cancels it first, and then added to the "
            "account's Sent folder, which Gmail does itself when its own SMTP server sent it. "
            "Bcc recipients get it, but no Bcc "
            "field goes out; the Sent copy and the vault's keep it. Exits 0 once the message is "
            "sent and filed; 1 if it wasn't sent, or may have been, as when the connection was "
            "lost or Ctrl-C stopped it while it was on its way (the message says which); 2 if it "
            "was sent but not added to the Sent folder; and 130 if Ctrl-C cancelled it during "
            "the countdown."
        ),
    )
    sending.add_argument("file", type=Path, help="the message, as an .eml file")
    sending.set_defaults(handler=_send)

    outbox = commands.add_parser(
        "outbox",
        help="list, retry or discard what the outbox holds",
        description=(
            "The outbox holds every message mail-archive was asked to send, in the vault, "
            "Local/<account>/Outbox/. Nothing in it is sent unless you say so: a message that "
            "failed, or that a run stopped before sending, waits for retry or discard."
        ),
    )
    outbox_actions = outbox.add_subparsers(
        dest="action", metavar="ACTION", title="actions", required=True
    )
    outbox_list = outbox_actions.add_parser(
        "list",
        help="list the messages that weren't sent, or weren't filed",
        description=(
            "List the outbox's messages that wait for something, oldest first: each one's "
            "number, state, when it was staged, who it is to, its subject, and what to do with "
            "it. --all lists the sent and discarded ones too. Nothing changes."
        ),
    )
    outbox_list.add_argument(
        "--all", action="store_true", help="list the sent and discarded messages too"
    )
    outbox_list.set_defaults(handler=_outbox_list)
    outbox_retry = outbox_actions.add_parser(
        "retry",
        help="send a message that wasn't sent, or file one that was",
        description=(
            "Do what a message of the outbox still needs, at once: send one that failed or "
            "wasn't sent, then add it to the Sent folder; or add a sent one to the Sent folder. "
            "A message left sending, which may have been sent, is sent again only with --resend. "
            "Exits as send does: 0 once it is sent and filed, 1 if it wasn't sent, or may have "
            "been, and 2 if it was sent but not added to the Sent folder."
        ),
    )
    outbox_retry.add_argument(
        "id", type=_message_number, help="the message's number, as list shows it"
    )
    outbox_retry.add_argument(
        "--resend",
        action="store_true",
        help="send a message that may have been sent already, as mail-archive stopped while it "
        "was on its way",
    )
    outbox_retry.set_defaults(handler=_outbox_retry)
    outbox_discard = outbox_actions.add_parser(
        "discard",
        help="cancel a message that wasn't sent: its file goes to the vault bin",
        description=(
            "Discard a message of the outbox that wasn't sent, or may not have been: it won't "
            "be sent, and its file moves to the vault bin, as anything leaving the vault does."
        ),
    )
    outbox_discard.add_argument(
        "id", type=_message_number, help="the message's number, as list shows it"
    )
    outbox_discard.set_defaults(handler=_outbox_discard)

    smtp = commands.add_parser(
        "smtp",
        help="save an SMTP server's password",
        description="The SMTP servers in the config file, under [[smtp_servers]].",
    )
    smtp_actions = smtp.add_subparsers(
        dest="action", metavar="ACTION", title="actions", required=True
    )
    smtp_password = smtp_actions.add_parser(
        "password",
        help="save an SMTP server's password in the keychain",
        description=(
            "Ask for an SMTP server's password, hidden, and save it in the keychain, under the "
            "user smtp:NAME, replacing any saved before. A server with a password_cmd doesn't "
            "need one."
        ),
    )
    smtp_password.add_argument("name", help="the server's name, as [[smtp_servers]] gives it")
    smtp_password.set_defaults(handler=_smtp_password)


_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def _day(text: str) -> datetime:
    """Read a day, written YYYY-MM-DD, as the moment it starts in the local time zone (D18).

    Raises:
        argparse.ArgumentTypeError: If it isn't a day written that way.
    """
    try:
        if not _DAY.fullmatch(text):
            raise ValueError
        day = date.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} isn't a day written YYYY-MM-DD") from None
    return datetime.combine(day, time()).astimezone()


def _entry_id(text: str) -> int:
    """Read a vault bin entry's id, as ``bin list`` shows it."""
    if not text.isascii() or not text.isdigit() or int(text) < 1:
        raise argparse.ArgumentTypeError(f"{text!r} isn't an entry id, such as 12")
    return int(text)


def _job_id(text: str) -> int:
    """Read a job's id, as ``jobs`` shows it."""
    if not text.isascii() or not text.isdigit() or int(text) < 1:
        raise argparse.ArgumentTypeError(f"{text!r} isn't a job id, such as 3")
    return int(text)


def _message_number(text: str) -> int:
    """Read an outbox message's number, as ``outbox list`` shows it (#18)."""
    if not text.isascii() or not text.isdigit() or int(text) < 1:
        raise argparse.ArgumentTypeError(f"{text!r} isn't a message number, such as 3")
    return int(text)


def _days(text: str) -> int:
    """Read a number of days, from 0."""
    if not text.isascii() or not text.isdigit() or int(text) > MAX_BIN_RETENTION_DAYS:
        raise argparse.ArgumentTypeError(
            f"{text!r} isn't a number of days from 0 to {MAX_BIN_RETENTION_DAYS:,}"
        )
    return int(text)


def _demo_size(text: str) -> int:
    """Read ``--demo-size``: a whole number of messages that the demo mailbox can hold.

    Raises:
        argparse.ArgumentTypeError: If it isn't one.
    """
    try:
        return check_size(int(text))
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"{text!r} isn't a whole number from {MIN_SIZE:,} to {MAX_SIZE:,}"
        ) from None


#: search's own options, and whether each takes a value.
_SEARCH_OPTIONS = {
    "-h": False,
    "--help": False,
    "--account": True,
    "--limit": True,
    "--flat": False,
}

#: The most messages a search shows, whatever --limit says: more than any mailbox holds, so the
#: same as every match, and far below SQLite's largest integer, which a search's page and the
#: one more it reads, to tell whether more match, must fit in.
_MOST_HITS = 10**12


def _command_at(arguments: Sequence[str], parser: argparse.ArgumentParser) -> int | None:
    """Find where the command is among the arguments: the first that isn't an option, nor the
    value of an option before it that takes one.

    Args:
        arguments: The arguments.
        parser: The command line's parser, which says which options take a value.

    Returns:
        The command's place, or None when there's none.
    """
    takes_value = {
        option: action.nargs != 0
        for action in parser._actions  # noqa: SLF001 - argparse lists its options nowhere else
        for option in action.option_strings
    }
    place = 0
    while place < len(arguments):
        word = arguments[place]
        if word == "--" or word[:1] != "-":
            return None if word == "--" else place
        name = word.split("=", 1)[0]
        # An option's own name, else a unique prefix of a long option, as argparse allows.
        named = [name] if name in takes_value else []
        if not named and name.startswith("--"):
            named = [option for option in takes_value if option.startswith(name)]
        place += 2 if len(named) == 1 and takes_value[named[0]] and "=" not in word else 1
    return None


def _query_after_dashes(argv: Sequence[str], parser: argparse.ArgumentParser) -> list[str]:
    """Move a search's query after ``--``, so that argparse reads none of its terms as options.

    A negated term, such as ``-is:read``, looks like an option, and ``-has:attachment`` like
    ``-h``. After the search command, every argument but search's own options, and long
    options that argparse should refuse, is a query term, kept in order. The command is found
    past the options before it and their values, such as ``--demo-size 20000``.

    Args:
        argv: The arguments.
        parser: The command line's parser.

    Returns:
        The same arguments, a search's rearranged.
    """
    arguments = list(argv)
    command = _command_at(arguments, parser)
    if command is None or arguments[command] != "search":
        return arguments
    options: list[str] = []
    query: list[str] = []
    rest = iter(arguments[command + 1 :])
    for argument in rest:
        if argument == "--":
            query += rest
        elif argument in _SEARCH_OPTIONS:
            options.append(argument)
            value = next(rest, None) if _SEARCH_OPTIONS[argument] else None
            if value is not None:
                options.append(value)
        elif argument.startswith("--"):
            options.append(argument)  # Such as --limit=5, or an option that argparse refuses.
        else:
            query.append(argument)
    return [*arguments[: command + 1], *options, *(["--", *query] if query else [])]


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command line: a command, or the TUI when there is none.

    The TUI needs a terminal for the standard input, where it reads its keys: without one, the
    run makes nothing, a demo included, and exits with 2, as a usage error does (#137).

    Args:
        argv: Arguments to parse instead of ``sys.argv[1:]``.

    Returns:
        The process exit code.
    """
    parser = build_parser()
    args = parser.parse_args(_query_after_dashes(sys.argv[1:] if argv is None else argv, parser))
    if not args.demo and (args.demo_size is not None or args.demo_seed is not None):
        parser.error("--demo-size and --demo-seed need --demo")
    try:
        if args.command is None and not _reads_a_terminal():
            # Before the run makes anything, such as the demo, which takes seconds.
            raise _UsageError(
                "the TUI needs a terminal to read keys from, and the standard input isn't one; "
                "commands such as mail-archive sync don't need one"
            )
        with _backends(args) as backends:
            if args.command is None:
                return _open_tui(backends)
            return args.handler(args, backends)
    except _UsageError as error:
        print(f"mail-archive: error: {error}", file=sys.stderr)
        return 2
    except (VaultError, VaultBusy, BinError, ExchangeError, OutboxError) as error:
        print(f"mail-archive: error: {safe_line(str(error))}", file=sys.stderr)
        return 1
    except (ConfigError, CredentialError, OSError, DemoBuildError) as error:
        # Through safe_line() as well (D20): a message can quote what vault.db records, such as
        # a retired account's server, a path can hold a folder's name, and a demo that can't be
        # built says what its sync or archive reported.
        print(f"mail-archive: error: {safe_line(str(error))}", file=sys.stderr)
        return 1
    except (DatabaseError, sqlite3.Error) as error:
        print(f"mail-archive: error: database: {error}", file=sys.stderr)
        return 1
    except EOFError:
        print("\nmail-archive: error: input ended, so nothing was saved", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print(file=sys.stderr)
        return 130


@contextlib.contextmanager
def _backends(args: argparse.Namespace) -> Iterator[Backends]:
    """Set up what the run works on, logging included.

    It is the user's own config file, app data dir, vault, keychain and servers, or with
    ``--demo`` the demo mailbox's: made for this run in a new temporary directory, which is
    removed when the run ends, on Ctrl-C, SIGTERM or SIGHUP too (docs/decisions.md, D12). After
    SIGTERM or SIGHUP, once the directory is gone, the run ends by that signal; so does a run,
    demo or not, whose TUI stopped for one. This is the only place the two differ. A demo run
    checks the command's usage against the demo's config file before it builds the rest, which
    takes seconds.

    Yields:
        The run's backends.

    Raises:
        ConfigError: If the command names an account the demo doesn't have.
        _UsageError: If the command's options can't go together.
    """
    if not args.demo:
        backends = Backends(
            config_path=config_path(),
            default_vault=default_vault(),
            config_required=False,
            data_dir=data_dir(),
            open_session=open_session,
            open_writable_session=open_writable_session,
            read_password=get_password,
            describe_server=describe_server,
            passwords=Keychain(),
            lookups=Internet(),
            open_smtp=connect_smtp,
            read_smtp_password=get_smtp_password,
        )
        configure_logging(backends.data_dir, verbose=args.verbose)
        try:
            yield backends
        except SystemExit as error:  # The TUI stopped for a signal: end by it, as the demo does.
            _end_by_signal(error)
            raise
        return
    # Imported here, so that a run that isn't a demo doesn't pay for loading the demo mailbox,
    # with its generator and fake server.
    from mail_archive.demo.mailbox import temporary_demo

    size = DEFAULT_SIZE if args.demo_size is None else args.demo_size
    seed = DEFAULT_SEED if args.demo_seed is None else args.demo_seed
    print(_demo_notice(size, seed), file=sys.stderr)
    try:
        with temporary_demo(size=size, seed=seed) as demo:
            log = configure_logging(demo.backends.data_dir, verbose=args.verbose)
            try:
                demo.write_config()
                _check_usage(args, demo.backends)
                progress = _Progress(sys.stderr) if sys.stderr.isatty() else None
                try:
                    demo.build(progress=progress)
                finally:
                    if progress is not None:
                        progress.clear()
                yield demo.backends
            finally:
                # The log is in the demo's directory, which goes next: nothing may log to it after.
                logging.getLogger().removeHandler(log)
                log.close()
    except SystemExit as error:
        # A SIGTERM or SIGHUP, which temporary_demo() raised as this so that its directory would
        # be removed, as it now is, or which stopped the TUI. The run ends by the signal itself,
        # as it would without the demo (_end_by_signal()).
        _end_by_signal(error)
        raise


def _demo_notice(size: int, seed: int) -> str:
    """Say that the run is on the demo mailbox, and what that is."""
    return (
        f"mail-archive: DEMO: {size:,} made-up messages (seed {seed}) in two accounts, personal "
        "and work, on in-memory servers, with a vault of their own. Nothing reads or changes "
        "your own config, mail, vault or keychain, and the demo is deleted when this run ends."
    )


class _Signalled(SystemExit):
    """The TUI stopped for SIGTERM or SIGHUP: the run ends by that signal, once
    :func:`_backends` has cleaned up, as a demo's directory needs.

    Attributes:
        signum: The signal's number.
    """

    def __init__(self, signum: int) -> None:
        """Make the exit for a signal.

        Args:
            signum: The signal's number.
        """
        super().__init__(128 + signum)
        self.signum = signum


#: The signals that end a run by their own default once it has cleaned up: those that close
#: a terminal or ask a process to stop, which the TUI and the demo take for themselves.
_ENDING_SIGNALS = (signal.SIGTERM, signal.SIGHUP)


def _end_by_signal(error: SystemExit) -> None:
    """End the run by the signal an exit stands for, if it stands for one of ours.

    Rather than through Python's shutdown, which waits for every thread: after a terminal
    closes, the TUI's input thread can be left reading it, spinning forever (#5).

    Args:
        error: The exit.
    """
    signum = getattr(error, "signum", None)
    if signum in _ENDING_SIGNALS:
        signal.signal(signum, signal.SIG_DFL)
        signal.raise_signal(signum)


def _open_tui(backends: Backends) -> int:
    """Run the TUI until it ends.

    Returns:
        The app's return code: 0 once it quits, 1 if an error stopped it.
    """
    # Imported here so that the commands don't pay for loading Textual.
    from mail_archive.tui.app import MailArchiveApp

    app = MailArchiveApp(backends, _config(backends))
    app.run()
    if app.signalled is not None:  # Textual has restored the terminal by now.
        raise _Signalled(app.signalled)
    return app.return_code or 0


def _reads_a_terminal() -> bool:
    """Whether the standard input, where Textual reads the TUI's keys, is a terminal (#137).

    Any other, such as ``/dev/null`` or a pipe, gives the TUI no keys, and once it ends,
    Textual's input thread would spin on its end at full CPU, as on a terminal gone without a
    hangup (:mod:`~mail_archive.tui.hangup`). With none at all, as ``<&-`` leaves a run,
    Textual couldn't start.
    """
    stdin = sys.__stdin__
    return stdin is not None and stdin.isatty()


def _load(backends: Backends, *, check_vault: bool = True) -> Config:
    """Load the run's config, printing its warnings.

    The account commands load it without checking it against the vault, so that a config that
    leaves out an account the vault holds can be put right with them.
    """
    config = _config(backends, check_vault=check_vault)
    for warning in config.warnings:
        print(f"mail-archive: warning: {warning}", file=sys.stderr)
    return config


def _config(backends: Backends, *, check_vault: bool = True) -> Config:
    """Read the run's config file, with the run's default vault, as the run needs it (D12)."""
    return load_config(
        backends.config_path,
        default_vault=backends.default_vault,
        required=backends.config_required,
        check_vault=check_vault,
    )


def _account_list(args: argparse.Namespace, backends: Backends) -> int:
    config = _load(backends, check_vault=False)
    if not config.accounts:
        print("No accounts yet. Add one with: mail-archive account add")
        return 0
    stored = backends.passwords.where.removeprefix("the ")  # keychain, or demo's memory
    rows = [("ID", "NAME", "EMAIL", "SERVER", "TLS", "PASSWORD")]
    rows += [
        (
            account.id,
            account.name,
            account.email,
            f"{account.host}:{account.port}",
            account.tls,
            stored if account.password_cmd is None else "password_cmd",
        )
        for account in config.accounts
    ]
    widths = [max(len(row[column]) for row in rows) for column in range(len(rows[0]))]
    for row in rows:
        print(
            "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip()
        )
    return 0


def _account_remove(args: argparse.Namespace, backends: Backends) -> int:
    path = backends.config_path
    config = _load(backends, check_vault=False)
    senders = [identity.email for identity in config.identities if identity.account == args.id]
    # Retires its id if the vault holds its mail (D7), and removes its identities (#18).
    account, retired = remove_account(
        args.id,
        path,
        lock_dir=backends.data_dir / LOCK_DIR,
        default_vault=backends.default_vault,
        required=backends.config_required,
    )
    print(f"Removed account {account.id!r} from {path}.")
    if senders:
        print(f"Removed the identities that sent from it too: {', '.join(senders)}.")
    if account.password_cmd is None:
        where = backends.passwords.where
        if backends.passwords.delete(account.id):
            print(f"Deleted its password from {where}.")
        else:
            print(f"{where[:1].upper()}{where[1:]} had no password for it.")
    if retired is not None and retired.matches(account.host, account.username):
        print(
            f"Its mail stays in the vault at {config.vault}, and the id {account.id!r} is "
            "retired: an account added with that id again, for the same user on the same "
            "server, carries on with it."
        )
    elif retired is not None:
        print(
            safe_line(
                f"The id {account.id!r} stays retired for user {retired.username!r} on "
                f"{retired.host!r}, whose mail the vault at {config.vault} keeps under it; the "
                f"entry removed, for user {account.username!r} on {account.host!r}, never "
                "archived any."
            )
        )
    _warn_of_waiting_mail(backends, config, account.id)
    return 0


def _warn_of_waiting_mail(backends: Backends, config: Config, account_id: str) -> None:
    """Warn that a removed account's outbox holds mail that wasn't sent or filed (#18), which
    nothing can send or file until the account is added again."""
    try:
        if not (config.vault / MARKER).is_file():
            return
        vault = open_vault(config.vault, check_mounts=backends.check_mounts)
        with _vault_db(vault) as vault_db:
            waiting = [
                each
                for each in outbox_messages(vault_db, tuple(_STATE_ACTIONS))
                if each.account == account_id
            ]
    except (VaultError, sqlite3.Error, DatabaseError, OSError) as error:
        print(
            f"mail-archive: warning: couldn't read its outbox: {safe_line(str(error))}",
            file=sys.stderr,
        )
        return
    if waiting:
        numbers = ", ".join(str(each.id) for each in waiting)
        print(
            f"mail-archive: warning: its outbox holds {_count(len(waiting), 'message')} not sent "
            f"or not filed yet (number {numbers}), which can't be sent or filed without the "
            "account: add it again for that, or discard what wasn't sent with mail-archive "
            "outbox discard.",
            file=sys.stderr,
        )


def open_session(account: Account, *, password: str | None = None) -> ImapSession:
    """Log in to an account's IMAP server, read-only: the session factory of a run that isn't
    a demo (:attr:`~mail_archive.backends.Backends.open_session`).

    The password is fetched for the login and not kept. The TUI opens sessions the same way,
    through the run's backends.

    Args:
        account: The account.
        password: The password to log in with, as the TUI's add-account screen tests one
            before saving it; None to fetch the account's own.

    Returns:
        The session. Use it in a ``with`` block, which logs out at the end.

    Raises:
        CredentialError: If the password can't be had.
        ImapError: If the server can't be reached, its certificate doesn't verify, or it
            refuses the login.
    """
    # Imported here, so that commands that never connect don't pay for loading IMAPClient.
    from mail_archive.core.imap_adapter import PasswordLogin, connect

    login = PasswordLogin(account.username, get_password(account) if password is None else password)
    del password  # Keep it out of tracebacks that show local variables.
    return connect(account.host, account.port, tls=account.tls, login=login)


def open_writable_session(account: Account, *, password: str) -> WritableSession:
    """Log in to an account's IMAP server with the writes the TUI's actions need (#9): the
    writable session factory of a run that isn't a demo
    (:attr:`~mail_archive.backends.Backends.open_writable_session`).

    It is a factory of its own, apart from :func:`open_session`, so sync and archive can't open
    a session that writes (docs/decisions.md, D9). It logs in with the password it is given,
    and reads none of its own (#320), so that a write logs in only with the one the run's
    refused logins read for it (#238). The password isn't kept.

    Args:
        account: The account.
        password: The password to log in with: the TUI's writes give the one the run's refused
            logins read for them (#238).

    Returns:
        The session. Use it in a ``with`` block, which logs out at the end.

    Raises:
        ImapError: If the server can't be reached, its certificate doesn't verify, or it
            refuses the login.
    """
    # Imported here, so that commands that never connect don't pay for loading IMAPClient.
    from mail_archive.core.imap_adapter import PasswordLogin, connect_writable

    login = PasswordLogin(account.username, password)
    del password  # Keep it out of tracebacks that show local variables.
    return connect_writable(account.host, account.port, tls=account.tls, login=login)


def describe_server(account: Account) -> str:
    """Say what :func:`open_session` logs in to for an account: its server, port and TLS, as
    ``imap.example.com:993 with TLS`` (:attr:`~mail_archive.backends.Backends.describe_server`).

    Args:
        account: The account.

    Returns:
        The description.
    """
    how = "TLS" if account.tls == "implicit" else "STARTTLS"
    return f"{account.host}:{account.port} with {how}"


def _chosen(config: Config, account_id: str | None, path: Path) -> list[Account]:
    """Pick the accounts a command works on: the one named, or every one.

    Raises:
        ConfigError: If no account has the id.
    """
    if account_id is None:
        return list(config.accounts)
    for account in config.accounts:
        if account.id == account_id:
            return [account]
    raise ConfigError(path, "accounts", f"there's no account with the id {account_id!r}")


def _check_usage(args: argparse.Namespace, backends: Backends) -> None:
    """Refuse a command whose arguments the config file alone shows can't work.

    A demo run checks this before it builds its demo, which takes seconds, so that a mistyped
    command says so at once. A command's check is one that the command makes again as it
    starts, with the same error, so a run says the same with ``--demo`` or without.

    Raises:
        ConfigError: If the command names an account the config file doesn't list, or the
            file can't be read.
        _UsageError: If its options can't go together.
    """
    check = getattr(args, "check", None)
    if check is not None:
        check(args, _config(backends, check_vault=False))


def _named_account(args: argparse.Namespace, config: Config) -> list[Account]:
    """Find the account ``account test`` or ``account remove`` names, if it names one.

    Raises:
        ConfigError: If no account has the id.
    """
    return _chosen(config, args.id, config.path)


def _account_test(args: argparse.Namespace, backends: Backends) -> int:
    accounts = _named_account(args, _load(backends, check_vault=False))
    if not accounts:
        print("No accounts yet. Add one with: mail-archive account add", file=sys.stderr)
        return 1
    passed = True
    for account in accounts:
        try:
            with backends.open_session(account) as session:
                capabilities = sorted(session.capabilities())
                folders = session.list_folders()
        except (ImapError, CredentialError) as error:
            print(f"mail-archive: error: {account.id}: {safe_line(str(error))}", file=sys.stderr)
            passed = False
            continue
        print(f"{account.id}: logged in to {backends.describe_server(account)}.")
        print(f"  Capabilities: {safe_line(' '.join(capabilities))}")
        print(f"  Folders: {len(folders):,}")
    return 0 if passed else 1


def _sync_accounts(args: argparse.Namespace, config: Config) -> list[Account]:
    """Pick the accounts ``sync`` works on, and check its options against them.

    Raises:
        ConfigError: If no account has the id ``--account`` gives.
        _UsageError: If ``--folder`` doesn't say which account the folder is in.
    """
    accounts = _chosen(config, args.account, config.path)
    if args.folder is not None and len(accounts) > 1:
        raise _UsageError("--folder needs --account, to say which account the folder is in")
    return accounts


def _sync(args: argparse.Namespace, backends: Backends) -> int:
    config = _load(backends)
    accounts = _sync_accounts(args, config)
    if not accounts:
        print("No accounts yet. Add one with: mail-archive account add", file=sys.stderr)
        return 1
    progress = _Progress(sys.stderr) if sys.stderr.isatty() else None
    with contextlib.closing(connect_database(backends.data_dir / CACHE_FILE, CACHE)) as cache:
        outcomes = [
            _sync_account(account, cache, args.folder, progress, backends, config.vault)
            for account in accounts
        ]
    if all(outcome == "ok" for outcome in outcomes):
        return 0
    if all(outcome == "failed" for outcome in outcomes):
        return 1
    return 2


def _sync_account(
    account: Account,
    cache: sqlite3.Connection,
    folder: str | None,
    progress: _Progress | None,
    backends: Backends,
    vault_root: Path,
) -> Literal["ok", "partial", "failed"]:
    """Sync one account and print what happened.

    A flag change it finds, such as one made in webmail, renames the vault file of the copy
    whose flags it is, so the name follows the server's flags (D2, #9); while another command
    holds the vault, the rename is owed, and a later sync makes it, with any owed before (#420).

    After a complete sweep, still holding the account's lock and its session, it links the
    archived mail that only its bytes could place to the server's rows that hold them (#78),
    then records in ``vault.db`` which of the account's archived messages the server no longer
    has (decisions D9, invariant 3).

    Returns:
        ``ok`` if everything asked for synced, ``failed`` if nothing did, else ``partial``.
    """
    print(f"Syncing {account.id} ({account.host})")
    gone_note: str | None = None
    changes: list[tuple[str, int, int, frozenset[str]]] = []
    try:
        with account_lock(backends.data_dir / LOCK_DIR, account.id):
            with backends.open_session(account) as session:
                result = sync_account(
                    session,
                    cache,
                    account.id,
                    folder=folder,
                    progress=progress,
                    flags_changed=partial(_flag_changed, changes),
                )
                _rename_for_flags(backends, vault_root, cache, account.id, changes)
                if result.swept:
                    gone_note = _after_sweep(
                        backends, vault_root, cache, account.id, session, progress
                    )
    except SyncAlreadyRunning as error:
        print(f"mail-archive: error: {error}", file=sys.stderr)
        return "failed"
    except (ImapError, CredentialError) as error:
        print(f"mail-archive: error: {account.id}: {safe_line(str(error))}", file=sys.stderr)
        return "failed"
    synced = [one for one in result.folders if one.error is None]
    for one in result.folders:
        if one.error is not None:
            print(f"  {safe_line(one.folder)}: failed: {safe_line(one.error)}")
            continue
        said = [_changes([one])] if one.new or one.changed or one.removed or one.reset else []
        if one.unreadable:
            said.append(_unreadable(one.unreadable))
        if said:
            print(f"  {safe_line(one.folder)}: {'; '.join(said)}")
    if result.folders:
        noun = "folder" if len(synced) == 1 else "folders"
        line = f"Synced {account.id}: {len(synced):,} {noun}, {_changes(synced)}"
        if unreadable := sum(one.unreadable for one in synced):
            line += f"; {_unreadable(unreadable)}"
        if result.failed:
            line += f"; {len(result.failed):,} failed"
        print(f"{line}.")
    if gone_note is not None:
        print(gone_note)
    if result.error is not None:
        print(f"mail-archive: error: {account.id}: {safe_line(result.error)}", file=sys.stderr)
        return "partial" if synced else "failed"
    if result.failed:
        return "partial" if synced else "failed"
    if folder is None and not result.swept and result.incomplete is not None:
        warning = safe_line(result.incomplete)
        print(f"mail-archive: warning: {account.id}: {warning}", file=sys.stderr)
    return "ok"


def _flag_changed(
    changes: list[tuple[str, int, int, frozenset[str]]],
    folder: str,
    uidvalidity: int,
    uid: int,
    flags: frozenset[str],
) -> None:
    """Note a flag change the sync made, for the renames after it (#9).

    Args:
        changes: Where to note it.
        folder: The folder, as the server lists it.
        uidvalidity: Its UIDVALIDITY.
        uid: The message's UID there.
        flags: Its flags now.
    """
    changes.append((folder, uidvalidity, uid, flags))


def _rename_for_flags(
    backends: Backends,
    vault_root: Path,
    cache: sqlite3.Connection,
    account: str,
    changes: Sequence[tuple[str, int, int, frozenset[str]]],
) -> None:
    """Rename the vault files of the copies whose flags this sync found changed, and make the
    renames owed since the vault was busy, of every account, each to the flags the header cache
    holds for its message now (D2, #9, #420).

    The bytes never change. With no change to rename and none owed, it takes no lock. While
    another command holds the vault, the changes are noted in the cache as owed, and a warning
    says the next sync renames them, as does any sync or TUI job that finds the vault free
    first; nothing waits for its lock. While the vault can't be written, a warning says so.

    Args:
        backends: What the run works on.
        vault_root: The vault's directory, from the config.
        cache: The header cache.
        account: The account id.
        changes: ``(folder, uidvalidity, uid, flags)`` for each message whose flags changed.
    """
    if not (vault_root / MARKER).is_file():
        return
    try:
        if not changes and not renames_owed(cache):
            return
        vault = open_vault(vault_root, check_mounts=backends.check_mounts)
        with (
            vault_lock(backends.data_dir / LOCK_DIR, vault),
            closing(vault.open_db()) as vault_db,
            attach_vault(cache, vault),
        ):
            flags_for_vault(vault, vault_db, cache, account, changes)
    except VaultBusy:
        if changes:
            _owe_renames(cache, account, changes)
    except (VaultError, DatabaseError, OSError, sqlite3.Error) as error:
        print(
            f"mail-archive: warning: {account}: couldn't write the flags into its vault file "
            f"names: {safe_line(str(error))}",
            file=sys.stderr,
        )


def _owe_renames(
    cache: sqlite3.Connection,
    account: str,
    changes: Sequence[tuple[str, int, int, frozenset[str]]],
) -> None:
    """Note the renames that changes this sync read owe while another command holds the vault,
    and say so: the next sync makes them (#420).

    Args:
        cache: The header cache.
        account: The account id.
        changes: ``(folder, uidvalidity, uid, flags)`` for each message whose flags changed.
    """
    try:
        owe_renames(cache, account, changes)
    except sqlite3.Error as error:
        print(
            f"mail-archive: warning: {account}: couldn't write the flags into its vault file "
            f"names: {safe_line(str(error))}",
            file=sys.stderr,
        )
        return
    print(
        f"mail-archive: warning: {account}: the vault is in use, so the next sync renames its "
        "vault files for their flags",
        file=sys.stderr,
    )


def _after_sweep(
    backends: Backends,
    vault_root: Path,
    cache: sqlite3.Connection,
    account: str,
    session: ImapSession,
    progress: _Progress | None,
) -> str | None:
    """After a complete sweep, link archived mail by its bytes, then record which of an
    account's archived messages the server lacks.

    The link (:func:`~mail_archive.core.links.link_by_bytes`) fetches, through the sync's
    read-only session, the server's messages that only their bytes could tell from archived
    mail it can't otherwise place, and journals each that holds a copy's bytes. A link the
    server or the connection cuts short leaves the rest unknown, never gone, for the next sweep,
    so recording goes ahead. Nothing is linked or recorded when there's no vault yet, or another
    command is using it, though the rows of folders the vault says were renumbered are marked
    first, which only the cache holds (:func:`~mail_archive.core.links.mark_renumbered`); the
    state shown is worked out afresh either way, and the next complete sweep does both.

    Returns:
        Lines saying what changed, or None when nothing did.
    """
    if not (vault_root / MARKER).is_file():
        return None
    linked: Linked | None = None
    try:
        vault = open_vault(vault_root)
        with attach_vault(cache, vault):
            # Before the vault's lock, which another command may hold: it writes only the
            # cache, and keeps mail that only the vault can tell was renumbered unknown.
            mark_renumbered(cache, account)
        with vault_lock(backends.data_dir / LOCK_DIR, vault), _vault_db(vault) as vault_db:
            with attach_vault(cache, vault):
                try:
                    linked = link_by_bytes(session, cache, vault_db, account, progress=progress)
                except ImapError as error:
                    print(
                        f"mail-archive: warning: {account}: couldn't match archived mail to the "
                        f"server's by its bytes: {safe_line(str(error))}; the next sync tries "
                        "again",
                        file=sys.stderr,
                    )
                finally:
                    if progress is not None:
                        progress.clear()
                gone = record_server_gone(cache, vault_db, account)
    except VaultBusy:
        logger.info(
            "the vault is in use, so matching %s's archived mail to the server's, and recording "
            "what has left it, wait for the next sync",
            account,
        )
        return None
    except (VaultError, DatabaseError, sqlite3.Error) as error:
        print(
            f"mail-archive: warning: {account}: couldn't match archived mail to the server's, or "
            f"record which archived messages the server no longer has: {safe_line(str(error))}",
            file=sys.stderr,
        )
        return None
    lines = []
    if linked is not None:
        for folder, why in linked.skipped:
            print(
                f"mail-archive: warning: {account}: couldn't fetch mail of {safe_line(folder)} "
                f"to match archived mail by its bytes: {safe_line(why)}",
                file=sys.stderr,
            )
        if linked.copies:
            lines.append(
                f"  Found {_count(linked.copies, 'archived message')} on the server by "
                f"{'its' if linked.copies == 1 else 'their'} bytes, under another UID or in "
                "another folder."
            )
    if gone.gone:
        verb = "is" if gone.gone == 1 else "are"
        lines.append(
            f"  {_count(gone.gone, 'archived message')} {verb} no longer on the server, so "
            f"{'it is' if gone.gone == 1 else 'they are'} only in your vault now."
        )
    if gone.back:
        verb = "is" if gone.back == 1 else "are"
        lines.append(f"  {_count(gone.back, 'archived message')} {verb} on the server again.")
    return "\n".join(lines) or None


def _changes(folders: list[FolderResult]) -> str:
    """Say what changed in some folders, such as ``3 new, 1 changed``."""
    totals = [
        (sum(one.new for one in folders), "new"),
        (sum(one.changed for one in folders), "changed"),
        (sum(one.removed for one in folders), "removed"),
    ]
    said = [f"{count:,} {what}" for count, what in totals if count]
    if any(one.reset for one in folders):
        said.append("UIDVALIDITY changed, so it was fetched again")
    return ", ".join(said) or "nothing changed"


def _unreadable(count: int) -> str:
    """Say how many messages have headers that can't be read, which the cache knows only by
    their identity: ``1 message whose headers can't be read``."""
    return f"{count:,} message{'' if count == 1 else 's'} whose headers can't be read"


class _Progress:
    """Shows a command's progress on one line of a terminal, rewriting it as the work goes."""

    def __init__(self, stream: TextIO) -> None:
        self._stream = stream
        self._width = 0

    def __call__(
        self,
        event: SyncEvent
        | ArchiveProgress
        | Checked
        | IndexProgress
        | LinkProgress
        | ExportProgress
        | ImportProgress,
    ) -> None:
        if isinstance(event, ExportProgress):
            self._show(f"  {event.done:,} of {event.total:,} messages")
        elif isinstance(event, ImportProgress) and event.stage == "finding":
            if event.total:
                self._show(f"  finding its messages: {event.done * 100 // event.total}%")
            else:
                self._show(f"  finding its messages: {event.done:,} files")
        elif isinstance(event, ImportProgress):
            self._show(f"  {event.done:,} of {event.total:,} messages")
        elif isinstance(event, IndexProgress):
            self._show(f"  indexing for search: {event.done:,} of {event.total:,} messages")
        elif isinstance(event, LinkProgress):
            done, total = event.done, event.total
            self._show(f"  matching archived mail by its bytes: {done:,} of {total:,} messages")
        elif isinstance(event, FolderStarted):
            self._show(f"  {safe_line(event.folder)} ({event.number:,} of {event.count:,})")
        elif isinstance(event, HeadersFetched):
            self._show(f"  {safe_line(event.folder)}: fetched {event.fetched:,} of {event.total:,}")
        elif isinstance(event, HeadersFetchedAgain):
            folder, done, total = safe_line(event.folder), event.fetched, event.total
            self._show(f"  {folder}: fetched {done:,} of {total:,} headers again")
        elif isinstance(event, ArchiveProgress):
            self._show(f"  {event.done:,} of {event.total:,} messages ({safe_line(event.folder)})")
        elif isinstance(event, Checked):
            self._show(f"  {event.done:,} of {event.total:,} files")
        else:
            self._show("")

    def clear(self) -> None:
        """Take the progress line away."""
        self._show("")

    def _show(self, text: str) -> None:
        # Kept to one line, since a line that wraps can't be rewritten.
        text = text[: shutil.get_terminal_size().columns - 1]
        self._stream.write("\r" + text.ljust(self._width) + ("" if text else "\r"))
        self._stream.flush()
        self._width = len(text)


#: How many of an archive's problems it prints; the log has them all.
_MAX_PROBLEMS = 20


def _archive_account(args: argparse.Namespace, config: Config) -> Account:
    """Pick the account ``archive`` works on, and check its days.

    Raises:
        ConfigError: If no account has the id ``--account`` gives.
        _UsageError: If ``--after`` isn't a day before ``--before``.
    """
    (account,) = _chosen(config, args.account, config.path)
    if args.after is not None and args.before is not None and args.after >= args.before:
        raise _UsageError("--after must be a day before --before")
    return account


def _archive(args: argparse.Namespace, backends: Backends) -> int:
    config = _load(backends)
    account = _archive_account(args, config)
    with contextlib.closing(connect_database(backends.data_dir / CACHE_FILE, CACHE)) as cache:
        problem = _unarchivable(cache, account.id, args.folder)
        if problem is not None:
            print(f"mail-archive: error: {account.id}: {problem}", file=sys.stderr)
            return 1
        vault = open_vault(config.vault, create=True)
        with vault_lock(backends.data_dir / LOCK_DIR, vault), _vault_db(vault) as vault_db:
            # account remove holds this lock too: if one came between the load and the lock,
            # the account is gone from the file, and its mail mustn't reach the vault unretired.
            if account not in _config(backends, check_vault=False).accounts:
                print(
                    f"mail-archive: error: {account.id}: the account was removed from, or changed "
                    "in, the config file while this archive started; nothing was archived",
                    file=sys.stderr,
                )
                return 1
            plan = start_archive(
                vault,
                vault_db,
                cache,
                account.id,
                folder=args.folder,
                after=args.after,
                before=args.before,
            )
            selected = args.folder is not None or args.after is not None or args.before is not None
            if plan.job is None:
                print(
                    _nothing_to_archive(
                        account.id, plan.matched, selected=selected, removed=plan.removed
                    )
                )
                _report_removed(plan.removed)
                _report_filled(plan.filled)
                _report_filled_threads(plan.filled_threads)
                return 0
            noun = "message" if plan.pending == 1 else "messages"
            print(
                f"Archiving {account.id} ({account.host}) into {vault.root}: "
                f"{plan.pending:,} {noun}, {_size(plan.pending_bytes)}"
            )
            _report_removed(plan.removed)
            _report_filled(plan.filled)
            _report_filled_threads(plan.filled_threads)
            if plan.resumed:
                print(f"  Carrying on with archive job {plan.job.id}, which a run didn't finish.")
            progress = _Progress(sys.stderr) if sys.stderr.isatty() else None
            try:
                with backends.open_session(account) as session:
                    result = run_archive(session, vault, vault_db, plan, progress=progress)
            except (ImapError, CredentialError) as error:
                print(
                    f"mail-archive: error: {account.id}: {safe_line(str(error))}", file=sys.stderr
                )
                return 1
            finally:
                if progress is not None:
                    progress.clear()
        # Reported first, so that nothing indexing does can lose what the archive did; and
        # indexed outside the vault's lock, which it doesn't need, as it only reads the vault.
        status = _report_archive(account.id, result)
        _index_archived(cache, vault, account.id)
    return status


def _index_archived(cache: sqlite3.Connection, vault: Vault, account: str) -> None:
    """Index for search the account's archived mail that isn't indexed yet, its HTML parts'
    text included, warning of failures.

    Mail indexed before from its text/plain parts alone is indexed again. Best-effort: a
    failure costs only the search of that mail, since the archive itself is done, and the next
    archive or search indexes what is left.
    """
    progress = _Progress(sys.stderr) if sys.stderr.isatty() else None
    try:
        with attach_vault(cache, vault):
            result = index_vault(
                cache,
                vault,
                account=account,
                source=BodyText.HTML,
                reader=read_document,
                progress=progress,
            )
    except Exception as error:  # Whatever it is, the archive stands.
        _warn_unindexed(error, account)
        return
    finally:
        if progress is not None:
            progress.clear()
    _report_unindexed(result.failed)


def _warn_unindexed(error: Exception, account: str | None = None) -> None:
    """Warn that archived mail couldn't be indexed for search, and why.

    The log gets the error's kind alone, since what it says could quote mail (D16).
    """
    logger.warning("indexing archived mail for search failed: %s", type(error).__name__)
    whose = "" if account is None else f"{account}: "
    print(
        f"mail-archive: warning: {whose}couldn't index the archived mail for search, so its "
        f"bodies may not be found yet: {type(error).__name__}: {safe_line(str(error))}",
        file=sys.stderr,
    )


def _report_unindexed(failed: Sequence[tuple[str, str]]) -> None:
    """Warn of the vault files that couldn't be read for the index, the first few by name."""
    for relative, why in failed[:_MAX_PROBLEMS]:
        print(
            f"mail-archive: warning: couldn't read {safe_line(relative)} in the vault to index it "
            f"for search: {safe_line(why)}",
            file=sys.stderr,
        )
    if len(failed) > _MAX_PROBLEMS:
        more = len(failed) - _MAX_PROBLEMS
        print(f"mail-archive: warning: and {more:,} more; the log has them all", file=sys.stderr)


def _export_usage(args: argparse.Namespace, config: Config) -> None:
    """Check that ``export`` names a folder of an account, or a saved view, and not both.

    Raises:
        _UsageError: If it doesn't.
    """
    if args.view is not None and (args.account is not None or args.folder is not None):
        raise _UsageError("export takes --view, or --account with --folder, but not both")
    if args.view is None and (args.account is None or args.folder is None):
        raise _UsageError("export needs --account with --folder, or --view, to say which mail")


def _export(args: argparse.Namespace, backends: Backends) -> int:
    config = _load(backends)
    _export_usage(args, config)
    mounts = backends.check_mounts
    why = _unreachable(config.vault, check_mounts=mounts)
    if why is not None:  # As search says: its mail can't be told from mail that isn't there.
        raise VaultError(f"export can't read the vault at {config.vault}: {why}, then try again")
    if not (config.vault / MARKER).is_file():
        print(f"Nothing to export: there's no vault at {config.vault} yet.")
        return 0
    vault = open_vault(config.vault, check_mounts=mounts)
    records = retired_accounts(config.vault)
    retired = records.keys() - {account.id for account in config.accounts}
    with contextlib.closing(connect_database(backends.data_dir / CACHE_FILE, CACHE)) as cache:
        if args.view is not None:  # A view's query can name words in bodies, as a search can.
            with attach_vault(cache, vault):
                _index_before_searching(cache, vault)
        with vault_lock(backends.data_dir / LOCK_DIR, vault), attach_vault(cache, vault):
            if args.view is not None:
                listed, what = _view_mail(cache, args.view, retired, config.me(records.values()))
            else:
                listed, what = _folder_mail(cache, config, args.account, args.folder, retired)
            chosen = vault_copies(cache, listed_keys(cache, listed))
            if not chosen.copies:
                print(safe_line(_nothing_to_export(what, chosen.missing)))
                return 0
            progress = _Progress(sys.stderr) if sys.stderr.isatty() else None
            try:
                if args.mbox is not None:
                    result = export_mbox(vault, chosen, args.mbox.expanduser(), progress=progress)
                else:
                    result = export_eml(vault, chosen, args.eml.expanduser(), progress=progress)
            finally:
                if progress is not None:
                    progress.clear()
    return _report_export(result, what)


def _view_mail(
    cache: sqlite3.Connection, name: str, retired: Iterable[str], me: Iterable[str]
) -> tuple[Matching, str]:
    """Find a saved view by its name, in any letter case, and the mail it finds now.

    Returns:
        Its mail, and what to call it.

    Raises:
        _UsageError: If no view has the name, or its query can't be read.
    """
    saved = views(cache)
    found = [view for view in saved if view.name == name] or [
        view for view in saved if view.name.casefold() == name.casefold()
    ]
    if not found:
        raise _UsageError(f"there's no saved view named {safe_line(name)!r}")
    view = found[0]
    try:
        query = parse_query(view.query)
    except QueryError as error:
        raise _UsageError(f"can't read the view's query: {safe_line(str(error))}") from None
    matching = Matching(query, retired=tuple(sorted(retired)), me=tuple(sorted(me)))
    return matching, f"the view {view.name}"


def _folder_mail(
    cache: sqlite3.Connection, config: Config, account: str, name: str, retired: Iterable[str]
) -> tuple[Source, str]:
    """Find an account's folder by its name, as the server lists it, or as the vault knows it.

    A retired account's folders are those the vault holds its mail from (D7).

    Returns:
        Its rows' source, and what to call it.

    Raises:
        ConfigError: If no account, listed or retired, has the id.
        _UsageError: If the account has no such folder, or it holds no mail of its own.
    """
    if account in retired:
        folders = next(
            (found for owner, found in retired_folders(cache) if owner.account == account), []
        )
    else:
        _chosen(config, account, config.path)
        folders = account_folders(cache, account)
    matches = [folder for folder in folders if folder.name == name] or [
        folder for folder in folders if folder.is_inbox and name.upper() == "INBOX"
    ]
    if not matches:
        raise _UsageError(
            f"{account} has no folder named {safe_line(name)!r} that the last sync or the vault "
            "knows; sync first if it's new"
        )
    if matches[0].source is None:
        raise _UsageError(f"{safe_line(name)!r} holds no mail of its own, only other folders")
    return matches[0].source, f"{matches[0].name} ({account})"


def _nothing_to_export(what: str, missing: int) -> str:
    """Say that a folder or view has no mail in the vault to export."""
    if not missing:
        return f"Nothing to export: {what} holds no mail."
    if missing == 1:
        return (
            f"Nothing to export: the message in {what} isn't in your vault yet; archive it first."
        )
    return (
        f"Nothing to export: none of the {missing:,} messages in {what} is in your vault yet; "
        "archive them first."
    )


def _report_export(result: ExportResult, what: str) -> int:
    """Print what an export did.

    Returns:
        The exit code: 0, or 2 when a vault file couldn't be read.
    """
    where = result.destination
    print(
        safe_line(
            f"Exported {_count(result.exported, 'message')} of {what}, {_size(result.bytes)}, "
            f"to {where}."
        )
    )
    if result.missing == 1:
        print("  Left out 1 message that isn't in your vault; archive it first to export it.")
    elif result.missing:
        print(
            f"  Left out {result.missing:,} messages that aren't in your vault; archive them "
            "first to export them."
        )
    for file, why in result.failed[:_MAX_PROBLEMS]:
        print(
            f"mail-archive: warning: couldn't read {safe_line(file)} in the vault: "
            f"{safe_line(why)}",
            file=sys.stderr,
        )
    if len(result.failed) > _MAX_PROBLEMS:
        more = len(result.failed) - _MAX_PROBLEMS
        print(f"mail-archive: warning: and {more:,} more", file=sys.stderr)
    return 2 if result.failed else 0


def _import_mail(args: argparse.Namespace, backends: Backends) -> int:
    config = _load(backends)
    vault = open_vault(config.vault, create=True, check_mounts=backends.check_mounts)
    quoting = Quoting.MBOXO if getattr(args, "mboxo", False) else Quoting.MBOXRD
    progress = _Progress(sys.stderr) if sys.stderr.isatty() else None
    with vault_lock(backends.data_dir / LOCK_DIR, vault), _vault_db(vault) as vault_db:
        try:
            plan = start_import(
                vault,
                vault_db,
                args.path.expanduser(),
                Kind(args.kind),
                name=args.name,
                quoting=quoting,
                progress=progress,
            )
        finally:
            if progress is not None:
                progress.clear()
        print(
            safe_line(
                f"Importing {plan.path} into {vault.root / plan.source.path}: "
                f"{_count(plan.pending, 'message')}"
            )
        )
        if plan.resumed:
            print(f"  Carrying on with import {plan.id}, which a run didn't finish.")
        for cancelled in plan.cancelled:
            print(f"  Import {cancelled} of it was cancelled, as the file has changed since.")
        try:
            result = run_import(vault, vault_db, plan, progress=progress)
        finally:
            if progress is not None:
                progress.clear()
    return _report_import(result)


def _report_import(result: ImportResult) -> int:
    """Print what an import run did.

    Returns:
        The exit code: 0 when it finished with nothing failed, 2 when something failed, and 1
        when it stopped before the end.
    """
    print(
        f"Imported {_count(result.imported, 'message')}, {_size(result.bytes)}; "
        f"{result.already:,} {'was' if result.already == 1 else 'were'} in the vault already."
    )
    if result.skipped:
        print(f"  Left out {_count(result.skipped, 'empty message')}.")
    if result.temporary_removed:
        removed = _count(result.temporary_removed, "file")
        print(f"  Removed {removed} an interrupted import had left half written.")
    for kept in result.temporary_kept:
        print(f"  Left {safe_line(kept)} in place: a file in cur/ has its name.")
    for where, why in result.problems[:_MAX_PROBLEMS]:
        print(
            f"mail-archive: warning: {safe_line(where)}: {safe_line(why)}",
            file=sys.stderr,
        )
    if len(result.problems) > _MAX_PROBLEMS:
        more = len(result.problems) - _MAX_PROBLEMS
        print(f"mail-archive: warning: and {more:,} more", file=sys.stderr)
    if result.error is not None:
        print(
            f"mail-archive: error: import {result.id} stopped: {safe_line(result.error)}; run "
            "the same import again to carry on",
            file=sys.stderr,
        )
        return 1
    return 2 if result.failed else 0


def _search(args: argparse.Namespace, backends: Backends) -> int:
    config = _load(backends)
    if args.account is not None:
        _chosen(config, args.account, config.path)
    if args.limit < 1:
        raise _UsageError("--limit must be at least 1")
    limit = min(args.limit, _MOST_HITS)
    if not args.query:
        raise _UsageError("search needs a query, such as: mail-archive search 'from:ines lunch'")
    try:
        query = parse_query(" ".join(args.query))
    except QueryError as error:
        raise _UsageError(f"can't read the query: {safe_line(str(error))}") from None
    # A vault on a drive that isn't connected or mounted can't say what it holds: searching
    # without it would show archived mail as only on the server. _unreachable() reads
    # /etc/fstab too, so a mount point left behind, empty, while its drive isn't mounted is
    # refused as well (#75), unless the backends say not to, as only the demo's do (#89). Its
    # reason ends in what to do; the config check's advice about the accounts doesn't help a
    # search, so search says its own.
    mounts = backends.check_mounts
    why = _unreachable(config.vault, check_mounts=mounts)
    if why is not None:
        raise VaultError(
            f"search can't read the vault at {config.vault}: {why}, then search again; if that "
            "vault is gone for good, point the vault key elsewhere"
        )
    # As for a vault with mail but no records.
    archived_accounts(config.vault, strict=True, check_mounts=mounts)
    marked = (config.vault / MARKER).is_file()
    vault = open_vault(config.vault, check_mounts=mounts) if marked else None
    # A retired id the config file lists again searches as any other account does (D7, #116).
    # Each other retired account's address, as vault.db recorded it, is still me (#223).
    records = retired_accounts(config.vault)
    retired = records.keys() - {account.id for account in config.accounts}
    with contextlib.closing(connect_database(backends.data_dir / CACHE_FILE, CACHE)) as cache:
        if vault is not None:
            with attach_vault(cache, vault):
                _index_before_searching(cache, vault)
            _thread_indexed(cache, retired)  # With vault.db detached, so its lock isn't taken.
        with attach_vault(cache, vault):
            # One snapshot: the sweeps the hits' states were worked out from, and the
            # conversations they are gathered into (#158).
            with read_transaction(cache):
                results = search(
                    cache,
                    query,
                    account=args.account,
                    retired=retired,
                    limit=limit,
                    me=config.me(records.values()),
                )
                known = sweeps(cache)
                together = None if args.flat else gathered(cache, results.hits, retired=retired)
    _print_hits(results, known, limit, together)
    return 0


def _index_before_searching(cache: sqlite3.Connection, vault: Vault) -> None:
    """Index the archived mail no archive has indexed, as after cache.db was deleted, and again
    what was indexed from its text/plain parts alone, so that its HTML parts are found too.

    Best-effort: whatever goes wrong, the search runs, and only that mail's bodies are missed.
    """
    progress = _Progress(sys.stderr) if sys.stderr.isatty() else None
    try:
        indexed = index_vault(
            cache, vault, source=BodyText.HTML, reader=read_document, progress=progress
        )
    except Exception as error:  # A search shows what it can.
        _warn_unindexed(error)
        return
    finally:
        if progress is not None:
            progress.clear()
    _report_unindexed(indexed.failed)


def _thread_indexed(cache: sqlite3.Connection, retired: Iterable[str]) -> None:
    """Thread the archived mail just indexed into its conversations (#103), as the TUI does once
    it has indexed, so that a copy the header cache has no row for is gathered into its
    conversation by this search, without waiting for a sync (#158). On the cache alone: with
    ``vault.db`` attached, the write transaction would take its lock too.

    Best-effort: whatever goes wrong, the search runs, and the next sync threads them. A failure
    is logged by its kind alone, since what it says could quote a message.

    Args:
        cache: The header cache, in autocommit mode with no transaction open.
        retired: The retired accounts, whose copies wait for no sweep (D7, #116).
    """
    try:
        update_indexed(cache, retired=retired)
    except Exception as error:  # A search shows what it can.
        logger.warning(
            "couldn't thread the archived mail into conversations (%s); the next sync tries again",
            type(error).__name__,
        )


#: The widest the folder and sender columns of search's output get, in terminal cells.
_COLUMN = 24

#: The widest a conversation's senders get on its line in search's output, in terminal cells.
_SENDERS = 2 * _COLUMN

#: How far a conversation's matches are indented below its line in search's output, as the
#: TUI's list indents an expanded conversation's messages (#158).
_INDENT = "  "


def _width(text: str) -> int:
    """Measure how many terminal cells text takes: two for a wide character, such as one of
    Chinese or most emoji, and none for a combining mark or an invisible format character."""
    return sum(
        0
        if unicodedata.category(character) in ("Mn", "Me", "Cf")
        else 2
        if unicodedata.east_asian_width(character) in ("W", "F")
        else 1
        for character in text
    )


def _clip(text: str, width: int = _COLUMN) -> str:
    """Cut text to a column's width in cells, with an ellipsis where it was cut."""
    if _width(text) <= width:
        return text
    kept = ""
    for character in text:
        if _width(kept + character) > width - 1:
            break
        kept += character
    return kept + "…"


def _pad(text: str, width: int) -> str:
    """Pad text with spaces to a width in cells."""
    return text + " " * (width - _width(text))


#: Why an account's vault copies show "server copy unknown", by whether its last complete
#: sweep stands; and what would tell.
_WHY_UNKNOWN = {
    "unswept": (
        "no full sync of it has finished yet, so a server copy it can't see shows as unknown, "
        "never as gone; run mail-archive sync"
    ),
    "dirty": (
        "mail has left the server since its last full sync began, so a server copy it can't "
        "see shows as unknown, never as gone; run mail-archive sync"
    ),
    "complete": (
        "the server may still hold these under other UIDs, as after it renumbered their folder "
        "or another client moved them, so their server copy shows as unknown, never as gone. "
        "Each full sync matches such mail to the server's by its bytes where it can, and "
        "couldn't for these"
    ),
}


def _print_hits(
    results: SearchResults,
    known: dict[str, Sweep],
    limit: int,
    together: Sequence[Gathered] | None = None,
) -> None:
    """Print a search's hits, a line each, and what the states mean to a terminal.

    Args:
        results: What the search found.
        known: Each account's last sweep, which the hits' states were worked out from.
        limit: The most hits the search was asked for.
        together: The hits gathered into their conversations (#158): a conversation of more
            than one message prints its hits indented below a line for it, and one of a
            single message its hit's line alone. None prints them flat, one a line in the
            search's order, for scripts.
    """
    if not results.hits:
        print("No messages match.")
        return
    rows = {(hit.kind, hit.id): _hit_row(hit) for hit in results.hits}
    widths = [max(_width(row[column]) for row in rows.values()) for column in range(5)]

    def line(hit: Hit) -> str:
        row = rows[hit.kind, hit.id]
        cells = [_pad(cell, width) for cell, width in zip(row[:5], widths, strict=True)]
        return "  ".join([*cells, row[5]]).rstrip()

    if together is None:
        for hit in results.hits:
            print(line(hit))
    else:
        for conversation in together:
            indent = ""
            if conversation.messages > 1:
                print(_conversation_line(conversation, widths[1]))
                indent = _INDENT
            for hit in conversation.hits:
                print(indent + line(hit))
    if results.more:
        print(
            f"Showing the newest {limit:,}; more match. Narrow the search, or raise --limit.",
            file=sys.stderr,
        )
    unknown = sorted(
        {hit.account for hit in results.hits if hit.state.detail is Detail.SERVER_COPY_UNKNOWN}
    )
    for account in unknown:
        sweep = known.get(account)
        if sweep is None or sweep.completed_at is None:
            why = _WHY_UNKNOWN["unswept"]
        else:
            why = _WHY_UNKNOWN["complete" if sweep.complete else "dirty"]
        print(f"mail-archive: note: {safe_line(account)}: {why}", file=sys.stderr)
    if sys.stdout.isatty():
        legend = "  ".join(f"{GLYPHS[place]} {NAMES[place]}" for place in GLYPHS)
        print(f"{legend}  {BACKUP_GLYPH} on backup drive", file=sys.stderr)
        accounts = sorted({hit.account for hit in results.hits})
        times = [
            f"{safe_line(account)} at {_moment(sweep.completed_at)}"
            for account in accounts
            if (sweep := known.get(account)) is not None and sweep.completed_at is not None
        ]
        if times:
            print(f"As of the last full sync of {', '.join(times)}.", file=sys.stderr)


#: What a date that can't be shown prints as: one before year 1 or after 9999 in the local
#: time zone, as a Date header can claim.
_NO_DATE = "-" * 16


def _moment(seconds: int) -> str:
    """Write a time as the local date and minute (D18), from the local time ``fromtimestamp()``
    gives alone: ``astimezone()`` of it would look a day later for a fold, past what Python's
    dates hold on 9999-12-31 (#374). One out of range, before year 1 or after 9999 there, or on
    0001-01-01, as ``fromtimestamp()`` looks a day earlier, is written as dashes."""
    try:
        return datetime.fromtimestamp(seconds).strftime("%Y-%m-%d %H:%M")
    except ValueError, OverflowError, OSError:
        return _NO_DATE


def _hit_row(hit: Hit) -> tuple[str, str, str, str, str, str]:
    """Lay out one hit: date, account, folder, state, sender, then subject and detail."""
    when = _NO_DATE if hit.internal_date is None else _moment(hit.internal_date)
    subject = "(no subject)" if hit.subject is None else safe_line(hit.subject)
    if hit.state.detail:
        subject += f"  [{hit.state.detail}]"
    return (
        when,
        safe_line(hit.account),
        _clip(safe_line(hit.folder)),
        hit.state.glyph,
        _clip(_sender(hit.from_name, hit.from_address)),
        subject,
    )


def _sender(name: str | None, address: str | None) -> str:
    """Name a sender as search prints one: the name, else the address, as one safe line."""
    shown = name or address
    return "(no sender)" if shown is None else safe_line(shown)


def _conversation_line(conversation: Gathered, account_width: int) -> str:
    """Lay out the line above a conversation's hits, as the TUI's list shows its row (#10,
    #158): when its newest hit was received, its account, who wrote it, how many messages it
    holds, and its newest hit's subject, each one line of safe text (D20).

    Args:
        conversation: The conversation, of more than one message.
        account_width: The account column's width in cells, so that the account lines up
            with those of the messages alone.

    Returns:
        The line.
    """
    newest = conversation.hits[0]
    when = _NO_DATE if newest.internal_date is None else _moment(newest.internal_date)
    if conversation.senders:
        who = ", ".join(_sender(name, address) for name, address in conversation.senders)
    else:
        who = _sender(newest.from_name, newest.from_address)
    subject = "(no subject)" if newest.subject is None else safe_line(newest.subject)
    return "  ".join(
        [
            when,
            _pad(safe_line(newest.account), account_width),
            f"{_clip(who, _SENDERS)} ({conversation.messages:,} messages)",
            subject,
        ]
    ).rstrip()


def _nothing_to_archive(account: str, matched: int, *, selected: bool, removed: int = 0) -> str:
    """Say why an archive found nothing to do: no mail matched, the vault holds what matched, or
    what matched is mail removed from the vault, which :func:`_report_removed` then explains
    (#124); with some of each, how much of it the vault holds, as the TUI's note says (#181)."""
    if removed:  # _report_removed() says what it skipped.
        if matched <= removed:
            return f"Nothing to archive from {account}."
        what = "that match" if selected else "that the last sync found there"
        return (
            f"Nothing to archive from {account}: the vault already holds {matched - removed:,} "
            f"of the {matched:,} messages {what}."
        )
    if not matched:
        what = "no mail that matches" if selected else "no mail there"
        return f"Nothing to archive from {account}: the last sync found {what}."
    if not selected:
        return (
            f"Nothing to archive from {account}: the vault already holds all the mail that the "
            "last sync found there."
        )
    noun = "message that matches" if matched == 1 else "messages that match"
    return f"Nothing to archive from {account}: the vault already holds the {matched:,} {noun}."


def _report_removed(removed: int) -> None:
    """Say how much mail an archive left out because it was removed from the vault (#124), and
    the command line's way back while the vault bin keeps it, as ``bin list`` names it (#181)."""
    if removed:
        noun, them, puts = ("message", "it", "it") if removed == 1 else ("messages", "them", "one")
        print(
            f"  Skipped {removed:,} {noun} you removed from your vault, which the server still "
            f"has; while the vault bin keeps {them}, mail-archive bin restore ID puts {puts} back."
        )


def _report_filled(filled: int) -> None:
    """Say how many vault records an archive filled in from the header cache, if any."""
    if filled:
        noun = "record" if filled == 1 else "records"
        print(
            f"  Filled in {filled:,} vault {noun} from the header cache, with what rebuild-index "
            "couldn't restore from the files, such as each message's size and date on the "
            "server."
        )


def _report_filled_threads(filled: int) -> None:
    """Say how many vault records an archive gave the Gmail conversation id that an earlier
    version didn't keep, from the header cache, if any (#157)."""
    if filled:
        noun, ids = ("record", "id") if filled == 1 else ("records", "ids")
        print(
            f"  Filled in {filled:,} vault {noun} from the header cache, with the Gmail "
            f"conversation {ids} an earlier version didn't keep."
        )


@contextlib.contextmanager
def _vault_db(vault: Vault) -> Iterator[sqlite3.Connection]:
    """Open ``vault.db`` for a command, and close it at the end.

    Raises:
        VaultError: If it can't be opened or migrated, naming it, and saying what to do if
            it isn't a database SQLite can read.
    """
    try:
        connection = vault.open_db()
    except (DatabaseError, sqlite3.Error) as error:
        if isinstance(error, sqlite3.Error) and is_corrupt(error):
            raise VaultError(f"{vault.db_path} can't be read ({error}): {MOVE_ASIDE}") from None
        raise VaultError(f"{vault.db_path}: {error}") from None
    with contextlib.closing(connection):
        yield connection


def _unarchivable(cache: sqlite3.Connection, account: str, folder: str | None) -> str | None:
    """Say why the header cache gives an archive nothing to work on, if it doesn't.

    Returns:
        The reason, safe to print, or None.
    """
    if cache.execute("SELECT 1 FROM accounts WHERE id = ?", (account,)).fetchone() is None:
        return (
            f"the header cache has no mail from it yet; run mail-archive sync --account {account}"
        )
    if folder is None:
        return None
    wanted = "INBOX" if folder.upper() == "INBOX" else folder
    shown = safe_line(wanted)
    row = cache.execute(
        "SELECT special_use, selectable, listed FROM folders WHERE account = ? AND name = ?",
        (account, wanted),
    ).fetchone()
    gmail = cache.execute(
        "SELECT 1 FROM server_messages WHERE account = ? AND gm_msgid IS NOT NULL LIMIT 1",
        (account,),
    ).fetchone()
    if gmail is not None and (row is None or row[0] != "\\All"):
        all_mail = cache.execute(
            "SELECT name FROM folders WHERE account = ? AND special_use = ? AND swept = 1",
            (account, "\\All"),
        ).fetchone()
        name = "All Mail" if all_mail is None else safe_line(all_mail[0])
        return (
            f"can't archive folder '{shown}' on its own: on Gmail, each message is archived "
            "once, from All Mail, with its labels, since INBOX and labels are views of it; "
            f"archive the whole account, or --folder '{name}'"
        )
    if row is None or not row[2]:
        names = cache.execute(
            "SELECT name FROM folders WHERE account = ? AND listed = 1 AND swept = 1 ORDER BY name",
            (account,),
        ).fetchall()
        choices = ", ".join(safe_line(name) for (name,) in names) or "none"
        return f"the last sync found no folder '{shown}'; sync again, or choose one of: {choices}"
    if not row[1]:
        return f"folder '{shown}' can't hold messages"
    return None


def _report_archive(account: str, result: ArchiveResult) -> int:
    """Print what an archive run did.

    Returns:
        0 if it archived everything, 2 if it finished with failures, else 1.
    """
    for name, counts in result.folders.items():
        said = [f"{counts.archived:,} archived"] if counts.archived else []
        said += [f"{counts.already:,} already in the vault"] if counts.already else []
        said += [f"{counts.skipped:,} skipped"] if counts.skipped else []
        said += [f"{counts.failed:,} failed"] if counts.failed else []
        if said:
            print(f"  {safe_line(name)}: {', '.join(said)}")
    noun = "message" if result.archived == 1 else "messages"
    line = f"Archived {account}: {result.archived:,} {noun}, {_size(result.bytes)}"
    for count, what in (
        (result.already, "already in the vault"),
        (result.skipped, "skipped"),
        (result.failed, "failed"),
    ):
        if count:
            line += f"; {count:,} {what}"
    print(f"{line}.")
    _report_details(account, result)
    if result.error is not None:
        print(
            f"mail-archive: error: {account}: {safe_line(result.error)}; run the same command "
            "again to carry on",
            file=sys.stderr,
        )
        return 2 if result.archived or result.already else 1
    return 2 if result.problems else 0


def _report_details(account: str, result: ArchiveResult) -> None:
    """Print what an archive run, or an archive & delete run, found on the way: sizes the server
    misreported, temporary files, and each problem, up to :data:`_MAX_PROBLEMS`."""
    if result.size_mismatches:
        print(
            f"  {result.size_mismatches:,} of them had a size on the server that didn't match "
            "the bytes it sent, so each was fetched twice; the log says which."
        )
    if result.temporary_removed:
        print(
            f"  Removed {result.temporary_removed:,} temporary files that an interrupted "
            "archive had left."
        )
    for kept in result.temporary_kept:
        print(
            f"mail-archive: warning: {account}: left {safe_line(kept)} as it is, since its "
            "folder's cur/ holds a file of the same name, whose data it may share; check the "
            "drive, such as with Disk Utility's First Aid, before removing it",
            file=sys.stderr,
        )
    for folder, uid, reason in result.problems[:_MAX_PROBLEMS]:
        print(
            f"mail-archive: warning: {account}: {safe_line(folder)}, UID {uid}: "
            f"{safe_line(reason)}",
            file=sys.stderr,
        )
    if len(result.problems) > _MAX_PROBLEMS:
        print(
            f"mail-archive: warning: {account}: and {len(result.problems) - _MAX_PROBLEMS:,} "
            "more; the log has them all",
            file=sys.stderr,
        )


# --- archive-delete and jobs (#14) -------------------------------------------------------------


def _can_delete(
    cache: sqlite3.Connection, account: Account, capabilities: frozenset[str]
) -> tuple[str, str | None, str | None]:
    """Work out how archive & delete would take an account's mail off its server.

    Returns:
        The mode, TRASH or EXPUNGE; the Trash folder, in trash mode; and why it can't delete,
        safe to print, or None when it can.
    """
    mode = deletes_by(account.server_delete, capabilities)
    trash = trash_folder(cache, account.id) if mode == TRASH else None
    why = why_no_delete(capabilities, mode)
    if why is None and mode == TRASH and trash is None:
        why = no_trash(capabilities)
    return mode, trash, why


#: Said when an account's server_delete = "expunge" gives way to Gmail's move to Trash (D2).
_ON_GMAIL = (
    '  On Gmail, deleting moves mail to Trash whatever server_delete says, so "expunge" '
    "doesn't apply."
)


def _refuse_delete(account: str, why: str) -> None:
    """Say that archive & delete can't delete on an account's server, and what still works."""
    print(
        f"mail-archive: error: {account}: deleting is disabled: {why}. Nothing was archived or "
        "deleted; mail-archive archive still saves the mail to the vault.",
        file=sys.stderr,
    )


def _where_copies_go(mode: str, trash: str | None) -> str:
    """Say where archive & delete puts the server's copies."""
    if mode == EXPUNGE:
        return "Server copies are expunged: gone from the server, each is only in your vault."
    return (
        f"Server copies go to {safe_line(trash or 'Trash')}, where they still count as on the "
        'server ("server copy in Trash") until Trash is emptied.'
    )


def _archive_delete(args: argparse.Namespace, backends: Backends) -> int:
    config = _load(backends)
    account = _archive_account(args, config)
    verify = REFETCH if args.verify == REFETCH else HASH
    with contextlib.closing(connect_database(backends.data_dir / CACHE_FILE, CACHE)) as cache:
        problem = _unarchivable(cache, account.id, args.folder)
        if problem is not None:
            print(f"mail-archive: error: {account.id}: {problem}", file=sys.stderr)
            return 1
        if args.dry_run:
            return _archive_delete_dry_run(args, backends, config, account, cache, verify)
        vault = open_vault(config.vault, create=True)
        with vault_lock(backends.data_dir / LOCK_DIR, vault), _vault_db(vault) as vault_db:
            # As for archive: an account removed meanwhile mustn't have its mail deleted.
            if account not in _config(backends, check_vault=False).accounts:
                print(
                    f"mail-archive: error: {account.id}: the account was removed from, or changed "
                    "in, the config file while this started; nothing was archived or deleted",
                    file=sys.stderr,
                )
                return 1
            try:
                with backends.open_session(account) as session:
                    mode, trash, why = _can_delete(cache, account, session.capabilities())
                    if why is not None:
                        _refuse_delete(account.id, why)
                        return 1
                    plan = start_archive_delete(
                        vault,
                        vault_db,
                        cache,
                        account.id,
                        host=account.host,
                        port=account.port,
                        username=account.username,
                        folder=args.folder,
                        after=args.after,
                        before=args.before,
                        verify=verify,
                        server_delete=mode,
                        trash=trash,
                    )
                    if plan.job is None:
                        print(_nothing_to_delete(account.id, plan))
                        return 0
                    _announce_delete(account, plan)
                    if overridden_on_gmail(account.server_delete, session.capabilities()):
                        print(_ON_GMAIL)
                    result = _delete_with(backends, account, session, vault, vault_db, cache, plan)
            except (ImapError, CredentialError) as error:
                print(
                    f"mail-archive: error: {account.id}: {safe_line(str(error))}", file=sys.stderr
                )
                return 1
        status = _report_archive_delete(account.id, result)
        _index_archived(cache, vault, account.id)
    return status


def _archive_delete_dry_run(
    args: argparse.Namespace,
    backends: Backends,
    config: Config,
    account: Account,
    cache: sqlite3.Connection,
    verify: str,
) -> int:
    """Say what archive & delete would do, changing nothing: it reads the server's capabilities
    alone, and journals nothing.

    Returns:
        0, or 1 when it couldn't delete on the account's server, or reach it.
    """
    try:
        with backends.open_session(account) as session:
            capabilities = session.capabilities()
    except (ImapError, CredentialError) as error:
        print(f"mail-archive: error: {account.id}: {safe_line(str(error))}", file=sys.stderr)
        return 1
    mode, trash, why = _can_delete(cache, account, capabilities)
    exists = (config.vault / MARKER).is_file()
    with _vault_db(open_vault(config.vault)) if exists else contextlib.nullcontext() as vault_db:
        plan = plan_archive_delete(
            vault_db,
            cache,
            account.id,
            folder=args.folder,
            after=args.after,
            before=args.before,
            verify=verify,
            server_delete=mode,
            trash=trash,
        )
    noun = "message" if plan.pending == 1 else "messages"
    print(f"A dry run of archive & delete for {account.id} ({account.host}): nothing changes.")
    print(
        f"  {plan.pending:,} {noun} to take off the server, {_size(plan.pending_bytes)} on the "
        "server:"
    )
    print(f"    server only: {plan.server_only:,}, archived first")
    print(f"    in your vault: {plan.in_vault:,}, each fetched and checked against its copy first")
    if plan.removed:
        print(
            f"  {_count(plan.removed, 'message')} you removed from your vault stay on the server."
        )
    print(f"  {_where_copies_go(mode, trash)}")
    if overridden_on_gmail(account.server_delete, capabilities):
        print(_ON_GMAIL)
    if verify == REFETCH:
        print("  Each message is fetched again and compared with its vault copy before it goes.")
    if why is not None:
        _refuse_delete(account.id, why)
        return 1
    return 0


def _nothing_to_delete(account: str, plan: DeletePlan) -> str:
    """Say why archive & delete found nothing to take off the server."""
    if plan.removed:
        return (
            f"Nothing to take off the server for {account}: the "
            f"{_count(plan.removed, 'message')} that "
            "match you removed from your vault, so they stay on the server."
        )
    return (
        f"Nothing to archive or take off the server for {account}: the last sync found no "
        "mail that matches."
    )


def _announce_delete(account: Account, plan: DeletePlan) -> None:
    """Say what an archive & delete run is about to do."""
    noun = "message" if plan.pending == 1 else "messages"
    line = (
        f"Archiving and deleting from {account.id} ({account.host}): {plan.pending:,} {noun}, "
        f"{_size(plan.pending_bytes)} on the server"
    )
    if plan.in_vault:
        line += f"; {plan.in_vault:,} in your vault already"
    print(f"{line}.")
    print(f"  {_where_copies_go(plan.server_delete, plan.trash)}")
    if plan.removed:
        print(
            f"  {_count(plan.removed, 'message')} you removed from your vault stay on the server."
        )
    if plan.resumed and plan.job is not None:
        print(f"  Carrying on with job {plan.job.id}, which a run didn't finish.")


def _delete_with(
    backends: Backends,
    account: Account,
    session: ImapSession,
    vault: Vault,
    vault_db: sqlite3.Connection,
    cache: sqlite3.Connection,
    plan: DeletePlan,
) -> DeleteResult:
    """Run an archive & delete job: the read-only session archives and verifies, and a writable
    session of the job's own takes the verified mail off the server, logging out at its end (D6).

    Returns:
        What the run did.
    """
    progress = _Progress(sys.stderr) if sys.stderr.isatty() else None
    writer = backends.open_writable_session(account, password=backends.read_password(account))
    try:
        with writer:
            remover = Remover(
                writer, cache, account.id, server_delete=plan.server_delete, trash=plan.trash
            )
            return run_archive_delete(session, vault, vault_db, plan, remover, progress=progress)
    finally:
        if progress is not None:
            progress.clear()


def _report_archive_delete(account: str, result: DeleteResult) -> int:
    """Print what an archive & delete run did.

    Returns:
        0 if it took every message off the server, 2 if it finished with failures, else 1.
    """
    for name, counts in result.folders.items():
        said = [f"{counts.archived:,} archived"] if counts.archived else []
        said += [f"{counts.already:,} already in the vault"] if counts.already else []
        said += [f"{counts.deleted:,} deleted"] if counts.deleted else []
        said += [f"{counts.in_trash:,} left in Trash"] if counts.in_trash else []
        said += [f"{counts.skipped:,} skipped"] if counts.skipped else []
        said += [f"{counts.failed:,} failed"] if counts.failed else []
        if said:
            print(f"  {safe_line(name)}: {', '.join(said)}")
    where = (
        f"moved to {safe_line(result.trash or 'Trash')}"
        if result.server_delete == TRASH
        else "expunged"
    )
    noun = "message" if result.deleted == 1 else "messages"
    line = (
        f"Deleted from {account}: {result.deleted:,} {noun} taken off the server, {where}; "
        f"{result.archived:,} archived now, {_size(result.bytes)}"
    )
    for count, what in (
        (result.already, "already in the vault"),
        (result.in_trash, "left in Trash"),
        (result.skipped, "skipped"),
        (result.failed, "failed"),
    ):
        if count:
            line += f"; {count:,} {what}"
    print(f"{line}.")
    if result.server_delete == TRASH and result.deleted:
        print(
            '  They read "server copy in Trash" until Trash is emptied; then the next sync '
            "finds them only in your vault."
        )
    if result.in_trash:
        print(
            f"  The mail in {safe_line(result.trash or 'Trash')} itself is archived and stays "
            "there, still on the server: empty Trash in your mail client to take it off."
        )
    _report_details(account, result)
    if result.error is not None:
        print(
            f"mail-archive: error: {account}: {safe_line(result.error)}; run the same command "
            f"again, or mail-archive jobs resume {result.job}, to carry on",
            file=sys.stderr,
        )
        return 2 if result.deleted or result.archived or result.already else 1
    return 2 if result.problems else 0


#: The order a job's item states are listed in, as they move.
_STEPS = ("pending", "fetched", "written", "verified", "deleted", "done", "failed", "skipped")


def _job_line(summary: JobSummary) -> str:
    """Write one job as a line of ``mail-archive jobs``: id, kind, account, state, when it was
    made, its items by state, and what it was asked to do."""
    job = summary.job
    items = ", ".join(
        f"{summary.items[step]:,} {step}" for step in _STEPS if summary.items.get(step)
    )
    params = job.params
    asked = []
    if isinstance(folder := params.get("folder"), str):
        asked.append(safe_line(folder))
    for key, word in (("after", "from"), ("before", "before")):
        if isinstance(seconds := params.get(key), int):
            day = datetime.fromtimestamp(seconds, UTC).astimezone().date().isoformat()
            asked.append(f"{word} {day}")
    if isinstance(ids := params.get("ids"), list):
        asked.append(_count(len(ids), "message") + " chosen")
    if job.kind == ARCHIVE_DELETE:
        asked.append("expunged" if params.get("server_delete") == EXPUNGE else "to Trash")
    return (
        f"{job.id:>5}  {safe_line(job.kind):<14}  {safe_line(job.account)}  {job.state:<9}  "
        f"{_moment(job.created_at)}  {items or 'no messages'}"
        + (f"  ({'; '.join(asked)})" if asked else "")
    )


def _jobs_list(args: argparse.Namespace, backends: Backends) -> int:
    config = _load(backends)
    if not (config.vault / MARKER).is_file():
        print("No jobs: there is no vault yet.")
        return 0
    with _vault_db(open_vault(config.vault)) as vault_db:
        summaries = job_summaries(vault_db)
    if not summaries:
        print("No jobs.")
        return 0
    for summary in summaries:
        print(_job_line(summary))
    return 0


def _jobs_cancel(args: argparse.Namespace, backends: Backends) -> int:
    config = _load(backends)
    if not (config.vault / MARKER).is_file():
        print(f"mail-archive: error: there's no job {args.id}: no vault yet", file=sys.stderr)
        return 1
    vault = open_vault(config.vault)
    # Under the vault's lock, so that no run of the job is under way.
    with vault_lock(backends.data_dir / LOCK_DIR, vault), _vault_db(vault) as vault_db:
        try:
            job = cancel_job(vault_db, args.id)
        except KeyError:
            print(f"mail-archive: error: there's no job {args.id}", file=sys.stderr)
            return 1
        except ValueError as error:
            print(f"mail-archive: error: {error}", file=sys.stderr)
            return 1
        verified = job_summary(vault_db, job.id).items.get("verified", 0)
    print(
        f"Cancelled job {job.id}: it won't run again. What it archived stays in the vault, and "
        "mail it hadn't deleted stays on the server."
    )
    if job.kind == ARCHIVE_DELETE and verified:
        print(
            f"  Verified but not deleted: {_count(verified, 'message')}. A run that lost its "
            "connection while deleting may have left such mail flagged \\Deleted on the server, "
            "where another mail client's expunge or compact could still remove it; each has a "
            "verified copy in your vault."
        )
    return 0


def _jobs_resume(args: argparse.Namespace, backends: Backends) -> int:
    config = _load(backends)
    if not (config.vault / MARKER).is_file():
        print(f"mail-archive: error: there's no job {args.id}: no vault yet", file=sys.stderr)
        return 1
    vault = open_vault(config.vault)
    with contextlib.closing(connect_database(backends.data_dir / CACHE_FILE, CACHE)) as cache:
        with vault_lock(backends.data_dir / LOCK_DIR, vault), _vault_db(vault) as vault_db:
            try:
                job = load_job(vault_db, args.id)
            except KeyError:
                print(f"mail-archive: error: there's no job {args.id}", file=sys.stderr)
                return 1
            account = next((each for each in config.accounts if each.id == job.account), None)
            if account is None:
                print(
                    f"mail-archive: error: job {job.id} is of account {safe_line(job.account)}, "
                    "which the config file doesn't have",
                    file=sys.stderr,
                )
                return 1
            try:
                plan = resume_job(
                    vault,
                    vault_db,
                    cache,
                    job.id,
                    host=account.host,
                    port=account.port,
                    username=account.username,
                )
            except ValueError as error:
                print(f"mail-archive: error: {safe_line(str(error))}", file=sys.stderr)
                return 1
            if plan.job is None:
                print(f"Job {job.id} had nothing left to do: it is done.")
                return 0
            try:
                if isinstance(plan, DeletePlan):
                    outcome = _resume_archive_delete(
                        backends, account, vault, vault_db, cache, plan
                    )
                else:
                    outcome = _resume_archive(backends, account, vault, vault_db, plan, job.id)
            except (ImapError, CredentialError) as error:
                print(
                    f"mail-archive: error: {account.id}: {safe_line(str(error))}", file=sys.stderr
                )
                return 1
            if isinstance(outcome, int):
                return outcome
        if isinstance(outcome, DeleteResult):
            status = _report_archive_delete(account.id, outcome)
        else:
            status = _report_archive(account.id, outcome)
        _index_archived(cache, vault, account.id)
    return status


def _resume_archive(
    backends: Backends,
    account: Account,
    vault: Vault,
    vault_db: sqlite3.Connection,
    plan: ArchivePlan,
    job_id: int,
) -> ArchiveResult:
    """Carry an archive job on, through the read-only session alone.

    Its own selection plans it again, which may carry on another active job with the same one.

    Returns:
        What the run did.
    """
    noun = "message" if plan.pending == 1 else "messages"
    print(
        f"Carrying on with archive job {job_id} of {account.id} ({account.host}): "
        f"{plan.pending:,} {noun}, {_size(plan.pending_bytes)}"
    )
    progress = _Progress(sys.stderr) if sys.stderr.isatty() else None
    try:
        with backends.open_session(account) as session:
            return run_archive(session, vault, vault_db, plan, progress=progress)
    finally:
        if progress is not None:
            progress.clear()


def _resume_archive_delete(
    backends: Backends,
    account: Account,
    vault: Vault,
    vault_db: sqlite3.Connection,
    cache: sqlite3.Connection,
    plan: DeletePlan,
) -> DeleteResult | int:
    """Carry an archive & delete job on, in the mode it was started in.

    Returns:
        What the run did; or 1, once it has said the server can't delete now.
    """
    with backends.open_session(account) as session:
        why = why_no_delete(session.capabilities(), plan.server_delete)
        if why is not None:
            _refuse_delete(account.id, why)
            return 1
        _announce_delete(account, plan)
        return _delete_with(backends, account, session, vault, vault_db, cache, plan)


def _doctor(args: argparse.Namespace, backends: Backends) -> int:
    vault = open_vault(_load(backends).vault)
    progress = _Progress(sys.stderr) if sys.stderr.isatty() else None
    with vault_lock(backends.data_dir / LOCK_DIR, vault), _vault_db(vault) as vault_db:
        try:
            report = doctor(vault, vault_db, progress=progress)
        finally:
            if progress is not None:
                progress.clear()
        binned = vault_bin.check(vault, vault_db)
    print(f"Checked {_count(report.files, 'file')} in {vault.root}, {_size(report.bytes)}.")
    for found, why, hidden in report.unreadable:  # It checked the rest of the vault (#218).
        unchecked = (
            f"; vault.db records {_count(hidden, 'file')} under it, not checked and not "
            "counted as missing"
            if hidden
            else ""
        )
        print(f"  can't be read: {safe_line(found)}: {safe_line(why)}{unchecked}")
    for what, paths in (
        ("missing", report.missing),
        ("changed", report.changed),
        ("not in vault.db", report.orphans),
    ):
        for found in paths:
            print(f"  {what}: {safe_line(found)}")
    for recorded, on_disk in report.renamed:
        print(
            f"  renamed: {safe_line(recorded)} is {safe_line(on_disk)} on disk; rebuild-index "
            "records the new name"
        )
    if report.temporary:
        print(
            f"  {len(report.temporary):,} temporary files that an interrupted archive left; the "
            "next archive of their folders removes them, unless cur/ holds a file of the same "
            "name"
        )
    _report_bin(binned)
    if not report.problems and not binned.problems:
        print("No problems found.")
        return 0
    if report.problems:
        noun = "problem" if report.problems == 1 else "problems"
        renamed = f", {len(report.renamed):,} renamed" if report.renamed else ""
        unreadable = f", {len(report.unreadable):,} can't be read" if report.unreadable else ""
        print(
            f"Found {report.problems:,} {noun}: {len(report.missing):,} missing, "
            f"{len(report.changed):,} changed, {len(report.orphans):,} not in "
            f"vault.db{renamed}{unreadable}."
        )
    if binned.problems:
        noun = "problem" if binned.problems == 1 else "problems"
        more = "".join(
            f", {len(found):,} {what}"
            for what, found in (
                ("can't be looked at", binned.unreachable),
                ("can't be read", binned.unreadable),
                ("left unsettled", binned.left),
            )
            if found
        )
        print(
            f"Found {binned.problems:,} {noun} in the vault bin: {len(binned.missing):,} "
            f"missing, {len(binned.changed):,} changed, {len(binned.strays):,} not in "
            f"vault.db{more}."
        )
    return 2


#: How many of the vault bin's entries doctor lists, the oldest first.
_MAX_BIN_LISTED = 20

#: What the next bin command does with an entry a crash left unsettled, by what its recovery
#: does (#218): a cut-short purge is held back, with its file whole, rather than finished
#: (#147), or ended once its file has gone; a move, a restore or a copy is finished or undone.
_SETTLES = {
    vault_bin.Step.HOLD_BACK: "holds it back, its file whole",
    vault_bin.Step.END_PURGE: "ends the purge, its file gone",
}

#: Why the recovery each bin command runs first leaves an entry as it is (#218).
_LEAVES = {
    vault_bin.Step.LEAVE_BOTH: "its file is in the bin and at its path both",
    vault_bin.Step.LEAVE_OTHER_BYTES: "the file at its path has other bytes",
    vault_bin.Step.LEAVE_RECORDED: "vault.db records the message again",
}


def _report_bin(binned: BinCheck) -> None:
    """Say what the vault bin holds, apart from the vault's own files, and what is wrong in it;
    nothing for an empty bin."""
    if not binned.entries and not binned.strays and not binned.unreadable:
        return
    held = _entries(len(binned.entries))
    print(f"The vault bin holds {held}, {_size(binned.bytes)}, left out of the check above:")
    for entry in binned.entries[:_MAX_BIN_LISTED]:
        print(f"  {_bin_line(entry)}")
    if len(binned.entries) > _MAX_BIN_LISTED:
        more = len(binned.entries) - _MAX_BIN_LISTED
        print(f"  and {more:,} more: mail-archive bin list shows them all")
    for what, found in (("missing from the bin", binned.missing), ("changed", binned.changed)):
        for entry in found:
            print(f"  {what}: entry {entry.id}, {safe_line(entry.location)}")
    for entry, why in binned.unreachable:
        # The recovery each bin command runs first leaves such an entry as it is (#149).
        said = _stopped(entry)
        left = f"; it was {said}, and no bin command settles it until it can be" if said else ""
        print(f"  can't be looked at: entry {entry.id}, {safe_line(why)}{left}")
    for found in binned.unreadable:  # So what is in it can't be told from strays (#218).
        print(f"  can't be read: {safe_line(found)}")
    for entry, step in binned.unsettled:
        said = _stopped(entry) or "left unsettled by mail-archive"
        settles = _SETTLES.get(step, "finishes or undoes the move")
        print(
            f"  {said}: entry {entry.id}, {safe_line(entry.location)}; the next bin command "
            f"{settles}"
        )
    for entry, step in binned.left:
        said = _stopped(entry) or "left unsettled by mail-archive"
        print(
            f"  {said}: entry {entry.id}, {safe_line(entry.location)}; the next bin command "
            f"leaves it as it is: {_LEAVES[step]}, so no bin command settles it"
        )
    for entry in binned.cut_short:  # Whichever bin command held it back, its row says so (#180).
        if entry.state != vault_bin.HELD:
            continue  # A crash left it unsettled again: the line above that says so says this.
        print(
            f"  {vault_bin.CUT_SHORT_WORDS}: entry {entry.id}, {safe_line(entry.location)}; a "
            "purge takes it once it is due"
        )
    for found in binned.strays:
        print(f"  not in vault.db: {safe_line(found)}")


def _stopped(entry: Entry) -> str | None:
    """Say what an entry was left in the middle of, by a crash or, for a purge, a delete whose
    flush failed (#284), and that a purge of it was cut short before, if its row says so (#180);
    None for an entry that simply waits."""
    said = vault_bin.STATE_WORDS.get(entry.state)
    if said is not None and entry.purge_cut_short:
        return f"{said}, {vault_bin.CUT_SHORT_WORDS}"
    return said


def _entries(count: int) -> str:
    """Say how many entries there are, such as ``1 entry`` or ``3 entries``."""
    return f"{count:,} entry" if count == 1 else f"{count:,} entries"


def _bin_line(entry: Entry) -> str:
    """One entry, on one line: its id, when it was removed, why, and its path in the vault."""
    removed = datetime.fromtimestamp(entry.removed_at).astimezone().strftime("%Y-%m-%d %H:%M")
    return f"{entry.id}  {removed}  {REASON_WORDS[entry.reason]}: {safe_line(entry.path)}"


def _bin_list(args: argparse.Namespace, backends: Backends) -> int:
    config = _load(backends)
    vault = open_vault(config.vault)
    retention = timedelta(days=config.bin_retention_days)
    with _vault_db(vault) as vault_db:
        listed = vault_bin.entries(vault_db)
    if not listed:
        print(f"The vault bin, {vault.root / BIN}, is empty.")
        return 0
    for entry in listed:
        sender, subject = vault_bin.describe(vault, entry)
        after = entry.purge_after(retention).astimezone().strftime("%Y-%m-%d")
        said = vault_bin.STATE_WORDS.get(entry.state)  # Nothing for an entry that simply waits.
        moving = f", {said}" if said is not None else ""
        # One whose purge was cut short says so, whichever bin command held it back (#180).
        cut_short = f", {vault_bin.CUT_SHORT_WORDS}" if entry.purge_cut_short else ""
        print(f"{_bin_line(entry)}")
        print(f"    {_size(entry.size)}, purged after {after}{moving}{cut_short}")
        if sender is not None or subject is not None:
            who = safe_line(sender) if sender is not None else "(no sender)"
            what = safe_line(subject) if subject is not None else "(no subject)"
            print(f"    {who}: {what}")
    total = sum(entry.size for entry in listed)
    print(
        f"{_entries(len(listed)).capitalize()}, {_size(total)}, kept for "
        f"{_count(config.bin_retention_days, 'day')} each; mail-archive bin restore ID puts one "
        "back."
    )
    return 0


def _bin_restore(args: argparse.Namespace, backends: Backends) -> int:
    vault = open_vault(_load(backends).vault)
    with vault_lock(backends.data_dir / LOCK_DIR, vault), _vault_db(vault) as vault_db:
        restored = vault_bin.restore(vault, vault_db, args.id)
    print(f"Restored entry {args.id} to {safe_line(restored.entry.path)}.")
    if restored.held_back:  # Its purge was cut short, and its file held back, whole (#147).
        print(
            f"  entry {args.id} was being purged when mail-archive stopped; its file was held "
            "back, not deleted"
        )
    _report_finished(restored.finished, "this restore")
    return 0


def _report_finished(finished: Sequence[Entry], by: str) -> None:
    """Name each purge cut short after its delete, by a crash or by a flush that failed, which
    the recovery a bin command ran first finished, its file gone (#284).

    Args:
        finished: Their entries, as :func:`mail_archive.core.bin.finished_purges` gives them.
        by: The command, as its lines name it, such as ``this purge``.
    """
    for entry in finished:
        print(
            f"  entry {entry.id}'s purge had been cut short after its file was deleted, and {by} "
            "finished it"
        )


def _bin_purge(args: argparse.Namespace, backends: Backends) -> int:
    config = _load(backends)
    vault = open_vault(config.vault)
    days = config.bin_retention_days if args.older_than is None else args.older_than
    with vault_lock(backends.data_dir / LOCK_DIR, vault), _vault_db(vault) as vault_db:
        report = vault_bin.purge(vault, vault_db, older_than=timedelta(days=days))
    for entry, why in report.failed:
        print(f"  couldn't purge entry {entry.id}, {safe_line(entry.location)}: {safe_line(why)}")
    # Its file has gone, but a power cut could bring it back until its directory is flushed: the
    # entry stays mid-purge, and the next bin command's recovery finishes the purge (#201, #284).
    for entry, why in report.unflushed:
        print(
            f"  couldn't finish purging entry {entry.id}, {safe_line(entry.location)}: its file "
            f"was deleted, but flushing its directory failed ({safe_line(why)}), so the delete "
            "may not last until it is flushed; the next bin command finishes the purge"
        )
    # A purge an earlier run was cut short in left its entry whole in the bin, and a recovery,
    # this one's or an earlier bin command's, held it back rather than taking it for unstarted,
    # as its row says (#147, #180). One that was due, this purge then took: it is one of those
    # purged, not also one held back (#149). One whose delete this purge couldn't flush isn't
    # whole any more, and the line above names it (#284).
    purged = {entry.id for entry in report.purged}
    unflushed = {entry.id for entry, _ in report.unflushed}
    for entry in report.held_back:
        if entry.id in unflushed:
            continue
        became = (
            "this purge finished it"
            if entry.id in purged
            else "was held back whole rather than deleted"
        )
        print(f"  entry {entry.id} was being purged when mail-archive stopped, and {became}")
    _report_finished(report.finished, "this purge")
    age = f"{_count(days, 'day')} ago or more"
    if report.purged:
        which = f": those removed {age}" if days else ""
        print(
            f"Purged {_entries(len(report.purged))} from the vault bin, "
            f"{_size(report.bytes)}{which}."
        )
    elif not report.failed and not report.unflushed:
        held = f"holds nothing removed {age}" if days else "is empty"
        nothing = "Nothing else to purge" if report.finished else "Nothing to purge"
        print(f"{nothing}: the vault bin {held}.")
    return 2 if report.failed or report.unflushed else 0


# --- Sending (#18) ---------------------------------------------------------------------------


def _send(args: argparse.Namespace, backends: Backends) -> int:
    config = _load(backends)
    path = args.file.expanduser()
    prepared = prepare(path.read_bytes())
    identity = config.sender(prepared.sender)
    if identity is None:
        # Exits 1, as a message that wasn't sent does; 2 says it was sent but not filed.
        raise OutboxError(
            f"{path}: its From, {prepared.sender}, isn't the address of any identity in the "
            "config file, so nothing was staged or sent; add one under [[identities]]"
        )
    server, account = _sender_parts(config, identity.smtp_server, identity.account)
    # Read before anything is staged, so that a password that can't be had stages nothing.
    password = backends.read_smtp_password(server)
    vault = open_vault(config.vault, create=True, check_mounts=backends.check_mounts)
    lock_dir = backends.data_dir / LOCK_DIR
    with contextlib.ExitStack() as held, _vault_db(vault) as vault_db:
        with vault_lock(lock_dir, vault):
            message = stage(
                vault, vault_db, prepared, identity, undo_seconds=config.undo_send_seconds
            )
            # Held from here to the end, so that no other run sends it meanwhile, and so that a
            # run killed during its undo window leaves it free, ready to retry or discard.
            held.enter_context(outbox_lock(lock_dir, vault, message.id))
        print(
            safe_line(
                f"Staged message {message.id} in the outbox, {vault.root / message.path}: "
                f"from {message.sender} to {_count(len(message.recipients), 'recipient')}, "
                f'"{message.subject or "(no subject)"}".'
            )
        )
        if prepared.added:
            them = "them" if len(prepared.added) > 1 else "one"
            print(f"  It had no {' or '.join(prepared.added)}: the staged copy has {them} now.")
        if not _count_down(config.undo_send_seconds):
            print(
                f"Cancelled: message {message.id} wasn't sent, and waits in the outbox. "
                f"mail-archive outbox retry {message.id} sends it; mail-archive outbox discard "
                f"{message.id} discards it.",
                file=sys.stderr,
            )
            return 130
        return _deliver(
            backends, vault, vault_db, message, server, account, password, lock_dir=lock_dir
        )


def _sender_parts(config: Config, server_name: str, account_id: str) -> tuple[SmtpServer, Account]:
    """Find the SMTP server and the account a message goes through and is filed in.

    Raises:
        ConfigError: If the config file no longer has either, as for a message staged before
            the file changed.
    """
    server = config.smtp_server(server_name)
    if server is None:
        raise ConfigError(config.path, "smtp_servers", f"there's no SMTP server {server_name!r}")
    account = next((each for each in config.accounts if each.id == account_id), None)
    if account is None:
        raise ConfigError(config.path, "accounts", f"there's no account with the id {account_id!r}")
    return server, account


def _count_down(seconds: int) -> bool:
    """Wait out the undo window, saying how long is left, unless Ctrl-C cancels it.

    Returns:
        True once the window is over; False if Ctrl-C cancelled it.
    """
    if seconds <= 0:
        return True
    live = sys.stderr.isatty()
    try:
        for left in range(seconds, 0, -1):
            if live or left == seconds:
                ending = "\r" if live else "\n"
                print(f"Sending in {left} s; Ctrl-C cancels it. ", end=ending, file=sys.stderr)
            sleep(1)
    except KeyboardInterrupt:
        if live:
            print(file=sys.stderr)
        return False
    if live:
        print(file=sys.stderr)
    return True


def _deliver(
    backends: Backends,
    vault: Vault,
    vault_db: sqlite3.Connection,
    message: OutboxMessage,
    server: SmtpServer,
    account: Account,
    password: str,
    *,
    lock_dir: Path,
    resend: bool = False,
) -> int:
    """Send a message the user asked to send, then file it, while holding its lock.

    Ctrl-C while it is sent or filed stops the run with what the outbox recorded said, and its
    code: a message left sending may have been sent, as one whose connection was lost may.

    Returns:
        The exit code: 0 once it is sent and filed, 2 if it was sent but not filed, and 1 if it
        wasn't sent, or may have been.
    """

    def waiting(failed: OutboxMessage, seconds: float) -> None:
        print(
            f"  Not sent yet: {safe_line(failed.error or '')}. Trying again in {seconds:g} s.",
            file=sys.stderr,
        )

    connect = partial(backends.open_smtp, server, password=password)
    del password  # Kept only by connect, for the call that needs it.
    interrupted = False
    try:
        message = send_staged(
            vault,
            vault_db,
            message.id,
            connect=connect,
            resend=resend,
            sleep=sleep,
            waiting=waiting,
        )
    except KeyboardInterrupt:
        interrupted = True  # After the countdown: what it left is as recorded.
        message = outbox_message(vault_db, message.id)
    finally:
        del connect
    number = message.id
    error = safe_line(message.error or "")
    if message.state is State.SENDING:
        why = "Ctrl-C stopped mail-archive while it was on its way" if interrupted else error
        print(
            f"mail-archive: error: message {number} may have been sent: {why}. Check with a "
            f"recipient, or in your Sent folder; mail-archive outbox retry {number} --resend "
            f"sends it again, and mail-archive outbox discard {number} discards it.",
            file=sys.stderr,
        )
        return 1
    if message.state is not State.SENT:
        if interrupted:
            error = f"{error}; Ctrl-C stopped mail-archive" if error else "Ctrl-C stopped it"
        print(
            f"mail-archive: error: message {number} wasn't sent: {error}. It waits in the "
            f"outbox: mail-archive outbox retry {number} tries again, and mail-archive outbox "
            f"discard {number} discards it.",
            file=sys.stderr,
        )
        return 1
    print(f"Sent message {number}: the server said {safe_line(message.reply or '')!r}.")
    if interrupted:  # The server took it just before Ctrl-C.
        note_problem(vault_db, number, _STOPPED_BEFORE_FILING)
        return _not_filed(number, _STOPPED_BEFORE_FILING)
    return _file(backends, vault, vault_db, number, account, server, lock_dir=lock_dir)


#: Why a sent message wasn't filed when Ctrl-C stopped the run first.
_STOPPED_BEFORE_FILING = "Ctrl-C stopped mail-archive before it was added to the Sent folder"


def _file(
    backends: Backends,
    vault: Vault,
    vault_db: sqlite3.Connection,
    number: int,
    account: Account,
    server: SmtpServer,
    *,
    lock_dir: Path,
) -> int:
    """Add a sent message to its account's Sent folder, on a writable connection of its own
    that logs out at the end (D6), unless Gmail files it itself, as it does with what its own
    SMTP server sends for a Gmail account.

    Returns:
        The exit code: 0 once it is filed, and 2 if it couldn't be, Ctrl-C having stopped it
        first included.
    """
    try:
        password = backends.read_password(account)
        with backends.open_writable_session(account, password=password) as session:
            del password  # Keep it out of tracebacks that show local variables.
            message = file_sent(vault, vault_db, number, session, smtp_host=server.host)
    except (ImapError, CredentialError) as error:
        problem = f"couldn't add it to the Sent folder: {error}"
        note_problem(vault_db, number, problem)
        return _not_filed(number, problem)
    except OutboxError as error:
        return _not_filed(number, str(error))
    except KeyboardInterrupt:
        message = outbox_message(vault_db, number)
        if message.state is not State.FILED:  # Else it stopped only the logout.
            note_problem(vault_db, number, _STOPPED_BEFORE_FILING)
            return _not_filed(number, _STOPPED_BEFORE_FILING)
    if message.sent_folder is None:
        print(f"  Gmail files it in Sent Mail itself; the vault keeps it, {message.path}.")
    else:
        print(
            safe_line(
                f"  Added it to {message.sent_folder} on {account.id}; the vault keeps it, "
                f"{message.path}."
            )
        )
    forget_lock(lock_dir, vault, number)
    return 0


def _not_filed(number: int, problem: str) -> int:
    """Say that a sent message couldn't be filed, and how to try again.

    Returns:
        The exit code, 2.
    """
    print(
        f"mail-archive: warning: message {number} was sent, but {safe_line(problem)}. "
        f"mail-archive outbox retry {number} tries again; it won't be sent again.",
        file=sys.stderr,
    )
    return 2


#: What each state of a message the outbox lists says, and what can be done with it.
_STATE_WORDS = {
    State.STAGED: "not sent: mail-archive stopped during its undo window",
    State.SENDING: "may have been sent: mail-archive stopped, or lost the connection, while it "
    "was on its way",
    State.FAILED: "not sent",
    State.SENT: "sent, but not in the Sent folder yet",
    State.FILED: "sent and filed",
    State.DISCARDED: "discarded; its file is in the vault bin",
}

_STATE_ACTIONS = {
    State.STAGED: "retry sends it, discard cancels it",
    State.SENDING: "retry --resend sends it again, discard discards it",
    State.FAILED: "retry tries again, discard discards it",
    State.SENT: "retry adds it to the Sent folder",
}


def _outbox_list(args: argparse.Namespace, backends: Backends) -> int:
    config = _load(backends)
    vault = open_vault(config.vault, check_mounts=backends.check_mounts)
    lock_dir = backends.data_dir / LOCK_DIR
    with _vault_db(vault) as vault_db:
        listed = outbox_messages(vault_db)
    shown = [
        each for each in listed if args.all or each.state not in (State.FILED, State.DISCARDED)
    ]
    if not shown:
        print("Nothing waits in the outbox." if listed else "The outbox is empty.")
        return 0
    for message in shown:
        staged_at = message.staged_at.astimezone().strftime("%Y-%m-%d %H:%M")
        busy = message.state in _STATE_ACTIONS and is_held(lock_dir, vault, message.id)
        words = "being worked on by another mail-archive" if busy else _STATE_WORDS[message.state]
        print(
            safe_line(
                f"{message.id:>4}  {staged_at}  {message.sender} to "
                f'{", ".join(message.recipients)}: "{message.subject or "(no subject)"}"'
            )
        )
        print(f"      {words}")
        if message.error and message.state is not State.FILED:
            print(f"      {safe_line(message.error)}")
        if busy or message.state not in _STATE_ACTIONS:
            continue
        missing = _missing_for(config, message)
        if missing is None:
            print(f"      mail-archive outbox {_STATE_ACTIONS[message.state]}")
        elif message.state is State.SENT:
            print(safe_line(f"      {missing}: add it again, and retry adds it to the Sent folder"))
        else:
            print(
                safe_line(
                    f"      {missing}: add it again, and retry sends it; mail-archive outbox "
                    "discard discards it"
                )
            )
    return 0


def _missing_for(config: Config, message: OutboxMessage) -> str | None:
    """Say what a message of the outbox lacks in the config file to be sent or filed, if it
    lacks anything: its account, as after ``account remove``, or its SMTP server."""
    if not any(account.id == message.account for account in config.accounts):
        return f"its account, {message.account!r}, isn't in the config file any more"
    if config.smtp_server(message.smtp_server) is None:
        return f"its SMTP server, {message.smtp_server!r}, isn't in the config file any more"
    return None


def _outbox_retry(args: argparse.Namespace, backends: Backends) -> int:
    config = _load(backends)
    vault = open_vault(config.vault, check_mounts=backends.check_mounts)
    lock_dir = backends.data_dir / LOCK_DIR
    with _vault_db(vault) as vault_db, outbox_lock(lock_dir, vault, args.id):
        message = outbox_message(vault_db, args.id)
        if message.state is State.FILED:
            print(f"Message {message.id} was sent and filed already; there's nothing to retry.")
            return 0
        if message.state is State.DISCARDED:
            raise OutboxError(f"message {message.id} was discarded, so it won't be sent")
        missing = _missing_for(config, message)
        if missing is not None:
            what = "filed" if message.state is State.SENT else "sent"
            raise OutboxError(
                f"message {message.id} can't be {what}: {missing}; add it again, then retry"
            )
        server, account = _sender_parts(config, message.smtp_server, message.account)
        if message.state is State.SENT:
            return _file(backends, vault, vault_db, message.id, account, server, lock_dir=lock_dir)
        if message.state is State.SENDING and not args.resend:
            raise OutboxError(
                f"message {message.id} may have been sent already: mail-archive stopped, or "
                "lost the connection, while it was on its way. Check with a recipient, or in "
                f"your Sent folder; mail-archive outbox retry {message.id} --resend sends it "
                "again"
            )
        password = backends.read_smtp_password(server)
        return _deliver(
            backends,
            vault,
            vault_db,
            message,
            server,
            account,
            password,
            lock_dir=lock_dir,
            resend=args.resend,
        )


def _outbox_discard(args: argparse.Namespace, backends: Backends) -> int:
    vault = open_vault(_load(backends).vault, check_mounts=backends.check_mounts)
    lock_dir = backends.data_dir / LOCK_DIR
    with (
        vault_lock(lock_dir, vault),
        _vault_db(vault) as vault_db,
        outbox_lock(lock_dir, vault, args.id),
    ):
        message = discard(vault, vault_db, args.id)
        forget_lock(lock_dir, vault, args.id)
    print(
        f"Discarded message {message.id}: it won't be sent, and its file waits in the vault "
        "bin (mail-archive bin list)."
    )
    return 0


def _smtp_password(args: argparse.Namespace, backends: Backends) -> int:
    config = _load(backends)
    server = config.smtp_server(args.name)
    if server is None:
        raise ConfigError(config.path, "smtp_servers", f"there's no SMTP server {args.name!r}")
    if server.password_cmd is not None:
        print(
            f"mail-archive: error: SMTP server {server.name!r} gets its password from its "
            "password_cmd, so nothing was saved",
            file=sys.stderr,
        )
        return 1
    password = getpass.getpass(f"Password for {server.username} on {server.host}: ")
    if not password:
        print("mail-archive: error: no password given, so nothing was saved", file=sys.stderr)
        return 1
    backends.passwords.store(server.keychain_user, password)
    del password
    print(f"Saved the password for SMTP server {server.name!r} in {backends.passwords.where}.")
    return 0


def _rebuild_index(args: argparse.Namespace, backends: Backends) -> int:
    # Not checked against the vault: a vault.db that can't be read is what rebuild-index is for.
    config = _load(backends, check_vault=False)
    vault = open_vault(config.vault, rebuilding=True)
    progress = _Progress(sys.stderr) if sys.stderr.isatty() else None
    with vault_lock(backends.data_dir / LOCK_DIR, vault), _vault_db(vault) as vault_db:
        try:
            report = rebuild_index(vault, vault_db, progress=progress)
        finally:
            if progress is not None:
                progress.clear()
        # The vault bin's entries that vault.db lost, from the records beside their files (#130).
        binned = vault_bin.record_again(vault, vault_db)
    # vault.db's retirements can't be rebuilt from the files: name each id that now holds mail
    # but is neither listed nor retired, as after vault.db was lost, so it can be retired again.
    unlisted = sorted(
        archived_accounts(vault.root)
        - retired_accounts(vault.root).keys()
        - {account.id for account in config.accounts}
    )
    for found in report.changed:
        print(
            "  changed since it was archived; its record keeps the checksum of the bytes the "
            f"server sent: {safe_line(found)}"
        )
    for found in report.missing:
        print(f"  missing; its record is kept, marked missing: {safe_line(found)}")
    for found in report.found:
        print(f"  back, after it was missing: {safe_line(found)}")
    for recorded, now in report.moved:
        print(f"  moved, with its record, from {safe_line(recorded)} to: {safe_line(now)}")
    for recorded, now in report.renamed:
        print(
            f"  renamed, with its folder's record, from {safe_line(recorded)} to: {safe_line(now)}"
        )
    for found in report.skipped:
        print(f"  left out, as not a vault file or a second file for one: {safe_line(found)}")
    for where, why in binned.unrecorded:  # Its files stay, and doctor names them (#130).
        print(
            f"  not recorded in the vault bin, so its files are kept as they are: "
            f"{safe_line(where)}: {safe_line(why)}"
        )
    print(
        f"Rebuilt vault.db from {_count(report.files, 'file')} in {vault.root}: "
        f"{report.added:,} records added, {report.updated:,} updated, "
        f"{len(report.missing):,} missing."
    )
    if binned.recorded:
        print(
            f"Recorded {_entries(len(binned.recorded))} of the vault bin again, from the record "
            "beside each one's file; mail-archive bin list shows them."
        )
    if unlisted:
        print(safe_line(_to_retire_again(unlisted)))
    return 2 if report.problems or unlisted or binned.unrecorded else 0


def _to_retire_again(unlisted: list[str]) -> str:
    """Say which ids hold mail but are neither listed nor retired, and how to put each right."""
    names = ", ".join(repr(account) for account in unlisted)
    try:
        example = check_account_field("id", unlisted[0])
    except FieldError:
        example = "<id>"  # Not an id the config could hold, as from a damaged vault.db.
    return (
        f"The vault holds mail of {names}, which the config file doesn't list and {DB_FILE} "
        "doesn't record as retired. Every command but rebuild-index and the account commands "
        "refuses until each is listed or retired again: for an account you removed, add it "
        "again with the server "
        f"and user name its mail came from (mail-archive account add --id {example}), then "
        f"remove it (mail-archive account remove {example}), which retires its id again; for "
        "an id you changed, change it back."
    )


def _count(count: int, noun: str) -> str:
    """Say how many of something there are, such as ``1 file`` or ``2,000 files``."""
    return f"{count:,} {noun}" if count == 1 else f"{count:,} {noun}s"


def _size(count: int) -> str:
    """Say how big something is, in decimal units, as macOS's Finder does."""
    if count < 1000:
        return "1 byte" if count == 1 else f"{count:,} bytes"
    value = float(count)
    for unit in ("KB", "MB", "GB"):
        value /= 1000
        if value < 999.95:
            return f"{value:,.1f} {unit}"
    return f"{value / 1000:,.1f} TB"


def _account_add(args: argparse.Namespace, backends: Backends) -> int:
    path, passwords = backends.config_path, backends.passwords
    config = _load(backends, check_vault=False)
    taken = {account.id for account in config.accounts}
    interactive = sys.stdin.isatty()
    if interactive:
        print("Adding an account. Press Enter to accept the [default].")
    if args.preset is not None:
        preset = PRESETS[args.preset]
    else:
        preset = PRESETS[_choose("Provider", list(PRESETS), "custom") if interactive else "custom"]
    field = functools.partial(_field, interactive=interactive)

    email = field("email", args.email, label="Email address")
    while (account_id := field("id", args.id, label="Account id (permanent)")) in taken:
        if args.id is not None or not interactive:
            raise ConfigError(
                path, "accounts", f"there's already an account with the id {account_id!r}"
            )
        print(f"  {account_id!r} is already taken.")
    retired = _retirement(config, account_id)
    if retired is not None and interactive:
        print(
            f"  The id {account_id!r} is retired: its mail in the vault came from user "
            f"{retired.username!r} on {retired.host!r}, and only that user on that server can "
            "carry on with it."
        )
    name = field(
        "name", args.name, label="Name", default=preset.name if preset.host else account_id
    )
    # A retired id's server and user name are offered as answers in a terminal only: a
    # script's add gets nothing it didn't ask for, and is refused if it gives another account.
    offered = retired if interactive else None
    found: Found | None = None
    if preset.host is None:
        # Auto-detection only proposes answers, in a terminal, when asked (#34, D16).
        lookups = backends.lookups
        if interactive and args.host is None and offered is None and lookups is not None:
            found = _look_up(email, lookups)
        if found is not None:
            offered_host: str | None = found.host
        else:
            offered_host = None if offered is None else offered.host
        host = field("host", args.host, label="IMAP server", default=offered_host)
        tls = field(
            "tls",
            args.tls,
            label="TLS: implicit or starttls",
            default="implicit" if found is None else found.tls,
        )
        usual = found.port if found is not None and found.tls == tls else DEFAULT_PORTS[tls]
        port = field("port", args.port, label="Port", default=str(usual), parse=_port)
    else:  # The preset's server, unless an option overrides it.
        host = preset.host if args.host is None else args.host
        tls = "implicit" if args.tls is None else args.tls
        port = DEFAULT_PORTS[tls] if args.port is None else args.port
    if found is not None and found.username is not None:
        login = found.username
    else:
        login = preset.username_for(email) if offered is None else offered.username
    username = field("username", args.username, label="Username", default=login)
    color = field("color", args.color, label="Color", default=unused_color(config.accounts))
    password_cmd = args.password_cmd
    if password_cmd is None and interactive:
        password_cmd = _ask(
            f"Password command (leave empty to keep the password in {passwords.where})", ""
        )
    fields = {
        "id": account_id,
        "name": name,
        "email": email,
        "color": color,
        "host": host,
        "port": port,
        "tls": tls,
        "username": username,
    }
    if password_cmd:
        fields["password_cmd"] = password_cmd
    try:
        account = make_account(fields)
    except FieldError as error:
        raise _UsageError(f"--{error.field.replace('_', '-')}: {error.problem}") from None
    filled_in = {}
    if not interactive and args.username is None:
        filled_in["username"] = "from the email address, as no user name was given"
    if not interactive and args.host is None:
        filled_in["host"] = f"the {args.preset} preset's server, as no server was given"
    conflict = retirement_conflict(account, retired, config.vault, filled_in=filled_in)
    if conflict is not None:  # Refused before the password is asked for, rather than after.
        raise ConfigError(path, "accounts", conflict)

    if account.password_cmd is None:
        # The provider's hint, as when it was chosen, for a server auto-detection found as its.
        if found is not None and found.preset is not None and account.host == found.host:
            preset = PRESETS[found.preset]
        if preset.hint:
            print(preset.hint)
        password = getpass.getpass(f"Password for {account.email}: ")
        if not password:
            print("mail-archive: error: no password given, so nothing was saved", file=sys.stderr)
            return 1
        passwords.store(account.id, password)
        del password
    try:
        resumed = add_account(
            account, path, default_vault=backends.default_vault, required=backends.config_required
        )
    except BaseException:
        if account.password_cmd is None:
            with contextlib.suppress(CredentialError):
                passwords.delete(account.id)
        raise
    print(f"Added account {account.id!r} ({account.email}) to {path}.")
    if account.password_cmd is None:
        print(f"Its password is in {passwords.where}.")
    else:
        print("Its password comes from its password_cmd.")
    if resumed is not None:
        print(
            f"The id {account.id!r} was retired; this account carries on with its mail in the "
            f"vault at {config.vault}."
        )
    return 0


def _look_up(email: str, lookups: Lookups) -> Found | None:
    """Offer to look up an address's server, naming what that asks first, and say whom each
    look-up asks and what was found: the answers to the prompts after it (#34, D16).

    Returns:
        The server found, or None when the user said no or nothing was found.
    """
    try:
        domain = domain_of(email)
    except ValueError:
        return None  # Not a domain that can be looked up: the server is asked for as before.
    question = f"Look up {domain}'s server? It asks {asked(domain)}"
    if _choose(question, ["yes", "no"], "yes") == "no":
        return None
    found = detect(email, lookups, asking=lambda service: print(f"  Asking {service}…"))
    if found is None:
        print(f"  Found nothing for {domain}; give the server yourself.")
    else:
        print(f"  Found by {safe_line(found.source)}: {safe_line(describe(found))}.")
        print("  Press Enter to keep each answer below, or type another.")
    return found


def _retirement(config: Config, account_id: str) -> RetiredAccount | None:
    """Find an id's retirement, if the vault's records can be read; add checks it again."""
    try:
        return retired_accounts(config.vault).get(account_id)
    except sqlite3.Error:
        return None  # add_account reports what's wrong with vault.db.


def _field[T](
    name: str,
    given: T | None,
    *,
    label: str,
    interactive: bool,
    default: str | None = None,
    parse: Callable[[str], T] = str,
) -> T:
    """Return a field's value: the option if given, else an answer to a prompt, else the default.

    An answer to a prompt is checked as it is given, and asked for again if it isn't valid.

    Raises:
        _UsageError: If the field has no default and there's no terminal to ask in.
    """
    if given is not None:
        return given
    if not interactive:
        if default is None:
            raise _UsageError(f"--{name.replace('_', '-')} is needed when not run in a terminal")
        return parse(default)
    while True:
        try:
            return check_account_field(name, parse(_ask(label, default)))
        except FieldError as error:
            print(f"  {error.problem}")


def _ask(label: str, default: str | None) -> str:
    """Ask until there's an answer. An empty answer takes the default, when there is one.

    The default is shown through safe_line(), since it can come from vault.db (D20); a default
    that safe_line() changes is one the field's check then refuses.
    """
    prompt = f"{label} [{safe_line(default)}]: " if default else f"{label}: "
    while True:
        answer = input(prompt).strip()
        if answer or default is not None:
            return answer or default or ""
        print("  This one is needed.")


def _choose(label: str, options: list[str], default: str) -> str:
    while (answer := _ask(f"{label} ({', '.join(options)})", default)) not in options:
        print(f"  Choose one of: {', '.join(options)}")
    return answer


def _port(text: str) -> int:
    try:
        return int(text)
    except ValueError:
        raise FieldError("port", "must be a whole number") from None
