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
issue is sized for one pull request. Check that the issues it depends on are closed before
starting.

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

Every pull request adds lines to `changelog.txt` under an `[Unreleased]` entry at the top,
creating the entry if it isn't there:

```text
[Unreleased]
- Added: <feature>
- Changed: <modification>
- Fixed: <bug fix>
- Removed: <deprecated item>
```

A release renames `[Unreleased]` to `[YYYY-MM-DD] - Version X.Y.Z`.

### Dependencies

- Pin every dependency exactly (`uv add 'name==1.2.3'`) and commit `uv.lock`.
- Add a dependency in the pull request that first imports it, never ahead of time.
- Check the license before adding anything. GPL and AGPL packages are not allowed, because this
  project is proprietary. [Decision D5](docs/decisions.md#d5-stack-and-dependencies) lists the
  libraries already chosen.
- Upgrades are deliberate: change the pin, then run lint, tests and a build before committing.
- Dependabot proposes upgrades weekly for GitHub Actions and for the Dovecot image the
  integration tests run against, pinned by tag and digest in `tests/integration/Dockerfile`. It
  can't handle Python packages until it supports Python 3.15
  ([D5](docs/decisions.md#d5-stack-and-dependencies)), so check those pins by hand whenever you
  touch dependencies.

## Pull Request Process

1. Push your branch and open a pull request against `main`.
2. Title it like a commit (`feat: add the sync engine`). In the description, cover:
   - what changed and why;
   - `Closes #<issue>`;
   - how you verified it: the commands you ran, and a screenshot or snapshot diff for any
     TUI change;
   - anything deferred, with a follow-up issue.
3. CI must pass: `ruff check`, `ruff format --check` and `pytest`, plus the integration job
   once it exists.
4. The repository owner reviews every pull request. Coding agents open the pull request and stop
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
- Run tests with warnings as errors before pushing: `uv run pytest -W error`.

## Issue Reporting

- File bugs and feature requests as GitHub issues in this repository.
- For a bug, include:
  - `mail-archive --version`;
  - the OS and terminal;
  - steps to reproduce;
  - what you expected, and what happened.
- Never paste real mail, addresses or credentials into an issue. Redact log excerpts first.
- Report security problems privately to the repository owner, not in an issue.
