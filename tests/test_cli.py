"""Tests for the command-line entry point."""

from importlib.metadata import version

import pytest

from mail_archive import __version__
from mail_archive.cli import main


def test_version_prints_name_and_version(capsys: pytest.CaptureFixture[str]) -> None:
    """``--version`` prints the program name and version, then exits cleanly."""
    with pytest.raises(SystemExit) as exit_info:
        main(["--version"])
    assert exit_info.value.code == 0
    assert capsys.readouterr().out.strip() == f"mail-archive {__version__}"


def test_version_matches_package_metadata() -> None:
    """``__version__`` and the version in pyproject.toml never drift apart."""
    assert __version__ == version("mail-archive")
