"""No tracked text file holds a bidirectional control character.

These characters change the order in which text is displayed, so code and docs can read
differently from what they do: CVE-2021-42574, "Trojan Source". They are invisible too, so no
file holds one itself. A test that needs one builds it from an escape or its code point, such as
``chr(0x202E)``, as the tests here do.

ruff's PLE2502 catches them in Python files. The scan here reads every tracked text file in
``src/``, ``tests/``, ``docs/`` and ``.github/``, and the top-level ``.md``, ``.txt``, ``.toml``,
``.yml`` and ``.yaml`` files, and names the file and line of each one it finds. Tracked means
what ``git ls-files`` lists, so ``.venv/``, caches and other generated files stay out.
"""

import os
import re
import subprocess
import unicodedata
from collections.abc import Iterable
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]

# The scan reads every tracked file in these directories, and the top-level files with these
# suffixes. ruff checks Python files wherever they are.
DIRECTORIES = frozenset({"src", "tests", "docs", ".github"})
TOP_LEVEL_SUFFIXES = frozenset({".md", ".txt", ".toml", ".yml", ".yaml"})

# U+202A to U+202E (the embeddings, the overrides and their pop) and U+2066 to U+2069 (the
# isolates and theirs). The pattern holds escapes, so this file never holds the characters.
BIDI_CONTROL = re.compile(r"[\u202a-\u202e\u2066-\u2069]")

HOW_TO_FIX = (
    "Bidirectional control characters (CVE-2021-42574) make text display differently from what "
    "it says. Delete each one, or where one is needed, write it as an escape such as \\u202e or "
    "a code point such as chr(0x202E)."
)


