# mail-archive: plan

A terminal mail client with a vault behind it, modeled on
[MailVault](https://github.com/GraphicMeat/mail-vault-app) (v2.20.0, a Tauri desktop app).

Status: Phase 0 (project setup) is done as of 2026-10-30. Phases 1–5 are GitHub milestones,
and every open question below is settled in [decisions.md](decisions.md). The tickets that
deliver this plan, and the order they go in, are in [ROADMAP.md](ROADMAP.md).

---

## 1. Goal

A TUI that reads, searches and threads mail like a normal client, and writes every message you
keep to your own disk as a standard RFC 5322 file in a Maildir tree. You can then delete it from
the server and still have it. Every row shows where its message lives: on the server, in the
vault, in both, or only in the vault.

Four of MailVault's product principles carry over, because they settle most design questions:

1. **The user's copy is the product.** Standard files only, no proprietary container.
2. **Never let the user guess where a message lives.** State is visible before any destructive action.
3. **Destructive is fine; ambiguous is not.** Server deletion is supported and encouraged. The work
   goes into making it verifiable, not into adding friction.
4. **A real client first.** Archiving lives inside an everyday mail client, not instead of one.

## 2. What MailVault is

Findings from its repository, docs and screenshots:

- **Shape.** About 10,000 files, of which about 2,700 are app code and tests. The rest is the
  website. A React + Zustand UI sits in a thin Tauri v2 shell, and a Rust daemon does the real
  work: sync, vault writes, indexing and backup.
- **Vault.** Messages are stored at `<vault>/Maildir/<account>/<folder>/cur/<uid>:2,<FLAGS>.eml`.
  SQLite stores hold custody records, a header cache, and a registry derived from the files.
- **Search.** SQLite FTS5 with a trigram index, which matches any part of a word and ignores
  accents. A second index covers CJK text.
- **Sync.** Uses CONDSTORE deltas and COMPRESS=DEFLATE. A background helper keeps syncing while the
  window is closed.
- **UI: three panes.**
  - Sidebar: Compose, Scheduled, Views, Accounts (unified inbox, Insights) and Folders, with an
    All / Server / Vault scope switch.
  - Message list: a state icon on every row, a List/Explorer toggle, filters for unread, senders
    and threads, and a vault progress bar ("In your vault: 79 of 82").
  - Reader: a state banner ("On the server. Not saved to your vault yet."), an action row, the
    body, and link-safety checks.
  - Legend along the bottom: Server only · In your vault · Only copy · On backup drive.
- **Default keys.** Gmail-style. `j`/`k` move, `g i`/`g s`/`g d` jump to folders, `r`/`a`/`f`
  reply, reply all and forward, `e` archives, `s` stars, `#` deletes, `m` moves, `b` snoozes,
  `c` composes, `x` selects, `/` searches, `?` shows help. All of them can be rebound.
- **Vocabulary.** "Archive" means *save to the vault*, not move to the provider's Archive folder.
  "Archive & delete" means archive, verify, then remove from the server.

**Ground rules for mimicking it**

- The repository has **no LICENSE file**, so all rights are reserved. Reimplement from observed
  behavior (README, docs, screenshots). Do not copy its code, text, icons, palette values,
  tracker lists or demo content.
- Do not use the MailVault name or logo. The working name here is `mail-archive`.
- This project is proprietary, all rights reserved (Jade Naaman, 2026), per your licensing
  standard.

## 3. Key decisions

| Decision | Choice | Why |
|---|---|---|
| Language and UI | Python 3.15, Textual 8.2.8, Rich 15.0.0 | Same stack as dig-tui and sx. The stdlib covers `email`, `mailbox` (Maildir and MBOX), `smtplib` and `sqlite3` |
| IMAP | IMAPClient 4.1.0 (BSD-3-Clause), run in worker threads | Supports CONDSTORE modifiers, IDLE, MOVE, UID EXPUNGE and Gmail's `X-GM-*` attributes. Its synchronous API fits `@work(thread=True)` |
| Search | SQLite FTS5, `tokenize='trigram remove_diacritics 1'` | Verified on your Python 3.14 and 3.15 builds (SQLite 3.54 and 3.53): "isket" matches "Brisket", "cafe" matches "Café" |
| HTML to text | inscriptis 2.7.6 (Apache-2.0), plus our own link extraction | Keeps table layout. It drops `href`s, which we extract ourselves for numbered links and link safety |
| Secrets | keyring 25.7.0 (macOS Keychain, Secret Service) or `password_cmd` | Never stored in config. `password_cmd` comes from terminal-mail |
| Process model | One process: a core library under both the TUI and a headless CLI (`sync`, `backup`) that launchd or systemd can schedule | MailVault needs a daemon because it is a GUI. Worker threads and separate IMAP connections give a TUI the same "UI never waits" property |
| Vault format | `.eml` files in a Maildir tree with MailVault-style names, `<uidvalidity>-<uid>:2,<FLAGS>.eml` ([D2](decisions.md#d2-vault-file-format-eml-files-with-mailvault-style-names)) | Double-clicking opens a file in Mail.app, and Quick Look previews it. Maildir tools read the `.eml` suffix as extra flag letters, which neomutt ignores |
| Rejected | aioimaplib (GPL-3.0-only), html2text (GPL-3.0-or-later) | Incompatible with a proprietary license |

**Alternatives considered**

- **Glue: mbsync + notmuch + neomutt or aerc.** Fast to set up, but mbsync syncs deletions to the
  local copy (its `Expunge` and `Remove` options), which is exactly the hazard the vault exists to
  prevent. Per-message custody state would also live outside the tool that owns sync.
- **Rust + ratatui.** Closer to MailVault's own core and faster at 100,000+ rows, but none of your
  TUIs are in Rust. Revisit only if the list misses its performance target in Phase 1.
- **A TUI on top of MailVault's daemon.** Its IPC is internal and unlicensed, so the TUI would
  break with every release.
- **Extending gmail-archiver.** It is Gmail-only and has no UI, but its patterns carry over directly.

**What carries over from your projects**

- **gmail-archiver:**
  - atomic writes (temp file, fsync, rename)
  - the tombstone rule: never mark mail as gone after a partial sweep
  - `X-GM-MSGID` as message identity
  - the IMAP label map
  - read-only IMAP (`EXAMINE` and `BODY.PEEK`)
  - `rebuild-index` and its exit codes

  It is reference material only. This project never modifies, imports from or depends on it
  ([D4](decisions.md#d4-gmail-archiver-stays-independent)).
- **terminal-mail:** the split between SMTP servers and identities, `password_cmd`, retry with
  backoff, and composing in `$EDITOR`.
- **dig-tui and sx:** the Textual app structure, exact pins, ruff rules, the CI workflow
  (SHA-pinned actions, `uv sync --locked`) and `dependabot.yml`.

## 4. Feature map

| MailVault feature | In the TUI | Phase |
|---|---|---|
| IMAP accounts with server auto-detection (SRV, Mozilla autoconfig, MX) | Add-account form with provider presets, and Look up, which asks the Mozilla ISPDB, `autoconfig.<domain>` and DNS when pressed (#34) | 1, 2 |
| Maildir vault, one file per message | Same: `.eml` files with MailVault-style names | 1 |
| Per-message state on each row, with a legend | Same: a glyph plus a color, with the legend in the status bar | 1 |
| All / Server / Vault scope switch | Same (`z`) | 1 |
| Offline FTS5 search with filters | Same engine. Query syntax: `from: to: subject: has:attachment before: after: in: is: state:` | 1 |
| Download modes (On Demand, Keep Recent, Index Only, Hoarder) | On Demand, plus a per-account "archive everything" switch (Hoarder) | 1, 3 |
| Unified inbox, a color per account, the last folder remembered | Same | 2 |
| JWZ threading, quote and signature folding | Same | 2 |
| Explorer: browse by Date, Sender or Conversation | Tree pane (`v`) | 2 |
| Saved views (Needs reply, Starred, Attachments) | Saved queries in the sidebar | 2 |
| Archive, delete, archive & delete; bulk by year or range; crash-safe recovery | Same, all journaled. Deletes need a typed confirmation | 3 |
| Backup drive; Archive, Back up & Delete | `backup --to PATH`, with a • on the row | 3 |
| MBOX export; restore to the server | MBOX and `.eml` export; import from MBOX and from folders of `.eml` files; restore via `APPEND` | 3 |
| Compose, templates, contacts picker, undo send, outbox, drafts | Same. Write the body in the built-in editor or in `$EDITOR` | 4 |
| Link safety; SPF/DKIM/DMARC badges; impersonation and Reply-To warnings | Same | 5 |
| Tracker detection | A badge on the row. The terminal never loads remote content, so there is nothing to strip | 5 |
| Chat view | Bubble view (`t`) | 5 |
| Insights | Top senders, an activity heatmap, a timeline | 5 |
| Contacts, with vCard | An address book derived from headers; vCard import and export | 5 |
| Auto Tags | Local tags, with rules written in the query syntax | 5 |
| Background helper | `service install` (a launchd job or systemd timer) | 5 |
| Gmail and Microsoft 365 OAuth | XOAUTH2 with your own client IDs: Microsoft 365 and Outlook.com first, then Gmail. A P2 optional extra | 5 |
| Network Activity log | A connection log screen | 5 |
| Time Capsule, migration, server change, scheduled send, focus sessions, social export, portable mode, AI writing, privacy mode, Notes to Self, JMAP and Microsoft Graph, self-update, nine UI languages | Out of scope | none |

## 5. Architecture

### 5.1 Components

```mermaid
flowchart LR
    subgraph proc["mail-archive process"]
        TUI["TUI<br/>Textual screens and widgets"]
        CLI["CLI<br/>sync, archive, backup, export, doctor"]
        subgraph core["core: no UI imports"]
            SYNC["Sync engine"]
            JOBS["Job runner<br/>journaled archive and delete"]
            VAULT["Vault<br/>Maildir read, write, verify"]
            STATE["State derivation"]
            SEARCH["Search<br/>query parser, FTS5"]
            MIME["MIME, HTML to text, links"]
        end
    end
    IMAP[("IMAP server")]
    SMTP[("SMTP server")]
    KEY[("OS keychain")]
    MD[("Vault directory<br/>Maildir + vault.db")]
    CACHE[("cache.db<br/>headers, sync state, FTS")]
    BACKUP[("Backup drive")]

    TUI --> core
    CLI --> core
    SYNC <--> IMAP
    JOBS --> IMAP
    JOBS --> VAULT
    VAULT --> MD
    VAULT --> BACKUP
    SYNC --> CACHE
    SEARCH --> CACHE
    STATE --> CACHE
    STATE --> MD
    core --> KEY
    core -. Phase 4 .-> SMTP
```

`core` never imports Textual, so the CLI, the background service and the tests all drive the same
code that the TUI does. This mirrors MailVault's rule that the UI only renders state and never
computes it.

### 5.2 Package layout

```text
mail-archive/
├── pyproject.toml              exact pins, hatchling==1.33.0
├── uv.lock
├── README.md  changelog.txt  CONTRIBUTING.md  LICENSE (all rights reserved)
├── .github/workflows/ci.yml  .github/dependabot.yml
├── src/mail_archive/
│   ├── __main__.py  cli.py     TUI by default; subcommands for headless use
│   ├── autodetect.py           server auto-detection (#34): the Mozilla ISPDB, autoconfig.<domain>,
│   │                           SRV and MX, each with a timeout; only proposes, saves nothing
│   ├── backends.py             what a run works on: config file, data dir, passwords, sessions,
│   │                           look-ups; the CLI picks them once, the user's own or the demo's
│   ├── config.py               TOML config, accounts, the TUI's look, key overrides
│   ├── credentials.py          keyring and password_cmd
│   ├── core/
│   │   ├── files.py            replacing a small file in one step (config, log salt)
│   │   ├── logs.py             log files: daily rotation, hashed addresses
│   │   ├── models.py           what IMAP sessions return; Account, Folder, MessageKey, State
│   │   ├── imap.py             session protocol, its errors and decoding helpers
│   │   ├── imap_adapter.py     IMAPClient adapters: verified TLS, login, the read-only session,
│   │   │                       and #9's writable one, from a factory of its own
│   │   ├── imap_guard.py       the wire guard: the read-only allowlist, and #9's write one
│   │   ├── identity.py         message identity; Message-ID and address normalization
│   │   ├── text.py             safe_text() and safe_line(): the sanitizer for untrusted text (D20)
│   │   ├── sync.py             folder sync, complete account sweeps, the per-account lock
│   │   ├── live.py             a watcher per account: IDLE between the sweeps that borrow it
│   │   ├── logins.py           refused logins, not tried again on their own; a keyed digest;
│   │   │                       one login per account on its way to the server at a time
│   │   ├── locks.py            lock files: sync's per account, and the vault's
│   │   ├── vault.py            file and folder names, atomic write, verify, doctor, rebuild-index
│   │   ├── bin.py              the vault bin, .bin/: moves in and out, restore, recovery after a
│   │   │                       crash, the purge, the one code that deletes a vault file, and
│   │   │                       the record of what was removed, which archives skip
│   │   ├── removal.py          what removing a message takes: its files, and if it is the last copy;
│   │   │                       several at once, whose files keep none of the others' (#129)
│   │   ├── state.py            per-message state derivation
│   │   ├── listing.py          the message list's pages, by keyset, per scope; sidebar folders;
│   │   │                       several folders as one, such as All Inboxes; some of a folder's
│   │   │                       rows, such as an Explorer group's
│   │   ├── explorer.py         Explorer's groups by date, sender or conversation, counted in
│   │   │                       set-based SQL, a page at a time by keyset, and each group's rows
│   │   ├── ui_state.py         the TUI's state on this machine, in cache.db: the scope switch,
│   │   │                       each account's last folder, All Inboxes or a view left in,
│   │   │                       Explorer's place in each folder (D19)
│   │   ├── views.py            saved views: named queries, kept in vault.db
│   │   ├── writes.py           flags, moves, plain deletes, APPEND and undo on a server (#9)
│   │   ├── links.py            linking archived mail to the server's rows by its bytes, after a sweep
│   │   ├── jobs.py             the job journal; journaled archive, and archive & delete (#14);
│   │   │                       the selection bulk operations count, and Bulk Delete's journal (#15)
│   │   ├── clearing.py         archive & delete's delete step, on its own writable session (#14),
│   │   │                       and Bulk Delete's journaled run through it (#15)
│   │   ├── bulk.py             bulk operations' date ranges: years, presets, custom days (#15)
│   │   ├── db.py               connections and the migration runner for vault.db and cache.db
│   │   ├── migrations/         vault/ and cache/: numbered SQL files with Up and Down sections
│   │   ├── search.py           query parser to FTS5 and SQL
│   │   ├── conversations.py    JWZ threading; each message's thread in cache.db, kept by sync
│   │   ├── mime.py             parsing, HTML to text, links, folds, attachments
│   │   ├── opening.py          opening a message: its vault file, else bodies/, else the server
│   │   │                       through a foreground session per account; indexing what opened
│   │   ├── body_cache.py       the On Demand cache, bodies/: least recently used evicted first
│   │   ├── safety.py           link checks, Authentication-Results, impersonation, trackers
│   │   ├── exchange.py         MBOX (mboxrd) and .eml export of vault copies; imports of MBOX
│   │   │                       files and .eml directories into Local/Imported/, as a job (#17)
│   │   └── send.py             SMTP, outbox, drafts (Phase 4)
│   ├── demo/                   in-memory fake IMAP server, mail generator and the demo mailbox,
│   │                           which --demo makes in a temporary directory (D12; tests too)
│   └── tui/
│       ├── app.py              App, key chords, SIGTERM and SIGHUP
│       ├── hangup.py           the terminal going away without a SIGHUP, watched on a thread
│       │                       of its own with poll(), which ends the app as a SIGHUP does
│       ├── live.py             live updates: each watcher on a thread of its own, the periodic
│       │                       sync; every login the TUI makes, the reader's too, and which
│       │                       accounts' logins were refused
│       ├── keys.py             the key table: every action, its keys, [keys] overrides
│       ├── commands.py         the command palette's provider: every action
│       ├── data.py             reads of cache.db and vault.db, on a thread worker of their own;
│       │                       the data_version poll that spots other processes' writes
│       ├── work.py             jobs: network and disk work on thread workers, their progress,
│       │                       notes and cancel; archiving.py, syncing.py, configuring.py
│       │                       (the settings' saves, a new account's login test and add),
│       │                       removing.py (remove from vault, a message, a selection or a
│       │                       conversation, a file at a time; the bin screen's reads, restores
│       │                       and purges, the bin's purge at start) and writing.py (U, s, m, #,
│       │                       u and \Seen on open, and B's Delete, which log in through
│       │                       live.py's logins with the writable opener, which only writing.py
│       │                       names), clearing.py (D and B's archive & delete, their reviews,
│       │                       and the recovery banner's resume and cancel, #15) and
│       │                       exporting.py (X, #17) use it
│       ├── text.py             one-line fields, dates, fitting text to cells
│       ├── theme.py            dark and light themes, state colors, glyph sets
│       ├── widgets/            sidebar, message_list (virtual), list_header, search_box,
│       │                       reader, body (its folds, which the thread and chat views
│       │                       share), thread (the thread view, and the reader's scroll bar
│       │                       for a long conversation), explorer (Explorer's bar and its
│       │                       tree, virtual), status_bar
│       └── screens/            help, links, source, attachments, settings, add_account, view
│                               (a saved view's form), removal, bin (the vault bin), writing (the
│                               folder picker and a delete's question), export (X's dialog),
│                               bulk (B's two steps and the review, #15), recovery (the banner
│                               of unfinished jobs); later compose, chat, insights
└── tests/  core/  demo/  contract/  integration/  tui/  bench/
```

### 5.3 On-disk layout

```text
~/MailArchive/                        the vault: you choose it, and it can live on an external drive
├── .mail-archive-vault               marker: format version, vault id
├── vault.db                          custody: folder directories, provenance, server-gone dates,
│                                     backup checks, retired accounts, job journal, the bin's
│                                     entries, what was removed from the vault, the
│                                     deleted-mail bin, tags, views
├── Maildir/<account>/<folder>/       cur/ new/ tmp/
│   └── cur/<uidvalidity>-<uid>:2,<FLAGS>.eml
├── Local/Imported/<source>/          imported mail, a Maildir for each source (#17)
│   └── cur/L<first 16 hex of sha256>:2,.eml
└── .bin/<id>/<path in the vault>     anything removed from the vault, kept bin_retention_days (30)
    .bin/<id>/.entry.json             its entry's record, what vault.db holds of it (#130)

<data dir>/mail-archive/              ~/Library/Application Support on macOS, the XDG data dir on Linux
├── cache.db                          header cache, folder sync state, FTS5 indexes, threads, the
│                                     TUI's state on this machine (ui_state, D19), the renames
│                                     vault files owe their flags (#420); safe to drop
├── bodies/                           On Demand cache: the reader's fetched mail, 500 MB by default,
│                                     least recently used evicted first; never counted as a vault copy
├── locks/                            <account>.lock, so two syncs of one account never run at once;
│                                     vault-<id>.lock, so archive, doctor and rebuild-index never do
├── log-salt                          salt for hashing addresses in logs; kept out of logs/
└── logs/                             mail-archive.log, rotated daily, kept for 7 days

~/.config/mail-archive/config.toml    accounts (no secrets), settings, key overrides, theme
```

- **The vault holds only what cannot be re-derived.** `Maildir/` is the archive. `vault.db` holds
  each folder's directory, provenance (account, folder, UIDVALIDITY, UID, `X-GM-MSGID`, Message-ID,
  RFC822.SIZE, sha256, size, file name, `archived_at`, `server_gone_at`, and Gmail labels and
  `X-GM-THRID`), the retired accounts (each one's server, login and, from vault migration 0013,
  address, #223), the job journal, what the user has removed from the vault
  (`removed_mail`, below), what the two bins hold, tags and saved views. It travels and is
  backed up with the mail. `X-GM-THRID`, the message's conversation on Gmail (vault migration
  0012, #157), is there because nothing can tell it once the message has left Gmail: a file's
  headers don't carry it, and a `cache.db` that never saw the message has no row of it. An
  archive records what sync cached; a row archived before `vault.db` kept it gets it at the
  start of an archive of the account, from the header cache's rows of its message, found by its
  `X-GM-MSGID`, while this `cache.db` has one, and a row whose message left Gmail before any
  `cache.db` that saw it never does: its copy threads by its own headers (§5.5).
  `rebuild-index` reconstructs as much as it can from file names and contents alone, and the
  vault bin's entries from the records beside their files (below),
  keeping what it can't re-derive from the rows it has, and the start of the next archive of
  the account, whatever it selects, fills in most of the rest from the header cache's row for
  each file's message, found by folder, UIDVALIDITY and UID, mail gone from the server included,
  with nothing fetched; a vault whose `vault.db` is gone opens for nothing else. `rebuild-index`
  never deletes a row, nor replaces the sha256 of what the server sent: a file that is gone keeps
  its row, marked `missing_since`, which is no copy, so archiving fetches the message again and
  the new file takes that row back if it holds the same bytes and is the same message (the same
  UID, the same `X-GM-MSGID`, or a UID under another UIDVALIDITY), never another message with
  the same bytes; while another file of the account holds those bytes, though, nothing is
  written: the message is linked to that file (D2, §5.6), and its row stays missing for
  `doctor`; a changed file stays changed for `doctor`; and a file moved to another folder's
  `cur/`, under the same name and with the same bytes as one gone, takes that row along.
- **A folder's directory is chosen once.** Its name's levels, percent-encoded as D2 says, become
  nested directories; a sibling that a case- or normalization-insensitive disk would take for an
  existing one, HFS+'s ignored format characters included, gets every letter encoded instead.
  `vault.db` records each choice, keyed by the name's levels, and every directory decodes to its
  folder's name. `doctor` and `rebuild-index` match each directory on disk to its row level by
  level: by its name, by its name decomposed (HFS+, exFAT and FAT32 list a composed name
  decomposed), then by how a case-insensitive disk compares it, for a directory renamed only in
  case, whose new name `rebuild-index` records. A row that `rebuild-index` made from a directory
  is unconfirmed (its `name` is NULL), its levels what the directory's name decodes to, until a
  server folder confirms it; `vault.db` keeps confirmed rows' levels unique, so an unconfirmed
  one may share a folder's levels until then. Its levels can't tell whose it is: a disk that
  lists names decomposed rewrites a composed name into its decomposed twin's, a directory may be
  renamed in case, and a folder the server no longer lists can keep its directory while another
  takes a name like it. Its files tell (`_owner`): each name carries the UIDVALIDITY and UID its
  message was fetched under, and the header cache knows each listed folder's messages by those,
  with their Message-IDs. Each listed folder whose levels match the row's but for case and
  normalization is weighed on all the row's files, so that one odd message never decides: it
  agrees with a file by the same numbers and Message-ID (or by the Message-ID alone, as after a
  UIDVALIDITY change), and disagrees by another Message-ID under the file's numbers, as another
  message has (the cache and the file both take a message's first Message-ID field, §5.5); a size
  alone never disagrees, since servers report sizes that differ from the bytes (§10). A folder
  whose disagreements are at least as many as its agreements is ruled out; of the rest, the one
  with the most agreements, less its disagreements, owns the row, and a tie leaves it to none. With
  no agreement at all, as for a level with no files of its own, the row is the listed folder's with
  exactly its levels, unless that one was ruled out, or the row has files and the cache knows
  another folder, listed or not, with the same levels but for Unicode normalization, whose
  directory a disk that lists names decomposed spells the same, so the spelling alone tells
  nothing; and a level with no files belongs to the one listed folder like it, if there is just
  one. A folder whose messages all lack a Message-ID and differ in size from what the server
  reports keeps its directory by its spelling, then, unless such a twin is known. The owner
  confirms the row in its own spelling and keeps its files; any other folder gets a directory of
  its own, so mail is never counted as archived from another folder's files by their names, only
  by their bytes (§5.6). The archive's
  selection and its writer apply the same rule (`ArchivePlan.server`, which `run_archive` takes
  with the plan), and nothing is confirmed when the cache lists none of the account's folders. The
  fill-in takes a recorded row's missing size, date and identity only from its owner's cache
  rows, never from a folder that is merely like it, so a twin can't give it another message's
  size and date where no Message-ID tells them apart; a directory no listed folder owns, as a
  deleted folder's, takes them from the cache folder the server no longer lists that has
  exactly its levels; and a cache row with another Message-ID is never taken. A level over 255
  bytes once encoded, composed or decomposed (or 255 UTF-16 units decomposed, as HFS+ counts),
  has no directory, and its messages fail. Every level
  below the vault's directory is a directory of its own: the writer refuses a symbolic link, and
  the scans don't follow one. An account's directory is its id exactly: the scans know it only
  so, and the writer refuses one renamed in letter case until it is renamed back.
- **The vault is made only where it is safe.** In a directory that is new or empty, and whose
  parent exists, so a vault on a disconnected drive is never made again on the internal disk.
  On Linux a drive's mount point usually stays behind as an empty directory while the drive
  isn't mounted, so the deepest mount point `/etc/fstab` lists that holds the directory, or is
  it, must have something mounted on it too (`/` always has), both paths compared with their
  symbolic links followed. Something is mounted there only once a look inside, a `stat()` with
  a trailing slash, succeeds, which mounts an automount point's drive, or fails while that
  drive is unplugged; it comes first, since `os.path.ismount()` goes in too, so an unplugged
  drive is waited for once. Then, for a drive's entry, `os.path.ismount()` must say so. For an
  entry whose options say `bind` or `rbind`, the mount point must instead be the same
  directory as the entry's source (`os.path.samefile()`), as it is only while the bind is
  mounted, from the same disk or another: not while the source is on a drive that isn't
  plugged in, nor when systemd binds the empty mount point onto itself, as `ReadWritePaths=`
  and `BindPaths=` do, nor while something else is mounted there. The vault's path below the
  source must then pass the same check, the bind set aside, so a bind mounted by hand from a
  directory left on the internal disk, below a drive's mount point with nothing mounted,
  doesn't count, nor does one whose source holds a drive's mount point, with the vault on that
  drive, while the drive isn't mounted; that mount point is the one named. A mount point found
  there, below the source, must also be what the bind shows at the same path below its own
  mount point (`os.path.samefile()` again): a plain `bind` mounted after a drive below its
  source leaves the drive out, and shows the directory the drive is mounted over, on the disk
  below, so that counts as nothing mounted, and the refusal names the bind and says to make it
  `rbind` and mount it again. For a bind that isn't mounted, the same path below the source is
  checked first, so a drive that isn't mounted there is named, as the one to mount; else the
  refusal says, in a bind's words, that fstab binds the source at the mount point and the bind
  isn't mounted there. With a source that can't be looked up, other than because it isn't
  there, it can't be told whether the bind is mounted, so that counts as nothing mounted too,
  and the refusal names the source and the error: at once when this user may not look it up
  (`EACCES`, `EPERM`), and otherwise after the same path below it, since an automount drive
  that holds the source gives such an error while it won't mount, and is the one to mount.
  Binds of binds are followed up to eight deep, each set aside, so a loop ends.
  `account remove` makes the same check before it decides whether the vault holds an
  account's mail, and refuses while the drive isn't mounted, naming the mount point; `doctor`
  and `rebuild-index`, which make no vault, name it too when they find none. A vault already
  there opens either way, and archive keeps using it, though one an earlier build made under
  a mount point with nothing mounted is on the disk below. The check against the vault that
  loading the config makes (D7) goes into the vault's directory once first, and reads nothing
  more when that fails, as nothing below it could be found either, so it waits for an
  unplugged automount drive once. The demo's own vault, a throwaway one in its temporary
  directory (D12), skips the check: the demo's backends say so (`Backends.check_mounts`),
  never its path or name, so the demo makes it, search opens it from the command line and in
  the TUI, and the TUI's archive and sync open it too, all without reading `/etc/fstab`. Every
  other vault is checked as above.
- **What leaves the vault stays recorded.** A file removed from the vault waits in `.bin/<id>/`
  under the path it had, with its `messages` row, as D2 says. The removal also records each
  server copy that file stood for, in `vault.db`'s `removed_mail` (vault migration 0008, #124):
  the account, the folder's levels, UIDVALIDITY, UID and `X-GM-MSGID`, under the id of the bin
  entry, which groups the copies of one removal. No archive saves those copies again while the
  server has them (§5.6), and the records outlive the purge of the entry, so mail removed long
  ago isn't saved again either. They go when the message comes back: an archive by hand, of
  messages the user chose by id, saves it again and drops every record of that removal, as
  restoring the entry does. A Gmail label folder's archive names its rows by id too, but isn't
  by hand, so it skips them as any folder's archive does.
- **The bin outlives `vault.db`** (#130). Each entry's row, with its removal records, is
  written beside its file too, as `.bin/<id>/.entry.json`: plain JSON, no more than `vault.db`
  holds (D16). It is written under a temporary name, flushed, renamed into place and its
  directory flushed, so a crash leaves it whole or absent, and it is flushed before the entry
  counts as held, in the transaction that ends the move into the bin; a crash before then leaves
  the entry moving, for the next bin operation's recovery to finish, writing it again. A change
  to what it says, as a recovery holding back a cut-short purge, or an archive by hand dropping
  removal records, marks the row (`record_current`, vault migration 0014), as are the entries
  of releases before it, and that recovery writes those again. It goes with the row, when the
  entry is restored or purged. Once `rebuild-index` has made a lost `vault.db` again from
  `Maildir/`, it records each entry `vault.db` lacks again from its record, under its id
  (`core.bin.record_again`): held, purged by when its file first came in, with its removal
  records, its message's row under the folder row of its path, which it makes as
  `rebuild-index` makes one where the directory has gone, and with no journal links, as the
  journal went with the old `vault.db`. A directory whose record can't be read, or whose file
  isn't where its record says, records nothing and is named; `doctor` reports its files as
  strays, as before, and nothing deletes them. A record beside no file, as a crash can leave
  between an entry's restore or purge and its directory's removal, records nothing.
- **Imported mail is local, and no account's** (#17). An import of an MBOX file or a directory
  of `.eml` files writes each message into its source's Maildir, `Local/Imported/<source>/`,
  whose directory is the source's name encoded as a folder level is (D2), chosen once; a name a
  case-insensitive disk would fold into an existing source's is that source. Files are written as
  archived mail is (`LocalWriter`, beside `FolderWriter`): in `tmp/`, flushed, linked into `cur/`
  without replacing anything, read back and checked. `vault.db` records them apart from the
  server's mail (vault migration 0015): `import_sources`, `imported_messages` (one row, and one
  file, for the same bytes in a source, with its date by D18), and the journal, `imports` and
  `import_items`, whose items move only forward as `job_items`' do. They aren't in `jobs`,
  whose accounts the config must keep listing (D7), nor in `messages`, which `doctor`,
  `rebuild-index`, the lists and search read as a server's mail; none of those reads
  `Local/` yet, so imported mail is neither listed nor checked by them (a follow-up).
- **`cache.db` is disposable.** A re-sync and re-index rebuild it, the same way gmail-archiver's
  index works.
- **File names follow MailVault's style:** a Maildir info suffix, then `.eml`
  ([D2](decisions.md#d2-vault-file-format-eml-files-with-mailvault-style-names) has the full
  rules).
  - Flags use only the standard letters `D F P R S T`. Local state (archived, only copy) lives in
    `vault.db`, not in the file name. MailVault adds an `A` letter for archived; we don't.
  - The separator is `:` on macOS and Linux, and readers accept `;` as well.
  - The schemas are numbered SQL migrations shipped in the package
    ([D8](decisions.md#d8-databases)).
- **Gmail gets one vault copy per message.** It is archived from `[Gmail]/All Mail`, keyed by
  `X-GM-MSGID`. Labels are metadata, so label "folders" are views over the copy rather than
  duplicate copies.

### 5.4 Per-message state

```mermaid
stateDiagram-v2
    [*] --> ServerOnly: header synced
    [*] --> OnlyCopy: imported from MBOX or a folder of .eml files
    ServerOnly --> InVault: archive, which fetches, writes and verifies
    ServerOnly --> [*]: removed on the server before it was archived
    InVault --> OnlyCopy: a complete sweep finds no server copy
    OnlyCopy --> InVault: restored to the server, or reappears
```

| Glyph | State | Rule |
|---|---|---|
| ☁ | Server only | On the server at the last sweep, with no vault copy |
| ▣ | In your vault | On the server, and a verified vault copy exists |
| ⊘ | Only copy | A vault copy exists, and the last **complete** sweep of the account found the message in no folder. Matching is by `X-GM-MSGID`, or by Message-ID plus size. The server's Trash counts as a folder: archived mail waiting there shows ▣ with "server copy in Trash" until Trash is emptied |
| • | On backup drive | Independent of the other three: a verified copy exists in the backup mirror |

- **A partial or failed sweep never produces "only copy".** The folder it was syncing stays stale.
  A message it found gone from one folder may be in another it never reached, so once it marks any
  message no longer present, the account stops reading as completely swept until a sweep
  completes (§5.5). Unknown never counts as absent; gmail-archiver's tombstone pass and MailVault's
  database rules both work this way.
- **When offline, the list header says how old the state is:** "as of 09:14".

`core/state.py` holds the rule as one pure function, `message_state()`, of what the cache and
`vault.db` say about a message, and set-based SQL that gathers the same evidence for many rows at
once, over the cache's connection with `vault.db` attached as `vault`; per-folder counts ("in
your vault 790/812") take two queries per account, never one per message.

- **Matching a vault copy to the server's.** By identity (§5.5); by provenance (folder,
  UIDVALIDITY, UID), which never mistakes one message for another; by the archive journal: an
  archive that finds a message's bytes already in a file of the account, in any folder, as after
  a UIDVALIDITY change or another client's move or copy (§5.6), links the UID it found the
  message under to that copy, and so does the link by bytes after each
  complete sweep (below); and, for a copy without an identity, as one `rebuild-index` restored
  before its size was filled in, by Message-ID and the file's length, which stands in for the
  RFC822.SIZE it lacks. Each way works both ways round, so a message shows once. A row whose
  file `rebuild-index` found missing is no copy.
- **Unknown is shown as such:** ▣ with "server copy unknown", never ⊘:
  - while the account doesn't read as completely swept;
  - for a copy with an identity, while a superseded row of the message stands: the server may
    hold it under a new UID that its identity doesn't match, as when it reports another size
    after the reset. This doubt yields to `server_gone_at`: an earlier complete sweep that found
    the message on no folder can't be undone by a renumbering;
  - off Gmail, where an identity holds a size, for a copy nothing matches, while the server
    holds a message that only the bytes could tell from it, whose bytes aren't known yet: one
    with its Message-ID, of any size, since a server may report another size for what it
    renumbered; or, for one without a Message-ID, one without one, of its size, or of any size
    if it came out of a renumbering (below), or of any size at all when the copy's size isn't
    known, or its folder is unconfirmed or has been renumbered since, or it has no UID (as an
    import won't), or a message without a Message-ID of its size was in a folder that has been
    renumbered since, as after another client moved it there; and while a message whose bytes
    are the copy's has no link to it yet. Such a copy can't be traced once it leaves the UID it
    was archived from: another client may have moved it, or the server renumbered its folder.
    Nothing resolves this doubt but the bytes, `server_gone_at` included.
- **Linking by bytes (#78).** After each complete sweep, before `record_server_gone()`,
  `link_by_bytes()` in `core/links.py` settles those doubts by the bytes, as the archive does
  with what it fetches (§5.6). It fetches, once, through the sync's read-only session and with
  `BODY.PEEK[]`, each present message that keeps a copy unknown: with the copy's Message-ID, in
  any folder; for a copy without one, a message without one of its size, in any folder, or of
  any size that came out of a renumbering, or in the copy's own folder once that has been
  renumbered. Each message whose sha256 is a copy's is journaled in `vault.db` as a done item
  of a `link` job, which links its folder, UIDVALIDITY and UID to the copy: no file is written,
  and nothing else in `vault.db` changes. The message then shows once, in your vault, and an
  archive of its folder finds it already there, so writes no second file. The header cache
  keeps every fetched message's sha256 (`server_messages.sha256`, cache migration 0005), so no
  message is fetched twice, and one whose bytes are another's keeps no copy unknown. A row
  "came out of a renumbering" when sync fetched it after finding its folder's UIDVALIDITY
  changed, or, for a new cache.db, which can't see a renumbering in its own rows, when the
  vault's copies of its folder were archived under another UIDVALIDITY than the folder has now
  and none of its rows is marked yet: `mark_renumbered()` marks those first
  (`server_messages.renumbered`), before the sync takes the vault's lock, since it writes only
  the cache. With nothing in doubt the link sends nothing, so a quiet sync still costs one
  `STATUS` per folder (D15). The rest of the doubt, as messages of any size in other folders
  after the copy's own folder was renumbered, isn't fetched, and stays unknown, never absent.

  So mail without a Message-ID that is still on the server, after its folder is renumbered or
  another client moves it, shows once, in your vault, after the next complete sweep, and so
  does mail on a server that reports another size for what it renumbered. Mail with a
  Message-ID that another client moves keeps its identity, so it shows once, in your vault,
  right away; archiving its new folder finds its bytes in the vault and writes no second file
  there (#90), as for any mail whose bytes a file of the account holds. Two narrower cases
  remain, both on a
  server that reports another size for what it renumbered, which no one has observed: mail
  without a Message-ID that another client moved into a folder of which the vault holds no
  mail of its own, which the server then renumbered, once cache.db is new, shows as only copy,
  since nothing tells of that renumbering; and with a new cache.db, such mail moved into a
  folder of which the vault does hold mail shows as only copy from the end of the first sweep
  until sync, right after it, marks that folder's rows, which it does before it takes the
  vault's lock, so even while another command holds the vault; it is never recorded gone,
  since recording comes after the link. The ground-truth tests check every only copy, and
  every copy newly recorded gone, against the fake server's own contents after another
  client's random moves, again on a server that reports another size for what it renumbered,
  and, with the link, that every archived message the server holds shows once, in your vault:
  when a sweep saw the moves before the renumbering, when none did, and with a new cache.db.
- **Recorded with the mail.** After each complete sweep, `record_server_gone()` sets `vault.db`'s
  `server_gone_at` to the sweep's time on each vault copy whose message it found on no folder,
  and clears it on one found again; a copy whose server copy is unknown, or whose file is
  missing, changes neither way. `vault.db` travels with the vault; the cache doesn't.
- **The backup flag** is `vault.db`'s `backed_up_at`, which the backup mirror (#16) sets once it
  has verified a copy. Until one is set, `state:backup` and the backup counts read nothing.

**Search** (`core/search.py`) finds each message the server has, once per folder holding it,
and each vault copy the server has none of, with its state, newest first by INTERNALDATE. Its
indexes are contentless FTS5 tables in `cache.db`, with the trigram tokenizer and
`remove_diacritics 1`: `header_index`, over each cached row's subject, sender and recipients, kept
in step by triggers on `server_messages`, so sync indexes headers as it writes them; and
`body_index`, over what each message's own bytes say, keyed by identity, else by where it was
fetched from, filled through `index_body()`: by `index_vault()` from archived files' text/plain
parts, and by #8 from HTML. A server row reads its own body, or, while it has none, that of a
vault copy the archive journal links its UID to (§5.4), as after another client moves archived
mail without a Message-ID: that copy shows only as the row now, so its words find the row. A
message is read 100 levels of parts deep, part by part without recursion, and one too deep for
Python's parser gives its headers alone.

- **Words.** The words a query needs are looked up together, once a search, into temp tables:
  a message matches when its cached headers hold them all, or its own bytes do, which hold its
  headers too. A negated word is a lookup of its own; one shorter than three characters falls
  back to `LIKE` over headers, matching a JSON list's values, never its syntax.
- **Two sides, newest first.** The server side reads present header rows, the vault side the
  vault rows the server has no present copy of. Each gives its first rows of a page, and search
  merges them. A side reads its rows with an INTERNALDATE through an index by date and stops at
  a page, so a filter, a negation or a common word that matches much of the mail costs about as
  many rows as the page needs; and the vault side reads no row older than the server side's
  last, once that side has a page. While the words a query needs have fewer than 2,000
  matches, a side starts from them instead; with more, it reads its newest 500 dated rows
  first, then reads on, or starts from the matches older than those, whichever should cost
  less at the pace it found them.
- **has:attachment** has an index of its own on the server side, of the present rows with an
  attachment by date (`migrations/cache/0009_attachment_dates.sql`), which the side reads in
  date order instead, its window those rows' newest 500. Only a few in a hundred messages have
  one, so a common word with has:attachment costs about as many rows as have an attachment,
  not every match of the word (#127). A vault row has one as its body says, else its cache row:
  a row whose body has none is ruled out as soon as its body is read, and a vault side that
  starts from the words' matches starts from the bodies with an attachment among them, and
  reads each match's body before anything else of it. While a body keyed by a file's bytes
  matches, which a copy can take instead of its own key's, it starts from them all.
- **Rows without an INTERNALDATE** are read on their own, and tested for the words as any row
  is. A server row whose headers sync couldn't read has no date, so it comes after every dated
  row. A vault copy without one is dated by its cache row, else by its Date header (D18), so
  any of them can come first, and a search reads them all unless it starts from a rare word's
  matches. Such copies are archived from rows sync couldn't read, or made by rebuilding a lost
  vault.db: `rebuild-index` on an existing vault.db keeps each row's INTERNALDATE, and the next
  archive fills a rebuilt row's in from its cache row. A row whose mail has left the server has
  no cache row once cache.db is new too, deleted or on another machine, so it stays without an
  INTERNALDATE for good.
- **What it costs.** Most searches over 50,000 messages take a few milliseconds on an Apple
  Silicon Mac. Some that match little read every row instead, and take far longer: a rare term
  of two letters, which the trigram index can't find, or a common word with a filter that
  matches little, such as a small folder's name, takes 45 to 90 ms over the bench's
  vault-heavy corpus, nearly half of whose mail is only in the vault. The bench holds them to
  a bound of their own, outside its mix and D15's 50 ms.
- **One snapshot.** A search's statements run in one read transaction, so a sync or an archive
  that commits meanwhile changes nothing it shows, and the next search sees all of it.
- **Conversations (#158).** `mail-archive search` gathers its page of hits into conversations,
  as the list gathers a folder's rows (§6.1), on the search's snapshot: `gathered()` in
  `core/listing.py` reads each hit's thread as the list reads a row's (`_threads()`, a vault
  copy's `VAULT_THREAD` once per hit), and each conversation's messages and senders as its row
  counts them (`_conversations()`). Each conversation prints once, where its newest hit is,
  with its hits indented below a line for it; a hit without a thread stands alone. Before it
  searches, it threads the copies its indexing read (`update_indexed()`, §5.5), with `vault.db`
  detached. `--flat` prints one hit a line.
- **The TUI's conversations (#289).** The TUI's search and its views gather their page the
  same way, on the search's snapshot (`found()` with `conversations`): a conversation of more
  than one message with more than one hit is one row, at its newest hit, and any other hit a
  row of its own, so one query gives the command's conversations. The owner decided on
  2026-12-05 what such a row stands for: its hits alone (`Row.hits`, its `keys`), which `x`,
  `e`, and later Bulk Delete (#15), take, never the conversation's other messages; `R` takes
  them too. Its `members` are still the whole conversation, for the thread view, with each hit
  standing for its message, the newest hit before another copy of the same message
  (`_conversations()`'s `hits`), so the thread view shows the copies the search found, at the
  newest hit, and `conversation_rows()` given the hits says of each message whether it is one
  (`Row.matches`): one that isn't stands for no message, so nothing selects or archives it.

### 5.5 Sync

`core/sync.py` keeps `cache.db` in step with the server, through the read-only session alone. For
each folder in an account:

1. **`STATUS (UIDVALIDITY UIDNEXT MESSAGES HIGHESTMODSEQ)`.** The folder's row in the cache holds
   what its last complete sweep left: the UIDVALIDITY of its rows, UIDNEXT and HIGHESTMODSEQ from
   the `STATUS` that began that sweep, and how many of its messages are present. If all four
   match, stop there: a quiet mailbox costs one `STATUS` per folder. MESSAGES is compared with
   what the cache holds rather than with an earlier `STATUS`, so a server whose search
   contradicts its own count is never taken at its word.
2. **`EXAMINE` (read-only).** If UIDVALIDITY changed, the folder's old rows are marked superseded,
   and every message is fetched again under the new one, each row marked `renumbered`, since a
   server may report another size for what it renumbered (§5.4). In the same transaction the
   folder's UIDNEXT, MESSAGES and HIGHESTMODSEQ are forgotten. So if the fetch fails, a later
   `STATUS` that matches the old values, as one can after a glitch, can't pass the folder as
   unchanged, and its flags are fetched in full rather than `CHANGEDSINCE` a mod-sequence that
   the new UIDVALIDITY may have restarted. If UIDVALIDITY changed between `STATUS` and
   `EXAMINE`, the folder keeps neither of `STATUS`'s UIDNEXT and HIGHESTMODSEQ, which count in
   the old numbering, so the next sync starts it afresh. Once the fetch completes, the
   superseded copies of messages found again are dropped, and vault copies are rematched by
   identity, then by their bytes after the sweep (§5.4). Vault files are never renamed or
   deleted because of a UIDVALIDITY change.
3. **New mail.** When UIDNEXT or MESSAGES moved, `UID SEARCH ALL`, then `UID FETCH <new UIDs>
   (FLAGS INTERNALDATE RFC822.SIZE ENVELOPE BODYSTRUCTURE BODY.PEEK[HEADER.FIELDS (REFERENCES
   LIST-UNSUBSCRIBE PRECEDENCE AUTO-SUBMITTED MESSAGE-ID)])` in batches of 500, each batch
   written in one transaction. Gmail also gets `X-GM-MSGID X-GM-THRID X-GM-LABELS`. References
   feeds threading, and List-Unsubscribe, Precedence and Auto-Submitted let Insights tell
   automated mail apart. The session takes explicit UIDs rather than `<last+1>:*`, which returns
   the newest message even when nothing is new.

   A row's Message-ID, and with it the row's identity, is the message's first Message-ID field
   in that header section, read as the vault reads it from the message's bytes, with the same
   function (`first_message_id()` in `core/imap.py`, which `message_id_of()` in `core/vault.py`
   calls): folded, it is unfolded; empty, or holding no ID that can be read, it means none, even
   when another field follows. A field counts only when the bytes before its colon are
   `Message-ID`, in any letter case, with nothing stripped. Servers differ on what else
   `HEADER.FIELDS (MESSAGE-ID)` returns: Dovecot also a field with spaces or tabs before its
   colon, and Cyrus, which Fastmail runs, only the exact name, as their sources read. Both
   return every field named exactly so, in order, so the first one in either's section is the
   first one in the bytes; a looser reading would take a field there, such as `Message-ID :`,
   that Cyrus never returns. `ENVELOPE` reports a Message-ID too, kept for display, but RFC 5322
   allows one, and with two, servers differ on which one `ENVELOPE` reports, Dovecot's the last.
   So on Dovecot, as the contract suite checks, and on Cyrus, as its source reads, a message's
   header rows, its minimal rows and its vault copy share one identity (#68). Other servers
   aren't tested here: one whose `HEADER.FIELDS` left out a field named exactly Message-ID would
   split them. The field costs no command more. A header section that is missing, or doesn't end
   in the blank line that ends a header, as an empty one or one cut short doesn't, even at the
   end of a line, may have lost the Message-ID or the end of it, so its header row can't be read.

   A message whose header row can't be read, because its reply can't be parsed or its header
   section isn't whole, or can't be stored, because it holds a number too large or text that
   isn't valid Unicode, such as an unpaired surrogate, gets a minimal row instead. Each row is
   checked before its batch is written, so it costs only its own message. One more `UID FETCH
   <those UIDs> (RFC822.SIZE BODY.PEEK[HEADER])`, with `X-GM-MSGID X-GM-THRID` on Gmail, gets what
   its identity and presence need: the message's whole header, which its first Message-ID field is
   read from as the vault reads it, so no server's choice of fields decides it. The row,
   written with its batch, is marked `unreadable_headers`. A header that ends in the blank line
   that ends a header is whole, and so is one exactly as long as the message's RFC822.SIZE,
   when that isn't 0, since then it is the whole message, on a server whose RFC822.SIZE counts
   the bytes it sends: one with no body and no blank line, which RFC 3501 returns without that
   line, though it includes it in every other header fetch. Any other header gives no row
   either, so on a server whose RFC822.SIZE differs from the bytes, such a bodiless message
   fails its folder. So does a message sized 0 with an empty header, which may be all a server
   sends for a message it can't read: a row from it would give the message no Message-ID, and
   off Gmail no identity, so its vault copy could match no copy on the server. A real message of
   no octets fails its folder too, a cost taken for that. So the minimal fetch reads mail whose
   header rows can't be read for want of the blank line: a message with none of the five fields
   asked for, on a server that answers `HEADER.FIELDS` for it with an empty section, as go-imap's
   issue 774 reports Strato's does; every message, on a server that left the line out of every
   `HEADER.FIELDS` answer but kept it in `BODY[HEADER]` (RFC 3501 requires it in both), which
   would leave the cache without subjects, dates or flags; and, on Dovecot, which adds the line
   even for a bodiless message, as the contract suite checks, such a message whose last line,
   without a line break, is one of the fields asked for, when Dovecot answers from its cache.
   Dovecot reads `BODY[HEADER]` from the message itself, as its source reads. A minimal row holds
   no flags, dates or addresses, flag changes leave it alone, the hourly flags fetch (step 4)
   doesn't ask for its flags, and only the daily retry (step 6) fetches it again;
   `migrations/cache/0002_unreadable_headers.sql` says what it holds. Beside that it keeps what
   threads the message: what the header says (#136), its first In-Reply-To and References
   fields, unfolded, and its Date, read from the same whole header with `threading_fields()`
   (`core/imap.py`), as indexing reads a vault file's (#103), never from `ENVELOPE`; and on
   Gmail its X-GM-THRID (#242), which, unlike the X-GM-MSGID, it can do without, so one that
   can't be read or stored is left out, not the row. Columns of their own keep them, which a
   header row leaves empty (`migrations/cache/0010_minimal_row_threads.sql` and
   `0011_minimal_row_gmail_threads.sql`), since 0002 keeps a minimal row's `gm_thrid`, `refs`
   and the rest NULL. With them it keeps which version of the minimal fetch read them
   (`MINIMAL_FETCH` in `core/sync.py`): a row whose header names nothing holds them all empty,
   as a row cached before the minimal fetch read them does, and the version tells the two apart
   (step 6). Its identity is computed as any row's is, so it matches the message's other rows
   and its vault copy. Sync's output says how many such messages each folder holds, on every
   run.
4. **Flag changes.** `UID FETCH 1:* (FLAGS) (CHANGEDSINCE <modseq>)` when the server has CONDSTORE,
   from the HIGHESTMODSEQ the cache holds. Without it, `STATUS` can't see flag changes, so every
   message's flags are fetched once an hour, even when `STATUS` shows nothing changed. Only a
   sync writes the cached HIGHESTMODSEQ, never a write of the app's own (§5.6, #306), so the
   sync after a write reads the write's own change back, which changes no row.
5. **Expunges.** The UIDs the cache has that the search didn't return. Their rows stay, marked no
   longer present. (QRESYNC `VANISHED` can come later if it's worth it.)
6. **The daily retry.** At most once a day per folder, a sync that examines the folder anyway,
   because something changed there or its hourly flags fetch (step 4) is due, fetches the header
   rows of the folder's minimal rows (step 3) again, in batches of 500, once steps 3 to 5 are
   done. A header row that reads now, and can be stored, replaces its minimal row in place, as
   long as it gives the message the same identity, so the row still matches the message's other
   rows and its vault copy; its own columns take over from what the minimal row kept for
   threading (step 3), which it clears. It isn't new mail, so it isn't counted as new. A header row that
   still can't be read or stored, or that would give the message another identity, leaves its
   minimal row as it was, and so does a fetch the server refuses, which doesn't fail the folder:
   the message stays present, and the folder's result is the same as if no retry had been due. A
   row that something else changed during the sync, as the TUI may once it changes mail, is left
   as it is. A minimal row left that another version of the minimal fetch read, as one cached
   before the minimal fetch kept what threads a message (step 3), is then fetched again with the
   minimal fetch, batch by batch (#242), and what that reads fills the row in place, as long as
   the message keeps its identity, so what state reads of it never changes; the row is threaded
   again. So it threads by its header, and on Gmail into Gmail's conversation, without a new
   `cache.db`, and is fetched so once, since it then holds the current version. One the server
   leaves out or refuses, or that would get another identity or one that can't be stored, stays
   as it was for the next retry, which doesn't fail the folder either. Whatever later adds to
   what the minimal fetch reads raises its version, and the retry fills the new column the same
   way. `folders.last_header_retry`, added by `migrations/cache/0003_header_retry.sql`, says
   when the folder last retried. It is written as the retry starts, so a retry that drops the
   connection, and so ends the sync, waits a day for the next one too. A quiet sync stops after
   `STATUS`, so it never retries, and still costs one `STATUS` per folder. With CONDSTORE, a
   folder where nothing changes is never examined, so its minimal rows wait for the first sync
   that finds it changed.
7. **Done.** Only when every step succeeded does the folder get its new state and the time of its
   last complete sweep. A folder that fails stays stale, and the next sync does it again. So does
   one holding a message that not even the minimal fetch can read, or whose minimal row can't
   be stored either: that message is unknown, and unknown never counts as absent.
8. **Conversations (#10).** After each folder, and once more as the run ends, the rows it wrote
   are threaded (below). Threading never fails a sync: should it fail, the rows wait for the
   next sync, and each shows as a conversation of its own meanwhile.
8a. **Flags into the vault's names (#9).** A caller that asks, `flags_changed`, is told which
   messages' flags the sync changed, before the next batch; the sync command, the TUI's sync
   job and each live-updates watcher (step 9, #400) then rename those copies' vault files, under
   the vault's lock, so the names follow the server's flags (D2, §5.6): each before it lets the
   account's lock go, a watcher on its own thread, through the hook the TUI hands it
   (`rename_for_watcher()` in `tui/syncing.py`). It costs one extra read of the rows per batch
   of flags, and nothing for a caller that doesn't ask. Each file takes the flags the header
   cache holds for its message as it is renamed, read under the vault's lock, not the flags the
   sync read (#420): a write of the app's own changes a message's cached flags and renames its
   file under that lock too, so no rename puts back flags older than the cache's, whichever
   comes first. Only the file of the copy's own folder and numbers is renamed (D2), only while
   the server has the copy and its row holds flags, and never over another file.

   **Renames owed (#420).** Once a sync has written a change into the cache, no later sync
   finds it changed, so a rename that the vault's lock turns away, while another command holds
   the vault, as an archive does for its whole run and a write for its own, is owed, not
   dropped: its message's row is noted in `cache.db`'s `owed_renames` (migration 0014), which
   the sync command says in a warning and the TUI logs. So are the changes a sync of the TUI's
   had read when the app's quit stops it, and those a sync that has the lock is about to
   rename, until it has. Nothing waits for the lock: whoever holds it next makes every rename
   owed, of every account, each to the flags the cache holds then: a sync, the command's, the
   TUI's sync job's or a watcher's, which looks after each folder sync, changes or none; or the
   end of any of the TUI's jobs, on its thread, since it may be the one that held the vault, as
   the read mark that opening a message sets (D21) does (`rename_owed()` in `tui/syncing.py`).
   Each is let go once made, unless its row's flags changed since they were read, as when a
   sync that the lock turned away meanwhile wrote them, which leaves it owed. One that can't be
   made, as when its name is taken, is logged and let go; one whose server copy has gone, or
   whose row holds no flags, renames nothing and is let go. The table is in `cache.db`, so owed
   renames outlast a quit, and the next run's first sync makes them; a `cache.db` deleted takes
   them with it, as it takes the rest of sync's state, and `doctor` compares no name with its
   flags. The files' bytes, and what `vault.db` records of them, stay as they were either way.
9. **Live updates.** While the TUI is open, `core/live.py` watches each account on its
   background connection (§5.7) with `IDLE` (RFC 2177), in INBOX, or in All Mail on Gmail, where
   INBOX is a view of it. When the server reports a change there (`EXISTS`, `EXPUNGE`,
   `VANISHED` or `FETCH`), even one it reported during an earlier command, the watcher syncs that
   folder alone, holding the account's lock, renames the vault files of the flag changes it read
   before it lets the lock go (step 8a, #400, #420), then waits; it syncs the folder as it starts
   and after each reconnection, too, since `IDLE` never reports what the folder held when it was
   opened. After a sweep, it syncs the folder only if the `EXAMINE` that opens it again reports a
   UIDVALIDITY, UIDNEXT, EXISTS or HIGHESTMODSEQ other than the folder's row in the cache, so a
   quiet sweep costs the watcher no `LIST` or `STATUS` (D15). An `IDLE` is re-issued every 29
   minutes. A dropped connection is tried again after 1 second, then a wait that doubles up to 5
   minutes, and starts over once an `IDLE` ends as it should; a server without `IDLE` ends the
   watching, and the periodic sync carries on. A password that can't be had (#126), as when the
   keychain has none for the account, or the `password_cmd` fails, is said once; the watcher then
   waits as after a refused login (below), reading the password no more on its own, since each
   sweep reads it anyway, unless a read failed in the 30 seconds before it (#236, below), and
   watches again on the connection of the first sweep whose login works, the periodic one's or
   `ctrl+r`'s, with no login of its own. The reader's login or an archive's that works ends the
   wait too (#221), though they keep their own sessions (D6): the app's `Logins.log_in()`
   tells the watcher from that login's thread, and the watcher then logs in on its own, rather
   than wait up to `sync_minutes` for the next sweep, whose login it makes in its stead. A
   write's login doesn't, as it doesn't go through `Logins.log_in()`; nor does a login that
   worked before the watcher's own last began, so no failure of its own is followed by another
   at once. Meanwhile the status bar names the
   account, after any whose login was refused, since only the user can mend either, and before
   any whose server can't check logins or that is offline. Every
   `sync_minutes` (5 by default), and once as it starts, the TUI sweeps every account, as
   `ctrl+r` does, quietly, on the same connection. Both yield to another sync's lock: the sweep
   leaves that account to it, and the watcher tries again 10 seconds later. A folder sync that
   finds mail gone leaves the account `dirty`, so "only copy" is hidden until a complete sweep
   (D9, invariant 3); a sweep of that account follows 10 seconds later.

   **A refused login (#112)** isn't tried again on its own, since a provider may lock an account
   that fails to log in again and again. Every login a watcher or a sweep makes goes through
   `core/logins.py`, which reads the password first, from the keychain or the `password_cmd`,
   logging in to nothing. Once the server refuses one, the watcher waits, and the automatic
   sweeps pass the account over, until the password read is another than the one refused, or
   `ctrl+r`, whose sweep tries it anyway; once a sweep's login works, the watcher takes its
   connection and watches again. A failure that the server says is only for now, RFC 5530's
   `[UNAVAILABLE]`, as when its check of logins is down, isn't a refusal: nothing is recorded,
   and the sweeps log in again. Nor does the watcher wait for them (#326): it reports that
   state as its own (`LoginsDown`), with the server's words from the code on and its wait, and
   logs in again on its own 30 seconds later, then after a wait that doubles up to 5 minutes,
   until a login works. It is the wait that a dropped connection's failures double, so a
   failure of either kind in a row doubles it, and an `IDLE` that ends as it should starts it
   over. Not a second, as after a drop: such an outage is seldom over in one, a provider may
   count each failed login against the account, and each try reads the password, which a
   `password_cmd` may prompt for. A sweep's login that works first lends the watcher its
   connection, as after a refusal; a refusal has it wait for a sweep's login, as above; and a
   try that can't reach the server, or read the password, reports offline, or no password, as
   ever. With the default `sync_minutes`, a spell of 10 minutes so costs about 7 logins, each
   with a read of the password, and one of an hour 27, against 3 and 13 before; a watcher that
   keeps its connection logs in to nothing, however long the spell. The TUI's live updates
   keep the spell themselves (#154): each login the watcher or a sweep makes tells them how it
   ended, and the first that fails so has a notification say once, quoting the server, that it
   can't check logins just now; the status bar names the account, after any whose login was
   refused or whose watcher waits for its password (#221), and before any offline, until a
   login ends otherwise or is refused: a try of the watcher's that can't reach the server then
   has it named offline. Such a login has read the password, so an account whose watcher still
   waits for it is named for its server meanwhile. An automatic sweep leaves that failure to
   the notification, and `ctrl+r`'s says it as it does any error.
   Of the refused password, only a digest is kept, HMAC-SHA256 with a key each run draws at
   random, in memory (D16). The refusal is said once, saying that `ctrl+r` tries again, and the
   status bar names the account while it is passed over.

   **A login mail-archive can't send (#153)**, as the server offers no way to, such as no
   `AUTH=PLAIN` for a password outside ASCII, or `LOGINDISABLED` without it, sends nothing: the
   adapter raises `ImapLoginNotOffered`, which names what the server would have to offer. It is
   recorded and passed over as a refusal is, and `ctrl+r` tries it again, since a server's
   configuration can change. But its notification says the server's configuration is in the
   way, not a wrong password, and what the server would have to offer; the status bar says the
   account can't be logged in to, as it does of several accounts once any is such; and the
   reader, the archive and the writes (#238) say the server's configuration keeps mail-archive
   out. A username or password holding a character that mail-archive can't send, a control
   character or a NUL, isn't sent either (`ImapLoginUnsendable`, #271): a changed password mends
   that, so its notification says so, as a refused login's does; but the status bar says the
   account can't be logged in to, and the reader, the archive and the writes say that
   mail-archive didn't send the login, and that a changed password mends it. A login passed over
   after any of mail-archive's own refusals says that mail-archive couldn't send it before, in
   the log too, not that the server refused it (`UNSENT_BEFORE`); and what the reader shows as
   kept from opening by one opens again once a login works, as after the server's (#155).

   **Opening mail (#125)** logs in through the same `RefusedLogins`, which the app holds
   (`Logins` in `tui/live.py`) rather than its live updates, since a run without them opens mail
   and syncs too. While the account's password is the one refused, a message that is neither
   archived nor cached logs in to nothing, and the reader says the login was refused and which
   key tries again; archived and cached mail open as ever. A refusal of the reader's login is
   recorded, and said once, as a sweep's is, so the automatic sweeps pass the account over too.
   Once the password read is another, or `ctrl+r`'s login works, the reader logs in again, and
   what it shows as refused opens again with no key (#155): the message, or each of a
   conversation's messages that the refusal kept from opening, from the row the reader has,
   through the same open as ever, on thread workers. The list isn't read again, nothing opens
   for a row the reader has left, and a message opened again is marked read as its first open
   would have marked it (D21). An open that the refusal answered while the login that ended it
   was on its way opens again too, once the reader is given it. Where
   the watcher's connection outlives the refusal, as on a server that keeps the sessions it let
   in once the password changes elsewhere, the automatic sweeps go on borrowing it, which logs in
   to nothing, and `ctrl+r` tries the login on a connection of its own, logged out at once, before
   its sweep borrows the watcher's; refused, the account isn't swept. A foreground session kept
   from before the refusal opens mail as before, as it logs in to nothing.

   **Archiving (#151)** logs in through that same `Logins` too, on the job's thread. Before an
   account's messages are journaled, the archive asks whether a login would be refused without
   being tried (`RefusedLogins.refuses`, which reads the password as a login would, #152, and
   tells no server anything; asked while a login of the account is on its way, as the watcher's
   is as the app starts, it first waits for that login's answer, as a login waits for its turn,
   so that a refusal which that login brings counts too, #239; once that login is refused, the
   question reads the password itself, once, and answers from that read, since that login read
   it before the archive asked: a password changed in the keychain meanwhile is the one it
   answers for, #346):
   if it would, the account is left out of the archive, with no login and nothing written to the
   vault, and the archive's note says the login was refused and which key tries the account
   again, without repeating what the refusal's own notification said. The archive's other
   accounts are archived as ever. A login the server refuses as the archive makes it is recorded
   and said as a sweep's is, and leaves that account the same way, its messages journaled; the
   next archive takes that job up. `ctrl+r`'s sweep, then a changed password, each end the
   refusal, and the next `e` archives. The archive asks before it takes the vault's lock, which
   it takes for each account in turn rather than once for them all, so that asking's wait is
   never under it (#320). Under the lock it journals the account's messages, then logs in
   without waiting for its turn (`waits=False`): if another login of the account set off since
   it asked, as a watcher's reconnection may, its own isn't sent (`LoginInFlight`), and the
   archive lets the lock go, asks again, which waits for that login's answer, and journals and
   logs in again, which resumes the job it journaled. So no wait for another login's answer is
   under the lock, which a command started meanwhile, such as a restore from the vault bin,
   would find busy; another command can take the lock between two accounts, though, and the
   archive then stops there, as one that finds the vault busy as it starts does.

   **Changing mail (#238)** logs in through that same `Logins` too: `U`, `s`, `m`, `#`, `u` and
   the read mark that opening a message sets, each on its job's thread, by the reader's rules.
   The tripwire keeps every name that writes out of the app and its logins (#178), so the
   writable opener is wired in `tui/writing.py`, and the app hands each write job its `Logins`,
   whose `RefusedLogins` the job logs in through; the opener logs in with the password it is
   handed, the one `RefusedLogins` read, and has no way to read the account's own (#320). Before
   a write opens anything, it asks whether its login would be refused without being tried, as
   an archive does: if it would, it sends nothing, opens nothing, not even the vault a delete
   makes when there is none yet, and says the login was refused and which key tries the account
   again, in the reader's words. A write that holds the vault's lock takes it before it logs in,
   as before, but its login doesn't wait under the lock for another of the account's (#320): if
   one set off since the write asked, as a watcher's reconnection may, the write's isn't sent
   (`LoginInFlight`), and the write lets the lock go, asks again, which waits for that login's
   answer, and tries again. So no wait for another login's answer holds the lock, and a command
   whose turn comes while the write logs in, such as a sync's step after its sweep, still finds
   the vault busy, rather than the write. With no vault yet, a delete logs in first, as there is
   no lock to hold, and makes the vault only once its login is answered, so that a refusal met as
   it logs in makes nothing either. A write whose login the server refuses as it is made says
   the same as one refused before; the refusal is recorded and said once, as a sweep's is, so
   the automatic sweeps pass the account over too. A write's login that works ends a refusal, as
   any other does. The read mark says nothing of a refusal, as it says nothing when it works:
   the refusal's own notification said it, and the status bar names the account. While a
   refusal stands, opening a message starts no read mark at all (#318): the app asks
   `RefusedLogins` whether the account's login is refused, which reads nothing and waits for no
   login, on the UI thread, as the status bar does; so nothing shows the message read, no
   password is read, nothing is sent, and no other write is turned away as one running. A
   refusal recorded after that question stops the job as above, quietly. Once a login of the
   account works and ends the refusal, the next time the reader comes to the message marks it
   read. So a message opened while a refusal stands, after the password was changed outside the
   app, is marked the next time the reader comes to it once a login has read the new password:
   `ctrl+r`'s at once, else the next automatic sync's, within `sync_minutes`, or sooner another
   login of the account that reads it, as opening mail only on the server, an archive or a write
   does once the last read's half-minute is over. The same holds while the last read of the
   account's password failed, as when the keychain is locked or has none for it, or the
   `password_cmd` fails (#236): the app asks `RefusedLogins.last_read_failed()`, which reads
   nothing and waits for no login either, and starts no read mark, so none reads the password
   again or says it can't, and none turns `U` away (#407). Once a read of it works, the next
   time the reader comes to the message marks it read: so a password put back outside the app
   counts at once with `ctrl+r`, which has each login read it again, else once a login reads it
   after the failed read's half-minute: the next automatic sync's, within `sync_minutes`, or
   sooner the reader's, as it opens mail only on the server. A read mark that finds the vault's
   lock held, as a sync's step after its sweep holds it, waits for it, saying nothing (§5.7,
   #386).

   **One login in flight (#156).** Of an account's logins, one at a time goes to its server,
   whoever makes it: the watcher, a sweep, the reader, an archive or a write. Which waits is
   which came second: a login on its way goes on, and one begun meanwhile waits for its answer,
   on its own thread, the watcher's or a thread worker's, never the UI thread. If the server
   refused the same password, the waiting login takes that refusal for its own, without logging
   in, even for `ctrl+r`, since the answer came after it began, and only the login that was
   refused says so: so as the app starts on a server-only message of an account whose password
   is wrong, the reader's login and the watcher's send it once, not twice, and a write begun
   meanwhile sends it not at all. Otherwise it logs in once the first has its answer, with a
   session of its own, so the account keeps its separate connections (D6), a write's included.
   Each login reads its password before it waits, so a keychain prompt nobody answers holds up
   only the login that asked for it; and the wait lets go of `RefusedLogins`'s lock, which the
   status bar takes on the UI thread to ask which account is refused. Meanwhile keys answer, and
   the reader says "Fetching from the server…", as for any message the server sends. No such
   wait is under the vault's lock, so a command that needs the vault meanwhile isn't turned away
   as busy (#320): a write or an archive asks before it takes the lock, and its login under the
   lock doesn't wait, but has it let the lock go and wait (above). A login
   waits at most 30 seconds, as long as a login waits for its server, then fails as one the
   server didn't answer, without being sent. A watcher's own login stops as the watcher does, as
   the app ends (#239): a wait for its turn ends at once, and one whose turn has come isn't
   sent, so the watcher's thread waits for no other login's answer. The other logins, and a
   login already sent, are still waited for as the app ends, up to 30 seconds, as before.

   **One read while refused (#152).** A read can cost the user something, a keychain prompt or
   a `password_cmd`'s, so while an account's refusal stands, a read that finds the refused
   password stands for the logins after it for 30 seconds (`REREAD_AFTER`): they pass the
   account over from what is recorded, reading nothing, so opening a few messages in a row, or
   a conversation's one after another, reads it once, not once each. Each read that finds it
   again starts the 30 seconds over; one that finds another password ends them, and is tried.
   `ctrl+r`'s sweep always reads the password and tries it, and the TUI forgets the reads as it
   reads its config again, as an account added, or added again, has it do: either can change
   where a password comes from. An archive's or a write's question reads it too, once, when a
   login of the account is refused after it asked, as the one on its way that it waited for:
   that login read the password before the question, so a password changed meanwhile goes
   ahead, rather than wait out the 30 seconds of that login's read (#346). A login answered
   otherwise, taken, failed only for now or not reaching the server, or one not sent, as one
   stopped, has the question read no more than before. So a password changed outside the app is
   tried by the first login once 30 seconds have passed since the last read, with no login
   before it; and the automatic sweeps, a minute apart at the least, each still read it, unless
   another login did in the 30 seconds before. Of a read, only its moment is kept, on the
   process's monotonic clock, in memory, while the refusal stands (D16).

   **One read while it can't be read (#236).** A read that fails, as when the keychain has no
   password for the account or can't be used, or the `password_cmd` fails or times out, stands
   for the same 30 seconds, refused or not: the logins after it, the reader's, an archive's, a
   write's and the automatic sweeps', raise its `CredentialError` again, with the same words,
   reading nothing. So a conversation runs a failing `password_cmd` once, not once per message,
   and the reader says why for each, as the syncs and the archive say it. The TUI names the kind
   to `RefusedLogins` (`no_password`), as it does to the watchers (#126), so a watcher whose login
   is answered from such a read waits for a sweep's login as after its own. The last read is
   the one that answers: one that works ends the 30 seconds, as one that finds the refused
   password does, which then starts its own, and one that fails ends that one's. Each read that
   fails starts them over. The TUI forgets the reads as `ctrl+r` starts its sync, as well as
   when it reads its config again, as adding the account again, which the keychain's error
   advises, has it do: so the next login reads the password, the reader's too, since a sweep
   that borrows the watcher's connection logs in to nothing, and reads nothing; where the sweep
   logs in, its own login, which tries `again`, reads it. `refuses` answers from such a read
   only where it would read, where a refusal is recorded. Of the read, only the error's class,
   its words and the moment are kept, in memory, while it stands: not the error, its traceback,
   or a frame of the read (D16). A read that raises anything else is kept nowhere.

   **Opened again once it can be had (#266).** What the reader couldn't open for a password
   that couldn't be had, a message or each of a conversation's messages, says why in the read's
   words, and opens again by itself, through #155's open, once a login of the account works,
   whoever makes it, the reader, an archive, a sync or a watcher: the app's `Logins.log_in()`
   posts that news to the UI thread from the login's own thread, as a refusal's end is posted,
   with live updates or without, and a refusal's end is such news too. A write's login, which
   doesn't go through `Logins.log_in()`, is news only where it ends a refusal. The end of
   `ctrl+r`'s sync is news too, since its sweep may borrow a watcher's connection and log in to
   nothing: then the reader's own open is the next login, and reads the password.
   Either way it opens again only if the last read of the password didn't fail, as
   `RefusedLogins.last_read_failed()` says from what #236 keeps, reading nothing: so a sweep's
   read that failed answers the reader too, and while the password can't be had nothing reads
   it more often than before. An open on its way as such news came opens again once the reader
   is given it, unless a read has failed since; one that no such news met on its way doesn't,
   even where its read no longer stands. The reader's words for it end as a refused login's do,
   with the sync action's first key, from the key table, and what it does (#272): "ctrl+r
   reads the password again, and opens this message if it can", or nothing with no key bound.
   The syncs' and the archive's notes for it don't name the key.

**Conversations (#10).** `core/conversations.py` threads mail with the JWZ algorithm, written
from its published description (jwz.org/doc/threading.html, which RFC 5256 restates), over each
message's Message-ID, its References, and the first ID in its In-Reply-To: a message whose
Message-ID another already holds gets a place of its own, by its own References, as RFC 5256
says; a stand-in holds two or more replies whose parent never arrived; messages are taken oldest
first, so mail that arrives before its parent threads as if it had come after. The subject
fallback, which joins roots by subject, is there but off. On Gmail, a message's X-GM-THRID is
its conversation, and JWZ isn't used. Threads span all of an account's folders, Sent included,
and are kept in `cache.db` (migration 0007): `threads`, an id per conversation, its X-GM-THRID on
Gmail, and the earliest date among its messages; `server_messages.thread`, on every row, present
or not, so a vault copy is in its message's thread through the rows that are its server copies,
by identity or provenance, as state matches them (§5.4); and `thread_mentions`, every Message-ID
each thread's messages carry or refer to. A sync threads only what it wrote: a copy of a message
already threaded, as after a move, takes its thread; the rest are threaded with the messages of
every thread that names an ID they name, and of every thread that names an ID those name, until
no other thread does, which gives what threading the whole account would, at a cost of the
threads touched. It threads them 500 rows, and 500 vault copies, a transaction, oldest first
(`THREAD_BATCH`, #241), each batch as if it were all that had arrived, which gives the threads
one transaction would, so that a big folder's threading holds `cache.db`'s write lock no longer
at a time than a batch of its header rows does (§5.7). A read between two of them finds the rows
of the batches before in their threads, and the rest in none yet, each a conversation of its
own, as between a batch of header rows and its folder's threading. A thread keeps its id across
syncs: a message that joins it takes its id; when
JWZ joins two threads, the joined one keeps the id of the one whose root is older; and a thread
JWZ splits keeps it for the part with its oldest message. No id is given twice: the id of a
thread that a join removes, the newest's too, names no later one. A row whose headers are written
again, as the daily retry writes them, is threaded again, and gets its thread back. A minimal row
(step 3) threads by what its own header says, its In-Reply-To, References and Date (#136), so a
reply whose header row can't be read is in the conversation it answers after the sync, rather
than once the retry reads it; then the header row takes over, in the same thread. One whose
header names no ID that can be read threads by its Message-ID alone, as every minimal row did
before. On Gmail it threads by the X-GM-THRID the minimal fetch reads (#242), into Gmail's
conversation, as its header row will; one whose X-GM-THRID can't be read takes the thread of its
message's other rows, else threads by JWZ with the account's other rows that have none. A row
that leaves JWZ's threads for Gmail's, as such a row does once it gets its X-GM-THRID, has the
JWZ threads it was in worked out again without it, since it may have held their messages
together. A minimal row cached before the minimal fetch read all of this gets the rest at the
daily retry (step 6), without a new `cache.db`, and is threaded again then.
Explorer
(#11), saved views (#12), compose (#19) and the chat view (#22) key on the thread id with its
account (`ThreadKey`). Mail only in the vault (#103), which the header cache has no row for, as
a message that left the server before this `cache.db` was made, is threaded by its own file's
Message-ID, References and In-Reply-To, which indexing (§6.1) keeps in its row of `bodies`
(migration 0008), so `cache.db` stays disposable (D8). That row is threaded with the account's
other messages, by the update after a sync's folder, after the TUI's indexing, or after
`mail-archive search`'s (#158), once the account has had a complete sweep: until then, a copy
of mail in a folder not synced yet looks the same. A retired account's copies wait for none,
since none will come (§6.1), and so it is when an account's threads are all worked out again
(`rethread()`, #224). A vault copy's thread is its server copies', else its own row's, so the
list, a row's messages, the thread view and `mail-archive search` (#158) count it in its
conversation, and so does `is:needs-reply`, whose reply it can be (#159); once a sync writes a
row of its message, that row takes the copy's place. On Gmail (#157), a file's headers don't
carry its conversation, but `vault.db` keeps its `X-GM-THRID` (§5.3), and indexing keeps that
in the copy's row of `bodies` too (cache migration 0012), from the file's row as it indexes
the file, or, for a body indexed before `vault.db` had it, without reading the file again.
Such a row is threaded by it alone, as a Gmail row of the header cache is, never by JWZ: into
Gmail's conversation, with its mail still on Gmail, and a conversation that has left Gmail
whole is one thread too. A row that gets its `X-GM-THRID` later leaves the JWZ thread it was
in, which is worked out again without it. A copy with none recorded, as one archived before
`vault.db` kept it, whose message left Gmail before any `cache.db` that saw it, threads by its
own headers with the others like it, by JWZ, apart from Gmail's conversations.

**Complete account sweeps.** Only a complete sweep of the account can produce the "only copy"
state ([D9](decisions.md#d9-safety-invariants), invariant 3). A sweep is complete when, in one
run:

- `LIST` succeeds, lists INBOX, and gives no folder that sync sweeps a name it also gives another
  folder, as `&2AA-` and `&-2AA-` would be once decoded. The adapter then refuses to open either,
  rather than guess, and asks for one to be renamed in another mail client. INBOX and `Inbox`
  count as such a pair too: INBOX still opens, as any spelling of it does, but a server that
  keeps a folder `Inbox` apart from INBOX would hide the mail in it. A folder listed twice
  under the same name, byte for byte, is one folder, and a repeated name that no swept folder
  has, such as a Gmail label's, holds no mail of its own, so it doesn't count;
- every swept folder succeeds, Trash and Junk included;
- a last round of `STATUS` over every folder finds no mail arrived in or left any of them.

That last round is there because a message moved during the sweep, into a folder already checked,
would otherwise be found in no folder at all. When a round finds movement, the folders that moved
are synced again and another round checks; after three rounds with movement in each, the sweep is
left incomplete for the next sync to finish. A `LIST` that leaves out a folder marks its mail no
longer present, and that counts as movement too, so the next round's `LIST` has to agree before
the sweep completes; a folder missing from one `LIST` and back in the next is fetched afresh.
`sync --folder` never completes a sweep.

**A sync that doesn't complete a sweep** keeps what it wrote: the mail it fetched, and the mail it
found gone. A message gone from one folder may be in another the run never reached, so every write
that marks a message no longer present also sets the account's `dirty` flag, in the same
transaction, and only a complete sweep clears it. The cache reads as completely swept only while
`accounts.last_complete_sweep` is set and `dirty` is 0, and that is what "only copy" (#6) reads. A
run that only adds mail leaves the last sweep standing: the cache still holds all that sweep found.

**A write's mark (#265).** A move, a plain delete, which moves to Trash, and an undo whose move
back the server names no UID for each take a message's row out of its folder's list too (§5.6), so
each sets `dirty` in its own transaction, and counts the mark in `accounts.write_marks` (cache
migration 0013). A write runs on a connection of its own, beside the TUI's live sweeps or the CLI's
sync in another process, and a sweep may not have seen it: its last round may have read the
`STATUS` of the folders the message left and went to just before the move, and found nothing
moved. So a sweep reads `write_marks` as its run begins, before it reads anything from the server,
and as it completes clears `dirty` only if `write_marks` still holds that; a mark set since stays
until a sweep that began after it completes. Sync's own marks don't count: they are findings the
sweep goes on to confirm, so it clears them, as it clears a write's mark from before it began,
whose change on the server came before anything it read. Both columns are in `cache.db`, so the
rule holds across connections and processes alike. A sweep that keeps a write's mark is complete
all the same: it sets `AccountResult.swept` and `last_complete_sweep`, so the TUI and the CLI link
archived mail by its bytes after it, as after any; but `record_server_gone()`, which reads the
mark, records nothing, and archived mail the server has no row of reads "server copy unknown"
(D10), never only copy. With live updates, the sweep that clears it is the next periodic one
(`sync_minutes`, 5 by default) or `ctrl+r`'s, or a watcher's, which follows only mail its folder
sync finds gone, not a row a write has taken out of the list already. So a session that moves or
deletes mail while sweeps run keeps the mark until up to `sync_minutes`, and a sweep's length,
after its last such write.

**One sync per account.** A lock file per account, `locks/<account>.lock` in the app data dir
(through filelock), keeps the TUI's sync and the CLI's apart. Whichever starts second says a sync
is running and stops at once, before connecting.

Folders are identified by SPECIAL-USE (`\Sent \Trash \Drafts \Junk \All \Archive`).

For Gmail, sync sweeps the folders flagged `\All`, `\Trash` and `\Junk`. INBOX and user labels
are views over `X-GM-LABELS`, not separately synced folders
([D2](decisions.md#d2-vault-file-format-eml-files-with-mailvault-style-names)). Because Trash and
Spam are swept too, "only copy" means the message is gone from every folder. Gmail can be set not
to show Trash or Spam over IMAP; then the mail there can't be counted, and no sweep is complete
until it shows them again. Its "Folder size limits" setting can also cut each IMAP folder to its
newest 1,000, 2,000, 5,000 or 10,000 messages, and `STATUS` and `SEARCH` agree with the cut, so
older mail would look gone. While All Mail, Trash or Spam shows exactly one of those counts, no
sweep is complete, and sync names the folder; one that really holds that many waits until its
count changes. Trash matters as much as All Mail here, since mail in it is still on the server.

**Identity.** `core/identity.py` holds the one definition of a message's identity: its
`X-GM-MSGID` on Gmail, else its normalized Message-ID plus its RFC822.SIZE. The Message-ID is
the message's first Message-ID field, which header rows, minimal rows and the vault all read
the same way (step 3), whichever field the server's `ENVELOPE` reports. Each cached row carries
that key, a minimal row included, and state (#6) and tags (#32) match on it. The same module
normalizes addresses, for Explorer's sender groups (#11).

### 5.6 Archive-then-delete

```mermaid
sequenceDiagram
    autonumber
    participant UI as TUI or CLI
    participant J as Job journal (vault.db)
    participant S as IMAP server
    participant V as Vault (Maildir)
    UI->>J: Archive and delete Personal/INBOX 2024 (3,912)
    J->>J: record the job, items pending
    loop batches of 200 UIDs
        J->>S: SELECT, check UIDVALIDITY is unchanged
        J->>S: UID FETCH BODY.PEEK[] RFC822.SIZE
        S-->>J: message bytes
        J->>V: write to tmp/, fsync, hard-link into cur/, fsync the directory
        J->>V: re-read, sha256 must equal the fetched bytes
        J->>J: items verified
        opt re-fetch verification
            J->>S: UID FETCH again, compare sha256
        end
        J->>S: UID MOVE to Trash, or flag Deleted then UID EXPUNGE
        J->>S: UID SEARCH confirms the UIDs are gone
        J->>J: items done, server copy in Trash, or only copy after an expunge
    end
    Note over J,V: A crash resumes from the last recorded item state. Nothing unverified is deleted.
```

**The job runner, as built for archiving (#4).** `core/jobs.py` journals a job's items in
`vault.db` before any is fetched: the selection, the job and its first 5,000 new items in one
transaction, then the rest 5,000 a transaction (`JOURNAL_BATCH`, #241), so that none outgrows
`vault.db`'s page cache, which a transaction that does spills to the file under the EXCLUSIVE
lock, keeping readers out until its commit (§5.7). A crash between two of them leaves the job
active with the items journaled so far, pending and none fetched: the same selection, asked for
again, resumes it and journals the rest before its run, as it does mail that matches since;
another selection's archive journals that mail in a job of its own and archives each message
once, and the next start of any archive ends the cut-short job's items, their messages found in
the vault. An item's state moves only forward, `pending → fetched → written
→ verified → deleted → done`, or to `failed` or `skipped`, and `vault.db`'s triggers refuse any
other move, and any move once the job has finished; `run_archive` reads the job again from
`vault.db` rather than trust the caller's copy. Archiving takes an item from `pending` to `done`
once its file is written, verified and recorded; #14 adds the delete steps between. A run works
folder by folder: `EXAMINE`, items whose UIDVALIDITY changed since the sync skipped, then batches
of at most 200 messages and 32 MiB, each fetched with `BODY.PEEK[]`, written and verified, then
recorded in one transaction. A fetch the server refuses is split in halves, down to single
messages, so a message it won't send fails alone; once every message of a batch has been refused
one by one, refusals aren't split again until the server sends a message. A message the reply
leaves out is gone only if `UID SEARCH` says so: one `UID SEARCH ALL` of the folder a run,
trusted only for what it didn't find, since a used UID never comes back, and a `UID SEARCH UID`
of just the UIDs it did find, in case they left since; otherwise it fails, to be tried by a
later job, since unknown never counts as absent. A file a crash left for a message left out is
recorded either way, so it never stays unrecorded once its item ends. Each item that fails is
logged with its UID and why, and quiet skips with their UIDs as a set, one line for many. A
message whose RFC822.SIZE disagrees with its bytes is fetched again first
(§10); if the server refuses that fetch, or sends different bytes again, matching neither, only
that message fails. Mail already in the vault, by provenance, on Gmail by `X-GM-MSGID`, or by
a done item of an earlier job, isn't fetched. Nor is mail the user has removed from the vault,
while the server still has it (#124): the selection skips the copies `removed_mail` records
(§5.3) and says how many (`ArchivePlan.removed`), and a job a crash left active has its pending
items for them skipped as it is rolled forward, so no archive of a folder, of an account or of a
date range, and nothing automatic, writes a file for them. An archive by hand, of messages the
user chose by id, takes them: the records of their removals go first, every copy each removed
file stood for, and the planning then treats them as any other mail. A Gmail label folder's
archive names its rows by id too, but isn't by hand (`start_archive(by_hand=False)`), so it
skips them as any folder's archive does. Skipped mail gets
no file, and so no vault copy verified in the job, so #14's delete steps leave it on the server
(invariant 1 below). Bytes already anywhere in the account's vault
count as archived (#90): a fetched message whose sha256 is that of a file of the account, in
any folder, gets no file, and its item is done with that file's row, which links its folder,
UIDVALIDITY and UID to the copy, as after a UIDVALIDITY reset, another client's move or copy,
or a second message with the same bytes, even in the same batch. `vault.db` finds them through
`messages_by_account_sha256` (vault migration 0005). Proof is the sha256, never a Message-ID or
a size; another account's files never count, nor does a row `rebuild-index` found missing; and
on Gmail a row with another `X-GM-MSGID` is another message's copy, with its own labels (D2).
A file a crash left under the message's own name comes first, and is recorded; its own row
whose file went missing doesn't, and stays missing while it is linked to another file. A copy
linked so is never filled in from the message, which may be another. Once a sync has the
folder's new UIDs after a reset, the job's items under the old ones are skipped without being
reported as problems. A crash, Ctrl-C or a lost connection leaves the job active, and the same
selection resumes it; a cancelled job never resumes, and starting any archive rolls the
account's active jobs forward, ending the items whose messages reached the vault since, and
those whose messages the header cache shows gone from the server or renumbered since they were
journaled (recorded from the file a crash left for one, else skipped), and the jobs left with
none pending, so no job waits for its own selection again. A crash after a batch's files reach `cur/` but before their rows commit
leaves files that their names alone tie to their messages: an item that can't be fetched any
more, gone or renumbered, is recorded from its file, and a message fetched under a new
UIDVALIDITY is matched to such a file by its bytes, so nothing is written twice. A folder whose
directory can't be made, or a file that can't be written, fails only its messages; a full,
read-only or failing disk, or a vault whose directory or marker is gone, stops the run, the last
checked before each folder and batch so that it is told as such rather than as `vault.db`'s
error. The marker counts because a drive unmounted from under a vault at its top leaves its
mount point behind, the vault's directory, empty, on the disk below (#66). A file
written by the run is read back from the disk right after its write; a file found already in the
vault, or recorded from a file a crash left, is hashed as it is read, maybe from the system's
cache, and done without being compared with the server's bytes, so #14's delete steps must
verify it, against the server's bytes and the disk, in the same job. For a message linked by
its bytes, that is the file its item's row names, which may be in another folder's directory
under another message's name: the fetched bytes matched only the sha256 its row records.

**Archive & delete, as built (#14).** A job of its own kind, `archive-delete`, journaled as an
archive's is (`start_archive_delete`). Its selection takes the messages in the vault already
too, and leaves out, on the server, mail the user removed from the vault (#124), even named by
id; its params record the selection, `verify` (`hash`, or `refetch`) and `server_delete`
(`trash`, with Trash's name, or `expunge`), so a resume runs as it started, whatever the config
says by then; and the host, port and username the account pointed to, since its UIDs name
messages on that server alone: `resume_job` refuses a job whose account the config file has
pointed elsewhere since (another host, port or username), journaling nothing, and the same
command starts a job of its own there.
`--dry-run` makes the same selection and journals nothing (`plan_archive_delete`),
asking the server only its capabilities. A run (`run_archive_delete`) works folder by folder
under `EXAMINE` on the read-only session, then batch by batch, each step journaled before the
next. A pending item whose message the user has removed from the vault since the job was
journaled is skipped, neither saved again nor deleted (#124). The archive steps above end an
item `written` rather than `done`, with the sha256 of the bytes the server sent for it
(`job_items.server_sha256`). The check compares each copy with the bytes the server sent in this
run, never with a vault row's sha256 alone, which may be its file's own, as rebuild-index
records it, or another server's message's under the same folder, UIDVALIDITY and UID; nor with
a sha256 an earlier run recorded, since the same host, port and login may lead to another
server by then (a tunnel, or a DNS name pointed elsewhere). So a message this run's archive
steps didn't fetch (one they found in the vault, or recorded from a file a crash left, and one
an earlier run fetched) is fetched now, as every message is again with `refetch`, and must send
the bytes any run recorded for it; the run keeps its own digests in memory, since 0016 lets
`server_sha256` be written once. Then it re-reads each item's vault file from the disk, asking
the system not to serve it from its cache (`vault.sha256_on_disk`: `POSIX_FADV_DONTNEED` on
Linux; on macOS `F_NOCACHE`, which can't evict pages read before), which must hold the server's
bytes too: `verified`, with their sha256; `failed`; or `skipped`, for a message gone from the
folder. An item a run that died left `verified` is fetched and checked on the disk again before
its delete, so every delete follows a check against the server and the disk in its own run.
Then each directory from the vault's down to the copies' `cur/` is flushed, once a run, since a
folder's writer leaves the levels it finds unflushed (#302). The delete step is in
`core/clearing.py`, apart from `jobs.py`, which never names a writable session: on a writable session opened for the job (D6), `SELECT`, and a check that the
UIDVALIDITY is the one the copies were verified under, else nothing more is sent and the batch
fails; `UID SEARCH` of the UIDs; `UID MOVE` to the Trash SPECIAL-USE names, or its `UID COPY`
fallback, or in expunge mode `UID STORE +FLAGS.SILENT (\Deleted)` and `UID EXPUNGE` of those
UIDs (`WritableSession.expunge`); then `UID SEARCH` again, whose answer, never the tagged `OK`,
says what left. What left is `deleted`, with the Trash UID its `COPYUID` named, then written down
in the header cache (`writes.record_removed`): its row out of the folder's list and, in trash
mode, into Trash's, with the account marked dirty as after any move, so it reads "server copy in
Trash"; in expunge mode nothing marks the account, and the message's own vault row takes
`server_gone_at` as the item goes `done`, so it reads only copy at once. On Gmail, deleting
moves mail from All Mail to Trash whatever `server_delete` says. A server without MOVE or UIDPLUS,
or for `expunge` without UIDPLUS, gets no job: the command says why before journaling, and
`archive` still works. A refused `UID EXPUNGE` after its `UID STORE` (expunge mode, or the copy
fallback) leaves its mail flagged `\Deleted`, which its failure says, as `jobs cancel` does of
a job's `verified` mail. `vault.db`'s triggers (vault migration 0016) let an item reach
`verified` only with a `server_sha256` its vault row records, and `deleted` only from
`verified` while its row still records it, both only in an archive & delete job and never when
journaled; and they never let an item's job, folder, delimiter, UIDVALIDITY or UID change, nor
its `server_sha256` once set, nor a job's kind. They can't tell where a `server_sha256` came
from: that it is the sha256 of what the server sent, in the run that deletes, is the code's to
keep (`_DeleteRun._verify`), and its tests'. `mail-archive jobs` lists the jobs, `jobs resume ID` carries
one on and `jobs cancel ID` stops one for good. Hypothesis kills runs before and after each durable step against the fake
server (`tests/core/test_archive_delete_faults.py`): a few examples in the default run, 1,000
in CI's bench job.

**Safety invariants.** Tests enforce these; they are not left to convention.

1. **Archive & delete never removes mail without a verified vault copy.**
   - An archive & delete job, or any automatic removal, takes a message off the server only after
     a vault copy is verified in the same job: the sha256 of the fetched bytes must equal the
     sha256 re-read from disk after fsync. The writer keeps the file out of the system's cache
     (`F_NOCACHE` on macOS, `POSIX_FADV_DONTNEED` on Linux) and places it in `cur/` before it
     closes, so that re-read reaches the disk, not memory; disk images of APFS, HFS+, exFAT and
     FAT32 showed bytes changed behind the file system caught that way, and missed without it.
   - A plain delete (`#`, Bulk Delete, or discarding a draft) is the user's explicit choice and
     needs no vault copy. It moves the mail to Trash, or expunges it if the account opted in. It
     also records the mail in the deleted-mail bin, and its confirmation says the mail isn't in
     the vault ([D9](decisions.md#d9-safety-invariants)).
2. **Deletes are UID-scoped.** They use `UID MOVE` or `UID EXPUNGE` and are checked against the
   UIDVALIDITY under which the copy was verified. The app never sends a plain `EXPUNGE`. A server
   without MOVE or UIDPLUS can archive but not delete.
3. **"Only copy" requires a complete sweep.** Mail in the server's Trash still counts as on the
   server, and its row says "server copy in Trash". It becomes only copy when Trash is emptied
   or purged, or at once if the account expunges instead.
4. **A UIDVALIDITY change never renames or deletes vault files.**
5. **Vault files are only removed on request.** The app never deletes one except through an
   explicit "remove from vault" action, and that goes through `.bin/`.
6. **Every multi-message operation is journaled before it starts.** After a crash it resumes or
   rolls forward.
7. **Phase 1 cannot change the server.** Its IMAP adapter is read-only. A guard on the connection's
   send path refuses every command outside an allowlist before it reaches the socket, so `STORE`,
   `MOVE`, `EXPUNGE`, `APPEND`, `COPY`, a read-write `SELECT` and any `FETCH` that sets `\Seen`
   raise (`core/imap_guard.py`). A static check, `tests/core/test_no_unguarded_io.py`, fails on
   the usual ways code under `src/` could get around the guard: a network module used, or
   another program started, outside an allowlist of modules, each with its reason; an IMAP
   connection without the guard; a write to a socket; or a change to the guard. It is a
   tripwire, not a proof, and its docstring says what it can't see.

**Phase 2's writes (#9).** The TUI's `U`, `s`, `m`, `#` and `u`, and `\Seen` on open (D21), go
through `WritableSession`, a separate protocol with a separate factory
(`imap_adapter.connect_writable`, `Backends.open_writable_session`), so sync and archive, which
take an `ImapSession`, can't reach one: nothing automatic writes. Should one reach them anyway,
they refuse it at run time too, before they send or write anything (`imap.refuse_writable()`):
`sync_account()`, `link_by_bytes()` and `run_archive()` raise a `TypeError`, and a watcher whose
login returns one, its own or a borrowing sweep's, closes it unused, hands the sweep the error,
and ends (#234). A session counts as writable when it has any method `WritableSession` adds, even
through a wrapper that passes calls on. A writable session's connection has the same
wire guard with a second allowlist (`imap_guard.WRITE_COMMANDS`): a read-write `SELECT`,
`APPEND`, `UID STORE`, `UID MOVE`, `UID COPY` and `UID EXPUNGE`, and nothing else. A plain
`EXPUNGE`, `CLOSE`, which expunges a folder as it closes, and `STORE`, `COPY` or `MOVE` by
sequence number stay refused. So does a UID write whose set leaves the server to pick the UIDs
(#177): one that holds `*`, the folder's last UID, or is `$`, a search result the server saved
(RFC 5182), since `UID EXPUNGE 1:*` would be a plain `EXPUNGE`; and one whose set the guard
can't read. So invariant 2 holds at the wire rather than by convention; a `FETCH` is checked
the same way on either allowlist, so not even this session marks mail read as a side effect of
reading it. `tests/core/test_read_only_sessions.py` is the second half of
the check, a tripwire of its own (#178). The modules sync, archiving, the watchers and the
reader's foreground connection run in, and those that choose their sessions' openers
(`tui/live.py`, `tui/app.py`), never name the writable session or its factories, nor look up a
name they build at run time. Wherever under `src/` sync, archive or a watcher starts, `cli.py`
included, no argument reaches a write, nor does any hook it is handed, such as sync's
`flags_changed`. On the demo, the sessions the watchers and the foreground connection open are
checked by value too, and so are a real run's: its backends hand out `cli.open_session` as
`open_session`, whose session can't write, with the adapter's factories stood in for. Its
docstring says what it can't see. The writable connection's two
classes are in `tests/core/test_no_unguarded_io.py`'s policy, each with its reason.

`core/writes.py` holds the operations. A flag change writes the new flags to the header cache
at once, and renames the message's vault file through the one rename in `vault.py`
(`rename_for_flags`), which renames atomically and records the new name in `vault.db` in the
same step, never replacing a file and never touching the bytes (D2); a file that stands for
several copies keeps the flags of the folder it was first archived from, so a change on another
copy renames nothing. No write moves the folder's cached HIGHESTMODSEQ (#306): only a sync
does, from the `STATUS` that began its sweep of the folder, once it has read every change up to
it (§5.5). A write's `SELECT` can find the cache in step with the server, and another client
still change the folder before the write's `STORE`, under a smaller mod-sequence, even on a
message the write changes, whose one MODSEQ then covers both changes. Moved to the `STORE`'s,
as it was while the `SELECT` showed the cache in step (#176), the cached HIGHESTMODSEQ passed
that change: the next sync's `STATUS` matched it, and every later `CHANGEDSINCE` started after
it. Left alone, it has the next sync's `CHANGEDSINCE` read the write's own change back with any
other. A write's flags go into the cache as sync writes them, so that read changes no row,
counts no change and renames no vault file, and nothing the list shows moves. It costs that
sync an `EXAMINE` and a `CHANGEDSINCE` beside the folder's `STATUS`, with a row for each message
written since; a folder nothing has changed still costs one `STATUS` (D15).
A plain delete (`#`) moves the mail to the Trash folder SPECIAL-USE names, writes
it down in the deleted-mail bin (`vault.db`'s `deleted_mail`, vault migration 0009) with the
Trash UID from `COPYUID`, and puts a copy of the bytes in the vault bin when they were cached
but never archived; it touches no vault file, and its confirmation says when the vault has no
copy (invariant 1). The copies go in batches of at most 200 messages and 32 MiB
(`bin.put_copies`, #339), since one `bin.put_bytes` (#33) a message, every flush of it a full
one, held the vault's lock for about 70 ms a message on a Mac: a batch runs the bin's
recovery once, records its entries in one transaction and holds them in another, and makes two
full flushes, each copy, its record and every directory name made for it handed to the drive
before them by a plain `fsync()`. On macOS that is enough, as `F_FULLFSYNC` puts on the disk
whatever was handed to the drive before it (fcntl(2)); on Linux `fsync()` is itself the full
flush. Each copy still reads back whole, and is on the disk with its record, before its entry
is held; one that can't be kept is logged and costs no other its entry, and a crash at any
step leaves what the next bin operation's recovery settles.

**What a write may write down.** A tagged `OK` is never the answer: a `UID MOVE`, or a `UID
STORE`, naming a message that is no longer there is a tagged `OK` all the same, so the UIDs
asked for say nothing about what the write took. What a UID can be read in is a per-message
reply, and each write has one, owed by one capability: a move's `COPYUID`, owed by UIDPLUS, and
a flag change's MODSEQ, owed by CONDSTORE. A flag change reads the MODSEQ the `.SILENT` store's
untagged `FETCH` carries where the server sends one, as Dovecot does in CI and RFC 7162's
Example 14 (§3.1.4) shows; no RFC owes that `FETCH` (§3.1.3's MUST is `UNCHANGEDSINCE`'s, and
RFC 3501 §6.4.6 says `.SILENT` prevents it), so for the UIDs it doesn't name a `UID FETCH`
of `FLAGS` and `MODSEQ` follows, which every server answers for each message it holds (#203).
A Gmail label move does the same, with `X-GM-LABELS` in its fetch, since Gmail sends no such
`FETCH` (#311, below).
One rule in `writes._confirmed` reads both — some UIDs named is taken as complete, so a UID
missing from it didn't take; none named while the capability is advertised means the write
took nothing; none named without it means nothing was owed and nothing can be told.

For a move, a UID a `COPYUID` doesn't name therefore didn't move, and
neither did anything when a server that advertises UIDPLUS sends no `COPYUID` at all; either way
the write is refused and nothing — no cache row, no `deleted_mail` row, no vault bin entry — is
written for it. Without UIDPLUS no `COPYUID` was owed, so its absence says nothing: the move is
taken at the server's word, can't be undone, and the account is marked `dirty` so that nothing
reads as only copy until a complete sweep that began after the move (§5.5, #265); so is the
account after any move, a plain delete's included. What did move is written both ways round: the
row it had goes out of its folder's list, and a row for it goes into the folder it went to,
under the UID `COPYUID` gave. Both matter for state: every way `VAULT_ON_SERVER` looks for a
vault copy on the server needs a present row, so taking the old row out on its own would make
the copy read "only copy" while the mail sits in Trash, which invariant 3 forbids. On Gmail a
move out of Trash or Spam into a view writes its row in the view's own folder, which sync
doesn't sweep: no list of the view reads it, and the next sync drops it, keeping the account
dirty until its sweep has found the mail in All Mail. Until then it is the message's one
present row, so its vault copy reads as in your vault (#233). Without the row the `dirty` mark
the move set would keep the copy from reading as only copy, even past a sweep that read the
source folder's `STATUS` just before the move and completes after it, which leaves the mark for a
sweep that began after the move (§5.5, #265).

For a flag change under CONDSTORE (`writes._changed_since`), a UID the store's reply named with
a MODSEQ took, and its row takes the flags the list worked out. Of the rest, a UID the fetch
shows with the change made and a MODSEQ above the HIGHESTMODSEQ the write's own `SELECT`
reported changed since that `SELECT`, and is taken as this write's change; its row takes the
flags the fetch shows, which may hold another client's changes too. The MODSEQ says only that
something changed the message since the `SELECT`, not what: another client's change to any of
its flags, or on Gmail to its labels, raises it as well. So a store with nothing to change, as
when the list is out of date about that flag, counts as the write's own whenever anything
touched the message between the `SELECT` and the fetch: the same change made by another client
before the store, or any change before the fetch. The row and the vault file's name still take
the server's real flags, and nothing reads as only copy, but undo then takes away a flag the
message already had. Any other UID is refused, and neither the cache's flags nor the vault
file's name is written for it: one the fetch doesn't show is gone; one it shows unchanged since
the `SELECT` had the flags already and nothing has touched it since, a store with nothing to
change leaving the MODSEQ alone (RFC 7162 §3.1.11; the contract suite checks it against
Dovecot), and taken as the write's change its undo would take away a flag it had before; one it
shows without the change didn't keep it. In each of those the list is out of date, and the
refusal says to sync. A fetch that fails refuses the change too, saying it may be on the
server. A folder whose `SELECT` reports no HIGHESTMODSEQ (NOMODSEQ) leaves nothing to compare
with, so nothing is fetched there and a store whose reply names nothing is refused, as before
#203.
The fetched MODSEQs never go into the folder's cached HIGHESTMODSEQ, nor do the store's own
(above), so the next sync re-reads the write's own change, and never skips another client's.
Without CONDSTORE nothing is owed and nothing is fetched, so the server's word stands and a
stale row's flags can still be written and its file renamed.
Nothing else is at stake there: a flag change never clears `present`, so unlike a move it
cannot make a vault copy read as only copy, and no `dirty` mark is needed for it; the next
sync's flag sweep puts the row and the name right. The undo of a flag change is read the same
way, by its store's reply or a fetch after it: one that shows no change to the message, gone
or put back already by another client, is refused, and leaves the row and the file's name as
the change left them.

A Gmail label move (`m` between two label views, D2) is up to four stores on All Mail's UIDs:
`+X-GM-LABELS` of the target's label, `+FLAGS (\Flagged)` into Starred, `-X-GM-LABELS` of the
source's label and `-FLAGS` out of Starred. Each goes to every message. The first two count as
`m`'s change only on the messages whose rows lack the label, or the flag (#268, as the owner
amended it on 2026-12-11): on a message the target's list shows already, the store changes
nothing, and were its reply to name the message all the same, or nothing owed to tell, as
without CONDSTORE, or a fetch to stand in for the reply (below), undo would take away a label
the message had before `m`. So undo reverses them only where they count: such a message leaves
the view as asked, keeps the label, and its undo puts back only what came off. The store still
goes to it, since a row can be out of date: webmail may have taken the label off since the
last sync, or this app's own `m` out of Starred, whose flag only the next sync writes into the
row; with the source's store alone, the message would leave the view it was in for no other.
There it lands in the target's view, as its note says, and its undo leaves the target's label
or flag on. `writes._confirmed` reads each store's MODSEQs on their own (#176). A store with
nothing to change on a message draws no new mod-sequence for it (RFC 7162 §3.1.11; the contract
suite checks it against Dovecot), so each store names the messages it changed, where the server
names any; for the UIDs no store's reply named, as all of them on Gmail, a fetch follows (#311,
below):

| The UID's stores | Read as | Written down | Undo |
|---|---|---|---|
| every one sent for it named it | moved | its row's labels | reverses every store that counts for it |
| some did, some didn't | moved: the silent ones had nothing to change on it | its row's labels | reverses only those that named it and count for it |
| none did, under CONDSTORE, and a fetch after them shows each one's change made since the move's `SELECT` | moved | the labels the fetch shows | reverses every store that counts for it |
| none did, under CONDSTORE, and the fetch doesn't | gone, or labeled as the move would leave it already, or changed by another client since | nothing; a move none of whose messages moved is refused | has nothing for it |
| no CONDSTORE | the server's word | its row's labels | reverses every store that counts for it |

The row stays present, since the message never leaves All Mail, where it lives: it takes the
new labels, so it leaves one view's list and joins the other's at once, and its vault copy
keeps reading as the server's. Taking it out of the list instead, as #9 did, kept it out after
the next sweep too, which searches All Mail again only when mail arrives or leaves, and its
vault copy then read as only copy, which invariant 3 forbids. A flag, as Starred's, is left to
the next sync, which finds it as a change and renames the vault file to match (D2); a flag
change made first can't hide it, since no write moves the folder's cached HIGHESTMODSEQ. The
undo's own stores are read the same way, with a fetch after them read against the undo's own
`SELECT`: one that neither its stores nor its fetch show put back is refused, and the row stays
as the move left it; one its fetch shows put back takes the labels the fetch shows.

**How a label goes to Gmail (#232).** Google's IMAP extensions page has `X-GM-LABELS` as a
list of IMAP astrings, "encoded in UTF-7 as appropriate", and shows a label with a space
quoted in a `FETCH`. A store sends each label the same way (`imap_adapter`'s `_label()`): a
system label, such as `\Inbox`, as the atom it is; any other label is a name, as LIST gives a
label's folder, so it goes as `_wire_name()` spells a folder, as LIST spelled it where the
session has listed it, else in modified UTF-7, which `_labels()` decodes; then as it is when
that is an atom, else as a quoted string with `\` and `"` escaped. `NIL` and a name holding
`[` are quoted too, since a parser may read the atom `NIL` as nil, and a `[` as opening a
section, as IMAPClient's does. The line stays printable ASCII, so it needs no literal, and the
wire guard passes it. The writable session lists nothing, so its labels are encoded, as its
`SELECT` encodes a folder's name. A flag keeps an atom's rules (`imap.check_flag()`), while a
label may hold a space, a quote or a character outside ASCII: it is refused only when it can't
be sent at all (`imap.check_label()`), for an empty name, a control character, a line break or
an unpaired surrogate, by the adapter and the fake server alike. A move, and an undo, check
every value their stores will send before they send anything, even the `SELECT`, so such a
label refuses the whole of it, saying why; checked store by store, a move out of such a label
had added the target's label before the store taking its own away was refused, and the mail
was left in both views with nothing to undo. The header cache keeps labels decoded, as sync
writes them: only the wire spelling changes. How Gmail takes a `STORE` of a quoted label is
unobserved, since Google's page shows one only in a `FETCH`.

**From All Mail itself (#233).** A search's hit, a row of All Mail opened in the sidebar and a
conversation's message are listed under All Mail, the folder sync sweeps (D2), so they have no
view to leave. `m` from there to a label view is one store, `+X-GM-LABELS` of the view's label
or `+FLAGS (\Flagged)` into Starred, and takes nothing away, as Gmail's "Label as" does. No
`UID MOVE` or `UID COPY` ever takes mail out of All Mail to put it in a view, undo included:
where the rows are decides, whatever folder the caller says they were listed in, and an undo
whose put-back would be one is refused with nothing sent (`writes._into_a_view`; only a row in
a view's own folder, which a move out of Trash or Spam writes there and the next sync drops,
can lead to one). What Gmail does with such a move is unobserved, and were it to take the
mail out of All Mail as a delete, `m` or `u` would delete mail without `#`'s question or its
record in the deleted-mail bin (invariant 1). The store is read, and the row written down, as
the table says; the note says the mail was labeled, not moved, and undo takes that label away
and nothing else. A message whose row carries the label, or the flag, already, so that the
view's list shows it, gets no store: the store would change nothing on it, and were Gmail to
name it all the same, undo would take away a label it had before `m`. When that is every
message, `m` is refused before anything is sent. So is any label move to a folder that is
neither a place nor a view, as one only the vault has, which the picker lists too: it has no
label to add, and from a view the store taking the view's label away would go out alone.
Moves to Trash and Spam stay real moves, as `#` sends them, and so do moves out of them.

**What confirms a label move (#311).** Gmail sends no untagged `FETCH` for a `.SILENT` store
of labels or flags: on the owner's account (2026-12-11), `m` into a label and into Starred,
then `u`, each said the server changed nothing while Gmail's web view showed the change made.
So a label move, and its undo, no longer rest on that reply. For the UIDs no store's reply
named, a `UID FETCH` of `FLAGS`, `MODSEQ` and `X-GM-LABELS` follows (`writes._relabeled_since`),
read as a flag change's is: a UID it shows with every store sent for it made, the label or flag
each added there and the one each took away gone, and with a MODSEQ above the HIGHESTMODSEQ the
write's own `SELECT` reported, moved. Its row takes the labels the fetch shows, which may hold
another client's changes too, while a flag stays the next sync's; the fetched MODSEQs never go
into the folder's cached HIGHESTMODSEQ; and nothing touches `present`, so nothing reads as only
copy. Every store sent is checked, the target's on a message whose row showed its label
included, so the message must be in the target's view and out of the source's. Anything else is
refused, as the table's fourth row says: one the fetch doesn't show is gone; one it shows
unchanged since the `SELECT` had the labels already; one it shows without a store's change
didn't keep it, or another client changed it back, and the refusal says it changed since, but
not as moved; one whose labels can't be read is left out. A fetch that fails refuses the move,
saying it may be on the server. Where every UID is named, as by the fake server's stores, which
name what they change, nothing is fetched; nor is anything without CONDSTORE, or in a folder
whose `SELECT` reports no HIGHESTMODSEQ. Each fetch logs one INFO line of counts, as #203's do.

As with #203's fetch, the MODSEQ says only that something changed the message since the
`SELECT`: another client's change to its labels or flags raises it too. And the fetch can't say
which of the stores sent for a message changed it, so its undo reverses each of them that counts
for it (`writes._took`). That is right where the list is: the target's store counts only on a
message whose row lacks its label, or flag (#268), and the source's comes off a message the
source's list shows. Where the list is out of date, as when webmail gave the message the
target's label, or a star, since the last sync, or this app's own move into Starred did, whose
flag the row lacks until the next sync, the target's store changes nothing and counts all the
same, so `u` takes away a label, or a star, the message had before `m`; the row still takes the
server's labels, and nothing reads as only copy.

Undo keeps its steps in memory for the run: each one opens its folder read-write, checks the
UIDVALIDITY the write saw, and re-flags or moves the mail back by the UID the server gave it; a
move the server sent no `COPYUID` for can't be undone, and says so. An undo whose own move back
the server confirms no UID for — Trash emptied in webmail since the `#` — is refused too, so
the row, the `deleted_mail` record and the vault file stay as they were; one it does confirm
gives the row the new UID it came back under. One the server takes without naming a UID, as a
server that no longer offers UIDPLUS would, leaves the row out of the list for the next sync to
find, and marks the account `dirty` as the move did, since the message then has no present row
(§5.5, #265). #14's archive & delete reuses the same session and
the same `UID MOVE`, and keeps invariant 1 by taking a message off the server only after its
own job has verified the vault copy against the disk, and by skipping any message #124's record
says was removed from the vault.

**Where server copies go.** Each account has a `server_delete` setting, `"trash"` or `"expunge"`.
The default is `"trash"`, so the copy stays recoverable for as long as the provider keeps Trash.
`"expunge"` is for clearing quota. On Gmail, "delete" means moving to `[Gmail]/Trash`: removing a
message from a label folder only removes the label, so the mail stays in All Mail.

### 5.7 Concurrency

- **Separate IMAP connections per account.** IMAPClient is synchronous. A background connection
  handles sync and IDLE; a foreground connection handles opening messages. Opening mail
  never waits behind a sync, in line with MailVault's rule that a lagging click is a defect.
  An archive opens a read-only connection of its own for its job. A write (#9) opens a writable
  connection of its own for the job that makes it and logs out at its end, so the connections
  that read can't write, and the TUI runs one write job at a time, so two writes never race on
  one account: the read mark of a message opened while one runs is owed until it ends, then
  made (§6.1, #407). Its login goes through the same refused logins as the others', so not with a
  password the server refused (§5.5, step 9, #238), and doesn't wait under the vault's lock
  for another login's answer (#320). The
  background connection belongs to the account's watcher (`core/live.py`, §5.5 step 9), on a
  thread of its own rather than a Textual thread worker (#112): the workers share the event
  loop's pool, CPUs plus 4 threads, so a few watchers on a small machine would leave none for a
  sync, an archive or opening mail. A sweep borrows the connection, and the watcher ends its
  `IDLE` within a second to hand it over, so sync and IDLE never need a second one. The app's
  run waits for the watchers' threads as it ends: after `q`, as long as they take, so nothing
  they log comes after it, though a watcher whose login waits for another of its account's to
  be answered stops waiting at once, and sends none (#239); after a signal, or the terminal
  going away, 5 seconds at most, so a watcher held up by a keychain prompt doesn't keep the
  process (they are daemon threads, which its exit doesn't wait for). Every network call has a
  timeout (30 seconds), and an `IDLE` only
  waits a second at a time for a reply to begin, so a server that stops answering ends the
  session rather than hang it, and the app's exit closes a watcher's connection within the
  second. The connections' logins, a write's too, don't go to the server at once: one login per
  account is on its way at a time, and another waits for its answer on its own thread, so a
  wrong password goes once (§5.5, step 9, #156). That wait never holds the vault's lock:
  `vault_lock()` doesn't wait, so a command that finds the lock held is turned away as busy, and
  none is for a write or an archive waiting for another login's answer. Each asks before it
  takes the lock, an archive for each account in turn, and logs in under it without waiting,
  letting it go to wait for a login that set off since it asked (§5.5, step 9, #320).
  The read mark that opening a message sets (D21) isn't turned away so (#386). Its job asks the
  header cache first, before the lock or a login, and sends nothing, and logs in to nothing, for
  a message the cache has read, or no longer has. Turned away by the lock, it says nothing and
  ends, so that no write waits for it: `U`, `s`, `m`, `#` and `u` aren't turned away as one
  running. The app keeps it, its message shown read meanwhile: one for each message, by where
  its job found the message on the server, so that one opened from the message's other row, its
  vault row in the Vault scope or its server row in the others, takes the first one's place; 20
  at most, past which the oldest is dropped, as is one whose job couldn't read the header cache.
  It makes them again one at a time, the oldest first, once the vault is free: as a job of its
  own ends, such as a sync, whose step after its sweep holds the lock, or an archive, which
  holds it while it runs; or, while none runs, as it looks at the vault every 2 seconds, on a
  thread worker that takes the lock and lets it go at once, one look at a time, as a slow drive
  can hold one up. With none of its own jobs running, each waits a minute at most, for a lock
  another command holds, after which its message shows unread again, and the next opening, or
  `U`, marks it read. A mark is made only while it is wanted: while the header cache has its
  message unread, where the mark first found it (its account, folder, UIDVALIDITY and UID, so
  that a row's id that names another message by then changes nothing), and no write of the
  user's has touched the message since. `U` on a message whose mark waits, shown read, takes the
  mark back: its job sends nothing while the cache has the message unread, else takes `\Seen`
  away, as on any read message, another client having read it meanwhile. Shown unread, as after
  the list is read again, `U` marks it read, and its mark, made later, sends nothing. `u` takes
  back the newest mark that waits, before any change on the undo stack; `s`, `m` and `#` on a
  message drop its mark, as do `U` taking `\Seen` away and `s` on its other row, whose job tells
  the app where the message is before it stores the change, ahead of its end, which would make
  the mark. It waits for the lock for a message with no vault file too: an archive under the
  lock may be writing that message's file, named for the flags its own fetch read, and a store
  without the lock could land after that fetch, leaving the name without `S`, which the next
  sync, reading the write's own change back (#306), wouldn't put right (D2). A sync whose
  renames for flags find the lock held owes them, and whoever finds it free next makes them, on
  its own thread, the end of the TUI's job that held it included (§5.5, step 8a, #420).
- **The UI thread never touches the network or the disk.** Network and disk writes run in Textual
  thread workers, and the watchers' on their threads (above). The TUI's reads of SQLite run on a
  data thread of its own (`tui/data.py`, one thread worker with one connection), since an
  attached `vault.db`, in rollback-journal mode, can make a reader wait on a writer's commit; the
  UI thread only renders.
- **Garbage collection (#115).** A full collection walks every object the collector tracks, and
  its pause falls on the UI thread, in whatever callback is running. Once the TUI's panes are
  laid out, before any mail is read, the app collects the young generations, which hold the
  start's garbage, then freezes what is left (`gc.freeze()`): the modules, the stylesheet and
  the widgets, which live as long as it does, so that no later collection walks them; it
  unfreezes them as it ends. Nothing read from the mail is frozen, since it can become garbage
  that the collector would never free. What a full collection still walks is mostly the
  thread view's cards, Textual's own state for their widgets: about 2,400 objects each before
  #164, which made each card only the widgets its messages need (§6.1), so that with a long
  conversation open a collection walks about 9% fewer objects than it did.
  `tests/bench/test_gc_bench.py` times the full collections in CI's bench job, in a process of
  the app's own, and again with the app as before #115, in another, on the same runner. It
  bounds how long they take by a share of what the app as before #115 took, since a runner's
  speed and load move both alike, and what they walk, which no runner moves (#274): at most a
  stated count of objects at the start, with a long conversation open and once it is left, and
  at every moment at most a share of what the app as before #115 walks there. A lost freeze
  fails both on any runner, where a share of time can miss it. The counts move with the app,
  Python's releases and Textual's, so a change that walks more on purpose sets the count
  again. No bound sees a slowdown both runs share, such as a collector slower for each object:
  the reference the thread benches scale their bounds by (§6.1) is timed beside the
  collections, and what they read scaled by it is printed, but scaled by it the same walk
  still reads too differently across CI's kinds of runner and their load for a bound.
- **One sync per account at a time, across processes.** A `filelock` stops the TUI and the
  background service from colliding. The TUI notices writes from other processes by polling
  `PRAGMA data_version`.
- **Journal modes.** `vault.db` uses rollback-journal mode rather than WAL, so a vault on a network
  or external drive stays safe. `cache.db` is local and uses WAL.
- **Writes to `cache.db` alone lock it alone.** The data thread's writes, the UI state (#106)
  and the search index of each message the reader opens (#113), take `cache.db`'s write lock
  alone, never the attached `vault.db`'s, so an archive or `rebuild-index` writing `vault.db`
  holds up neither them nor the list's reads behind them. `index_vault()`'s batches lock
  `cache.db` alone too, and write each time 64K characters of body text add up, so an opened
  message's indexing waits on one for milliseconds, not seconds. A read of `vault.db` still
  waits while a writer holds its EXCLUSIVE lock: to commit, and from when what the writer has
  written outgrows its page cache, which an archive plan's batches of rows of a usual length
  don't (§5.6, #241).
  `tests/bench/test_locks_bench.py` times both in CI's bench job (#166): an opened message's
  lookup and indexing while an archive plan holds `vault.db`'s write lock, and how long each of
  a sync's write transactions holds `cache.db`'s.
- **The data thread never checkpoints `cache.db`'s log (#439).** SQLite has the commit that
  takes a WAL log past 1,000 pages checkpoint it: copy its pages into the database and flush
  both to the disk before the commit returns. On the data thread that was, now and then, an
  opened message's indexing, about one in sixty where nothing else writes, and whatever the UI
  handed the thread next waited for it: 2 to 15 ms on CI's runners, up to 590 ms on a slow
  disk. The data thread's
  connection turns the automatic checkpoint off (`connect(..., checkpoints=False)`), and a
  thread of its own checkpoints the log every 30 seconds, passively, on a connection of its
  own, which holds up neither the data thread's reads nor its writes. The other connections,
  such as a sync's, still checkpoint it as their commits fill it, and the last to close
  checkpoints what is left.
- **How long each write holds its lock (#241).** An archive plan holds `vault.db`'s write lock a
  transaction at a time: its first, which selects the mail and journals the first 5,000 items,
  0.32 to 0.40 s of a 50,000-message plan's 0.52 to 0.72 s on CI's runners, then each further
  5,000 items for 40 ms at most. That lock keeps other writers out, which the vault's lock does
  already, but not readers: they wait only while a batch commits, 1 to 6 ms on CI and tens of ms
  with a Mac's F_FULLFSYNC, so a lookup waited 8.4 ms at the longest on CI, where the plan in one
  transaction, outgrowing its page cache, kept one waiting 179 to 229 ms. A sync holds
  `cache.db`'s write lock for each batch of 500 new header rows, about 45 to 58 ms at the median
  and 110 to 145 at the longest on CI, and for each transaction of its threading, which threads
  500 rows at most (§5.5), 18 to 22 ms at the median and 96 at the longest, where a folder's
  threading in one transaction held it 1.4 to 1.7 s; so an opened message's indexing (#113)
  waits for one batch at the most. The lock bench bounds the lookup at the reader's bound on an
  open, 100 ms, the indexing at 100 ms too, and every batch of either at 500 ms. Its opener
  connects as the data thread does, leaving the checkpoints to another connection. Where the
  runner's disk is slow, the plan's commits take up to 400 ms, and the opens beside them wait as
  long, a lookup for the lock and an indexing's commit at the file system (#439): that time is
  the disk's, so the indexing is bounded but for any time a commit of the plan's was under way,
  and a lookup over its bound passes if most of it was, 57 to 99% of each on a slow disk, where
  a transaction holding the lock outside its commit, as before #241, keeps one waiting while
  none is, 1 to 28% of it inside one.

## 6. TUI design

### 6.1 Main screen

```text
┌─ mail-archive ────────┬─ Inbox · Personal ────────────────────────┬─ Acme 4.2 — faster sync, new themes ───┐
│ c Compose             │ 812 emails · in your vault 790/812        │ ☁ On the server · not in your vault    │
│   Scheduled           │ ███████████████████████████████████▁      │   e archive   D archive & delete       │
│ ▾ Views               │ Unread  Senders  Threads  [List] Explorer │ Acme Updates <news@acme.example>       │
│   Needs reply         │ ───────────────────────────────────────── │ Sep 24, 2026 11:12 · to me             │
│   Starred             │▶☁  Acme Updates               11:12 AM    │ ✓ SPF  ✓ DKIM  ✓ DMARC                 │
│   Attachments         │    Acme 4.2 — faster sync, new themes     │ r reply a all f fwd # del m move       │
│ ▾ Accounts            │ ▣  Dana Ortiz                 10:48 AM    │ ────────────────────────────────────── │
│   All Inboxes      13 │    Venue confirmed for Friday 06:00       │ ACME · Release notes · 4.2             │
│   Insights            │ ▣• Northwind Billing ★       Yesterday    │                                        │
│ ● Personal         11 │    Invoice NW-2026-0413 — paid       @    │ Sync is now incremental, so a quiet    │
│ ● Work              2 │ ⊘  City Library              Yesterday    │ mailbox costs one round trip. Themes   │
│ ▾ Folders             │    Your hold is ready for pickup          │ are editable token by token.           │
│  [All] Server  Vault  │ ▣  Sam Lee, Priya Nair (5) ▸   Tuesday    │                                        │
│   INBOX            11 │    Q3 report — final numbers              │ ▸ 12 quoted lines                      │
│   Archive             │ ☁  Parcel Co  ⚑tracker         Tuesday    │                                        │
│   Receipts          2 │    Your delivery is on its way            │ [1] Read the full notes                │
│   Sent                │                                           │     → https://acme.example/notes/4.2   │
│   Trash               │                                           │                                        │
├───────────────────────┴───────────────────────────────────────────┴────────────────────────────────────────┤
│ ☁ server only  ▣ in vault  ⊘ only copy  • on backup  ⟳ Archiving INBOX 53% (128/240)  ? keys               │
└────────────────────────────────────────────────────────────────────────────────────────────────────────────┘
```

- **Narrow terminals.** Below 100 columns the reader replaces the list (`Enter` opens a
  message, `Esc` goes back), and the sidebar collapses to a toggle (`\`), which hides and shows
  it at any width.
- **The message list is virtual.** It renders only visible rows through Textual's Line API, fed by
  keyset-paged SQLite queries, so memory stays flat at 100,000 rows.
  - `core/listing.py` reads a folder newest first by INTERNALDATE (D18), server rows before vault
    rows of the same date, undated rows last. A page after or before one the list has is a keyset
    query: each side walks an index by date and stops at a page, and the vault side reads no row
    older than the server side's last. The vault side's index is vault migration 0004. Only a
    jump, as when the scroll bar is dragged, reads by offset.
  - The list keeps at most 8 pages of 50 rows, and asks for the rest as they come into view. The
    reads run on the TUI's data thread (`tui/data.py`), one connection to `cache.db` with
    `vault.db` attached, so the UI thread never waits on the disk (§5.7).
  - **Conversations (#10).** A folder lists each conversation once, at its newest row there in
    the scope: a row with a newer one of its thread in the folder is left out, which an index of
    a folder's present rows by thread finds in one lookup. In the All scope, a conversation with
    mail on the server in the folder shows at its newest such row; one whose mail there is only
    in the vault, at its newest vault copy. The row says who wrote the conversation and how many
    messages it holds, `(5) ▸`: its present server rows, a message once, and its vault copies
    the server has none of, from every folder, whatever the scope. A message is there as the
    folder's own copy of it where it has one: its row there, or of its vault copies, the one
    archived from there, as for a message a vault from before #90 holds from two folders
    (#224); else its first. `→` and a click on `▸` show those messages below the row, one
    conversation at a time, the rows above not moving; `←` hides them. A refresh reads them
    again with the rows, the cursor staying on the message it was on, or on the conversation's
    row, told by its thread: where the row now is, though a new message has made another one
    its newest, and the reader on its thread view (#359). Selecting the row, or `e` on it,
    takes every message of it; a search's row, its hits alone (below, #289).
- **The scope switch** (`z`, under the folders) picks a folder's rows: **All**, every message once,
  the server's rows and the vault copies the server has no present copy of; **Server**, what the
  server has, server only or in your vault; **Vault**, the folder's own vault copies, in your vault
  or only copy, by where they were archived from.
  - The TUI opens in the scope it was left in (#91), kept in `cache.db`'s `ui_state` table
    (`core/ui_state.py`, D19), one text value per key, where D19's other entries go too. The
    data thread reads it as the TUI starts, before the first folder opens, and writes each
    pick, but one a later pick replaced before its turn; a pick made while the start reads
    stands.
  - Losing it is harmless: with none kept, one the app doesn't know, a new `cache.db`, or one
    it can't read, the TUI opens in All and says nothing; a failed write is only logged. A
    demo run keeps it in the demo's own `cache.db` (D12).
- **Gmail's folders** that sync doesn't sweep are views of All Mail (D2): INBOX of the `\Inbox`
  label, Sent, Drafts and Important of theirs, Starred of `\Flagged`, and each label folder of its
  label, on the server side and in the vault copies' recorded labels.
- **Retired accounts** (D7, #92) come after the config file's, each marked retired, with the
  folders the vault holds its mail from (`retired_folders()` in `core/listing.py`); an id the
  file lists again is listed once, as the file's. Nothing reads a retired account's server: its
  folders have no server side, so All lists every copy, as Vault does, and Server lists none;
  its mail opens from the vault, and nothing logs in to its server, syncs it, watches it or
  archives it. Its copies' states are worked out as any account's, from what the header cache
  last saw of its server, which retiring it leaves as it was: in your vault where its last sync
  found the message, only copy where its last complete sweep found it nowhere, and in your
  vault with "server copy unknown" where the cache can't tell, as with a new `cache.db`. A
  folder's header counts its copies, all in the vault, as of the account's last complete sweep,
  which nothing brings up to date.
  - **Its search hits and conversations come from those copies alone** (#116). A search finds
    each of them once, in the state its folder shows, and none of its header cache rows, so
    its mail that was never archived, which nothing can open, doesn't show: `search()` takes
    the retired ids, since `core` never reads the config file, and the caller gives them (the
    TUI from the sidebar's accounts, `mail-archive search` from `vault.db` less the file's),
    with the address each one's record holds among my addresses (#223, Search below).
    Its folders list each conversation once, as any account's do, and the row's count, its
    messages and the thread view take only its copies: of a message's copies, the one archived
    from the folder, where it has one (#224). A copy's thread is still its server copies'
    (`VAULT_THREAD`, §5.5), so an existing `cache.db` threads them as it always did; with a new
    one, which holds no row of its mail, they are threaded by their own files (#103) without
    waiting for a complete sweep, since none will ever come, and the first row its threads
    belong to is written then: by the TUI's indexing, by `mail-archive search`'s (#158), and
    when its threads are all worked out again (`rethread()`, #224), which keeps them. An id
    the config file lists again searches and threads as any other account's, and once a sync
    writes rows of its mail, those rows take the copies' place.
- **All Inboxes** (#12, `g a`), above the accounts in the sidebar with their INBOXes' unread
  mail added up, lists every account's INBOX as one (`Unified` in `core/listing.py`): each
  folder's sides are read as on their own and merged in the list's order, keyset pages,
  offsets and conversations included, so it is a query across the accounts, never a copy, and
  a page costs about one of each INBOX. A retired account's INBOX is in it as its own folder
  lists it: its conversations once each, from its vault copies alone (D7). Each row keeps its
  own state and says
  its account (`Row.account`), which marks it under its state glyph in the account's color
  from the config (a retired account's, muted); a search's and a view's rows are marked the
  same way. Its header adds the INBOXes' counts up, as stale as the stalest. In it, `g i`,
  `g s` and `g d` go to the cursor's row's account, and `e` in the sidebar archives each
  INBOX that can be.
- **Where it was left** (#12, #132, #225, D19). A folder the user opens is kept as its
  account's last, `last_folder:<account id>` in `ui_state`, with the account as
  `last_account`, on the data thread, as the scope is. All Inboxes, or a view, is kept as
  `left_in` the same way: a view by its id alone, so that a rename leaves nothing stale, with
  All Inboxes after it when it was opened over them (`view:<id> over all_inboxes`), as a
  folder the user opens is kept already. A folder opened after either takes it away. `Esc`
  from a view gives back what is under it, which is then where the TUI is left: the folder, or
  All Inboxes; `v` shows the view itself in Explorer (#163, §6.3), where it is still left, and
  `Esc` there gives back the same. With nothing under a view or a search, as before a sync lists a
  folder, `Esc` shows the list as it is when the TUI opens with no folder, or the first folder
  once a sync has listed one. The TUI opens in All Inboxes, or runs the view as the sidebar's
  cursor does, its search on the data thread while the screen paints (D15), with what it was
  opened over under it for `Esc`, All Inboxes or else the last folder; else in that account's
  last folder, else the first INBOX. A view deleted since, or a `left_in` that can't be read,
  opens the last folder, saying nothing; a view changed since opens as it is now, and one whose
  query this release can't read says so, as in the sidebar, and opens the last folder. The
  cursor on an account's own row in the sidebar opens the account's last folder, else its
  INBOX, and stays on the row, where a refresh leaves it. What the TUI opens on its own isn't
  kept.
- **Saved views** (#12, `core/views.py`) are named queries, vault data kept in `vault.db`
  (vault migration 0006) so that they travel with the vault; a new `vault.db`, and the
  stand-in before there is one, start with Needs reply (`is:needs-reply after:30d`), Starred
  (`is:starred`) and Attachments (`has:attachment`). The sidebar lists them under Views, above
  All Inboxes, and the cursor on one runs it as a search does, under its name, until `Esc`
  gives the folder back; each refresh runs it again, as after a sync. `N` saves a new one,
  from the search shown; `E` edits or deletes the one shown or under the sidebar's cursor. The
  form writes on a thread worker through `vault.db`'s own connection, making the vault if
  there is none, as the first archive would; the data thread only reads them. A name can't
  hold a format character (Unicode's Cf), as most don't show, such as a left-to-right mark
  (U+200E) or a zero-width space (U+200B); the form names one it refuses by its code point.
  The zero-width non-joiner and joiner (U+200C, U+200D) are the exception, as Persian spells
  with the one and the other makes several emoji one, such as a family (#217). A name is
  unique ignoring letter case in any script, whether an accent is composed or decomposed
  (#135), and those two joiners (#217): SQLite's `NOCASE` folds ASCII alone, so vault
  migration 0010 drops 0006's index on names, and `core/views.py` compares the name with every
  other view's, without the joiners, casefolded and normalized, in the transaction that saves
  it. A view keeps the name it has, though it clashes with another's or holds a format
  character, as an earlier release could save it; only a new name is refused for either.
- **The list's header** says "as of" when states may be stale: the folder's last sync failed, is
  running or never finished, or its account doesn't read as completely swept.
- **Actions run as jobs** (`tui/work.py`): `e` archives and `ctrl+r` sweeps every account, each
  on a thread worker, through the read-only session, with progress and the cancel key
  (`ctrl+x`) in the status bar and notifications for what it did or why it couldn't. A
  cancelled archive job stays cancelled; `e` again journals the rest in a new job. Stopping
  an archive stops its indexing for search too, after the batch in hand, and the next search
  indexes what was left. After a complete sweep, the TUI's sync marks renumbered folders,
  links archived mail by its bytes, then records what left the server, as the sync command
  does (§5.5). #9's writes and #13's live updates are jobs too. As each job's body ends, on
  its thread, it makes the renames of vault files that a busy vault left owed, if the vault is
  free then (§5.5, step 8a, #420).
- **Settings** (`,`) show the config file, the vault and the app data, and the accounts. The
  add-account screen has the presets and `account add`'s fields and defaults; its connection
  test, through the read-only session, logs in with the password typed and saves nothing. The
  add checks the id against the file as it is and the vault's retired ids (D7), then keeps the
  password in the keychain, or nowhere for a `password_cmd`, and adds the account through
  config.py as `account add` does. Both are jobs. So is Look up (#34), beside the address,
  under which the form names what it asks: the Mozilla ISPDB, `autoconfig.<domain>` and DNS
  (D16). Only its press asks anything, and the form names each service as it is asked; what it
  finds goes into the server fields through the screen's `fill()`, choosing the provider when
  the server is a preset's, for the user to check before adding. `account add` offers the same
  in a terminal, for a custom provider, as the server's prompts' defaults. A demo run, whose
  backends have no look-ups, offers neither.
- **Search** (`/`) opens a box above the list; the query runs on the data thread over every
  account, and the newest 400 hits fill the list in place of the folder until `Esc`, gathered
  into conversations as `mail-archive search` prints them (§5.4, #289), and so do a view's.
  The header says how many messages match, and how many conversations hold them. A
  conversation's row stands for its hits alone: it says how many of its messages match,
  `(2 of 5) ▸`; `x`, `e` and `R` take those alone; `→` shows every message of it, those that
  don't match muted, which `x` and `e` refuse, saying why; the thread view opens at its newest
  hit, each hit's card saying `matches`, and the reader's header how many do. A message of it
  that isn't a hit has its account from its own row (`_row_account()`), so the keys that act
  on the reader's message work on it as in a folder; its banner has no `e` hint. Run again, as
  after a sync, the search reads the expanded conversation's messages with its rows, and the
  cursor stays on its row or message as in a folder (#359); and it keeps listed what the
  cursor's row stands for, though it no longer matches, as once the read mark has made the
  message the reader shows read (#404, the reader below).
  Its "me", in `from:me`, `to:me` and `is:needs-reply`, is the config's account addresses
  (`Config.addresses`, where #18 adds identities'), with each retired account's own address
  that `vault.db` recorded as `account remove` retired it (vault migration 0013, #223): the
  caller gives them, from the records it reads for the retired ids (`Config.me()`), as core
  never reads the config file, so an id the file lists again is the file's account. One retired
  before 0013 has no address, and its mail is mine only where a listed address is on it. A time
  ago such as `after:30d` counts back from the app's clock, in the local time zone (D18).
- **Indexing at the start (#94).** Once the first folder is open, the TUI indexes the vault
  files not indexed yet, HTML parts' text included, as `mail-archive search` does before it
  searches (`index_vault()`, §5.4): a job on a thread worker of its own, not the data thread's,
  so the list answers while it runs, and the first folder shows before it is done. A vault copy
  takes its sender and subject from its indexed body when the header cache has no row for it,
  as after `rebuild-index`, whose folders have no names until a sync confirms them, or with a
  new `cache.db`, a retired account's copies too (#92); each batch shows at the next refresh.
  Once it is done it threads the copies it read into their conversations (#103), a retired
  account's without waiting for a sweep (#116), and on Gmail a copy by the `X-GM-THRID`
  `vault.db` records for it (#157), which a body indexed before `vault.db` had it takes without
  its file being read again.
  It reads vault files only, connects to no server, and rewrites no vault file (D2, D9). A start
  with nothing to index reads no vault file, and reads nothing on the screen again (D15). A file
  that can't be read is passed over and logged by its path, one notification says how many, and
  the next start tries again. `ctrl+x` stops it after the batch in hand, as it does an archive's
  indexing, and the next search indexes the rest; `q` and a hangup (#93) stop it the same way,
  so the run ends at once, and the next start does the rest. One that fails, as when the vault
  can't be opened or a lock it waits for is held past `BUSY_TIMEOUT` (§5.7), doesn't count as run
  (#131): the next search or view starts it again, and so does the end of any other job that
  wasn't stopped, such as the periodic sync's, but never its own end, so a failure that lasts
  makes no loop. The job's body tells the app through `IndexFailed`, not a note, and the app
  says a failure once, until a try fails another way or one runs to its end.
- **Refresh.** Every 2 seconds the data thread compares both databases' `PRAGMA data_version`
  with the last look; when another connection has committed, as another process's sync or one
  of the TUI's own jobs, the sidebar's counts, the folder's header and the rows in view are
  read again, the cursor staying on its message, and a search runs again. The conversation the
  reader shows is read again too, since the list shows it at its newest message and so its row
  says nothing about the others (#165). That read starts the opening of its messages again, as
  does an open again of what a refusal kept (#155), or a row of it that the list announces
  afresh, as after the read mark's write; the opening cut short leaves the read of the message
  in hand under way, and the new one takes what it gives, so each message is fetched and opened
  once (#270). An indexing job's end reads again at once, but only if a database changed.
- **Links are numbered** `[1]`, `[2]`, and so on. Opening one always shows the full URL and asks
  for confirmation. Phase 5 adds the warning when the link's text and target disagree.
- **The reader** (`core/mime.py`, `core/opening.py`, #8) opens archived mail from its vault file,
  offline too, and other mail through the account's foreground session, which keeps it in
  `bodies/`. It shows the plain text, or the HTML part through inscriptis when there is none or
  `prefer_html` is set, with links numbered by our own pass over the HTML, since inscriptis drops
  their targets. Quotes, with their "On … wrote:" line, and the signature fold. Only http and
  https links open, as the confirmation shows them: in ASCII, the host in punycode. An attachment
  is saved only where the user confirms, to a new file, under a plain file name. Opening a message
  indexes its HTML text for search. It never marked mail read in Phase 1; from Phase 2 it marks
  it read on the server (D21, #9), unless `mark_read_on_open = false`, once each time the reader
  comes to the message unread: as the cursor moves to its row, a search's or a view's hit opens,
  or a message the reader couldn't open opens again by itself (#155, #266). The list's own read
  of the row again, after `U`, `s`, `u`, a sync or another client's change, shows the message
  again but doesn't mark it again, so `U` on the message shown sticks, even before it has
  opened, and `u` after a read mark leaves the message unread (#318). No read mark sets off
  another (#404). A search's or a view's rows can depend on `\Seen`, as `is:unread`'s and
  `-is:read`'s do: run again as a read mark's job ends, the search no longer finds the message
  the reader shows, so before #404 the next hit slid under the cursor, the reader came to it and
  marked it read, and so on down the list, with no key pressed. So a search run again keeps
  listed what the cursor's row stands for, as it was, while it is there, though the search no
  longer finds it (`listing.found()`'s `kept`), until the cursor leaves it or the user runs the
  search or the view again, as other mail clients keep an opened message in an unread search.
  A message kept on a row of its own reads as not matching (`Row.matches`), drawn muted, so that
  `x` and `e` refuse it, saying why, as they refuse a message of a search's conversation that
  doesn't match (#289); the header counts what the search finds, which it isn't; `Esc` closes
  the search, as ever, and a new search, or the view opened again, lists what it finds alone. A
  conversation's row keeps the hits it stood for, so its thread view keeps its current message,
  rather than open afresh at the next unread hit (`show_conversation()`'s rule), and `x` and `e`
  take them all, each where `Found.kept_places` says it is, as the reader's folder does. A reply
  that comes in meanwhile changes neither: a message alone on the cursor's row stays a row of its
  own (`found()`'s `alone`), the reply on another, and the cursor finds a conversation's row by
  its thread, which the reply may have made another hit's and moved; announced as the same row
  read again (`Highlighted.again`), it keeps its thread view's current message whatever hits it
  stands for now. A view's list
  in Explorer keeps the cursor's message the same way (`Matching.kept`). Should the cursor move
  while the search runs again, it runs once more, for the row it is on then. A message that left
  the list's mail, as after `#`, `m` or a sync that finds it gone, isn't kept: the row that takes
  its place is come to, with its one read mark, which, kept in turn, sets off no other. In a
  folder, a read again that can't put the cursor back on its row, though the folder still holds
  its message (`listing.holds()`), as when a new message takes the expanded conversation's row off
  the pages read (#382), or makes another of a collapsed conversation's messages the one its row
  shows, leaves the cursor on another row, as before; that row slid there
  (`MessageList.Highlighted.slid`), so the reader shows it but doesn't come to it, and it isn't
  marked read, nor a conversation's message, until the user comes to a row. A read mark that finds
  the vault's lock held waits, one for each message, and is sent once the vault is free, while
  it is still wanted (§5.7, #386). One that a write already running keeps from starting, as the
  TUI runs one write at a time, is owed, the list showing its message read, and is made once
  that write has ended, as a mark the vault turned away is made late, while it is still wanted:
  the reader still shows the message, `U` hasn't taken it back, and its job finds the message
  unread in the header cache, where it first was (#407). One is owed at a time, the reader's
  message's, so holding `j` piles up nothing; one for a message the reader has left is dropped,
  the list showing it unread again. `U` on the message, shown read, takes it back, so isn't
  turned away as a change running already: it drops the owed mark, the opening's still owed and
  one waiting from the same row, and its own job starts once the write running ends, as another
  read mark of the message may be pending, its job running or waiting from its other row, which
  the UI thread can't tell without a read. That job reads the header cache: unread still, it
  sends nothing and says so; read, as another mark of the message got there first, it takes
  `\Seen` away; either way it posts `ReadMarkUnwanted`, so no mark of the message that waits for
  the vault, from either row, follows `U`. `s` doesn't make it unwanted, as it sets no
  `\Seen`, so `s` pressed as an unread message opens leaves it starred and read; a mark that
  waits for the vault, which `s` on its message drops, is #386's, and an owed mark that, made, finds
  the vault held becomes one. Made after the user's change to its message that kept it from
  starting, as that `s`, it goes on the undo stack under the change's step
  (`UndoStack.push(beneath=)`), so `u` right after takes the star back, then the mark; after a
  change to another message, on top, as a mark made late for the vault goes. A `u` that changes
  the message's `\Seen`, as the write running, leaves none owed. An opening such a read cuts short
  before its read mark leaves the mark to the next; so does a conversation's, cut short after its
  current message shows, as while that is indexed. While the account's login is refused, or the
  last read of its password failed (#407), no read mark starts
  (§5.5, step 9), its foreground session logs in to nothing, and the reader says so, and which
  key tries again; once a login of the account works, what it showed as refused opens again by
  itself (§5.5, step 9, #125, #155). So does what it couldn't open as the password couldn't be
  had, once a login of the account works or `ctrl+r`'s sync ends, unless the last read of the
  password failed (#266). Of such a message, it says why, in the read's words, then which key
  reads the password again (#272).
- **The thread view** (`widgets/thread.py`, #10) is the reader on a conversation's row: every
  message the row counts, oldest first or newest first (`thread_order`), each a card with its
  state, sender, date and folder, then its body, folded as one message's is, filled in as the
  app opens each, the current one first, then those nearest it. The message the row stands for
  is current, marked `▶`, and the view scrolls to it: of a search's row, its newest hit, each
  hit's card ending in `matches` (#289); `j` and `k` in the reader make the next or the one
  before current, and past the last `j` moves the list on; `Home` and `End` make the first or
  the last current (#281). The banner, the links, attachments and source keys, and the folds
  keys act on the current message. A change above what is in view, a body arriving or folds
  opening, keeps that text where it is on the screen, measured in the pane's own layout, which
  scrolling doesn't move. The chat view (#22) shows the same rows and bodies.
  - **Cards near the view (#114).** Only the messages near what is in view have cards: at
    first, 21 around the current one, 10 on either side where there are as many, and 5 more
    at a time where what is in view comes within a screen of either end of them, the text in
    view staying where it is. A line above the cards and one below say how many messages
    have none. Past 21 cards, those more than two screens out of view are hidden, and kept
    for the messages to come. Each body that arrives is laid out with the cards shown, not
    with every card of the conversation, so opening one costs about the same for each
    message, however long it is. `j` and `k` reach every message, showing a card for one
    that has none; scrolled home, the view shows cards from the first message on.
  - **A card's widgets (#164).** A card holds only the widgets its messages need: its line,
    with what it says of its message drawn below it in the same widget (that it is opening,
    why it can't be opened, or what of its body isn't shown), and its body, a widget for each
    run of text and one for each fold. The next message's body takes them by kind, wherever
    each of its runs of text and folds comes, so that a reply quoted above its text after one
    quoted below makes and removes none: a body makes only the widgets of a kind it has more of
    than the last, and removes only those of a kind it has fewer of (#315). The widget for its
    links, or for its attachments, is made once a message of its has some, as the body
    arrives, and then kept, hidden while its message has none, as the body keeps its widgets,
    so that moving between conversations leaves no widgets for the garbage collector. A plain
    reply's card is 5 widgets, not 8.
  - **Steps (#133).** A `j` or `k` step draws the two cards' marks again without laying
    anything out, and the banner only when it changes, and scrolls in the frame that draws
    them; the cards that scrolling there would show or hide are shown and hidden in that
    frame too, so a step lays the cards out once at most. A `k` step's card is out of view,
    above the current card at the top of the view, and Textual finds a widget out of view
    only by laying the whole screen out again: so a card's line is drawn again in the rows it
    was last laid out in, and the card a `k` step goes to is found from the card below it, by
    the rows it took when last laid out (#222). A `j` step's card, out of view below a current
    card taller than the view, is found from the card above it, by the rows that card took
    (#287). The first window is as many cards as the view shows at most, so that stepping from
    near an end, as from the newest message, reuses cards rather than shows more: a card shown
    from hidden costs more than one reused. The first time the view shows a long conversation,
    it makes as many cards as stepping through one shows at once, the rest hidden, since a card
    made in a step takes frames of its own to lay out.
    `tests/bench/test_thread_bench.py` times each step through 300 messages in the UI
    thread's time, all that it sets off counted, three times through, and bounds every step
    at 40 ms by its middle time over the three passes, and the median step at 7.5 ms, on a
    runner as fast as CI's typical one. A spike of the runner's own can make any one step
    slow, but on one pass, where a slowness the app makes comes every pass: a bound on the
    second slowest step of one pass failed one bench job of 232 that two such spikes took
    past it (#273, #439). By its middle time the slowest step is the app's own, 29 to 33 ms,
    where a busy wait of 60 ms at two steps of each pass reads 63 to 71 ms and a regression
    that doubles every callback's time 60 to 66 (#439's probes). On another runner both
    bounds are scaled by how long a fixed reference takes there, timed after each step: Textual
    laying out a made message's text, with none of the app's code in it (#202). A loaded
    runner slows the reference as it slows the steps; a regression in the app slows the steps
    far more than the reference, which it moves only through what the steps leave the thread
    to run on: #214's probes, which laid out every card on each step or doubled every
    callback's time, raised it by up to 13%, and #273's by up to 5%, while each still failed
    a bound. A release of Textual or Rich can move the reference too, so a bench run with
    releases other than those it was timed with says so beside it (#273). A step that lays out
    every card moves the median, if not the slowest. A card's folds stay as the user left them
    while its conversation shows, through the card being hidden and shown again; opened
    afresh, the conversation has them all closed.
  - **Scroll bar (#134).** For a conversation of more than 21 messages, the reader's scroll
    bar stands for all of them, not for the cards shown (`ConversationBar`, in Textual's bar's
    place): its thumb's size is the share of the messages in view, a row at least, and its
    place is where they are among them, as the cards in view say each time it is drawn: as the
    view scrolls, as what the pane holds grows or shrinks, and as the cards shown or the
    messages change, which can leave both as they were. Dragging the thumb, or clicking the
    bar, which puts the thumb's middle there, takes the view to the message at that place, as
    far into its card as the place says, in one move: where the cards shown are those the view
    there would show, it scrolls there; else it shows the 21 around the message, as at first,
    rather than 5 more at a time, and keeps as they are the cards of the messages those share
    with the cards shown. A drag that reaches the bar's first or last row from another row goes
    to that end. The view goes once a frame at most, to the last place asked for, and isn't
    held there, so a read of the mail keeps what is in view: while the view is still to be put
    in place, what is in view is the text it is to put back, or, where that text isn't laid
    out, as a widget its card has just hidden, the first card in view (#222).
    `Home` and `End` in the reader go to the first message's card and the last's in one move,
    as dragging the thumb to the bar's top or bottom does (#222), and make that message
    current, as a step to it would (#281). Like a drag, and unlike a step, they hold nothing
    there: `Home` goes to the top of the pane, above the first card, and `End` to the end of
    the last, so a hold, which keeps a card's top at the top of the view, would move the view
    at the next read of the mail; the message is in view at either end, and a read of the mail
    keeps what is in view. A step pressed before such a move is made, theirs or a drag's,
    replaces it. The mouse wheel and the other keys scroll as before, and a conversation of 21 at
    most, which has a card for each message, has Textual's own bar, and `Home` and `End` scroll
    as Textual's do, making the message current all the same; where the conversation fits in
    the view, they keep the key rather than leave it to the list, as Textual's would. Textual
    draws the frame that lays out changed cards before the view can be put in place, after it:
    so a move of the thumb, a step that changes the cards shown, or a scroll that shows or hides
    cards above the text in view, also scrolls at once to where the card or the text will be,
    each card taken to be as tall as its message's card was, or as the cards on average.
    The bench times each move of the thumb dragged through the 300 messages the same way,
    three times to the bar's top and back, a move being a row and the way it is reached, and
    bounds every move at 50 ms by its middle time over the three passes, #29's bound on one
    callback, and the median at 29 ms (#273, #439): a move past the cards shown that laid out
    all 21 cards afresh, as each did before the cards it shares were kept, takes the median
    past 33 ms. A bound on the second slowest move failed two bench jobs of 232 on spikes of
    the runner's, each on a row of its own; by its middle time the slowest move is the app's
    own, up to row 1, 29 to 33 ms, where a busy wait of 60 ms at two moves of each pass reads
    77 to 88 ms and doubled callbacks 59 to 65 (#439's probes).
- **Progress appears in the status bar, never as a modal.** Toasts use Textual's `notify`.

### 6.2 Keys

MailVault's defaults are kept wherever a terminal can deliver them. All keys can be rebound under
`[keys]` in `config.toml`, and every action is also in the command palette (`ctrl+p`).

| Action | MailVault | TUI | Phase |
|---|---|---|---|
| Next / previous message | `j` / `k` | `j` / `k`, `↓` / `↑` | 1 |
| Go to Inbox / Sent / Drafts | `g i` / `g s` / `g d` | same; the pending `g` shows in the footer | 1 |
| Archive (save to vault) | `e` | `e` | 1 |
| Select / deselect | `x` | `x`, `space` | 1 |
| Search | `/` | `/` | 1 |
| Help | `?` | `?` | 1 |
| Clear selection / close | `Esc` | `Esc` | 1 |
| Settings | `Cmd+,` | `,` (terminals don't send Cmd) | 1 |
| Star / delete / move | `s` / `#` / `m` | same; `#` asks first, `m` picks the folder from a list | 2 |
| Show / hide a conversation's messages | click | `→` / `←`, a click on `▸` | 2 |
| Mark read / unread | none listed | `U` | 2 |
| Undo | `Cmd+Z` | `u`, the session's writes, newest first | 2 |
| Reply / reply all / forward / compose | `r` / `a` / `f` / `c` | same | 4 |
| Snooze, privacy mode | `b`, `Cmd+Shift+P` | none (out of scope) | none |
| *TUI additions:* archive & delete | menu | `D`, then the review screen | 3 |
| *TUI addition:* remove from vault, to the vault bin: the message, the list's selection, or a conversation's every message (a search's, its hits) | none listed | `R`, then one question for all of them, two for the last copy | 2 |
| *TUI addition:* the vault bin: put an entry back, purge | none listed | `g b`; `Enter`, `p` and `P` there, each with one question | 2 |
| Export: the message, the list's selection, or the sidebar's folder or view, as MBOX or `.eml` | menu | `X`, then a dialog for the format and the path | 3 |
| Bulk operations | menu | `B` | 3 |
| List ↔ Explorer, scope All/Server/Vault | toggles | `v`, `z` | 1, 2 |
| Open link N (or list them), save attachment, view source | click | `1`–`9` (`L` lists), `o`, `V` | 1 |
| Switch pane, sync now, quit | click | `tab`/`h`/`l`, `ctrl+r`, `q` | 1 |
| *TUI addition:* stop the archive or sync that runs | none | `ctrl+x` | 1 |
| *TUI additions:* All Inboxes; save a view, edit or delete one | none listed | `g a`; `N`, `E` | 2 |
| *TUI additions, in Explorer:* up a level; browse by; date groups to days; search the folder | none listed | `Backspace`; `b`; `d`; `S` | 2 |

Keys are scoped to the focused pane. In the reader, `space` and `Enter` toggle folds; in the
list, `space` selects.

Textual has no multi-key sequences, so `app.py` gets a small chord handler: after `g`, the next key
is accepted within 1 second.

`tui/keys.py` is the one table of actions, each with its `[keys]` name, its default keys and where
they work; the app binds every key from it, the `?` screen and the command palette list it, and
an override replaces the action's defaults and takes its keys from any other action's defaults.
README.md lists the names.

### 6.3 Explorer, bulk operations, chat view

```text
┌─ Inbox · Explorer ──────────────────────────────────────────┐
│ Browse by [Date] Sender Conversation     Detail  Month      │
│ Personal › INBOX › 2026                                     │
│ / search this group                  S search whole mailbox │
│ ─────────────────────────────────────────────────────────── │
│ ▾ 2026              812 emails ·   790 in vault · 11 unread │
│   ▸ October         212 emails ·   190 in vault · 11 unread │
│   ▸ September       301 emails ·   301 in vault             │
│ ▸ 2025            4,388 emails · 4,388 in vault             │
│ ▸ 2024            3,912 emails ·   912 in vault             │
│ ─────────────────────────────────────────────────────────── │
│ x select group   Enter open   Backspace up   v back to List │
└─────────────────────────────────────────────────────────────┘
```

**Explorer (#11)** (`v`, `core/explorer.py`, `widgets/explorer.py`) takes the list's place in its
pane, with the reader hidden beside it, and browses the open folder in the scope as the List lists
it, each message on its own: the server's rows the scope shows and, in All, the vault copies the
server has no present copy of; or All Inboxes, or a saved view (#163, below). A group is a view
over the header cache and `vault.db`: Explorer makes no mailbox, moves no file, and changes
nothing on the server.

- **Groupings** (`b`): by Date, years, then months, and with `d` days, by INTERNALDATE in the local
  time zone (D18), newest first, mail without one in a group of its own last; by Sender, domains,
  what follows an address's last `@`, then addresses, as `normalize_address()` wrote them (#3),
  the most mail first; by Conversation (#10), newest first, a message without a thread yet on its
  own, as the List shows it, and each of a retired account's (D7) on its own too, by a choice
  kept on 2026-11-27, though the List gathers them into their conversations (#116).
- **Counts** come from set-based SQL, never from loading a level's rows: a statement per side, by
  ranges of the folder's index by date for dates, each group read by its own range alone. A level
  of months or days only checks its parent's range (SQLite's unary `+`): SQLite seeks an index by
  one range, and by the parent's would read all of the parent's rows for each group (#347). For
  dates, the years run from the first to the
  last INTERNALDATE of the rows the level lists, and the statement reads the groups' ranges from
  a JSON list, not a term of a compound SELECT each, of which SQLite takes 500: a wild date,
  such as year 1, widens the level without breaking it (#162). The groups at the calendar's
  edges, year 1 with its January and that month's 1st, and year 9999 with its December and that
  month's 31st, reach the least and greatest moments SQLite's integers hold, so mail dated before
  0001-01-01 or past 9999-12-31 in the zone, which no date there holds, is in them (#282). The
  read that finds a group counts all of it (#161): its emails, its unread, and how many of its
  server rows have a vault copy,
  by the List's own test (`SERVER_IN_VAULT`), so no group waits for a second read. A level of
  dates or senders tests its rows by that test's ways in the order that costs it the fewest
  lookups (#227). SQLite stops at the first way that finds a copy, so a sample of the level's
  rows is tested first: provenance, a lookup by numbers, goes before the identity's lookup by
  text while it finds as many of them as identity alone does, as where they were archived from
  their folder; where they were archived from another, as mail moved after it was archived,
  identity goes first, as in the List. A row without a copy is spared the Message-ID way's
  lookup while the vault holds no copy that only that way finds. Finding the copies from the
  vault's side instead costs lookups for every copy, whatever the level holds, so it costs more
  wherever the copies outnumber the level's rows, as on a month of a big folder, or on a folder
  that archive & delete has cleared. A vault copy is in the vault. So a group counts the List's
  rows in it, in the same scope. A sender's domains are counted from its addresses, a
  statement per side over each row's address read without its body joined, which only a row
  whose headers sync couldn't read has.
- **Pages** (#161): the tree reads a level a page at a time (`explorer.page`, 100 groups), by
  keyset after the page's last group, and the next page once the cursor or the view comes
  within a screen of it, on the data thread, so a key never waits for one; `End` reads the rest.
  A level of conversations, tens of thousands in a big folder, is walked as the List walks a
  folder's conversations: down each side's index by date, a conversation at its newest row,
  which no row of it on either side comes before (of two as new, the server's, then the newer
  row, whose subject labels it, as the List's conversation row shows it), until a page is
  full, ties at the edge by key; then the page's conversations are counted from their threads.
  A level of dates, bounded by the calendar, and one of senders, ordered by its counts, are
  counted whole and kept to the page. A restored position reads its level on to its group, and
  a refresh as many groups as the tree had. A page asked for while a refresh reads is added only
  if its level still ends on the group it was read after; if a write has moved that end, the
  page is dropped and the next read from the new one. `End`, pressed then or still reading when
  a refresh comes, goes on to the last group once the refresh is in (#204).
- **A group's rows** are the folder's `Source` kept to the group (`Source.within`), whose rows
  the List shows each on its own, never gathered into conversations, which reach past the group.
  `Enter` on a month, a day, an address or a conversation lists them in the tree's place, with
  the reader beside them; on a year or a domain, it shows its groups below it. `Backspace` goes
  up a level, and from a group's messages back to the tree.
- **Search and select.** `/` searches inside the group under the cursor, or whose messages show,
  and `S` the whole folder, in the List too: the search's rows kept to the group's or the
  folder's (`listing.restriction()`), gathered into conversations as any search's are (§6.1,
  #289). Each such row stands for its hits alone, which are inside the group, so `x` and `e`
  stay inside it as a group's rows do; only its thread view, to read, reaches past the group.
  `x` selects groups, and `e` archives the selected ones, or
  the cursor's: the server rows the List lists in each, read on the data thread, through the
  List's archive by row ids (#29). In the Vault scope every row is a copy already.
- **All Inboxes and a view (#163).** `v` browses All Inboxes, and the saved view shown, as it
  does a folder: what it reads is what the List reads (`listing.Listed`), All Inboxes'
  `Unified`, each account's INBOX, or a view's `Matching`, the mail its query finds as of now,
  whose sides are its search's own conditions (`search.query_filter()`, the words looked up in
  each statement rather than in temp tables) over every account's rows: in All, a search's rows,
  each message once; in Server, its server rows; in Vault, every copy it matches, as a folder's
  Vault lists its copies. The same statements read every level, side by side, the counts of each
  group added up across them, so a folder's tree and a view's can't drift apart; a view's vault
  side joins a copy's body only for a query that reads it. A date or a sender is one group
  across the accounts. A conversation is its account's (#10), so in either it says its account
  (`Group.account`), in the account's color, the one thing that can tell two of the same subject
  apart; All Inboxes' are each INBOX's walked as above and merged, and a view's, which no index
  by thread covers, are found from every row's conversation, then only the page's counted. A
  group's rows are what it reads kept to the group (`listing.kept_to()`); a view's say their
  folders, as its hits do. `/` and `S` search inside it, a view's query and the search's both;
  `e` archives each account's server rows of the groups, a request each. The title and the bar's
  breadcrumbs name what Explorer shows, and each keeps its own place: the sidebar's cursor on
  another opens it as it was left, its tree read again; the scope switch reads it again. `Esc`
  from a view's tree gives back what the view was opened over (§6.1), and from a search typed
  inside a view, the view.
- **Where it was left** (D19): for each account and folder, whether it shows Explorer, the mode,
  the date detail, the cursor's group, and whether that group's messages show, kept in
  `ui_state` as `explorer:<account id>:<folder>`, in JSON, on the data thread as the cursor
  moves, unless it moves again first; for All Inboxes as `explorer_in:all_inboxes`, and for a
  view by its id alone as `explorer_in:view:<id>` (#163). A folder opens as it was left there: at
  the nearest group still there, else the top; a place that can't be read opens the List, and
  nothing is said.

Bulk operations is two steps: pick the range, then review it. Delete actions need a typed confirmation.

```text
┌─ Bulk operations · Personal/INBOX ─────────────────┐   ┌─ Archive & delete · 2024 · Personal/INBOX ─────────┐
│ By year   2026 (812)  2025 (4,388)  [2024 (3,912)] │   │ 3,912 emails · 1.8 GB on the server                │
│ Presets   Today  Yesterday  Last week              │   │   ▣   912 already in your vault (hash verified)    │
│           Last 30 days  Last 90 days               │   │   ☁ 3,000 will be archived and verified first      │
│           This year  Last year  All                │   │ Then ▣ with server copy in Trash; ⊘ once emptied   │
│ Custom    from ____-__-__   to ____-__-__          │   │ Server copies go to  Trash (provider retention)    │
│                                                    │   │ Verify              [x] re-read   [ ] re-fetch     │
│ 3,912 emails selected      Esc cancel   Enter next │   │                                                    │
└────────────────────────────────────────────────────┘   │ Type DELETE to start: ______      Esc back         │
                                                         └────────────────────────────────────────────────────┘
```

**Bulk operations, as built (#15).** `B` (`screens/bulk.py`) works on the folder shown, a Gmail
view by its rows (D2). A year, a preset or a custom range of days is a range of INTERNALDATEs
from the start of its first day to the start of the day after its last, where each day starts
in the local time zone, as search's `after:` and Explorer's groups take it (`core/bulk.py`,
D18): a day whose midnight the clocks skip starts as the skip ends. The presets count from the
day it is there: Today since it started; Yesterday the day before; Last week, Last 30 days and
Last 90 days rolling, today included; This year since January 1; Last year the calendar year
before; All every message, undated ones too. The years, and the count of what is picked, are
archive & delete's own selection, the rows `_select()` takes, counted on the data thread: the
years from its dates read once (`jobs.selection_dates()`), so a wild date adds one year, not a
read of each between (#162); a pick by its range (`jobs.selection_counts()`). The focus alone
picks nothing: arrows, `space` or a click do. The
review (`tui/clearing.py`) is a dry run on a thread worker: archive and archive & delete's
`plan_archive_delete()`, and Delete's `plan_plain_delete()`, which counts the rows it would
delete by the List's test of a vault copy; a delete action logs in, read-only, to ask what the
server offers, so on Gmail it says Trash, and without MOVE or UIDPLUS it says why and starts
nothing. A delete action starts once `DELETE` is typed; `Esc` goes back before anything is sent.
The review keeps the rows it counted, each with its folder, UIDVALIDITY and UID
(`jobs.selected_rows()`), and a delete action's run takes only those the last sync still finds
so (`jobs.still_selected()`): never mail a sync brought in after the review, which a range with
no end, such as Today or All, would otherwise catch, and nothing of a folder renumbered since
(D9, invariant 4).
While a review is made, the first step says "Reviewing…" and takes no picks, so the review is
of what it shows; `Esc` there cancels it before its login is sent (the login waits out another
of the account's without sending its own), and a review whose step has closed is dropped. A key
pressed twice in one read answers a review or the banner once.
`D` reviews archive & delete of the List's selection, or the message or conversation, or in
Explorer the groups `e` would take, one account's mail at a time; from the sidebar, or while
Explorer's tree hides the List, it takes nothing.
Archive & delete runs as the CLI's does, both sessions from the one account it was journaled
for. Bulk Delete is a plain delete (D9, invariant 1), in the account's `server_delete` mode as
archive & delete's, and a journaled job of its own kind, `plain-delete` (invariant 6), under
the vault's lock throughout: `jobs.start_plain_delete()` journals the reviewed rows, then
`clearing.run_plain_delete()` takes them through `clearing.Remover` in batches of one folder and
UIDVALIDITY. For each batch the bytes of cached mail never archived go into the vault bin,
flushed, and one transaction marks each item sent (`sent_at`) with its copy, before the delete
goes; then `DELETED` for what `UID SEARCH` shows gone, `FAILED` for what the server kept (its
copy dropped), `SKIPPED` for what had gone before; then the header cache, and one transaction
writing the deleted-mail rows and ending the items `DONE`. A kill or a lost connection leaves
the journal saying which deletes may have been sent: the next run, from the banner or
`mail-archive jobs resume`, asks the server about those first, and takes a message gone as
deleted by them. Vault migration 0017 adds `sent_at` and `bin_entry` to `job_items`, with
triggers: sent once, while pending, only in a plain delete job; deleted only once sent, done
only once deleted. `u` doesn't undo it. As the app starts, a banner (`screens/recovery.py`)
lists every job left active, of any kind, to resume or cancel. The backup mirror (#16) adds
"Archive, back up & delete" to `tui/clearing.ACTIONS`.

```text
┌─ Q3 report — final numbers · 2 messages · chat view ─────────────┐
│                    ── September 18, 2026 ──                      │
│ ╭ Priya Nair ─────────────────────╮                              │
│ │ Final numbers are on the shared │                              │
│ │ drive. Can you sign off by      │                              │
│ │ Thursday?                       │                              │
│ ╰─────────────────────── 1:02 PM ─╯                              │
│                    ── September 19, 2026 ──                      │
│                              ╭ You ────────────────────────────╮ │
│                              │ Signed off. PDFs go out         │ │
│                              │ Wednesday evening.              │ │
│                              ╰─────────────────────── 2:18 PM ─╯ │
│ t thread view   r reply   Esc back                               │
└──────────────────────────────────────────────────────────────────┘
```

### 6.4 Look

- **Themes.** Dark and light Textual themes with semantic colors of our own choosing: accent
  (violet), server (blue), vault (green), only copy (amber) and danger (red). The light theme's
  are the same hues, darker, to read at 5:1 or better on its background.
- **The cursor's and the selection's rows.** In the list and Explorer, the cursor's row is
  drawn on `$accent 30%` while its pane has the focus and on `$accent 22%` while it hasn't, and
  a selected row on `$secondary 25%`, each share laid over the pane's background. On them, in
  both themes, the text reads at 5:1 or better; the muted text, worked out against the row's
  shade, at 4.5:1 or better and dimmer than the text; and the marks (`▶`, `✓`) and the state,
  backup and star glyphs at 3:1 or better, WCAG 2.2's bar for graphics (#423). An account's own
  color comes from its config, and is the user's choice.
- **Glyph sets.** `unicode` is the default. `nerd` is for patched fonts. `ascii` (`S V L .`) is for
  terminals that draw ambiguous-width glyphs badly.
- **Kept in the config.** The settings screen switches the theme and the glyph set at once; a
  job saves them as `theme` and `glyphs` in `config.toml`, through tomlkit, keeping comments.
- **Snapshot sizes.** Snapshot tests pin the layout at 80×24 and 120×40.

## 7. Roadmap

Each phase ends with something usable, and you can stop after any of them. Each phase from 1 on
is a GitHub milestone, made of tickets sized for one pull request each. Every ticket carries a
handoff prompt as its first comment ([D13](decisions.md#d13-tickets-and-workflow)).
[ROADMAP.md](ROADMAP.md) maps each phase below to its tickets, with their dependencies and order.

### Phase 0: scaffold (done 2026-10-30)

- **Files.** README, `changelog.txt`, `.gitignore` (covering `*.eml`, `*.mbox`, `Maildir/`, the
  SQLite files and `.env`), CONTRIBUTING, CI and an all-rights-reserved LICENSE, following the
  project-init checklist.
- **Dependencies.** Each is pinned exactly and added only once code imports it. Phase 0 pins:
  - runtime: `textual==8.2.8`
  - dev: `pytest==9.2.0`, `pytest-asyncio==1.4.1`, `ruff==0.17.3`
  - build backend: `hatchling==1.33.0`

  `uv.lock` is committed. The libraries chosen for later phases are listed in
  [D5](decisions.md#d5-stack-and-dependencies).
- **CI.** Runs on `ubuntu-24.04` with SHA-pinned actions, uv 0.13.6 and `uv sync --locked`. It
  runs ruff check, ruff format, then pytest.
- **GitHub.** A private repo, `junxit/mail-archive`, with Dependabot alerts and security updates
  turned on and `dependabot.yml` covering `uv` and `github-actions`.
- **Exit:** `uv run mail-archive --version` works, an empty TUI shell starts, and CI is green.

### Phase 1: read-only vault

This phase delivers "Read your mail. Keep your mail." without being able to change anything on the
server.

- **Accounts.** Add accounts from the TUI form or `account add`, with presets for Gmail, iCloud,
  Fastmail, Yahoo and Forward Email. Passwords go to the Keychain or a `password_cmd`, and the form
  includes a connection test.
  - An account id names the account's vault directories, so it never changes once mail is
    archived (D7). Loading the config fails, naming the account, when the vault holds mail from
    an account the config doesn't list, unless its id is retired.
  - Removing an account whose mail is in the vault retires its id: the mail stays, untouched,
    and `vault.db` records the id with the account's server and user name. Adding an account with
    a retired id resumes it, but only for that user on that server, so two accounts' mail never
    mixes under one id.
- **Sync** as described in §5.5 (read-only), plus `mail-archive sync` for headless runs.
- **Vault writer.** Atomic writes, sha256 verification, provenance recorded in `vault.db`. `e`
  archives a message, a selection, or a whole folder, with progress and cancel.
- **State.** Per-message state, the scope switch, the legend, and the "in your vault" progress bar.
- **Three-pane TUI.** Sidebar, virtual list and reader. The reader shows the state banner, headers,
  plain text or HTML converted to text, numbered links, attachments (save with `o`) and the raw
  source (`V`).
- **Opening messages.** On Demand bodies are cached in `bodies/`. Archived messages open offline,
  straight from the vault.
- **Search.** FTS5 over headers, plus bodies of anything cached or archived, using the query syntax
  from §4.
- **Keys** from the Phase 1 rows of §6.2, plus help and the command palette.
- **Commands.** `doctor` re-hashes vault files against `vault.db` and reports orphans.
  `rebuild-index` reconstructs the database from the files.
- **Demo mailbox.** `--demo` runs everything against the in-memory fake server, filled with
  generated mail and using a throwaway vault. That makes the app usable with no account, and it
  feeds the benchmarks and snapshot tests ([D12](decisions.md#d12-demo-mailbox)).

**Exit criteria**

1. A second `sync` of an account with 10,000+ messages, with nothing changed, makes one `STATUS`
   per folder and fetches nothing.
2. Archived files are byte-identical to `BODY.PEEK[]`. A `kill -9` during an archive leaves no
   partial file in `cur/`, and the next run resumes.
3. With the network off, archived mail opens and search works. Server-only rows say they aren't
   available offline.
4. Search across 50,000 messages takes under 50 ms at p95, and a page of a 100,000-row folder
   renders in under 16 ms. Both are benchmark tests.
5. Vault files open in Mail.app (`open <file>.eml`), Quick Look previews them, and `grep -rl`
   finds messages by their content.
6. A test shows that no Phase 1 code path can send `STORE`, `MOVE`, `EXPUNGE`, `APPEND` or `COPY`.
7. After a message is deleted in webmail, the next complete sweep shows it as ⊘ if it was archived.
   If it wasn't, it disappears.

### Phase 2: everyday client

- **Flags.** Mark read/unread (`U`) and star (`s`), synced both ways. While the server copy
  exists, vault file names follow the server's flags. Opening a message marks it read, unless
  `mark_read_on_open = false` (D21). Done in #9.
- **Moving and deleting.** Move with `m` (`UID MOVE`, or `±X-GM-LABELS` between Gmail's label
  views, and only `+X-GM-LABELS` from All Mail into one, #233). Delete with `#`: the message
  goes to Trash, and a deleted-mail record keeps where it went. `u` undoes the session's
  writes, newest first. Done in #9.
- **Threads.** JWZ threading with a thread view (quotes and signatures folded, oldest or newest
  first) and thread counts on list rows.
- **Explorer (`v`).** Browse by Date (year, month, day), Sender (domain, then address) or
  Conversation, with counts per group, search within a group, and select-group.
- **More views.** Unified inbox, a color per account, the last folder remembered, and saved views
  (Needs reply, Starred, Attachments, plus your own queries).
- **Background updates.** IDLE on INBOX and a periodic sync of other folders. Add-account gains
  server auto-detection (Mozilla ISPDB, SRV, MX).

**Exit criteria**

1. Flags changed in webmail appear within one sync, flags changed in the TUI appear in webmail,
   and there's no drift after a week of daily use.
2. Explorer's counts match the List's counts for the same scope (test).
3. New INBOX mail appears within seconds while the TUI is open.

### Phase 3: clear the server safely

This is the phase that makes the app different from other clients.

- **Bulk Operations (`B`)** and archive & delete (`D`), as in §6.3: pick by year, preset or custom
  range, choose Archive, Delete or Archive & delete, review, then type to confirm.
- **The journaled job runner** from §5.6. Unfinished jobs show a recovery banner at startup with
  Resume or Cancel, and the CLI has `--dry-run`.
- **Gmail.** Deleting moves mail to `[Gmail]/Trash`. Identity is `X-GM-MSGID`, and a sweep of All
  Mail confirms the removal.
- **Backup mirror.** `backup --to PATH` copies and verifies, incrementally. A verified copy puts a
  • on the row. "Archive, back up & delete" refuses to run if the backup drive is missing.
- **Exchange.** Export MBOX or `.eml` for a folder, view or selection. Import MBOX (for example
  Google Takeout) and folders of `.eml` files as only-copy mail. Restore vault mail to a server
  folder (`APPEND`).
- **An "archive everything" switch per account** (MailVault's Hoarder mode).

**Exit criteria**

1. **Fault injection.** Hypothesis kills the job at random step boundaries across 1,000 runs against
   the fake server. After resuming, every message removed from the server has a vault file whose
   sha256 matches the server bytes, and none was removed without one.
2. **Real server.** Against Dovecot in CI, archive & delete 10,000 messages, then `doctor` passes.
3. **Missing capabilities.** On a server without UIDPLUS or MOVE, delete actions are disabled and
   say why.
4. **Real use.** One old year of a real account is cleared, then spot-checked by opening vault
   files in Mail.app and in the TUI.

### Phase 4: compose

- **Writing.** Compose (`c`), reply (`r`), reply all (`a`) and forward (`f`). A header form has an
  identity picker, To/Cc/Bcc with contact autocomplete, and a subject. The body goes in the
  built-in `TextArea` or in `$EDITOR`. Includes attachments, signatures and templates.
- **Identities and SMTP.** terminal-mail's model (shared SMTP servers, identities, Reply-To),
  sending through `smtplib` with retry and backoff.
- **Outbox.** Each message is staged in the vault's `Outbox/` first, with an undo window (15 s to
  5 min). A failed send stays in the Outbox with Retry. On success the message is appended to Sent
  (except on Gmail, which saves it itself) and archived to the vault.
- **Drafts.** Saved locally automatically, and optionally appended to the server's Drafts.

**Exit criteria**

1. Send, reply and forward work through two providers.
2. If the app is killed during the undo window, the message is still in the Outbox after restart,
   and nothing is sent twice (the Message-ID is checked before a resend).

### Phase 5: safety, insight and automation

These are P2 optional extras. Pick from the list in any order.

- **Link safety.** When a link's text names a different domain from its target, show both URLs.
  Also flag punycode and IP-literal hosts.
- **Sender checks.** SPF, DKIM and DMARC badges from `Authentication-Results` (optionally verified
  locally with dkimpy), plus warnings for display-name impersonation and Reply-To mismatches.
- **Tracker badge.** Detected by heuristics (1×1 images, known tracking hosts we list ourselves).
- **Chat view (`t`)** and **Insights:** top senders, a GitHub-style activity heatmap and a
  timeline, filterable by account, date, direction and likely-automated mail.
- **Contacts and tags.** An address book derived from headers (vCard in and out). Auto Tags as
  local tags with rules written in the query syntax.
- **Background sync.** `service install` sets up launchd or systemd. A Network Activity screen
  lists connections by host, purpose and bytes.
- **OAuth2 (XOAUTH2).** Microsoft 365 and Outlook.com first, then Gmail, with client IDs you
  register yourself: msal for Microsoft, and a loopback-redirect flow for Google.

## 8. Command line

```text
mail-archive                          launch the TUI
mail-archive --demo [...]             any command, against the demo mailbox
mail-archive account add|list|test|remove
mail-archive sync [--account A] [--folder F]
mail-archive archive --account A [--folder F] [--after D] [--before D]
mail-archive archive-delete ... --dry-run                  Phase 3
mail-archive jobs [resume|cancel ID]                       Phase 3
mail-archive backup --to PATH                              Phase 3
mail-archive export --mbox FILE|--eml DIR (--account A --folder F | --view NAME)    Phase 3
mail-archive import mbox FILE [--mboxo] [--name N]  /  import eml DIR [--name N] Phase 3
mail-archive bin list  /  restore ID  /  purge [--older-than D]
mail-archive send FILE                                     Phase 4
mail-archive search [--account A] [--limit N] [--flat] QUERY
mail-archive doctor  /  rebuild-index
mail-archive service install|uninstall                     Phase 5
```

Exit codes follow gmail-archiver: `0` ok, `1` fatal, `2` finished with failures, `130` interrupted.

`mail-archive` alone needs a terminal for its standard input, where the TUI reads its keys. With
any other, such as `/dev/null` or a pipe, Textual's input thread would spin on its end, so the
run starts nothing, the demo included, and exits with `2`, as a usage error does (#137). The
commands run with any standard input.

## 9. Testing

| Layer | What | When |
|---|---|---|
| Unit | MIME parsing, JWZ threading, state derivation, query parser, link and sender checks, Maildir naming and flags, journal transitions | Every `uv run pytest` |
| Fake IMAP | An in-memory server (`mail_archive.demo`) behind the same session protocol. It passes the same contract tests as the real adapter. Scripted scenarios: expunge mid-sweep, UIDVALIDITY reset, Gmail labels, CONDSTORE | Every run |
| Fault injection | Hypothesis kills jobs at random step boundaries and checks the safety invariants (MPL-2.0, dev only) | Every run, with a bounded number of examples |
| Integration (`-m integration`) | Dovecot container (real CONDSTORE, QRESYNC, UIDPLUS, MOVE); aiosmtpd in-process for SMTP | CI's integration job, and locally with Docker; left out of the default run |
| TUI | Textual Pilot (`App.run_test`) for key flows; `pytest-textual-snapshot` for layout at 80×24 and 120×40 | Every run |
| Benchmarks (`-m bench`) | The demo generator's 100,000-message mailbox: search latency, list paging, cold start | CI's bench job, with headroom on the thresholds; left out of the default run |

CI runs the default run in four jobs at once, `test (1/4)` to `test (4/4)`, each with its own
time limit. Each runs `uv run pytest -W error --shard K/4`, a shard of whole test files, which
`tests/conftest.py` deals out by how long each file's tests took on CI's runner
(`tests/durations.toml`), so that the shards take about as long as each other. Together they
run every test once (#409), a warning fails them, and each lists every test's times in its log.
From those lists, `tests/durations.py`, run by hand, makes the table again as tests come and
go: each file's time a test is the median of three or more runs' (#426). The benchmarks and
the Dovecot tests have a job each.

A run keeps only its failed tests' temporary directories: pytest deletes a passing test's
`tmp_path` as the test ends (`tmp_path_retention_policy = "failed"`, #426).

Test mail is generated by the tests and the demo generator. No real mail ever goes into the
repository.

## 10. Risks

| Risk | Mitigation |
|---|---|
| A delete bug loses mail | Phase 1 is read-only. Journal plus the invariants in §5.6, UID-scoped deletes, Trash by default. The fault-injection suite gates Phase 3 |
| Gmail's label semantics (one message in many folders, and "delete" only removes a label) | Identity by `X-GM-MSGID`, All Mail as the archive source, deletes through Trash |
| UIDVALIDITY resets; servers reporting an `RFC822.SIZE` that doesn't match the bytes | Re-key by identity. Verify by hashing the bytes, and treat a size mismatch as a reason to re-fetch, not a pass |
| Python is too slow at 100,000 rows | Keyset paging plus a Line API list, with a benchmark gate in Phase 1. Consider ratatui only if that gate fails |
| Terminals differ (glyph widths, colors) | Glyph sets, fallback themes, snapshot tests |
| OAuth: Google's restricted scope needs app verification, and Microsoft requires OAuth for IMAP | App passwords first; your own client IDs in Phase 5 |
| Scope creep (MailVault is a ~2,700-file app at v2.20) | Every phase ships something usable; the out-of-scope list in §4 |
| Code, text or assets copied from an unlicensed repository | The clean-room rule in §2 |

## 11. Decisions

The questions this plan left open were settled on 2026-10-30. [decisions.md](decisions.md) is
the binding record; in short:

| Question | Decision |
|---|---|
| Vault file names | `.eml` files with MailVault-style names, `<uidvalidity>-<uid>:2,<FLAGS>.eml` ([D2](decisions.md#d2-vault-file-format-eml-files-with-mailvault-style-names)) |
| First accounts | IMAP with app passwords. Microsoft 365 and Outlook.com are a P2 optional extra ([D3](decisions.md#d3-accounts)) |
| gmail-archiver | Left alone. Its code is reference material only ([D4](decisions.md#d4-gmail-archiver-stays-independent)) |
| Tickets | A pull request each, or one for a small group of tickets that change the same code, where [ROADMAP.md](ROADMAP.md) names the group; a milestone per phase, and Later, which gates no phase ([D13](decisions.md#d13-tickets-and-workflow)) |
| Sample data | A demo mailbox mode, `--demo` ([D12](decisions.md#d12-demo-mailbox)) |
| Smaller defaults | The name `mail-archive`, Python 3.15 or newer, a private repo under junxit, and the vault at `~/MailArchive` |
