# mail-archive

A terminal mail client with a vault behind it. It reads, searches and threads mail like any
client, and saves every message you keep to your own disk as a plain `.eml` file, so you can
delete it from the server and still have it. Every message shows where it lives: on the server,
in your vault, in both, or only in your vault.

It is modeled on [MailVault](https://github.com/GraphicMeat/mail-vault-app), a desktop app,
and reimplemented from scratch for the terminal in Python and [Textual](https://textual.textualize.io/).

> **Proprietary.** All rights reserved. See [LICENSE](LICENSE).

**Status:** Phase 1 has begun. You can add, list, test and remove accounts with
`mail-archive account`, keep a local cache of every message's headers in step with the server
with `mail-archive sync`, save the mail to your vault as `.eml` files with
`mail-archive archive`, search all of it offline, and see where each message lives, with
`mail-archive search`, check or rebuild the vault with `mail-archive doctor` and
`mail-archive rebuild-index`, and list, restore or purge what you removed from it with
`mail-archive bin`. `mail-archive` opens the TUI: your accounts and folders, a message list that
shows where each message lives, and a reader that opens archived mail offline, straight from the
vault, and other mail from the server on demand, with its links, attachments and source; from
it you can archive, search, sync, remove mail from the vault, and see the vault bin, where you
can put an entry back or purge it. Add `--demo` to try any of it on a made-up mailbox, with no
account. Phases 1–5 are planned as
[GitHub milestones](https://github.com/junxit/mail-archive/milestones).

---

## Contents

- [Documentation](#documentation)
- [Prerequisites](#prerequisites)
- [Installation](#installation)
- [How to Run](#how-to-run)
- [Configuration](#configuration)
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
| Python | **3.15.2**, pinned in `.python-version`; `uv` downloads it if you don't have it |
| [`uv`](https://docs.astral.sh/uv/) | 0.13.6 (what CI uses; any recent release works) |
| pip | Not needed; `uv` manages the environment |
| Terminal | Unicode and 256 colors or better |
| Keychain | The macOS Keychain, or on Linux a Secret Service keyring such as GNOME Keyring or KWallet. Not needed for accounts that use a `password_cmd` |
| Docker | Only for the integration tests, which CI runs anyway: Docker Desktop, or on macOS [colima](https://github.com/abiosoft/colima) |
| `openssl` | For the tests that make throwaway TLS certificates; macOS and Linux ship it, and those tests are skipped without it |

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

The quickest way to try the app is the demo mailbox, which needs no account:

```bash
# Open the TUI on the demo mailbox. Press ? for the keys, and q to quit
uv run mail-archive --demo

# Or run any command on it
uv run mail-archive --demo sync
uv run mail-archive --demo archive --account personal

# A bigger or another demo: from 48 to 100,000 messages (5,000 by default), and any seed (1 by
# default). The same seed always gives the same mail
uv run mail-archive --demo --demo-size 20000 --demo-seed 7 sync
```

`--demo` goes before the command. Each run makes the demo mailbox afresh, in a new directory in
the system's temporary directory (`$TMPDIR`, named `mail-archive-demo-…`), and deletes it when
the run ends, so one run never sees what another did. That holds on Ctrl-C, and on SIGTERM and
SIGHUP (which closing the terminal window sends) too: such a run removes its directory, then
ends by that signal, as it would without the demo, so a shell reports 143 or 129; a command
whose output goes to a file or a pipe loses whatever it printed but hadn't flushed, which for
a sync is all of it, as any command those signals end does. A second SIGHUP, which zsh, macOS's
default shell, sends on its own as the window closes, is ignored, so the removal still
finishes. The TUI takes both signals itself: it puts the terminal back first, then the run
removes its directory and ends by the signal, as the TUI on your own mail does too; a terminal
that goes away without a SIGHUP ends the run the same way, by SIGHUP. A run
killed outright, as by `kill -9`, or by a second SIGTERM, can't remove its directory, so the
directory records the run's process id, and the next `--demo` run removes it once that process
is gone. The run says `DEMO` first, on stderr. Nothing in it reads or changes your own config
file, app data, vault or keychain: the demo has a config file, an app data directory and a
vault of its own, keeps any password you give `account add` or the TUI's add-account form in
memory, and its accounts are on in-memory servers, so it never connects to anything. If its
config file goes missing, as a cleaner of the temporary directory could make happen, the run
stops with an error rather than fall back on the default vault.

- **Two accounts.** `personal`, Gmail-style, with labels, and `work`, on a plain IMAP server
  with nested folders. They share the demo's messages, half each. The mail is made up: every
  person, organization and address is invented, on reserved domains.
- **Where it starts.** Each account has been synced, and up to 100 of its messages archived,
  through the same `sync` and `archive` as your own. A third of those were deleted from the
  server since, so they are only in the vault. The newest messages, up to 20 in each account,
  arrived after that sync, so `sync` finds them. There are unread and starred messages, threads,
  attachments, and some deliberately awkward mail: odd encodings, broken charsets, tricky links
  and control characters.
- **Archiving takes a while.** Each file is flushed to the disk as it is written, as in your own
  vault, so `--demo archive --account personal` takes about half a minute at the default size.
- **Bigger demos need more memory.** The demo's servers hold all of their mail in memory, so a
  run takes about 300 MB at the default size, and about 1 GB at `--demo-size 100000`, which
  also takes about half a minute to start.

Your own mail:

```bash
# Open the TUI (see The TUI, below). Press ctrl+r to sync, and q to quit
uv run mail-archive

# Print the version
uv run mail-archive --version

# The same, run as a module
uv run python -m mail_archive
```

The TUI:

- **Three panes.** On the left, your saved views, All Inboxes, then each account with its color
  and its INBOX's unread count, its folders with theirs, and under them the scope switch. In the
  middle, the open folder's mail, newest first, two lines a message: where it lives (the glyphs
  under Search, below), the backup dot, the sender, a star, the date, then the subject and `@`
  for an attachment. Above it, the folder's counts: "57 emails · in your vault 10/57", with a
  bar, its only copies, and, when its states may be out of date, how old they are
  ("as of 9:14 AM"). On the right, the reader (below). A demo run says `DEMO` at the top.
- **What it shows** is what the last sync and archive saved, the TUI's or `mail-archive`'s. On
  Gmail, INBOX, Sent, Drafts, Important, Starred and your labels list All Mail's mail by its
  labels, as Gmail does.
- **All Inboxes** (`g a`, or in the sidebar) lists every account's INBOX as one, newest first,
  each message where it lives and marked under that with its account's color (a muted one for a
  retired account). Its counts add the inboxes' up. Search results and saved views mark their
  messages the same way.
- **Where you left it.** The TUI opens where you left it: All Inboxes, a saved view, which runs
  again to show what it finds now, or else the last folder you opened; each in the List or in
  Explorer, as you left it there. `Esc` from a view gives back what you opened it over, All
  Inboxes or a folder, after a restart too. A view deleted since opens the last folder instead.
  Moving the sidebar's cursor onto an account's own row opens the folder you last used in that
  account, the cursor staying on the row. All of this is kept in `cache.db` on this machine;
  with none kept, the TUI opens the first INBOX.
- **Saved views** are named searches, listed under Views in the sidebar: the cursor on one
  shows what its query finds now, as a search does, and it runs again as mail comes in. You
  start with Needs reply (`is:needs-reply after:30d`), Starred (`is:starred`) and Attachments
  (`has:attachment`). `N` saves a new one, from the search shown or a query you type; `E` renames
  or changes the one shown or under the sidebar's cursor, or deletes it, once you press Delete
  twice. Views are kept in the vault's `vault.db`, so they come along when the vault is copied
  to another machine; saving one before your first archive makes the vault, as that archive
  would.
- **Retired accounts**, which `account remove` took out while your vault held their mail (see
  Account ids never change, below), come after the others, marked `retired`, with the folders
  your vault holds their mail from. That mail opens from the vault: nothing logs in to their
  servers, syncs them or archives them, and the Server scope lists nothing for them. Where it
  lives is as of their last sync, which the folder's counts say: on the server too where that
  sync found it, only copy where a complete sweep found it gone, and "server copy unknown"
  where neither is known. A search finds their mail in your vault, and only that: their mail
  that was never archived has no copy to open, so it doesn't show. Adding an account again
  under a retired id brings its server's mail back to the list and to search.
- **Conversations.** A folder lists each conversation once, at its newest message there: who
  wrote it, and how many messages it holds, such as `Sam Lee, Priya Nair (5) ▸`. Its messages
  come from every folder of the account, so your reply filed in Sent is part of the
  conversation in INBOX, and so is mail of it that is only in your vault. `→` shows them below
  its row, each with the folder it is in when that is another, and `←` hides them; a click on
  `(5) ▸` does either. Sync works out the conversations as it goes, from each message's
  Message-ID, References and In-Reply-To, as Netscape and Evolution do (the JWZ algorithm),
  and on Gmail from Gmail's own conversations. Those hold your Gmail mail that is only in your
  vault too, since the vault keeps each message's conversation id as it archives it; mail an
  earlier version archived gets its id at the next archive, from the header cache, while that
  still has the message. Mail whose id was never kept, as mail that left Gmail before this
  header cache was made, joins its conversation by its References instead, as on other
  servers. Mail without References doesn't join another by its subject. A conversation keeps
  its place, and its messages, from one sync to the next. A retired account's folders list
  conversations too, of the mail your vault holds from it.
- **The reader** shows the message under the cursor: where it lives, with a hint such as
  `e archive` while it's only on the server, and where the copy shown came from; its From, To,
  Cc, Date (the sender's own, in your time zone) and Subject; then its text, its numbered links
  and its attachments.
  - **Where it comes from.** Archived mail opens straight from its vault file, offline too.
    Other mail is fetched from the server when you open it, over a connection of its own that a
    sync never holds up, and kept in the On Demand cache (`bodies/`, below), which is never a
    vault copy: such mail stays server only. With no connection, mail that isn't archived or
    cached says it isn't available offline. Opening mail never marks it read on the server.
  - **The text** is the plain-text part, or the HTML part converted to text when there is no
    plain text or `prefer_html` is set. Nothing remote is ever loaded, so no image or tracking
    pixel calls home, and scripts never run. Quoted text, with its "On … wrote:" line, and the
    signature after `-- ` are folded: `enter` or `space`, in the reader, shows or hides them,
    and a click opens one.
  - **Links** are numbered `[1]`, `[2]` after their text, and listed under the text. `1`–`9`
    opens one, and `L` lists them all; either way the full address is shown first, and it
    opens in your browser only when you press `enter`, which is ignored for a moment once the
    address shows, and again after each press too soon, so a key typed ahead or held down can't
    open it. The address shown is where the link really goes, in plain ASCII, with a foreign
    or look-alike host name in its `xn--` form. Only `http` and `https` links open; others,
    such as `javascript:` or `file:`, are shown and say so.
  - **Attachments** are listed with their name, type and size, inline (with an inline image's
    `cid:`) or attached. `o` saves one to the path you choose, `~/Downloads/<name>` by default;
    it never replaces a file, suggests `name (2).pdf` when the name is taken, and never uses a
    name from the mail that names a path, such as `../../x`.
  - **`V`** shows the message's raw source, with every control character taken out.
  - **A conversation** shows as one stack: every message of it, oldest first, or newest first
    with `thread_order = "newest"` (under Configuration), each with where it lives, who wrote
    it, when and the folder it is in, and its text with quotes and signature folded. The
    message its row stands for, its newest in the folder, or a search's newest match, is marked
    `▶`, and the reader opens there; in the reader, `j` and `k` mark the next or the one
    before, `home` and `end` the first or the last, and past the last, `j` goes on to the next
    row. The links, attachments, source and folds keys act on the marked message, and so do
    the keys that change it on the server. Opening and closing folds, or messages arriving as
    they open, never moves the text you are reading. A long conversation shows the messages
    near the one you are reading, and more as you scroll or step toward them; a line above and
    below says how many more there are. Its scroll bar stands for all of its messages: drag
    the thumb, or click the bar, to go straight to the messages at that place; in the reader,
    `home` and `end` go straight to its first message or its last, and mark it. The folds you
    open stay open while the conversation shows, however far you go from them; it opens
    afresh with them closed.
  - Every string from the mail is shown as plain text: escape sequences and control characters
    can't recolor or move anything in your terminal.
- **The scope switch** (`z`) picks which of a folder's messages show: **All**, each once;
  **Server**, what the server has; **Vault**, what your vault has from that folder, the only
  copies included. The TUI opens in the scope you left it in, kept in `cache.db` on this
  machine, or in All when none is kept, as after `cache.db` is deleted.
- **Explorer** (`v`) shows the open folder as a tree of groups instead of a list: by **Date**,
  years, then months, which `d` takes down to days; by **Sender**, domains, then addresses; or
  by **Conversation**. `b` steps between the three. Each group says how many emails it holds,
  how many of them are in your vault, and how many are unread, counting each message once as
  the List shows it in the same scope, all three as soon as the group shows. A big level, such
  as a folder's thousands of conversations, is read a page at a time as you move down it, and
  `end` reads the rest. `enter` opens a group: a year's months show below it,
  and a month's, a day's, an address's or a conversation's messages show in the tree's place,
  as the List's rows, with the reader beside them. `backspace` goes up a level, and from a
  group's messages back to the tree; `v` goes back to the List. Dates are the day the server
  received each message, in your time zone. Explorer only shows: it never moves or deletes
  anything. For each folder, the TUI keeps whether it shows Explorer, how it groups the mail
  and the group the cursor is on, in `cache.db` on this machine, and opens the folder as you
  left it; with none kept, a folder opens in the List.
  - **All Inboxes and saved views** show in Explorer too, with the same levels, counts and keys:
    `v` on All Inboxes groups every account's INBOX, and on a view, the mail its query finds now
    (in the Server scope, what of it is on the server; in the Vault scope, every copy in your
    vault it matches). A date or a sender is one group across your accounts; a conversation is
    one account's, so each says which, in the account's color. The bar and the title name what
    Explorer shows, and moving the sidebar's cursor to another folder, All Inboxes or a view
    shows that one as you left it, its tree read again. `esc` from a view's tree gives back what
    you opened the view over, as from its list. Each keeps its own place in Explorer.
- **Archive** (`e`) saves mail to your vault, as `mail-archive archive` does: in the list, the
  selected messages, or the one under the cursor, every message of a conversation's row
  included, but of a search's conversation, its matches alone (see Search, below); in Explorer,
  the groups selected with `x`, or the one under the cursor, each every message of it on the
  server; in the reader, its message, or a conversation's; in the sidebar, the folder under
  the cursor, or on an account, all its mail. On Gmail, INBOX and labels are
  archived from All Mail, once per message; mail in Trash or Spam can't be. The status bar
  shows how far it has got, and `ctrl+x` stops it after the batch in hand: what it archived
  stays, and `e` again archives the rest. Nothing on the server changes.
- **Search** (`/`) opens a box above the list; `enter` runs the query, with the syntax of
  `mail-archive search` (below), over every account, and the newest 400 messages that match
  fill the list, gathered into their conversations as `mail-archive search` prints them, and
  so do a saved view's. The list's header says how many messages match, and how many
  conversations hold them. `esc` gives the folder back. In Explorer, `/` searches inside the
  group under the cursor, or the group whose messages show; `S` searches the whole folder shown,
  All Inboxes, or the view shown, in the List too: inside a view, what both its query and yours
  match. `esc` gives Explorer, or the view, back where it was.
  - **A conversation with several matches** shows once, at its newest match, and stands for
    the messages that match alone: it says how many of its messages do, such as
    `Sam Lee, Priya Nair (2 of 5) ▸`, and `x` selects, `e` archives and `R` removes only those,
    never its other messages. `→` shows all of its messages below it, those that don't match
    dimmed, which `x` and `e` leave alone, saying so; the reader shows the whole conversation,
    at its newest match, each match's card ending in `matches`. The keys that act on the
    reader's message, such as `#`, act on the one it shows, as in a folder. A message on its
    own, or a conversation's only match, is a row of its own.
- **Indexing as it opens.** Once the first folder shows, the TUI indexes the archived mail that
  isn't indexed yet, as `mail-archive search` does, while you read: so that its bodies can be
  found, and every copy in your vault shows its sender and subject, even one the header cache
  doesn't know, as after `rebuild-index` or with a new `cache.db`, before a sync. It reads only
  vault files, and none when everything is indexed. Once `ctrl+x` has stopped an archive's
  indexing or this, the next search does the rest. If it fails, it says why, once however often
  it fails the same way, and tries again at your next search or view, or when another job, such
  as a sync, ends.
- **Sync** (`ctrl+r`) brings every account up to date, as `mail-archive sync` does. While
  another `mail-archive` syncs an account, the TUI says so and leaves that account to it.
- **Remove from vault** (`R`, in the reader or the list) moves the message's file to the vault
  bin (see The vault bin, below), once you confirm; for the last copy, which no server holds
  any more or may not, it asks a second time, and says so. A file that holds the message for
  several folders leaves the vault for all of them, and the question says how many. Nothing on
  the server changes. Archives of its folders then skip the message, as the question says, until
  you archive the message itself (see Mail you removed from your vault, below). If, by the time
  the removal runs, a sync has found the server's copy gone, or only in the server's Trash, which
  the question didn't say, nothing is removed, and it says to ask again; the next question says
  what changed. As it starts, the TUI purges from the bin what has waited `bin_retention_days`.
  - **Several at once.** With rows selected (`x`), `R` in the list removes every selected
    message; on a conversation, from its row or the thread view, every message of it, but on a
    search's conversation, the messages of it that match alone, as the question says. One
    question counts what goes: the messages and their files, those passed over as not in your
    vault, those whose only server copies are in the server's Trash, and those that are, or may
    be, the last copy, which a second question counts by why. `esc` at either removes nothing.
    If any message's plan has changed for the worse by the time the removal runs, nothing is
    removed, and it says to ask again; each message's plan is read again just before its files
    move, too, and if a sync has changed it meanwhile, the removal stops there. The selection is
    cleared once the removal starts, as `e` clears it; any removal deselects what it takes, and
    a selected message whose row is gone, as when another command removed it, is deselected
    once the list reads its mail again.
  - **Stopped partway.** Files go to the bin one at a time. If one can't be moved, a message's
    plan has changed, or `ctrl+x` stops the removal between messages, what went stays in the
    bin, and the note names the files removed, each with its entry in the bin, where it stopped
    and why, and the files it didn't try.
- **The vault bin** (`g b`) lists what left your vault, newest first, with what
  `mail-archive bin list` shows of each entry: its id, when it was removed and why, its size and
  purge date, its path in the vault, and its sender and subject; then what the bin holds in all.
  `enter` puts the entry under the cursor back where it was, byte for byte, and `p` and `P`
  purge what has waited `bin_retention_days` or the whole bin, each after a question. A purge
  deletes for good: nothing puts those files back, and it reaches the whole bin, which its
  question says. Nothing on the server changes. While another `mail-archive` command is using
  the vault, the screen changes nothing and says so. Past 200 entries the newest are listed and
  the rest counted; `mail-archive bin list` shows them all. An entry a crash left half-moved is
  listed, marked, and not put back from here (see The vault bin, below).
- **Changing mail on the server** is what `U`, `s`, `m` and `#` do, through a connection of
  their own: sync and archiving never change anything. Each change shows in the list at once,
  and `u` undoes the last one.
  - **`U`** marks the message read, or unread if it is read. **`s`** stars it, or unstars it.
    Each is one `UID STORE` of that message's flags; while the server has a copy, its vault
    file is renamed to match, and its bytes stay exactly as they were. Where the server's
    reply doesn't say the store changed the message, a `UID FETCH` of its flags follows to
    check. A change the server refuses, or doesn't show, leaves the row as it was, and says
    why: the message may be gone, or another client may have changed it since the last sync.
  - **`m`** moves the message to another folder, picked from a list of the account's folders
    that hold mail; type to narrow it, `enter` moves, `esc` doesn't. On Gmail, a move between
    INBOX, Sent, Important and your labels adds and takes away labels, since those folders are
    views of All Mail. A message the list shows with the label it is moved to, or for Starred
    the star, keeps it, and `u` puts back only the label of the folder it left; if the list is
    out of date and the message hasn't got it, the move gives it all the same, and `u` leaves it
    on. A move to or from Trash or Spam is a move, and a message moved out of them into one
    of those folders shows there after the next sync. A message listed under All
    Mail itself, as a search's results, All Mail's own list and a conversation's messages list
    it, has no view to leave: `m` to one of those folders only adds its label, or for Starred
    its star, and takes none away, so the message stays in All Mail and every folder it was in.
    The note says it was labeled, and `u` takes that label off again. A message the list
    already shows in that folder is left as it is, and the note says so. A folder only your
    vault has, such as All Mail's old name after Gmail's language changed, is no label on
    Gmail, so nothing can be moved to it there, and the note says so. A label named with
    spaces, quotes or letters outside ASCII moves like any other; one whose name holds a
    control character or a line break can't be sent to Gmail, so nothing is moved to or from
    it, and the note says so. Gmail's reply to a label change doesn't say which messages it
    changed, so a `UID FETCH` of their labels and flags follows to check, as for `U` and `s`,
    and a label move is written down for the mail it shows moved, with the labels it shows. For
    mail it shows no change for, as when another client deleted or relabeled it since the last
    sync, the note says the server changed nothing, or, for mail another client changed while
    it moved, that it changed but not as moved; the list catches up at the next sync. A move
    into or out of Starred shows there after the next sync.
  - **`#`** deletes the message: it moves to the folder the server marks as Trash, which the
    server empties in its own time. Nothing is expunged. It asks first, and the question says
    whether your vault has a copy: a delete is your own choice, and needs none. Each delete is
    written down in the vault's deleted-mail bin, with the UID the message got in Trash, and
    for mail that was fetched to be read but never archived, a copy of its bytes waits in
    `.bin/` for `bin_retention_days`.
  - **`u`** undoes the last of these changes, newest first: the flag goes back, the move goes
    back, and deleted mail comes back from Trash by the UID the server gave it. A flag, or a
    Gmail label move, the server shows no change to, as when another client deleted the
    message or put it back itself, is left as it is, and the note says so. The list is kept
    while the TUI runs, so undo doesn't reach back past a restart, and a delete stays written
    down either way.
  - **A server that can't move mail** gets none: moving and deleting need the server's MOVE, or
    UIDPLUS for the `UID COPY` fallback. Without both, `m` and `#` say so and change nothing;
    mail-archive never sends a plain `EXPUNGE`, which would remove every message you had
    flagged for deletion anywhere.
- **Opening a message marks it read** on the server, as other mail clients do: once each time
  you come to it unread, so `U` on the message you're reading, even before it has opened, leaves
  it as `U` says until you move away and back, and `u` right after opening one takes that mark
  back for good. In a search or a view of unread mail, as `is:unread` or `-is:read` finds it, the
  message you're reading stays listed under the cursor once it is read, drawn muted as one that
  no longer matches, until you move off it or run the search again: so the next unread message
  doesn't slide under the cursor to be marked read in turn. The header counts what the search
  finds, without it, and `x` and `e` pass it over, as they pass over a conversation's message
  that doesn't match; a conversation you're reading keeps the matches it had, which `x` and `e`
  take. A reply that comes in meanwhile leaves you where you are: the conversation's row moves
  with the cursor on it, and the message you're reading stays current; a message alone stays a
  row of its own, the reply on another. A message you delete or move goes, and the one that
  takes its place is marked as you come to it. In a folder, when new mail moves the conversation
  under the cursor so that the list can't put the cursor back on its row, as when it goes out of
  the rows the list reads again, or another of its messages becomes the one its row shows, the
  cursor lands on another message, which shows but isn't marked until you come to it.
  While another change of yours to the server is still running, as a star whose login is slow,
  the mark of the message you come to waits for it, shown read, and is sent once that change
  has ended, if you're still reading the message: so `s` pressed as an unread message opens
  leaves it starred and read, and `u` right after takes the star back first, then the mark; but
  if that mark, once the star has ended, has to wait for the vault, as below, `u` takes the mark
  back first, then the star.
  Meanwhile `U` on the message, shown read, takes the mark back: once that change ends, nothing
  is sent while the message is still unread, and if another mark of it got there first, `U`
  marks it unread again; either way no mark of it waiting for the vault follows. Moving on to
  another message drops the mark: one waits at a time.
  While another job or command is using the vault, as a sync does for a moment
  after it has looked through an account, or an archive does while it runs, the mark waits,
  saying nothing: one for each message you come to, 20 at most, each sent once the vault is
  free, the oldest first. Meanwhile `U` on a message whose mark waits, while the list shows it
  read, takes the mark back, sending nothing, unless another client has read the message since,
  when `U` marks it unread, as on any read message; shown unread, as after the list is read
  again, `U` marks it read. `u` takes back the newest mark that waits, naming its message, before
  any change it would otherwise undo. `s`, `m` or `#` on a message drop its mark while it waits
  for the vault. A mark that has waited a minute for another command, while the TUI runs no job
  of its own, or the oldest when a 21st would wait, leaves its message unread until you next
  come to it.
  While its account's login is refused, or its password couldn't be had at the last try, as when
  the keychain is locked or has none for it, or its `password_cmd` fails, opening a message marks
  nothing, reads no password and turns no other change away. Once a login works again,
  `ctrl+r`'s or the next sync's after the password has changed, or a read of the password works,
  the next time you come to it marks it. A password you put back outside the TUI counts at once
  with `ctrl+r`; else once a login reads it, 30 seconds or more after the read that failed: the
  next sync's, within `sync_minutes`, or one as you open mail only on the server. Set
  `mark_read_on_open = false` (under Configuration) to leave the server alone; a message you read
  here then stays unread there until you press `U`.
- **New mail comes in on its own.** While the TUI is open, it waits on each account's INBOX,
  All Mail on Gmail, with IMAP IDLE, and new mail shows in the list within seconds, no key
  needed. As it starts, and then every `sync_minutes` (5 by default, see The config file,
  below), it also syncs every account, as `ctrl+r` does, but quietly: a notification only for
  what went wrong, and only once. The status bar says `live` while every account is watched, and
  names an account that is offline while the TUI reconnects to it, which it does on its own,
  after a wait that grows to 5 minutes, as it logs in again to a server that can't check logins
  just now (below). A server without IDLE gets a notification, and its new
  mail comes with each sync. An account whose password can't be had, as when the keychain is
  locked or has none for it, or its `password_cmd` fails, gets one too, and the status bar says
  `no password` beside its name, after any account whose login was refused. It is watched
  again as soon as a login that reads its mail works: a sync's, on its own or with `ctrl+r`,
  or the one made as you open a message that is only on the server, or as you archive. The
  login of a change to mail on the server, as `U`, `s`, `m` and `#` make, doesn't end the wait.
- **A refused login isn't tried again on its own.** When a server refuses an account's login, a
  notification says so once, and the status bar names the account. Syncs on their own then pass
  the account over without logging in, so that a provider that locks accounts after failed
  logins isn't given more. Each still reads the password, from the keychain or the
  `password_cmd`, logging in to nothing, and logs in once it differs from the one refused. A
  read that finds the refused password stands for 30 seconds: messages opened one after
  another, a conversation's too, read it once rather than once each, and a password you change
  outside the TUI is tried by the first login once those 30 seconds are over. `ctrl+r` reads it
  and tries the account again at once, and adding an account has the next login read it again
  too. A read that fails, as with the keychain locked or a `password_cmd` that exits with an
  error, stands for the same 30 seconds, refused or not: what you open or sync in that time
  says why without reading the password again, so a conversation runs a failing `password_cmd`
  once, not once per message; `ctrl+r` and adding an account have the next login read it, such
  as the next message you open. A message the password holds back says why, then that `ctrl+r`
  reads the password again and opens it if it can. Once a login works, the account is watched
  again, and the message you're reading opens by itself, as do the messages of a conversation
  that the password held back; so they do as `ctrl+r`'s sync ends, unless the password still
  can't be read.
  Opening mail doesn't log in with the refused password either: a message that is only on the
  server says the login was refused and that `ctrl+r` tries again, while archived mail, and
  mail the TUI keeps from an earlier fetch, open as ever. Once a login works, `ctrl+r`'s or a
  sync's with the new password, the message you're reading opens by itself, as do the messages
  of a conversation that the refusal held back. Nor does `e`: an account whose login
  was refused is left out of the archive, with nothing saved for it and nothing changed on the
  server, and the archive says the login was refused and which key tries the account again; the
  other accounts of the same `e` are archived as ever. Nor do `U`, `s`, `m`, `#` and `u`: they
  change nothing on the server and write nothing to your vault, and say the login was refused
  and that `ctrl+r` tries again; a `#` refused as it logs in, rather than before, doesn't make
  a vault either, where there was none. A message you open stays unread on the server
  meanwhile, without a word, as marking one read says nothing either. A login refused as you
  open a message, archive or change mail counts too: from then on, the syncs on their own don't
  log in to the account either.
  A server that says the failure is only for now (`[UNAVAILABLE]`), as when its check of
  logins is down, hasn't refused the login: syncs on their own go on trying it, and so do the
  live updates, 30 seconds after the first failure, then after a wait that doubles to 5
  minutes, so the account is watched again soon after the server checks logins, without
  waiting for the next sync. Each try reads the password, as each sync's does. A notification
  says once, however many tries fail, that the server can't check logins just now, and what it
  said; the status bar says `logins down` beside the account's name, after any account whose
  login was refused or that has no password, until a login works, fails another way, or is
  refused: while a try can't reach the server, it says the account is offline instead.
  A login mail-archive can't send, as to a server that doesn't offer `AUTH=PLAIN`, which a
  password outside ASCII needs, or that disables `LOGIN` without it, sends nothing. Its
  notification says the server's configuration is in the way, not a wrong password, and what
  the server would have to offer; the status bar says the account can't be logged in to, and
  opening mail, `e` and the changes to mail say so too. Syncs on their own pass it over all the
  same, and `ctrl+r` tries it again, since a server's configuration can change.
  A username or password holding a character mail-archive can't send, such as a control
  character or a NUL, sends nothing either. Its notification says which, and that syncs on
  their own won't log in to the account until its password changes; the status bar says the
  account can't be logged in to; and opening mail, `e` and the changes to mail say that
  mail-archive didn't send the login, and that a changed password mends it. Either way, what
  the TUI logs of a login it passes over meanwhile says mail-archive couldn't send it, never
  that the server refused it, and the message you're reading opens by itself once a login works.
  Nor does a wrong password go twice as the TUI starts: one login per account goes to its
  server at a time, and one begun meanwhile, such as the message you open, or the change you
  make, while the account's live updates log in, waits for that one's answer; a refusal
  answers both. Keys answer meanwhile, and the message says it is fetching from the server. An
  `e` begun meanwhile waits for that answer before it saves anything, so a refusal leaves the
  account out with nothing saved. That login read the password before you pressed `e`, though,
  so once it is refused, `e` reads the password again, as does a change begun meanwhile: a
  password you changed since, as in the keychain, is the one they go ahead with. Neither a
  change nor an `e` holds the vault while it waits, so another command that needs it, such as
  putting mail back from the vault bin, isn't turned away as busy meanwhile. As you quit, the
  live updates' own login, still waiting its turn, is dropped; a login already sent, or one the
  reader or a job is waiting to send, is still waited for, up to 30 seconds.
  Of the refused password, the TUI keeps only a keyed digest, in memory, while it runs.
- **Up to date.** Every two seconds the TUI looks for changes another process made, such as a
  `mail-archive sync` in another terminal, and shows them, the cursor staying on its message.
- **Never waits.** Syncing, archiving, searching and reading the disk run beside the screen,
  so keys answer at once while they work; what went wrong shows in a notification that says
  why.
- **Fast at any size.** The list reads only the rows it shows, a page at a time, so a folder of
  100,000 messages scrolls as fast as one of 100, and memory doesn't grow with it.
- **Narrow terminals.** Below 100 columns the list shows on its own: `enter` reads the message
  under the cursor in its place, and `esc` goes back to the list. The sidebar hides; `\` shows
  it beside the list or the reader, and hides it again, at any width.
- **Settings** (`,`) shows where the config file, the vault and the app data are, and the
  accounts. The theme, dark or light, and the glyph set apply at once, and are kept in the
  config file as `theme` and `glyphs`:
  - `unicode`, the default: `☁ ▣ ⊘ •`;
  - `nerd`, for a font patched with Nerd Fonts' icons;
  - `ascii`: `S V L .`, for a terminal that draws the others badly.
- **Add an account** from the settings: pick a provider, which fills in its server, and give
  the address and an id. Or give the address and press Look up, beside it, which finds the
  server and fills it in for you to check (see [Server auto-detection](#server-auto-detection));
  it asks nothing until you press it. Each field left empty takes the default `account add`
  gives it, which it shows. The password goes to the keychain; or give a command that prints it
  instead. Test the connection logs in with what you typed, as `account test` does, and saves
  nothing; Add the account writes the config file as `account add` does. `esc` closes the form,
  adding nothing.

| Keys | Does | Name in `[keys]` |
|---|---|---|
| `j`, `↓` / `k`, `↑` | Next / previous message; in the sidebar, the next or previous folder, which opens; in a conversation in the reader, its next or previous message | `next_message`, `previous_message` |
| `pgdn`, `pgup`, `home`, `end` | A page down or up; the first or last message | `page_down`, `page_up`, `first_message`, `last_message` |
| `x`, `space` | Select or deselect the message, or every message of a conversation's row, in the list; of a search's conversation, its matches alone; in Explorer, the group | `select` |
| `enter` | Read the message, in the list: the reader takes the focus, and below 100 columns the list's place. In Explorer, open the group | `open_message` |
| `→` / `←` | Show / hide a conversation's messages below its row, in the list; in Explorer, a group's groups below it, `←` going to its parent once they are hidden | `expand_thread`, `collapse_thread` |
| `enter`, `space` | Show or hide quoted text and the signature, in the reader | `toggle_folds` |
| `1`–`9`, `L` | Open a link, once its full address is shown; list them all. In the reader or the list | `open_link`, `list_links` |
| `o` | Save an attachment, in the reader or the list | `save_attachment` |
| `V` | Show the raw source, in the reader or the list | `view_source` |
| `esc` | Clear the selection; with none, close the search. Below 100 columns, go back from the reader to the list | `clear` |
| `e` | Archive the message or the selection; in Explorer, the selected groups or the one under the cursor; in the sidebar, the folder or account | `archive` |
| `U` | Mark the message read, or unread if it is read, on the server. In the reader or the list | `mark_read` |
| `s` | Star the message, or unstar it, on the server. In the reader or the list | `star` |
| `m` | Move the message to another folder, picked from a list. In the reader or the list | `move` |
| `#` | Delete the message: to the server's Trash, once confirmed. In the reader or the list | `delete` |
| `u` | Undo the last change to a server: a flag, a move or a delete | `undo` |
| `R` | Remove the message from your vault, to the vault bin, once confirmed; twice for the last copy. In the list, the selection if there is one; on a conversation, every message of it, from its row or the thread view, after one question for all of them; of a search's conversation, its matches alone. In the reader or the list | `remove_from_vault` |
| `X` | Export vault mail to one MBOX file or to `.eml` files, after a dialog that asks which and where (`~/Downloads` by default): in the sidebar, the folder, All Inboxes or the view under the cursor; in the list, the selection if there is one, else the message or conversation; in the reader, its message. Mail that isn't in your vault is counted and left out, and no file is ever replaced | `export` |
| `g b` | Show the vault bin: `enter` puts the entry under the cursor back, `p` purges what is due, `P` the whole bin, each once confirmed | `vault_bin` |
| `/` | Search all your mail; in Explorer, the group under the cursor, or whose messages show | `search` |
| `S` | Search the whole folder shown, All Inboxes, or the view shown | `search_folder` |
| `N` | Save a view: the search shown, or a new query | `new_view` |
| `E` | Edit or delete the view shown or under the sidebar's cursor | `edit_view` |
| `ctrl+r` | Sync every account now | `sync` |
| `ctrl+x` | Stop the archive or sync that is running | `cancel` |
| `g i`, `g s`, `g d` | Go to the account's Inbox, Sent or Drafts: `g`, then the second key within a second; the status bar shows the `g` meanwhile. In All Inboxes, the account of the message under the cursor | `go_to_inbox`, `go_to_sent`, `go_to_drafts` |
| `g a` | Go to All Inboxes | `all_inboxes` |
| `z` | Scope: All, Server, Vault | `scope` |
| `v` | Explorer: the folder, All Inboxes or the view shown as a tree of groups, or back to the List | `explorer` |
| `backspace` | Up a level, in Explorer: from a group's messages back to the tree | `explorer_up` |
| `b` | Browse by date, sender or conversation, in Explorer | `browse_by` |
| `d` | Date groups down to days, or back to months, in Explorer | `date_detail` |
| `tab`, `shift+tab`, `h`, `l` | The next or previous pane; the pane to the left or right | `next_pane`, `previous_pane`, `left_pane`, `right_pane` |
| `\` | Show or hide the sidebar | `toggle_sidebar` |
| `,` | Settings: the files, the theme and glyphs, the accounts, and adding one | `settings` |
| `?` | The keys in effect, your changes included | `help` |
| `ctrl+p` | Every action, by name | `command_palette` |
| `q` | Quit | `quit` |

In the sidebar, `enter` opens a folder and `space` folds it. In the search box, and in the
add-account form's fields, every letter types, `j` and `q` included. To change a key, see `keys`
under The config file, below; `open_link`'s keys open link 1, 2 and so on, in their order, so
`open_link = "f1, f2"` makes `f1` open the first link. The TUI ends on SIGTERM and SIGHUP too,
closing the window included, once it has put the terminal back; an archive or sync stops at
its next step first. A terminal that goes away without a SIGHUP, as one the TUI isn't in the
session of, ends it the same way, and the run then ends by SIGHUP. The TUI needs a terminal to
read keys from: with any other standard input, as `mail-archive < /dev/null` or the end of a
pipe gives it, or with none, it starts nothing, a demo included, says so on one line, and exits
with 2. The commands run with any standard input.

Accounts:

```bash
# Add an account. In a terminal it asks for each field, offering defaults
uv run mail-archive account add

# For a custom provider, it first offers to look the address's server up, and offers what it
# finds as the answers (see Server auto-detection, below)
uv run mail-archive account add --email me@example.com

# Or give the fields as options, as a script would. The password is still asked for, hidden,
# and saved in the keychain
uv run mail-archive account add --preset gmail --id personal --email me@gmail.com

# Or have a command supply the password, instead of the keychain
uv run mail-archive account add --preset fastmail --id work --email me@fastmail.com \
    --password-cmd "security find-generic-password -s fastmail-imap -w"

# List the accounts. Passwords never show
uv run mail-archive account list

# Log in to every account's server, or to one, and show its capabilities and folder count.
# Nothing on the server changes
uv run mail-archive account test
uv run mail-archive account test personal

# Remove an account from the config, and its password from the keychain. Mail archived from it
# stays in the vault, and its id is retired (see "Account ids never change", below)
uv run mail-archive account remove personal

# Any command, or the TUI, with detailed logs (see Logs, below)
uv run mail-archive --verbose account list
```

`mail-archive account add --help` lists every option; each one sets the config key of the same
name. Commands exit with 0 on success, 1 on an error, 2 on a usage error and 130 when
interrupted; `send` and `outbox retry` give their own (see Sending mail, below).

Sync:

```bash
# Bring the header cache up to date with every account's folders. Sync only reads the
# server; it never changes anything there
uv run mail-archive sync

# One account, or one folder of it
uv run mail-archive sync --account personal
uv run mail-archive sync --account work --folder INBOX
```

A sync prints each folder where something changed, or that holds messages whose headers can't be
read, then a summary per account; on a terminal it also shows its progress. It exits with 0 when
everything synced, 2 when it finished but an account or a folder failed, 1 when nothing could be
synced, and 130 when interrupted. Ctrl-C leaves the cache consistent, and the next sync carries on
from there.

- **Cheap when quiet.** A folder where nothing changed costs one `STATUS` command. One whose
  flags you changed from mail-archive since, as `U`, `s` and opening a message do, costs an
  `EXAMINE` and a fetch of what changed too, once: the sync reads your change back, with any
  other client's made meanwhile. New mail is fetched as headers only, 500 messages at a time.
  On a server without CONDSTORE, flag changes are picked up by fetching every message's flags
  once an hour.
- **One at a time.** Only one sync of an account runs at once, across the TUI and the command
  line. A second one says a sync is already running and stops.
- **Vault file names follow the flags.** While the server has an archived message, a flag
  change a sync finds, such as one made in webmail, renames the message's vault file to match;
  its bytes never change. If another command is using the vault just then, as an archive does
  while it runs, sync says so and notes the rename in the header cache; the next sync makes it,
  as does the TUI as any of its own jobs ends, after a restart too.
- **Complete sweeps.** A message can only ever show as "only copy" after a complete sweep of its
  account: every folder synced without an error in one run, Trash and Junk included. A failed
  folder, Ctrl-C, or `--folder` never completes one. If such a sync finds mail gone from a folder,
  no message shows as "only copy" until a sweep completes again, since that mail may have moved
  to a folder the sync didn't reach. A folder that drops out of the server's folder list counts
  as gone only once the list has been read again and agrees.
- **Archived mail under another UID.** After a complete sweep, sync matches archived mail it
  can't otherwise place to the server's messages by their bytes: mail without a Message-ID once
  the server renumbers its folder (a UIDVALIDITY change) or another client moves it, and any mail
  on a server that reports new sizes when it renumbers a folder. It fetches each message that
  could be such a copy once, with `BODY.PEEK[]`, so nothing is marked read, records each match
  in the vault's journal, writing no file, and says how many it found. Such mail then shows once,
  in your vault, and archiving its folder doesn't save it again. With nothing to match, it sends
  nothing more.
- **Archived mail gone from the server.** After a complete sweep, sync records in the vault's
  `vault.db` which archived messages it found on no folder, and says how many are now only in your
  vault; one found on the server again, as after a restore, is recorded as back. While another
  command is using the vault, the next complete sweep does this, and the matching above, instead.
- **Headers that can't be read.** Now and then a server describes a message in a way
  mail-archive can't read, or with something it can't store, such as a number too large. Such a
  message still counts as on the server: sync fetches just its size and its header, reads its
  Message-ID from that (on Gmail, it fetches its X-GM-MSGID and X-GM-THRID too), which is
  enough to identify it, and caches only that and what threads it: the header's References,
  In-Reply-To and Date, and on Gmail the X-GM-THRID, Gmail's conversation. So the sweep can
  complete, and a reply among such messages still shows in the conversation it answers, on Gmail
  too. The cache has no subject, sender, arrival date or flags for it. A message that can't be
  read even that far fails its folder, so no sweep completes while it stays on the server.
  - **Asked again daily.** Once a day at most, a sync that has to open the folder anyway,
    because something changed there or its hourly flags fetch is due, asks for those headers
    again, and a message whose headers can be read now gets them. One that still can't be read,
    and was cached by an earlier version of mail-archive, which kept less of it, is fetched as
    above once more, so it joins its conversation without deleting `cache.db`. A sync that
    doesn't open the folder never asks, so a quiet one still costs one `STATUS` per folder.
  - **How you can tell.** Each sync names the folders that hold such messages, with how many.
    When a message's headers are read at last, its folder's count goes down by one, and an INFO
    line in the log names its UID.
  - **In the log.** Each such message's UID is named when the message is first found. After
    that, each daily retry adds one line for the folder, saying how many it read, and one more
    when it fetches again those an earlier version cached, saying how many it filled; a message
    the server still describes in a way mail-archive can't read gets a warning each time it is
    asked for, so once a day. `--verbose` also names each one that sync still can't read or
    store.
- **Gmail.** Sync reads All Mail, Spam and Trash; INBOX and labels are views of All Mail. If
  Gmail's settings hide Spam or Trash from IMAP, sync warns, because it can't complete a sweep
  without them. Turn on "Show in IMAP" for both, in Gmail's settings under Labels.
- **Gmail's folder size limits.** Gmail's "Folder size limits" setting, under Forwarding and
  POP/IMAP, can show each IMAP folder only its newest 1,000, 2,000, 5,000 or 10,000 messages,
  which hides older mail from sync. Leave it at "Do not limit the number of messages in an IMAP
  folder". When All Mail, Trash or Spam shows exactly one of those counts, sync warns, naming the
  folder, and doesn't complete the sweep, even if the folder really holds that many, until its
  count changes. Trash matters as much as All Mail: mail there is still on the server.

Archive:

```bash
# Save every message the last sync found on the server to the vault, as .eml files.
# Nothing on the server changes
uv run mail-archive archive --account work

# One folder, or the mail the server received in a range of days (on or after --after,
# before --before, in your time zone), or both
uv run mail-archive archive --account work --folder INBOX
uv run mail-archive archive --account work --after 2024-01-01 --before 2025-01-01
```

Archive works from the header cache, so run `sync` first; it saves what that sync found. A
message whose headers sync couldn't read has no arrival date in the header cache, so `--after`
and `--before` leave it out; an archive of its account or folder saves it. Each message becomes one
file holding exactly the bytes the server sent, which is read back from the disk and checked as
soon as it is written, before the vault records it. It prints what it saved in each folder, then a summary, and
on a terminal it shows its progress. It exits with 0 when it saved everything, 2 when it finished
but some messages couldn't be saved (it names each one, with the reason), 1 when nothing could be
saved, and 130 when interrupted.

- **Harmless to repeat.** Mail already in the vault is left alone and isn't fetched again, so
  archiving the same account twice saves only what is new. A file in the vault is never
  overwritten, renamed or deleted, even when the server renumbers a folder (a UIDVALIDITY
  change).
- **Mail you removed from your vault is left alone** while the server still has it: the archive
  writes no file for it, says how many it skipped, and says that `mail-archive bin restore ID`
  puts it back while the vault bin keeps it. In the TUI, archiving the message itself saves it
  again (see Mail you removed from your vault, below).
- **One file for the same bytes.** A message whose exact bytes a file of the account already
  holds, in any folder, gets no second file, as when another client moves or copies archived
  mail to another folder. It counts as archived, linked in `vault.db` to that file, which stays
  in the folder it was first archived from. A message that only shares a Message-ID or a size
  with archived mail is saved as its own; so, on Gmail, is one with its own X-GM-MSGID.
- **Picks up where it stopped.** Ctrl-C, a crash or a lost connection leaves the archive to be
  finished: run the same command again and it carries on, without saving anything twice. A file
  is only ever half-written in a folder's `tmp/`, never where your mail is, and the next archive
  removes it. A file a crash left in the vault before the vault recorded it is never written
  again: the next archive that takes its message records it, even if the server has renumbered
  the folder since, and once a sync has seen its message leave the server, the next archive of
  the account records it, whatever it selects. Starting any archive of the account also finishes
  an interrupted one whose messages have since all reached the vault or left the server.
- **One failure costs only itself.** A message the server won't send, or leaves out of its
  reply, fails alone, and so do the messages of a folder whose directory can't be made, such as
  one whose name is too long for a directory; the rest are saved, and a later archive tries the
  failed ones again. A full or read-only disk stops the archive, and so does a vault whose drive
  is disconnected or unmounted while it runs, to be carried on later. A message whose file went missing from
  the vault, and whose bytes the server now sends differently from the ones its record keeps,
  fails every time, so that record is never replaced: restore its file from a backup.
- **Gmail.** Each message is saved once, from All Mail, with its labels recorded in the vault:
  INBOX and labels are views of All Mail. A message whose headers sync couldn't read is saved
  without its labels and date, which its record gets once the header cache has them. `--folder` can only name All Mail itself, by the name
  Gmail gives it in your language. Mail in Trash or Spam isn't archived.
- **Sizes.** Some servers, Gmail among them, report a message size that doesn't match the bytes
  they send. Archive then fetches the message a second time. If the bytes come back the same,
  they are saved as sent, and the log notes it; if only the second fetch's bytes match the size,
  those are saved. If they differ each time and neither matches, the message isn't saved: it is
  named as failed, and a later archive tries it again.
- **One at a time.** While `archive`, `doctor` or `rebuild-index` runs, another of them on the
  same vault says the vault is in use and stops. That lock is on this machine, so the vault is
  for one machine at a time: two machines sharing a vault on a network drive aren't kept apart.
- **Indexed for search.** Once the messages are saved and the archive has said what it did, it
  reads each new file again to index its text for `search`, showing its progress on a terminal,
  without holding the vault's lock. A file it can't read is named, and indexed by the next
  archive or search; if indexing fails, it says why, and the archive and its exit status stand.

Export and import:

```bash
# Write a folder's vault mail to a new MBOX file, oldest first, or what a saved view finds
uv run mail-archive export --mbox ~/Downloads/inbox.mbox --account work --folder INBOX
uv run mail-archive export --mbox ~/Downloads/starred.mbox --view Starred

# Or as .eml files, one a message, named YYYY-MM-DD subject.eml, in a directory made if needed
uv run mail-archive export --eml ~/Downloads/inbox --account work --folder INBOX

# Bring in mail from an MBOX file, such as Google Takeout's, or a directory of .eml files at
# any depth, such as gmail-archiver's emails/; --name names its directory in the vault
uv run mail-archive import mbox ~/Downloads/Takeout/Mail/Inbox.mbox
uv run mail-archive import eml ~/gmail-archiver/emails --name gmail-archiver

# An MBOX written with mboxo quoting, as some older programs write it
uv run mail-archive import mbox old.mbox --mboxo
```

In the TUI, `X` exports the selection, the message or conversation, or, from the sidebar, the
folder or view under the cursor (see the keys, above).

- **Export writes your vault's copies.** Mail that isn't in the vault, server only, is counted
  and left out, never fetched: archive it first. A `.eml` file holds the vault file's bytes
  exactly. The MBOX turns CRLF line endings into LF, as MBOX readers such as Thunderbird and
  Apple Mail expect, and uses mboxrd quoting: a line starting `From `, after any number of `>`,
  gets one more `>`, which reading takes off again. Each message's `From ` line gives the day the
  server received it, in UTC, and its `Return-Path` as the sender, else `MAILER-DAEMON`.
- **Names safe on any disk.** A `.eml` file is named by the day the server received it, in your
  time zone, and its subject, without the characters some file system can't hold
  (`\ / : * ? " < > |`, each made `_`), control or format characters, or dots and spaces at
  either end, and cut to 200 bytes.
- **Never over a file.** An MBOX path that is taken is refused; a taken `.eml` name gets a number,
  `(2)` and so on. The MBOX is written under a temporary name beside its own and linked to it
  once whole, so Ctrl-C leaves no MBOX at all. `export` exits 0 when every message in the vault
  was written, 2 when a vault file couldn't be read (it names each), and 1 on an error.
- **Imported mail exists only here.** It goes into `Local/Imported/<name>/` in the vault (see The
  vault, below), outside any account's directory, one file for the same bytes. It isn't any
  account's mail: the config file needn't list it, and nothing is sent to a server. The TUI's
  lists and search don't show it yet.
- **Dates.** Imported mail has no date of arrival from a server, so it takes the date on its
  MBOX `From ` line (as RFC 4155 writes it, or as Google Takeout does, with a zone), else its
  `Date` header, else the file's modification time.
- **Picks up where it stopped, and adds nothing twice.** An import is a job, journaled in
  `vault.db` before any message is read. Ctrl-C, a crash or a full disk leaves it to be
  finished: run the same command again and it carries on. Each file is written as archived mail
  is, in `tmp/`, flushed and linked into `cur/`, then read back and checked. Importing the same
  file or directory again adds nothing, and an MBOX that has changed since an interrupted import
  is imported afresh, adding only what is new. `import` exits 0 when every message was imported,
  2 when some couldn't be (it names each), 1 when it couldn't finish, and 130 when interrupted.
- **Quoting.** MBOX files come in two quotings that nothing in the file tells apart. Import reads
  mboxrd, which this app writes; `--mboxo` reads the older mboxo, which differs only for a line
  that read `>From ` before it was quoted. A source's hidden files and symbolic links are left
  out, as are empty messages, which it counts.

Archive & delete, to clear mail off the server once the vault holds it:

```bash
# Say what it would do, changing nothing: how many messages aren't in your vault yet, how many
# are, and their size on the server. It only reads from the server
uv run mail-archive archive-delete --account work --folder INBOX --before 2025-01-01 --dry-run

# Archive the folder's mail, check each vault copy against the server's bytes and the disk, then
# take the mail off the server
uv run mail-archive archive-delete --account work --folder INBOX --before 2025-01-01

# Also fetch each message from the server once more, and compare it with its vault copy, first
uv run mail-archive archive-delete --account work --folder INBOX --verify refetch

# The jobs: active ones, and the latest that finished, with their messages at each step
uv run mail-archive jobs
uv run mail-archive jobs resume 3    # carry an interrupted job on
uv run mail-archive jobs cancel 3    # stop it for good, keeping what it did
```

`archive-delete` takes `--account` and `--folder`, and `--after` and `--before` as `archive` does.
It works from the header cache, so run `sync` first. In batches of 200, it archives the messages
the vault doesn't hold yet, exactly as `archive` does, fetches those it holds already, re-reads
each message's vault file from the disk and checks it holds the bytes the server sent, and only
then takes the messages off the server, by UID, confirming with the server that they are gone.
Mail already in your vault is downloaded once more for that check, as is the batch an
interrupted run had downloaded, when the job carries on. Every step is written down in
`vault.db` before the next, so a crash, Ctrl-C or a lost connection loses nothing: run the same
command again, or `mail-archive jobs resume ID`, and it carries on. It exits with 0 when it took
every message off the server, 2 when it finished but some couldn't be (it names each, with the
reason), 1 when nothing could be done, and 130 when interrupted.

- **Where the server's copy goes.** By default, to the server's Trash, where it still counts as on
  the server: the row says "server copy in Trash" until Trash is emptied, and only once a sync
  then finds it nowhere does it read as only in your vault. An account set to
  `server_delete = "expunge"` (see The config file, below) has its mail expunged instead, gone
  for good, which frees quota; each message then reads as only in your vault at once. On Gmail,
  deleting always moves mail from All Mail to Trash, which Gmail empties after 30 days, and
  `--folder` names All Mail.
- **Never without a verified copy.** A message leaves the server only once its vault copy has
  been checked, in the same run, against the bytes the server sent and against the disk. A copy
  that doesn't hold them fails, and its message stays: run `doctor`. So does mail the server
  has changed since it was archived, as some servers rebuild a message's MIME: `archive` never
  fetches mail your vault holds already, so it doesn't save the new bytes. Mail you removed from
  your vault stays on the server too, even when you remove it while a job is open, and the
  command says how many.
- **One server per job.** A job records the host, port and username its account pointed to. If
  you change any of them in the config file while a job is open, `jobs resume` refuses it, since
  its UIDs may name other mail there, and the same command starts a job of its own: point the
  account back, or `jobs cancel` it. Those are only names, and a tunnel or a DNS name can lead
  to another server with none of them changed, so a run also deletes only mail whose bytes it
  fetched itself, in that run, and found in your vault.
- **Never a plain EXPUNGE.** Deletes name their messages by UID: `UID MOVE`, or `UID STORE` and
  `UID EXPUNGE` of those UIDs alone, so nothing another client marked deleted goes with them. A
  server without MOVE or UIDPLUS can't delete that way: `archive-delete` says so and does
  nothing, and `archive` still saves the mail. Expunging needs UIDPLUS.
- **A renumbered folder is left alone.** If the server renumbers the folder (a UIDVALIDITY
  change) during the job, nothing more is deleted from it: its UIDs may name other messages
  now. Sync, then run it again.
- **Cancelling.** Ctrl-C stops it; so does `jobs cancel ID` for a job that isn't running. What
  it archived stays in the vault, and mail it hadn't taken off the server stays there. A delete
  the server refused, or a run cut off while deleting, may leave mail flagged `\Deleted` in
  expunge mode or on a server without MOVE; the command says so, since another mail client's
  expunge could still remove it.

Search:

```bash
# Search the mail the last sync found, and the mail in the vault, offline, newest first
uv run mail-archive search 'from:ines "lunch on friday" -is:read'

# One account, and more than the newest 50
uv run mail-archive search --account work --limit 200 invoice has:attachment

# One message a line, never gathered into conversations, for scripts that read it line by line
uv run mail-archive search --flat invoice
```

Each message found prints on one line: when the server received it, in your time zone, its
account and folder, where it lives, its sender and its subject.

```text
2026-09-24 10:48  work  INBOX  ▣  Ines Moreau  Lunch on Friday?
```

By default, the matches of one conversation print together, indented below a line for the
conversation, as the TUI's list shows its row: when its newest match was received, its account,
who wrote it, how many messages it holds, and its subject. The conversation prints where its
newest match would, so the newest comes first; a message alone in its conversation prints on
its line. The count takes in every message of the conversation, from every folder of the
account, Sent included, and the mail only in your vault, so it can be more than the matches
below it.

```text
2026-09-25 09:30  work  Dana Ruiz, Jade, Priya Nair (3 messages)  Plans for Friday
  2026-09-25 09:30  work  INBOX  ☁  Priya Nair   Plans for Friday
  2026-09-23 18:02  work  Sent   ▣  Jade         Plans for Friday
  2026-09-22 09:15  work  INBOX  ⊘  Dana Ruiz    Plans for Friday
2026-09-24 10:48  work  INBOX  ▣  Ines Moreau  Lunch on Friday?
```

With `--flat`, each match prints on its own line, newest first, and none is gathered.

| Glyph | State | Meaning |
|---|---|---|
| ☁ | server only | On the server at its folder's last sync, with no copy in your vault |
| ▣ | in your vault | In your vault, and on the server too |
| ⊘ | only copy | In your vault, and the last complete sweep found it on no folder of the server, Trash included |
| • | on backup drive | Beside any of them: the backup drive has a verified copy (a later version makes it) |

"In your vault" can carry a note after the subject:

- `[server copy in Trash]`: the server's only copies are in its Trash, which still counts as on
  the server, until Trash is emptied.
- `[server copy unknown]`: the header cache can't tell whether the server still has it. Unknown
  never counts as gone, and search says why on stderr:
  - before an account's first complete sweep, or after a sync of one folder found mail gone: run
    `mail-archive sync`, and the next complete sweep tells;
  - when the server may hold it under another UID that nothing ties to the copy. That happens
    after the server renumbers a folder (a UIDVALIDITY change) and reports another size for a
    message, and to mail without a Message-ID once it leaves the UID it was archived from: when
    the server renumbers its folder, or another client moves it. Each full sync fetches the
    messages that could be such a copy, once, and links the one that holds its bytes, so it
    shows once, in your vault. It stays unknown while the server holds a message like it that
    sync doesn't fetch, as one of any size in another folder after its own folder was
    renumbered, or one the server wouldn't send.

  Mail archived by an earlier build of mail-archive may have been read with another Message-ID:
  before relying on these states, delete `cache.db`, sync again, and run
  `mail-archive rebuild-index`. Deleting `cache.db` drops any vault file renames noted in it and
  not yet made (see Vault file names follow the flags, above): those files keep their old flag
  letters until their messages' flags next change, and `doctor` doesn't look for such names yet.

Every term must match. A term matches inside words, and ignores case and accents: `cafe` finds
"Café", and `isket` finds "Brisket".

| Term | Matches |
|---|---|
| `word`, `"a phrase"` | Anywhere: the subject, the sender's and recipients' names and addresses, and the body of archived mail |
| `from:x`, `to:x`, `subject:x` | In that field; `to:` covers Cc too. The value can be a quoted phrase: `from:"Ines Moreau"` |
| `from:me`, `to:me` | From, or to (To or Cc), one of your addresses: each account's `email` in the config file, and each retired account's, as `vault.db` recorded it when the account was removed |
| `has:attachment` | Mail with an attachment |
| `is:unread`, `is:read`, `is:starred` | Its flags; for mail only in your vault, the flags in its file's name |
| `is:needs-reply` | Mail to you, not from you, outside Junk and Trash, with no later message from you in its conversation: your reply in Sent counts, archived or not, and so does one since deleted, or one only in your vault, but never a draft |
| `state:server`, `state:vault`, `state:only`, `state:backup` | Where it lives (above). `-state:server` is everything in your vault |
| `in:FOLDER` | A folder, by name in any case. `inbox`, `sent`, `drafts`, `trash`, `junk` or `spam`, `archive` and `all` also name the folder of that use, and on Gmail a label: `in:inbox`, `in:receipts` |
| `after:YYYY-MM-DD`, `before:YYYY-MM-DD` | By the day the server received it, in your time zone; `after:` includes its day, `before:` doesn't |
| `after:30d`, `before:2w`, `after:6m`, `before:1y` | The same, by the day that many days, weeks, months or years before today: `after:0d` is today |
| `-term` | Leaves out what the term matches |

- **Quote the query in the shell** when it holds spaces or quotes, as above. Otherwise the shell's
  words are joined with spaces, so `mail-archive search from:ines -is:read` works too.
- **Retired accounts** (see Account ids never change, below) are searched through your vault
  alone: their archived mail is found, and nothing else of theirs, since nothing logs in to a
  server the config file no longer names. Adding an account again under a retired id brings its
  server's mail back to search. A retired account's address is still yours in `from:me`, `to:me`
  and `is:needs-reply`, as `vault.db` recorded it when `account remove` retired the account; one
  retired by an earlier version has no address recorded, so its mail is yours only where another
  account's address is on it.
- **Short terms.** A term of one or two characters is too short for the index: it matches
  subjects, names and addresses, but not bodies.
- **Bodies.** The text of archived mail is searched, its HTML parts converted to text included,
  and so is the text of any message the TUI's reader has opened. A message's parts are read
  100 levels deep, and a message nested too deeply to read at all is searched by its headers.
  Before it searches, search indexes any archived mail not indexed yet, as after the header
  cache was deleted, and again any indexed by an earlier version from its plain-text parts
  alone; if that fails, it says why, and searches anyway. Then it puts the mail only in your
  vault that it indexed into its conversations, as the TUI does once it has indexed: once a
  sync has swept the account, or at once for a retired one.
- **Speed.** On an Apple Silicon Mac, most searches over 50,000 messages take a few
  milliseconds: a search reads mail newest first and stops once it has a page, or starts from
  the matches of a rare word. A rare term of two letters, or a common word with a filter that
  matches little, such as a folder that holds few messages, reads every message instead, and
  can take far longer: 45 to 90 ms over 50,000 messages, nearly half of them only in your vault.
- **Mistakes are errors.** A word with a colon after letters, such as `re:lunch`, is an
  operator, so one that doesn't exist is an error; put it in quotes to search for the text. An
  error says what is wrong and where, and exits with 2.
- **A vault on a drive that isn't connected or mounted** can't say what it holds, so search
  refuses rather than show archived mail as server only, as when a mount point that
  `/etc/fstab` lists is there, empty, while its drive isn't mounted.
- On a terminal, search also prints the legend and when each account's last complete sweep was,
  to stderr. It exits with 0 whether or not anything matched.

Check and repair the vault:

```bash
# Re-read every file in the vault, and check it against the vault's records: report files that
# are missing, whose bytes have changed, or that the records don't know. Nothing changes
uv run mail-archive doctor

# Rebuild the vault's records (vault.db) from the files, such as after vault.db was lost
uv run mail-archive rebuild-index
```

`doctor` exits with 0 when it finds no problem and 2 when it finds one; it lists each file by its
path in the vault, and a folder directory renamed since in letter case. Files that an
interrupted archive left in a folder's `tmp/` are mentioned, but aren't problems. A directory or
a file it can't read, as one you may not read, is a problem too: it names it, with why, and
checks the rest of the vault and the bin. The files `vault.db` records in a directory it can't
read are neither checked nor counted as missing, and it says how many there are. The vault bin
is left out of the check, and listed after it, entry by entry (the first 20), with any of its
files that are missing, changed or unknown to `vault.db`, any directory in it that can't be
read, any entry that can't be looked at, as in a directory you may not read, and any entry no
bin command settles (see The vault bin, below), which are problems of the bin's. Each of those
is named with why: what can't be read or looked at, or what stands in the way.

`rebuild-index` re-derives each file's record from its name, its place and its bytes, and keeps
what those can't tell from the record it had: when it was archived, its size and date on the
server, its Gmail id, conversation id and labels. It never deletes a record, and never replaces
the record of what the server sent:

- a file whose bytes changed keeps the checksum of the bytes the server sent, so `doctor` still
  reports it;
- a file that is gone keeps its record, marked missing; the record is whole again once the file
  is back, and the next archive fetches the message again if the server still has it;
- a file moved to another folder's `cur/`, under the same name, takes its record along;
- a folder directory renamed only in letter case keeps its records, which take the new name.

It then records again each entry of the vault bin that `vault.db` doesn't have, from the record
beside its file, and says how many (see The vault bin, below).

Anything that isn't a vault file is left out and named. A directory under `Maildir/` it can't
read, as one you may not read, stops it with an error before it changes anything, since it can't
tell a file there from one that is gone. The ids of removed accounts (see Account ids never
change, below) are kept only in `vault.db`, so the files can't give them back: it names each
account whose mail the vault holds that the config file doesn't list, and says how to retire its
id again, which is to add the account with the server and user name its mail came from, then
remove it. It exits with 0 when every file was indexed, every record's file is there, unchanged,
every entry of the bin was recorded again, and every account is listed or retired, and with 2
otherwise. The files themselves never change.
A vault whose `vault.db` is missing refuses every other command until `rebuild-index` has run;
then the next archive of each account, whatever it selects, fills in what the files couldn't
tell from the header cache's row for each message, with nothing fetched, for mail that has left
the server since too. After a UIDVALIDITY change the cache keeps no old row for a message it
found again under a new UID: the next archive of its folder finds it by its bytes, fetching it
once, and fills in its record then.

If `vault.db` can't be read at all ("file is not a database"), the commands say so: move it
aside, such as by renaming it `vault.db.broken`, and keep it, since it may still hold records the
files can't give back, then run `rebuild-index`.

### The vault bin

Nothing leaves the vault by accident. What leaves it waits in `.bin/` in the vault, for
`bin_retention_days` (30 by default, see The config file, below), then is purged for good:

- mail you remove from the vault (`R` in the TUI: a message, a selection or a conversation),
  with its record;
- copies of mail you delete (`#` in the TUI) that was fetched to be read but never archived;
- later, superseded draft revisions.

Each entry keeps the path it had in the vault, below a directory of its own:
`.bin/12/Maildir/work/INBOX/cur/1700000001-5:2,S.eml`.

Beside it waits the entry's record, `.bin/12/.entry.json`: what `vault.db` holds of the entry,
as plain JSON, flushed to the disk before the entry counts as in the bin. If `vault.db` is lost,
`rebuild-index` records each entry again from its record, under its id, so `bin list`,
`bin restore` and `bin purge` take it as before, and it is purged by when it was removed. Its
removal is recorded again too, so no archive saves its mail again meanwhile (see Mail you
removed from your vault, below).

- A restore of an entry recorded so puts its file back with its record as it was, but doesn't
  link the archive journal to it again, since the journal went with the old `vault.db`.
- An entry whose record can't be read isn't recorded again: `rebuild-index` names it, `doctor`
  lists its files as unknown to `vault.db`, and nothing deletes them.
- An entry an earlier version made gets its record from the next command that changes the bin,
  `bin restore` or `bin purge`, or from the TUI's next change to it; `bin list` and `doctor`
  only read.

`g b` in the TUI shows the bin, puts an entry back and purges it (see The TUI, above). The
commands below do the same from another terminal:

```bash
# What the bin holds, oldest first: each entry's id, when and why it was removed, its size,
# when it may be purged, and who its message is from and its subject. Nothing changes
uv run mail-archive bin list

# Put an entry back where it was, byte for byte, with its record
uv run mail-archive bin restore 12

# Delete what was removed 30 days ago or more (bin_retention_days), or at least D days ago;
# --older-than 0 empties the bin
uv run mail-archive bin purge
uv run mail-archive bin purge --older-than 7
```

- `bin restore` refuses, and changes nothing, while the vault holds the message again, as after
  it was archived again: the vault keeps one file for the same bytes. Another file counts only
  while it holds those bytes on the disk: once it has been rewritten to other bytes, as another
  program could rewrite it, or deleted, `bin restore` puts the bin's copy back, and `doctor`
  lists that other file as changed or missing. While it can't be read to tell, as in a folder
  you may not read, `bin restore` refuses and names it.
- The TUI purges the bin as it starts, for a few seconds at most, and says what it deleted;
  while another command uses the vault, it waits for the next start. `bin purge` exits with 0
  when it deleted every entry due, and 2 when one couldn't be, or its delete couldn't be
  flushed to the disk, which it names.
- Only the purge deletes a file of the vault's, and only below `.bin/`: it never follows a
  symbolic link there, and leaves anything else alone. An entry's record goes with the entry,
  once it is purged or put back. On the bin screen, only `p` and `P` ask to purge, each after
  its question.
- An entry a crash or an error left half-moved, half-restored or half-purged says which, in
  `bin list` and on the bin screen; the next `bin restore` or `bin purge`, and the bin screen's
  `p` and `P`, settles it first. A half-moved entry's move is finished or undone. A half-purged
  entry is held back instead, while its file is whole: nothing but a purge deletes it, and
  `vault.db` records that it was held back so, whichever command settled it, such as `R` or a
  `bin restore` of another entry. Until it is purged or put back, `bin list`, the bin screen and
  `doctor` say it was "held back when its purge was cut short", each purge says a purge that
  was cut short had left it, and `bin restore ID`, or `Enter` on the bin screen, puts it back
  and says its file was held back rather than deleted. The bin screen still won't put a
  half-moved entry back, since settling that can take it out of the bin; `mail-archive doctor`
  lists both kinds, each with what the next bin command does with it: it finishes or undoes a
  move, holds back a purge whose file is whole, and ends one whose file has gone.
- A purge whose delete can't be flushed to the disk, as on a failing drive, says so: the file was
  deleted, but the delete may not last until its directory is flushed, and the next bin command
  finishes the purge. Until then, `bin list`, the bin screen and `doctor` say the entry was
  "left mid-purge", as they say of one a crash left so. Whichever command finishes a purge cut
  short after its delete, by a crash or by such a flush, names the entry: `bin purge`,
  `bin restore`, and the TUI's purge, `Enter` on the bin screen and `R`.
- No bin command settles a half-moved or half-restored entry whose file is in the bin and at its
  path both, nor a half-restored one whose file is back with other bytes, or whose message
  `vault.db` records again, as after it was archived again: each stays as it is. `doctor` says
  which, and counts it as a problem.
- An entry whose place can't be looked at, as in a directory you may not read, or on a failing
  disk, can't be settled: it stays as it is until it can be. `doctor` counts it as a problem and
  names what can't be looked at, and `bin restore` refuses it.
- `R` on a message whose own removal was cut short finishes that removal and says the message is
  removed, naming the entry that puts it back, rather than asking you to ask again.

### Mail you removed from your vault

Each removal is recorded in the vault's `vault.db`, so that no archive saves the mail again
behind your back while the server still has it:

- An archive of a folder, of an account or of a date range, from the TUI or with
  `mail-archive archive`, leaves it alone: it writes no file for it, and says how many messages
  it skipped so.
- **Archiving the message itself brings it back**: `e` on the message, or on rows you picked, in
  the TUI saves it again, byte for byte, and forgets the removal, so archives of its folders take
  it again from then on. `mail-archive bin restore` forgets the removal too, since the file is
  back in the vault.
- A file that held the message for several folders is recorded for every copy it stood for, and
  one archive by hand brings all of them back.
- The record outlives the purge of the file from the bin, so mail removed long ago isn't saved
  again either. It lives in `vault.db`, so it comes along when the vault is copied or moved; a
  `vault.db` that was lost and rebuilt from the files has the records of removals whose files
  are still in the bin, from the record beside each one (see The vault bin, above), and no
  record of older ones, since nothing else can give them back.

### The deleted-mail bin

Every delete you make (`#` in the TUI) is written down in the vault, in `vault.db`'s
`deleted_mail` table, whether or not your vault has a copy: which account and folder the mail
came from, its UID there, who it was from and its subject, when it went, and the folder and UID
the server gave it in Trash. So a delete is never silent, and the mail can be found again in the
server's Trash while the server keeps it. The copy of the bytes, for mail that was never
archived, is an entry of the vault bin above, which `bin restore` can put back. `u` in the TUI
undoes the last delete, and the row then says it was undone rather than disappearing.

### Sending mail

mail-archive sends mail through SMTP servers you list under `[[smtp_servers]]`, from the
addresses you list under `[[identities]]` (see The config file, below). Until compose comes to
the TUI (#19), `send` sends a message you wrote as an `.eml` file, so you can try sending first:

```bash
# Save an SMTP server's password in the keychain, unless it has a password_cmd
uv run mail-archive smtp password work

# Send a message: its From must be an identity's address
uv run mail-archive send ~/Desktop/lunch.eml

# What waits in the outbox, and what to do with it; --all lists the sent mail too
uv run mail-archive outbox list

# Send a message that failed, or wasn't sent, at once; or file one that went
uv run mail-archive outbox retry 3

# Cancel a message that wasn't sent: its file goes to the vault bin
uv run mail-archive outbox discard 3
```

- **The outbox comes first.** Each message is saved in the vault before it goes, in its
  identity's account's outbox, `Local/<account>/Outbox/` (see The vault, below), and stays there
  once it has gone, as your vault's copy of it. A message without a Message-ID or a Date gets
  one, and every line ends with CRLF; after that its bytes never change.
- **Undo send.** It waits `undo_send_seconds`, 15 by default, counting down; Ctrl-C cancels it,
  and it waits in the outbox, unsent, for `outbox retry` or `outbox discard`. A run that is
  killed while counting down leaves it the same way: nothing sends it unless you say so.
- **Sending.** Over TLS from the start (port 465) or STARTTLS (port 587), which the server must
  offer, with the certificate checked. Bcc recipients get the message, but no Bcc field goes
  out; the Sent copy and the vault's keep it. If a recipient is refused, no one gets it.
- **Retries.** A failure before the message was handed over that may pass, such as a server
  that can't be reached or answers `4xx`, is tried again after 5, 10 and 20 seconds; then the
  message waits, failed, for `outbox retry`. A refusal, such as a wrong password, isn't tried
  again.
- **Never twice by itself.** A message is recorded as sending before each attempt, and as sent
  once the server says 250. If mail-archive stops, or loses the connection, while the message is
  on its way, it may have been sent: `outbox list` says so, and only
  `outbox retry <number> --resend` sends it again. The outbox holds a message once, sent or
  not: sending one file twice by mistake is refused, by its Message-ID, or, for a file without
  one, which gets a new one each time, by its bytes, unless the first was discarded. To send it
  again on purpose, change its Message-ID, or, if it has none, any of its text.
- **Filing.** Once sent, the message is added to the account's Sent folder, the one the server
  marks `\Sent` or one named Sent, as it was staged, Bcc and all, on a connection of its own.
  Gmail files what its own SMTP server (`smtp.gmail.com`) sends for a Gmail account itself, so
  then nothing is added; sent through any other server, it is added to Sent Mail. If filing
  fails, `outbox retry` tries it again, and never sends the message again.
- **Exit codes.** `send` exits 0 once the message is sent and filed; 1 if it wasn't sent, or
  may have been, as when the connection was lost or Ctrl-C stopped it while it was on its way
  (the message says which, and so does `outbox list`); 2 if it was sent but not filed; and 130
  only if Ctrl-C cancelled it during the countdown. `outbox retry` exits as `send` does.
- **The demo.** With `--demo`, a send sink records the message instead of sending it, and the
  demo's work account files it in its own Sent folder; the demo's identity is
  `robin.ashdown@fennick.test`.

---

## Configuration

### The config file

Accounts and settings live in one TOML file, on macOS and Linux alike:

```text
$XDG_CONFIG_HOME/mail-archive/config.toml     when XDG_CONFIG_HOME is set
~/.config/mail-archive/config.toml            otherwise
```

`account add` creates it with mode 0600, as the TUI's settings do, and every command warns if
other users can read or change it. You can also edit it by hand. `account add`,
`account remove` and the TUI's settings and add-account form keep your comments and layout, and
a mistake is reported with the file, the key and the problem:

```text
mail-archive: error: /Users/me/.config/mail-archive/config.toml: accounts[1].port: must be from 1 to 65535, not 0
```

An example:

```toml
# Where archived mail goes.
vault = "~/MailArchive"
prefer_html = false      # the reader shows the plain text when a message has both
body_cache_mb = 500      # how much fetched mail the On Demand cache keeps
sync_minutes = 5         # how often the open TUI syncs every account
bin_retention_days = 30  # how long the vault bin keeps what leaves the vault
mark_read_on_open = true # opening a message marks it read on the server
theme = "light"          # the TUI's settings (,) set these two
glyphs = "ascii"
thread_order = "oldest"  # a conversation's messages, oldest first
undo_send_seconds = 15   # how long mail you send waits, so you can still cancel it

[[accounts]]
id = "personal"          # permanent: it names this account's folders in the vault
name = "Personal"
email = "me@gmail.com"
color = "#e5739a"
host = "imap.gmail.com"
port = 993
tls = "implicit"
username = "me@gmail.com"

[[accounts]]             # only id, email and host are required
id = "work"
email = "me@work.example"
host = "mail.work.example"
tls = "starttls"
password_cmd = "security find-generic-password -s work-imap -w"
server_delete = "expunge" # archive-delete expunges, rather than moving mail to Trash

[[smtp_servers]]         # for sending (see Sending mail); identities can share one
name = "work"
host = "smtp.work.example"
tls = "starttls"         # port 587; implicit TLS, the default, is port 465
username = "me@work.example"

[[identities]]           # an address you send from
email = "me@work.example"
name = "Jade Naaman"     # the display name in From
reply_to = "team@work.example"
account = "work"         # its outbox and Sent folder are this account's
smtp_server = "work"

[keys]                   # the names are in the table under The TUI, above
next_message = "n, down" # replaces j and the down arrow
go_to_sent = "g t"       # a chord: g, then t within a second
```

| Key | Meaning | Default |
|---|---|---|
| `vault` | The vault directory: an absolute path, or one that starts with `~`. It must be new or empty the first time you archive, and the directory above it must exist (see The vault, below) | `~/MailArchive` |
| `prefer_html` | `true` to have the reader show a message's HTML part, converted to text, rather than its plain text, when it has both | `false` |
| `body_cache_mb` | How much mail fetched for the reader the On Demand cache (`bodies/`, under The header cache) keeps, in megabytes, from 0 to 1,000,000; the least recently read goes first | `500` |
| `theme` | The TUI's theme: `dark` or `light` | `dark` |
| `glyphs` | The TUI's glyphs for where mail lives: `unicode`, `nerd` (for a font patched with Nerd Fonts' icons) or `ascii` | `unicode` |
| `thread_order` | How a conversation's messages run, in the reader and below its row in the list: `"oldest"` first or `"newest"` first | `"oldest"` |
| `accounts[].id` | Up to 64 lowercase letters, digits and hyphens, starting with a letter or digit, and unique. It names the account's folders in the vault, so it can't change once mail is archived: see Account ids never change, below. `imported` is reserved | required |
| `accounts[].name` | The name the app shows | the id |
| `accounts[].email` | The account's address | required |
| `accounts[].color` | The account's color, as `#rrggbb` | one of six, chosen by the id |
| `accounts[].host` | The IMAP server, with no spaces, `/` or control characters | required |
| `accounts[].port` | The IMAP port | 993, or 143 with STARTTLS |
| `accounts[].tls` | `implicit` (TLS from the start) or `starttls`. Unencrypted IMAP isn't offered | `implicit` |
| `accounts[].username` | The IMAP login, with no control characters or line breaks | the email address |
| `accounts[].password_cmd` | A command that prints the password (see Passwords) | none: the keychain |
| `accounts[].server_delete` | Where `archive-delete` puts the server's copy of mail it has archived and verified: `"trash"`, the server's Trash, where it still counts as on the server until Trash is emptied; or `"expunge"`, gone for good, which needs UIDPLUS. On Gmail, deleting moves mail to Trash either way | `"trash"` |
| `sync_minutes` | How often the open TUI syncs every account, in minutes, from 1 to 1,440. New INBOX mail comes sooner, through IDLE | 5 |
| `bin_retention_days` | How many days the vault bin (`.bin/` in the vault) keeps what leaves the vault before it is purged, from 1 to 36,500 (see The vault bin) | 30 |
| `mark_read_on_open` | `true` to set `\Seen` on the server for each message you open in the TUI, as other mail clients do; `false` leaves the server alone, and `U` is then the only thing that marks mail read | `true` |
| `undo_send_seconds` | How long a message waits in the outbox before it is sent, in seconds, from 0 to 300, so that you can still cancel it (see Sending mail) | 15 |
| `smtp_servers[].name` | Up to 64 lowercase letters, digits and hyphens, starting with a letter or digit, and unique. Identities name the server by it, and its password is saved in the keychain under `smtp:<name>` | required |
| `smtp_servers[].host` | The SMTP server, with no spaces, `/` or control characters | required |
| `smtp_servers[].port` | The SMTP port | 465, or 587 with STARTTLS |
| `smtp_servers[].tls` | `implicit` (TLS from the start) or `starttls`, which the server must offer. Unencrypted SMTP isn't offered | `implicit` |
| `smtp_servers[].username` | The SMTP login | required |
| `smtp_servers[].password_cmd` | A command that prints the password (see Passwords). A `password` key is refused: passwords never go in this file | none: the keychain |
| `identities[].email` | The address you send from: a message's From must be it. Each identity's is its own, whatever the letter case | required |
| `identities[].name` | The display name that goes with it in From, with no control characters or line breaks | none |
| `identities[].reply_to` | Where replies should go, for the Reply-To that compose (#19) adds | none |
| `identities[].account` | The id of the account it belongs to: its mail waits in that account's outbox, and is added to that account's Sent folder. Removing the account removes its identities too, and warns of mail its outbox holds that wasn't sent or filed, which waits, unsendable, until the account is added again | required |
| `identities[].smtp_server` | The name of the SMTP server it sends through | required |
| `keys.<action>` | The keys for a TUI action, which replace its own: one key, such as `"n"`, `"?"`, `"ctrl+r"`, `"escape"` or `"f5"`, or a chord of two with a space between, such as `"g t"`, with commas between several. A key you give is taken from any other action that had it, and a key that starts a chord can't also stand alone | the built-in keys |

An unknown key is an error, so a misspelled setting is reported rather than ignored. Under
`[keys]`, the TUI says at the start, in a notice, which actions it doesn't know, such as
`reply` before Phase 4 adds it, and which keys it can't read; it leaves those out.

### Provider presets

`--preset` fills in the server. Every preset uses implicit TLS on port 993.

| Preset | Server | Notes |
|---|---|---|
| `gmail` | `imap.gmail.com` | Needs an app password |
| `icloud` | `imap.mail.me.com` | Needs an app-specific password. The login is the part of the address before the `@` |
| `fastmail` | `imap.fastmail.com` | Needs an app password |
| `yahoo` | `imap.mail.yahoo.com` | Needs an app password |
| `forward-email` | `imap.forwardemail.net` | Needs the password generated for the alias |
| `custom` | You give it | The default. You also choose the TLS mode and port |

### Server auto-detection

For an address whose provider has no preset, `account add` in a terminal and the TUI's
add-account form can look its IMAP server up. Each asks first, naming what it will ask, and
looks nothing up unless you say yes or press Look up; give the server yourself to skip it. It
tries, in order, until one finds the server:

1. the Mozilla ISPDB, `https://autoconfig.thunderbird.net/v1.1/<domain>`;
2. the provider's own `https://autoconfig.<domain>/mail/config-v1.1.xml`;
3. the DNS SRV record `_imaps._tcp.<domain>`;
4. the domain's MX records, when they point to Gmail, iCloud, Fastmail or Forward Email, which
   gives that preset's server.

Only the domain is sent, never the address. A look-up gives up after waiting 5 seconds to
connect, for a DNS answer, or for the next part of an HTTPS answer. That bounds each wait, not
the whole look-up: a server that keeps sending a little at a time can hold one for as long as
it keeps on, and until it ends the add-account form can't test or add the account. HTTPS
look-ups check the certificate and follow no redirect. What it finds fills in the answers for
you to check, and nothing is saved until you add the account. A script's `account add` and a
`--demo` run look nothing up.

### Passwords

Passwords never go in the config file. Each account's password comes from one of two places:

- **The keychain**, unless the account has a `password_cmd`. `account add` asks for the password
  with a hidden prompt, and the TUI's add-account form in a field that shows dots, and saves it
  in the macOS Keychain, or the Secret Service on Linux, under the service `mail-archive` with
  the account id as the account name.
- **A `password_cmd`**: a command that prints the password, such as
  `security find-generic-password -s work-imap -w`. It runs without a shell, so pipes and
  `$VARIABLES` are passed to it as plain text; write `sh -c '...'` if you want a shell. It must
  print only the password, on one line, within 30 seconds. Its output is never shown or logged,
  even when it fails.
  - One line ending at the end, LF or CRLF, is removed, and nothing else is. A space or other
    white space at either end, such as U+00A0 (Option-Space on a Mac), is part of the password.
  - Output that is empty, or only white space once that line ending is removed, is an error
    that says the command printed nothing.

An SMTP server's password comes from the same two places: its `password_cmd`, or else the
keychain, under the service `mail-archive` with `smtp:<name>` as the account name, apart from any
account's. `mail-archive smtp password <name>` asks for it, hidden, and saves it there. An SMTP
login goes only over TLS, and its username and password must be ASCII.

A username and password in ASCII log in with IMAP's `LOGIN`. If either holds a character outside
ASCII, such as `é` or `日`, both go with `AUTHENTICATE PLAIN` instead, in UTF-8, which the server
must offer (`AUTH=PLAIN`). They go that way too when the server disables `LOGIN`, announcing
`LOGINDISABLED` once TLS is up. If the login needs `AUTH=PLAIN` and the server doesn't offer it,
the login fails and says why.

### Logs

Logs go to the `logs/` folder of the app data directory:

| Platform | App data directory |
|---|---|
| macOS | `~/Library/Application Support/mail-archive/` |
| Linux | `~/.local/share/mail-archive/` |
| Either, with `XDG_DATA_HOME` set | `$XDG_DATA_HOME/mail-archive/` |

- A new log file starts each day, and old ones are deleted after 7 days.
- Every email address is replaced by a salted hash such as `<addr:1a2b3c4d>`, so a log can be
  shared without the addresses in it. The same address always gets the same hash on one
  machine. The salt is the file `log-salt` in the app data directory, outside `logs/`.
- `--verbose` logs in more detail (DEBUG), with addresses as they are.
- Passwords and message contents are never logged, even with `--verbose`.
- A folder name or a message from the server, in a log line, has each line break replaced with a
  space and its control characters removed, so a server can't forge a line of the log.
- The app creates the app data directory and `logs/` so that only you can open them.

### The header cache

`mail-archive sync` keeps its cache in the same app data directory:

| Path | What it holds |
|---|---|
| `cache.db` | Each account's folders and the headers of their messages: senders, subjects, dates, flags and Gmail labels; only the size and Message-ID of a message whose headers can't be read. The sha256 of each message sync fetched to match archived mail by its bytes, so it never fetches one twice. The search index over them and over the text of archived mail, with the headers of each archived file. The index takes about four times the text it holds: for generated mail, about 70 MiB for the bodies of 30,000 archived messages and 20 MiB for the headers of 50,000; long real mail takes more. The TUI's state on this machine: the scope switch, the folder you last used in each account, All Inboxes or the saved view you left it in, and Explorer's mode and place in each folder, in All Inboxes and in each saved view, as you left them. SQLite, in WAL mode |
| `bodies/` | The On Demand cache: each message the reader fetched from a server, one file each, named by a hash, readable by you alone. The least recently read go first once it holds `body_cache_mb` (500 MB by default). It is never a vault copy: mail only here is server only |
| `locks/<account>.lock` | One empty file per account, which a running sync locks so that no second sync of that account starts |
| `locks/vault-<id>.lock` | One empty file per vault, which `archive`, `doctor` and `rebuild-index` lock while they run |

The cache is disposable. Deleting `cache.db` loses nothing but time, and any vault file renames
noted in it and not yet made: the next sync fetches every
header again, and the TUI as it opens, or the next archive or search, indexes the vault's mail
again, which puts mail only in your vault back in its conversations once a sync has swept the
account, on Gmail by the conversation id the vault keeps for it (see Conversations, above);
the TUI opens in All until you pick another scope, and each folder in the List. It never holds
message bodies, only the search index of their words, and it isn't the vault.
A vault file whose rename goes with it keeps its old flag letters until its message's flags next
change (see Vault file names follow the flags, above), and `doctor` doesn't look for such names
yet.
Deleting `bodies/` loses nothing either: the reader fetches that mail again when it is opened.

### The vault

The vault is where your mail is kept: `~/MailArchive` unless the `vault` key says otherwise. It
can be on an external drive. Unlike the header cache, it is not disposable.

```text
~/MailArchive/
├── .mail-archive-vault        says the directory is a vault: its format and its id
├── vault.db                   the vault's records (SQLite)
├── .bin/<id>/                 an entry of the vault bin (see The vault bin, above): its file,
│                              under the path it had, and beside it .entry.json, its record
├── Local/
│   ├── Imported/<source>/     mail you imported (see Export and import, above), a Maildir for
│   │   └── cur/               each source: L<first 16 hex digits of its sha256>:2,.eml
│   └── <account>/Outbox/      mail you sent from the account's identities, staged before it
│       └── cur/               went and kept after (see Sending mail, above): L<hash>:2,S.eml
└── Maildir/
    └── <account>/
        └── <folder>/          one directory per level of the folder's name
            ├── cur/           the messages: <uidvalidity>-<uid>:2,<flags>.eml
            ├── new/           always empty
            └── tmp/           a file only while it is being written
```

- **One plain file per message.** Each `.eml` file holds exactly the bytes the server sent, CRLF
  line endings included, so it opens in Mail.app, Quick Look previews it, and `grep -rl` finds it.
  The name ends in the message's flags, using only the letters `D F P R S T` (draft, flagged,
  forwarded, replied, seen, deleted), in that order. A program on Windows would write `;`
  instead of `:`, and the vault reads both.
- **Written safely.** A file is written in `tmp/`, kept out of the system's memory cache, and
  flushed to the disk itself (on macOS with `F_FULLFSYNC`); then it is linked into `cur/`, which
  never replaces a file, and `cur/` is flushed too. It is read back from the disk and checked
  against the bytes the server sent before `vault.db` records it, so a disk that lost or changed
  them is caught. So `cur/` never holds half a message, even after a crash.
- **Folder names.** A folder's name becomes nested directories, split where the server's
  hierarchy delimiter is, such as `/` or `.`. In each level, `%`, `\`, `:`, `*`, `?`, `"`, `<`,
  `>`, `|`, `/`, control characters, the invisible characters that reorder or break lines, and a
  leading `.` are written as `%XX` (their UTF-8 bytes in hex), as is the first letter of a level
  named `cur`, `new` or `tmp`. So a folder named `A:B` is the directory `A%3AB`. A level too
  long for a directory name once encoded can't be archived, and archive names its messages as
  failed: over 255 bytes, or 255 bytes decomposed (HFS+ keeps names decomposed, and a copy of
  the vault on Linux keeps them so), or 255 decomposed characters, as HFS+ counts. Every level
  is a directory of its own: the vault never writes through a symbolic link, and doctor and
  rebuild-index don't look through one.
- **Folders that differ only by case.** macOS's disks usually treat `Work` and `work` as one name,
  so when a server has both, the second gets a directory with each of its letters written as
  `%XX`, such as `%77%6F%72%6B`. The same goes for names that differ only in Unicode
  normalization, or by an invisible character that HFS+ ignores. Which directory each folder has
  is recorded in `vault.db`; it changes only when you rename a directory in letter case and
  `rebuild-index` records the new name. After `vault.db` is lost, `rebuild-index` records each
  directory as its name reads, which a disk may have rewritten, and the next archive gives it to
  the server folder its files came from: each file's name holds the UIDVALIDITY and UID it was
  fetched under, and the header cache knows each folder's messages by those, with their
  Message-IDs, weighing every file so that one odd message doesn't decide. A folder whose files
  those aren't gets a directory of its own, so mail is never counted as archived from another
  folder's files by their names, only by their bytes; a directory no listed folder's messages
  match stays as it is, its records filled in from the cache's rows of the folder the server no
  longer lists under its name.
- **Account directories.** `Maildir/<id>/` has the account's id as its name, exactly. `doctor`
  and `rebuild-index` know it only by that name, so don't rename it, even in letter case: archive
  writes nothing into one renamed, and says to rename it back.
- **`vault.db`** records where each file came from (account, folder, UIDVALIDITY, UID, and on
  Gmail the message's id, its conversation's id and its labels), its checksum and when it was
  archived, and when a complete sweep found its message gone from the server
  (`server_gone_at`); the ids of accounts removed while their mail is here (see Account ids
  never change, below); your saved views; what waits
  in the vault bin and the deleted-mail bin (above); and the journal of every archive, written
  before it starts, so an interrupted one can be finished. It uses a rollback journal rather
  than WAL, so it stays safe on an external or network drive. A
  column for the backup drive's verified copy, `backed_up_at`, waits for the backup mirror of a
  later version.
- **External drives.** The vault is made only in a directory that is new or empty, and only when
  the directory above it exists. So if the vault is on a drive that isn't connected, archive says
  so instead of quietly making a new vault on your internal disk. What macOS or Linux puts in a
  directory by themselves, such as `.DS_Store`, the `._` files on exFAT, a drive's `.Trashes`,
  `.fseventsd` and `.Spotlight-V100`, or ext4's `lost+found`, still counts as empty. A vault can
  be on APFS, HFS+, exFAT or FAT32: HFS+, exFAT and FAT32 give back a folder name with an
  accented letter, or a Korean or Japanese one, in decomposed form, and `doctor`,
  `rebuild-index` and archive all take it for the name it was written as.
- **Drives that `/etc/fstab` mounts.** On Linux, a drive's mount point usually stays behind as an
  empty directory while the drive isn't mounted, so archive also reads `/etc/fstab`: if the
  deepest mount point listed there that holds the vault's directory, or is that directory, has
  nothing mounted on it, archive refuses to make the vault, names the mount point, and says to
  mount the drive; `doctor` and `rebuild-index`, which never make one, say so too when they find
  no vault there. `/` always counts as mounted.
  - An `x-systemd.automount` entry counts as mounted only once its drive is. Archive looks
    inside the mount point, which has systemd mount the drive. While the drive isn't plugged
    in, each look for a file or directory on it waits for systemd's device timeout, 90 seconds
    by default, then fails, and a command makes more than one such look before it refuses, so
    `archive`, `account remove`, `doctor` and `rebuild-index` can each take minutes to say so.
    The check of the config file against the vault, which every command but `rebuild-index`
    and the `account` commands makes as it starts, looks once and stops there, so `sync` waits
    once, then goes on. `x-systemd.device-timeout=` in the entry's options shortens each wait.
  - A bind mount, an entry whose options say `bind` or `rbind`, counts as mounted only while its
    mount point is the same directory as its source, the entry's first field. So one from a
    directory on the same disk is found, though it has no device of its own; and while the
    bind isn't mounted, as when its source is on a drive that isn't plugged in, its mount point
    reads as nothing mounted, even with something else mounted there. The refusal then says that
    `/etc/fstab` binds the source at the mount point, and that the bind isn't mounted there,
    unless a drive below the source isn't mounted either: then it names that drive's mount
    point, as the one to mount. Running mail-archive from a systemd unit whose
    `ReadWritePaths=` or `BindPaths=` names an empty mount point, which systemd then binds onto
    itself, doesn't change that, for a drive's mount point or a bind's.
    A mounted bind's source is then checked the same way, along the vault's own path below it:
    a bind mounted by hand from a directory left on the internal disk, under a drive's mount
    point with nothing mounted, counts as nothing mounted too, and so does a bind whose source
    holds a drive's mount point, with the vault on that drive, while the drive isn't mounted;
    the refusal names the drive's mount point. A drive mounted there must also show through the
    bind. A plain `bind` mounted after the drive leaves it out, and shows the directory the
    drive is mounted over instead, on the disk below: that counts as nothing mounted too, and
    the refusal names the drive's mount point and the bind, and says to make the bind `rbind`
    in `/etc/fstab` and mount it again. An `rbind` takes along what is mounted below its source
    when it is mounted, and with systemd's shared propagation, a bind of either kind shows what
    is mounted there after it, so unmounting the drive and mounting it again, once the bind is
    mounted, puts a plain bind right too. A bind of a bind is followed up to eight deep, and
    checked the same way.
    A bind whose source can't be looked up counts as nothing mounted too, since it can't be
    told whether the bind is mounted, even when it is and the vault works through it: the
    refusal names the source and the error. When this user may not look the source up, as in a
    directory only root may enter, giving this user access to it puts it right; any other
    error, such as an I/O error, has to be fixed first.
  - A mount point that `/etc/fstab` doesn't list, such as one you mount by hand, isn't checked.
    Below a bind's source, that means a drive can be mounted and still hidden: one mounted
    there by hand, by udisks or by a systemd mount unit is left out by a plain `bind` mounted
    after it, so archive would make a new vault on the disk below, and `account remove` could
    take out an account without retiring its id. Make such a bind `rbind` in `/etc/fstab`.
  - A vault that is already there opens whatever `/etc/fstab` says, even under a mount point
    with nothing mounted on it, and archive keeps using it. Such a vault is on the disk that
    holds the mount point: an earlier build of mail-archive, which didn't read `/etc/fstab`, may
    have made it there while the drive wasn't mounted. To check, look in the mount point while
    the drive isn't mounted: a `.mail-archive-vault` file there is the marker of a vault on that
    disk.
- **Reserved.** `Local/`, at the vault's top, is reserved for mail that exists only on this
  machine: imports, the outbox, and, in later versions, drafts.

### Account ids never change

An account's id names its directories in the vault, so it can't change once mail from it is
archived (decision D7).

- **Removing an account retires its id.** `mail-archive account remove <id>` takes the account
  out of the config file and its password out of the keychain, as for any account. If the vault
  holds mail from it, that mail stays, untouched, and `vault.db` records the id as retired, with
  the account's server and user name, and its address (`email`), which search still takes as
  yours (`from:me`, above). It says so:

  ```text
  Its mail stays in the vault at /Users/me/MailArchive, and the id 'work' is retired: an account added with that id again, for the same user on the same server, carries on with it.
  ```

  The vault holds an account's mail once `vault.db` records a file, an archive or an outbox
  message of it (mail its identities sent, or were to send), or its directory in `Maildir/` or
  `Local/` holds anything, such as files an interrupted archive left. When it
  can't tell, `account remove` refuses, rather than leave the id neither listed nor retired:
  while the vault's drive isn't connected (a folder on the drive, the drive's top such as
  `/Volumes/Backup`, or a symbolic link to either); while nothing is mounted at the drive's
  mount point in `/etc/fstab`, which it finds as archive does, an automount point included (see
  Drives that `/etc/fstab` mounts, above), and names; while `vault.db` is missing or has no
  records; or while another command is using the vault. If the drive is gone for good, point
  the `vault` key elsewhere, or take the entry out of the config file by hand. A drive mounted
  at a directory that `/etc/fstab` doesn't list, such as one mounted by hand, can leave that
  directory behind, empty, while it isn't mounted, which looks like a vault not made yet: then
  the removal goes through without retiring the id, and once the drive is back, every command
  names the id; add the account again and remove it, which retires it.
- **Adding the id again resumes it.** `mail-archive account add --id <id>` for the same user on
  the same server carries on with the mail already in the vault, and the id is no longer
  retired. For another server or user name it refuses, naming both, so that two accounts' mail
  never mixes under one id; choose another id for that account. Server names compare the way the
  connection spells them, so letter case, a trailing dot, and a Unicode name or its punycode
  form all name one server; user names must match exactly, letter case included. In a terminal,
  `account add` says so as soon as you give a retired id, and offers its server and user name as
  the answers. While the vault's drive isn't connected or mounted, `account add` can't check, so
  the check is made each time the config file is loaded as well: once the drive is back, an
  entry under a retired id for another server or user, whether added then or written in by hand,
  makes every command but `rebuild-index` and the `account` commands refuse, naming both. Such
  an entry never archived any mail, so `mail-archive account remove <id>` takes it out, and the
  id stays retired for the server and user its mail came from.
- **Every other id the vault holds must stay in the config file.** If the file leaves out an
  account whose mail is in the vault and whose id isn't retired, as after changing its id or
  deleting its entry by hand, every command that uses the config refuses to run and names the
  account, except the `account` commands, which you can use to put it right:

  ```text
  mail-archive: error: /Users/me/.config/mail-archive/config.toml: accounts: the vault at /Users/me/MailArchive holds mail archived from account 'work', which this file doesn't list. An account id can't change once its mail is archived (decision D7): if you changed an id, change it back; if you took an account out of the file, add it back, with mail-archive account add --id work. To stop using an account and keep its mail, take it out with mail-archive account remove, which retires its id
  ```

---

## How to Test

```bash
# Tests: the fast suite, with warnings as errors, as CI runs it
uv run pytest -W error

# Benchmarks, which the fast suite leaves out
uv run pytest -m bench

# Integration tests against Dovecot, which need Docker; see "Integration tests" below
uv run pytest -m integration

# One shard of the fast suite, as CI's test (1/4) job runs it (below)
uv run pytest -W error --shard 1/4

# Keep every test's temporary directory, not only failed tests' (below)
uv run pytest -o tmp_path_retention_policy=all

# Lint and formatting, as CI runs them
uv run ruff check .
uv run ruff format --check .
```

The suite needs no network, no credentials and no Docker. Tests and benchmarks generate the mail
they need with `mail_archive.demo.generator`, which builds realistic, deterministic mailboxes in
two shapes, Gmail-style and plain IMAP, with the edge cases listed in its docstring.
`mail_archive.demo.mailbox` builds the whole demo mailbox that `--demo` runs on, synced and
partly archived, in a directory a test chooses. The TLS tests run a scripted IMAP server on
127.0.0.1 with certificates that `openssl` makes for the run.

The TUI's tests, in `tests/tui/`, drive the app with Textual's Pilot on a demo mailbox with a
fixed seed and a fixed clock. Its snapshot tests compare each screen with an SVG in
`tests/tui/__snapshots__/`; a failure writes `snapshot_report.html`, which shows both. After a
change to the screen that you mean, write them again and review the SVGs' diff:

```bash
uv run pytest tests/tui/test_snapshots.py --snapshot-update
```

Lint and the suite also fail on a bidirectional control character (U+202A–U+202E, U+2066–U+2069),
which can make code and text display differently from what they do (CVE-2021-42574, "Trojan
Source"). ruff's PLE2502 checks Python files, and `tests/test_no_bidi_controls.py` reads every
tracked text file in `src/`, `tests/`, `docs/` and `.github/`, plus the top-level `.md`, `.txt`,
`.toml`, `.yml` and `.yaml` files, and names the file and line of each one it finds.

A run keeps only its failed tests' temporary directories (`tmp_path_retention_policy =
"failed"` in `pyproject.toml`): pytest deletes each passing test's `tmp_path` as the test ends,
where many TUI tests copy the demo mailbox, and the run's whole directory once every test has
passed, unless you named it with `--basetemp`. A failed test's stays, in the run's directory,
`pytest-of-<user>/pytest-<N>` under your system's temporary directory, for the last three runs.
`-o tmp_path_retention_policy=all` keeps every test's, for a run you want to look into.

CI runs the lint, format and test commands on every push to `main` and on every pull request.
It splits the fast suite between four jobs at once, `test (1/4)` to `test (4/4)`: each runs
`uv run pytest -W error --shard K/4 --durations=0 --durations-min=0`, a shard of whole test
files dealt out by how long each file's tests took on CI (`tests/durations.toml`), so that the
four take about as long as each other, and lists every test's times, slowest first. Together
they run every test once, and a warning fails them, as it fails `uv run pytest -W error`. Its
`bench` job runs the benchmarks alongside them, and its `integration` job runs the integration
tests (below). Benchmark timings on a shared machine mean little, so judge them by CI's run.

A test file that `tests/durations.toml` doesn't list counts as the median of its directory's
files there. When the four test jobs come to take much longer than each other, as tests come
and go, make the table again from three or more of CI's recent runs whose test jobs passed.
`tests/durations.py` reads each run's test jobs' logs through `gh`, which needs only its own
login, and writes each file's time a test, the median of the runs', with a header that names
them:

```bash
# CI's last three runs on main that passed, by id
gh run list --workflow ci.yml --branch main --status success --limit 3

# Make the table from them
uv run python tests/durations.py RUN RUN RUN
```

The IMAP contract suite, in `tests/contract/`, runs the same tests against every
implementation of the IMAP session: the in-memory fake server, in plain and Gmail mode, and the
read-only IMAPClient adapter on Dovecot. The fake server's own scenarios (new mail, expunges,
flag changes, UIDVALIDITY resets, missing capabilities and injected failures) are tested in
`tests/demo/`.

### Integration tests (Dovecot)

The integration tests run the adapter and the contract suite against a real IMAP server: Dovecot
in Docker, set up by `tests/integration/`. The fast suite leaves them out, and CI's
`integration` job runs them on every push and pull request, so you only need them locally when
you change the IMAP adapter. They need Docker; on macOS, Docker Desktop or colima will do.

```bash
# Once, on macOS without Docker Desktop
brew install colima docker
colima start

# Start Dovecot: makes a test CA and certificate, runs the container, waits for it
tests/integration/dovecot.sh start

# Run the integration tests
uv run pytest -m integration

# Remove the container and the certificates
tests/integration/dovecot.sh stop
```

Dovecot listens only on `127.0.0.1`: IMAPS on port 10993, and STARTTLS on 10143. Its
certificate is signed by a CA the script makes in `tests/integration/.tls/`, which the tests
trust explicitly, so certificate checks stay on. Each test logs in as a fresh user with a test
password, so it starts with an empty mailbox. Dovecot takes two test passwords: one in ASCII, and
one outside it, for `AUTHENTICATE PLAIN`. Without Dovecot running, `uv run pytest -m
integration` skips each test and says how to start it.

The Dovecot image is pinned by tag and digest on the `FROM` line of
`tests/integration/Dockerfile`, which the script reads; nothing builds that file. Dependabot
proposes a newer image there each week, and CI's integration job tests it before it can merge.

---

## Project layout

```text
mail-archive/
├── src/mail_archive/
│   ├── __init__.py      version
│   ├── __main__.py      python -m mail_archive
│   ├── autodetect.py    server auto-detection: the Mozilla ISPDB, autoconfig, SRV and MX look-ups
│   ├── backends.py      what a run works on: config, data dir, passwords, sessions; --demo swaps them
│   ├── cli.py           command-line entry point and its commands
│   ├── config.py        config.toml: where things live, accounts, SMTP servers, identities, presets, comment-keeping edits
│   ├── credentials.py   account and SMTP passwords: the keychain, or a password_cmd
│   ├── core/            the library under the TUI and CLI; never imports Textual
│   │   ├── body_cache.py  the On Demand cache, bodies/: fetched mail, least recently used out first
│   │   ├── clearing.py  archive & delete's delete step: verified mail off the server, by UID alone
│   │   ├── db.py        SQLite connections, transactions and the migration runner
│   │   ├── exchange.py  export as MBOX or .eml files, and import from them as a resumable job
│   │   ├── files.py     replacing a file in one step
│   │   ├── identity.py  message identity, and Message-ID and address normalization
│   │   ├── imap.py      the IMAP session protocol, its errors and decoding helpers
│   │   ├── imap_adapter.py  the sessions for real servers, read-only and writable, over IMAPClient and TLS
│   │   ├── imap_guard.py    the wire guard: refuses every command outside the session's allowlist
│   │   ├── jobs.py      the job journal: archive jobs, and archive & delete's
│   │   ├── links.py     after a sweep, links archived mail to the server's by its bytes
│   │   ├── live.py      live updates: IDLE on each account's background connection, which sweeps borrow
│   │   ├── listing.py   the TUI's message list: a folder's mail, or All Inboxes', a page at a time, by scope, or a search's
│   │   ├── locks.py     lock files that keep two runs of the same work apart
│   │   ├── logs.py      log files and address hashing
│   │   ├── migrations/  the databases' schemas, as numbered SQL files: cache/ and vault/
│   │   ├── mime.py      reading a message: its text, HTML to text, links, folds, attachments
│   │   ├── models.py    what IMAP sessions return: folders, header rows, messages
│   │   ├── opening.py   opening a message: its vault file, the On Demand cache, or the server
│   │   ├── outbox.py    the outbox: staging mail in the vault, sending it once, filing it in Sent
│   │   ├── search.py    the query language, the search index and index_body(), and search
│   │   ├── send.py      SMTP over verified TLS, and what each failure means for the message
│   │   ├── state.py     where each message lives: server only, in your vault, only copy, backup
│   │   ├── sync.py      sync: the header cache, complete sweeps and the per-account lock
│   │   ├── text.py      safe_text() and safe_line(), which make mail and server text safe to print
│   │   ├── vault.py     the vault: file and folder names, safe writes, doctor, rebuild-index
│   │   ├── views.py     saved views: named searches, kept in vault.db
│   │   └── writes.py    changing mail on a server: flags, moves, plain deletes, APPEND and undo
│   ├── demo/
│   │   ├── fake_server.py  an in-memory IMAP server, for tests and --demo
│   │   ├── generator.py    synthetic mail for the tests, benchmarks and demo mailbox
│   │   └── mailbox.py      the demo mailbox: two accounts on fake servers, with a vault of their own, and a send sink
│   └── tui/             the Textual app
│       ├── app.py       the app: its panes, every key's action, chords, and SIGTERM and SIGHUP
│       ├── hangup.py    the terminal going away without a SIGHUP, which ends the app as one does
│       ├── keys.py      the key table: each action's keys, with [keys] from the config file
│       ├── commands.py  the command palette's actions
│       ├── data.py      the cache and vault, read on a thread of their own, and the check for
│       │                what other processes wrote
│       ├── work.py      jobs: work on the network or the disk, on threads of their own, with
│       │                their progress, notifications and cancel
│       ├── archiving.py archiving with e, and indexing for search, as jobs
│       ├── exporting.py exporting with X, as a job
│       ├── syncing.py   syncing with ctrl+r, as a job
│       ├── writing.py   changing mail on the server with U, s, m, # and u, as jobs
│       ├── live.py      live updates: a watcher per account, the periodic sync, the status bar's live
│       ├── configuring.py  saving the settings, and testing and adding an account, as jobs
│       ├── text.py      how senders, subjects and dates are shown
│       ├── theme.py     the dark and light themes, their state colors, and the glyph sets
│       ├── widgets/     the sidebar, the search box, the message list and its header, the
│       │                reader and a message's body with its folds, the status bar
│       └── screens/     the keys screen (?), the settings (,) and the add-account form; a
│                        message's links, its source, and saving an attachment; the form
│                        that saves a view (N, E); the folder picker (m) and the
│                        delete's confirmation (#); and the export dialog (X)
├── tests/               pytest suite: core/, demo/, tui/, the IMAP contract suite in contract/, the benchmarks in bench/, and the Dovecot harness in integration/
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

# Remove the integration tests' Dovecot container and test certificates, if you started them
tests/integration/dovecot.sh stop
```

If you installed it as a tool:

```bash
uv tool uninstall mail-archive
```

Outside this folder, the app keeps three things, plus a keychain item for each account whose
password it saved. A `--demo` run keeps nothing: it deletes its own directory when it ends, and
the next one removes any that a run killed outright left.

| What | Where | Holds |
|---|---|---|
| The vault | The `vault` key in the config file; `~/MailArchive` by default | Your archived mail, as `.eml` files, and `vault.db` |
| The config file | `$XDG_CONFIG_HOME/mail-archive/`, else `~/.config/mail-archive/` | Accounts and settings |
| The app data directory | `~/Library/Application Support/mail-archive/` on macOS; `$XDG_DATA_HOME/mail-archive/`, else `~/.local/share/mail-archive/`, on Linux | The header cache, the On Demand cache (`bodies/`), the locks, the logs and the log salt |

First, for each account in `mail-archive account list`, run `mail-archive account remove <id>`,
which deletes its keychain password and its config entry. Mail archived from an account stays in
the vault, and its id is retired there. If the vault is on an external drive, connect and mount
it first, since `account remove` refuses while it can't read the vault's records.

**The vault is your mail.** Mail you deleted from the server after archiving it exists nowhere
else, so copy the vault somewhere first if you want to keep it: its `.eml` files open without
this app. To find where it is, run `grep '^vault' "${XDG_CONFIG_HOME:-$HOME/.config}/mail-archive/config.toml"`;
with no `vault` line, it is `~/MailArchive`. Then, to delete it:

```bash
# The vault: your archived mail and its records, retired ids included. This can't be undone
rm -rf "$HOME/MailArchive"                                  # or the directory the vault key names
```

Then:

```bash
# The config file: accounts and settings
rm -rf "${XDG_CONFIG_HOME:-$HOME/.config}/mail-archive"

# The app data directory: the header cache, the On Demand cache, the locks, the logs and the log salt
rm -rf "$HOME/Library/Application Support/mail-archive"     # macOS
rm -rf "${XDG_DATA_HOME:-$HOME/.local/share}/mail-archive"  # Linux, or anywhere XDG_DATA_HOME is set
```

To delete a keychain password that was left behind, such as when you deleted the config file
first:

```bash
security delete-generic-password -s mail-archive -a <id>    # macOS
secret-tool clear service mail-archive username <id>        # Linux
```

---

## Assumptions

- **macOS first, Linux second.** Windows is not supported.
- **Python 3.15 or newer.** Every dependency is pinned to an exact version, and CI installs
  from `uv.lock` with `--locked`, so nothing upgrades without a deliberate change.
- **Clean-room.** MailVault's repository has no license, so no code, text or assets come from
  it. Only its behavior and layout are mimicked, and its name is not used.
- **No mail in the repository.** `.gitignore` excludes `*.eml`, `*.mbox`, `Maildir/` and
  SQLite files. Tests generate the mail they need.
- **TLS only.** The app reaches IMAP servers over TLS, from the first byte or after STARTTLS,
  and always verifies the certificate and the host name. It won't log in to a server that
  doesn't offer TLS.
- **Phase 1 can't change a server.** The IMAP session refuses any command that could change
  mail or folders, before it reaches the network, and never marks mail as read. A test fails on
  the usual ways around it, such as a connection opened outside the IMAP adapter, a write
  straight to a socket, or another program started to connect for it. Server auto-detection's
  HTTPS and DNS look-ups, which reach no mail server, are the one other module allowed to
  connect. Its docstring, in `tests/core/test_no_unguarded_io.py`, says what it can't see.
- **No secrets in files.** Passwords live in the OS keychain or come from a `password_cmd`.
  The config file, the logs and error messages never hold them, and the tests use an in-memory
  keychain and throwaway directories.
- **The keychain needs a desktop session on Linux.** keyring stores passwords through the
  Secret Service. On a server without one, use a `password_cmd`.
- **The databases need no setup.** The app keeps two SQLite files that it creates and migrates
  itself ([decisions D8](docs/decisions.md#d8-databases)). The header cache, from `sync`, is
  disposable and safe to delete. The vault's `vault.db`, from `archive`, isn't: it records where
  each file came from, though `rebuild-index` can restore most of it from the files, and the next
  archive most of the rest from the header cache.
- **Syncing and archiving never change the server.** They read through the same read-only
  session, with `BODY.PEEK[]`, so not even a message's read flag changes. Only the keys that
  say they change mail do (`U`, `s`, `m`, `#`, `u`, and opening a message while
  `mark_read_on_open` is on): they use a second connection, of their own, which can send a
  handful of commands and nothing else
  ([decisions D9](docs/decisions.md#d9-safety-invariants)).
- **Nothing is ever expunged behind your back.** Every change to a server names the UIDs it
  applies to. A delete moves mail to the server's Trash, which the server empties in its own
  time, and mail-archive has no way to send a plain `EXPUNGE`: the check that keeps sync and
  archiving read-only also refuses that one for the connection that writes.
- **Server text is untrusted.** Folder names, subjects and anything else from a server or from
  mail can hold escape sequences and other control characters. They are stripped before such
  text reaches the terminal, and a line break in a folder name, a subject or a server's message
  becomes a space, so it can't forge lines of output
  ([decisions D20](docs/decisions.md#d20-untrusted-text)).
