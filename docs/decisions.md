# Decisions

Settled on 2026-10-30, at the end of Phase 0. They bind every pull request in Phases 1–5. A
change that needs to reverse one must say so in its pull request and get the owner's approval
first; it must not quietly work around one.

Each entry gives what was decided, and why where it isn't obvious. The design detail behind
them is in [PLAN.md](PLAN.md).

## D1. What we are building

A terminal mail client that mimics MailVault's behavior and layout ([PLAN §2](PLAN.md#2-what-mailvault-is)).

**Clean-room.** MailVault's repository has no license, so all rights are reserved. Do not copy
its code, text, icons, palette values, tracker lists or demo content. Do not use the MailVault
name or logo.

## D2. Vault file format: `.eml` files with MailVault-style names

```text
<vault>/Maildir/<account-id>/<folder>/cur/<uidvalidity>-<uid>:2,<FLAGS>.eml
```

**Content**

- One file per message, holding exactly the bytes `BODY.PEEK[]` returned, CRLF line endings
  included. The app never rewrites a message's bytes. Copies with the same bytes share one
  file (below).

**File name**

- `<FLAGS>` uses only the standard Maildir letters `D F P R S T`, in that order, each at most
  once. Local state (archived, only copy, on backup drive) lives in `vault.db`, never in the
  file name.
- Separator: `:` on macOS and Linux. Readers also accept `;`, which a Windows port would have to
  write, because `:` starts an NTFS alternate data stream. MailVault uses the same rule.
- macOS writes `:` correctly on APFS, exFAT and FAT32 volumes (tested 2026-10-30), so a vault or
  backup on an external drive works.
- `<uidvalidity>-<uid>` keeps names unique across UIDVALIDITY resets, so a reset never renames
  or deletes a file.
- Mail without a server UID (imports, the outbox, local drafts) is named
  `L<first 16 hex digits of the sha256>:2,<FLAGS>.eml`.

**Writing**

- Files are written in `tmp/`, then placed in `cur/` by a hard link, and the `tmp/` name is
  removed, so an existing file is never replaced.
- On a file system without hard links, such as exFAT or FAT32, a file is placed by a rename
  instead, once its name is checked to be free, under the vault's lock.
