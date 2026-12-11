# Contributing to mail-archive

This is a private, proprietary repository (see [LICENSE](LICENSE)). These rules apply to
everyone who works in it, people and coding agents alike.

## Code of Conduct

- Be respectful and constructive in issues, reviews and commit messages.
- Critique the change, not the person.
- Assume good intent, and ask before assuming a mistake.

## Getting Started

### Read first

1. [docs/decisions.md](docs/decisions.md): decisions settled for Phases 1–5. A change that
   needs to reverse one says so in its pull request and waits for approval.
2. [docs/ROADMAP.md](docs/ROADMAP.md): the approach, the tickets in order, and what builds on
   what.
3. [docs/PLAN.md](docs/PLAN.md): the design those decisions came from.
4. The issue you are working on, including its first comment (the handoff prompt).

[CLAUDE.md](CLAUDE.md) condenses these for Claude Code sessions, which load it automatically.

### Clone and set up

```bash
git clone git@github.com:junxit/mail-archive.git
cd mail-archive
uv sync --locked --extra dev
uv run pytest
```

`uv` reads `.python-version` and uses Python 3.15.2, downloading it if needed.

## How to Contribute

### Work from an issue

Every change starts from a GitHub issue. Each phase of the roadmap is a milestone, and each
issue is sized for one pull request. A pull request may instead close a small group of issues
that change the same code, where [docs/ROADMAP.md](docs/ROADMAP.md) names the group
([D13](docs/decisions.md#d13-tickets-and-workflow)). Check that the issues it depends on are
closed before starting; a group's issues may also depend on each other.

### Branch naming

| Prefix | Use |
|---|---|
| `feature/<issue>-<slug>` | New behavior, e.g. `feature/3-sync-engine` |
| `fix/<issue>-<slug>` | Bug fixes |
| `docs/<issue>-<slug>` | Documentation only |
| `chore/<slug>` | Maintenance: dependencies, CI, tooling |

### Commit messages

```text
<type>: <short summary, imperative, 50 characters or less>

<optional body: what changed and why, wrapped at 72 characters>

Closes #<issue>
```

Types: `feat`, `fix`, `docs`, `refactor`, `test`, `chore`. Don't add `Co-Authored-By`
trailers for AI tools.

### Changelog

Every pull request adds its own file, `changelog.d/<n>.txt`, for each issue `<n>` it closes, or
one named for the branch's slug if it closes none. Each holds one line per change:

```text
- Added|Changed|Fixed|Removed: <one sentence of about 150 characters at most> (#<n>)
```

Why and how go in the pull request. Nothing new goes into `changelog.txt`, whose entries
stay as they are. A release moves the files' lines, with the `[Unreleased]` entries, into
its `[YYYY-MM-DD] - Version X.Y.Z` section, and deletes the files.

### Dependencies

- Pin every dependency exactly (`uv add 'name==1.2.3'`) and commit `uv.lock`.
- Add a dependency in the pull request that first imports it, never ahead of time.
- Check the license before adding anything. GPL and AGPL packages are not allowed, because this
  project is proprietary. [Decision D5](docs/decisions.md#d5-stack-and-dependencies) lists the
  libraries already chosen.
- Upgrades are deliberate: change the pin, then run lint, tests and a build before committing.
- Dependabot proposes upgrades weekly for the Python packages, for GitHub Actions, and for the
  Dovecot image the integration tests run against, pinned by tag and digest in
  `tests/integration/Dockerfile` ([D5](docs/decisions.md#d5-stack-and-dependencies)). Its pull
  requests keep the pins exact; they are reviewed and merged like any other.

## Pull Request Process

1. Push your branch and open a pull request against `main`.
2. Title it like a commit (`feat: add the sync engine`). The description describes the
   current state, not the history, under these headings:
   - what changed and why;
   - `Closes #<issue>`, once for each issue it closes;
   - how it was verified: the commands you ran, and a screenshot or snapshot diff for any
     TUI change;
   - the acceptance criteria; a group's description gives each issue's under a heading of its
     own;
   - deviations from the ticket or the docs;
   - Known limits, one line each, with a follow-up issue for any that needs real work, filed
     as [D13](docs/decisions.md#d13-tickets-and-workflow) says;
   - Calls I made: each reversible choice made without the owner, and how to undo it;
   - worth a close look.

   Each round edits these in place, and the commits record the rounds. Aim for under
   8,000 characters, and about 4,000 more for each issue after the first in a group.
3. CI must pass: `ruff check`, `ruff format --check` and `pytest`, plus the integration job
   once it exists.
4. Reviews follow [ORCHESTRATION.md's Reviews section](docs/ORCHESTRATION.md#reviews): a
   tier by risk, a severity scale and a merge bar.
5. The repository owner reviews every pull request. Coding agents open the pull request and stop
   there. The owner either merges it or approves it in an orchestrating session, which then
   squash-merges it ([docs/ORCHESTRATION.md](docs/ORCHESTRATION.md)). Nothing merges without
   the owner's explicit approval.

## Coding Standards

- **Lint and format:** ruff, configured in `pyproject.toml`, with lines up to 100 characters.
- **Docstrings:** Google style on every public module, class and function.
- **Types:** type hints on all public functions.
- **Spelling:** US English in code, comments, docs and messages.
- **Architecture:**
  - `mail_archive.core` never imports Textual.
  - Network and disk work never runs on the UI thread.
  - Nothing may break the safety invariants in
    [PLAN §5.6](docs/PLAN.md#56-archive-then-delete).
- **Secrets:** credentials come from the OS keychain or a `password_cmd`, never from files,
  arguments or logs. Logs never print message contents.

## Testing Requirements

- Every change comes with tests, and every bug fix with a regression test.
- `uv run pytest` must pass with no network, no credentials and no Docker.
- Tests that need a real IMAP server use the `integration` marker; CI runs them against Dovecot.
- Never commit real mail or real credentials. Tests generate the mail they need.
- Never write a bidirectional control character (U+202A–U+202E, U+2066–U+2069) into a file,
  test data included. A test that needs one builds it from an escape or its code point, such as
  `chr(0x202E)`. `ruff check` and `pytest` fail on a literal one.
- TUI changes need Textual Pilot tests, and snapshot tests once those exist.
- Run tests with warnings as errors before pushing: `uv run pytest -W error`. CI's test jobs run
  them so too.
- A run keeps only its failed tests' temporary directories. `-o tmp_path_retention_policy=all`
  keeps every test's.
- CI's four test jobs share the test files out by `tests/durations.toml`. When they come to take
  much longer than each other, as tests come and go, make the table again from CI's runs with
  `tests/durations.py`, as README's "How to Test" says.

## Issue Reporting

- File bugs and feature requests as GitHub issues in this repository.
- For a bug, include:
  - `mail-archive --version`;
  - the OS and terminal;
  - steps to reproduce;
  - what you expected, and what happened.
- Never paste real mail, addresses or credentials into an issue. Redact log excerpts first.
- Report security problems privately to the repository owner, not in an issue.
