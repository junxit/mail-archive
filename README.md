# mail-archive

A terminal mail client with a vault behind it. It reads, searches and threads mail like any
client, and saves every message you keep to your own disk as a plain `.eml` file, so you can
delete it from the server and still have it. Every message shows where it lives: on the server,
in your vault, in both, or only in your vault.

It is modeled on [MailVault](https://github.com/GraphicMeat/mail-vault-app), a desktop app,
and reimplemented from scratch for the terminal in Python and [Textual](https://textual.textualize.io/).

> **Proprietary.** All rights reserved. See [LICENSE](LICENSE).

**Status:** Phase 0 (project setup) is done. `mail-archive` opens an empty three-pane shell.
Phases 1–5 are planned as [GitHub milestones](https://github.com/junxit/mail-archive/milestones).

---

## Contents

- [Documentation](#documentation)
- [Prerequisites](#prerequisites)
- [Installation](#installation)
- [How to Run](#how-to-run)
- [How to Test](#how-to-test)
- [Project layout](#project-layout)
- [How to Delete / Uninstall](#how-to-delete--uninstall)
- [Assumptions](#assumptions)

---

## Documentation

| Document | What it covers |
|---|---|
| [docs/ROADMAP.md](docs/ROADMAP.md) | The approach and the steps: every ticket in order, with what it builds on, what can run in parallel, and how a ticket gets done |
| [docs/PLAN.md](docs/PLAN.md) | Design: architecture, vault format, per-message state, sync, safe deletion, TUI mockups, keys, roadmap |
| [CLAUDE.md](CLAUDE.md) | Short version of the rules, which Claude Code loads into every session in this repo |
| [docs/decisions.md](docs/decisions.md) | Decisions settled for Phases 1–5. Read this before changing anything structural |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Branches, commits, the changelog, dependency pinning and pull requests |
| [changelog.txt](changelog.txt) | What changed in each version |

---

## Prerequisites

| Requirement | Version |
|---|---|
| Operating system | macOS (Apple Silicon or Intel) or Linux |
| Python | **3.15** or newer; `uv` downloads it if you don't have it |
| [`uv`](https://docs.astral.sh/uv/) | 0.13.6 (what CI uses; any recent release works) |
| pip | Not needed; `uv` manages the environment |
| Terminal | Unicode and 256 colors or better |

External services: none yet. From Phase 1 you need an IMAP account with an app password, or
you can try everything with the built-in demo mailbox.

---

## Installation

```bash
git clone git@github.com:junxit/mail-archive.git
cd mail-archive

# Create .venv and install exactly what uv.lock lists, including the test tools
uv sync --locked --extra dev
```

Verify:

```bash
uv run mail-archive --version
```

To put `mail-archive` on your `PATH` outside the project:

```bash
uv tool install --from . mail-archive
```

---

## How to Run

```bash
# Open the TUI (an empty three-pane shell until Phase 1). Press q to quit.
uv run mail-archive

# Print the version
uv run mail-archive --version

# The same, run as a module
uv run python -m mail_archive
```

---

## How to Test

```bash
# Tests
uv run pytest

# Lint and formatting, as CI runs them
uv run ruff check .
uv run ruff format --check .
```

The suite needs no network, no credentials and no Docker. CI runs the same three commands on
every push to `main` and on every pull request.

The IMAP contract suite, in `tests/contract/`, runs the same tests against every
implementation of the IMAP session: today the in-memory fake server, in plain and Gmail mode.
The fake server's own scenarios (new mail, expunges, flag changes, UIDVALIDITY resets, missing
capabilities and injected failures) are tested in `tests/demo/`.

---

## Project layout

```text
mail-archive/
├── src/mail_archive/
│   ├── __init__.py      version
│   ├── __main__.py      python -m mail_archive
│   ├── cli.py           command-line entry point
│   ├── core/            the library under the TUI and CLI; never imports Textual
│   │   ├── imap.py      the IMAP session protocol, its errors and decoding helpers
│   │   └── models.py    what IMAP sessions return: folders, header rows, messages
│   ├── demo/
│   │   └── fake_server.py  an in-memory IMAP server, for tests and --demo
│   └── tui/app.py       the Textual app
├── tests/               pytest suite: core/, demo/, and the IMAP contract suite in contract/
├── docs/                design and decisions
├── .github/             CI workflow and Dependabot configuration
├── pyproject.toml       metadata and exact dependency pins
└── uv.lock              the locked dependency set
```

---

## How to Delete / Uninstall

```bash
# Remove Python cache files
find . -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null
find . -type f -name "*.pyc" -delete
find . -type f -name "*.pyo" -delete

# Remove virtual environments
rm -rf .venv venv ENV .uv

# Remove build artifacts
rm -rf build dist *.egg-info .eggs

# Remove test/coverage artifacts
rm -rf .pytest_cache .coverage htmlcov .tox

# Remove the lint cache
rm -rf .ruff_cache
```

If you installed it as a tool:

```bash
uv tool uninstall mail-archive
```

The app writes nothing outside this folder yet. When Phase 1 adds the vault, config and app
data, this section will list where they live and how to remove them.

---

## Assumptions

- **macOS first, Linux second.** Windows is not supported.
- **Python 3.15 or newer.** Every dependency is pinned to an exact version, and CI installs
  from `uv.lock` with `--locked`, so nothing upgrades without a deliberate change.
- **Clean-room.** MailVault's repository has no license, so no code, text or assets come from
  it. Only its behavior and layout are mimicked, and its name is not used.
- **No mail in the repository.** `.gitignore` excludes `*.eml`, `*.mbox`, `Maildir/` and
  SQLite files. Tests generate the mail they need.
- **The databases need no setup.** From Phase 1 the app keeps two SQLite files that it
  creates and migrates itself ([decisions D8](docs/decisions.md#d8-databases)).