- `new/` still exists but stays empty.
- Changed 2026-10-31. Files used to be renamed into `cur/`, and a rename replaces a file that
  already has the name (PR #64).

**Folder directories**

- The IMAP name is decoded from modified UTF-7, and the hierarchy delimiter becomes nested
  directories.
- These characters are percent-encoded in each name segment: `%`, `/`, `\`, `:`, `*`, `?`, `"`,
  `<`, `>`, `|`, control characters, the bidirectional controls U+202A–U+202E and U+2066–U+2069,
  U+2028 and U+2029, unpaired surrogates, and a leading `.`. That way a `/` inside a folder name
  can't create a nested directory, and every vault path prints safely.
  - Changed 2026-10-31 to add `/`, the bidirectional controls, U+2028, U+2029 and unpaired
    surrogates (PR #64).
- A segment named `cur`, `new` or `tmp` (in any letter case) has its first character
  percent-encoded, so it can't collide with the Maildir subdirectories.
- Two sibling folders whose names differ only by case are detected and given distinct
  directories, because macOS file systems usually ignore case. The mapping is recorded in
  `vault.db`.

**Gmail**

- One copy per message, archived from the `\All` folder and keyed by `X-GM-MSGID`. Labels are
  stored in `vault.db`.
- Sync uses the same model. It sweeps the folders flagged `\All`, `\Trash` and `\Junk`. INBOX and
  user labels are views over `X-GM-LABELS`, not separately synced folders.

**Local mailboxes**

- Mail that exists only on this machine lives outside `Maildir/<account-id>/`, so no server
  folder or account id can collide with it:
  - `<vault>/Local/<account-id>/Outbox/` and `<vault>/Local/<account-id>/Drafts/`;
  - `<vault>/Local/Imported/<source>/`, for imports.
- Each is a Maildir (`cur/`, `new/`, `tmp/`) with `L<hash>` names.

**The vault bin**

`<vault>/.bin/` holds three kinds of entry, each kept for 30 days by default (configurable) and
then purged:

- files removed from the vault on request, each in a directory of its own, under its original
  relative path (`.bin/<id>/<path>`), so a path removed twice never collides;
- superseded draft revisions;
- copies of plain-deleted mail that was cached but never archived (the deleted-mail bin, D9).

Changed 2026-11-18, for #33, as the owner approved. A removed file used to wait directly under its
original relative path.

Each entry's record, what `vault.db` holds of it, is written beside its file too, as plain JSON in
`.bin/<id>/.entry.json`. Once `rebuild-index` has rebuilt a lost `vault.db`, it records the entry
again from its record, so the bin can still list, restore and purge it.

Changed 2026-12-06, for #130, as the owner approved. An entry used to be recorded in `vault.db`
alone, so once a lost `vault.db` was rebuilt, the bin could no longer list, restore or purge it.

**Flags over time**

- While the server copy exists, a flag change renames the file to match (Phase 2). Once the
  server copy is gone, only the user's own actions change its flags.

**Copies with the same bytes**

- An account's vault holds one file for the same bytes. When a message's bytes match a file
  already in the account's vault, in any folder, the archive records the message against that
  file in vault.db and writes no second one. On Gmail, copies are matched by `X-GM-MSGID`, as
  above.
- The file stays where it was first archived: in that folder's directory, under the numbers it
  was fetched under. Only vault.db knows the other copies it stands for.
- Its flags follow that first folder's server copy: a flag change on another copy doesn't
  rename it.
- Removing it from the vault (#33) removes it for every copy it stands for, and the
  confirmation says how many it holds.
- Added 2026-11-14, for #90, as the owner approved. Before it, archiving a folder that another
  client had moved mail into wrote a second file of the same bytes (#85).

**Why:** double-clicking a vault file opens it in Mail.app, and Quick Look previews it, as in
MailVault.
**Cost:** Maildir tools (neomutt, notmuch, Dovecot) read the `.eml` suffix as extra flag
letters. neomutt ignores them.

## D3. Accounts

- **P1 (supported path):** IMAP with a password or app password. That covers Gmail, iCloud,
  Fastmail, Yahoo, Forward Email and any standard IMAP server.
- **P2 (optional extra, Phase 5):** OAuth2 for Microsoft 365 and Outlook.com, with Gmail OAuth
  alongside it.

## D4. gmail-archiver stays independent

This repository never modifies, imports from or depends on gmail-archiver. Its code is
reference material only:

- atomic writes;
- the tombstone rule;
- `X-GM-MSGID` as identity;
- its IMAP label map;
- read-only IMAP.

Its archive can be imported like any other folder of `.eml` files, through Phase 3's generic
import. There is no special path for it.

## D5. Stack and dependencies

- **Python and tooling.** Python 3.15 or newer (`requires-python = ">=3.15"`), Textual, uv and
  hatchling.
  - `.python-version` pins an exact CPython release, 3.15.2, so CI and every local environment
    run the same interpreter. It is upgraded deliberately, like any other pin.
  - Changed 2026-10-31. It used to say 3.15, so CI moved to 3.15.2 while local environments ran
    3.15.0, and imaplib's login behavior differed (PR #42).
- **Exact pins.** Every dependency is pinned to an exact version, and `uv.lock` is committed. CI
  installs with `uv sync --locked`. A dependency is added by the pull request that first
  imports it.
- **Licenses.** Check the license before adding a dependency. GPL and AGPL packages are not
  allowed.
- **Rejected:** aioimaplib (GPL-3.0-only) and html2text (GPL-3.0-or-later).
- **Dependabot.** Each week it proposes updates for the Python packages, GitHub Actions and the
  Dovecot test image, and it builds the dependency graph that Python security alerts need. Each
  update is a pull request that keeps the pins exact, and it merges only once CI passes and the
  owner approves it.
  - Changed 2026-11-07. Dependabot's uv support used to stop at Python 3.14, so with the 3.15
    floor it could neither open Python updates nor build the graph, and Python pins were upgraded
    by hand (a gap accepted on 2026-10-30). Its uv run first succeeded on 2026-11-06, with #80
    and #81, and the dependency graph built on 2026-11-07.

Libraries already chosen. Pin each one when it is first used, re-checking for a newer release
at that time:

| Need | Library | License | Latest on 2026-10-30 |
|---|---|---|---|
| IMAP | IMAPClient | BSD-3-Clause | 4.1.0 |
| Secrets | keyring | MIT | 25.7.0 |
| HTML to text | inscriptis | Apache-2.0 | 2.7.6 |
| App directories | platformdirs | MIT | 4.14.0 |
| Process locks | filelock | MIT | 4.2.4 |
| Editing the TOML config | tomlkit | MIT | 0.15.2 |
| DNS for auto-detection | dnspython | ISC | 2.9.1 |
| Registrable domains, for link safety | tldextract (bundled snapshot, no network) | BSD-3-Clause | 5.4.0 |
| Microsoft OAuth (P2) | msal | MIT | 1.39.0 |
| Local DKIM checks (P2) | dkimpy | BSD-like | 1.1.8 |
| SMTP server in tests | aiosmtpd | Apache-2.0 | 1.4.6 |
| Fault injection (dev) | hypothesis | MPL-2.0 | 6.170.14 |
| TUI snapshots (dev) | pytest-textual-snapshot | MIT | 1.1.0 |

The standard library covers the rest: `email`, `mailbox`, `smtplib`, `sqlite3` with FTS5 and
the trigram tokenizer, `hashlib` and `tomllib`.

## D6. Process model

- **One process.** `mail_archive.core` never imports Textual. The TUI and the command line both
  drive it.
- **No network or disk work on the UI thread.** That work runs in Textual thread workers. The app
  starts a thread of its own only where a worker doesn't fit:
  - a live-updates watcher, one per account, holds the account's background connection for the
    whole run, so it never takes a worker that a sync, an archive or opening mail needs;
  - the `cache.db` checkpoint thread checkpoints the log every 30 seconds, so the data thread's
    commits never do (#439); it runs as long as the data thread, so it never takes a worker
    either;
  - the foreground connections log out on a daemon thread as the app ends: the run waits for its
    workers' threads, so on a worker a slow server would hold up the exit;
  - the hangup watch (#93) waits on the terminal, neither network nor disk, from before the app
    starts until after it stops.
  - Changed 2026-11-18, for #112, as the owner approved. Watchers used to run in thread workers
    too, and enough accounts could use up the pool (#101).
  - Changed 2026-12-11, as the owner approved. It used to name only the live watcher; #439 added
    the checkpoint thread, and the foreground logout (#8) and the hangup watch (#93) were there
    before that text was written.
- **Separate IMAP connections per account.** A background connection handles sync and IDLE. A
  foreground connection opens messages, so a sync never delays a click. Both only read, as does
  the one an archive opens for its job. A flag change, a move, a plain delete or an undo (#9),
  and the read mark that opening a message sets (D21), each opens a writable connection for the
  job that makes it and logs out at its end, so the connections that read can't write (D9).
  - Changed 2026-12-05, as the owner approved. It used to say an account had two connections,
    the foreground one changing flags too, and didn't name an archive's. #9's pull request,
    #172, put every change on a writable connection of its own instead, so the foreground one
    only reads ([PLAN §5.7](PLAN.md#57-concurrency)).

## D7. Where things live

| What | Where |
|---|---|
| Vault | `~/MailArchive` by default, configurable. Holds `Maildir/`, `vault.db` and `.bin/` |
| App data | `platformdirs.user_data_dir("mail-archive")`. Holds `cache.db`, `bodies/` and `logs/` |
| Config | `$XDG_CONFIG_HOME/mail-archive/config.toml`, else `~/.config/mail-archive/config.toml`, on both macOS and Linux. Mode 0600, never holds secrets |
| Secrets | The OS keychain through keyring (service `mail-archive`, user = account id), or a `password_cmd` run without a shell |

Account ids are lowercase slugs (`[a-z0-9-]+`). They name vault directories, so they cannot
change once mail has been archived.

- Removing an account whose mail is archived keeps that mail, and records the id as retired in
  `vault.db`.
- Loading the config skips a retired id: an id with mail in the vault but no config entry fails
  the load, unless it is retired.
- Adding the same account under that id again resumes it.
- #4 builds it.
- Added 2026-10-31. Without it, every load would fail once such an account was removed
  (PR #64).

## D8. Databases

Two embedded SQLite files:

| File | Location | Holds | Journal mode | Disposable? |
|---|---|---|---|---|
| `vault.db` | Inside the vault | Custody records | Rollback journal, so a vault on an external or network drive stays safe | No |
| `cache.db` | App data dir | Header cache, sync state, FTS5 index | WAL | Yes, safe to delete |

**Migrations.** Schemas are numbered SQL migrations, each with `-- Up` and `-- Down` sections:

```text
src/mail_archive/core/migrations/vault/NNNN_description.sql
src/mail_archive/core/migrations/cache/NNNN_description.sql
```

They ship inside the package, are applied when a database is opened, and are tracked with
`PRAGMA user_version`.

**How this adapts your db-init standard.** That standard assumes a server database. Here there
is no `scripts/init_db.sql`, because SQLite has no `CREATE DATABASE` and the app creates its
files on the user's machine. There is no seed data either: the demo mailbox (D12) and the tests
generate mail.

## D9. Safety invariants

The seven invariants in [PLAN §5.6](PLAN.md#56-archive-then-delete) bind every pull request:

1. **Archive & delete never removes mail without a verified copy.**
   - An archive & delete job, or any automatic removal, takes a message off the server only
     after a vault copy has been verified in the same job.
   - A plain delete is different: `#`, Bulk Delete, or discarding a draft. It is the user's
     explicit choice and needs no vault copy. It moves the mail to the server's Trash, or
     expunges it if the account opted in. It also records the mail in the deleted-mail bin, and
     its confirmation says the mail isn't in the vault.
   - The rule was scoped this way on 2026-10-30.
2. **Deletes are UID-scoped only.** Never a plain `EXPUNGE`.
3. **"Only copy" requires a complete sweep.**
   - Mail in the server's Trash still counts as on the server. Until Trash is emptied or purged,
     its row says "server copy in Trash".
   - It becomes only copy then, or at once if the account expunges instead.
   - Decided 2026-10-30.
4. **A UIDVALIDITY change never touches vault files.**
5. **Vault files are removed only on request, through `.bin/`.**
6. **Multi-message operations are journaled.**
7. **Phase 1 code physically cannot write to a server.**

## D10. Words

| Term | Meaning |
|---|---|
| **Archive** | Save to the vault. Moving mail to the server's Archive folder is a *move* (`m`), never "archive" |
| **Archive & delete** | Archive, verify, then remove from the server |
| **Server only**, **in your vault**, **only copy**, **on backup drive** | The per-message states |
| **Server copy in Trash** | The row detail while archived mail waits in the server's Trash (D9) |
| **Server copy unknown** | The row detail while it isn't known whether the server still holds archived mail: before a complete sweep, or when the cache can't trace the message. Unknown never reads as only copy (D9) |
| **Plain delete** | Delete without archiving: the mail goes to Trash and is recorded in the deleted-mail bin |

**Server copy unknown** was added on 2026-11-07, for #6's pull request, #79.

Server deletion moves mail to Trash by default (`server_delete = "trash"`). Expunging instead
(`"expunge"`) is opt-in, per account.

## D11. Keys

MailVault's defaults, wherever a terminal can send them ([PLAN §6.2](PLAN.md#62-keys)). Users
can override any binding under `[keys]` in `config.toml` (`action = "key"`, for example
`archive = "e"`), and every action is also in the command palette (`ctrl+p`).

Keys are scoped to the focused pane. In the reader, `space` and `Enter` toggle folds; in the
list, `space` selects.

## D12. Demo mailbox

`mail-archive --demo` runs against the in-memory fake IMAP server, filled with generated mail.

- **The mail.** Deterministic for a given seed. Two accounts: a Gmail-style one with labels, and
  a plain IMAP one with nested folders. About 5,000 messages by default, and up to 100,000 with
  `--demo-size` for benchmarks.
- **Isolation.** A demo run uses a throwaway temporary vault, data dir and config. It never
  touches the real ones, or the keychain.
- **Where the code lives.** The fake server and the generator are in `src/mail_archive/demo/`,
  because the shipped app needs them. The tests use them too.

## D13. Tickets and workflow

- **Structure.** Each phase is a GitHub milestone, and each ticket is one pull request, or part of
  one: a pull request may close a small group of tickets that change the same code, where
  [ROADMAP.md](ROADMAP.md) names the group. A ticket's first comment is the handoff prompt for
  whoever picks it up.
  - By review tier ([ORCHESTRATION.md](ORCHESTRATION.md#reviews)): none-tier tickets go in
    groups, light ones in groups of about three at most, and full-tier ones alone, or in pairs
    only where they change the same function.
  - Each ticket in a group keeps its own review at its tier, and a full-tier pair gets a reviewer
    per ticket or per area. Each ticket's acceptance criteria are ticked in its own issue, each
    has its own `changelog.d/<n>.txt`, and the pull request says `Closes #<n>` once per ticket.
  - A blocker in one ticket holds the whole group's merge, so a group is formed only where its
    tickets would land one after another anyway (ROADMAP's "safer in sequence").
  - Pull requests and merging, below, hold for a group's pull request as for any other.
- **Labels.** `P1` marks Phases 1–4; `P2` marks Phase 5's optional extras.
- **Filing.** A finding becomes a ticket in a phase only if it is High or Medium, on the severity
  scale in [ORCHESTRATION.md](ORCHESTRATION.md#reviews), or blocks the phase's exit. Exit
  blockers include work the phase's manual checks need, and work that a later phase's ticket
  depends on or is worth landing after. Anything else is filed, if at all, in Later, a milestone
  that gates no phase; its tickets keep the `P1` or `P2` label of what they belong to. Either
  way, each Low gets one line in its pull request's Known limits.
- **Pull requests.** Branches, commits, the changelog and reviews follow
  [CONTRIBUTING.md](../CONTRIBUTING.md). Agents open the pull request and stop.
- **Merging.** The owner reviews every pull request. Nothing merges without the owner's explicit
  approval of that pull request. The owner either merges it, or approves it in an orchestrating
  session, which then squash-merges it ([ORCHESTRATION.md](ORCHESTRATION.md)).
- **Reading a ticket.** `gh issue view <n>` shows the body: Scope and acceptance criteria.
  `gh issue view <n> --comments` shows only the comments, including the handoff prompt.
- **Owner checks.** Acceptance criteria marked "(owner check)" need a real account or a GUI.
  Agents leave them unticked, and list their steps in the pull request.
- **Numbering.** Ticket numbers don't follow build order, because some tickets were split after
  review on 2026-10-30. [ROADMAP.md](ROADMAP.md) gives the order.
- Changed 2026-12-06, as the owner approved. Each ticket used to be a pull request of its own,
  though each pull request holds the one-at-a-time merge queue for about 25 minutes, mostly CI's
  test job. Any finding could also become a ticket in its phase, so Phase 2 grew faster than it
  closed.

## D14. Testing

- **The default run.** `uv run pytest` runs the fast suite: unit tests, the fake-server suite,
  fault injection with a bounded number of examples, and Textual Pilot and snapshot tests. It
  needs no network and no Docker. CI runs it as four shard jobs, each within its 20-minute
  limit (#409).
  - Changed 2026-12-11, as the owner approved. It used to say the fast suite stayed under about
    a minute. By 2026-12-06, CI's single test job took about 22 minutes at the median and up
    to 29, so #409 split it into four shard jobs.
- **Markers.** Two markers, registered in `pyproject.toml`, are left out of the default run:

  | Marker | Runs | In CI | CI job added by | Run locally |
  |---|---|---|---|---|
  | `integration` | The IMAP contract tests, against Dovecot in Docker | Own job | #28 | `-m integration` |
  | `bench` | The benchmarks | Own job | #27 | `-m bench` |

  Docker isn't required on development machines.
- **No real data.** Real mail and credentials never enter the repository.

## D15. Targets

- Startup in under 1 second with a warm cache.
- A sync with nothing new costs one `STATUS` per folder.
- Search in under 50 ms at p95 over 50,000 messages.
- A page of a 100,000-row folder renders in under 16 ms.

## D16. Privacy

- No telemetry, and no account with us.
- The only network peers are the user's mail servers, plus a few that each feature names
  explicitly:
  - DNS, the Mozilla ISPDB and the provider's own autoconfig server (`autoconfig.<domain>`),
    for server auto-detection. A look-up runs only when the user starts it, names each service
    before asking it, and never sends the address;
  - DNS, for local DKIM checks, which are off by default (#21);
  - identity providers, for OAuth;
  - a link the user chooses to open.
- Logs never contain credentials or message contents, and addresses are hashed at the default
  log level.
- Changed 2026-11-16, for #34, as the owner approved. Auto-detection used to ask DNS and the
  ISPDB alone; a provider's own autoconfig server also finds servers the ISPDB doesn't list.

## D17. License and platforms

- **License.** Proprietary, all rights reserved (Jade Naaman).
- **Platforms.** macOS first, Linux second. Windows is not supported, though D2's naming rule
  keeps that option open.

## D18. Dates

- INTERNALDATE, the time the server received a message, drives:
  - sorting;
  - Explorer's date groups;
  - bulk date ranges;
  - `before:` and `after:`.
- The reader shows the Date header, which is the sender's own claim.
- Imported mail has no INTERNALDATE. It uses the date on its MBOX `From ` line, else the Date
  header, else the file's modification time.
- Date ranges and displayed dates use the local time zone.

## D19. UI state

Per-machine UI state lives in `cache.db`, in a `ui_state` table:

- the last folder for each account;
- Explorer's mode and position;
- the scope switch;
- pane sizes.

Losing this state is harmless. Saved views, tags and templates are different: they are vault data,
kept in `vault.db`.

## D20. Untrusted text

Every string that comes from mail or a server passes through one sanitizer before it reaches a
terminal. That includes subjects, names, addresses, bodies, folder names and file names.

- **The sanitizer** is `safe_text()` in `core/text.py`. It strips C0 and C1 control characters,
  keeping newlines and tabs. It also strips the Unicode bidirectional controls U+202A–U+202E and
  U+2066–U+2069, which can make a subject or a name display reordered. It strips DEL (U+007F)
  too, and replaces an unpaired surrogate, which can't be printed, with U+FFFD.
  - One-line fields (subjects, names, addresses, folder names, file names and server messages)
    also have each line break (CR, LF, U+0085, U+2028 and U+2029) replaced with a space, so text
    from mail or a server can't forge extra lines of output. Bodies keep newlines and tabs.
    #57 implements it.
  - Extended 2026-10-31 to the bidirectional controls, DEL, unpaired surrogates, one-line fields
    and server messages.
- **Rendering.** The TUI renders such strings as Rich `Text`, never as markup built from mail
  content.
- **Owner.** #3 adds the sanitizer, because sync is the first code that prints server-supplied
  strings.

## D21. Reading marks mail as read

- **From Phase 2 (#9):** opening a message sets `\Seen` on the server, as other mail clients do.
  A setting, `mark_read_on_open`, is on by default and turns this off.
- **In Phase 1:** nothing changes the server, so opening mail doesn't mark it read.
