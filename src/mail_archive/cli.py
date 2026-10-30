"""Command-line entry point for ``mail-archive``.

Typical usage example:

    mail-archive            # open the TUI
    mail-archive --version
"""

import argparse
from collections.abc import Sequence

from mail_archive import __version__


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser for the ``mail-archive`` command.

    Returns:
        The configured parser.
    """
    parser = argparse.ArgumentParser(
        prog="mail-archive",
        description="A terminal mail client that keeps every message as a plain .eml file.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Parse the command line and open the TUI.

    Args:
        argv: Arguments to parse instead of ``sys.argv[1:]``.

    Returns:
        The process exit code.
    """
    build_parser().parse_args(argv)
    # Imported here so that --version does not pay for loading Textual.
    from mail_archive.tui.app import MailArchiveApp

    MailArchiveApp().run()
    return 0
