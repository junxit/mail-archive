"""Exporting from the TUI (``X``, #17): a folder's, a view's or the chosen messages' vault mail,
to an MBOX file or ``.eml`` files, as a job on a thread worker (D6).

What it writes, and how it never replaces a file, is :mod:`mail_archive.core.exchange`'s. This
module only gathers what the screen chose, runs the export under the vault's lock, as the CLI
does, and says how it went: in the status bar as it goes, and in a notification at the end.
Every name it says can come from mail or a server, so notes are drawn on one line as plain text
(D20), as :class:`~mail_archive.tui.work.Reporter` draws them.
"""

import logging
import sqlite3
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import tzinfo
from pathlib import Path

from mail_archive.backends import Backends
from mail_archive.config import Config
from mail_archive.core.db import CACHE, CACHE_FILE, DatabaseError
from mail_archive.core.db import connect as connect_database
from mail_archive.core.exchange import (
    ExchangeError,
    ExportProgress,
    ExportResult,
    Format,
    export_eml,
    export_mbox,
    listed_keys,
    vault_copies,
)
from mail_archive.core.listing import Listed
from mail_archive.core.state import attach_vault
from mail_archive.core.sync import LOCK_DIR
from mail_archive.core.vault import MARKER, VaultBusy, VaultError, open_vault, vault_lock
from mail_archive.tui.screens.attachments import shown_path
from mail_archive.tui.work import Reporter, Severity

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Target:
    """What an export takes: a folder's, All Inboxes' or a view's mail, or some messages.

    Attributes:
        label: What the dialog and the notes call it, such as ``INBOX · Work``. Drawn on one
            line as plain text (D20).
        name: What the file is called by default, before ``.mbox``: the folder's or the view's
            name, made safe by :func:`~mail_archive.core.exchange.file_stem`.
        listed: The folder's, All Inboxes' or the view's mail, as the list reads it; None for
            messages chosen.
        keys: The messages chosen, each as ``(kind, id)``, when ``listed`` is None.
    """

    label: str
    name: str
    listed: Listed | None = None
    keys: tuple[tuple[int, int], ...] = ()


def export(
    reporter: Reporter,
    *,
    backends: Backends,
    config: Config,
    target: Target,
    written_as: Format,
    destination: Path,
    tz: tzinfo | None = None,
) -> None:
    """Export a target's vault mail: a job's body.

    Every error it can expect becomes a notification that gives the reason.

    Args:
        reporter: The job's reporter; its job's event stops the export between messages.
        backends: What the run works on.
        config: The run's config.
        target: What to export.
        written_as: An MBOX file or ``.eml`` files.
        destination: The new MBOX file, or the directory for the ``.eml`` files.
        tz: The time zone of the ``.eml`` files' names; None for the local one.
    """
    try:
        result = _export(reporter, backends, config, target, written_as, destination, tz)
    except VaultBusy:
        reporter.note(
            "Can't export yet: another mail-archive command is using the vault; try again once "
            "it has finished",
            "warning",
        )
    except ExchangeError as error:
        reporter.note(f"Can't export {target.label}: {error}", "error")
    except (VaultError, OSError, DatabaseError, sqlite3.Error) as error:
        why = error.strerror if isinstance(error, OSError) and error.strerror else str(error)
        reporter.note(f"Can't export {target.label}: {why}", "error")
    else:
        if isinstance(result, str):
            reporter.note(result)
        else:
            reporter.note(*said(result, target, written_as))


def _export(
    reporter: Reporter,
    backends: Backends,
    config: Config,
    target: Target,
    written_as: Format,
    destination: Path,
    tz: tzinfo | None,
) -> ExportResult | str:
    """Do what :func:`export` says.

    Returns:
        What it wrote, or why there was nothing to write.
    """
    if not (config.vault / MARKER).is_file():
        return f"Nothing to export from {target.label}: there's no vault yet."
    vault = open_vault(config.vault, check_mounts=backends.check_mounts)
    with (
        closing(connect_database(backends.data_dir / CACHE_FILE, CACHE)) as cache,
        vault_lock(backends.data_dir / LOCK_DIR, vault),
        attach_vault(cache, vault),
    ):
        keys: Sequence[tuple[int, int]] = target.keys
        if target.listed is not None:
            keys = listed_keys(cache, target.listed)
        chosen = vault_copies(cache, keys)
        if not chosen.copies:
            return nothing_to_export(target, chosen.missing)

        def progress(event: ExportProgress) -> None:
            reporter.progress(f"{event.done:,} of {event.total:,} messages")

        if written_as is Format.MBOX:
            return export_mbox(
                vault, chosen, destination, progress=progress, cancel=reporter.job.event
            )
        return export_eml(
            vault, chosen, destination, tz=tz, progress=progress, cancel=reporter.job.event
        )


def nothing_to_export(target: Target, missing: int) -> str:
    """Say that a target has no mail in the vault to export.

    Args:
        target: What was to be exported.
        missing: How many of its messages the vault holds no copy of.

    Returns:
        What to say.
    """
    if not missing:
        return f"Nothing to export: {target.label} holds no mail."
    if missing == 1:
        return f"Nothing to export: {target.label} isn't in your vault yet; archive it first."
    return (
        f"Nothing to export: none of the {missing:,} messages of {target.label} is in your "
        "vault yet; archive them first."
    )


def said(result: ExportResult, target: Target, written_as: Format) -> tuple[str, Severity]:
    """Say what an export did, and how sure it is.

    Args:
        result: What it did.
        target: What it exported.
        written_as: An MBOX file or ``.eml`` files.

    Returns:
        The note, and its severity.
    """
    messages = "1 message" if result.exported == 1 else f"{result.exported:,} messages"
    where = shown_path(result.destination)
    if result.cancelled and written_as is Format.MBOX:
        return f"Export of {target.label} stopped; no file was written.", "warning"
    text = f"Exported {messages} of {target.label} to {where}."
    if result.cancelled:
        text = f"Export of {target.label} stopped after {messages}, in {where}."
    severity: Severity = "information"
    if result.missing:
        left = "1 message isn't" if result.missing == 1 else f"{result.missing:,} messages aren't"
        text += f" {left} in your vault, so left out."
    if result.failed:
        count = len(result.failed)
        failed = "1 vault file" if count == 1 else f"{count:,} vault files"
        text += f" {failed} couldn't be read: mail-archive doctor checks the vault."
        severity = "warning"
        # Only the count: the paths name folders, and the log never holds mail's contents (D16).
        logger.warning("export: %d vault files couldn't be read", count)
    return text, severity
