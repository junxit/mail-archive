# mail-archive

A terminal mail client with a vault behind it. Every message the user keeps is saved as a plain
`.eml` file in a Maildir tree on their own disk, and every message shows where it lives: server
only, in your vault, only copy, or on backup drive.

It is a Python 3.15 Textual app, modeled on MailVault's behavior but built clean-room: never copy
code, text or assets from github.com/GraphicMeat/mail-vault-app.

## Read first

1. [docs/decisions.md](docs/decisions.md): settled decisions. They are binding. If one blocks
   you, stop and ask; don't work around it.
2. [docs/ROADMAP.md](docs/ROADMAP.md): the approach, the tickets in order, what builds on what,
   and how a ticket gets done.
3. [docs/PLAN.md](docs/PLAN.md): the design. Architecture, vault format, per-message state, sync,
   safe deletion, TUI layout and keys.
4. [CONTRIBUTING.md](CONTRIBUTING.md): branches, commits, the changelog, pinning and pull requests.

Working on a ticket?
- Read it with `gh issue view <n>`: the body holds the Scope and the acceptance criteria.
- Its first comment is the handoff prompt. `gh issue view <n> --comments` shows only comments,
  so run both.
- Leave criteria marked "(owner check)" unticked, and list their steps in the pull request.

Orchestrating several tickets at once? Follow
[docs/ORCHESTRATION.md](docs/ORCHESTRATION.md) exactly.

Status lives on the GitHub milestones, not in these docs.

## Rules that are easy to break

- **Process model.**
  - `mail_archive.core` never imports Textual; the TUI and CLI both drive core.
  - Network and disk work never runs on the UI thread. It goes in Textual thread workers, or
    on a thread of its own only where D6 names one.
- **Safety (decisions D9).**
  - Archive & delete, and anything automatic, removes mail from the server only after a vault
    copy is verified in the same job.
  - A plain delete (`#`, Bulk Delete) needs no copy. It goes to Trash, is recorded in the
    deleted-mail bin, and its confirmation says the mail isn't in the vault.
  - UID-scoped deletes only, never a plain `EXPUNGE`.
  - "Only copy" requires a complete sweep. Mail in the server's Trash still counts as on the
    server.
  - A UIDVALIDITY change never touches vault files.
  - Vault files are removed only on request, through `.bin/`.
  - Sync and archive use only the read-only IMAP session.
- **Untrusted text (D20).** Mail and server strings go through `safe_text()` before reaching the
  terminal, and are rendered as Rich `Text`, never as markup.
  - One-line fields (subjects, names, addresses, folder names, file names and server messages)
    go through `safe_line()` instead, which also replaces each line break with a space. Bodies
    keep theirs, through `safe_text()`.
- **Vault files (D2).**
  - Each file holds exactly the bytes the server returned; never rewrite them.
  - Names are `<uidvalidity>-<uid>:2,<FLAGS>.eml`, and readers also accept `;`.
- **Words (D10).** "Archive" means save to the vault. Moving mail to the server's Archive folder
  is a move.
- **Dependencies.**
  - Pin exactly, and add a dependency in the pull request that first imports it.
  - No GPL or AGPL.
  - Dependabot updates the Python packages too (D5); its pull requests are reviewed and merged
    like any other.
- **Never in the repo or tests:** real mail or credentials. Tests generate mail with
  `mail_archive.demo`.
- **Bidirectional controls.** Never write U+202A–U+202E or U+2066–U+2069 literally: not in
  files, issues, commits or pull request text. Write the code point (U+202E) or an escape
  (`chr(0x202E)`). The repository check (#45) sees only tracked files.
- **Hands off:** `~/source/junxit/gmail-archiver` and `~/source/junxit/terminal-mail`. Reading
  them for ideas is fine; changing them or importing from them is not (D4).

## Commands

```bash
uv sync --locked --extra dev          # set up exactly what uv.lock pins
uv run mail-archive --demo            # the TUI on the demo mailbox; without --demo, your own mail
uv run pytest -W error                # the fast suite: no network, no Docker, no benchmarks
uv run pytest -m bench                # benchmarks; CI runs them in their own job
uv run pytest -m integration          # Dovecot in Docker; runs in CI, Docker isn't on the owner's Mac
uv run ruff check . && uv run ruff format --check .
```

## Keeping the docs true

Update docs in the same pull request as the change that affects them:

| Change | Doc to update |
|---|---|
| A decision changes (owner approval first) | `docs/decisions.md` |
| Architecture or data flow changes | `docs/PLAN.md` |
| Tickets are added, split or reordered | `docs/ROADMAP.md` |
| A user-facing command, option, config key or data location changes | `README.md` |
| Any pull request | its own `changelog.d/<n>.txt` for each ticket it closes, one line per change (CONTRIBUTING.md) |