def _tracked(root: Path) -> list[str]:
    """List the files git tracks in a repository.

    Args:
        root: The repository's top-level directory.

    Returns:
        Each file's path relative to ``root``, with ``/`` separators.
    """
    result = subprocess.run(
        ["git", "ls-files", "-z"],  # noqa: S607 - git from PATH, with fixed arguments
        cwd=root,
        capture_output=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    return [os.fsdecode(name) for name in result.stdout.split(b"\0") if name]


def _is_scanned(name: str) -> bool:
    """Say whether the scan reads a file.

    Args:
        name: The file's path relative to the repository's root, with ``/`` separators.

    Returns:
        True for a file at any depth in :data:`DIRECTORIES`, and for a top-level file with a
        suffix in :data:`TOP_LEVEL_SUFFIXES`.
    """
    path = PurePosixPath(name)
    if len(path.parts) > 1:
        return path.parts[0] in DIRECTORIES
    return path.suffix.lower() in TOP_LEVEL_SUFFIXES


def _find(root: Path, names: Iterable[str]) -> list[str]:
    """Find the bidirectional control characters in some files.

    A file that holds a NUL byte is binary and is skipped, as is a tracked file that is gone from
    the working tree. The rest are read as UTF-8 with any invalid bytes replaced, so a stray bad
    byte can't hide a character.

    Args:
        root: The directory the names are relative to.
        names: The files' paths.

    Returns:
        ``path:line:column: U+XXXX NAME`` for each character, in order.
    """
    found = []
    for name in names:
        path = root / name
        if not path.is_file():
            continue
        data = path.read_bytes()
        if b"\0" in data:
            continue
        lines = data.decode("utf-8", errors="replace").split("\n")
        for number, line in enumerate(lines, start=1):
            for match in BIDI_CONTROL.finditer(line):
                character = match.group()
                found.append(
                    f"{name}:{number}:{match.start() + 1}: "
                    f"U+{ord(character):04X} {unicodedata.name(character)}"
                )
    return found


def test_no_tracked_text_file_holds_a_bidirectional_control() -> None:
    """The repository passes the scan, which reads a file from each place it covers."""
    scanned = [name for name in _tracked(ROOT) if _is_scanned(name)]
    # A scan that read nothing would pass, so first check that it reads what it should.
    assert {
        "pyproject.toml",
        ".github/workflows/ci.yml",
        "docs/decisions.md",
        "src/mail_archive/__init__.py",
        "tests/test_no_bidi_controls.py",
    } <= set(scanned)
    found = _find(ROOT, scanned)
    assert not found, "\n".join([*found, HOW_TO_FIX])


def test_the_scan_reads_the_listed_places() -> None:
    """Every file under src/, tests/, docs/ and .github/ is read, and some top-level files."""
    scanned = [
        "src/mail_archive/cli.py",
        "tests/integration/dovecot/mail.conf",
        "docs/PLAN.md",
        ".github/workflows/ci.yml",
        "README.md",
        "changelog.txt",
        "pyproject.toml",
        "settings.yml",
        "settings.yaml",
        "NOTES.TXT",
    ]
    skipped = [
        "LICENSE",
        "uv.lock",
        ".gitignore",
        ".python-version",
        "noxfile.py",  # ruff checks Python files wherever they are
        "scripts/notes.md",
        "documents/notes.md",
    ]
    assert [name for name in scanned + skipped if _is_scanned(name)] == scanned


def test_a_literal_control_fails_with_its_file_and_line(tmp_path: Path) -> None:
    """Each of the nine characters is reported, in any kind of file; its neighbors aren't."""
    files = {
        "src/mail_archive/a.py": f"x = 1\ny = '{chr(0x202A)}'\n",
        "tests/b.py": f"# {chr(0x202B)} and {chr(0x202C)}\n",
        "docs/c.md": f"\n\n{chr(0x202D)}\n",
        ".github/workflows/d.yml": f"on: push\r\nname: {chr(0x202E)}\r\n",
        "README.md": chr(0x2066),
        "changelog.txt": f"- Added: {chr(0x2067)}\n",
        "pyproject.toml": f"# {chr(0x2068)}\n",
        "e.yaml": f"a: b{chr(0x2069)}\n",
        # Neighbors of the two ranges: a paragraph separator, a narrow no-break space, an
        # unassigned code point and a deprecated format character.
        "docs/f.md": "".join(map(chr, [0x2029, 0x202F, 0x2065, 0x206A])) + "\n",
    }
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text, encoding="utf-8", newline="")
    assert _find(tmp_path, files) == [
        "src/mail_archive/a.py:2:6: U+202A LEFT-TO-RIGHT EMBEDDING",
        "tests/b.py:1:3: U+202B RIGHT-TO-LEFT EMBEDDING",
        "tests/b.py:1:9: U+202C POP DIRECTIONAL FORMATTING",
        "docs/c.md:3:1: U+202D LEFT-TO-RIGHT OVERRIDE",
        ".github/workflows/d.yml:2:7: U+202E RIGHT-TO-LEFT OVERRIDE",
        "README.md:1:1: U+2066 LEFT-TO-RIGHT ISOLATE",
        "changelog.txt:1:10: U+2067 RIGHT-TO-LEFT ISOLATE",
        "pyproject.toml:1:3: U+2068 FIRST STRONG ISOLATE",
        "e.yaml:1:5: U+2069 POP DIRECTIONAL ISOLATE",
    ]


def test_escaped_forms_pass(tmp_path: Path) -> None:
    """Escapes and code points that stand for the characters aren't the characters."""
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_text.py").write_text(
        "OVERRIDE = chr(0x202E)\n"
        "ISOLATE = '\\u2066'\n"
        "NAMED = '\\N{RIGHT-TO-LEFT OVERRIDE}'\n"
        "LONG = '\\U00002069'\n"
        "ENCODED = b'\\xe2\\x80\\xae'\n"
        "# U+202A to U+202E, and &#x2067; in HTML\n",
        encoding="utf-8",
    )
    assert _find(tmp_path, ["tests/test_text.py"]) == []


def test_binary_and_missing_files_are_skipped(tmp_path: Path) -> None:
    """A file with a NUL byte is binary, and a stray invalid byte doesn't hide a character."""
    override = chr(0x202E).encode()
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "image.png").write_bytes(b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR" + override)
    (tmp_path / "docs" / "latin-1.md").write_bytes(b"caf\xe9\n" + override + b"\n")
    names = ["docs/image.png", "docs/latin-1.md", "docs/deleted.md"]
    assert _find(tmp_path, names) == ["docs/latin-1.md:2:1: U+202E RIGHT-TO-LEFT OVERRIDE"]
